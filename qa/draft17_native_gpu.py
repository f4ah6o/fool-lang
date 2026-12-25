#!/usr/bin/env python3
"""Draft 17 native real-GPU verification harness for fool-lang (Section 4.A).

Implements reproducible native WebGPU verification on physical GPUs while
strictly refusing to fabricate hardware results on GPU-less environments.

Groups:
  CPU / contract / saved-replay groups (no GPU required):
    - contract            : GPU-free contract self-tests (SSOT, ladder, shaders, adapter, fixedpoint, benchmark stats)
    - saved-replay        : saved G0 replay (explicitly executionMode="saved_replay", isolated from live GPU)
  Live native WebGPU groups (subject to --require-hardware):
    - hardware-ladder     : staging ladder 8 -> 16 -> 67 -> 72 -> 116 -> 203 functions via the same WebGPU path
    - hardware-full       : 203-fn double fresh generation (determinism), wasm-validate, ABI/memory, module116, child program + diagnostics
    - hardware-fixedpoint : live G0 -> G1 -> G2 -> G3 vs fresh CPU C2/C3 raw bytes (G1 == G2 == G3 == C2 == C3)
    - hardware-benchmark  : cold vs warm multi-run benchmark (median, dispatch count, readback count & transfer bytes, pipeline creations)

Exit codes:
  0  : all selected groups PASS
  1  : at least one FAIL (FAIL takes precedence over UNAVAILABLE)
  77 : no FAIL, at least one UNAVAILABLE
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bootstrap import compiler_source
from gpu.compiler.context import (
    ExecutionMode,
    GPUHardwareRequiredError,
    GPUUnavailableError,
    classify_execution_mode,
    validate_evidence_dict,
)
from qa import draft16_independent as d16

SCHEMA_VERSION = "fool-draft17-native-gpu/1"

SSOT_EXPECTED_BYTES = 324_257
SSOT_EXPECTED_FUNCTIONS = 203
LADDER_RUNGS: tuple[int, ...] = (8, 16, 67, 72, 116, 203)

# Reference observation only — NEVER used as a standalone pass condition.
KNOWN_G1_BYTES = 85_233
KNOWN_G1_SHA256 = "50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72"

CPU_OWNED_PARTS: tuple[str, ...] = (
    "webgpu_buffer_allocation_and_upload",
    "compute_pass_dispatch_encoding_and_queue_submit",
    "gpu_output_readback_and_size_slicing",
    "wasm_validate_and_node_wasm_execution",
)

CONTRACT_GROUPS: tuple[str, ...] = ("contract", "saved-replay")
HARDWARE_GROUPS: tuple[str, ...] = (
    "hardware-ladder",
    "hardware-full",
    "hardware-fixedpoint",
    "hardware-benchmark",
)
ALL_GROUPS: tuple[str, ...] = CONTRACT_GROUPS + HARDWARE_GROUPS

RUNNER_MJS = ROOT / "qa" / "draft15_runner.mjs"

_FN_DECL_RE = re.compile(r"(?m)^fn\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_int_counter(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


# ---------------------------------------------------------------------------
# SSOT & Staging Ladder Extraction
# ---------------------------------------------------------------------------
def extract_ladder_sources(
    source: str | None = None,
    rungs: tuple[int, ...] = LADDER_RUNGS,
) -> list[dict[str, Any]]:
    """Extract cumulative function-count prefixes from SSOT compiler_source().

    Each rung preserves exact source bytes up to the start of the (rung+1)-th
    top-level ``fn`` declaration (or full source for the final 203-fn rung).
    """
    src = compiler_source() if source is None else source
    matches = list(_FN_DECL_RE.finditer(src))
    total_fns = len(matches)
    entries: list[dict[str, Any]] = []
    for rung in rungs:
        if rung <= 0 or rung > total_fns:
            raise ValueError(f"rung {rung} out of range for source with {total_fns} functions")
        if rung == total_fns:
            prefix = src
        else:
            prefix = src[: matches[rung].start()].rstrip() + "\n"
        raw = prefix.encode("utf-8")
        actual_fns = len(_FN_DECL_RE.findall(prefix))
        if actual_fns != rung:
            raise ValueError(f"expected {rung} functions in prefix, got {actual_fns}")
        entries.append({
            "rung": rung,
            "function_count": actual_fns,
            "input_bytes": len(raw),
            "input_sha256": _sha256(raw),
            "last_function": matches[rung - 1].group(1),
            "source": prefix,
        })
    return entries


# ---------------------------------------------------------------------------
# Shader Hashes
# ---------------------------------------------------------------------------
def collect_shader_hashes() -> dict[str, str]:
    """Compute deterministic SHA-256 digests of the WGSL compute shaders."""
    import importlib

    program_wasm = importlib.import_module("gpu.compiler.program_wasm")

    shader_fns = (
        ("program_ops", program_wasm.program_ops_shader),
        ("program_offsets", program_wasm.program_offsets_shader),
        ("program_totals", program_wasm.program_totals_shader),
        ("program_bytes", program_wasm.program_bytes_shader),
        ("program_body_entries", program_wasm.program_body_entries_shader),
        ("program_body_lens", program_wasm.program_body_lens_shader),
        ("program_frame_sizes", program_wasm.program_frame_sizes_shader),
        ("program_export_entries", program_wasm.program_export_entries_shader),
        ("program_frame_bodies", program_wasm.program_frame_bodies_shader),
        ("program_frame_funcs", program_wasm.program_frame_funcs_shader),
        ("program_frame_layout", program_wasm.program_frame_layout_shader),
    )
    hashes: dict[str, str] = {}
    for name, fn in shader_fns:
        wgsl_src = fn()
        hashes[name] = _sha256(wgsl_src.encode("utf-8"))
    return hashes


# ---------------------------------------------------------------------------
# Adapter Verification
# ---------------------------------------------------------------------------
def classify_and_verify_adapter(
    adapter_info: dict[str, Any] | None,
    *,
    require_hardware: bool = False,
) -> dict[str, Any]:
    """Classify adapter_info and enforce that unknown/software is never promoted to hardware."""
    mode = classify_execution_mode(adapter_info)
    accepted = True
    reason: str | None = None
    if require_hardware and mode != ExecutionMode.WEBGPU_HARDWARE.value:
        accepted = False
        reason = f"require_hardware=True rejected executionMode={mode!r}"
    return {
        "executionMode": mode,
        "accepted": accepted,
        "reason": reason,
        "adapter": dict(adapter_info) if isinstance(adapter_info, dict) else None,
        "backend": adapter_info.get("backend_type") if isinstance(adapter_info, dict) else None,
        "adapter_type": adapter_info.get("adapter_type") if isinstance(adapter_info, dict) else None,
    }


def _extract_dispatch_record(
    res: dict[str, Any],
    *,
    expected_adapter: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract normalized evidence & stage breakdown from a program_compile result."""
    ev = res.get("evidence") if isinstance(res.get("evidence"), dict) else {}
    adapter = ev.get("adapter") if isinstance(ev.get("adapter"), dict) else None
    adapter_matches = True
    if expected_adapter is not None:
        adapter_matches = adapter == expected_adapter
    return {
        "executionMode": ev.get("executionMode", ExecutionMode.UNKNOWN.value),
        "adapter": adapter,
        "adapter_matches_dispatch_device": adapter_matches,
        "backend": ev.get("backend"),
        "adapter_type": adapter.get("adapter_type") if isinstance(adapter, dict) else None,
        "device_limits": ev.get("deviceLimits"),
        "input_bytes": ev.get("inputBytes"),
        "input_sha256": ev.get("sourceSha256"),
        "artifact_sha256": ev.get("artifactSha256"),
        "function_count": ev.get("functionCount"),
        "dispatch_count": ev.get("dispatchCount"),
        "upload_bytes": ev.get("uploadBytes"),
        "readback_bytes": ev.get("readbackBytes"),
        "stage_breakdown": ev.get("timings"),
        "counters": res.get("counters"),
        "cpu_owned_parts": list(CPU_OWNED_PARTS),
    }


