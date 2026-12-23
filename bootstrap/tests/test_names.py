"""Declaration-count, call-graph and name tests for Draft 10 A.

The old bootstrap/module.fool ``reaches`` used two u32 words, so
``calls_error`` rejected every program with more than 64 declarations.  The
extended (``let``/``for``/buffer) route in host.mjs used JS Sets and accepted
the same programs.  Adding an unrelated ``let`` to a function therefore
switched routes and changed acceptance at 65 declarations.

Every case here is compiled twice through ``bootstrap.run_legacy`` (the
explicit legacy oracle: the two historical routes of ``host.mjs``):

* the plain source goes through the multi-declaration route (module.fool's
  ``calls_error``/``reaches``);
* the same call graph with ``let z: u32 = 7`` added to one function goes
  through the extended route (runD's JS Set reachability).

Both routes must agree with each other and with the expected error code and
byte position.  The sizes include the old 64-bit boundary and the sizes of
the Draft 09 self-hosted source.

Run from the repository root:

    python3 -m unittest -v bootstrap.tests.test_names
    python3 bootstrap/tests/test_names.py -v
"""
from __future__ import annotations

import subprocess
import sys
import unittest
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bootstrap  # noqa: E402

# 63/64 are the old two-word boundary; 65 is the first rejected size.  112 is
# the Draft 09 self-hosted source size, 127/128/129 straddle the u8 boundary.
BOUNDARY_SIZES = (63, 64, 65, 112, 127, 128, 129)
LARGE_SIZES = (300, 500)


@dataclass(frozen=True)
class Case:
    label: str
    size: int
    plain: str
    extended: str
    # (error code, declaration index, substring inside that declaration's line)
    expected: tuple[int, int, str] | None


def declarations(n: int, names: list[str], body_fn, let_at: int | None) -> str:
    """One line per declaration: ``fn <name>(x: u32) -> u32 { [let] return <expr> }``.

    ``let_at`` is the declaration that receives ``let z: u32 = 7``; the call
    graph and every call position are otherwise identical to the plain source.
    """
    lines = []
    for i in range(n):
        prefix = "let z: u32 = 7 " if i == let_at else ""
        lines.append(f"fn {names[i]}(x: u32) -> u32 {{ {prefix}return {body_fn(i)} }}")
    return "\n".join(lines)


def position_of(source: str, decl_index: int, needle: str) -> int:
    lines = source.split("\n")
    start = sum(len(line) + 1 for line in lines[:decl_index])
    offset = lines[decl_index].rindex(needle)
    return start + offset


def default_names(n: int) -> list[str]:
    return [f"f{i}" for i in range(n)]


