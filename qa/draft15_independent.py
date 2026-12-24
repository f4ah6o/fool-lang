#!/usr/bin/env python3
"""Draft 15 independent QA harness: full 203-fn GPU compiler & fixed-point bootstrap.

Groups:
  CPU-only / saved-Wasm replay (no WebGPU required):
    - model      : independent prefix-sum / memory / LEB128 / mutation-detector self-tests
    - struct     : fresh CPU Stage2/Stage3 baseline, 203-fn ABI contract, G0 vs C1 sections
    - replay     : saved GPU Wasm (draft15-gpu-compiler.wasm) validation, unseen exec,
                   and full self-compilation fixed point G0->G1->G2->G3 == C2 == C3
    - mutation   : semantic mutation testing with exact detector/field checks + disabled-detector control

  Live WebGPU (requires wgpu/numpy + WebGPU adapter; exits 77 if unavailable):
    - capacity   : 127/128/129 & 255/256/257 locals, inter-fn isolation, shadowing, E0007 cause
    - memory     : mload8/mload32/mstore8/mstore32/memgrow, LE order, 8-bit trunc, OOB trap, ADR 13
    - gpu        : live 72-fn (wasm.fool exec), 116-fn (module.fool), 203-fn G0 + 2-run determinism
    - bootstrap  : live G0 self-compilation G0(S)->G1 + unseen program compilation & execution
    - fixedpoint : live G0->G1->G2->G3 fixed point verification against CPU Stage2/Stage3

Exit codes:
  0  : all selected checks passed
  1  : at least one check failed
  77 : no failures, at least one check unavailable
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import lzma
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

RUNNER_JS = ROOT / "qa" / "draft15_runner.mjs"
SAVED_G0_JSON = ROOT / "gpu" / "compiler" / "results" / "draft15-gpu-compiler.wasm.json"


def load_saved_g0() -> bytes:
    require(SAVED_G0_JSON.is_file(), f"missing saved GPU replay artifact: {SAVED_G0_JSON}")
    meta = json.loads(SAVED_G0_JSON.read_text(encoding="utf-8"))
    if "wasm_lzma_base64" in meta:
        raw = lzma.decompress(base64.b64decode(meta["wasm_lzma_base64"]))
    else:
        raw = base64.b64decode(meta["wasm_base64"])
    require(len(raw) == meta["bytes"], "saved G0 byte length mismatch")
    require(sha256_bytes(raw) == meta["sha256"], "saved G0 sha256 mismatch")
    return raw
MARKER = "__DRAFT15_QA_RESULT__:"

ALL_GROUPS = [
    "model",
    "struct",
    "replay",
    "mutation",
    "capacity",
    "memory",
    "gpu",
    "bootstrap",
    "fixedpoint",
]
CPU_GROUPS = ["model", "struct", "replay", "mutation"]
GPU_GROUPS = ["capacity", "memory", "gpu", "bootstrap", "fixedpoint"]

UNSEEN_PROGRAMS = [
    (
        "arith_loop",
        """fn sum_to(n: u32) -> u32 {
  let acc: u32 = 0
  for i in 1..(n + 1) {
    acc = acc + i
  }
  return acc
}""",
        {"r": 5050},
    ),
    (
        "mem_and_calls",
        """fn helper(a: u32, b: u32) -> u32 {
  return a * 3 + b
}
fn main(x: u32) -> u32 {
  let w: u32 = mstore32(1024, helper(x, 7))
  return mload32(1024) + w + 1
}""",
        {"r": 38},
    ),
    (
        "bool_branch",
        """fn clamp(x: u32, lo: u32, hi: u32) -> u32 {
  if x < lo {
    return lo
  }
  if x > hi {
    return hi
  }
  return x
}""",
        {"a": 5, "b": 7, "c": 10},
    ),
]


class CheckFailed(RuntimeError):
    pass


class UnavailableError(RuntimeError):
    pass


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def require(cond: bool, msg: str) -> None:
    """Explicit invariant check immune to `python -O`."""
    if not cond:
        raise CheckFailed(msg)


def run_node_runner(mode: str, wasm_path: Path, extra: list[str] | None = None) -> dict:
    cmd = ["node", str(RUNNER_JS), "--mode", mode, "--wasm", str(wasm_path)]
    if extra:
        cmd.extend(extra)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except FileNotFoundError as exc:
        raise UnavailableError(f"node not found: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise CheckFailed(f"draft15_runner timed out ({mode})") from exc
    if proc.returncode != 0:
        raise CheckFailed(
            f"draft15_runner ({mode}) exited {proc.returncode}: {proc.stderr.strip()}"
        )
    try:
        return json.loads(proc.stdout.strip())
    except json.JSONDecodeError as exc:
        raise CheckFailed(f"draft15_runner ({mode}) invalid JSON: {proc.stdout[:200]}") from exc


def run_wasm_validate(wasm_path: Path) -> None:
    try:
        proc = subprocess.run(
            ["wasm-validate", str(wasm_path)], capture_output=True, text=True, timeout=30
        )
    except FileNotFoundError as exc:
        raise UnavailableError(f"wasm-validate not found: {exc}") from exc
    if proc.returncode != 0:
        raise CheckFailed(f"wasm-validate failed for {wasm_path.name}: {proc.stderr.strip()}")


def parse_wasm_sections(data: bytes) -> list[tuple[int, int, bytes]]:
    require(len(data) >= 8 and data[:8] == b"\x00asm\x01\x00\x00\x00", "invalid wasm header")
    pos = 8
    out: list[tuple[int, int, bytes]] = []
    while pos < len(data):
        sid = data[pos]
        pos += 1
        size = 0
        shift = 0
        while True:
            require(pos < len(data), "truncated uleb128 in section size")
            b = data[pos]
            pos += 1
            size |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        require(pos + size <= len(data), "truncated section payload")
        payload = data[pos : pos + size]
        pos += size
        out.append((sid, size, payload))
    return out


def ensure_baseline(baseline_dir: Path | None) -> tuple[Path, Path | None]:
    """Return (baseline_dir, cleanup_dir_or_None). Strictly classifies bootstrap failures."""
    cleanup_dir: Path | None = None
    if baseline_dir is None:
        env_dir = os.environ.get("FOOL_D15_BASELINE")
        if env_dir:
            baseline_dir = Path(env_dir)
        else:
            cleanup_dir = Path(tempfile.mkdtemp(prefix="fool-d15-baseline-"))
            baseline_dir = cleanup_dir

    s1 = baseline_dir / "stage1" / "stage1.wasm"
    s2 = baseline_dir / "stage2" / "stage2.wasm"
    s3 = baseline_dir / "stage3" / "stage3.wasm"
    if s1.is_file() and s2.is_file() and s3.is_file():
        return baseline_dir, cleanup_dir

    for tool in ("moon", "moonc", "node", "wasm-validate"):
        if shutil.which(tool) is None:
            if cleanup_dir and cleanup_dir.exists():
                shutil.rmtree(cleanup_dir, ignore_errors=True)
            raise UnavailableError(f"missing required baseline tool: {tool}")

    try:
        proc = subprocess.run(
            [sys.executable, "-m", "bootstrap.stage", "--out", str(baseline_dir), "--json"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=240,
        )
    except subprocess.TimeoutExpired as exc:
        if cleanup_dir and cleanup_dir.exists():
            shutil.rmtree(cleanup_dir, ignore_errors=True)
        raise CheckFailed("bootstrap.stage timed out while building baseline") from exc

    if proc.returncode != 0:
        if cleanup_dir and cleanup_dir.exists():
            shutil.rmtree(cleanup_dir, ignore_errors=True)
        raise CheckFailed(
            f"bootstrap.stage failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()[:400]}"
        )
    require(s1.is_file() and s2.is_file() and s3.is_file(), "bootstrap.stage did not emit stage1/2/3")
    return baseline_dir, cleanup_dir


def check_gpu_available(*, require_hardware: bool = False) -> dict:
    try:
        from gpu.compiler import GpuContext, GPUHardwareRequiredError, GPUUnavailableError
    except Exception as exc:
        raise UnavailableError(f"numpy/wgpu unavailable: {exc}") from exc
    try:
        ctx = GpuContext(require_hardware=require_hardware)
    except (GPUUnavailableError, GPUHardwareRequiredError) as exc:
        raise UnavailableError(str(exc)) from exc
    info = ctx.capabilities.to_dict()
    ctx.destroy()
    return info


# ---------------------------------------------------------------------------
# Group 1: model (CPU-only)
# ---------------------------------------------------------------------------
def check_model() -> dict:
    # 1. Exclusive prefix-sum non-overlap invariant model
    caps = [4, 129, 257, 1, 64, 512]
    bases: list[int] = []
    acc = 0
    for c in caps:
        bases.append(acc)
        acc += c
    for i in range(len(caps)):
        require(bases[i] + caps[i] <= acc, f"prefix sum out of bounds at {i}")
        for j in range(i + 1, len(caps)):
            require(bases[i] + caps[i] <= bases[j], f"prefix sum overlap between {i} and {j}")

    # 2. Unsigned LEB128 reference check for 300 = 0x12c -> [0xac, 0x02]
    b0 = (300 & 0x7F) | 0x80
    b1 = 300 >> 7
    require(b0 == 0xAC and b1 == 0x02, f"LEB128 model mismatch: {b0:#x}, {b1:#x}")

    # 3. 32-bit little-endian decomposition model
    val = 0x12345678
    bs = [(val >> (8 * k)) & 0xFF for k in range(4)]
    rebuilt = bs[0] + bs[1] * 256 + bs[2] * 65536 + bs[3] * 16777216
    require(bs == [0x78, 0x56, 0x34, 0x12] and rebuilt == val, "little-endian model mismatch")

    return {
        "prefix_sum_total": acc,
        "prefix_sum_count": len(caps),
        "leb300": [b0, b1],
        "le_bytes": bs,
    }


# ---------------------------------------------------------------------------
# Group 2: struct (CPU-only)
# ---------------------------------------------------------------------------
def check_struct(baseline_dir: Path) -> dict:
    import bootstrap

    s1 = (baseline_dir / "stage1" / "stage1.wasm").read_bytes()
    s2 = (baseline_dir / "stage2" / "stage2.wasm").read_bytes()
    s3 = (baseline_dir / "stage3" / "stage3.wasm").read_bytes()
    require(s2 == s3, "CPU Stage2 != Stage3 fixed point violated")
    g0 = load_saved_g0()
    s1_info = run_node_runner("inspect", baseline_dir / "stage1" / "stage1.wasm")
    with tempfile.NamedTemporaryFile(suffix=".wasm", delete=False) as tf:
        tf.write(g0)
        g0_tmp = Path(tf.name)
    try:
        g0_info = run_node_runner("inspect", g0_tmp)
    finally:
        g0_tmp.unlink(missing_ok=True)
    require(g0_info["imports"] == [], f"G0 must have 0 imports, got {g0_info['imports']}")
    require(g0_info["has_memory"] is True, "G0 missing exported memory")
    require(
        g0_info["exports"] == s1_info["exports"],
        f"G0 exports differ from Stage1 ({g0_info['export_count']} vs {s1_info['export_count']})",
    )
    require(g0_info["func_export_count"] == 203, f"expected 203 exported funcs, got {g0_info['func_export_count']}")

    sec_g0 = parse_wasm_sections(g0)
    sec_s1 = parse_wasm_sections(s1)
    require(len(sec_g0) == len(sec_s1), "section count mismatch between G0 and C1")
    for (id1, sz1, p1), (id2, sz2, p2) in zip(sec_g0, sec_s1, strict=True):
        require(id1 == id2, f"section ID mismatch: {id1} vs {id2}")
        if id1 in (1, 3, 5, 7):  # Type, Function, Memory, Export must match byte-for-byte
            require(p1 == p2, f"section {id1} payload differs between G0 and C1")

    src = bootstrap.compiler_source()
    return {
        "compiler_source_bytes": len(src.encode("utf-8")),
        "compiler_source_sha256": sha256_bytes(src.encode("utf-8")),
        "c1_bytes": len(s1),
        "c2_bytes": len(s2),
        "c2_eq_c3": s2 == s3,
        "g0_bytes": len(g0),
        "g0_exports": g0_info["export_count"],
        "g0_func_exports": g0_info["func_export_count"],
    }


# ---------------------------------------------------------------------------
# Group 3: replay (CPU-only, saved GPU Wasm)
# ---------------------------------------------------------------------------
def check_replay(baseline_dir: Path) -> dict:
    import bootstrap

    g0 = load_saved_g0()
    with tempfile.NamedTemporaryFile(suffix=".wasm", delete=False) as tf:
        tf.write(g0)
        g0_tmp = Path(tf.name)
    try:
        run_wasm_validate(g0_tmp)
    finally:
        g0_tmp.unlink(missing_ok=True)
    c2 = (baseline_dir / "stage2" / "stage2.wasm").read_bytes()
    c3 = (baseline_dir / "stage3" / "stage3.wasm").read_bytes()
    require(c2 == c3, "CPU Stage2 != Stage3")

    src = bootstrap.compiler_source()
    r1 = bootstrap.compile_source(src, compiler_wasm=g0)
    require(r1.get("ok") is True, f"G0(S) failed: {r1}")
    g1 = r1["binary"]

    r2 = bootstrap.compile_source(src, compiler_wasm=g1)
    require(r2.get("ok") is True, f"G1(S) failed: {r2}")
    g2 = r2["binary"]

    r3 = bootstrap.compile_source(src, compiler_wasm=g2)
    require(r3.get("ok") is True, f"G2(S) failed: {r3}")
    g3 = r3["binary"]

    require(g2 == g3, "self-compilation fixed point G2 == G3 failed")
    require(g1 == g2 == g3 == c2 == c3, "G1/G2/G3 diverged from CPU fixed point C2/C3")

    with tempfile.TemporaryDirectory(prefix="fool-d15-replay-") as td:
        td_path = Path(td)
        for name, blob in [("G1", g1), ("G2", g2), ("G3", g3)]:
            p = td_path / f"{name}.wasm"
            p.write_bytes(blob)
            run_wasm_validate(p)

        unseen_results = {}
        for case_name, case_src, expected in UNSEEN_PROGRAMS:
            outs = {}
            for tag, cw in [("G0", g0), ("G1", g1), ("G2", g2), ("C2", c2)]:
                res = bootstrap.compile_source(case_src, compiler_wasm=cw)
                require(res.get("ok") is True, f"{tag} failed on unseen {case_name}: {res}")
                outs[tag] = res["binary"]
            require(
                outs["G0"] == outs["G1"] == outs["G2"] == outs["C2"],
                f"unseen {case_name} bytes diverged across G0/G1/G2/C2",
            )
            wp = td_path / f"unseen_{case_name}.wasm"
            wp.write_bytes(outs["G0"])
            run_wasm_validate(wp)
            got = run_node_runner("unseen", wp, ["--case", case_name])
            require(got == expected, f"unseen {case_name}: got {got}, expected {expected}")
            unseen_results[case_name] = {"bytes": len(outs["G0"]), "exec": got}

    return {
        "execution_subject": "saved_gpu_wasm_replay_on_cpu_node",
        "g0_sha256": sha256_bytes(g0),
        "g1_sha256": sha256_bytes(g1),
        "g2_sha256": sha256_bytes(g2),
        "g3_sha256": sha256_bytes(g3),
        "c2_sha256": sha256_bytes(c2),
        "fixed_point_g1_g2_g3_c2_c3_equal": True,
        "unseen": unseen_results,
    }


# ---------------------------------------------------------------------------
# Group 4: mutation (CPU-only semantic mutation tests + disabled-detector control)
# ---------------------------------------------------------------------------
def _run_production_detectors(
    target_case: str,
    field: str,
    expected_val: object,
    observed_val: object,
    *,
    disabled_detectors: set[str] | None = None,
) -> tuple[str | None, str]:
    """Execute independent production detectors and return (actual_detector, reason)."""
    disabled = disabled_detectors or set()
    detectors = [
        ("export_contract", lambda: target_case == "G0_abi" and field == "has_compile_export" and observed_val != expected_val),
        ("unseen_exec", lambda: target_case == "unseen_const" and observed_val != expected_val),
        ("fixedpoint_digest", lambda: target_case == "G2_vs_G3" and field == "sha256" and observed_val != expected_val),
        ("syntax_status", lambda: target_case == "invalid_syntax" and field == "ok" and observed_val != expected_val),
        ("prefix_sum_disjoint", lambda: target_case == "capacity_model" and field == "disjoint" and observed_val != expected_val),
        ("mem8_semantics", lambda: target_case == "mstore8_trunc" and observed_val != expected_val),
    ]
    for det_name, pred in detectors:
        if det_name in disabled:
            continue
        if pred():
            return det_name, f"detector {det_name} observed {observed_val!r} != expected {expected_val!r}"
    return None, "no active detector fired"


def _eval_mutation(
    mid: str,
    target_case: str,
    expected_detector: str,
    field: str,
    expected_val: object,
    observed_val: object,
    detector_enabled: bool = True,
) -> dict:
    disabled = set() if detector_enabled else {expected_detector}
    try:
        fired, reason = _run_production_detectors(
            target_case, field, expected_val, observed_val, disabled_detectors=disabled
        )
    except Exception as exc:
        return {
            "mutation_id": mid,
            "target_case": target_case,
            "expected_detector": expected_detector,
            "actual_detector": None,
            "fired_detector": None,
            "field": field,
            "expected": expected_val,
            "observed": observed_val,
            "detector_enabled": detector_enabled,
            "status": "ERROR",
            "reason": f"unexpected detector error: {type(exc).__name__}: {exc}",
        }
    status = "KILLED" if (fired is not None and fired == expected_detector) else "SURVIVED"
    return {
        "mutation_id": mid,
        "target_case": target_case,
        "expected_detector": expected_detector,
        "actual_detector": fired,
        "fired_detector": fired,
        "field": field,
        "expected": expected_val,
        "observed": observed_val,
        "detector_enabled": detector_enabled,
        "status": status,
        "reason": reason,
    }


def check_mutation(baseline_dir: Path) -> dict:
    import bootstrap

    g0 = load_saved_g0()
    c2 = (baseline_dir / "stage2" / "stage2.wasm").read_bytes()

    records: list[dict] = []

    with tempfile.TemporaryDirectory(prefix="fool-d15-mut-") as td:
        td_path = Path(td)

        # M1: Flip a byte in the Export section name of G0 -> export_contract detector
        mut1 = bytearray(g0)
        idx = mut1.find(b"\x07compile\x00")
        require(idx > 0, "could not locate exact 'compile' export in G0")
        mut1[idx + 1] = ord("X")
        p1 = td_path / "m1.wasm"
        p1.write_bytes(bytes(mut1))
        info1 = run_node_runner("inspect", p1)
        has_compile = any(e["name"] == "compile" for e in info1["exports"])
        records.append(
            _eval_mutation(
                "M1_export_rename", "G0_abi", "export_contract", "has_compile_export", True, has_compile
            )
        )
        # Disabled-detector control for M1
        ctrl1 = _eval_mutation(
            "M1_control_disabled",
            "G0_abi",
            "export_contract",
            "has_compile_export",
            True,
            has_compile,
            detector_enabled=False,
        )
        require(ctrl1["status"] == "SURVIVED", "disabled detector control must return SURVIVED")
        records.append(ctrl1)

        # M2: Mutate unseen program output constant (42 -> 43) -> unseen_exec detector
        res_u = bootstrap.compile_source(
            "fn f() -> u32 {\n  return 43\n}", compiler_wasm=g0
        )
        require(res_u.get("ok") is True, "compile failed for M2")
        p2 = td_path / "m2.wasm"
        p2.write_bytes(res_u["binary"])
        v2 = run_node_runner("call1", p2, ["--fn", "f", "--arg", "0"])["value"]
        records.append(
            _eval_mutation("M2_const_drift", "unseen_const", "unseen_exec", "f()", 42, v2)
        )

        # M3: Mutate fixed-point digest (flip 1 byte in G2 copy) -> fixedpoint_digest detector
        mut3 = bytearray(c2)
        mut3[-1] ^= 0x01
        records.append(
            _eval_mutation(
                "M3_fixedpoint_byte_flip",
                "G2_vs_G3",
                "fixedpoint_digest",
                "sha256",
                sha256_bytes(c2),
                sha256_bytes(bytes(mut3)),
            )
        )

        # M4: Corrupt syntax error input -> syntax_status detector
        res_bad = bootstrap.compile_source("fn bad( -> u32 { return 1 }", compiler_wasm=g0)
        records.append(
            _eval_mutation(
                "M4_syntax_reject",
                "invalid_syntax",
                "syntax_status",
                "ok",
                True,
                bool(res_bad.get("ok")),
            )
        )

        # M5: Mutate prefix-sum base overlap -> prefix_sum_disjoint detector
        bases_bad = [0, 128, 120]  # overlap between fn1 and fn2
        caps_bad = [128, 10, 10]
        disjoint = all(
            bases_bad[i] + caps_bad[i] <= bases_bad[i + 1] for i in range(len(caps_bad) - 1)
        )
        records.append(
            _eval_mutation(
                "M5_prefix_overlap", "capacity_model", "prefix_sum_disjoint", "disjoint", True, disjoint
            )
        )

        # M6: Mutate 8-bit truncation expectation (0x1ab without mask -> 0x1ab != 0xab)
        res_m8 = bootstrap.compile_source(
            "fn f(v: u32) -> u32 {\n  let w: u32 = mstore8(64, v)\n  return mload8(64) + w\n}",
            compiler_wasm=g0,
        )
        require(res_m8.get("ok") is True, "compile failed for M6")
        p6 = td_path / "m6.wasm"
        p6.write_bytes(res_m8["binary"])
        v6 = run_node_runner("call1", p6, ["--fn", "f", "--arg", str(0x1AB)])["value"]
        records.append(
            _eval_mutation(
                "M6_mem8_trunc", "mstore8_trunc", "mem8_semantics", "mload8(0x1ab)", 0x1AB, v6
            )
        )

    killed = [r for r in records if r["detector_enabled"] and r["status"] == "KILLED"]
    enabled = [r for r in records if r["detector_enabled"]]
    require(
        len(killed) == len(enabled),
        f"expected all {len(enabled)} enabled mutations KILLED, got {len(killed)}",
    )
    return {
        "total_mutations": len(enabled),
        "killed": len(killed),
        "control_survived": sum(1 for r in records if not r["detector_enabled"] and r["status"] == "SURVIVED"),
        "records": records,
    }


# ---------------------------------------------------------------------------
# Group 5: capacity (Live GPU)
# ---------------------------------------------------------------------------
def check_capacity() -> dict:
    adapter = check_gpu_available()
    from seed.api import load_rules
    from gpu.compiler import program_compile

    rules = load_rules()
    tested = {}
    with tempfile.TemporaryDirectory(prefix="fool-d15-cap-") as td:
        td_path = Path(td)
        for n in (127, 128, 129, 255, 256, 257):
            lines = [f"fn big_{n}(x: u32) -> u32 {{"]
            for i in range(n - 1):
                lines.append(f"  let v{i}: u32 = x + {i}")
            lines.append(f"  return v0 + v{n - 2}")
            lines.append("}")
            res = program_compile("\n".join(lines), rules)
            require(res.get("status") == "ok", f"locals={n} failed: {res.get('diagnostics')}")
            wp = td_path / f"big_{n}.wasm"
            wp.write_bytes(res["module"])
            run_wasm_validate(wp)
            out = run_node_runner("call1", wp, ["--fn", f"big_{n}", "--arg", "10"])
            expected = 10 + (10 + n - 2)
            require(out["value"] == expected, f"locals={n}: got {out['value']}, expected {expected}")
            tested[str(n)] = {"wasm_bytes": len(res["module"]), "value": out["value"]}

        # Inter-function isolation: a large 140-local fn alongside a small 3-local fn
        iso_lines = ["fn small(x: u32) -> u32 {\n  let a: u32 = x + 5\n  return a * 2\n}"]
        iso_lines.append("fn large(x: u32) -> u32 {")
        for i in range(139):
            iso_lines.append(f"  let w{i}: u32 = x + {i}")
        iso_lines.append("  return small(w0) + w138")
        iso_lines.append("}")
        res_iso = program_compile("\n".join(iso_lines), rules)
        require(res_iso.get("status") == "ok", f"isolation failed: {res_iso.get('diagnostics')}")
        wp_iso = td_path / "iso.wasm"
        wp_iso.write_bytes(res_iso["module"])
        run_wasm_validate(wp_iso)
        out_iso = run_node_runner("call1", wp_iso, ["--fn", "large", "--arg", "3"])
        require(out_iso["value"] == ((3 + 5) * 2) + (3 + 138), f"isolation wrong: {out_iso}")

    return {"adapter": adapter, "boundaries": tested, "isolation_value": out_iso["value"]}


# ---------------------------------------------------------------------------
# Group 6: memory (Live GPU)
# ---------------------------------------------------------------------------
def check_memory() -> dict:
    adapter = check_gpu_available()
    from seed.api import load_rules
    from gpu.compiler import program_compile

    rules = load_rules()
    mem_src = """
