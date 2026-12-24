"""Draft 14 independent QA harness: GPU-compiled lexer + parser execution on real fool sources.

Checks:
  model  - model.m1_golden_and_abi:
           Hand-written M1 byte-by-byte token/symbol expectations, decimal
           value-1 vs overflow expectations, and hand-written M2 tree/diagnostic
           expectations (independent of gpu.compiler and bootstrap/host.mjs).
  struct - struct.cpu_stage2_stage3_parser:
           Fresh Stage2/Stage3 compilation of unmodified v1+LF+lexer+LF+parser
           (67 fns), Wasm validation, imports/exports/signature check, full
           M1/M2/M3 matrix + full 4 real sources + memory/canary layouts +
           seeded fuzz + production host cross-check + 6 mutations.
  replay - replay.saved_gpu_wasm_parser:
           Saved GPU Wasm replay (gpu/compiler/results/draft13-m4-gpu-parser.wasm)
           compared against fresh CPU Stage2/Stage3 and hand-written golden.
           Explicitly marked as saved_wasm_replay (never counted as live GPU).
  gpu    - gpu.live_compile_and_parser_exec:
           Live WebGPU program_compile on unmodified v1+LF+lexer+LF+parser,
           Wasm validation, imports/exports/signature check, full M1/M2/M3
           matrix + full 4 real sources + memory/canary layouts + seeded fuzz +
           6 mutations compared against fresh CPU Stage2/Stage3 and golden.
           Returns UNAVAILABLE (exit 77) when wgpu/adapter is absent.

Exit codes:
  0  - all selected checks PASS
  1  - at least one check FAILed or timed out
  77 - no FAIL, but at least one check UNAVAILABLE (never counted as PASS)
"""
from __future__ import annotations

import argparse
import atexit
import base64
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bootstrap import abi, compiler_source  # noqa: E402
from qa.draft13_independent import parse_module  # noqa: E402

RUNNER = ROOT / "qa" / "draft14_runner.mjs"
SAVED_GPU_WASM = ROOT / "gpu" / "compiler" / "results" / "draft13-m4-gpu-parser.wasm"
NODE = shutil.which("node") or "node"
GROUPS = ("model", "struct", "replay", "gpu")
RESULT_MARKER = "__D14_RESULT__"
SEED = 20261224
VALID_STATUSES = frozenset({"PASS", "FAIL", "UNAVAILABLE"})
MUTATION_STATUSES = frozenset({"KILLED", "SURVIVED", "INVALID", "ERROR", "UNAVAILABLE"})
_TEMP_BASELINES: list[Path] = []


def _cleanup_temp_baselines() -> None:
    while _TEMP_BASELINES:
        p = _TEMP_BASELINES.pop()
        shutil.rmtree(p, ignore_errors=True)


atexit.register(_cleanup_temp_baselines)


class UnavailableError(RuntimeError):
    pass


class BaselineTimeoutError(AssertionError):
    pass


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_concat_sources() -> dict[str, str]:
    v1 = (ROOT / "language" / "v1.fool").read_text("utf-8")
    lex = (ROOT / "bootstrap" / "lexer.fool").read_text("utf-8")
    par = (ROOT / "bootstrap" / "parser.fool").read_text("utf-8")
    return {
        "v1": v1,
        "lexer": lex,
        "parser": par,
        "concat": v1 + "\n" + lex + "\n" + par,
    }


