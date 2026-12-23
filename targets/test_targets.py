"""E の個別試験入口。

    .venv/bin/python -m targets.test_targets

Wasm は Node.js の V8 WebAssembly（独立した検証器・実行器）、WGSL は wgpu の
実 GPU アダプタ（この環境では Apple M4 / Metal）、Lean は Lean 4.24.0 で検査する。
終了コード: 0 全必須試験 PASS / 1 FAIL あり / 77 必須依存が欠けて未実行あり。
"""

from __future__ import annotations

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

MASK = 2**32 - 1
EDGE_INPUTS = [0, 1, 2, 3, 7, 65535, 65536, 2**31 - 1, 2**31, 2**31 + 1, 2**32 - 2, MASK]
EDGE_LITS = [0, 1, 2, 3, 4, 7, 31, 32, 255, 256, 65535, 65536, 2**31 - 1, 2**31, 2**31 + 1, MASK - 1, MASK]

# ---------------------------------------------------------------------------
# Test bookkeeping
# ---------------------------------------------------------------------------

RESULTS: list[tuple[str, str, str]] = []


def test(group: str):
    def deco(fn):
        fn._group = group
        return fn

    return deco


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


@test("ir")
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


@test("ir")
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
        print("    (wasm-validate not found; Node WebAssembly.validate still runs)")
        return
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


@test("wgsl")
def test_wgsl_contract_example():
    assert run_wgsl(F, [3, 2147483648]) == [7, 1]
    info = adapter_info()
    print(f"    adapter: {info}")
    assert info["backend_type"], info


@test("wgsl")
def test_wgsl_fixed_examples():
    for ir in EXAMPLES:
        xs = [x for x, _ in CHECKS[ir["name"]]]
        want = [w for _, w in CHECKS[ir["name"]]]
        got = run_wgsl(ir, xs)
        assert got == want, (ir["name"], got, want)


@test("wgsl")
def test_wgsl_workgroup_boundaries():
    xs_all = [(i * 2654435761) & MASK for i in range(1000)]
    want_all = [independent_ref(F, x) for x in xs_all]
    for n in (0, 1, 2, 7, 31, 32, 63, 64, 65, 127, 128, 129, 191, 192, 193, 1000):
        got = run_wgsl(F, xs_all[:n])
        assert got == want_all[:n], (n, got[:5], want_all[:5])


@test("wgsl")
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


@test("wgsl")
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
# Optional real integration with the frontend / GPU analyzer (D and C)
# ---------------------------------------------------------------------------


@test("integration")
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


def dependencies() -> dict[str, str | None]:
    deps: dict[str, str | None] = {}
    node = os.environ.get("FOOL_NODE") or shutil.which("node")
    deps["wasm"] = node if node else None
    try:
        info = adapter_info()
        deps["wgsl"] = f"wgpu {info['backend_type']} / {info['device']}"
    except Exception as exc:  # environment dependent
        deps["wgsl"] = None
        print(f"wgsl dependency unavailable: {exc}")
    deps["lean"] = lean_binary()
    return deps


def main() -> int:
    deps = dependencies()
    print("== dependencies ==")
    for k, v in deps.items():
        print(f"  {k}: {v or 'MISSING'}")
    tests = [(name, fn) for name, fn in globals().items() if name.startswith("test_") and callable(fn)]
    order = {"ir": 0, "wasm": 1, "wgsl": 2, "lean": 3, "integration": 4}
    tests.sort(key=lambda item: (order[item[1]._group], item[0]))
    failures = 0
    skipped = 0
    for name, fn in tests:
        group = fn._group
        if (group in deps and not deps[group]) or (group == "integration" and not (deps["wasm"] and deps["wgsl"])):
            RESULTS.append((group, "SKIP", name))
            skipped += 1
            print(f"SKIP {name} ({group} dependency missing)")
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