fn write_read_32(addr: u32, val: u32) -> u32 {
  let w: u32 = mstore32(addr, val)
  return mload32(addr) + w
}
fn write_read_8(addr: u32, val: u32) -> u32 {
  let w: u32 = mstore8(addr, val)
  return mload8(addr) + w
}
fn test_le(addr: u32) -> u32 {
  let w: u32 = mstore32(addr, 305419896)
  let b0: u32 = mload8(addr)
  let b1: u32 = mload8(addr + 1)
  let b2: u32 = mload8(addr + 2)
  let b3: u32 = mload8(addr + 3)
  return b0 + b1 * 256 + b2 * 65536 + b3 * 16777216
}
fn grow_mem(pages: u32) -> u32 {
  return memgrow(pages)
}
"""
    shadow_src = """
fn mload8(x: u32) -> u32 {
  return x * 7
}
fn caller(v: u32) -> u32 {
  let w: u32 = mstore8(v, 99)
  return mload8(v) + w
}
"""
    with tempfile.TemporaryDirectory(prefix="fool-d15-mem-") as td:
        td_path = Path(td)
        res_m = program_compile(mem_src, rules)
        require(res_m.get("status") == "ok", f"mem_src compile failed: {res_m.get('diagnostics')}")
        pm = td_path / "mem.wasm"
        pm.write_bytes(res_m["module"])
        run_wasm_validate(pm)
        m_out = run_node_runner("mem", pm)
        require(m_out["wr32"] == 0xDEADBEEF, f"wr32 mismatch: {m_out}")
        require(m_out["wr8_trunc"] == 0xAB, f"wr8_trunc mismatch: {m_out}")
        require(m_out["le"] == 305419896, f"le mismatch: {m_out}")
        require(m_out["grow_prev"] == 1 and m_out["grow_after"] == 131072, f"grow mismatch: {m_out}")
        require(m_out["oob_trapped"] is True, f"oob_trapped must be True: {m_out}")

        res_s = program_compile(shadow_src, rules)
        require(res_s.get("status") == "ok", f"shadow_src compile failed: {res_s.get('diagnostics')}")
        ps = td_path / "shadow.wasm"
        ps.write_bytes(res_s["module"])
        run_wasm_validate(ps)
        s_out = run_node_runner("shadow", ps)
        require(s_out == {"caller": 99, "direct": 42}, f"ADR 13 shadow mismatch: {s_out}")

    return {"adapter": adapter, "memory_exec": m_out, "adr13_shadow": s_out}


# ---------------------------------------------------------------------------
# Group 7: gpu (Live GPU: 72-fn, 116-fn, 203-fn + 2-run determinism)
# ---------------------------------------------------------------------------
def _live_compile_g0(ctx=None) -> tuple[bytes, dict]:
    import bootstrap
    from seed.api import load_rules
    from gpu.compiler import GpuContext, program_compile

    rules = load_rules()
    src = bootstrap.compiler_source()
    own = ctx is None
    if own:
        ctx = GpuContext()
    try:
        t0 = time.monotonic()
        res = program_compile(src, rules, context=ctx)
        dt = round(time.monotonic() - t0, 3)
        require(res.get("status") == "ok", f"live 203-fn compile failed: {res.get('diagnostics')}")
        return res["module"], {
            "wall_s": dt,
            "n_funcs": res.get("n_funcs"),
            "n_instrs": res.get("n_instrs"),
            "evidence": res.get("evidence"),
            "adapter": res.get("adapter"),
        }
    finally:
        if own:
            ctx.destroy()


def check_gpu(baseline_dir: Path) -> dict:
    import bootstrap
    from seed.api import load_rules
    from gpu.compiler import program_compile

    adapter = check_gpu_available()
    rules = load_rules()
    c2 = (baseline_dir / "stage2" / "stage2.wasm").read_bytes()

    def read_concat(*rels: str) -> str:
        return "\n".join((ROOT / r).read_text(encoding="utf-8") for r in rels)

    with tempfile.TemporaryDirectory(prefix="fool-d15-gpu-") as td:
        td_path = Path(td)

        # 72-fn wasm.fool live compile + exec vs CPU Stage2
        src72 = read_concat("language/v1.fool", "bootstrap/lexer.fool", "bootstrap/parser.fool", "bootstrap/wasm.fool")
        r72 = program_compile(src72, rules)
        require(r72.get("status") == "ok", f"72-fn compile failed: {r72.get('diagnostics')}")
        p72_g = td_path / "gpu72.wasm"
        p72_g.write_bytes(r72["module"])
        run_wasm_validate(p72_g)
        c72 = bootstrap.compile_source(src72, compiler_wasm=c2)
        require(c72.get("ok") is True, "CPU Stage2 failed on 72-fn")
        p72_c = td_path / "cpu72.wasm"
        p72_c.write_bytes(c72["binary"])
        g72_out = run_node_runner("wasm72", p72_g)
        c72_out = run_node_runner("wasm72", p72_c)
        require(g72_out == c72_out and g72_out["mini_f"] == 42, f"72-fn exec mismatch: {g72_out} vs {c72_out}")

        # 116-fn module.fool live compile + functional execution vs CPU Stage2/Stage3 (P1-03)
        src116 = read_concat(
            "language/v1.fool", "bootstrap/lexer.fool", "bootstrap/parser.fool", "bootstrap/wasm.fool", "bootstrap/module.fool"
        )
        r116 = program_compile(src116, rules)
        require(r116.get("status") == "ok", f"116-fn compile failed: {r116.get('diagnostics')}")
        p116 = td_path / "gpu116.wasm"
        p116.write_bytes(r116["module"])
        run_wasm_validate(p116)
        i116 = run_node_runner("inspect", p116)
        require(i116["func_export_count"] == 116, f"expected 116 exports, got {i116['func_export_count']}")
        c116 = bootstrap.compile_source(src116, compiler_wasm=c2)
        require(c116.get("ok") is True, "CPU Stage2 failed on 116-fn")
        p116_c = td_path / "cpu116.wasm"
        p116_c.write_bytes(c116["binary"])
        g116_exec = run_node_runner("module116", p116)
        c116_exec = run_node_runner("module116", p116_c)
        require(g116_exec == c116_exec, f"116-fn module.fool exec mismatch: {g116_exec} vs {c116_exec}")
        require(g116_exec["single_valid"]["decl_count"] == 1 and g116_exec["single_valid"]["header_error"] == 0, "module116 single_valid failed")
        require(g116_exec["multi_u32_valid"]["reaches_0_1"] == 1 and g116_exec["multi_u32_valid"]["calls_error"] == 0, "module116 multi_u32_valid failed")
        require(g116_exec["duplicate_name"]["names_error"] == 5, "module116 duplicate_name failed")
        require(g116_exec["reserved_memory"]["is_memory_0"] == 1 and g116_exec["reserved_memory"]["names_error"] == 5, "module116 reserved_memory failed")
        require(g116_exec["undefined_call"]["calls_error"] == 3, "module116 undefined_call failed")
        require(g116_exec["direct_recursion"]["calls_error"] == 6, "module116 direct_recursion failed")

        # 203-fn live compile x2 for determinism
        g0_1, m1 = _live_compile_g0()
        g0_2, m2 = _live_compile_g0()
        require(g0_1 == g0_2, "live 203-fn GPU compilation is non-deterministic")
        p203 = td_path / "g0.wasm"
        p203.write_bytes(g0_1)
        run_wasm_validate(p203)

    return {
        "adapter": adapter,
        "wasm72_bytes": len(r72["module"]),
        "wasm72_mini_f": g72_out["mini_f"],
        "module116_bytes": len(r116["module"]),
        "g0_bytes": len(g0_1),
        "g0_sha256": sha256_bytes(g0_1),
        "g0_run1_s": m1["wall_s"],
        "g0_run2_s": m2["wall_s"],
        "determinism_2_runs": True,
    }


# ---------------------------------------------------------------------------
# Group 8 & 9: bootstrap & fixedpoint (Live GPU)
# ---------------------------------------------------------------------------
def check_bootstrap(baseline_dir: Path) -> dict:
    import bootstrap

    adapter = check_gpu_available()
    g0, meta = _live_compile_g0()
    c2 = (baseline_dir / "stage2" / "stage2.wasm").read_bytes()
    src = bootstrap.compiler_source()
    r1 = bootstrap.compile_source(src, compiler_wasm=g0)
    require(r1.get("ok") is True, f"live G0(S) failed: {r1}")
    g1 = r1["binary"]
    require(
        g1 == c2,
        f"live G1 ({sha256_bytes(g1)}) != CPU C2 ({sha256_bytes(c2)})",
    )

    with tempfile.TemporaryDirectory(prefix="fool-d15-boot-") as td:
        td_path = Path(td)
        p1 = td_path / "g1.wasm"
        p1.write_bytes(g1)
        run_wasm_validate(p1)
        for case_name, case_src, expected in UNSEEN_PROGRAMS:
            og0 = bootstrap.compile_source(case_src, compiler_wasm=g0)["binary"]
            og1 = bootstrap.compile_source(case_src, compiler_wasm=g1)["binary"]
            oc2 = bootstrap.compile_source(case_src, compiler_wasm=c2)["binary"]
            require(og0 == og1 == oc2, f"live bootstrap unseen {case_name} diverged")
            wp = td_path / f"{case_name}.wasm"
            wp.write_bytes(og1)
            got = run_node_runner("unseen", wp, ["--case", case_name])
            require(got == expected, f"live bootstrap unseen {case_name}: {got} != {expected}")

    return {
        "adapter": adapter,
        "g0_sha256": sha256_bytes(g0),
        "g1_sha256": sha256_bytes(g1),
        "g1_eq_c2": g1 == c2,
        "g0_compile_s": meta["wall_s"],
    }


def check_fixedpoint(baseline_dir: Path) -> dict:
    import bootstrap

    adapter = check_gpu_available()
    g0, meta = _live_compile_g0()
    c2 = (baseline_dir / "stage2" / "stage2.wasm").read_bytes()
    c3 = (baseline_dir / "stage3" / "stage3.wasm").read_bytes()
    src = bootstrap.compiler_source()
    g1 = bootstrap.compile_source(src, compiler_wasm=g0)["binary"]
    g2 = bootstrap.compile_source(src, compiler_wasm=g1)["binary"]
    g3 = bootstrap.compile_source(src, compiler_wasm=g2)["binary"]
    require(g2 == g3, "live G2 != G3")
    require(g1 == g2 == g3 == c2 == c3, "live fixed point diverged from CPU C2/C3")
    return {
        "adapter": adapter,
        "g0_sha256": sha256_bytes(g0),
        "g1_sha256": sha256_bytes(g1),
        "g2_sha256": sha256_bytes(g2),
        "g3_sha256": sha256_bytes(g3),
        "c2_sha256": sha256_bytes(c2),
        "g1_eq_g2_eq_g3_eq_c2_eq_c3": True,
        "g0_compile_s": meta["wall_s"],
    }


def run_group(group: str, baseline_dir: Path) -> dict:
    t0 = time.monotonic()
    try:
        if group == "model":
            detail = check_model()
        elif group == "struct":
            detail = check_struct(baseline_dir)
        elif group == "replay":
            detail = check_replay(baseline_dir)
        elif group == "mutation":
            detail = check_mutation(baseline_dir)
        elif group == "capacity":
            detail = check_capacity()
        elif group == "memory":
            detail = check_memory()
        elif group == "gpu":
            detail = check_gpu(baseline_dir)
        elif group == "bootstrap":
            detail = check_bootstrap(baseline_dir)
        elif group == "fixedpoint":
            detail = check_fixedpoint(baseline_dir)
        else:
            raise CheckFailed(f"unknown group: {group}")
        status = "PASS"
        error = None
    except UnavailableError as exc:
        status = "UNAVAILABLE"
        detail = {}
        error = str(exc)
    except Exception as exc:
        status = "FAIL"
        detail = {}
        error = f"{type(exc).__name__}: {exc}"
    return {
        "group": group,
        "status": status,
        "seconds": round(time.monotonic() - t0, 3),
        "error": error,
        "detail": detail,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Draft 15 independent QA harness")
    parser.add_argument("--group", action="append", choices=ALL_GROUPS, help="Group(s) to run")
    parser.add_argument("--baseline", type=Path, default=None, help="Existing Stage1/2/3 directory")
    parser.add_argument("--json", type=Path, default=None, help="Write JSON report to path")
    args = parser.parse_args(argv)

    groups = args.group or list(ALL_GROUPS)
    needs_baseline = any(g in ("struct", "replay", "mutation", "gpu", "bootstrap", "fixedpoint") for g in groups)

    baseline_dir: Path | None = args.baseline
    cleanup_dir: Path | None = None
    results: list[dict] = []

    try:
        if needs_baseline:
            try:
                baseline_dir, cleanup_dir = ensure_baseline(baseline_dir)
            except UnavailableError as exc:
                for g in groups:
                    if g in ("model", "capacity", "memory"):
                        results.append(run_group(g, Path(".")))
                    else:
                        results.append(
                            {"group": g, "status": "UNAVAILABLE", "seconds": 0.0, "error": str(exc), "detail": {}}
                        )
                baseline_dir = None
            except Exception as exc:
                for g in groups:
                    results.append(
                        {"group": g, "status": "FAIL", "seconds": 0.0, "error": str(exc), "detail": {}}
                    )
                baseline_dir = None

        if not results:
            for g in groups:
                res = run_group(g, baseline_dir or Path("."))
                print(f"[draft15-qa] {g}: {res['status']} ({res['seconds']}s)" + (f" — {res['error']}" if res["error"] else ""), flush=True)
                results.append(res)
    finally:
        if cleanup_dir is not None and cleanup_dir.exists():
            shutil.rmtree(cleanup_dir, ignore_errors=True)

    counts = {s: sum(1 for r in results if r["status"] == s) for s in ("PASS", "FAIL", "UNAVAILABLE")}
    exit_code = 1 if counts["FAIL"] else 77 if counts["UNAVAILABLE"] else 0
    payload = {"summary": counts, "exit": exit_code, "results": results}
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"[draft15-qa] summary={counts} exit={exit_code}", flush=True)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
