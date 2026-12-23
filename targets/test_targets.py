"""E の個別試験入口。

    .venv/bin/python -m targets.test_targets            # 全試験（実 GPU を含む）
    python -m targets.test_targets --cpu                # GPU 不要の CPU 必須群だけ

Wasm は Node.js の V8 WebAssembly（独立した検証器・実行器）、WGSL は wgpu の
実 GPU アダプタ（この環境では Apple M4 / Metal）、Lean は Lean 4.24.0 で検査する。
終了コード: 0 全必須試験 PASS / 1 FAIL あり / 77 必須依存が欠けて未実行あり。

``--cpu`` は実 GPU を必要としない試験（IR 検証、Wasm 生成・実行、WGSL/Lean の
文字列生成、Lean 証明検査）だけを実際に収集して実行する。GPU アダプタは探索すら
しない。収集結果が空、宣言した最小件数を下回る、または必須依存（Node.js、
wasm-validate、Lean）が欠けている場合は緑にならず非ゼロ終了する。
"""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile as _tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import targets  # noqa: E402
from targets import (  # noqa: E402
    IrError,
    adapter_info,
    emit_lean,
    emit_wasm,
    emit_wgsl,
    eval_ir,
    lean_def_name,
    run_wasm,
    run_wgsl,
)
from targets.examples import CHECKS, EXAMPLES, F, G  # noqa: E402
from targets.gen_proofs import TARGET as GENERATED_LEAN, render  # noqa: E402
from targets.ir import ADD, MUL, U32  # noqa: E402
from targets.tests.test_deep_expr import (  # noqa: E402
    test_deep_flat_mul_mixed_right_assoc_and_shared_dag_generation_and_eval,
    test_deep_ir_1025_terms_and_1024_parens_rejected_e0006,
    test_deep_ir_chain_999_1000_1001_1024_generation_and_eval,
    test_deep_ir_cycle_and_deep_invalid_are_deterministic_ir_errors,
    test_deep_ir_deep_parentheses_and_balanced_tree,
    test_deep_ir_right_self_cycle_and_mutual_cycle_rejected,
    test_deep_lean_chain_parentheses_and_balanced_tree_compile_and_eval,
    test_deep_lean_flat_mul_mixed_right_assoc_and_shared_dag_compile_and_eval,
    test_deep_wasm_chain_parentheses_and_balanced_tree,
    test_deep_wasm_flat_mul_mixed_right_assoc_and_shared_dag,
    test_deep_wgsl_chain_parentheses_and_balanced_tree_on_gpu,
    test_deep_wgsl_emission_switches_to_flat_temporaries,
    test_deep_wgsl_flat_mul_mixed_right_assoc_and_shared_dag_on_gpu,
)
from targets.tests.test_flat_ir import (  # noqa: E402
    test_flat_deep_chains_are_non_recursive,
    test_flat_malformed_tables_are_rejected,
    test_flat_module_boundaries_stable_ids_and_positions,
    test_flat_old_generators_are_byte_identical_for_raised_ir,
    test_flat_operand_order_is_preserved_for_commuting_operators,
    test_flat_random_roundtrip_and_eval_agreement,
    test_flat_raised_ir_executes_identically_on_node_wasm,
    test_flat_schema_constants_and_hand_example,
    test_flat_shared_dag_is_preserved_and_evaluated_once,
    test_flat_single_leaves_and_u32_boundaries,
    test_flat_versioned_json_roundtrip_and_version_rejection,
)

MASK = 2**32 - 1
EDGE_INPUTS = [0, 1, 2, 3, 7, 65535, 65536, 2**31 - 1, 2**31, 2**31 + 1, 2**32 - 2, MASK]
EDGE_LITS = [0, 1, 2, 3, 4, 7, 31, 32, 255, 256, 65535, 65536, 2**31 - 1, 2**31, 2**31 + 1, MASK - 1, MASK]

# ---------------------------------------------------------------------------
# Test bookkeeping
# ---------------------------------------------------------------------------

RESULTS: list[tuple[str, str, str]] = []


def test(group: str, gpu: bool = False, needs: tuple = ()):
    """Register a test with its dependency group.

    ``gpu=True`` marks a test that needs a real wgpu adapter.  Everything else
    is part of the CPU required set and must run without any GPU.  ``needs``
    lists extra dependency keys (see ``dependencies()``) for a CPU test whose
    group alone does not imply them.
    """

    def deco(fn):
        fn._group = group
        fn._gpu = gpu
        fn._needs = tuple(needs)
        return fn

    return deco


# Deep-expression tests are defined in targets/tests/test_deep_expr.py (outside
# this module's edit scope) and imported above.  Only the two named *_on_gpu
# tests dispatch shaders; the other imported deep tests are pure CPU.
for _deep_fn in (
    test_deep_flat_mul_mixed_right_assoc_and_shared_dag_generation_and_eval,
    test_deep_ir_1025_terms_and_1024_parens_rejected_e0006,
    test_deep_ir_chain_999_1000_1001_1024_generation_and_eval,
    test_deep_ir_cycle_and_deep_invalid_are_deterministic_ir_errors,
    test_deep_ir_deep_parentheses_and_balanced_tree,
    test_deep_ir_right_self_cycle_and_mutual_cycle_rejected,
    test_deep_lean_chain_parentheses_and_balanced_tree_compile_and_eval,
    test_deep_lean_flat_mul_mixed_right_assoc_and_shared_dag_compile_and_eval,
    test_deep_wasm_chain_parentheses_and_balanced_tree,
    test_deep_wasm_flat_mul_mixed_right_assoc_and_shared_dag,
    test_deep_wgsl_chain_parentheses_and_balanced_tree_on_gpu,
    test_deep_wgsl_emission_switches_to_flat_temporaries,
    test_deep_wgsl_flat_mul_mixed_right_assoc_and_shared_dag_on_gpu,
):
    _deep_fn._gpu = _deep_fn.__name__.endswith("_on_gpu")


