"""Regression tests for deep expressions on the E targets.

The frontend accepts expressions up to ``frontend.MAX_EXPR_DEPTH`` (1024)
expression nodes on the longest path and rejects deeper ones with E0006.
Contract-1.0 IR has no depth limit of its own, so the targets must validate,
evaluate, re-encode and emit Wasm/WGSL/Lean without Python recursion for every
expression the frontend accepts (and for hand-written IR deeper still).

These tests are imported by ``targets.test_targets`` so that the existing
entry point ``python -m targets.test_targets`` runs them.  Each test carries
the same ``_group`` marker as the rest of that suite; the runner's dependency
gating therefore still applies (Wasm needs Node, WGSL needs a real wgpu
adapter, Lean needs the Lean binary).  Deep generation, IR validation and the
frontend E0006 boundary are pure Python and always run.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from frontend import MAX_EXPR_DEPTH, analyze  # noqa: E402
from targets import (  # noqa: E402
    IrError,
    check_function,
    emit_lean,
    emit_wasm,
    emit_wgsl,
    eval_ir,
    run_wasm,
    run_wgsl,
)
from targets.ir import ADD, U32  # noqa: E402
from targets.wasm import fn_to_dict  # noqa: E402

MASK = 2**32 - 1
CHAIN_TERMS = (1, 999, 1000, 1001, 1024)
EDGE_XS = [0, 1, 3, 2**31, MASK]
PREFIX = "fn f(x:u32)->u32{return "
SUFFIX = "}"
RULES = json.loads((ROOT / "frontend" / "fixtures" / "v1_rules.json").read_text(encoding="utf-8"))


def deep_test(group: str):
    def deco(fn):
        fn._group = group
        return fn

    return deco


def chain_source(terms: int) -> str:
    """``x+x+...+x`` with ``terms`` operands: a left-deep chain."""
    return PREFIX + "+".join(["x"] * terms) + SUFFIX


def parens_source(depth: int) -> str:
    """``(((...x...)))`` with ``depth`` explicit parenthesis pairs."""
    return PREFIX + "(" * depth + "x" + ")" * depth + SUFFIX


def balanced_expression(leaves: int) -> str:
    """A balanced binary tree of ``+`` with ``leaves`` operands."""
    level = ["x"] * leaves
    while len(level) > 1:
        nxt: list[str] = []
        for i in range(0, len(level) - 1, 2):
            nxt.append("(" + level[i] + "+" + level[i + 1] + ")")
        if len(level) % 2:
            nxt.append(level[-1])
        level = nxt
    return level[0]


def balanced_source(leaves: int) -> str:
    return PREFIX + balanced_expression(leaves) + SUFFIX


def analyze_ok(source: str) -> dict:
    result = analyze(source, RULES)
    assert result["diagnostics"] == [], result["diagnostics"]
    assert len(result["ir"]) == 1, result["ir"]
    return result["ir"][0]


def analyze_e0006(source: str) -> dict:
    result = analyze(source, RULES)
    codes = [(d["code"], d["args"]) for d in result["diagnostics"]]
    assert codes == [("E0006", [str(MAX_EXPR_DEPTH)])], codes
    assert result["ir"] == [], result["ir"]
    return result


def lean_binary() -> str | None:
    candidates = [
        os.environ.get("FOOL_LEAN"),
        shutil.which("lean"),
        str(ROOT / ".cache" / "lean" / "bin" / "lean"),
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    return None


# ---------------------------------------------------------------------------
# IR validation, evaluation and generation (pure Python)
# ---------------------------------------------------------------------------


@deep_test("ir")
def test_deep_ir_chain_999_1000_1001_1024_generation_and_eval():
    for terms in CHAIN_TERMS:
        ir = analyze_ok(chain_source(terms))
        fn = check_function(ir)
        assert fn.name == "f" and fn.param == "x"
        for x in EDGE_XS:
            assert eval_ir(ir, x) == (terms * x) & MASK, (terms, x)
        wasm = emit_wasm(ir)
        assert wasm[:8] == b"\x00asm\x01\x00\x00\x00", terms
        wgsl = emit_wgsl(ir)
        assert "outputs[gid.x]" in wgsl and f"{terms}u" not in wgsl, terms
        lean = emit_lean(ir)
        assert "def fool_f (x : BitVec 32) : BitVec 32 :=" in lean, terms
        # fn_to_dict is the re-encoder used by run_wasm; it must not recurse
        # either, and its nested output must regenerate identical bytes.
        encoded = fn_to_dict(fn)
        assert encoded["name"] == "f" and encoded["param"] == "x"
        assert emit_wasm(encoded) == wasm, terms


@deep_test("ir")
def test_deep_ir_deep_parentheses_and_balanced_tree():
    # 1023 parens + leaf = depth 1024: accepted; IR drops the parentheses.
    ir = analyze_ok(parens_source(MAX_EXPR_DEPTH - 1))
    assert ir == {"name": "f", "param": "x", "body": ["arg", U32, 0]}
    for x in EDGE_XS:
        assert eval_ir(ir, x) == x
    assert emit_wasm(ir)[:8] == b"\x00asm\x01\x00\x00\x00"
    assert "outputs[gid.x] = x;" in emit_wgsl(ir)
    assert "BitVec 32 :=" in emit_lean(ir)

    # Balanced trees have logarithmic depth: wide trees are accepted even
    # beyond 1024 leaves because the limit counts nodes on a path.
    for leaves in (1024, 1025):
        ir = analyze_ok(balanced_source(leaves))
        check_function(ir)
        for x in EDGE_XS:
            assert eval_ir(ir, x) == (leaves * x) & MASK, (leaves, x)
        assert emit_wasm(ir)[:8] == b"\x00asm\x01\x00\x00\x00"
        assert "outputs[gid.x]" in emit_wgsl(ir)
        assert "def fool_f (x : BitVec 32) : BitVec 32 :=" in emit_lean(ir)


@deep_test("ir")
def test_deep_ir_1025_terms_and_1024_parens_rejected_e0006():
    # 1025 binary operands put 1025 nodes on the path: E0006, empty IR.
    analyze_e0006(chain_source(MAX_EXPR_DEPTH + 1))
    # Parenthesis nodes also count: 1024 pairs + leaf = depth 1025.
    analyze_e0006(parens_source(MAX_EXPR_DEPTH))


@deep_test("ir")
def test_deep_ir_cycle_and_deep_invalid_are_deterministic_ir_errors():
    # A hand-written cyclic IR is invalid input, not a RecursionError.
    cyclic = [ADD, U32, ["arg", U32, 0], ["arg", U32, 0]]
    cyclic[2] = cyclic
    bad = {"name": "f", "param": "x", "body": cyclic}
    for fn in (check_function, emit_wasm, emit_wgsl, emit_lean, lambda v: eval_ir(v, 1)):
        for _ in range(2):
            try:
                fn(bad)
            except RecursionError:
                raise AssertionError("cyclic IR raised RecursionError")
            except IrError as exc:
                assert "cyclic IR node" in str(exc) and "body.left" in str(exc), str(exc)
            else:
                raise AssertionError("cyclic IR was accepted")

    # A malformed leaf below 3000 binary nodes reports an IrError with its
    # full path; it must not overflow the interpreter stack.
    body = ["lit", 2, 1]  # wrong literal type deep down
    for _ in range(3000):
        body = [ADD, U32, body, ["arg", U32, 0]]
    try:
        check_function({"name": "f", "param": "x", "body": body})
    except IrError as exc:
        text = str(exc)
        assert text.endswith("literal type must be u32 (1), got 2"), text[-80:]
        assert text.startswith("body.left.left."), text[:40]
    else:
        raise AssertionError("malformed deep IR was accepted")

    # Sharing a finished subtree (a DAG, not a cycle) remains accepted.
    leaf = ["arg", U32, 0]
    shared = {"name": "shared", "param": "x", "body": [ADD, U32, leaf, leaf]}
    check_function(shared)
    assert eval_ir(shared, 5) == 10


@deep_test("ir")
def test_deep_wgsl_emission_switches_to_flat_temporaries():
    # A chain of n terms has binary-node height n-1.  Height <= 192 keeps the
    # contract-1.0 nested printed shape; deeper trees use let temporaries so
    # the shader's bracket nesting stays at 1 (Metal's limit is 256).
    shallow = emit_wgsl(analyze_ok(chain_source(193)))
    assert "let t0:" not in shallow
    assert "outputs[gid.x] = (" in shallow
    deep = emit_wgsl(analyze_ok(chain_source(194)))
    assert "let t0: u32 = x + x;" in deep
    assert "let t192: u32 = t191 + x;" in deep
    assert "outputs[gid.x] = t192;" in deep
    assert "outputs[gid.x] = (" not in deep


# ---------------------------------------------------------------------------
# Wasm: WABT validation and Node (V8) execution
# ---------------------------------------------------------------------------


@deep_test("wasm")
def test_deep_wasm_chain_parentheses_and_balanced_tree():
    cases: list[tuple[str, int, str]] = [
        (f"chain_{n}", n, chain_source(n)) for n in CHAIN_TERMS
    ]
    cases.append(("parens_1023", 1, parens_source(MAX_EXPR_DEPTH - 1)))
    cases.append(("balanced_1024", 1024, balanced_source(1024)))
    cases.append(("balanced_1025", 1025, balanced_source(1025)))
    validator = shutil.which("wasm-validate")
    if validator is None:
        print("    (wasm-validate not found; Node WebAssembly.validate still runs)")
    with tempfile.TemporaryDirectory(prefix="fool-deep-wabt-") as tmp:
        for label, multiplier, source in cases:
            ir = analyze_ok(source)
            wasm = emit_wasm(ir)
            assert wasm[:8] == b"\x00asm\x01\x00\x00\x00", label
            if validator is not None:
                path = Path(tmp) / f"{label}.wasm"
                path.write_bytes(wasm)
                proc = subprocess.run([validator, str(path)], capture_output=True, text=True)
                assert proc.returncode == 0, (label, proc.stderr)
            want = [(multiplier * x) & MASK for x in EDGE_XS]
            got = run_wasm(ir, EDGE_XS)
            assert got == want, (label, got, want)


# ---------------------------------------------------------------------------
# WGSL: real GPU compilation, dispatch and readback (wgpu)
# ---------------------------------------------------------------------------


@deep_test("wgsl")
def test_deep_wgsl_chain_parentheses_and_balanced_tree_on_gpu():
    # 1 uses the nested shape; 194 is the first flat-temporary chain; 259 is
    # the smallest chain that failed Metal's bracket limit before the flat
    # emission; 999/1000/1001/1024 cover the M1 depth boundary.
    cases: list[tuple[str, int, str]] = [
        (f"chain_{n}", n, chain_source(n)) for n in (1, 194, 259, 999, 1000, 1001, 1024)
    ]
    cases.append(("parens_1023", 1, parens_source(MAX_EXPR_DEPTH - 1)))
    cases.append(("balanced_1024", 1024, balanced_source(1024)))
    cases.append(("balanced_1025", 1025, balanced_source(1025)))
    for label, multiplier, source in cases:
        ir = analyze_ok(source)
        want = [(multiplier * x) & MASK for x in EDGE_XS]
        got = run_wgsl(ir, EDGE_XS)
        assert got == want, (label, got, want)


# ---------------------------------------------------------------------------
# Lean: the generated definitions must compile and evaluate in Lean 4
# ---------------------------------------------------------------------------


@deep_test("lean")
def test_deep_lean_chain_parentheses_and_balanced_tree_compile_and_eval():
    cases: list[tuple[str, int, str]] = [
        (f"chain_{n}", n, chain_source(n)) for n in CHAIN_TERMS
    ]
    cases.append(("parens_1023", 1, parens_source(MAX_EXPR_DEPTH - 1)))
    cases.append(("balanced_1024", 1024, balanced_source(1024)))
    cases.append(("balanced_1025", 1025, balanced_source(1025)))
    lines = ["import Init.Data.BitVec.Basic", "set_option linter.unusedVariables false", ""]
    queries: list[tuple[str, int, int]] = []
    for label, multiplier, source in cases:
        ir = dict(analyze_ok(source))
        ir["name"] = label
        emitted = emit_lean(ir)
        for line in emitted.splitlines():
            if line.startswith("import ") or line.startswith("--"):
                continue
            lines.append(line)
        lines.append("")
        for x in (3, MASK):
            queries.append((label, x, (multiplier * x) & MASK))
            lines.append(f"#eval fool_{label} {x}#32")
    lean = lean_binary()
    assert lean is not None, "Lean binary not found"
    with tempfile.TemporaryDirectory(prefix="fool-deep-lean-") as tmp:
        path = Path(tmp) / "Deep.lean"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        env = dict(os.environ)
        env["PATH"] = str(Path(lean).parent) + os.pathsep + env.get("PATH", "")
        proc = subprocess.run([lean, str(path)], capture_output=True, text=True, timeout=300, env=env)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "error" not in proc.stderr.lower(), proc.stderr
    got = [int(m.group(1), 16) for m in re.finditer(r"^0x([0-9a-fA-F]+)#32$", proc.stdout, re.M)]
    assert len(got) == len(queries), (len(got), len(queries), out[-500:])
    for value, (label, x, want) in zip(got, queries):
        assert value == want, (label, x, value, want)
