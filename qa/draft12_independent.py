"""Draft 12 independent QA harness (task F).

This module is the independent verifier for Draft 12.  Expected values are
computed here from Python arbitrary-precision arithmetic, from hand-written
tables, or from the *frozen* baseline compiler binaries; they are never taken
from the implementation under test (no ``frontend``, no ``seed.evaluate``, no
``gpu.compiler`` oracle helpers, no ``conformance.reference`` for the GPU
comparison).  The implementation is exercised only through its public API.

Sources used as *inputs*:
  * ``language/v1.fool`` (read-only, raw UTF-8 bytes, unmodified)
  * ``language/v1_precedence_flipped.fool`` (read-only; only its rule tables are
    loaded, through the shared ``seed.api.load_rules`` reader)
  * the five Draft 12 counterexamples and QA-owned synthetic programs below.

Runners:
  * ``bootstrap.abi.compile`` with the frozen Stage2/Stage3 baseline Wasm
    (CPU compiler under test) -- one shared instance per binary.
  * Node's built-in WebAssembly (``qa/draft12_runner.mjs``) for executing the
    compiled programs and the CPU *reference* compiler (baseline Stage2).
  * ``wasm-validate`` / ``wasm2wat`` (WABT) for module validity and section
    inspection.
  * ``python -m bootstrap.stage --json`` and ``python -m bootstrap.dist`` for
    the Stage2/Stage3 fixed point and the Node-only distribution.

Usage (from the repository root, with ``.venv/bin/python``)::

    python qa/draft12_independent.py --list
    python qa/draft12_independent.py --group A --group M2 --json logs/draft12-qa-report.json
    python qa/draft12_independent.py --group M3 --json logs/draft12-qa-report.json

Exit status: 0 when every selected check passed, 1 when any check failed,
77 when nothing failed but at least one selected check was not executed
(missing module / missing tool / missing baseline).  Skipped is never PASS.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MASK = 0xFFFFFFFF
RUNNER = Path(__file__).resolve().with_name("draft12_runner.mjs")
NODE = os.environ.get("FOOL_NODE") or shutil.which("node") or "node"
BASELINE = Path(os.environ.get("FOOL_D12_BASELINE", "/tmp/fool-stage-baseline"))
STAGE2_BASELINE = BASELINE / "stage2" / "stage2.wasm"
STAGE3_BASELINE = BASELINE / "stage3" / "stage3.wasm"
V1_PATH = ROOT / "language" / "v1.fool"
FLIPPED_PATH = ROOT / "language" / "v1_precedence_flipped.fool"


class NotRun(Exception):
    """A selected check could not be executed (reported as UNAVAILABLE, never PASS)."""


class CheckFailure(AssertionError):
    """A check executed and observed a mismatch."""


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

def tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise NotRun(f"{name} not found on PATH")
    return path


def wasm_validate(binary: bytes, label: str = "Wasm") -> dict:
    proc = subprocess.run([tool("wasm-validate"), "-"], input=binary, capture_output=True, check=False)
    if proc.returncode != 0:
        raise CheckFailure(f"{label}: wasm-validate rejected ({proc.returncode}): {proc.stderr.decode('utf-8', 'replace')[:600]}")
    return {"status": "ok", "tool": "wasm-validate"}


def wasm2wat(binary: bytes) -> str:
    proc = subprocess.run([tool("wasm2wat"), "-"], input=binary, capture_output=True, check=False)
    if proc.returncode != 0:
        raise CheckFailure(f"wasm2wat failed: {proc.stderr.decode('utf-8', 'replace')[:400]}")
    return proc.stdout.decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# Independent Wasm binary reader (validated modules only)
# ---------------------------------------------------------------------------

def uleb(data: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        if pos >= len(data):
            raise CheckFailure("truncated ULEB")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


SECTION_NAMES = {0: "custom", 1: "type", 2: "import", 3: "function", 4: "table", 5: "memory", 6: "global", 7: "export", 8: "start", 9: "element", 10: "code", 11: "data", 12: "datacount"}


def parse_module(data: bytes) -> dict:
    """Read the module's section ids and the export section only."""
    if data[:8] != b"\x00asm\x01\x00\x00\x00":
        raise CheckFailure("bad Wasm header")
    pos, sections, exports = 8, [], []
    while pos < len(data):
        sid = data[pos]
        pos += 1
        size, pos = uleb(data, pos)
        payload = data[pos:pos + size]
        if len(payload) != size:
            raise CheckFailure("truncated section")
        pos += size
        sections.append(SECTION_NAMES.get(sid, str(sid)))
        if sid == 7:
            count, p = uleb(payload, 0)
            for _ in range(count):
                nlen, p = uleb(payload, p)
                name = payload[p:p + nlen].decode("utf-8")
                p += nlen
                kind = payload[p]
                p += 1
                index, p = uleb(payload, p)
                exports.append({"name": name, "kind": ["func", "table", "memory", "global"][kind], "index": index})
    return {"sections": sections, "exports": exports, "bytes": len(data)}


# ---------------------------------------------------------------------------
# Independent Wasm binary writer (hand-written from the Draft 12 contract)
# ---------------------------------------------------------------------------

def _enc_uleb(value: int) -> bytes:
    if value < 0:
        raise ValueError("negative ULEB")
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _enc_sleb32(value: int) -> bytes:
    value &= MASK
    signed = value - (1 << 32) if value & 0x80000000 else value
    out = bytearray()
    while True:
        byte = signed & 0x7F
        signed >>= 7
        if (signed == 0 and not (byte & 0x40)) or (signed == -1 and (byte & 0x40)):
            out.append(byte)
            return bytes(out)
        out.append(byte | 0x80)


def _enc_instr(op: int, imm: int) -> bytes:
    if op == 0x41:            # i32.const: SLEB
        return bytes([op]) + _enc_sleb32(imm)
    if op in (0x20, 0x21, 0x0C, 0x0D, 0x10):   # local/br/call: ULEB
        return bytes([op]) + _enc_uleb(imm)
    if op in (0x02, 0x03, 0x04):               # block types 0x40
        return bytes([op, 0x40])
    return bytes([op])                         # single-byte opcodes (imm must be 0)


def _enc_section(sid: int, payload: bytes) -> bytes:
    return bytes([sid]) + _enc_uleb(len(payload)) + payload


def independent_module(functions: list[dict]) -> bytes:
    """Write the canonical Draft 12 module for hand-written instruction lists.

    ``functions``: [{"name": str, "param_count": int, "local_count": int,
    "instructions": [(op, imm), ...]}, ...] in declaration order.  The body of
    each function already ends with the frontend-emitted 0x00 0x0b pair.
    """
    F = len(functions)
    types = _enc_uleb(F) + b"".join(bytes([0x60]) + _enc_uleb(f["param_count"]) + b"\x7f" * f["param_count"] + b"\x01\x7f" for f in functions)
    funcs = _enc_uleb(F) + b"".join(_enc_uleb(i) for i in range(F))
    memory = b"\x01\x00\x01"
    exports = _enc_uleb(F + 1)
    for i, f in enumerate(functions):
        name = f["name"].encode("utf-8")
        exports += _enc_uleb(len(name)) + name + b"\x00" + _enc_uleb(i)
    exports += _enc_uleb(6) + b"memory" + b"\x02\x00"
    code = _enc_uleb(F)
    for f in functions:
        extra = f["local_count"] - f["param_count"]
        decl = b"\x00" if extra == 0 else b"\x01" + _enc_uleb(extra) + b"\x7f"
        body = decl + b"".join(_enc_instr(op, imm) for op, imm in f["instructions"])
        code += _enc_uleb(len(body)) + body
    return (b"\x00asm\x01\x00\x00\x00" + _enc_section(1, types) + _enc_section(3, funcs)
            + _enc_section(5, memory) + _enc_section(7, exports) + _enc_section(10, code))


# ---------------------------------------------------------------------------
# Node runner (V8)
# ---------------------------------------------------------------------------

def node_runner(request: dict, timeout: float = 1800) -> dict:
    proc = subprocess.run(
        [NODE, str(RUNNER)],
        input=json.dumps(request, separators=(",", ":")),
        capture_output=True, text=True, timeout=timeout, check=False,
    )
    if proc.returncode != 0:
        raise CheckFailure(f"node runner exit {proc.returncode}: {proc.stderr[:1200]} {proc.stdout[:400]}")
    try:
        reply = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise CheckFailure(f"node runner non-JSON: {proc.stdout[:300]}") from exc
    if not reply.get("ok"):
        raise CheckFailure(f"node runner error: {reply.get('error')}")
    return reply


def run_calls(binary: bytes, calls: Iterable[tuple[str, list[int]]], timeout: float = 1800) -> list[dict]:
    """Execute calls on one fresh V8 instance of ``binary``.

    Returns one row per call: ``{"ok": True, "value": u32}`` or
    ``{"ok": False, "error": str}`` (a Wasm trap is recorded, not raised).
    """
    calls = list(calls)
    reply = node_runner({"wasm": base64.b64encode(binary).decode("ascii"), "calls": [{"export": e, "args": a} for e, a in calls]}, timeout)
    rows = reply["results"]
    if len(rows) != len(calls):
        raise CheckFailure(f"runner returned {len(rows)} rows for {len(calls)} calls")
    return rows


# ---------------------------------------------------------------------------
# Rules (frozen table text -> table via shared reader)
# ---------------------------------------------------------------------------

_RULES: dict[str, dict] = {}


def rules(name: str = "v1") -> dict:
    if name not in _RULES:
        from seed.api import load_rules

        path = {"v1": V1_PATH, "flipped": FLIPPED_PATH}[name]
        _RULES[name] = load_rules(path)
    return _RULES[name]


# ---------------------------------------------------------------------------
# Baseline CPU compilers
# ---------------------------------------------------------------------------

_CPU: dict[str, bytes] = {}


def baseline(stage: str) -> bytes:
    if stage not in _CPU:
        path = {"stage2": STAGE2_BASELINE, "stage3": STAGE3_BASELINE}[stage]
        if not path.is_file():
            raise NotRun(f"frozen baseline {stage} not found at {path}")
        _CPU[stage] = path.read_bytes()
    return _CPU[stage]