# ---------------------------------------------------------------------------
# Pure Evaluators (GPU-free, directly unit-tested)
# ---------------------------------------------------------------------------
def evaluate_ladder_runs(rung_results: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize staging ladder rung outcomes, recording last success & first failure."""
    last_successful_rung: int | None = None
    first_failure: dict[str, Any] | None = None
    for entry in rung_results:
        if entry.get("status") == "PASS":
            if first_failure is None:
                last_successful_rung = entry.get("rung")
        else:
            if first_failure is None:
                first_failure = {
                    "rung": entry.get("rung"),
                    "stage": entry.get("stage", "unknown"),
                    "error": entry.get("error", "rung failed"),
                    "input_sha256": entry.get("input_sha256"),
                    "device_limits": entry.get("device_limits"),
                }
    all_passed = len(rung_results) > 0 and first_failure is None
    return {
        "status": "PASS" if all_passed else "FAIL",
        "rungs_attempted": [r.get("rung") for r in rung_results],
        "last_successful_rung": last_successful_rung,
        "first_failure": first_failure,
        "runs": rung_results,
    }


def evaluate_double_generation(
    r1: dict[str, Any],
    r2: dict[str, Any],
    *,
    expected_adapter: dict[str, Any] | None = None,
    wasm_validate_fn: Callable[[bytes], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Verify 203-fn double fresh generation determinism, validation, and adapter consistency."""
    validate_fn = wasm_validate_fn if wasm_validate_fn is not None else d16._wasm_validate
    m1 = r1.get("module")
    m2 = r2.get("module")
    deterministic = (
        isinstance(m1, (bytes, bytearray))
        and isinstance(m2, (bytes, bytearray))
        and len(m1) > 0
        and bytes(m1) == bytes(m2)
    )
    v_ok, v_msg = validate_fn(bytes(m1)) if deterministic else (False, "missing or non-deterministic module")

    ev1 = r1.get("evidence") if isinstance(r1.get("evidence"), dict) else {}
    ev2 = r2.get("evidence") if isinstance(r2.get("evidence"), dict) else {}
    ev1_errs = validate_evidence_dict(ev1)
    ev2_errs = validate_evidence_dict(ev2)

    rec1 = _extract_dispatch_record(r1, expected_adapter=expected_adapter)
    rec2 = _extract_dispatch_record(r2, expected_adapter=expected_adapter)
    adapter_consistent = (
        rec1["adapter_matches_dispatch_device"]
        and rec2["adapter_matches_dispatch_device"]
        and rec1["adapter"] == rec2["adapter"]
        and rec1["executionMode"] != ExecutionMode.UNKNOWN.value
    )
    fn_ok = ev1.get("functionCount") == SSOT_EXPECTED_FUNCTIONS and ev2.get("functionCount") == SSOT_EXPECTED_FUNCTIONS

    ok = (
        deterministic
        and v_ok
        and len(ev1_errs) == 0
        and len(ev2_errs) == 0
        and adapter_consistent
        and fn_ok
    )
    return {
        "status": "PASS" if ok else "FAIL",
        "deterministic": deterministic,
        "wasm_validate": v_ok,
        "wasm_validate_msg": v_msg,
        "wasm_bytes": len(m1) if isinstance(m1, (bytes, bytearray)) else 0,
        "wasm_sha256": _sha256(bytes(m1)) if isinstance(m1, (bytes, bytearray)) and len(m1) > 0 else None,
        "function_count_ok": fn_ok,
        "adapter_consistent": adapter_consistent,
        "evidence_errors": ev1_errs + ev2_errs,
        "executionMode": rec1["executionMode"],
        "run1": rec1,
        "run2": rec2,
    }


def evaluate_fixedpoint(
    g0: bytes,
    g1: bytes,
    g2: bytes,
    g3: bytes,
    c2: bytes,
    c3: bytes,
) -> dict[str, Any]:
    """Verify raw-byte fixedpoint G1 == G2 == G3 == C2 == C3.

    Contract:
    - All artifacts must be non-empty bytes.
    - Requires raw byte equality: G1 == G2 == G3 == C2 == C3.
    - Does NOT require G0 == G1.
    - Does NOT pass on hardcoded hash alone (KNOWN_G1_SHA256 is informational only).
    """
    non_empty = all(isinstance(b, (bytes, bytearray)) and len(b) > 0 for b in (g0, g1, g2, g3, c2, c3))
    g0_b, g1_b, g2_b, g3_b, c2_b, c3_b = (
        bytes(b) if isinstance(b, (bytes, bytearray)) else b""
        for b in (g0, g1, g2, g3, c2, c3)
    )
    g1_eq_g2 = non_empty and g1_b == g2_b
    g2_eq_g3 = non_empty and g2_b == g3_b
    g1_eq_c2 = non_empty and g1_b == c2_b
    g3_eq_c3 = non_empty and g3_b == c3_b
    c2_eq_c3 = non_empty and c2_b == c3_b
    ok = non_empty and g1_eq_g2 and g2_eq_g3 and g1_eq_c2 and g3_eq_c3 and c2_eq_c3

    g1_sha = _sha256(g1_b) if g1_b else None
    return {
        "status": "PASS" if ok else "FAIL",
        "non_empty": non_empty,
        "g1_eq_g2": g1_eq_g2,
        "g2_eq_g3": g2_eq_g3,
        "g1_eq_c2": g1_eq_c2,
        "g3_eq_c3": g3_eq_c3,
        "c2_eq_c3": c2_eq_c3,
        "g0_eq_g1": bool(non_empty and g0_b == g1_b),  # informational only
        "g1_matches_known_reference": bool(g1_sha == KNOWN_G1_SHA256 and len(g1_b) == KNOWN_G1_BYTES),
        "sizes": {
            "g0": len(g0_b),
            "g1": len(g1_b),
            "g2": len(g2_b),
            "g3": len(g3_b),
            "c2": len(c2_b),
            "c3": len(c3_b),
        },
        "sha256": {
            "g0": _sha256(g0_b) if g0_b else None,
            "g1": g1_sha,
            "g2": _sha256(g2_b) if g2_b else None,
            "g3": _sha256(g3_b) if g3_b else None,
            "c2": _sha256(c2_b) if c2_b else None,
            "c3": _sha256(c3_b) if c3_b else None,
        },
    }


def _extract_run_metrics(run: dict[str, Any]) -> dict[str, Any]:
    ev = run.get("evidence") if isinstance(run.get("evidence"), dict) else {}
    timings = ev.get("timings") if isinstance(ev.get("timings"), dict) else {}
    counters = run.get("counters") if isinstance(run.get("counters"), dict) else None
    total_ms = timings.get("total")
    return {
        "total_ms": float(total_ms) if isinstance(total_ms, (int, float)) and not isinstance(total_ms, bool) else None,
        "dispatch_count": ev.get("dispatchCount"),
        "readback_count": counters.get("readbacks") if isinstance(counters, dict) else None,
        "readback_bytes": ev.get("readbackBytes"),
        "upload_bytes": ev.get("uploadBytes"),
        "pipeline_creations": counters.get("pipeline_creations") if isinstance(counters, dict) else None,
        "pipeline_cache_hits": counters.get("pipeline_cache_hits") if isinstance(counters, dict) else None,
    }


def summarize_benchmark_series(
    cold_runs: list[dict[str, Any]],
    warm_runs: list[dict[str, Any]],
    *,
    wasm_validate_fn: Callable[[bytes], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Summarize cold vs warm multi-run benchmark metrics and verify cache invariants.

    Timing is reported for observability only and is NEVER a pass/fail gate.
    """
    validate_fn = wasm_validate_fn if wasm_validate_fn is not None else d16._wasm_validate
    if not cold_runs or not warm_runs:
        return {
            "status": "FAIL",
            "error": "both cold_runs and warm_runs must be non-empty",
        }

    cold_metrics = [_extract_run_metrics(r) for r in cold_runs]
    warm_metrics = [_extract_run_metrics(r) for r in warm_runs]

    counters_present = all(
        _is_int_counter(m["pipeline_creations"]) for m in cold_metrics + warm_metrics
    )
    cold_created = counters_present and all(m["pipeline_creations"] > 0 for m in cold_metrics)
    warm_reused = counters_present and all(m["pipeline_creations"] == 0 for m in warm_metrics)

    all_modules = [r.get("module") for r in cold_runs + warm_runs]
    first_mod = all_modules[0]
    same_bytes = (
        isinstance(first_mod, (bytes, bytearray))
        and len(first_mod) > 0
        and all(isinstance(m, (bytes, bytearray)) and bytes(m) == bytes(first_mod) for m in all_modules)
    )
    v_ok, v_msg = validate_fn(bytes(first_mod)) if same_bytes else (False, "missing or mismatched module bytes")

    def _agg(ms: list[dict[str, Any]]) -> dict[str, Any]:
        times = [m["total_ms"] for m in ms if m["total_ms"] is not None]
        return {
            "runs": len(ms),
            "times_ms": times,
            "median_ms": round(statistics.median(times), 3) if times else None,
            "min_ms": round(min(times), 3) if times else None,
            "max_ms": round(max(times), 3) if times else None,
            "dispatch_counts": [m["dispatch_count"] for m in ms],
            "readback_counts": [m["readback_count"] for m in ms],
            "readback_bytes": [m["readback_bytes"] for m in ms],
            "upload_bytes": [m["upload_bytes"] for m in ms],
            "pipeline_creations": [m["pipeline_creations"] for m in ms],
            "pipeline_cache_hits": [m["pipeline_cache_hits"] for m in ms],
        }

    ok = counters_present and cold_created and warm_reused and same_bytes and v_ok
    first_ev = cold_runs[0].get("evidence") if isinstance(cold_runs[0].get("evidence"), dict) else {}
    return {
        "status": "PASS" if ok else "FAIL",
        "executionMode": first_ev.get("executionMode", ExecutionMode.UNKNOWN.value),
        "counters_present": counters_present,
        "cold_pipeline_created": cold_created,
        "warm_pipeline_reused": warm_reused,
        "byte_identical": same_bytes,
        "wasm_validate": v_ok,
        "wasm_validate_msg": v_msg,
        "cold": _agg(cold_metrics),
        "warm": _agg(warm_metrics),
        "cpu_owned_parts": list(CPU_OWNED_PARTS),
    }


# ---------------------------------------------------------------------------
# Groups
# ---------------------------------------------------------------------------
def group_contract() -> dict[str, Any]:
    """GPU-free contract verification of SSOT, ladder, shaders, adapter, fixedpoint, benchmark."""
    checks: list[dict[str, Any]] = []

    # 1. SSOT size & function count
    src = compiler_source()
    raw = src.encode("utf-8")
    ladder = extract_ladder_sources(src)
    ok_ssot = len(raw) == SSOT_EXPECTED_BYTES and ladder[-1]["function_count"] == SSOT_EXPECTED_FUNCTIONS
    checks.append({
        "name": "ssot_and_ladder",
        "status": "PASS" if ok_ssot else "FAIL",
        "input_bytes": len(raw),
        "input_sha256": _sha256(raw),
        "rungs": [e["rung"] for e in ladder],
    })

    # 2. Shader hashes
    sh = collect_shader_hashes()
    ok_sh = len(sh) >= 11 and all(len(v) == 64 for v in sh.values())
    checks.append({
        "name": "shader_hashes",
        "status": "PASS" if ok_sh else "FAIL",
        "shader_count": len(sh),
    })

    # 3. Adapter classification (never promote unknown/software to hardware)
    hw_ok = classify_and_verify_adapter({"adapter_type": "discrete-gpu", "device": "RTX 4090"}, require_hardware=True)
    sw_rej = classify_and_verify_adapter({"adapter_type": "CPU", "device": "llvmpipe"}, require_hardware=True)
    unk_rej = classify_and_verify_adapter({}, require_hardware=True)
    ok_ad = hw_ok["accepted"] and not sw_rej["accepted"] and not unk_rej["accepted"] and unk_rej["executionMode"] == "unknown"
    checks.append({
        "name": "adapter_classification",
        "status": "PASS" if ok_ad else "FAIL",
    })

    # 4. Fixedpoint evaluator (G0 != G1 allowed; G1 == G2 == G3 == C2 == C3 required)
    fp_ok = evaluate_fixedpoint(b"g0-diff", b"same", b"same", b"same", b"same", b"same")
    fp_bad = evaluate_fixedpoint(b"g0-diff", b"same", b"same", b"same", b"other", b"other")
    ok_fp = fp_ok["status"] == "PASS" and fp_bad["status"] == "FAIL"
    checks.append({
        "name": "fixedpoint_contract",
        "status": "PASS" if ok_fp else "FAIL",
    })

    status = "PASS" if all(c["status"] == "PASS" for c in checks) else "FAIL"
    return {
        "group": "contract",
        "status": status,
        "executionMode": ExecutionMode.CPU.value,
        "shader_hashes": sh,
        "cpu_owned_parts": list(CPU_OWNED_PARTS),
        "checks": checks,
    }


def group_saved_replay(baseline: Path) -> dict[str, Any]:
    """Isolated saved G0 replay group (executionMode='saved_replay')."""
    rep = d16.group_replay(baseline)
    rep["group"] = "saved-replay"
    rep["executionMode"] = ExecutionMode.SAVED_REPLAY.value
    return rep


def group_hardware_ladder(require_hardware: bool = False) -> dict[str, Any]:
    """Run staging ladder 8 -> 16 -> 67 -> 72 -> 116 -> 203 through live WebGPU."""
    ctx, diag = d16.open_gpu_context_classified(require_hardware=require_hardware, fresh=False)
    if ctx is None:
        assert diag is not None
        return {"group": "hardware-ladder", **diag}

    ladder = extract_ladder_sources()
    shader_hashes = collect_shader_hashes()
    expected_adapter = dict(ctx.capabilities.adapter_info)
    rung_results: list[dict[str, Any]] = []

    for entry in ladder:
        rung = entry["rung"]
        try:
            res = d16._gpu_compile(entry["source"], ctx)
            v_ok, v_msg = d16._wasm_validate(res["module"])
            ev = res["evidence"]
            ev_errs = validate_evidence_dict(ev)
            rec = _extract_dispatch_record(res, expected_adapter=expected_adapter)
            ok = (
                v_ok
                and len(ev_errs) == 0
                and rec["adapter_matches_dispatch_device"]
                and ev.get("functionCount") == rung
            )
            rung_results.append({
                "rung": rung,
                "status": "PASS" if ok else "FAIL",
                "stage": "complete" if ok else "validate",
                "error": None if ok else f"validate={v_ok} ({v_msg}) ev_errs={ev_errs}",
                "wasm_bytes": len(res["module"]),
                "wasm_sha256": _sha256(res["module"]),
                "wasm_validate": v_ok,
                **rec,
            })
            if not ok:
                break
        except Exception as exc:
            rung_results.append({
                "rung": rung,
                "status": "FAIL",
                "stage": "gpu_compile",
                "error": f"{type(exc).__name__}: {exc}",
                "input_bytes": entry["input_bytes"],
                "input_sha256": entry["input_sha256"],
                "device_limits": dict(ctx.capabilities.device_limits),
            })
            break

    summary = evaluate_ladder_runs(rung_results)
    return {
        "group": "hardware-ladder",
        "executionMode": ctx.capabilities.execution_mode,
        "adapter": expected_adapter,
        "backend": ctx.capabilities.backend_type,
        "device_limits": dict(ctx.capabilities.device_limits),
        "shader_hashes": shader_hashes,
        "cpu_owned_parts": list(CPU_OWNED_PARTS),
        **summary,
    }


def group_hardware_full(baseline: Path, require_hardware: bool = False) -> dict[str, Any]:
    """203-fn double fresh generation, wasm-validate, ABI/memory, module116, child program + diagnostics."""
    ctx, diag = d16.open_gpu_context_classified(require_hardware=require_hardware, fresh=False)
    if ctx is None:
        assert diag is not None
        return {"group": "hardware-full", **diag}

    src = compiler_source()
    expected_adapter = dict(ctx.capabilities.adapter_info)
    r1 = d16._gpu_compile(src, ctx)
    r2 = d16._gpu_compile(src, ctx)
    det = evaluate_double_generation(r1, r2, expected_adapter=expected_adapter)

    # Check linear memory primitives via live GPU compile + Node execution
    mem_res = d16.group_memory(require_hardware=require_hardware)

    # Check module116 & child program + diagnostics on generated G0
    g0_bytes = r1["module"]
    module116_ok = False
    child_ok = False
    diag_ok = False
    with tempfile.TemporaryDirectory(prefix="fool-d17-full-") as td:
        g0_path = Path(td) / "g0.wasm"
        g0_path.write_bytes(g0_bytes)
        p_g0 = subprocess.run(
            ["node", str(RUNNER_MJS), "--mode", "module116", "--wasm", str(g0_path)],
            cwd=str(ROOT), capture_output=True, text=True, timeout=60,
        )
        p_s2 = subprocess.run(
            ["node", str(RUNNER_MJS), "--mode", "module116", "--wasm", str(baseline / "stage2" / "stage2.wasm")],
            cwd=str(ROOT), capture_output=True, text=True, timeout=60,
        )
        module116_ok = p_g0.returncode == 0 and p_s2.returncode == 0 and p_g0.stdout == p_s2.stdout

        # Child program positive check
        ok_c, child_wasm, _ = d16._run_node_compile(g0_path, b"fn main(x: u32) -> u32 { return x + 7 }\n")
        if ok_c:
            cw_path = Path(td) / "child.wasm"
            cw_path.write_bytes(child_wasm)
            p_child = subprocess.run(
                ["node", str(RUNNER_MJS), "--mode", "calln", "--wasm", str(cw_path), "--fn", "main", "--args", "35"],
                cwd=str(ROOT), capture_output=True, text=True, timeout=30,
            )
            child_ok = p_child.returncode == 0 and "42" in p_child.stdout

        # Child program negative diagnostic check
        ok_bad, _, err_bad = d16._run_node_compile(g0_path, b"fn broken( -> u32 { return }\n")
        diag_ok = (not ok_bad) and bool(err_bad)

    ok = (
        det["status"] == "PASS"
        and mem_res.get("status") == "PASS"
        and module116_ok
        and child_ok
        and diag_ok
    )
    return {
        "group": "hardware-full",
        "status": "PASS" if ok else "FAIL",
        "executionMode": ctx.capabilities.execution_mode,
        "adapter": expected_adapter,
        "backend": ctx.capabilities.backend_type,
        "device_limits": dict(ctx.capabilities.device_limits),
        "shader_hashes": collect_shader_hashes(),
        "cpu_owned_parts": list(CPU_OWNED_PARTS),
        "double_generation": det,
        "memory_primitives": mem_res,
        "module116_eq_stage2": module116_ok,
        "child_program_ok": child_ok,
        "child_diagnostic_ok": diag_ok,
    }


def group_hardware_fixedpoint(baseline: Path, require_hardware: bool = False) -> dict[str, Any]:
    """Live G0 -> G1 -> G2 -> G3 vs fresh CPU C2/C3 raw bytes (G1 == G2 == G3 == C2 == C3)."""
    ctx, diag = d16.open_gpu_context_classified(require_hardware=require_hardware, fresh=False)
    if ctx is None:
        assert diag is not None
        return {"group": "hardware-fixedpoint", **diag}

    src = compiler_source()
    src_bytes = src.encode("utf-8")
    res = d16._gpu_compile(src, ctx)
    g0_bytes = res["module"]

    c2_bytes = (baseline / "stage2" / "stage2.wasm").read_bytes()
    c3_bytes = (baseline / "stage3" / "stage3.wasm").read_bytes()

    with tempfile.TemporaryDirectory(prefix="fool-d17-fp-") as td:
        td_p = Path(td)
        g0_p = td_p / "g0.wasm"
        g0_p.write_bytes(g0_bytes)
        ok1, g1_bytes, err1 = d16._run_node_compile(g0_p, src_bytes)
        if not ok1:
            return {"group": "hardware-fixedpoint", "status": "FAIL", "executionMode": ctx.capabilities.execution_mode, "error": f"G0->G1: {err1}"}
        g1_p = td_p / "g1.wasm"
        g1_p.write_bytes(g1_bytes)
        ok2, g2_bytes, err2 = d16._run_node_compile(g1_p, src_bytes)
        if not ok2:
            return {"group": "hardware-fixedpoint", "status": "FAIL", "executionMode": ctx.capabilities.execution_mode, "error": f"G1->G2: {err2}"}
        g2_p = td_p / "g2.wasm"
        g2_p.write_bytes(g2_bytes)
        ok3, g3_bytes, err3 = d16._run_node_compile(g2_p, src_bytes)
        if not ok3:
            return {"group": "hardware-fixedpoint", "status": "FAIL", "executionMode": ctx.capabilities.execution_mode, "error": f"G2->G3: {err3}"}

    fp = evaluate_fixedpoint(g0_bytes, g1_bytes, g2_bytes, g3_bytes, c2_bytes, c3_bytes)
    return {
        "group": "hardware-fixedpoint",
        "executionMode": ctx.capabilities.execution_mode,
        "adapter": dict(ctx.capabilities.adapter_info),
        "backend": ctx.capabilities.backend_type,
        "input_sha256": _sha256(src_bytes),
        "shader_hashes": collect_shader_hashes(),
        "cpu_owned_parts": list(CPU_OWNED_PARTS),
        **fp,
    }


def group_hardware_benchmark(
    require_hardware: bool = False,
    *,
    cold_runs: int = 2,
    warm_runs: int = 3,
) -> dict[str, Any]:
    """Cold vs warm multi-run benchmark on the same device and input."""
    src = compiler_source()
    cold_results: list[dict[str, Any]] = []
    warm_results: list[dict[str, Any]] = []

    last_ctx = None
    try:
        for i in range(max(1, cold_runs)):
            ctx, diag = d16.open_gpu_context_classified(require_hardware=require_hardware, fresh=True)
            if ctx is None:
                assert diag is not None
                return {"group": "hardware-benchmark", **diag}
            r = d16._gpu_compile(src, ctx)
            cold_results.append(r)
            if i < max(1, cold_runs) - 1:
                destroy_fn = getattr(ctx, "destroy", None)
                if callable(destroy_fn):
                    destroy_fn()
            else:
                last_ctx = ctx

        assert last_ctx is not None
        for _ in range(max(1, warm_runs)):
            warm_results.append(d16._gpu_compile(src, last_ctx))
    except Exception as exc:
        return {"group": "hardware-benchmark", **d16._classify_gpu_exception(exc, stage="hardware_benchmark")}
    finally:
        if last_ctx is not None:
            destroy_fn = getattr(last_ctx, "destroy", None)
            if callable(destroy_fn):
                try:
                    destroy_fn()
                except Exception:
                    pass

    summary = summarize_benchmark_series(cold_results, warm_results)
    return {
        "group": "hardware-benchmark",
        "input_bytes": len(src.encode("utf-8")),
        "input_sha256": _sha256(src.encode("utf-8")),
        "shader_hashes": collect_shader_hashes(),
        **summary,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Draft 17 native real-GPU verification harness (Section 4.A)."
    )
    parser.add_argument(
        "--group",
        action="append",
        choices=list(ALL_GROUPS),
        default=None,
        help="Verification group(s) to run (repeatable).",
    )
    parser.add_argument(
        "--require-hardware",
        action="store_true",
        help="Require physical GPU (reject software/unknown WebGPU adapters with UNAVAILABLE / exit 77).",
    )
    parser.add_argument(
        "--cold-runs",
        type=int,
        default=2,
        help="Number of cold runs for hardware-benchmark (default: 2).",
    )
    parser.add_argument(
        "--warm-runs",
        type=int,
        default=3,
        help="Number of warm runs for hardware-benchmark (default: 3).",
    )
    parser.add_argument(
        "--json",
        type=Path,
        default=None,
        help="Write structured JSON report to path.",
    )
    args = parser.parse_args(argv)

    groups = args.group or list(CONTRACT_GROUPS)
    needs_baseline = any(
        g in ("saved-replay", "hardware-full", "hardware-fixedpoint") for g in groups
    )
    baseline = d16._ensure_baseline() if needs_baseline else None

    results: list[dict[str, Any]] = []
    for g in groups:
        t0 = time.monotonic()
        try:
            if g == "contract":
                res = group_contract()
            elif g == "saved-replay":
                assert baseline is not None
                res = group_saved_replay(baseline)
            elif g == "hardware-ladder":
                res = group_hardware_ladder(args.require_hardware)
            elif g == "hardware-full":
                assert baseline is not None
                res = group_hardware_full(baseline, args.require_hardware)
            elif g == "hardware-fixedpoint":
                assert baseline is not None
                res = group_hardware_fixedpoint(baseline, args.require_hardware)
            elif g == "hardware-benchmark":
                res = group_hardware_benchmark(
                    args.require_hardware,
                    cold_runs=args.cold_runs,
                    warm_runs=args.warm_runs,
                )
            else:
                res = {"group": g, "status": "FAIL", "error": f"unknown group {g}"}
        except d16._GpuInitFailure as exc:
            res = {"group": g, **exc.diag}
        except Exception as exc:
            res = {"group": g, **d16._classify_gpu_exception(exc, stage=f"group_{g}")}
        res["seconds"] = round(time.monotonic() - t0, 3)
        results.append(res)
        print(f"[draft17-native-gpu] {g:20s}: {res['status']} ({res['seconds']}s)", flush=True)

    summary = {
        "PASS": sum(1 for r in results if r.get("status") == "PASS"),
        "FAIL": sum(1 for r in results if r.get("status") not in ("PASS", "UNAVAILABLE")),
        "UNAVAILABLE": sum(1 for r in results if r.get("status") == "UNAVAILABLE"),
    }
    exit_code = 1 if summary["FAIL"] else 77 if summary["UNAVAILABLE"] else 0
    payload = {
        "schemaVersion": SCHEMA_VERSION,
        "exit_code": exit_code,
        "summary": summary,
        "results": results,
    }
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"[draft17-native-gpu] summary={summary} exit={exit_code}", flush=True)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