def independent_ref(ir: dict, x: int) -> int:
    """Independent Python evaluation used only to cross-check the targets."""
    def go(e):
        if e[0] == "lit":
            return e[2]
        if e[0] == "arg":
            return x
        a, b = go(e[2]), go(e[3])
        if e[0] == ADD:
            return (a + b) & MASK
        if e[0] == MUL:
            return (a * b) & MASK
        raise AssertionError(e)
    return go(ir["body"]) & MASK


def random_expr(rng: random.Random, depth: int):
    if depth <= 0 or rng.random() < 0.28:
        if rng.random() < 0.55:
            return ["arg", U32, 0]
        return ["lit", U32, rng.choice(EDGE_LITS) if rng.random() < 0.6 else rng.randrange(2**32)]
    op = rng.choice([ADD, MUL])
    return [op, U32, random_expr(rng, depth - 1), random_expr(rng, depth - 1)]


def make_random_irs(seed: int, count: int) -> list[dict]:
    rng = random.Random(seed)
    out = []
    for i in range(count):
        depth = 1 + i % 5
        out.append({"name": f"r{i}", "param": "x", "body": random_expr(rng, depth)})
    return out


RANDOM_IRS = make_random_irs(20261223, 24)
RANDOM_XS = [0, 1, 3, 2**31, 2**31 + 1, MASK, 123456789, 0xDEADBEEF]


def lean_binary() -> str | None:
    candidates = [os.environ.get("FOOL_LEAN"), shutil.which("lean"), str(ROOT / ".cache" / "lean" / "bin" / "lean")]
    for c in candidates:
        if c and Path(c).exists():
            return c
    return None


def run_lean(path: Path, timeout: int = 180) -> subprocess.CompletedProcess:
    lean = lean_binary()
    assert lean is not None
    env = dict(os.environ)
    env["PATH"] = str(Path(lean).parent) + os.pathsep + env.get("PATH", "")
    return subprocess.run([lean, str(path)], capture_output=True, text=True, timeout=timeout, env=env)


# ---------------------------------------------------------------------------
# IR validation (pure Python, always runs)
# ---------------------------------------------------------------------------


@test("ir")
def test_ir_validation_rejects_bad_ir():
    bad = [
        [3, U32, ["arg", U32, 0], ["lit", U32, 1]],          # unknown semantic ID
        [ADD, 2, ["arg", U32, 0], ["lit", U32, 1]],          # operator result type bool
        [ADD, U32, ["lit", 2, True], ["lit", U32, 1]],       # bool literal
        [MUL, U32, ["lit", U32, -1], ["lit", U32, 1]],       # negative literal
        [MUL, U32, ["lit", U32, 2**32], ["lit", U32, 1]],    # out of u32 range
        [ADD, U32, ["arg", U32, 1], ["lit", U32, 1]],        # second parameter
        [ADD, U32, ["arg", U32, 0]],                         # missing operand
        [ADD, U32, ["lit", U32, 1], ["lit", U32, 1], ["lit", U32, 1]],
        [],                                                  # empty expression
        "x",                                                 # not a list
    ]
    for body in bad:
        ir = {"name": "bad", "param": "x", "body": body}
        for fn in (emit_wasm, emit_wgsl, emit_lean, eval_ir):
            try:
                if fn is eval_ir:
                    fn(ir, 1)
                else:
                    fn(ir)
            except ValueError:
                pass
            else:
                raise AssertionError(f"{fn.__name__} accepted invalid IR {ir!r}")
    for ir in ({}, {"name": "f", "param": "x"}, {"name": "", "param": "x", "body": ["arg", U32, 0]}):
        for fn in (emit_wasm, emit_wgsl, emit_lean):
            try:
                fn(ir)
            except ValueError:
                pass
            else:
                raise AssertionError(f"{fn.__name__} accepted invalid IR {ir!r}")
    # exactly one function is required
    try:
        emit_wasm([F, G])
    except ValueError:
        pass
    else:
        raise AssertionError("two functions accepted")


@test("ir", needs=("wasm",))
def test_ir_accepts_single_element_list_and_roundtrip():
    assert run_wasm([F], [3]) == [7]
    assert run_wasm(F, []) == []
    assert eval_ir(F, 3) == 7
    for ir in EXAMPLES:
        for x, want in CHECKS[ir["name"]]:
            assert eval_ir(ir, x) == want, (ir["name"], x)