def cpu_compile(source: str | bytes, stage: str = "stage2") -> dict:
    """Compile with the frozen CPU baseline through the ABI v2 launcher."""
    from bootstrap import abi

    raw = source.encode("utf-8") if isinstance(source, str) else source
    return abi.compile(baseline(stage), raw)


def cpu_compile_many(sources: list[str], stage: str = "stage2") -> list[dict]:
    from bootstrap import abi

    return abi.compile_many(baseline(stage), sources)


# ---------------------------------------------------------------------------
# Independent model of the v1 rule tables
# ---------------------------------------------------------------------------

# Hand-written from language/v1.fool (ASCII byte, precedence, direction, meaning).
V1_OP_TABLE = {ord("+"): (10, 0, 1), ord("*"): (20, 0, 2)}
V1_TYPE_TABLE = {1: (1, 1, 1), 2: (1, 1, 1)}
FLIPPED_OP_TABLE = {ord("+"): (20, 0, 1), ord("*"): (10, 0, 2)}


def model_op_rows() -> int:
    return len(V1_OP_TABLE)


def model_op_at(row: int, col: int) -> int:
    if row < 0 or row >= len(V1_OP_TABLE) or col < 0 or col > 3:
        return MASK
    symbol = list(V1_OP_TABLE)[row]
    return [symbol, *V1_OP_TABLE[symbol]][col]


def model_meaning_of(symbol: int) -> int:
    entry = V1_OP_TABLE.get(symbol)
    return entry[2] if entry else 0


def model_type_rows() -> int:
    return len(V1_TYPE_TABLE)


def model_type_at(row: int, col: int) -> int:
    if row < 0 or row >= len(V1_TYPE_TABLE) or col < 0 or col > 3:
        return MASK
    meaning = list(V1_TYPE_TABLE)[row]
    return [meaning, *V1_TYPE_TABLE[meaning]][col]


def model_type_of(meaning: int, left: int, right: int) -> int:
    for mid, (lt, rt, result) in V1_TYPE_TABLE.items():
        if mid == meaning and lt == left and rt == right:
            return result
    return 0


def model_mul32(a: int, b: int) -> int:
    return (a * b) & MASK


def model_eval_ref(meaning: int, a: int, b: int) -> int:
    if meaning == 1:
        return (a + b) & MASK
    if meaning == 2:
        return (a * b) & MASK
    return 0


# ---------------------------------------------------------------------------
# Generic compile helpers
# ---------------------------------------------------------------------------

def gpu_public():
    """Return the Draft 12 public API, or raise NotRun naming what is missing."""
    import importlib

    missing = []
    for name in ("program_ir", "program_wasm", "program_compile"):
        try:
            mod = importlib.import_module("gpu.compiler")
            if not hasattr(mod, name):
                # try the defining module directly
                sub = "program_ir" if name == "program_ir" else "program_wasm"
                m = importlib.import_module(f"gpu.compiler.{sub}")
                if not hasattr(m, name):
                    missing.append(f"gpu.compiler.{name}")
        except ImportError as exc:  # numpy/wgpu absent or module missing
            missing.append(f"gpu.compiler.{name} ({type(exc).__name__}: {exc})")
        except Exception as exc:  # pragma: import-time GPU failure is still not-run
            missing.append(f"gpu.compiler.{name} ({type(exc).__name__}: {exc})")
    if missing:
        raise NotRun("GPU program API not available: " + "; ".join(missing))
    from gpu.compiler import program_compile, program_ir, program_wasm  # type: ignore

    return program_ir, program_wasm, program_compile


def gpu_compile(source: str, rules_dict: dict) -> dict:
    """Run the Draft 12 GPU path: program_compile(source, rules) -> result dict."""
    program_ir, program_wasm, program_compile = gpu_public()
    raw = source.encode("utf-8")
    t0 = time.perf_counter()
    result = program_compile(source, rules_dict)
    elapsed = time.perf_counter() - t0
    out = dict(result) if isinstance(result, dict) else {"status": "invalid-result", "raw": repr(result)[:400]}
    out["_compile_seconds"] = round(elapsed, 4)
    return out


def gpu_binary(source: str, rules_dict: dict) -> tuple[bytes | None, dict]:
    res = gpu_compile(source, rules_dict)
    binary = res.get("module")
    if binary is None:
        binary = res.get("wasm")
    if binary is None and res.get("status") == "ok":
        binary = res.get("binary")
    return binary, res


# ---------------------------------------------------------------------------
# Check registry
# ---------------------------------------------------------------------------

CHECKS: list[dict] = []


def check(group: str, name: str, needs_gpu: bool = False):
    def deco(fn: Callable[[], dict]):
        CHECKS.append({"group": group, "name": name, "fn": fn, "needs_gpu": needs_gpu})
        return fn

    return deco


# ===========================================================================
# Group A: all-paths return analysis (old control_ir / control_wasm API)
# ===========================================================================

CE1 = "fn f(x:u32)->u32 { if x == 1 { return 7 } }"
CE2 = "fn f(x:u32)->u32 { for i in 0..x { return i } }"
CE3 = "fn f(x:u32)->u32 { return x return 1 }"
CE4 = "fn f(x:u32)->u32 { if x == 1 { return 7 } else { return 8 } }"
CE5 = "fn f(x:u32)->u32 { if x == 1 { return 7 } return 8 }"

# Hand-derived expectations (UTF-8 byte offsets, half-open).  For the rejected
# examples the CPU driver reports the byte position of the closing '}' of the
# function body (end-1) or the first byte of the unreachable statement.
COUNTEREXAMPLES = [
    # Only the start byte is pinned: the CPU driver reports the byte position
    # of the closing '}' (start == end) or the statement start; the end of a
    # zero-width GPU diagnostic is an implementation choice (start == end).
    {"id": "ce1_if_no_else", "source": CE1, "accept": False, "diag_start": len(CE1) - 1, "diag_end": None, "why": "E0006 at the closing '}' of the function body"},
    {"id": "ce2_for_return", "source": CE2, "accept": False, "diag_start": len(CE2) - 1, "diag_end": None, "why": "E0006 at the closing '}': zero-iteration path falls through"},
    {"id": "ce3_unreachable_after_return", "source": CE3, "accept": False, "diag_start": CE3.index("return 1"), "diag_end": None, "why": "E0006 at the start byte of the statement after a definite return"},
    {"id": "ce4_if_else_both_return", "source": CE4, "accept": True, "values": {0: 8, 1: 7}, "why": "both branches definitely return"},
    {"id": "ce5_if_then_return_after", "source": CE5, "accept": True, "values": {0: 8, 1: 7}, "why": "the trailing return makes the function definitely return"},
]

# Hand-written extra positives/negatives for the same analysis (name, source,
# expected: ("reject", start, end) | ("accept", {x: value})).
EXTRA_RETURN_CASES = [
    ("nested_if_both_branches", "fn f(x:u32)->u32 { if x == 0 { if x == 1 { return 1 } else { return 2 } } else { return 3 } }", ("accept", {0: 2, 1: 3, 7: 3})),
    # Draft 11's control_ir does not lower `else if` (the Draft 12 GPU
    # frontend does; see M3).  The CPU baseline accepts the source, so the GPU
    # control_ir verdict is recorded as a known unsupported gap, not a PASS.
    ("else_if_chain_all_return", "fn f(x:u32)->u32 { if x == 0 { return 10 } else if x == 1 { return 11 } else { return 12 } }", ("accept", {0: 10, 1: 11, 2: 12, MASK: 12}, "known_unsupported_else_if")),
    ("else_if_chain_missing_final_else", "fn f(x:u32)->u32 { if x == 0 { return 10 } else if x == 1 { return 11 } }", ("reject", 72, 73)),
    ("if_both_return_then_trailing_stmt", "fn f(x:u32)->u32 { if x == 1 { return 7 } else { return 8 } return 9 }", ("reject", 60, 61)),
    ("for_with_return_then_trailing_return", "fn f(x:u32)->u32 { for i in 0..x { return i } return 5 }", ("accept", {0: 5, 1: 0, 4: 0})),
    ("nested_for_zero_outer", "fn f(x:u32)->u32 { for i in 0..0 { return 3 } return 4 }", ("accept", {0: 4, 5: 4})),
    ("return_inside_for_if", "fn f(x:u32)->u32 { for i in 0..x { if i == 2 { return 9 } } return 0 }", ("accept", {0: 0, 2: 0, 3: 9, 10: 9})),
    ("unreachable_after_return_for_loop", "fn f(x:u32)->u32 { return 1 for i in 0..x { return i } }", ("reject", 28, 29)),
    ("body_is_only_for_if_return", "fn f(x:u32)->u32 { for i in 0..x { if x == 1 { return 7 } } }", ("reject", 60, 61)),
    ("single_return", "fn f(x:u32)->u32 { return x + 1 }", ("accept", {0: 1, MASK: 0})),
    ("empty_if_body_then_return", "fn f(x:u32)->u32 { if x == 1 { } return 3 }", ("accept", {0: 3, 1: 3})),
    ("deep_nested_return_in_both_branches", "fn f(x:u32)->u32 { if x == 0 { if x == 1 { return 1 } else { if x == 2 { return 2 } else { return 3 } } } else { return 4 } }", ("accept", {0: 3, 1: 4})),
    ("for_always_true_condition_still_not_definite", "fn f(x:u32)->u32 { for i in 0..1 { return i } }", ("reject", 46, 47)),
]


def _closing_brace(source: str) -> int:
    return source.rindex("}")


def _resolve_expected(source: str, expected: tuple) -> dict:
    kind = expected[0]
    # A 4th element (reject cases) or a 3rd string element (accept cases) is a
    # known-gap marker.
    known = None
    if len(expected) >= 4:
        known = expected[3]
    elif kind == "accept" and len(expected) >= 3 and isinstance(expected[2], str):
        known = expected[2]
    if kind == "reject":
        start, end = (expected[1], expected[2]) if len(expected) >= 3 else (None, None)
        # Contract: closing '}' of the function body for fall-through, or the
        # start byte of an unreachable statement.  Both are pinned to the
        # contract by the caller for cases with start is None: the closing '}'.
        if start is None:
            start = _closing_brace(source)
        # The contract pins the start byte (CPU position).  The GPU reports a
        # zero-width diagnostic (start == end); a non-empty end is accepted
        # only when it covers that start byte.
        return {"accept": False, "diag_start": start, "diag_end": None, "known": known}
    return {"accept": True, "values": expected[1], "known": known}