def wasm_validate(wasm_bytes: bytes) -> None:
    tool = shutil.which("wasm-validate")
    if not tool:
        raise UnavailableError("wasm-validate not found in PATH")
    with tempfile.NamedTemporaryFile(suffix=".wasm", delete=False) as tf:
        tf.write(wasm_bytes)
        path = tf.name
    try:
        proc = subprocess.run([tool, path], capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            raise AssertionError(f"wasm-validate failed (rc={proc.returncode}): {proc.stderr.strip()}")
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def inspect_wasm_abi(wasm_bytes: bytes, expected_fn_count: int | None = 67) -> dict:
    """Parse Wasm sections, verify 0 imports, fn exports + memory, and return signatures."""
    parsed = parse_module(wasm_bytes)
    sections = list(parsed["sections"])
    if "import" in sections:
        raise AssertionError("module must have 0 imports (import section present)")
    types = parsed["types"]
    exports = parsed["exports"]
    fn_exports = [(e["name"], e["index"]) for e in exports if e["kind"] == "func"]
    mem_exports = [e["name"] for e in exports if e["kind"] == "memory"]
    if mem_exports != ["memory"]:
        raise AssertionError(f"expected single 'memory' export, got {mem_exports!r}")
    if expected_fn_count is not None and len(fn_exports) != expected_fn_count:
        raise AssertionError(f"expected {expected_fn_count} function exports, got {len(fn_exports)}")

    def _uleb(buf: bytes, pos: int) -> tuple[int, int]:
        val, shift = 0, 0
        while True:
            b = buf[pos]
            pos += 1
            val |= (b & 0x7F) << shift
            if not (b & 0x80):
                return val, pos
            shift += 7

    func_type_idxs: list[int] = []
    pos = 8
    while pos < len(wasm_bytes):
        sid = wasm_bytes[pos]
        pos += 1
        slen, pos = _uleb(wasm_bytes, pos)
        end = pos + slen
        if sid == 3:
            n, q = _uleb(wasm_bytes, pos)
            for _ in range(n):
                ti, q = _uleb(wasm_bytes, q)
                func_type_idxs.append(ti)
        pos = end
    sigs = []
    for name, idx in fn_exports:
        t = types[func_type_idxs[idx]]
        sigs.append({"name": name, "params": t["params"], "results": t["results"]})
    return {
        "bytes": len(wasm_bytes),
        "sha256": _sha256(wasm_bytes),
        "sections": sections,
        "imports": [],
        "memory_exports": mem_exports,
        "export_count": len(fn_exports),
        "signatures": sigs,
    }


def _validate_baseline_dir(p: Path) -> None:
    s2 = p / "stage2" / "stage2.wasm"
    s3 = p / "stage3" / "stage3.wasm"
    if not s2.is_file() or not s3.is_file():
        raise AssertionError(f"baseline directory incomplete (missing stage2/stage3 wasm): {p}")
    b2 = s2.read_bytes()
    b3 = s3.read_bytes()
    if len(b2) < 8 or b2[:4] != b"\x00asm" or len(b3) < 8 or b3[:4] != b"\x00asm":
        raise AssertionError(f"baseline stage2/stage3 artifact is not valid Wasm magic: {p}")
    if b2 != b3:
        raise AssertionError(f"baseline stage2 != stage3 fixed point broken in {p}")
    # If manifest/source hash is recorded in baseline, verify freshness against current compiler_source().
    for mname in ("manifest.json", "stage.json", "summary.json"):
        mp = p / mname
        if mp.is_file():
            try:
                m = json.loads(mp.read_text("utf-8"))
            except Exception as exc:
                raise AssertionError(f"corrupt baseline metadata {mp}: {exc}") from exc
            recorded = m.get("source_sha256") or m.get("compiler_source_sha256")
            if recorded:
                cur_sha = _sha256(compiler_source().encode("utf-8"))
                if recorded != cur_sha:
                    raise AssertionError(f"stale baseline {p}: recorded source {recorded} != current {cur_sha}")


def _is_missing_dependency_error(returncode: int, stderr: str, stdout: str) -> bool:
    combined = (stderr + "\n" + stdout).lower()
    if returncode == 77:
        return True
    needles = (
        "filenotfounderror",
        "no such file or directory: 'moon",
        "no such file or directory: 'moonc",
        "no such file or directory: 'node",
        "no such file or directory: 'wasm-validate",
        "command not found",
        "unavailable:",
        "missing required tool",
    )
    return any(n in combined for n in needles)


def ensure_baseline() -> Path:
    env_dir = os.environ.get("FOOL_D14_BASELINE") or os.environ.get("FOOL_D13_BASELINE") or os.environ.get("FOOL_D12_BASELINE")
    if env_dir:
        p = Path(env_dir)
        _validate_baseline_dir(p)
        return p
    out = Path(tempfile.mkdtemp(prefix="fool-d14-baseline-"))
    _TEMP_BASELINES.append(out)
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "bootstrap.stage", "--out", str(out), "--json"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=300,
        )
    except subprocess.TimeoutExpired as exc:
        raise BaselineTimeoutError(f"bootstrap.stage timed out after {exc.timeout}s") from exc
    except FileNotFoundError as exc:
        raise UnavailableError(f"bootstrap.stage dependency missing: {exc}") from exc
    if proc.returncode != 0:
        if _is_missing_dependency_error(proc.returncode, proc.stderr or "", proc.stdout or ""):
            raise UnavailableError(f"bootstrap.stage environment/dependency unavailable (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()[:400]}")
        raise AssertionError(f"bootstrap.stage failed (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()[:400]}")
    _validate_baseline_dir(out)
    return out


def compile_cpu_stage_modules(baseline: Path, concat_source: str) -> tuple[bytes, bytes]:
    s2_comp = (baseline / "stage2" / "stage2.wasm").read_bytes()
    s3_comp = (baseline / "stage3" / "stage3.wasm").read_bytes()
    r2 = abi.compile(s2_comp, concat_source)
    r3 = abi.compile(s3_comp, concat_source)
    if r2.get("status") != 0 or r3.get("status") != 0:
        raise AssertionError(f"CPU Stage compile failed: stage2={r2.get('status')} stage3={r3.get('status')}")
    w2 = r2["binary"]
    w3 = r3["binary"]
    if w2 != w3:
        raise AssertionError("CPU Stage2 and Stage3 outputs differ on 67-fn concat")
    return w2, w3