def cases_for(n: int) -> list[Case]:
    names = default_names(n)
    out: list[Case] = []

    def add(label: str, body_fn, expected=None, let_at: int | None = None, use_names=None) -> None:
        use_names = use_names if use_names is not None else names
        if let_at is None:
            let_at = n - 1
        plain = declarations(n, use_names, body_fn, None)
        extended = declarations(n, use_names, body_fn, let_at)
        out.append(Case(label, n, plain, extended, expected))

    # --- accepted programs -------------------------------------------------
    # Every declaration calls a later one: forward references only.
    add("forward-chain", lambda i: f"f{i + 1}(x)" if i + 1 < n else "x")
    # A DAG where each declaration has two forward calls.
    add(
        "forward-dag",
        lambda i: (
            f"f{i + 1}(x) + f{i + 2}(x)"
            if i + 2 < n
            else (f"f{i + 1}(x)" if i + 1 < n else "x")
        ),
    )
    # Forward reference to the very last declaration (skipping the middle).
    add("forward-to-last", lambda i: f"f{n - 1}(x)" if i == 0 else "x")

    # --- self recursion ----------------------------------------------------
    mid = n // 2
    add("self-cycle-middle", lambda i: f"f{i}(x)" if i == mid else "x", (6, mid, f"f{mid}("))
    add("self-cycle-first", lambda i: "f0(x)" if i == 0 else "x", (6, 0, "f0("))
    add(
        "self-cycle-last",
        lambda i: f"f{n - 1}(x)" if i == n - 1 else "x",
        (6, n - 1, f"f{n - 1}("),
        let_at=0,
    )

    # --- mutual recursion --------------------------------------------------
    a, b = n // 3, n // 3 + 1
    add(
        "mutual-cycle",
        lambda i: f"f{b}(x)" if i == a else (f"f{a}(x)" if i == b else "x"),
        (6, a, f"f{b}("),
    )

    # --- long cycles -------------------------------------------------------
    # f0 -> f1 -> ... -> f(n-1) -> f0: the first call (in f0) closes the cycle.
    add("long-cycle-forward", lambda i: f"f{(i + 1) % n}(x)", (6, 0, "f1("))
    # f0 -> f(n-1) -> f(n-2) -> ... -> f0: again the first call is the error.
    add(
        "long-cycle-reverse",
        lambda i: f"f{n - 1}(x)" if i == 0 else f"f{i - 1}(x)",
        (6, 0, f"f{n - 1}("),
    )
    # An acyclic prefix that never reaches the cycle; the cycle starts at p.
    p = n // 2
    add(
        "cycle-after-acyclic-prefix",
        lambda i: "x" if i < p else (f"f{i + 1}(x)" if i + 1 < n else f"f{p}(x)"),
        (6, p, f"f{p + 1}("),
    )

    # --- undefined callees -------------------------------------------------
    last = n - 1
    add(
        "undefined-last",
        lambda i: "missing(x)" if i == last else "x",
        (3, last, "missing("),
        let_at=0,
    )
    k = n // 2
    add(
        "undefined-middle-after-forward-chain",
        lambda i: "missing(x)" if i == k else (f"f{i + 1}(x)" if i + 1 < n else "x"),
        (3, k, "missing("),
    )

    # --- arity mismatches --------------------------------------------------
    add(
        "arity-too-few-forward",
        lambda i: f"f{i + 1}()" if i == k else (f"f{i + 1}(x)" if i + 1 < n else "x"),
        (2, k, f"f{k + 1}("),
    )
    add(
        "arity-too-many-forward",
        lambda i: f"f{i + 1}(x, x)" if i == k else (f"f{i + 1}(x)" if i + 1 < n else "x"),
        (2, k, f"f{k + 1}("),
    )
    add(
        "arity-too-few-backward",
        lambda i: "f0()" if i == k else "x",
        (2, k, "f0("),
    )

    # --- reserved and duplicate names --------------------------------------
    for idx in sorted({0, min(64, n - 1), n - 1}):
        reserved = names.copy()
        reserved[idx] = "memory"
        add(
            f"reserved-memory-at-{idx}",
            lambda i: "x",
            (5, idx, "memory"),
            let_at=0 if idx == n - 1 else n - 1,
            use_names=reserved,
        )
    for idx in sorted({1, min(64, n - 1), n - 1}):
        duplicated = names.copy()
        duplicated[idx] = duplicated[idx - 1]
        add(
            f"duplicate-name-at-{idx}",
            lambda i: "x",
            (5, idx, f"{duplicated[idx]}("),
            let_at=0 if idx == n - 1 else n - 1,
            use_names=duplicated,
        )
    return out


def compile_both(cases: list[Case]) -> list[tuple[Case, dict, dict]]:
    """Compile all plain and extended sources in two batched run_legacy calls."""
    plain = bootstrap.run_legacy([dict(source=case.plain, xs=[]) for case in cases])
    extended = bootstrap.run_legacy([dict(source=case.extended, xs=[]) for case in cases])
    return list(zip(cases, plain, extended))