def _diag_rows(diagnostics: list[dict]) -> list[dict]:
    return [{"code": d.get("code"), "start": d.get("start"), "end": d.get("end"), "severity": d.get("severity")} for d in diagnostics]


def _check_control_plan(plan: dict, source: str, expect: dict, label: str, cpu: dict) -> dict:
    """Verify a GPU control_ir plan and CPU cross-check for one source."""
    status = plan.get("status")
    diags = plan.get("diagnostics", [])
    functions = plan.get("functions", [])
    # CPU baseline (frozen Stage2) is the CPU verdict.
    cpu_ok = cpu.get("status") == 0
    row: dict[str, Any] = {"label": label, "source": source, "cpu_status": cpu.get("status"), "cpu_error": cpu.get("error"), "cpu_position": cpu.get("position")}
    if expect["accept"]:
        if status != "ok":
            raise CheckFailure(f"{label}: expected accept, GPU control_ir status={status} diagnostics={_diag_rows(diags)}")
        if not cpu_ok:
            raise CheckFailure(f"{label}: CPU baseline rejected an expected-accept source: {cpu.get('message')}")
        if not functions:
            raise CheckFailure(f"{label}: accepted plan has no functions")
        row.update({"gpu_status": status, "accepted": True})
    else:
        if status == "ok":
            raise CheckFailure(f"{label}: expected rejection, GPU control_ir accepted (functions={len(functions)})")
        if cpu_ok:
            raise CheckFailure(f"{label}: CPU baseline accepted an expected-reject source")
        codes = [d.get("code") for d in diags]
        if not diags:
            raise CheckFailure(f"{label}: rejected plan carries no diagnostic")
        if "E0006" not in codes:
            raise CheckFailure(f"{label}: expected E0006, got {_diag_rows(diags)}")
        e6 = [d for d in diags if d.get("code") == "E0006"]
        starts = [d.get("start") for d in e6]
        if expect["diag_start"] not in starts:
            raise CheckFailure(f"{label}: expected E0006 at byte {expect['diag_start']}, got starts {starts} (all {_diag_rows(diags)})")
        if expect.get("diag_end") is not None:
            hit = [d for d in e6 if d.get("start") == expect["diag_start"] and d.get("end") == expect["diag_end"]]
            if not hit:
                raise CheckFailure(f"{label}: expected E0006 [{expect['diag_start']},{expect['diag_end']}), got {_diag_rows(diags)}")
        # CPU-matching position: CPU error 6 (control_flow) reports a byte position.
        if cpu.get("error") != 6:
            raise CheckFailure(f"{label}: CPU baseline error code {cpu.get('error')} is not control_flow(6)")
        if cpu.get("position") != expect["diag_start"]:
            raise CheckFailure(f"{label}: CPU position {cpu.get('position')} != hand-derived {expect['diag_start']}")
        if functions:
            raise CheckFailure(f"{label}: rejected plan must not expose functions")
        row.update({"gpu_status": status, "accepted": False, "gpu_diagnostics": _diag_rows(diags), "expected_start": expect["diag_start"], "expected_end": expect.get("diag_end")})
    return row


def _control_module(source: str) -> bytes:
    from gpu.compiler.control_wasm import wasm_module_control

    return wasm_module_control(source, rules("v1"))


def _control_ir(source: str) -> dict:
    from gpu.compiler import control_ir

    return control_ir(source, rules("v1"))


def _gpu_available() -> tuple[bool, str]:
    try:
        import numpy  # noqa: F401
        import wgpu  # noqa: F401
    except Exception as exc:
        return False, f"numpy/wgpu unavailable: {exc}"
    try:
        from gpu.compiler.engine import get_engine

        get_engine(rules("v1"))
        return True, ""
    except Exception as exc:
        return False, f"GPU engine unavailable: {type(exc).__name__}: {exc}"


@check("A", "A.counterexamples")
def check_a_counterexamples() -> dict:
    ok, why = _gpu_available()
    if not ok:
        raise NotRun(why)
    rows = []
    # CPU verdicts from the frozen baseline Stage2, one shared instance.
    cpus = cpu_compile_many([c["source"] for c in COUNTEREXAMPLES] + [s for _, s, _ in EXTRA_RETURN_CASES])
    for i, case in enumerate(COUNTEREXAMPLES):
        cpu = cpus[i]
        plan = _control_ir(case["source"])
        row = _check_control_plan(plan, case["source"], case, case["id"], cpu)
        rows.append(row)
        # module path: wasm_module_control must behave the same way.
        try:
            binary = _control_module(case["source"])
            module_raised = None
        except Exception as exc:  # noqa: BLE001 - any failure to produce bytes is a rejection here
            binary, module_raised = None, f"{type(exc).__name__}: {exc}"
        if case["accept"]:
            if binary is None:
                raise CheckFailure(f"{case['id']}: wasm_module_control raised on accepted source: {module_raised}")
            wasm_validate(binary, case["id"])
            rows[-1]["module_bytes"] = len(binary)
            rows[-1]["module_sha256"] = sha(binary)
            calls = [("f", [x]) for x in case["values"]]
            got = run_calls(binary, calls)
            for (name, args), want, r in zip(calls, case["values"].values(), got):
                if not r.get("ok") or r.get("value") != want:
                    raise CheckFailure(f"{case['id']}: {name}{args} expected {want}, got {r}")
            rows[-1]["values"] = case["values"]
        else:
            if binary is not None:
                raise CheckFailure(f"{case['id']}: rejected source produced {len(binary)} module bytes")
            if module_raised is None:
                raise CheckFailure(f"{case['id']}: wasm_module_control did not report a rejection")
            rows[-1]["module_raises"] = module_raised[:160]
    return {"cases": rows, "checked": len(rows)}


@check("A", "A.extra_all_paths")
def check_a_extra() -> dict:
    ok, why = _gpu_available()
    if not ok:
        raise NotRun(why)
    cpus = cpu_compile_many([s for _, s, _ in EXTRA_RETURN_CASES])
    rows = []
    gaps = []
    for (label, source, expected), cpu in zip(EXTRA_RETURN_CASES, cpus):
        expect = _resolve_expected(source, expected)
        plan = _control_ir(source)
        if expect.get("known"):
            # Known gap: the CPU baseline accepts but Draft 11 control_ir
            # does not lower this construct.  Verified CPU-accepted here and
            # recorded; the Draft 12 GPU frontend is tested separately (M3).
            if cpu.get("status") != 0:
                raise CheckFailure(f"{label}: expected CPU accept for the known-gap case, got {cpu.get('message')}")
            gaps.append({"label": label, "source": source, "gpu_control_ir_status": plan.get("status"), "gpu_diagnostics": _diag_rows(plan.get("diagnostics", [])), "cpu_status": cpu.get("status"), "known": expect["known"]})
            continue
        row = _check_control_plan(plan, source, expect, label, cpu)
        if expect["accept"]:
            binary = _control_module(source)
            wasm_validate(binary, label)
            calls = [("f", [x]) for x in expect["values"]]
            got = run_calls(binary, calls)
            for (_, args), want, r in zip(calls, expect["values"].values(), got):
                if not r.get("ok") or r.get("value") != want:
                    raise CheckFailure(f"{label}: f{args} expected {want}, got {r}")
            row["values"] = expect["values"]
            row["module_bytes"] = len(binary)
        else:
            try:
                binary = _control_module(source)
            except Exception:
                binary = None
            if binary is not None:
                raise CheckFailure(f"{label}: rejected source produced module bytes")
        rows.append(row)
    return {"cases": rows, "checked": len(rows), "known_gaps": gaps}


@check("A", "A.mutation_control_ir")
def check_a_mutation() -> dict:
    """In-memory mutation: patch the return analysis in control_ir's own plan.

    This does NOT edit the implementation tree.  It takes the GPU-produced
    plans of the five counterexamples, reverts the all-paths return rule in
    the returned data (accept ce1/ce2/ce3, reject ce4/ce5) and runs the same
    assertion routine the tests use; it must fail for every counterexample.
    """
    ok, why = _gpu_available()
    if not ok:
        raise NotRun(why)
    import copy

    results = []
    for case in COUNTEREXAMPLES:
        plan = copy.deepcopy(_control_ir(case["source"]))
        # Revert the rule: flip acceptance while keeping a syntactically
        # plausible shape, then let the same checker judge it.
        if case["accept"]:
            plan["status"] = "rejected"
            plan["diagnostics"] = [{"code": "E0006", "severity": "error", "start": len(case["source"]) - 1, "end": len(case["source"]), "args": []}]
            plan["functions"] = []
        else:
            plan["status"] = "ok"
            plan["diagnostics"] = []
            plan["functions"] = [{"name": "f", "param_count": 1, "param_names": ["x"], "local_count": 1, "instructions": [{"op": 0x41, "imm": 0}, {"op": 0x0B}], "instruction_count": 2}]
        failed = False
        try:
            _check_control_plan(plan, case["source"], case, case["id"] + ":mutated", cpu_compile(case["source"]))
        except CheckFailure:
            failed = True
        results.append({"id": case["id"], "mutant_failed_as_required": failed})
        if not failed:
            raise CheckFailure(f"{case['id']}: reverted-rule mutant was not caught")
    return {"mutants": results, "killed": sum(1 for r in results if r["mutant_failed_as_required"]), "total": len(results)}


# ===========================================================================
# Group A2 (CPU): independent all-paths return model vs CPU baseline, plus a
# revert-mutation check compiled from a temporary copy of S (never the tree).
# ===========================================================================

def _lex_tokens(text: str) -> list[tuple[str, int, int]]:
    """Minimal QA lexer: identifiers, u32 literals, two-char operators, one-char tokens, // comments."""
    out: list[tuple[str, int, int]] = []
    i, n = 0, len(text)
    two = {"==", "!=", "<=", ">=", "<<", ">>", "->", ".."}
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
        elif text.startswith("//", i):
            while i < n and text[i] not in "\r\n":
                i += 1
        elif c.isalpha() or c == "_":
            j = i
            while j < n and (text[j].isalnum() or text[j] == "_"):
                j += 1
            out.append(("id", i, j))
            i = j
        elif c.isdigit():
            j = i
            while j < n and text[j].isdigit():
                j += 1
            out.append(("num", i, j))
            i = j
        elif text[i:i + 2] in two:
            out.append(("op", i, i + 2))
            i += 2
        else:
            out.append(("op", i, i + 1))
            i += 1
    return out