@test("ir")
def test_ir_type_ids_must_be_real_integers():
    """True and 1.0 compare equal to 1 in Python but are not type ID 1."""
    for bogus in (True, 1.0, False, 2.0, "1", None):
        for body in (
            ["lit", bogus, 1],
            ["arg", bogus, 0],
            [ADD, bogus, ["lit", U32, 1], ["arg", U32, 0]],
        ):
            ir = {"name": "badtype", "param": "x", "body": body}
            for fn in (emit_wasm, emit_wgsl, emit_lean, eval_ir):
                try:
                    if fn is eval_ir:
                        fn(ir, 1)
                    else:
                        fn(ir)
                except ValueError:
                    pass
                else:
                    raise AssertionError(f"{fn.__name__} accepted type ID {bogus!r} in {body!r}")
    # A bool semantic ID / expression head is not an integer either.
    for body in ([True, U32, ["lit", U32, 1], ["lit", U32, 2]],):
        for fn in (emit_wasm, emit_wgsl, emit_lean):
            try:
                fn({"name": "badsem", "param": "x", "body": body})
            except ValueError:
                pass
            else:
                raise AssertionError(f"{fn.__name__} accepted semantic ID True")


@test("ir", needs=("wasm",))
def test_inputs_are_validated():
    for bad in ([-1], [2**32], [True], ["3"], [1.0], "12", 3):
        for fn in (run_wasm, run_wgsl):
            try:
                fn(F, bad)
            except ValueError:
                pass
            else:
                raise AssertionError(f"{fn.__name__} accepted xs={bad!r}")


# ---------------------------------------------------------------------------
# Wasm (Node V8 independent runtime)
# ---------------------------------------------------------------------------


@test("wasm")
def test_wasm_contract_example():
    assert run_wasm(F, [3, 2147483648]) == [7, 1]


@test("wasm")
def test_wasm_fixed_examples():
    for ir in EXAMPLES:
        xs = [x for x, _ in CHECKS[ir["name"]]]
        want = [w for _, w in CHECKS[ir["name"]]]
        got = run_wasm(ir, xs)
        assert got == want, (ir["name"], got, want)


@test("wasm")
def test_wasm_random_irs():
    for ir in RANDOM_IRS:
        want = [independent_ref(ir, x) for x in RANDOM_XS]
        got = run_wasm(ir, RANDOM_XS)
        assert got == want, (ir["name"], got, want)


@test("wasm")
def test_wasm_binary_validates_with_wabt():
    validator = shutil.which("wasm-validate")
    if validator is None:
        # A missing required validator must not turn this test into a silent pass.
        raise AssertionError("wasm-validate (WABT) is required for the CPU Wasm validation test")
    with _tempfile.TemporaryDirectory(prefix="fool-wabt-") as tmp:
        for ir in EXAMPLES + RANDOM_IRS:
            wasm = emit_wasm(ir)
            assert wasm[:8] == b"\x00asm\x01\x00\x00\x00"
            p = Path(tmp) / f"{ir['name']}.wasm"
            p.write_bytes(wasm)
            proc = subprocess.run([validator, str(p)], capture_output=True, text=True)
            assert proc.returncode == 0, (ir["name"], proc.stderr)


# ---------------------------------------------------------------------------
# WGSL (wgpu on the real GPU)
# ---------------------------------------------------------------------------


@test("wgsl", gpu=True)
def test_wgsl_contract_example():
    assert run_wgsl(F, [3, 2147483648]) == [7, 1]
    info = adapter_info()
    print(f"    adapter: {info}")
    assert info["backend_type"], info


@test("wgsl", gpu=True)
def test_wgsl_fixed_examples():
    for ir in EXAMPLES:
        xs = [x for x, _ in CHECKS[ir["name"]]]
        want = [w for _, w in CHECKS[ir["name"]]]
        got = run_wgsl(ir, xs)
        assert got == want, (ir["name"], got, want)


@test("wgsl", gpu=True)
def test_wgsl_workgroup_boundaries():
    xs_all = [(i * 2654435761) & MASK for i in range(1000)]
    want_all = [independent_ref(F, x) for x in xs_all]
    for n in (0, 1, 2, 7, 31, 32, 63, 64, 65, 127, 128, 129, 191, 192, 193, 1000):
        got = run_wgsl(F, xs_all[:n])
        assert got == want_all[:n], (n, got[:5], want_all[:5])


@test("wgsl", gpu=True)
def test_wgsl_random_irs():
    for ir in RANDOM_IRS:
        want = [independent_ref(ir, x) for x in RANDOM_XS]
        got = run_wgsl(ir, RANDOM_XS)
        assert got == want, (ir["name"], got, want)


@test("wgsl")
def test_wgsl_and_wasm_are_generated_not_embedded():
    src = emit_wgsl(F)
    assert "outputs[gid.x] = (1u + (x * 2u));" in src
    assert "7u" not in src
    src_g = emit_wgsl(G)
    assert "outputs[gid.x] = ((1u + x) * 2u);" in src_g
    wasm = emit_wasm(F)
    # i32.const 1, local.get 0, i32.const 2, i32.mul, i32.add
    assert bytes.fromhex("4101200041026c6a") in wasm
    wasm_g = emit_wasm(G)
    assert bytes.fromhex("410120006a41026c") in wasm_g