class DeclarationCounts(unittest.TestCase):
    """63/64/65/112/127/128/129 declarations through both routes."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.cases = [case for n in BOUNDARY_SIZES for case in cases_for(n)]
        cls.results = compile_both(cls.cases)

    def test_case_matrix_is_complete(self) -> None:
        labels = {case.label for case in self.cases}
        for required in (
            "forward-chain",
            "forward-dag",
            "self-cycle-middle",
            "mutual-cycle",
            "long-cycle-forward",
            "long-cycle-reverse",
            "undefined-last",
            "arity-too-few-forward",
            "reserved-memory-at-64",
            "duplicate-name-at-64",
        ):
            self.assertIn(required, labels)
        # Every boundary size appears, including 65 (the old first rejection).
        self.assertEqual({case.size for case in self.cases}, set(BOUNDARY_SIZES))

    def test_both_routes_match_expected_outcome(self) -> None:
        for case, plain, extended in self.results:
            with self.subTest(size=case.size, case=case.label):
                for route, result in (("plain", plain), ("extended", extended)):
                    if case.expected is None:
                        self.assertNotIn("error", result, f"{route} route rejected an accepted program")
                        self.assertIn("binary", result)
                    else:
                        code, decl_index, needle = case.expected
                        source = case.plain if route == "plain" else case.extended
                        position = position_of(source, decl_index, needle)
                        self.assertEqual(
                            (result.get("error"), result.get("position")),
                            (code, position),
                            f"{route} route",
                        )

    def test_adding_an_unrelated_let_does_not_change_acceptance(self) -> None:
        # This is the exact regression: before the fix, a 65+ function acyclic
        # program was accepted through runD only when some function contained
        # let.  Now plain and let-extended variants agree at every size.
        for case, plain, extended in self.results:
            with self.subTest(size=case.size, case=case.label):
                self.assertEqual(plain.get("error"), extended.get("error"))
                if case.expected is None:
                    self.assertNotIn("error", plain)
                    self.assertNotIn("error", extended)

    def test_forward_and_dag_modules_validate_as_wasm(self) -> None:
        for case, plain, extended in self.results:
            if case.label not in ("forward-chain", "forward-dag"):
                continue
            with self.subTest(size=case.size, case=case.label):
                for route, result in (("plain", plain), ("extended", extended)):
                    self.assertNotIn("error", result, route)
                    subprocess.run(["wasm-validate", "-"], input=result["binary"], check=True)

    def test_accepted_129_function_program_executes(self) -> None:
        n = 129
        lines = [f"fn f{i}(x: u32) -> u32 {{ return f{i + 1}(x) }}" for i in range(n - 1)]
        lines.append(f"fn f{n - 1}(x: u32) -> u32 {{ return x + 1 }}")
        plain = "\n".join(lines)
        extended = "\n".join(
            lines[:-1] + [f"fn f{n - 1}(x: u32) -> u32 {{ let z: u32 = x return z + 1 }}"]
        )
        results = bootstrap.run_legacy(
            [
                dict(source=plain, xs=[{"fn": "f0", "args": [41]}]),
                dict(source=extended, xs=[{"fn": "f0", "args": [41]}]),
            ]
        )
        for route, result in zip(("plain", "extended"), results):
            with self.subTest(route=route):
                self.assertNotIn("error", result)
                self.assertEqual(result["values"], [42])
                subprocess.run(["wasm-validate", "-"], input=result["binary"], check=True)


class HundredsOfDeclarations(unittest.TestCase):
    """Several hundred declarations stay iterative and fast enough to test."""

    @classmethod
    def setUpClass(cls) -> None:
        keep = {
            "forward-chain",
            "self-cycle-middle",
            "long-cycle-forward",
            "long-cycle-reverse",
            "undefined-middle-after-forward-chain",
            "arity-too-few-forward",
            "reserved-memory-at-64",
            "duplicate-name-at-64",
        }
        cls.cases = [
            case for n in LARGE_SIZES for case in cases_for(n) if case.label in keep
        ]
        cls.results = compile_both(cls.cases)

    def test_large_sizes_both_routes(self) -> None:
        self.assertEqual({case.size for case in self.cases}, set(LARGE_SIZES))
        for case, plain, extended in self.results:
            with self.subTest(size=case.size, case=case.label):
                for route, result in (("plain", plain), ("extended", extended)):
                    if case.expected is None:
                        self.assertNotIn("error", result, route)
                        self.assertIn("binary", result)
                    else:
                        code, decl_index, needle = case.expected
                        source = case.plain if route == "plain" else case.extended
                        position = position_of(source, decl_index, needle)
                        self.assertEqual(
                            (result.get("error"), result.get("position")),
                            (code, position),
                            route,
                        )


class CompilerSource(unittest.TestCase):
    def test_c0_compiles_the_updated_compiler(self) -> None:
        wasm = bootstrap.compiler()
        self.assertEqual(wasm[:4], b"\x00asm")


if __name__ == "__main__":
    unittest.main()