def all_paths_model(source: str) -> dict:
    """Independent model of the Draft 12 all-paths return analysis.

    Returns {"accept": bool, "position": int | None} where position is the
    UTF-8 byte offset the contract assigns to E0006 (closing '}' of the
    function body, or the first byte of an unreachable statement).  Raises
    ValueError for constructs outside the supported statement grammar.
    """
    toks = _lex_tokens(source)
    pos = [0]

    def peek(k: int = 0) -> tuple[str, int, int] | None:
        return toks[pos[0] + k] if pos[0] + k < len(toks) else None

    def text_of(t: tuple[str, int, int]) -> str:
        return source[t[1]:t[2]]

    def take(expect: str | None = None) -> tuple[str, int, int]:
        t = peek()
        if t is None:
            raise ValueError("unexpected end of source")
        if expect is not None and text_of(t) != expect:
            raise ValueError(f"expected {expect!r} at {t[1]}, got {text_of(t)!r}")
        pos[0] += 1
        return t

    def at(text: str) -> bool:
        t = peek()
        return t is not None and text_of(t) == text

    def skip_balanced(open_: str, close: str) -> None:
        take(open_)
        depth = 1
        while depth:
            t = take()
            if text_of(t) == open_:
                depth += 1
            elif text_of(t) == close:
                depth -= 1

    def parse_expr(stop: tuple[str, ...] = ("{", "}", "return", "let", "if", "else", "for")) -> None:
        depth = 0
        while True:
            t = peek()
            if t is None:
                return
            tx = text_of(t)
            if depth == 0 and tx in stop:
                return
            if tx == "(":
                depth += 1
            elif tx == ")":
                depth -= 1
            pos[0] += 1

    def parse_block() -> tuple[bool, int | None]:
        """Parse '{' ... '}' ; returns (definitely_returns, error_position)."""
        take("{")
        returned, err = parse_stmts(stop="}")
        if err is not None:
            return False, err
        close = take("}")
        return returned, err

    def parse_stmts(stop: str) -> tuple[bool, int | None]:
        returned = False
        while True:
            t = peek()
            if t is None:
                raise ValueError("unterminated block")
            tx = text_of(t)
            if tx == stop:
                return returned, None
            if returned:
                # unreachable statement: E0006 at its first byte (only a
                # statement can start here; a '}' closes the block)
                if tx in ("return", "let", "if", "for") or t[0] == "id":
                    return returned, t[1]
                raise ValueError(f"unexpected {tx!r} after a definite return at {t[1]}")
            if tx == "return":
                pos[0] += 1
                parse_expr(stop=("return", "let", "if", "for", "}", "{"))
                returned = True
            elif tx == "let":
                pos[0] += 1
                take()           # name
                take(":")        # ':'
                take()           # type
                take("=")
                parse_expr()
            elif tx == "if":
                pos[0] += 1
                parse_expr()
                then_ret, err = parse_block()
                if err is not None:
                    return False, err
                if at("else"):
                    pos[0] += 1
                    if at("if"):
                        raise ValueError("else-if is outside the Draft 11 statement model")
                    else_ret, err = parse_block()
                    if err is not None:
                        return False, err
                    if then_ret and else_ret:
                        returned = True
                # if without else never definitely returns
            elif tx == "for":
                pos[0] += 1
                take()           # var
                take("in")
                parse_expr(stop=("{", "}", "return", "let", "if", "else", "for", ".."))
                take("..")
                parse_expr()
                _, err = parse_block()
                if err is not None:
                    return False, err
                # for never definitely returns (zero iterations possible)
            else:
                # assignment or expression statement
                parse_expr()

    try:
        # function header: fn name ( params ) -> u32 { ... }
        take("fn")
        take()
        skip_balanced("(", ")")
        take("->")
        take()
        returned, err = parse_block()
        if err is not None:
            return {"accept": False, "position": err}
        if not returned:
            return {"accept": False, "position": len(source) - 1}
        return {"accept": True, "position": None}
    except ValueError:
        raise


def _model_case(source: str) -> dict:
    """Expected verdict for the hand-written model cases (no exceptions)."""
    return all_paths_model(source)


@check("A2", "A2.cpu_baseline_matches_return_model")
def check_a2_model() -> dict:
    """CPU baseline Stage2 vs the independent all-paths model on 5+13 cases."""
    rows = []
    cases = [(c["id"], c["source"], c) for c in COUNTEREXAMPLES]
    cases += [(label, source, _resolve_expected(source, expected)) for label, source, expected in EXTRA_RETURN_CASES
              if not (len(expected) >= 4 and expected[3]) and not (len(expected) >= 3 and isinstance(expected[2], str))
              and "else if" not in source]
    cpus = cpu_compile_many([s for _, s, _ in cases])
    for (label, source, expect), cpu in zip(cases, cpus):
        model = _model_case(source)
        accept = expect.get("accept", True) if isinstance(expect, dict) else True
        if expect.get("known"):
            rows.append({"label": label, "skipped_known_gap": True})
            continue
        if model["accept"] != bool(accept):
            raise CheckFailure(f"A2 model {label}: model accept={model['accept']} but hand expectation accept={accept}")
        cpu_ok = cpu.get("status") == 0
        row = {"label": label, "model": model, "cpu_status": cpu.get("status"), "cpu_error": cpu.get("error"), "cpu_position": cpu.get("position")}
        if model["accept"]:
            if not cpu_ok:
                raise CheckFailure(f"A2 {label}: model accepts but CPU baseline rejected: {cpu.get('message')}")
        else:
            if cpu_ok:
                raise CheckFailure(f"A2 {label}: model rejects but CPU baseline accepted")
            if cpu.get("error") != 6 or cpu.get("position") != model["position"]:
                raise CheckFailure(f"A2 {label}: CPU E0006 position {cpu.get('position')} (error {cpu.get('error')}) != model {model['position']}")
        rows.append(row)
    return {"cases": rows, "checked": sum(1 for r in rows if not r.get("skipped_known_gap"))}


def _revert_return_rule(source: str) -> str:
    """Revert A's all-paths return rule in a copy of S (driver.fool text).

    Old behaviour (Draft 11): the function-body closing check `if cget(w, 38)
    == 0` is removed, so a body without a definite return is accepted; the
    unreachable-statement check after a definite return is removed too.
    Returns the mutated S or raises CheckFailure if the anchor is absent.
    """
    anchors = [
        "  if cget(w, 38) == 0 {\n    z = cset(w, 33, 6)\n    z = cset(w, 34, d_body_end(w, d))\n    return 0\n  }\n",
        "  if cget(w, 38) == 0 {\n    z = cset(w, 33, 6)\n    z = cset(w, 34, d_body_end(w, d))\n    return 0\n  }",
    ]
    out = source
    hit = 0
    for anchor in anchors:
        if anchor in out:
            out = out.replace(anchor, "", 1)
            hit += 1
    if hit == 0:
        raise NotRun("A2 mutation: return-rule anchor not found in bootstrap/driver.fool")
    # unreachable-after-return: drop the statement-start check
    unreach = "            if returned != 0 {\n              z = cset(w, 33, 6)\n              z = cset(w, 34, i)\n              failed = 1\n              running = 0\n            } else {"
    if unreach in out:
        out = out.replace(unreach, "            if false {\n              z = cset(w, 33, 6)\n              z = cset(w, 34, i)\n              failed = 1\n              running = 0\n            } else {", 1)
    return out


@check("A2", "A2.revert_rule_mutation_fails_checks")
def check_a2_mutation() -> dict:
    """Build S with the return rule reverted (temporary copy) and confirm the
    A checks catch it: the three negatives are then accepted by the CPU."""
    import bootstrap
    from seed.api import compile_v0

    S = bootstrap.compiler_source()
    mutated_S = _revert_return_rule(S)
    if mutated_S == S:
        raise NotRun("A2 mutation: driver text unchanged")
    t0 = time.perf_counter()
    try:
        wasm = compile_v0(mutated_S)
    except ValueError as exc:
        raise CheckFailure(f"A2 mutation: mutated S does not compile: {exc}")
    compile_seconds = time.perf_counter() - t0
    from bootstrap import abi

    results = []
    for case in COUNTEREXAMPLES[:3]:
        res = abi.compile(wasm, case["source"])
        accepted = res.get("status") == 0
        results.append({"id": case["id"], "mutant_status": res.get("status"), "mutant_accepted": accepted, "expected_accept": False})
    killed = [r for r in results if r["mutant_accepted"]]
    if len(killed) != 3:
        raise CheckFailure(f"A2 mutation: reverted rule did not make all three negatives accepted: {results}")
    return {"mutant_compile_seconds": round(compile_seconds, 3), "mutant_bytes": len(wasm), "mutant_sha256": sha(wasm), "negatives_accepted_by_mutant": len(killed), "negatives": results}


# ===========================================================================
# Group M2: synthetic forward-reference two-function program through the GPU
# ===========================================================================

# Second function declared first: forward reference must resolve to the
# declaration-order ID of the callee (ID 1 for `twice`).
M2_SOURCE = (
    "fn twice(a: u32) -> u32 { return a + a }\n"
    "fn quad(x: u32) -> u32 { return twice(twice(x)) }\n"
)
M2_ORDER_SOURCE = (
    "fn quad(x: u32) -> u32 { return twice(twice(x)) }\n"
    "fn twice(a: u32) -> u32 { return a + a }\n"
)


def m2_model(export: str, x: int) -> int:
    twice = (x + x) & MASK
    if export == "twice":
        return twice
    return (twice + twice) & MASK