# WGSL keywords and reserved words (WGSL specification, §"Keywords" and
# §"Reserved words").  The generator emits only the fixed identifiers below;
# user-controlled IR names never become WGSL identifiers.
WGSL_KEYWORDS = {
    "alias", "break", "case", "const", "const_assert", "continue", "continuing",
    "default", "diagnostic", "discard", "else", "enable", "false", "fn", "for",
    "if", "let", "loop", "override", "requires", "return", "struct", "switch",
    "true", "var", "while",
}
WGSL_RESERVED = {
    "NULL", "Self", "abstract", "active", "alignas", "alignof", "as", "asm",
    "asm_fragment", "async", "attribute", "auto", "await", "become", "binding_array",
    "cast", "catch", "class", "co_await", "co_return", "co_yield", "coherent",
    "column_major", "common", "compile", "compile_fragment", "concept", "const_cast",
    "consteval", "constexpr", "constinit", "crate", "debugger", "decltype", "delete",
    "demote", "demote_to_helper", "do", "dynamic_cast", "enum", "explicit", "export",
    "extends", "extern", "external", "fallthrough", "filter", "final", "finally",
    "friend", "from", "fxgroup", "get", "goto", "groupshared", "highp", "impl",
    "implements", "import", "inline", "instanceof", "interface", "layout", "lowp",
    "macro", "macro_rules", "match", "mediump", "meta", "mod", "module", "move",
    "mut", "mutable", "namespace", "new", "nil", "noexcept", "noinline",
    "nointerpolation", "noperspective", "null", "nullptr", "of", "operator", "package",
    "packoffset", "partition", "pass", "patch", "pixelfragment", "precise",
    "precision", "premerge", "priv", "protected", "pub", "public", "readonly", "ref",
    "regardless", "register", "reinterpret_cast", "require", "resource", "restrict",
    "self", "set", "shared", "sizeof", "smooth", "snorm", "static", "static_assert",
    "static_cast", "std", "subroutine", "super", "target", "template", "this",
    "thread_local", "throw", "trait", "try", "type", "typedef", "typeid", "typename",
    "typeof", "union", "unless", "unorm", "unsafe", "unsized", "use", "using",
    "varying", "virtual", "when", "where", "with", "writeonly", "yield",
}


@test("wgsl", gpu=True)
def test_wgsl_fixed_identifiers_and_reserved_ir_names():
    from targets import wgsl as wgsl_mod

    emitted_idents = {
        wgsl_mod.IDENT_INPUTS, wgsl_mod.IDENT_OUTPUTS, wgsl_mod.IDENT_ENTRY,
        wgsl_mod.IDENT_GID, wgsl_mod.IDENT_LOCAL,
    }
    assert emitted_idents.isdisjoint(WGSL_KEYWORDS | WGSL_RESERVED), emitted_idents
    cases = [
        ("loop", "override"), ("struct", "var"), ("var", "fn"), ("override", "let"),
        ("let", "const"), ("alias", "input"), ("a\nfn evil() { return; }", "where"),
        ("where", "unif_hint"),
    ]
    for i, (name, param) in enumerate(cases):
        ir = {"name": name, "param": param,
              "body": [ADD, U32, ["arg", U32, 0], ["lit", U32, i]]}
        src = emit_wgsl(ir)
        assert "\nfn evil" not in src, "IR name broke out of the WGSL header comment"
        xs = [0, 1, 4294967295]
        want = [(x + i) & MASK for x in xs]
        assert run_wgsl(ir, xs) == want, (name, param)


# ---------------------------------------------------------------------------
# Lean 4
# ---------------------------------------------------------------------------


@test("lean")
def test_lean_emit_shape():
    src = emit_lean(F)
    assert "import Init.Data.BitVec.Basic" in src
    assert "def fool_f (x : BitVec 32) : BitVec 32 :=" in src
    assert "(BitVec.ofNat 32 1 + (x * BitVec.ofNat 32 2))" in src
    assert lean_def_name(F) == "fool_f"
    src_g = emit_lean(G)
    assert "((BitVec.ofNat 32 1 + x) * BitVec.ofNat 32 2)" in src_g
    # The binder is always x, regardless of the IR parameter name.
    weird = {"name": "k", "param": "fun", "body": ["arg", U32, 0]}
    assert "def fool_k (x : BitVec 32) : BitVec 32 :=" in emit_lean(weird)