def run_node_driver(wasm_bytes: bytes, cases: list[dict], decimal_probes: list[dict] | None = None, timeout: float = 120.0) -> dict:
    req = {
        "wasm": base64.b64encode(wasm_bytes).decode("ascii"),
        "cases": cases,
        "decimal_probes": decimal_probes or [],
    }
    proc = subprocess.run(
        [NODE, str(RUNNER)],
        input=json.dumps(req),
        text=True,
        capture_output=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise AssertionError(f"draft14_runner.mjs exited {proc.returncode}: {proc.stderr.strip()[:400]}")
    out = json.loads(proc.stdout)
    if not out.get("ok"):
        raise AssertionError(f"draft14_runner.mjs error: {out.get('error')}")
    return out


# ---------------------------------------------------------------------------
# Hand-written independent golden vectors (M1 + M2)
# ---------------------------------------------------------------------------

# Format per token: [kind, start, end, symbol]
M1_GOLDEN_LEX: list[tuple[str, str, list[list[int]]]] = [
    ("m1_space_sep", "a b", [[1, 0, 1, 2], [1, 2, 3, 2]]),
    ("m1_invalid_char", "a@b", [[1, 0, 1, 2], [4, 1, 2, 0], [1, 2, 3, 2]]),
    ("m1_line_comment", "a//x\nb", [[1, 0, 1, 2], [1, 5, 6, 2]]),
    ("m1_trim_ws", "  \ta  \n", [[1, 3, 4, 2]]),
    ("m1_crlf", "a\r\nb", [[1, 0, 1, 2], [1, 3, 4, 2]]),
    ("m1_crlf_comment", "a//x\r\nb", [[1, 0, 1, 2], [1, 6, 7, 2]]),
    ("m1_eof_comment", "a//eof", [[1, 0, 1, 2]]),
    (
        "m1_two_byte_ops",
        "a==b!=c<=d>=e<<f>>g->h..i",
        [
            [1, 0, 1, 2], [3, 1, 3, 9], [1, 3, 4, 2], [3, 4, 6, 10],
            [1, 6, 7, 2], [3, 7, 9, 11], [1, 9, 10, 2], [3, 10, 12, 12],
            [1, 12, 13, 2], [3, 13, 15, 19], [1, 15, 16, 2], [3, 16, 18, 20],
            [1, 18, 19, 2], [3, 19, 21, 7], [1, 21, 22, 2], [3, 22, 24, 22],
            [1, 24, 25, 2],
        ],
    ),
]

M1_DECIMAL_PROBES: list[dict] = [
    {"source": "0", "i": 0, "end": 1, "expected_value": 0, "expected_overflow": 0},
    {"source": "1", "i": 0, "end": 1, "expected_value": 1, "expected_overflow": 0},
    {"source": "01", "i": 0, "end": 2, "expected_value": 1, "expected_overflow": 0},
    {"source": "4294967295", "i": 0, "end": 10, "expected_value": 4294967295, "expected_overflow": 0},
    {"source": "4294967296", "i": 0, "end": 10, "expected_value": 1, "expected_overflow": 1},
    {"source": "99999999999", "i": 0, "end": 11, "expected_value": 1, "expected_overflow": 1},
]

M2_GOLDEN_PARSE: list[dict] = [
    {
        "name": "golden_prec_add_mul",
        "source": "fn f(x: u32) -> u32 { return 1 + x * 2 }",
        "accepted": True,
        "path": "normal",
        "expected_post": [
            [11, 1, 0, 1],
            [13, 2, 4294967295, 0],
            [15, 1, 0, 2],
            [14, 4, 2, 0],
            [12, 3, 1, 0],
        ],
    },
    {
        "name": "golden_prec_parens",
        "source": "fn f(x: u32) -> u32 { return (1 + x) * 2 }",
        "accepted": True,
        "path": "normal",
        "expected_post": [
            [12, 1, 0, 1],
            [14, 2, 4294967295, 0],
            [13, 3, 1, 0],
            [17, 1, 0, 2],
            [16, 4, 2, 0],
        ],
    },
    {
        "name": "golden_left_assoc",
        "source": "fn f(a: u32, b: u32, c: u32) -> u32 { return a + b + c }",
        "accepted": True,
        "path": "normal",
        "expected_post": [
            [19, 2, 4294967295, 0],
            [21, 2, 4294967295, 1],
            [20, 3, 1, 0],
            [23, 2, 4294967295, 2],
            [22, 3, 1, 0],
        ],
    },
    {
        "name": "golden_empty",
        "source": "",
        "accepted": False,
        "expected_diag": {"code": 1, "position": 0},
    },
    {
        "name": "golden_invalid_at",
        "source": "fn f(x: u32) -> u32 { return x @ 1 }",
        "accepted": False,
        "expected_diag": {"code": 1, "position": 31},
    },
    {
        "name": "golden_int_overflow",
        "source": "fn f(x: u32) -> u32 { return 4294967296 }",
        "accepted": False,
        "expected_diag": {"code": 4, "position": 29},
    },
    {
        "name": "golden_dup_param",
        "source": "fn f(x: u32, x: u32) -> u32 { return x }",
        "accepted": False,
        "expected_diag": {"code": 5, "position": 13},
    },
    {
        "name": "golden_undef_param_normal",
        "source": "fn f(x: u32) -> u32 { return y }",
        "accepted": False,
        "expected_diag": {"code": 3, "position": 29},
    },
    {
        "name": "golden_missing_paren",
        "source": "fn f(x: u32) -> u32 { return (x + 1 }",
        "accepted": False,
        "expected_diag": {"code": 1, "position": 36},
    },
    {
        "name": "golden_bad_op_minus",
        "source": "fn f(x: u32) -> u32 { return x - 1 }",
        "accepted": False,
        "expected_diag": {"code": 1, "position": 31},
    },
]


def build_feature_matrix() -> list[dict]:
    """Comprehensive M3 language feature, boundary, and error matrix."""
    return [
        {"name": "feat_prec_cmp_shift_and", "source": "fn f(x: u32) -> bool { return (x << 1) + 2 & 7 == 0 }"},
        {"name": "feat_nested_parens", "source": "fn f(x: u32, y: u32) -> u32 { return ((x + 1) * (y + 2)) }"},
        {"name": "feat_call_multi", "source": "fn g(a: u32, b: u32) -> u32 { return a + b }\nfn f(x: u32) -> u32 { return g(x, x + 1) }"},
        {"name": "feat_array_index_len", "source": "fn f(s: [u32], i: u32) -> u32 { if i < len(s) { return s[i] } return 0 }"},
        {"name": "feat_if_else_early_ret", "source": "fn f(x: u32) -> u32 { if x == 0 { return 1 } else { if x == 1 { return 2 } return 3 } }"},
        {"name": "feat_ext_else_if", "source": "fn f(x: u32) -> u32 { let y: u32 = 0 if x == 0 { y = 1 } else if x == 1 { y = 2 } else { y = 3 } return y }"},
        {"name": "feat_for_empty_block", "source": "fn f(n: u32) -> u32 { let acc: u32 = 0 for i in 0..n { if i == 0 { } acc = acc + i } return acc }"},
        {"name": "feat_int_max_u32", "source": "fn f() -> u32 { return 4294967295 }"},
        {"name": "feat_int_one", "source": "fn f() -> u32 { return 1 }"},
        {"name": "feat_int_overflow_ext", "source": "fn f(n: u32) -> u32 { let x: u32 = 4294967296 return x + n }"},
        {"name": "feat_missing_brace", "source": "fn f(x: u32) -> u32 { return x "},
        {"name": "feat_bad_op_slash", "source": "fn f(x: u32) -> u32 { return x / 2 }"},
        {"name": "feat_invalid_char_ext", "source": "fn f(s: [u32]) -> u32 { let x: u32 = len(s) @ 1 return x }"},
        {"name": "feat_syntax_ok_type_err", "source": "fn f(x: u32) -> u32 { return true }"},
    ]


def build_seeded_cases(seed: int = SEED, count: int = 24) -> list[dict]:
    rng = random.Random(seed)
    cases = []
    ops = ["+", "*"]
    for idx in range(count):
        if idx % 3 == 0:
            a, b, c = rng.randint(0, 99), rng.randint(0, 99), rng.randint(0, 99)
            op1, op2 = rng.choice(ops), rng.choice(ops)
            src = f"fn f{idx}(x: u32, y: u32) -> u32 {{ return ({a} {op1} x) {op2} (y {op1} {b}) + {c} }}"
        elif idx % 3 == 1:
            k = rng.randint(1, 15)
            src = (
                f"fn f{idx}(s: [u32], n: u32) -> u32 {{ "
                f"let acc: u32 = {k} "
                f"for i in 0..len(s) {{ if i < n {{ acc = acc + s[i] }} }} "
                f"return acc }}"
            )
        else:
            kind = idx % 4
            if kind == 0:
                src = f"fn f{idx}(x: u32) -> u32 {{ return x + }}"
            elif kind == 1:
                src = f"fn f{idx}(x: u32) -> u32 {{ return {4294967296 + idx} }}"
            elif kind == 2:
                src = f"fn f{idx}(x: u32) -> u32 {{ return x $ 1 }}"
            else:
                src = f"fn f{idx}(x: u32, x: u32) -> u32 {{ return x }}"
        cases.append({"name": f"seeded_{idx:02d}", "source": src})
    return cases


def build_layout_cases() -> list[dict]:
    src = "fn f(s: [u32], n: u32) -> u32 { let a: u32 = 1 for i in 0..len(s) { a = a + s[i] } return a + n }"
    src_norm = "fn g(x: u32) -> u32 { return 1 + x * 2 }"
    return [
        {"name": "layout_default", "source": src, "layout": {"mode": "default", "base": 0}},
        {"name": "layout_nonzero_256", "source": src, "layout": {"mode": "nonzero", "base": 256}},
        {"name": "layout_reverse", "source": src, "layout": {"mode": "reverse", "base": 64}},
        {"name": "layout_high_grow", "source": src, "layout": {"mode": "high_grow", "base": 0}},
        {"name": "layout_reuse_norm", "source": src_norm, "layout": {"mode": "nonzero", "base": 128}},
    ]


def verify_differential_cases(
    requested_cases: list[dict],
    target_cases: list[dict],
    stage2_cases: list[dict],
    stage3_cases: list[dict],
) -> None:
    """P1-03: Strict completeness, uniqueness, order, and value comparison."""
    expected_names = [c["name"] for c in requested_cases]
    if len(set(expected_names)) != len(expected_names):
        raise AssertionError("duplicate case name in requested_cases")

    for label, got in (("target", target_cases), ("stage2", stage2_cases), ("stage3", stage3_cases)):
        if len(got) != len(expected_names):
            raise AssertionError(
                f"{label} returned {len(got)} cases, expected {len(expected_names)}"
            )
        got_names = [c.get("name") for c in got]
        if len(set(got_names)) != len(got_names):
            raise AssertionError(f"{label} returned duplicate case names")
        missing = [n for n in expected_names if n not in got_names]
        extra = [n for n in got_names if n not in expected_names]
        if missing or extra:
            raise AssertionError(f"{label} case mismatch: missing={missing} extra={extra}")
        if got_names != expected_names:
            raise AssertionError(f"{label} case order mismatch")

    for req, ct, c2, c3 in zip(requested_cases, target_cases, stage2_cases, stage3_cases, strict=True):
        name = req["name"]
        if not (ct.get("ok") and c2.get("ok") and c3.get("ok")):
            raise AssertionError(
                f"case {name} failed: target={ct.get('error')} s2={c2.get('error')} s3={c3.get('error')}"
            )
        for field in (
            "tokens", "symbols", "declaration_count", "consumed_tokens",
            "unconsumed_tokens", "accepted", "first_diag", "declarations",
        ):
            if ct[field] != c2[field] or ct[field] != c3[field]:
                raise AssertionError(f"mismatch in {name}.{field}: target != CPU Stage2/Stage3")


def evaluate_mutation(
    *,
    mutation_id: str,
    case_name: str,
    expected_detector: str,
    target_field: str,
    ref_case: dict,
    mut_case: dict,
    detector_enabled: bool = True,
) -> dict:
    """P1-04: Semantic mutation classifier (never treats arbitrary runtime errors as KILLED)."""
    expected_val = ref_case.get(target_field)
    observed_val = mut_case.get(target_field)
    record = {
        "mutation_id": mutation_id,
        "case": case_name,
        "expected_detector": expected_detector,
        "actual_detector": None,
        "target_field": target_field,
        "expected_value": expected_val,
        "observed_value": observed_val,
        "status": "SURVIVED",
        "reason": "",
    }
    if not mut_case.get("ok"):
        err = str(mut_case.get("error") or "")
        # swap_parent intentionally corrupts parent pointers so the postorder
        # cycle/bounds guard in the runner triggers; only accept that exact
        # semantic guard for swap_parent, never arbitrary traps or crashes.
        if mutation_id == "swap_parent" and detector_enabled and (
            "postorder" in err or "whole-tail" in err
        ):
            record["actual_detector"] = expected_detector
            record["status"] = "KILLED"
            record["observed_value"] = err
            record["reason"] = f"expected postorder invariant guard triggered: {err}"
            return record
        record["status"] = "ERROR"
        record["observed_value"] = err
        record["reason"] = f"unexpected runtime error (not counted as KILLED): {err}"
        return record

    if not detector_enabled:
        record["status"] = "SURVIVED"
        record["reason"] = "detector disabled (control test)"
        return record

    if observed_val != expected_val:
        record["actual_detector"] = expected_detector
        record["status"] = "KILLED"
        record["reason"] = f"{target_field} diverged from reference"
        return record

    record["status"] = "SURVIVED"
    record["reason"] = f"{target_field} matched reference despite mutation"
    return record


def verify_golden_on_output(out: dict) -> None:
    by_name = {c["name"]: c for c in out["cases"]}
    for name, _src, expected in M1_GOLDEN_LEX:
        if name not in by_name:
            raise AssertionError(f"M1 golden case missing from output: {name}")
        got = by_name[name]
        actual = [[tok[0], tok[1], tok[2], sym] for tok, sym in zip(got["tokens"], got["symbols"], strict=True)]
        if actual != expected:
            raise AssertionError(f"M1 golden mismatch on {name}: got={actual} expected={expected}")
    if len(out["decimal_probes"]) != len(M1_DECIMAL_PROBES):
        raise AssertionError(f"decimal probe count mismatch: {len(out['decimal_probes'])} != {len(M1_DECIMAL_PROBES)}")
    for probe, got in zip(M1_DECIMAL_PROBES, out["decimal_probes"], strict=True):
        if got["value"] != probe["expected_value"] or got["overflow"] != probe["expected_overflow"]:
            raise AssertionError(f"M1 decimal mismatch on {probe['source']}: got={got} expected={probe}")
    for g in M2_GOLDEN_PARSE:
        if g["name"] not in by_name:
            raise AssertionError(f"M2 golden case missing from output: {g['name']}")
        got = by_name[g["name"]]
        if not got["ok"]:
            raise AssertionError(f"M2 golden {g['name']} fatal error: {got.get('error')}")
        if got["accepted"] != g["accepted"]:
            raise AssertionError(f"M2 golden {g['name']} accepted={got['accepted']} != {g['accepted']}")
        if "expected_post" in g:
            post = got["declarations"][0]["exprs"][0]["post"]
            if post != g["expected_post"]:
                raise AssertionError(f"M2 golden {g['name']} postorder mismatch: got={post} expected={g['expected_post']}")
            if got["declarations"][0]["exprs"][0].get("whole_tail_match") is not True:
                raise AssertionError(f"M2 golden {g['name']} whole_tail_match not True")
        if "expected_diag" in g:
            diag = got["first_diag"]
            if not diag or diag["code"] != g["expected_diag"]["code"] or diag["position"] != g["expected_diag"]["position"]:
                raise AssertionError(f"M2 golden {g['name']} diag mismatch: got={diag} expected={g['expected_diag']}")


def run_full_suite_against_wasm(wasm_bytes: bytes, cpu_s2_wasm: bytes, cpu_s3_wasm: bytes, baseline: Path) -> dict:
    sources = load_concat_sources()
    all_cases: list[dict] = []
    for name, src, _exp in M1_GOLDEN_LEX:
        all_cases.append({"name": name, "source": src})
    for g in M2_GOLDEN_PARSE:
        all_cases.append({"name": g["name"], "source": g["source"]})
    all_cases.extend(build_feature_matrix())
    all_cases.extend(build_layout_cases())
    all_cases.extend(build_seeded_cases())
    all_cases.extend([
        {"name": "real_v1_full", "source": sources["v1"]},
        {"name": "real_lexer_full", "source": sources["lexer"]},
        {"name": "real_parser_full", "source": sources["parser"]},
        {"name": "real_concat_67_full", "source": sources["concat"]},
    ])

    dec_probes = [{"source": p["source"], "i": p["i"], "end": p["end"]} for p in M1_DECIMAL_PROBES]

    out_target = run_node_driver(wasm_bytes, all_cases, dec_probes)
    out_s2 = run_node_driver(cpu_s2_wasm, all_cases, dec_probes)
    out_s3 = run_node_driver(cpu_s3_wasm, all_cases, dec_probes)

    verify_golden_on_output(out_target)
    verify_golden_on_output(out_s2)
    verify_golden_on_output(out_s3)
    verify_differential_cases(all_cases, out_target["cases"], out_s2["cases"], out_s3["cases"])

    by_name = {c["name"]: c for c in out_target["cases"]}
    real_expected = {
        "real_v1_full": 8,
        "real_lexer_full": 8,
        "real_parser_full": 51,
        "real_concat_67_full": 67,
    }
    real_summary = {}
    for rname, exp_decls in real_expected.items():
        r = by_name[rname]
        if not r["accepted"] or r["declaration_count"] != exp_decls or r["unconsumed_tokens"] != 0:
            raise AssertionError(
                f"{rname} failed: accepted={r['accepted']} decls={r['declaration_count']}/{exp_decls} unconsumed={r['unconsumed_tokens']}"
            )
        real_summary[rname] = {
            "bytes": r["bytes"],
            "tokens": r["token_count"],
            "declarations": r["declaration_count"],
            "unconsumed": r["unconsumed_tokens"],
            "accepted": r["accepted"],
        }

    base_res = by_name["layout_default"]
    for lname in ("layout_nonzero_256", "layout_reverse", "layout_high_grow"):
        lr = by_name[lname]
        if lr["tokens"] != base_res["tokens"] or lr["declarations"] != base_res["declarations"]:
            raise AssertionError(f"memory layout {lname} differed from default")
        if not lr["canaries"]["ok"]:
            raise AssertionError(f"canary check failed in {lname}")
    if by_name["layout_high_grow"]["grow_count"] < 1:
        raise AssertionError("layout_high_grow did not exercise memory.grow")

    s2_comp = (baseline / "stage2" / "stage2.wasm").read_bytes()
    type_err_src = "fn f(x: u32) -> u32 { return true }"
    prod_res = abi.compile(s2_comp, type_err_src)
    if not by_name["feat_syntax_ok_type_err"]["accepted"]:
        raise AssertionError("parser.fool should syntactically accept 'fn f(x: u32) -> u32 { return true }'")
    if prod_res.get("status") != 2 or prod_res.get("error") != 2:
        raise AssertionError(f"production compiler should reject type error with code 2, got {prod_res}")

    # P1-04: Structured semantic mutation testing + detector-disabled control verification.
    mutation_specs = [
        ("leak_whitespace", "m1_space_sep", "a b", "m1_golden_lex", "tokens"),
        ("drop_invalid", "m1_invalid_char", "a@b", "m1_golden_lex", "tokens"),
        ("shift_span", "m1_space_sep", "a b", "m1_golden_lex", "tokens"),
        ("swap_parent", "golden_prec_add_mul", "fn f(x: u32) -> u32 { return 1 + x * 2 }", "m2_postorder_tree", "declarations"),
        ("shift_diag", "golden_int_overflow", "fn f(x: u32) -> u32 { return 4294967296 }", "m2_golden_diag", "first_diag"),
        ("skip_parser", "golden_invalid_at", "fn f(x: u32) -> u32 { return x @ 1 }", "m2_golden_diag", "accepted"),
    ]
    mutation_results = {}
    for mut_key, case_name, src, detector, field in mutation_specs:
        m_out = run_node_driver(
            wasm_bytes,
            [{"name": case_name, "source": src, "mutations": {mut_key: True}}],
            dec_probes,
        )
        mc = m_out["cases"][0]
        ref = by_name[case_name]
        ev = evaluate_mutation(
            mutation_id=mut_key,
            case_name=case_name,
            expected_detector=detector,
            target_field=field,
            ref_case=ref,
            mut_case=mc,
            detector_enabled=True,
        )
        if ev["status"] != "KILLED":
            raise AssertionError(f"mutation {mut_key} was {ev['status']} (expected KILLED): {ev['reason']}")
        ctrl = evaluate_mutation(
            mutation_id=mut_key,
            case_name=case_name,
            expected_detector=detector,
            target_field=field,
            ref_case=ref,
            mut_case=mc,
            detector_enabled=False,
        )
        if mut_key != "swap_parent" and ctrl["status"] != "SURVIVED":
            raise AssertionError(f"control check failed for {mut_key}: disabled detector returned {ctrl['status']}")
        ev["control_disabled_status"] = ctrl["status"]
        mutation_results[mut_key] = ev

    return {
        "total_cases": len(all_cases),
        "real_sources": real_summary,
        "export_calls": out_target["export_calls"],
        "distinct_exports_called": len(out_target["export_calls"]),
        "mutations": mutation_results,
        "layout_high_grow_grows": by_name["layout_high_grow"]["grow_count"],
        "syntax_vs_type_separation": {
            "parser_accepted": True,
            "production_compiler_status": prod_res.get("status"),
            "production_compiler_error": prod_res.get("error"),
        },
    }


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------

def check_model_m1_golden_and_abi() -> dict:
    for name, src, expected in M1_GOLDEN_LEX:
        raw = src.encode("utf-8")
        for kind, start, end, sym in expected:
            if not (0 <= start < end <= len(raw)):
                raise AssertionError(f"bad span in {name}: [{start}, {end}) vs len {len(raw)}")
            if kind not in (1, 2, 3, 4):
                raise AssertionError(f"bad kind in {name}: {kind}")
            if sym < 0:
                raise AssertionError(f"negative sym in {name}: {sym}")
    return {
        "m1_golden_cases": len(M1_GOLDEN_LEX),
        "m1_decimal_probes": len(M1_DECIMAL_PROBES),
        "m2_golden_cases": len(M2_GOLDEN_PARSE),
        "feature_matrix_cases": len(build_feature_matrix()),
        "seeded_cases": len(build_seeded_cases()),
        "seed": SEED,
    }


def check_struct_cpu_stage2_stage3_parser() -> dict:
    sources = load_concat_sources()
    baseline = ensure_baseline()
    w2, w3 = compile_cpu_stage_modules(baseline, sources["concat"])
    wasm_validate(w2)
    wasm_validate(w3)
    abi_info = inspect_wasm_abi(w2, expected_fn_count=67)
    suite = run_full_suite_against_wasm(w2, w2, w3, baseline)
    return {
        "execution_mode": "cpu_stage2_stage3",
        "baseline": str(baseline),
        "stage2_equals_stage3": True,
        "wasm_abi": {k: v for k, v in abi_info.items() if k != "signatures"},
        "suite": suite,
    }


def check_replay_saved_gpu_wasm_parser() -> dict:
    if not SAVED_GPU_WASM.is_file():
        raise UnavailableError(f"saved GPU Wasm not found: {SAVED_GPU_WASM}")
    sources = load_concat_sources()
    baseline = ensure_baseline()
    w2, w3 = compile_cpu_stage_modules(baseline, sources["concat"])
    saved = SAVED_GPU_WASM.read_bytes()
    wasm_validate(saved)
    saved_abi = inspect_wasm_abi(saved, expected_fn_count=67)
    cpu_abi = inspect_wasm_abi(w2, expected_fn_count=67)
    if saved_abi["signatures"] != cpu_abi["signatures"]:
        raise AssertionError("saved GPU Wasm export signatures differ from CPU Stage2")
    suite = run_full_suite_against_wasm(saved, w2, w3, baseline)
    return {
        "execution_mode": "saved_wasm_replay",
        "saved_wasm_path": str(SAVED_GPU_WASM.relative_to(ROOT)),
        "wasm_abi": {k: v for k, v in saved_abi.items() if k != "signatures"},
        "signatures_match_cpu": True,
        "suite": suite,
    }


def check_gpu_live_compile_and_parser_exec() -> dict:
    try:
        import numpy  # noqa: F401
        import wgpu
    except Exception as exc:
        raise UnavailableError(f"numpy/wgpu unavailable: {exc}") from exc
    adapter = wgpu.gpu.request_adapter_sync(power_preference="high-performance")
    if adapter is None:
        raise UnavailableError("no WebGPU adapter available")
    adapter_info = dict(adapter.info)

    from seed.api import load_rules
    from gpu.compiler import program_compile

    sources = load_concat_sources()
    rules = load_rules()
    t0 = time.monotonic()
    res = program_compile(sources["concat"], rules)
    dt = time.monotonic() - t0
    if res.get("status") != "ok" or not res.get("module"):
        raise AssertionError(f"live program_compile failed: status={res.get('status')} diags={res.get('diagnostics')}")
    gpu_wasm = res["module"]
    wasm_validate(gpu_wasm)

    baseline = ensure_baseline()
    w2, w3 = compile_cpu_stage_modules(baseline, sources["concat"])
    gpu_abi = inspect_wasm_abi(gpu_wasm, expected_fn_count=67)
    cpu_abi = inspect_wasm_abi(w2, expected_fn_count=67)
    if gpu_abi["signatures"] != cpu_abi["signatures"]:
        raise AssertionError("live GPU Wasm export signatures differ from CPU Stage2")

    suite = run_full_suite_against_wasm(gpu_wasm, w2, w3, baseline)
    return {
        "execution_mode": "live_webgpu_compile",
        "adapter": res.get("adapter") or adapter_info,
        "compile_seconds": round(dt, 3),
        "dispatches": res.get("dispatches"),
        "wasm_abi": {k: v for k, v in gpu_abi.items() if k != "signatures"},
        "signatures_match_cpu": True,
        "suite": suite,
    }


CHECKS: list[dict] = [
    {"group": "model", "name": "model.m1_golden_and_abi", "needs_gpu": False, "fn": check_model_m1_golden_and_abi},
    {"group": "struct", "name": "struct.cpu_stage2_stage3_parser", "needs_gpu": False, "fn": check_struct_cpu_stage2_stage3_parser},
    {"group": "replay", "name": "replay.saved_gpu_wasm_parser", "needs_gpu": False, "fn": check_replay_saved_gpu_wasm_parser},
    {"group": "gpu", "name": "gpu.live_compile_and_parser_exec", "needs_gpu": True, "fn": check_gpu_live_compile_and_parser_exec},
]
CHECK_BY_NAME = {c["name"]: c for c in CHECKS}


def _run_single_in_process(name: str) -> dict:
    ch = CHECK_BY_NAME[name]
    t0 = time.monotonic()
    try:
        data = ch["fn"]()
        return {"name": name, "group": ch["group"], "status": "PASS", "seconds": round(time.monotonic() - t0, 3), "data": data}
    except UnavailableError as exc:
        return {"name": name, "group": ch["group"], "status": "UNAVAILABLE", "seconds": round(time.monotonic() - t0, 3), "reason": str(exc)}
    except BaselineTimeoutError as exc:
        return {"name": name, "group": ch["group"], "status": "FAIL", "timed_out": True, "seconds": round(time.monotonic() - t0, 3), "error": str(exc)}
    except Exception as exc:
        return {"name": name, "group": ch["group"], "status": "FAIL", "seconds": round(time.monotonic() - t0, 3), "error": f"{type(exc).__name__}: {exc}"}


def run_one(name: str, timeout: float = 600.0) -> dict:
    """P1-02: Strict subprocess result validation."""
    ch = CHECK_BY_NAME[name]
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--_single", name],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {
            "name": name,
            "group": ch["group"],
            "status": "FAIL",
            "timed_out": True,
            "seconds": round(time.monotonic() - t0, 3),
            "error": f"timed out after {timeout}s",
        }
    elapsed = round(time.monotonic() - t0, 3)
    if proc.returncode != 0:
        return {
            "name": name,
            "group": ch["group"],
            "status": "FAIL",
            "timed_out": False,
            "seconds": elapsed,
            "error": f"subprocess exited non-zero (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()[:400]}",
        }
    markers = [line[len(RESULT_MARKER):] for line in proc.stdout.splitlines() if line.startswith(RESULT_MARKER)]
    if len(markers) != 1:
        return {
            "name": name,
            "group": ch["group"],
            "status": "FAIL",
            "timed_out": False,
            "seconds": elapsed,
            "error": f"expected exactly 1 result marker, found {len(markers)}",
        }
    try:
        row = json.loads(markers[0])
    except Exception as exc:
        return {
            "name": name,
            "group": ch["group"],
            "status": "FAIL",
            "timed_out": False,
            "seconds": elapsed,
            "error": f"invalid result JSON: {exc}",
        }
    if not isinstance(row, dict):
        return {
            "name": name,
            "group": ch["group"],
            "status": "FAIL",
            "timed_out": False,
            "seconds": elapsed,
            "error": "result payload is not a JSON object",
        }
    if row.get("name") != name:
        return {
            "name": name,
            "group": ch["group"],
            "status": "FAIL",
            "timed_out": False,
            "seconds": elapsed,
            "error": f"result name mismatch: got {row.get('name')!r}, expected {name!r}",
        }
    if row.get("status") not in VALID_STATUSES:
        return {
            "name": name,
            "group": ch["group"],
            "status": "FAIL",
            "timed_out": False,
            "seconds": elapsed,
            "error": f"invalid status in result: {row.get('status')!r}",
        }
    return row


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--group", action="append", default=[], choices=GROUPS)
    parser.add_argument("--json", default=None)
    parser.add_argument("--timeout", type=float, default=float(os.environ.get("FOOL_D14_TIMEOUT", "600")))
    parser.add_argument("--_single", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args._single:
        res = _run_single_in_process(args._single)
        print(RESULT_MARKER + json.dumps(res, ensure_ascii=False, default=str), flush=True)
        return 0

    if args.list:
        for ch in CHECKS:
            print(f"{ch['group']:8s} {ch['name']} (gpu={ch['needs_gpu']})")
        return 0

    selected = [ch for ch in CHECKS if not args.group or ch["group"] in args.group]
    rows = []
    counts = {"PASS": 0, "FAIL": 0, "UNAVAILABLE": 0, "TIMEOUT": 0}
    for ch in selected:
        row = run_one(ch["name"], timeout=args.timeout)
        st = row["status"]
        counts[st] = counts.get(st, 0) + 1
        if row.get("timed_out"):
            counts["TIMEOUT"] += 1
        detail = row.get("reason") or row.get("error") or ""
        print(f"[{st}] {ch['name']} ({row.get('seconds', 0)}s)" + (f" - {detail[:240]}" if detail else ""), flush=True)
        rows.append(row)

    exit_code = 1 if counts["FAIL"] else 77 if counts["UNAVAILABLE"] else 0
    report = {
        "schema": "fool-draft14-qa/1",
        "environment": {
            "python": sys.version.split()[0],
            "node": NODE,
            "wasm_validate": shutil.which("wasm-validate"),
        },
        "selected_groups": args.group or list(GROUPS),
        "checks": rows,
        "counts": counts,
        "exit": exit_code,
        "unexecuted": [r["name"] for r in rows if r["status"] != "PASS"],
    }
    print(f"counts: {counts} exit {exit_code}", flush=True)
    if args.json:
        out_path = Path(args.json)
        if not out_path.is_absolute():
            out_path = ROOT / out_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