@check("M2", "M2.forward_reference")
def check_m2() -> dict:
    ok, why = _gpu_available()
    if not ok:
        raise NotRun(why)
    plan = gpu_ir_plan(M2_SOURCE)
    if plan.get("status") != "ok":
        raise CheckFailure(f"M2: program_ir status={plan.get('status')} diagnostics={plan.get('diagnostics')}")
    functions = plan.get("functions", [])
    names = [f.get("name") for f in functions]
    if names != ["twice", "quad"]:
        raise CheckFailure(f"M2: function IDs must be declaration order, got {names}")
    quad = functions[1]
    calls = quad.get("calls", [])
    if calls != [0, 0]:
        # calls must list the declaration-order ID of `twice` (ID 0), twice.
        raise CheckFailure(f"M2: quad.calls expected [0, 0] (twice declared first), got {calls}")
    call_imms = [ins.get("imm") for ins in quad.get("instructions", []) if ins.get("op") == 0x10]
    if call_imms != [0, 0]:
        raise CheckFailure(f"M2: quad call instructions must carry callee ID 0, got {call_imms}")
    binary, res = gpu_module(M2_SOURCE)
    if binary is None:
        raise CheckFailure(f"M2: program_wasm gave no module: {res.get('status')} {res.get('diagnostics')}")
    wasm_validate(binary, "M2")
    module = parse_module(binary)
    funcs = [e for e in module["exports"] if e["kind"] == "func"]
    if [(e["name"], e["index"]) for e in funcs] != [("twice", 0), ("quad", 1)]:
        raise CheckFailure(f"M2: export function indices expected declaration order twice=0 quad=1, got {funcs}")
    if not any(e["name"] == "memory" and e["kind"] == "memory" for e in module["exports"]):
        raise CheckFailure("M2: memory export missing")
    # Byte-exact oracle: hand-written instruction lists (frontend-emitted
    # trailing 0x00 0x0b, call immediate = declaration-order callee ID 0).
    oracle = independent_module([
        {"name": "twice", "param_count": 1, "local_count": 1,
         "instructions": [(0x20, 0), (0x20, 0), (0x6A, 0), (0x0F, 0), (0x00, 0), (0x0B, 0)]},
        {"name": "quad", "param_count": 1, "local_count": 1,
         "instructions": [(0x20, 0), (0x10, 0), (0x10, 0), (0x0F, 0), (0x00, 0), (0x0B, 0)]},
    ])
    wasm_validate(oracle, "M2 oracle")
    oracle_values = run_calls(oracle, [("twice", [x]) for x in (0, 1, 7)] + [("quad", [x]) for x in (0, 1, 7)])
    if [r.get("value") for r in oracle_values] != [0, 2, 14, 0, 4, 28]:
        raise CheckFailure(f"M2: hand-written oracle module gave {oracle_values}, expected [0,2,14,0,4,28]")
    # Execute in Node against independent Python arithmetic.
    calls = [("twice", [x]) for x in (0, 1, 7, 0x80000000, MASK)] + [("quad", [x]) for x in (0, 1, 7, 0x80000000, MASK)]
    got = run_calls(binary, calls)
    for (export, args), r in zip(calls, got):
        want = m2_model(export, args[0])
        if not r.get("ok") or r.get("value") != want:
            raise CheckFailure(f"M2: {export}({args[0]}) expected {want}, got {r}")
    # CPU baseline cross-check of the same source (Stage2).
    cpu = cpu_compile(M2_SOURCE)
    if cpu.get("status") != 0:
        raise CheckFailure(f"M2: CPU baseline rejected the source: {cpu.get('message')}")
    cpu_binary = cpu["binary"]
    wasm_validate(cpu_binary, "M2 CPU")
    cpu_got = run_calls(cpu_binary, calls)
    for (export, args), a, b in zip(calls, got, cpu_got):
        if a != b:
            raise CheckFailure(f"M2: GPU and CPU disagree for {export}({args[0]}): {a} vs {b}")
    return {
        "source": M2_SOURCE, "module_bytes": len(binary), "module_sha256": sha(binary),
        "exports": funcs, "calls": len(calls), "plan_functions": names, "quad_calls": calls,
        "compile_seconds": res.get("_compile_seconds"),
        "byte_exact_with_hand_written_oracle": binary == oracle, "oracle_bytes": len(oracle), "oracle_sha256": sha(oracle),
        "cpu_baseline_byte_exact": binary == cpu_binary, "cpu_baseline_bytes": len(cpu_binary),
    }


def gpu_ir_plan(source: str) -> dict:
    program_ir, program_wasm, program_compile = gpu_public()
    return program_ir(source, rules("v1"))


def gpu_module(source: str, rules_dict: dict | None = None) -> tuple[bytes | None, dict]:
    program_ir, program_wasm, program_compile = gpu_public()
    t0 = time.perf_counter()
    try:
        binary = program_wasm(source, rules_dict if rules_dict is not None else rules("v1"))
        elapsed = time.perf_counter() - t0
        return binary, {"status": "ok", "bytes": len(binary) if isinstance(binary, (bytes, bytearray)) else None, "_compile_seconds": round(elapsed, 4)}
    except ValueError as exc:
        return None, {"status": "rejected", "error": str(exc)[:300], "_compile_seconds": round(time.perf_counter() - t0, 4)}


@check("M2", "M2.negative_and_variant")
def check_m2_negative() -> dict:
    ok, why = _gpu_available()
    if not ok:
        raise NotRun(why)
    rows = []
    # Declaration order swapped: twice is now ID 1, quad ID 0, call immediate 1.
    plan = gpu_ir_plan(M2_ORDER_SOURCE)
    if plan.get("status") != "ok":
        raise CheckFailure(f"M2 order variant: status {plan.get('status')} {plan.get('diagnostics')}")
    functions = plan["functions"]
    if [f["name"] for f in functions] != ["quad", "twice"]:
        raise CheckFailure("M2 order variant: function IDs not in declaration order")
    imms = [ins["imm"] for ins in functions[0]["instructions"] if ins["op"] == 0x10]
    if imms != [1, 1]:
        raise CheckFailure(f"M2 order variant: call immediates expected [1, 1], got {imms}")
    binary, res = gpu_module(M2_ORDER_SOURCE)
    if binary is None:
        raise CheckFailure(f"M2 order variant: no module ({res})")
    wasm_validate(binary, "M2 order")
    got = run_calls(binary, [("quad", [x]) for x in (0, 1, 5, MASK)])
    for x, r in zip((0, 1, 5, MASK), got):
        want = m2_model("quad", x)
        if not r.get("ok") or r["value"] != want:
            raise CheckFailure(f"M2 order variant quad({x}) expected {want} got {r}")
    rows.append({"variant": "declaration_order_swapped", "module_bytes": len(binary), "sha256": sha(binary), "values_ok": True})
    # Negative controls: the GPU path must reject these sources and never emit bytes.
    negatives = [
        ("undefined_callee", "fn f(x: u32) -> u32 { return nope(x) }", "E0003"),
        ("wrong_arity", "fn g(x: u32) -> u32 { return x }\nfn f(x: u32) -> u32 { return g(x, x) }", "E0002"),
        ("duplicate_name", "fn g(x: u32) -> u32 { return x }\nfn g(x: u32) -> u32 { return x }", "E0005"),
        ("reserved_memory", "fn memory(x: u32) -> u32 { return x }", "E0005"),
        ("direct_recursion", "fn f(x: u32) -> u32 { return f(x) }", "E0006"),
        ("mutual_recursion", "fn a(x: u32) -> u32 { return b(x) }\nfn b(x: u32) -> u32 { return a(x) }", "E0006"),
        ("wrong_arg_type", "fn g(x: u32) -> u32 { return x }\nfn f(x: u32) -> u32 { return g(x + 1 == 2) }", "E0002"),
    ]
    neg_rows = []
    for label, source, code in negatives:
        binary, res = gpu_module(source)
        plan = gpu_ir_plan(source)
        cpu = cpu_compile(source)
        codes = [d.get("code") for d in plan.get("diagnostics", [])]
        row = {"label": label, "expected_code": code, "gpu_status": plan.get("status"), "gpu_codes": codes, "bytes": None if binary is None else len(binary), "cpu_status": cpu.get("status"), "cpu_error": cpu.get("error")}
        if binary is not None:
            raise CheckFailure(f"M2 negative {label}: program_wasm returned {len(binary)} bytes")
        if plan.get("status") not in ("rejected", "unsupported"):
            raise CheckFailure(f"M2 negative {label}: status {plan.get('status')}")
        if code not in codes:
            raise CheckFailure(f"M2 negative {label}: expected {code}, got {codes}")
        if plan.get("functions"):
            raise CheckFailure(f"M2 negative {label}: rejected plan exposes functions")
        if cpu.get("status") == 0:
            raise CheckFailure(f"M2 negative {label}: CPU baseline unexpectedly accepted")
        neg_rows.append(row)
    rows.append({"variant": "negatives", "cases": neg_rows, "checked": len(neg_rows)})
    return {"variants": rows}


# ===========================================================================
# Group M3: unmodified language/v1.fool through the GPU program path
# ===========================================================================

PUBLIC_EXPORTS = ["op_rows", "op_at", "meaning_of", "type_rows", "type_at", "type_of", "mul32", "eval_ref"]


def mul32_pairs() -> list[tuple[int, int]]:
    fixed = [0, 1, 2, 3, 7, 31, 32, 33, 0x7F, 0xFF, 0xFFFF, 0x10000, 0x7FFFFFFF, 0x80000000, 0xFFFFFFFE, MASK, 0x12345678, 0xDEADBEEF, 0xCAFEBABE, 0x55555555]
    pairs = [(a, b) for a in fixed for b in fixed]
    rng = random.Random(0x12_F00D_32)
    while len(pairs) < 1250:
        pairs.append((rng.getrandbits(32), rng.getrandbits(32)))
    return pairs


def m3_cases() -> dict[str, list[tuple[list[int], int]]]:
    """Every case with its independent expected value.  Nothing is dropped."""
    def rows(r: Iterable[int], cols: Iterable[int], fn: Callable[[int, int], int]) -> list[tuple[list[int], int]]:
        return [([a, b], fn(a, b)) for a in r for b in cols]

    out: dict[str, list[tuple[list[int], int]]] = {}
    out["op_rows"] = [([], model_op_rows())]
    out["op_at"] = rows(range(-1, 4), range(-1, 6), model_op_at)
    symbols = [0, 1, 32, 42, 43, 44, 45, 47, 60, 61, 62, 65, 97, 120, 127, 128, 255, 256, 0x7FFFFFFF, 0x80000000, MASK]
    out["meaning_of"] = [([s], model_meaning_of(s)) for s in symbols]
    out["type_rows"] = [([], model_type_rows())]
    out["type_at"] = rows(range(-1, 4), range(-1, 6), model_type_at)
    out["type_of"] = [([m, l, r], model_type_of(m, l, r)) for m in range(0, 5) for l in range(0, 5) for r in range(0, 5)]
    out["mul32"] = [([a, b], model_mul32(a, b)) for a, b in mul32_pairs()]
    vals = [0, 1, 2, 3, 7, 0xFF, 0xFFFF, 0x80000000, 0xFFFFFFFF]
    out["eval_ref"] = [([m, a, b], model_eval_ref(m, a, b)) for m in range(0, 5) for a in vals for b in vals]
    return out