@test("lean")
def test_lean_binder_is_always_x_for_every_parameter_name():
    # Includes Lean keywords and reserved tokens that are easy to miss in a
    # hand-written blocklist (where, unif_hint, macro_rules, ...).
    params = [
        "where", "unif_hint", "macro_rules", "macro", "syntax", "elab", "match",
        "let", "fun", "do", "in", "theorem", "lemma", "calc", "suffices", "by",
        "x", "y", "_x", "x'", "λx", "x y", "∀",
    ]
    lines = ["import Init.Data.BitVec.Basic", "set_option linter.unusedVariables false", ""]
    for i, param in enumerate(params):
        ir = {"name": f"bind{i}", "param": param, "body": ["arg", U32, 0]}
        src = emit_lean(ir)
        def_lines = [l for l in src.splitlines() if l.startswith("def ")]
        assert def_lines == [f"def fool_bind{i} (x : BitVec 32) : BitVec 32 :="], (param, def_lines)
        lines += [l for l in src.splitlines()
                  if not l.startswith("import ") and not l.startswith("--")]
        lines.append(f"#eval fool_bind{i} {i + 1}#32")
    with TempLean(".lean") as path:
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        proc = run_lean(path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = [l.strip() for l in proc.stdout.splitlines()
           if re.fullmatch(r"0x[0-9a-fA-F]+#32", l.strip())]
    assert len(out) == len(params), (out, proc.stdout, proc.stderr)
    assert [int(v.split("#")[0], 16) for v in out] == [i + 1 for i in range(len(params))]


@test("lean")
def test_lean_names_are_sanitized_and_cannot_inject_code():
    names = ["where", "unif_hint", "macro_rules", "match", "let", "fun", "def",
             "fool_f", "123abc", "a-b", "a\n#eval 99", "λx", "é"]
    lines = ["import Init.Data.BitVec.Basic", "set_option linter.unusedVariables false", ""]
    for i, name in enumerate(names):
        ir = {"name": name, "param": "where", "body": ["lit", U32, i + 1]}
        src = emit_lean(ir)
        defname = lean_def_name(ir)
        assert re.fullmatch(r"fool_[A-Za-z0-9_]+", defname), (name, defname)
        assert src.count("\ndef ") == 1, (name, src)
        assert "#eval 99" not in src, "function name broke out of the Lean header comment"
        assert "def fool_where" not in src or name == "where"
        lines += [l for l in src.splitlines()
                  if not l.startswith("import ") and not l.startswith("--")]
        lines.append(f"#eval {defname} 0#32")
    with TempLean(".lean") as path:
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        proc = run_lean(path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = [l.strip() for l in proc.stdout.splitlines()
           if re.fullmatch(r"0x[0-9a-fA-F]+#32", l.strip())]
    assert len(out) == len(names), (out, proc.stdout, proc.stderr)
    assert [int(v.split("#")[0], 16) for v in out] == [i + 1 for i in range(len(names))]


@test("lean")
def test_generated_lean_examples_are_up_to_date():
    assert GENERATED_LEAN.read_text(encoding="utf-8") == render(), "run python -m targets.gen_proofs"


@test("lean")
def test_lean_proofs_compile_and_axioms():
    expected_axioms = {
        "Mul32.lean": [
            "'Fool.Mul32.run_invariant' depends on axioms:",
            "'Fool.Mul32.mul32_eq_mul' depends on axioms:",
        ],
        "RedAt.lean": [
            "'Fool.RedAt.index_lt_length' depends on axioms:",
            "'Fool.RedAt.intermediates_fit' depends on axioms:",
            "'Fool.RedAt.machineIdx_toNat' depends on axioms:",
            "'Fool.RedAt.red_at_safe' depends on axioms:",
        ],
        "GeneratedExamples.lean": ["does not depend on any axioms"],
    }
    for name, needles in expected_axioms.items():
        path = ROOT / "proofs" / name
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"\b(sorry|admit)\b", text), f"forbidden proof escape in {name}"
        proc = run_lean(path)
        out = proc.stdout + proc.stderr
        assert proc.returncode == 0, f"{name}: {out}"
        assert "error" not in out.lower().replace("error-free", ""), f"{name}: {out}"
        assert "sorryAx" not in out, f"{name}: {out}"
        for needle in needles:
            assert needle in proc.stdout, f"{name}: missing {needle!r} in {proc.stdout}"
        print(f"    {name}: axioms -> " + " | ".join(
            line for line in proc.stdout.splitlines() if "axioms" in line))


@test("lean")
def test_ir_semantics_proof_compiles_and_axioms():
    """G's tree/flat-IR semantics proof needs GeneratedExamples.olean first.

    ``proofs/IrSemantics.lean`` imports ``GeneratedExamples``.  A bare
    ``lean proofs/IrSemantics.lean`` fails because no olean exists next to the
    source, so build ``GeneratedExamples.olean`` into a temporary directory and
    run the second step with ``LEAN_PATH`` pointing at it.
    """
    path = ROOT / "proofs" / "IrSemantics.lean"
    generated = ROOT / "proofs" / "GeneratedExamples.lean"
    assert path.is_file(), "proofs/IrSemantics.lean is missing"
    text = path.read_text(encoding="utf-8")
    assert not re.search(r"\b(sorry|admit|native_decide)\b", text), "forbidden proof escape in IrSemantics.lean"
    lean = lean_binary()
    assert lean is not None, "Lean binary is required"
    with _tempfile.TemporaryDirectory(prefix="fool-lean-ir-") as tmp:
        env = dict(os.environ)
        env["PATH"] = str(Path(lean).parent) + os.pathsep + env.get("PATH", "")
        first = subprocess.run(
            [lean, "-o", str(Path(tmp) / "GeneratedExamples.olean"), str(generated)],
            capture_output=True, text=True, timeout=300, env=env,
        )
        assert first.returncode == 0, f"GeneratedExamples.olean build failed: {first.stdout}{first.stderr}"
        env["LEAN_PATH"] = tmp
        second = subprocess.run([lean, str(path)], capture_output=True, text=True, timeout=300, env=env)
    out = second.stdout + second.stderr
    assert second.returncode == 0, f"IrSemantics.lean: {out}"
    assert "error" not in out.lower().replace("error-free", ""), f"IrSemantics.lean: {out}"
    assert "sorryAx" not in out, f"IrSemantics.lean: {out}"
    # Every reported axiom must be one of the two standard axioms G declared;
    # no sorryAx / Classical.choice / native_decide trust.
    allowed = {"propext", "Quot.sound"}
    axioms = {}
    for line in second.stdout.splitlines():
        m = re.fullmatch(r"'Fool\.IrSemantics\.([A-Za-z0-9_']+)' (?:depends on axioms: \[([^\]]*)\]|does not depend on any axioms)", line.strip())
        if not m:
            continue
        names = [] if m.group(2) is None else [a.strip() for a in m.group(2).split(",") if a.strip()]
        axioms[m.group(1)] = set(names)
        assert set(names) <= allowed, f"IrSemantics.lean: {m.group(1)} depends on unexpected axioms {names}"
    for theorem in (
        "compile_correct",
        "evalFlat_lower",
        "evalFlat_eq_eval_tree",
        "fool_f_eq_eval",
        "fool_g_eq_eval",
        "fool_poly_eq_eval",
        "fool_wrap_eq_eval",
        "fool_deep_right_eq_eval",
        "fool_deep_left_eq_eval",
    ):
        assert theorem in axioms, f"IrSemantics.lean: no #print axioms output for {theorem}"
    assert axioms["compile_correct"] == {"propext"}, axioms["compile_correct"]
    print(f"    IrSemantics.lean: {len(axioms)} theorems, axioms -> propext/Quot.sound only; no sorryAx")


@test("lean")
def test_lean_random_eval_matches():
    lines = ["import Init.Data.BitVec.Basic", "set_option linter.unusedVariables false", ""]
    for ir in RANDOM_IRS:
        emitted = emit_lean(ir)
        lines += [l for l in emitted.splitlines() if not l.startswith("import ") and not l.startswith("--")]
        lines.append("")
    queries: list[tuple[str, int, int]] = []
    for ir in RANDOM_IRS:
        for x in (0, 1, 3, 2**31, MASK, 0xDEADBEEF):
            queries.append((ir["name"], x, independent_ref(ir, x)))
            lines.append(f"#eval {lean_def_name(ir)} {x}#32")
    with TempLean(".lean") as path:
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        proc = run_lean(path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "error" not in proc.stderr.lower(), proc.stderr
    out = [l.strip() for l in proc.stdout.splitlines() if re.fullmatch(r"0x[0-9a-fA-F]+#32", l.strip())]
    assert len(out) == len(queries), (len(out), len(queries), out[:5])
    for line, (name, x, want) in zip(out, queries):
        m = re.fullmatch(r"0x([0-9a-fA-F]+)#32", line)
        assert m, (name, x, line)
        got = int(m.group(1), 16)
        assert got == want, (name, x, got, want)


class TempLean:
    def __init__(self, suffix: str):
        self.suffix = suffix
        self.path: Path | None = None

    def __enter__(self) -> Path:
        fd, name = _tempfile.mkstemp(prefix="fool-lean-", suffix=self.suffix)
        os.close(fd)
        self.path = Path(name)
        return self.path

    def __exit__(self, *exc):
        if self.path is not None:
            self.path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# CPU runner self-checks: collection must be real and gaps must not be green
# ---------------------------------------------------------------------------


@test("ir")
def test_cpu_collection_is_nonempty_and_excludes_gpu_tests():
    tests = collect_tests(True)
    assert len(tests) >= CPU_MIN_TESTS, (len(tests), CPU_MIN_TESTS)
    assert validate_cpu_collection(tests) is None, validate_cpu_collection(tests)
    names = {name for name, _ in tests}
    assert all(not getattr(fn, "_gpu", False) for _, fn in tests)
    assert all(fn._group in CPU_GROUPS for _, fn in tests), sorted({fn._group for _, fn in tests})
    # Tests that dispatch shaders on a real GPU adapter are not CPU tests.
    for gpu_only in (
        "test_wgsl_contract_example",
        "test_wgsl_fixed_examples",
        "test_wgsl_workgroup_boundaries",
        "test_wgsl_random_irs",
        "test_wgsl_fixed_identifiers_and_reserved_ir_names",
        "test_deep_wgsl_chain_parentheses_and_balanced_tree_on_gpu",
        "test_deep_wgsl_flat_mul_mixed_right_assoc_and_shared_dag_on_gpu",
        "test_real_analyzer_ir_when_available",
    ):
        assert gpu_only not in names, gpu_only
    # CPU-side emission and execution tests are really in the collected set.
    for cpu_test in (
        "test_deep_wgsl_emission_switches_to_flat_temporaries",
        "test_wgsl_and_wasm_are_generated_not_embedded",
        "test_deep_wasm_chain_parentheses_and_balanced_tree",
        "test_deep_lean_chain_parentheses_and_balanced_tree_compile_and_eval",
    ):
        assert cpu_test in names, cpu_test
    # Only the two ir tests that execute Wasm need Node beyond pure Python.
    for name, fn in tests:
        needs = tuple(getattr(fn, "_needs", ()))
        if fn._group == "ir":
            assert needs == (("wasm",) if name in ("test_ir_accepts_single_element_list_and_roundtrip", "test_inputs_are_validated") else ()), (name, needs)
    # The full (GPU) run still collects strictly more tests.
    full = collect_tests(False)
    assert len(full) > len(tests)
    assert {name for name, _ in full} - names, "GPU tests disappeared from the full run"


@test("ir")
def test_cpu_runner_refuses_zero_or_incomplete_collection():
    assert validate_cpu_collection([]) is not None
    only_ir = [(name, fn) for name, fn in collect_tests(True) if fn._group == "ir"]
    assert validate_cpu_collection(only_ir) is not None, "incomplete CPU collection must not pass"
    g = globals()
    saved_tests, saved_results = g["collect_tests"], list(RESULTS)
    try:
        g["collect_tests"] = lambda only_cpu: []  # deliberate zero-collection double
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            rc = main(["--cpu"])
        assert rc != 0, "zero collected CPU tests must not exit 0"
        assert "no CPU tests collected" in err.getvalue(), err.getvalue()
    finally:
        g["collect_tests"] = saved_tests
        RESULTS[:] = saved_results


@test("ir")
def test_cpu_runner_missing_dependency_is_not_green():
    # Every required CPU dependency is enforced for the group/test that needs it.
    all_deps = {"wasm": "node", "wabt": "wasm-validate", "lean": "lean"}
    for dep in ("wasm", "wabt", "lean"):
        owners = [(g, None) for g, req in CPU_REQUIRED_DEPS.items() if dep in req]
        owners += [(fn._group, fn) for _, fn in collect_tests(True) if dep in tuple(getattr(fn, "_needs", ()))]
        assert owners, dep
        for group, fn in owners:
            assert cpu_missing_dependencies(group, all_deps, fn) == [], (group, dep)
            assert cpu_missing_dependencies(group, {**all_deps, dep: None}, fn) == [dep], (group, dep)
    # ir's run_wasm checks and lean's Lean execution are explicit per-test
    # needs; WGSL text generation and the runner self-checks are pure Python.
    ir_node = [name for name, fn in collect_tests(True) if fn._group == "ir" and "wasm" in tuple(getattr(fn, "_needs", ()))]
    assert ir_node == ["test_inputs_are_validated", "test_ir_accepts_single_element_list_and_roundtrip"], ir_node
    assert cpu_missing_dependencies("wgsl", {}) == []

    # A wasm CPU test with Node/WABT missing is SKIPped and exits 77, not 0.
    g = globals()
    saved_tests, saved_deps, saved_validate = g["collect_tests"], g["dependencies"], g["validate_cpu_collection"]
    saved_results = list(RESULTS)
    try:
        # Isolate dependency gating from the collection floor: a single wasm
        # test is selected and the collection guard is bypassed for this double.
        g["collect_tests"] = lambda only_cpu: [("test_wasm_contract_example", test_wasm_contract_example)]
        g["validate_cpu_collection"] = lambda tests: None
        g["dependencies"] = lambda probe_gpu=True: {"wasm": None, "wabt": None, "wgsl": None, "lean": None}
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            rc = main(["--cpu"])
        assert rc == 77, rc
        assert RESULTS[-1][1] == "SKIP", RESULTS[-1]
        assert "required CPU dependency missing" in out.getvalue(), out.getvalue()
    finally:
        g["collect_tests"], g["dependencies"], g["validate_cpu_collection"] = saved_tests, saved_deps, saved_validate
        RESULTS[:] = saved_results


# ---------------------------------------------------------------------------
# Optional real integration with the frontend / GPU analyzer (D and C)
# ---------------------------------------------------------------------------


@test("integration", gpu=True)
def test_real_analyzer_ir_when_available():
    """If D/C are present, feed their real normalized IR into all targets.

    This is integration evidence only; E's required tests above use contract IR
    directly and never import the frontend, the GPU compiler or the seed.
    """
    try:
        import frontend  # type: ignore
        import seed.api as seed_api  # type: ignore
    except Exception as exc:
        print(f"    (frontend/seed not available, integration not run: {exc})")
        return
    try:
        rules = seed_api.load_rules()
    except Exception as exc:
        print(f"    (rules not available, integration not run: {exc})")
        return
    sources = {
        "f": "fn f(x:u32)->u32{return 1+x*2}",
        "g": "fn g(x:u32)->u32{return (1+x)*2}",
        "poly": "fn poly(y:u32)->u32{return y*y+3*y+7}",
    }
    for name, source in sources.items():
        want_xs = [x for x, _ in CHECKS[name]]
        want = [w for _, w in CHECKS[name]]
        for reverse in (False, True):
            res = frontend.analyze(source, rules, reverse=reverse)
            assert res["diagnostics"] == [], res["diagnostics"]
            ir = res["ir"][0]
            assert run_wasm(ir, want_xs) == want, (name, reverse, "wasm")
            assert run_wgsl(ir, want_xs) == want, (name, reverse, "wgsl")
            assert eval_ir(ir, want_xs[0]) == want[0]
            # same IR must give identical generated Lean text
            assert emit_lean(ir) == emit_lean(res["ir"][0])
        try:
            from gpu.compiler import analyze as gpu_analyze  # type: ignore
        except Exception:
            continue
        gres = gpu_analyze(source, rules)
        assert gres["diagnostics"] == [], gres["diagnostics"]
        gir = gres["ir"][0]
        assert gir == frontend.analyze(source, rules)["ir"][0]
        assert run_wasm(gir, want_xs) == want
        assert run_wgsl(gir, want_xs) == want


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


CPU_GROUPS = ("ir", "wasm", "wgsl", "lean")
GPU_GROUPS = ("wgsl", "integration")
# Floor for the GPU-free CPU required set.  It must be updated whenever CPU
# tests are intentionally added or removed; a lower count (in particular zero)
# is a collection failure, never a green run.
CPU_MIN_TESTS = 41
CPU_MIN_PER_GROUP = {"ir": 24, "wasm": 7, "wgsl": 1, "lean": 9}
# Dependency keys (see dependencies()) that each CPU group needs by default.
# A test may add more with ``@test(..., needs=(...))``.
CPU_REQUIRED_DEPS = {"ir": (), "wasm": ("wasm", "wabt"), "wgsl": (), "lean": ("lean",)}


def cpu_missing_dependencies(group: str, deps: dict, fn=None) -> list[str]:
    required = tuple(CPU_REQUIRED_DEPS[group]) + tuple(getattr(fn, "_needs", ()))
    return [dep for dep in required if not deps.get(dep)]


def validate_cpu_collection(tests: list) -> str | None:
    """Return an error message when the CPU set is empty, short or incomplete."""
    if not tests:
        return "no CPU tests collected"
    collected = {group: sum(1 for _, fn in tests if fn._group == group) for group in CPU_GROUPS}
    missing_groups = [g for g in CPU_GROUPS if collected[g] == 0]
    if missing_groups:
        return f"no CPU tests collected for groups {missing_groups}"
    short = [f"{g}: {collected[g]} < {CPU_MIN_PER_GROUP[g]}" for g in CPU_GROUPS if collected[g] < CPU_MIN_PER_GROUP[g]]
    if len(tests) < CPU_MIN_TESTS or short:
        return f"{len(tests)} CPU tests collected, floor is {CPU_MIN_TESTS} ({'; '.join(short) or 'total'})"
    return None


def dependencies(probe_gpu: bool = True) -> dict[str, str | None]:
    deps: dict[str, str | None] = {}
    node = os.environ.get("FOOL_NODE") or shutil.which("node")
    deps["wasm"] = node if node else None
    deps["wabt"] = shutil.which("wasm-validate")
    if probe_gpu:
        try:
            info = adapter_info()
            deps["wgsl"] = f"wgpu {info['backend_type']} / {info['device']}"
        except Exception as exc:  # environment dependent
            deps["wgsl"] = None
            print(f"wgsl dependency unavailable: {exc}")
    else:
        deps["wgsl"] = None
    deps["lean"] = lean_binary()
    return deps


def collect_tests(only_cpu: bool) -> list[tuple[str, object]]:
    tests = [(name, fn) for name, fn in globals().items() if name.startswith("test_") and callable(fn)]
    if only_cpu:
        tests = [(name, fn) for name, fn in tests if not getattr(fn, "_gpu", False)]
    order = {"ir": 0, "wasm": 1, "wgsl": 2, "lean": 3, "integration": 4}
    tests.sort(key=lambda item: (order[item[1]._group], item[0]))
    return tests


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="E target tests (IR, Wasm, WGSL, Lean)")
    parser.add_argument(
        "--cpu",
        action="store_true",
        help="run only the GPU-free CPU required tests; never probe wgpu and never go green on 0 collected tests or a missing dependency",
    )
    args = parser.parse_args(argv)
    only_cpu = args.cpu
    print("== mode ==")
    print("  cpu-only (no GPU)" if only_cpu else "  full suite (real GPU tests included)")
    tests = collect_tests(only_cpu)
    if only_cpu:
        collected = {group: sum(1 for _, fn in tests if fn._group == group) for group in CPU_GROUPS}
        print("== cpu collection ==")
        for group in CPU_GROUPS:
            print(f"  {group}: {collected[group]} collected")
        print(f"  total: {len(tests)} collected (floor {CPU_MIN_TESTS})")
        error = validate_cpu_collection(tests)
        if error is not None:
            print(f"FAIL collection: {error}; refusing to report success", file=sys.stderr)
            return 1
    elif not tests:
        print("FAIL collection: no tests collected; refusing to report success", file=sys.stderr)
        return 1
    deps = dependencies(probe_gpu=not only_cpu)
    print("== dependencies ==")
    for k, v in deps.items():
        print(f"  {k}: {v or 'MISSING'}")
    failures = 0
    skipped = 0
    for name, fn in tests:
        group = fn._group
        if only_cpu:
            # No CPU test may be skipped: ir and wasm need Node (ir also runs
            # Wasm), wasm needs wasm-validate, lean needs Lean; wgsl text
            # generation is pure Python.  A missing dependency leaves the run
            # non-green (77).
            missing = cpu_missing_dependencies(group, deps, fn)
            if missing:
                RESULTS.append((group, "SKIP", name))
                skipped += 1
                print(f"SKIP {name} (required CPU dependency missing: {', '.join(missing)})")
                continue
        else:
            missing_needs = [dep for dep in getattr(fn, "_needs", ()) if not deps.get(dep)]
            if missing_needs or (group in deps and not deps[group]) or (group == "integration" and not (deps["wasm"] and deps["wgsl"])):
                RESULTS.append((group, "SKIP", name))
                skipped += 1
                print(f"SKIP {name} ({', '.join(missing_needs) or group} dependency missing)")
                continue
        try:
            fn()
        except Exception:
            failures += 1
            RESULTS.append((group, "FAIL", name))
            print(f"FAIL {name}")
            traceback.print_exc()
        else:
            RESULTS.append((group, "PASS", name))
            print(f"PASS {name}")
    print("\n== summary ==")
    for group in ("ir", "wasm", "wgsl", "lean", "integration"):
        rows = [r for r in RESULTS if r[0] == group]
        if not rows:
            continue
        p = sum(1 for r in rows if r[1] == "PASS")
        f = sum(1 for r in rows if r[1] == "FAIL")
        s = sum(1 for r in rows if r[1] == "SKIP")
        print(f"  {group}: PASS {p} / FAIL {f} / SKIP {s}")
    if failures:
        return 1
    if skipped:
        return 77
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