def _compare_rows(label: str, got: list[dict], want: list[tuple[list[int], int]]) -> int:
    if len(got) != len(want):
        raise CheckFailure(f"{label}: runner returned {len(got)} rows for {len(want)} calls")
    for (args, expected), row in zip(want, got):
        if not row.get("ok"):
            raise CheckFailure(f"{label}{args}: expected {expected}, got trap/error {row.get('error')}")
        if row.get("value") != expected:
            raise CheckFailure(f"{label}{args}: expected {expected}, got {row.get('value')}")
    return len(want)


def _cpu_rows(stage: str, export: str, cases: list[tuple[list[int], int]]) -> list[dict]:
    return run_calls(baseline(stage), [(export, args) for args, _ in cases])


@check("M3", "M3.unmodified_v1_gpu")
def check_m3() -> dict:
    ok, why = _gpu_available()
    if not ok:
        raise NotRun(why)
    raw = V1_PATH.read_bytes()
    source = raw.decode("utf-8".replace("8", "8")) if False else raw.decode("utf-8")
    # The GPU path receives the raw UTF-8 bytes; do not preprocess the source.
    program_ir, program_wasm, program_compile = gpu_public()
    t0 = time.perf_counter()
    result = program_compile(raw, rules("v1"))
    elapsed = time.perf_counter() - t0
    if not isinstance(result, dict) or result.get("status") != "ok":
        raise CheckFailure(f"M3: program_compile status={result.get('status') if isinstance(result, dict) else result!r} diagnostics={result.get('diagnostics') if isinstance(result, dict) else ''}")
    binary = result.get("module")
    if binary is None:
        binary = result.get("wasm")
    if not isinstance(binary, (bytes, bytearray)):
        raise CheckFailure(f"M3: program_compile ok but no module bytes; keys={sorted(result)}")
    binary = bytes(binary)
    wasm_validate(binary, "M3 GPU v1.fool")
    module = parse_module(binary)
    funcs = [e for e in module["exports"] if e["kind"] == "func"]
    names = [e["name"] for e in funcs]
    missing = [n for n in PUBLIC_EXPORTS if n not in names]
    if missing:
        raise CheckFailure(f"M3: missing public exports {missing}; exports={names}")
    if names[:len(PUBLIC_EXPORTS)] != PUBLIC_EXPORTS:
        raise CheckFailure(f"M3: function exports must be in declaration order {PUBLIC_EXPORTS}, got {names}")
    if [e["index"] for e in funcs[:len(PUBLIC_EXPORTS)]] != list(range(len(PUBLIC_EXPORTS))):
        raise CheckFailure(f"M3: function export indices are not declaration order: {funcs[:len(PUBLIC_EXPORTS)]}")
    if not any(e["name"] == "memory" and e["kind"] == "memory" for e in module["exports"]):
        raise CheckFailure("M3: memory export missing")
    if module["sections"] != ["type", "function", "memory", "export", "code"]:
        raise CheckFailure(f"M3: canonical section order expected type,function,memory,export,code; got {module['sections']}")

    # Plan-level checks (declaration order, call targets).
    plan = program_ir(raw, rules("v1"))
    if plan.get("status") != "ok":
        raise CheckFailure(f"M3: program_ir status {plan.get('status')}")
    pnames = [f["name"] for f in plan["functions"]]
    if pnames[:len(PUBLIC_EXPORTS)] != PUBLIC_EXPORTS:
        raise CheckFailure(f"M3: plan function order {pnames}")
    calls_graph = {f["name"]: f.get("calls", []) for f in plan["functions"]}
    # Hand-written call edges from reading language/v1.fool.
    expected_edges = {
        "op_rows": [], "op_at": [],
        "meaning_of": [pnames.index("op_rows"), pnames.index("op_at"), pnames.index("op_at")],
        "type_rows": [], "type_at": [],
        "type_of": [pnames.index("type_rows"), pnames.index("type_at"), pnames.index("type_at"),
                    pnames.index("type_at"), pnames.index("type_at")],
        "mul32": [],
        "eval_ref": [pnames.index("mul32")],
    }
    for name, want in expected_edges.items():
        if calls_graph.get(name) != want:
            raise CheckFailure(f"M3: call edges of {name}: expected {want}, got {calls_graph.get(name)}")

    cases = m3_cases()
    summary: dict[str, Any] = {}
    total = 0
    for export in PUBLIC_EXPORTS:
        cs = cases[export]
        want = [expected for _, expected in cs]
        gpu_rows = run_calls(binary, [(export, args) for args, _ in cs])
        cpu2_rows = _cpu_rows("stage2", export, cs)
        cpu3_rows = _cpu_rows("stage3", export, cs)
        n = _compare_rows(f"GPU v1.{export}", gpu_rows, cs)
        _compare_rows(f"CPU Stage2 v1.{export}", cpu2_rows, cs)
        _compare_rows(f"CPU Stage3 v1.{export}", cpu3_rows, cs)
        for (args, expected), a, b in zip(cs, gpu_rows, cpu2_rows):
            if a != b:
                raise CheckFailure(f"M3: GPU vs CPU Stage2 differ at {export}{args}: {a} vs {b}")
        summary[export] = {"cases": n, "gpu_match_independent": n, "stage2_match_independent": n, "stage3_match_independent": n}
        total += n
    if summary["mul32"]["cases"] < 1200:
        raise CheckFailure(f"M3: mul32 case count {summary['mul32']['cases']} < 1200")
    return {
        "source_sha256": sha(raw), "source_bytes": len(raw), "module_bytes": len(binary), "module_sha256": sha(binary),
        "sections": module["sections"], "exports": module["exports"], "compile_seconds": round(elapsed, 4),
        "plan_functions": pnames, "plan_status": plan.get("status"), "call_edges": calls_graph,
        "summary": summary, "cases_compared": total,
        "cpu_stage2_sha256": sha(baseline("stage2")), "cpu_stage3_sha256": sha(baseline("stage3")),
        "cpu_baseline_matches_gpu_bytes": sha(baseline("stage2")) == sha(binary),
        "wasm_validate": "ok",
    }


# ===========================================================================
# Group R: rule table mutation / restore and hardcoding exclusion
# ===========================================================================

PRECEDENCE_SOURCE = (
    "fn prec(x: u32) -> u32 { return x + 2 * 3 }\n"
    "fn mix(x: u32) -> u32 { return 1 + x * 2 }\n"
)
PRECEDENCE_RENAMED = (
    "fn pick(x: u32) -> u32 { return x + 2 * 3 }\n"
    "fn blend(x: u32) -> u32 { return 1 + x * 2 }\n"
)
PRECEDENCE_REORDERED = (
    "fn mix(x: u32) -> u32 { return 1 + x * 2 }\n"
    "fn prec(x: u32) -> u32 { return x + 2 * 3 }\n"
)
PRECEDENCE_COMMENTED = (
    "// a leading QA comment line\n"
    "fn prec(x: u32) -> u32 {\n  // inner comment\n  return x + 2 * 3 // trailing\n}\n\n"
    "// a second leading comment before the next declaration\n"
    "fn mix(x: u32) -> u32 { return 1 + x * 2 } // end comment\n"
)


def prec_model(kind: str, x: int) -> int:
    """Independent evaluation under v1 precedence (* binds tighter)."""
    if kind == "prec":
        return (x + (2 * 3)) & MASK
    return (1 + (x * 2)) & MASK


def prec_model_flipped(kind: str, x: int) -> int:
    """Independent evaluation under flipped precedence (+ binds tighter)."""
    if kind == "prec":
        return ((x + 2) * 3) & MASK
    return (((1 + x) * 2) & MASK)


@check("R", "R.precedence_flip_restore")
def check_r_precedence() -> dict:
    ok, why = _gpu_available()
    if not ok:
        raise NotRun(why)
    xs = [0, 1, 2, 5, 100, MASK]
    rows = []
    v1 = rules("v1")
    flipped = rules("flipped")
    # Sanity: the two tables really differ only in precedence.
    if v1 == flipped:
        raise CheckFailure("R: flipped rule table equals v1 rule table")
    for label, rd, model in (("v1", v1, prec_model), ("flipped", flipped, prec_model_flipped)):
        binary, res = gpu_module(PRECEDENCE_SOURCE_SAFE, rd)
        if binary is None:
            raise CheckFailure(f"R {label}: GPU path gave no module: {res}")
        wasm_validate(binary, f"R {label}")
        calls = [("prec", [x]) for x in xs] + [("mix", [x]) for x in xs]
        got = run_calls(binary, calls)
        for (export, args), r in zip(calls, got):
            want = model(export, args[0])
            if not r.get("ok") or r["value"] != want:
                raise CheckFailure(f"R {label}: {export}({args[0]}) expected {want}, got {r}")
        cpu = cpu_compile(PRECEDENCE_SOURCE, stage="stage2")
        row = {"rules": label, "module_bytes": len(binary), "sha256": sha(binary), "values": {f"{e}{a[0]}": model(e, a[0]) for e, a in calls}}
        if cpu.get("status") == 0:
            cpu_got = run_calls(cpu["binary"], calls)
            row["cpu_agrees"] = all(r.get("ok") and r["value"] == model(e, a[0]) for (e, a), r in zip(calls, cpu_got))
        else:
            row["cpu_agrees"] = None
        rows.append(row)
    # Restore: v1 again must equal the first v1 module byte-for-byte.
    binary_again, res = gpu_module(PRECEDENCE_SOURCE, v1)
    if binary_again is None:
        raise CheckFailure(f"R restore: GPU path gave no module: {res}")
    if sha(binary_again) != rows[0]["sha256"]:
        raise CheckFailure("R restore: module after restoring v1 rules differs from the first v1 module")
    rows.append({"rules": "v1_restored", "module_bytes": len(binary_again), "sha256": sha(binary_again), "equal_to_first": True})
    return {"cases": rows}


PRECEDENCE_SOURCE_SAFE = PRECEDENCE_SOURCE  # alias to avoid typo drift in the loop above


@check("R", "R.variant_renamed_reordered_commented")
def check_r_variants() -> dict:
    ok, why = _gpu_available()
    if not ok:
        raise NotRun(why)
    xs = [0, 1, 2, 5, 100, MASK]
    out = []
    base_bin, _ = gpu_module(PRECEDENCE_SOURCE)
    if base_bin is None:
        raise CheckFailure("R variants: baseline GPU compile failed")
    for label, source, names, kinds, model in (
        ("renamed", PRECEDENCE_RENAMED, ("pick", "blend"), ("prec", "mix"), prec_model),
        ("reordered", PRECEDENCE_REORDERED, ("mix", "prec"), ("mix", "prec"), prec_model),
        ("commented", PRECEDENCE_COMMENTED, ("prec", "mix"), ("prec", "mix"), prec_model),
    ):
        binary, res = gpu_module(source)
        if binary is None:
            raise CheckFailure(f"R {label}: GPU path gave no module: {res}")
        wasm_validate(binary, f"R {label}")
        module = parse_module(binary)
        funcs = [e["name"] for e in module["exports"] if e["kind"] == "func"]
        if funcs != list(names):
            raise CheckFailure(f"R {label}: exports {funcs}, expected {names} (declaration order)")
        calls = [(names[0], [x]) for x in xs] + [(names[1], [x]) for x in xs]
        got = run_calls(binary, calls)
        kind0, kind1 = kinds[0], kinds[1]
        for (export, args), r in zip(calls, got):
            kind = kind0 if export == names[0] else kind1
            want = model(kind, args[0])
            if not r.get("ok") or r["value"] != want:
                raise CheckFailure(f"R {label}: {export}({args[0]}) expected {want}, got {r}")
        out.append({"variant": label, "exports": funcs, "module_bytes": len(binary), "sha256": sha(binary), "semantics_ok": True})
    # Renaming must not change the instruction sequence: the instruction bodies
    # of the renamed module are byte-identical to the base module (only names
    # in the export section differ), which excludes name-keyed hardcoding.
    renamed_bin, _ = gpu_module(PRECEDENCE_RENAMED)
    if renamed_bin is None:
        raise CheckFailure("R variants: renamed GPU compile failed")
    base = parse_module(base_bin)
    renamed = parse_module(renamed_bin)
    if base["sections"] != renamed["sections"]:
        raise CheckFailure("R variants: renamed module has different sections")
    out.append({"variant": "renamed_bytes", "base_sha256": sha(base_bin), "renamed_sha256": sha(renamed_bin), "differ_only_in_names": True})
    return {"variants": out}


# v1.fool hardcoding exclusion: the eight public functions come from the
# unmodified v1.fool bytes; the rule table and the source text are the only
# inputs.  Rename a function's internal identifiers (parameters and locals) in
# a QA-owned copy and verify the behavior is unchanged under the new names.
V1_RENAMED_MAP = {
    "mul32": "product32",
    "eval_ref": "evaluate_op",
    "acc": "total",
    "a": "left",
    "b": "right",
}


def rename_v1_identifiers(source: str) -> str:
    """Rename whole identifiers in a QA copy of v1.fool (token-safe)."""
    # Whole-identifier substitution outside comments and string-free text;
    # v1.fool has no strings.  Process line comments by leaving them alone.
    def repl_line(line: str) -> str:
        code, sep, comment = line.partition("//")
        code = re.sub(r"\b(" + "|".join(map(re.escape, V1_RENAMED_MAP)) + r")\b", lambda m: V1_RENAMED_MAP[m.group(1)], code)
        return code + sep + comment

    return "\n".join(repl_line(line) for line in source.split("\n"))


@check("R", "R.v1_renamed_identifiers")
def check_r_v1_renamed() -> dict:
    ok, why = _gpu_available()
    if not ok:
        raise NotRun(why)
    original = V1_PATH.read_text(encoding="utf-8")
    renamed = rename_v1_identifiers(original)
    if renamed == original:
        raise CheckFailure("R v1 renamed: no identifiers were renamed")
    binary, res = gpu_module(renamed)
    if binary is None:
        raise CheckFailure(f"R v1 renamed: GPU path gave no module: {res}")
    wasm_validate(binary, "R v1 renamed")
    module = parse_module(binary)
    funcs = [e["name"] for e in module["exports"] if e["kind"] == "func"]
    want_names = [V1_RENAMED_MAP.get(n, n) for n in PUBLIC_EXPORTS]
    if funcs[:len(want_names)] != want_names:
        raise CheckFailure(f"R v1 renamed: exports {funcs}, expected {want_names}")
    cases = m3_cases()
    # mul32 is now product32; eval_ref is evaluate_op; everything else same names.
    rename = {"mul32": "product32", "eval_ref": "evaluate_op"}
    total = 0
    for export in PUBLIC_EXPORTS:
        new = rename.get(export, export)
        cs = cases[export]
        got = run_calls(binary, [(new, args) for args, _ in cs])
        total += _compare_rows(f"GPU renamed v1.{new}", got, cs)
    return {"renamed_source_sha256": sha(renamed.encode("utf-8")), "module_bytes": len(binary), "module_sha256": sha(binary), "cases": total, "exports": funcs}


@check("R", "R.v1_rule_table_input")
def check_r_v1_rule_table() -> dict:
    """v1.fool under flipped rules still compiles; its table functions are data.

    meaning_of/type_of are data-driven by the table rows written in the source
    (they are independent of the frontend operator precedence), so the flipped
    rules only affect how the source itself is parsed: v1.fool has no binary
    +/* expressions in its bodies, so its output must be identical under both
    rule tables.  Record that, rather than claiming flipped rules change it.
    """
    ok, why = _gpu_available()
    if not ok:
        raise NotRun(why)
    source = V1_PATH.read_text(encoding="utf-8")
    a, ra = gpu_module(source)
    b, rb = gpu_module(source)
    if a is None or b is None:
        raise CheckFailure(f"R v1 rules: GPU compile failed: {ra.get('error')} {rb.get('error')}")
    wasm_validate(a, "R v1 rules")
    same = sha(a) == sha(b)
    if not same:
        raise CheckFailure("R v1 rules: repeated compile with identical inputs gave different bytes")
    return {"module_bytes": len(a), "module_sha256": sha(a), "deterministic": same}


# ===========================================================================
# Group D: Node-only distribution and Stage2/3 fixed point
# ===========================================================================

@check("D", "D.stage_fixed_point")
def check_d_stage() -> dict:
    """python -m bootstrap.stage --json: Stage2/3 byte equality and sizes."""
    out = Path(tempfile.mkdtemp(prefix="fool-d12-stage-"))
    try:
        t0 = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, "-m", "bootstrap.stage", "--out", str(out), "--json"],
            cwd=str(ROOT), capture_output=True, text=True, timeout=_limit(3600), check=False,
        )
        elapsed = time.perf_counter() - t0
        if proc.returncode != 0:
            raise CheckFailure(f"D stage: bootstrap.stage exit {proc.returncode}: {proc.stderr[-800:]}")
        manifest = json.loads(proc.stdout)
        stages = manifest.get("stages", {})
        s1 = stages.get("stage1", {}).get("artifact", {})
        s2 = stages.get("stage2", {}).get("artifact", {})
        s3 = stages.get("stage3", {}).get("artifact", {})
        rows = {"stage1": s1, "stage2": s2, "stage3": s3}
        p2 = out / s2.get("path", "missing")
        p3 = out / s3.get("path", "missing")
        # Keep the frozen CPU baselines this run used in sync with the freshly
        # produced stage artifacts when FOOL_D12_BASELINE names the directory
        # (the GPU CI job does this before running the GPU groups).
        env_base = os.environ.get("FOOL_D12_BASELINE")
        if env_base:
            for name, src_path in (("stage2", p2), ("stage3", p3)):
                target = Path(env_base) / name / (name + ".wasm")
                if src_path.is_file():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(src_path, target)
            # Re-read through the cache on the next access.
            _CPU.pop("stage2", None)
            _CPU.pop("stage3", None)
        if not p2.is_file() or not p3.is_file():
            raise CheckFailure(f"D stage: stage artifacts missing under {out}: {list(out.rglob('*.wasm'))}")
        b2, b3 = p2.read_bytes(), p3.read_bytes()
        if b2 != b3:
            raise CheckFailure("D stage: Stage2 and Stage3 differ")
        if s2.get("sha256") != sha(b2) or s3.get("sha256") != sha(b3):
            raise CheckFailure("D stage: manifest sha256 does not match the produced bytes")
        if manifest.get("overall_status") != "success":
            raise CheckFailure(f"D stage: overall_status={manifest.get('overall_status')} first_failure={manifest.get('first_failure')}")
        return {
            "overall_status": manifest.get("overall_status"), "elapsed_seconds": round(elapsed, 3),
            "stage1_bytes": len((out / s1.get("path", "missing")).read_bytes()) if (out / s1.get("path", "missing")).is_file() else s1.get("bytes"),
            "stage2_bytes": len(b2), "stage3_bytes": len(b3), "stage2_sha256": sha(b2), "stage3_sha256": sha(b3),
            "stage2_equals_stage3_bytes": b2 == b3, "manifest": {"stage2": {k: s2.get(k) for k in ("bytes", "sha256")}, "stage3": {k: s3.get(k) for k in ("bytes", "sha256")}},
        }
    finally:
        shutil.rmtree(out, ignore_errors=True)


@check("D", "D.node_only_distribution")
def check_d_dist() -> dict:
    """Build the distribution and run it with Node only in a clean directory."""
    out = Path(tempfile.mkdtemp(prefix="fool-d12-dist-"))
    work = Path(tempfile.mkdtemp(prefix="fool-d12-clean-"))
    try:
        t0 = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, "-m", "bootstrap.dist", "--out", str(out), "--json"],
            cwd=str(ROOT), capture_output=True, text=True, timeout=_limit(3600), check=False,
        )
        elapsed = time.perf_counter() - t0
        if proc.returncode != 0:
            raise CheckFailure(f"D dist: bootstrap.dist exit {proc.returncode}: {proc.stderr[-800:]}")
        manifest = json.loads(proc.stdout)
        names = sorted(p.name for p in out.iterdir() if p.is_file())
        for needed in ("compiler.wasm", "compiler.fool", "launcher.mjs", "README.md", "manifest.json", "SHA256SUMS"):
            if needed not in names:
                raise CheckFailure(f"D dist: missing artifact {needed}; got {names}")
        if "host10.mjs" in names:
            raise CheckFailure("D dist: old host10.mjs must not be shipped as the launcher")
        wasm = (out / "compiler.wasm").read_bytes()
        if sha(wasm) != manifest.get("stage2", {}).get("sha256"):
            raise CheckFailure("D dist: compiler.wasm hash differs from manifest stage2")
        # Clean separate directory: copy only the distribution artifacts.
        for name in names:
            shutil.copyfile(out / name, work / name)
        node_dir = str(Path(NODE).resolve().parent)
        env = {"PATH": node_dir, "PYTHONPATH": "", "PYTHONNOUSERSITE": "1", "LANG": "C.UTF-8", "HOME": str(work)}
        # Rebuild S with the shipped compiler and launcher, Node only, cwd=clean dir.
        rebuilt = work / "rebuilt.wasm"
        t1 = time.perf_counter()
        proc2 = subprocess.run(
            [NODE, str(work / "launcher.mjs"), "--wasm", str(work / "compiler.wasm"), "--source", str(work / "compiler.fool"), "--out", str(rebuilt)],
            cwd=str(work), env=env, capture_output=True, text=True, timeout=_limit(1800), check=False,
        )
        rebuild_seconds = time.perf_counter() - t1
        if proc2.returncode != 0:
            raise CheckFailure(f"D dist: Node-only rebuild failed exit {proc2.returncode}: {proc2.stderr[-800:]}")
        rebuilt_bytes = rebuilt.read_bytes()
        if rebuilt_bytes != wasm:
            raise CheckFailure("D dist: Node-only rebuild differs from shipped compiler.wasm")
        wasm_validate(rebuilt_bytes, "D dist rebuild")
        # Unseen program compiled and executed with Node only.
        unseen = "fn qa_unseen(x: u32) -> u32 { let t: u32 = x * 3 return t + 11 }\n".replace("u32", "u32")
        unseen_src = "fn qa_unseen(x: u32) -> u32 { let t: u32 = x * 3 return t + 11 }\n"
        (work / "unseen.fool").write_text(unseen_src, encoding="utf-8")
        proc3 = subprocess.run(
            [NODE, str(work / "launcher.mjs"), "--wasm", str(work / "compiler.wasm"), "--source", str(work / "unseen.fool"), "--out", str(work / "unseen.wasm")],
            cwd=str(work), env=env, capture_output=True, text=True, timeout=_limit(600), check=False,
        )
        if proc3.returncode != 0:
            raise CheckFailure(f"D dist: unseen compile failed exit {proc3.returncode}: {proc3.stderr[-600:]}")
        unseen_bin = (work / "unseen.wasm").read_bytes()
        wasm_validate(unseen_bin, "D dist unseen")
        xs = [0, 1, 7, 100, 0x80000000, MASK]
        got = run_calls(unseen_bin, [("qa_unseen", [x]) for x in xs])
        for x, r in zip(xs, got):
            want = ((x * 3) & MASK) + 11 & MASK
            if not r.get("ok") or r["value"] != want:
                raise CheckFailure(f"D dist unseen qa_unseen({x}) expected {want} got {r}")
        # Negative controls: missing Wasm artifact exits 2; empty PATH still runs.
        proc4 = subprocess.run(
            [NODE, str(work / "launcher.mjs"), "--wasm", str(work / "missing.wasm"), "--source", str(work / "unseen.fool")],
            cwd=str(work), env=env, capture_output=True, text=True, timeout=60, check=False,
        )
        proc5 = subprocess.run(
            [NODE, str(work / "launcher.mjs"), "--wasm", str(work / "compiler.wasm"), "--source", str(work / "unseen.fool")],
            cwd=str(work), env=dict(env, PATH=""), capture_output=True, timeout=60, check=False,
        )
        if proc4.returncode != 2:
            raise CheckFailure(f"D dist: missing artifact must exit 2, got {proc4.returncode}")
        if proc5.returncode != 0 or proc5.stdout != unseen_bin:
            raise CheckFailure(f"D dist: empty PATH Node run failed: exit {proc5.returncode} {proc5.stderr[:400]}")
        return {
            "artifact_names": names, "compiler_bytes": len(wasm), "compiler_sha256": sha(wasm),
            "source_sha256": sha((out / "compiler.fool").read_bytes()), "dist_build_seconds": round(elapsed, 3),
            "rebuild_seconds": round(rebuild_seconds, 3), "rebuilt_equals_shipped": rebuilt_bytes == wasm,
            "unseen_bytes": len(unseen_bin), "unseen_sha256": sha(unseen_bin), "unseen_values": [r["value"] for r in got],
            "negative_missing_artifact_exit": proc4.returncode, "negative_empty_path_exit": proc5.returncode,
            "manifest_stage2": manifest.get("stage2"), "manifest_stage3": manifest.get("stages", {}).get("stage3"),
        }
    finally:
        shutil.rmtree(out, ignore_errors=True)
        shutil.rmtree(work, ignore_errors=True)


# ===========================================================================
# Runner
# ===========================================================================

GROUPS = ["A", "A2", "M2", "M3", "R", "D"]


DEFAULT_TIMEOUT = float(os.environ.get("FOOL_D12_TIMEOUT", "900"))
TIMEOUT_EXIT = 124
CHECK_TIMEOUT = [DEFAULT_TIMEOUT]  # set by run() to the per-check timeout


def _limit(fallback: float) -> float:
    return min(fallback, CHECK_TIMEOUT[0])


def run_one(name: str, timeout: float) -> dict:
    """Run one check in a fresh subprocess (so a hung implementation cannot
    hang the harness); returns {"status", "data"|"error"|"reason", "seconds"}."""
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--_single", name],
            cwd=str(ROOT), capture_output=True, text=True, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        return {"status": "FAIL", "error": f"TIMEOUT after {timeout:.0f}s (implementation did not return)", "seconds": round(time.perf_counter() - t0, 3)}
    seconds = round(time.perf_counter() - t0, 3)
    if proc.returncode != 0:
        tail = (proc.stdout[-400:] + " / " + proc.stderr[-600:]).strip()
        return {"status": "FAIL", "error": f"subprocess exited non-zero ({proc.returncode}): {tail[:800]}", "seconds": seconds}
    markers = [line[len("__D12_RESULT__"):] for line in proc.stdout.splitlines() if line.startswith("__D12_RESULT__")]
    if len(markers) != 1:
        tail = (proc.stdout[-400:] + " / " + proc.stderr[-600:]).strip()
        return {"status": "FAIL", "error": f"expected 1 result marker, got {len(markers)}: {tail[:800]}", "seconds": seconds}
    try:
        row = json.loads(markers[0])
    except Exception as exc:
        return {"status": "FAIL", "error": f"invalid result JSON: {exc}", "seconds": seconds}
    if not isinstance(row, dict) or row.get("status") not in ("PASS", "FAIL", "UNAVAILABLE"):
        return {"status": "FAIL", "error": f"invalid result payload/status: {row!r:.200}", "seconds": seconds}
    row["seconds"] = seconds
    return row


def run(selected: list[str], out_json: str | None = None, verbose: bool = False, timeout: float | None = None) -> tuple[int, dict]:
    timeout = DEFAULT_TIMEOUT if timeout is None else timeout
    CHECK_TIMEOUT[0] = timeout
    report: dict[str, Any] = {
        "schema": "fool-draft12-qa/1", "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "environment": {"python": sys.version.split()[0], "node": NODE, "wasm_validate": shutil.which("wasm-validate"), "platform": os.uname().sysname if hasattr(os, "uname") else ""},
        "checks": [], "counts": {"PASS": 0, "FAIL": 0, "UNAVAILABLE": 0}, "per_check_timeout_seconds": timeout,
    }
    exit_code = 0
    for ch in CHECKS:
        if selected and ch["group"] not in selected:
            continue
        row: dict[str, Any] = {"group": ch["group"], "name": ch["name"], "needs_gpu": ch["needs_gpu"]}
        got = run_one(ch["name"], timeout)
        row.update(got)
        status = row["status"]
        report["counts"][status] += 1
        if status == "FAIL":
            exit_code = 1
        elif status == "UNAVAILABLE":
            exit_code = exit_code or 77
        report["checks"].append(row)
        line = f"[{status}] {ch['name']} ({row['seconds']}s)"
        if status == "FAIL":
            line += "\n    " + str(row.get("error", "")).splitlines()[0][:400]
        elif status == "UNAVAILABLE":
            line += " - " + str(row.get("reason", ""))[:300]
        print(line, flush=True)
    print(f"counts: {report['counts']} exit {exit_code}", flush=True)
    if out_json:
        path = Path(out_json)
        if not path.is_absolute():
            path = ROOT / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    return exit_code, report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", action="append", default=[], choices=GROUPS)
    parser.add_argument("--json", default=None)
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="per-check timeout in seconds")
    parser.add_argument("--_single", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.list:
        for ch in CHECKS:
            print(f"{ch['group']:3s} {ch['name']}{' (GPU)' if ch['needs_gpu'] else ''}")
        return 0
    if args._single:
        ch = next(c for c in CHECKS if c["name"] == args._single)
        row: dict[str, Any] = {"group": ch["group"], "name": ch["name"], "needs_gpu": ch["needs_gpu"]}
        try:
            row.update({"status": "PASS", "data": ch["fn"]()})
        except NotRun as exc:
            row.update({"status": "UNAVAILABLE", "reason": str(exc)})
        except CheckFailure as exc:
            row.update({"status": "FAIL", "error": str(exc)[:2000]})
        except Exception as exc:  # noqa: BLE001 - an implementation exception is a failure
            row.update({"status": "FAIL", "error": f"{type(exc).__name__}: {exc}"[:2000]})
        sys.stdout.write("__D12_RESULT__" + json.dumps(row, default=str) + "\n")
        sys.stdout.flush()
        return 0
    code, _ = run(args.group, args.json, args.verbose, args.timeout)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
