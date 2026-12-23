"""Regression tests for Draft 09 C: multiple declarations, calls and linking.

These tests assert the legacy oracle's extra fields (``ir``, ``exports``,
``functions``), so they use the explicit compatibility path
``bootstrap.run_legacy``.  The normal ABI v2 path is covered by
``bootstrap/tests/test_draft12_api.py``.

Run from the repository root:

    python3 -m unittest -v bootstrap.tests.test_multi
    python3 bootstrap/tests/test_multi.py -v
"""
from __future__ import annotations

import hashlib
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bootstrap  # noqa: E402

SINGLE = "fn f(x: u32) -> u32 { return x + 1 }"
FORWARD = (
    "fn main(x: u32) -> u32 { return twice(x) + 1 }\n"
    "fn twice(y: u32) -> u32 { return y + y }"
)
NESTED = (
    "fn main(x: u32) -> u32 { return add(mul(x, 3), one()) }\n"
    "fn add(a: u32, b: u32) -> u32 { return a + b }\n"
    "fn mul(a: u32, b: u32) -> u32 { return a * b }\n"
    "fn one() -> u32 { return 1 }"
)


def validate(binary: bytes) -> None:
    subprocess.run(["wasm-validate", "-"], input=binary, check=True)


def run_one(source: str, xs=None):
    (result,) = bootstrap.run_legacy([dict(source=source, xs=xs or [])])
    return result


def call(fn: str, *args):
    return {"fn": fn, "args": list(args)}


class MultiDeclaration(unittest.TestCase):
    def test_single_function_path_is_unchanged(self):
        result = run_one(SINGLE, [3])
        self.assertEqual(result["values"], [4])
        self.assertEqual(result["ir"], [{"name": "f", "param": "x", "body": [1, 1, ["arg", 1, 0], ["lit", 1, 1]]}])
        self.assertEqual(len(result["binary"]), 58)
        self.assertEqual(
            result["binary"].hex(),
            "0061736d0100000001060160017f017f030201000789808080000181808080006600000a9180808000018b808080000020004181808080006a0b",
        )

    def test_forward_reference_and_nested_calls_execute(self):
        result = run_one(FORWARD, [call("main", 5), call("twice", 21)])
        self.assertNotIn("error", result)
        self.assertEqual(result["values"], [11, 42])
        self.assertEqual(result["exports"], ["main", "twice", "memory"])
        self.assertEqual([f["name"] for f in result["functions"]], ["main", "twice"])
        validate(result["binary"])

        nested = run_one(NESTED, [call("main", 4), call("add", 2, 3), call("mul", 6, 7), call("one")])
        self.assertEqual(nested["values"], [13, 5, 42, 1])
        self.assertEqual(nested["exports"], ["main", "add", "mul", "one", "memory"])
        validate(nested["binary"])

    def test_arguments_are_full_expressions(self):
        source = (
            "fn main(x: u32) -> u32 { return add(twice(x + 1), twice(x * 2)) + add(1, 2) }\n"
            "fn add(a: u32, b: u32) -> u32 { return a + b }\n"
            "fn twice(y: u32) -> u32 { return y + y }"
        )
        result = run_one(source, [call("main", 5)])
        self.assertEqual(result["values"], [12 + 20 + 3])
        validate(result["binary"])

        precedence = run_one(
            "fn main(x: u32) -> u32 { return 1 + twice(x) * 3 }\n"
            "fn twice(y: u32) -> u32 { return y + y }",
            [call("main", 5)],
        )
        self.assertEqual(precedence["values"], [31])

    def test_callee_and_parameter_names_live_in_different_namespaces(self):
        source = (
            "fn g(f: u32) -> u32 { return f(1) + f }\n"
            "fn f(x: u32) -> u32 { return x * 10 }"
        )
        result = run_one(source, [call("g", 4)])
        self.assertEqual(result["values"], [14])
        validate(result["binary"])

    def test_deterministic_binary_and_declaration_order_numbering(self):
        first = run_one(FORWARD, [call("main", 5)])
        second = run_one(FORWARD, [call("main", 5)])
        self.assertEqual(first["binary"], second["binary"])
        self.assertEqual(hashlib.sha256(first["binary"]).hexdigest(), hashlib.sha256(second["binary"]).hexdigest())

        reordered_source = (
            "fn twice(y: u32) -> u32 { return y + y }\n"
            "fn main(x: u32) -> u32 { return twice(x) + 1 }"
        )
        reordered = run_one(reordered_source, [call("twice", 21), call("main", 5)])
        self.assertEqual(reordered["values"], [42, 11])
        self.assertEqual(reordered["exports"], ["twice", "main", "memory"])
        self.assertNotEqual(reordered["binary"], first["binary"])

    def test_default_xs_targets_first_declared_function(self):
        result = run_one(FORWARD, [[5]])
        self.assertEqual(result["values"], [11])

    def test_duplicate_function_name_is_rejected(self):
        source = "fn a() -> u32 { return 1 }\nfn a() -> u32 { return 2 }"
        result = run_one(source)
        self.assertEqual((result["error"], result["position"]), (5, source.index("a()", 10)))

    def test_reserved_memory_name_is_rejected(self):
        source = "fn memory() -> u32 { return 1 }\nfn b() -> u32 { return 2 }"
        result = run_one(source)
        self.assertEqual((result["error"], result["position"]), (5, source.index("memory")))

    def test_undefined_callee_is_rejected(self):
        source = "fn a() -> u32 { return missing(1) }\nfn b() -> u32 { return 2 }"
        result = run_one(source)
        self.assertEqual((result["error"], result["position"]), (3, source.index("missing")))

    def test_arity_mismatch_is_rejected(self):
        for call_text in ("b()", "b(1, 2)"):
            source = f"fn a() -> u32 {{ return {call_text} }}\nfn b(x: u32) -> u32 {{ return x }}"
            with self.subTest(call_text=call_text):
                result = run_one(source)
                self.assertEqual((result["error"], result["position"]), (2, source.index("b(")))

    def test_direct_recursion_is_rejected(self):
        source = "fn a(x: u32) -> u32 { return a(x) }\nfn b() -> u32 { return 1 }"
        result = run_one(source)
        self.assertEqual((result["error"], result["position"]), (6, source.index("a(x) }")))

    def test_single_declaration_self_recursion_is_rejected(self):
        source = "fn a(x: u32) -> u32 { return a(x) }"
        result = run_one(source)
        self.assertEqual((result["error"], result["position"]), (6, source.index("a(x) }")))

    def test_mutual_and_indirect_recursion_are_rejected(self):
        mutual = "fn a(x: u32) -> u32 { return b(x) }\nfn b(x: u32) -> u32 { return a(x) }"
        result = run_one(mutual)
        self.assertEqual((result["error"], result["position"]), (6, mutual.index("b(x) }")))

        indirect = (
            "fn a(x: u32) -> u32 { return b(x) }\n"
            "fn b(x: u32) -> u32 { return c(x) }\n"
            "fn c(x: u32) -> u32 { return a(x) }"
        )
        result = run_one(indirect)
        self.assertEqual((result["error"], result["position"]), (6, indirect.index("b(x) }")))

    def test_non_recursive_dag_is_accepted(self):
        source = (
            "fn a(x: u32) -> u32 { return b(x) + c(x) }\n"
            "fn b(x: u32) -> u32 { return c(x) + 1 }\n"
            "fn c(x: u32) -> u32 { return x }"
        )
        result = run_one(source, [call("a", 4)])
        self.assertEqual(result["values"], [9])
        validate(result["binary"])

    def test_high_function_indices_and_recursion_bitset(self):
        functions = [f"fn f{i}() -> u32 {{ return {i} }}" for i in range(40)]
        functions.append("fn top() -> u32 { return f39() + f0() }")
        result = run_one("\n".join(functions), [call("top")])
        self.assertEqual(result["values"], [39])
        self.assertEqual(result["exports"][-2:], ["top", "memory"])
        validate(result["binary"])

        cyclic = [f"fn f{i}() -> u32 {{ return {i} }}" for i in range(40)]
        cyclic[0] = "fn f0() -> u32 { return f35() }"
        cyclic[35] = "fn f35() -> u32 { return f0() }"
        result = run_one("\n".join(cyclic))
        self.assertEqual(result["error"], 6)
        self.assertEqual(result["position"], len("fn f0() -> u32 { return "))

    def test_expression_errors_in_later_declaration(self):
        cases = [
            ("fn a() -> u32 { return 1 }\nfn b(x: u32) -> u32 { return y + 1 }", 3, "y + 1"),
            ("fn a() -> u32 { return 1 }\nfn b() -> u32 { return true }", 2, "true"),
            ("fn a() -> u32 { return 1 }\nfn b() -> u32 { return 4294967296 }", 4, "4294967296"),
            ("fn a() -> u32 { return 1 }\nfn b() -> u32 { return 1 + }", 1, "}"),
            ("fn a() -> u32 { return 1 }\nfn b() -> u32 { return 2", 1, None),
        ]
        for source, error, needle in cases:
            with self.subTest(source=source):
                result = run_one(source)
                self.assertEqual(result["error"], error)
                if needle is not None:
                    self.assertEqual(result["position"], source.rindex(needle))
                else:
                    self.assertEqual(result["position"], len(source))

    def test_duplicate_parameter_in_second_declaration(self):
        source = "fn a() -> u32 { return 1 }\nfn b(x: u32, x: u32) -> u32 { return x }"
        result = run_one(source)
        self.assertEqual((result["error"], result["position"]), (5, source.rindex("x: u32")))


class ControlFlowWithCalls(unittest.TestCase):
    """A's control flow and C's calls combined across declarations."""

    def test_forward_call_to_if_else_callee(self):
        source = (
            "fn main(x: u32) -> u32 { return pick(x) + 1 }\n"
            "fn pick(x: u32) -> u32 { if x < 3 { return 10 } else { return 20 } }"
        )
        result = run_one(source, [call("main", 1), call("main", 5)])
        self.assertEqual(result["values"], [11, 21])
        validate(result["binary"])

    def test_bool_returning_call_in_condition_and_bool_argument(self):
        source = (
            "fn is_small(x: u32) -> bool { return x < 3 }\n"
            "fn eq(a: bool, b: bool) -> bool { return a == b }\n"
            "fn main(x: u32) -> u32 { if is_small(x) { return 1 } else { return 2 } }\n"
            "fn same(x: u32) -> bool { return eq(x < 3, true) }"
        )
        result = run_one(source, [call("main", 2), call("main", 3), call("same", 2), call("same", 3)])
        self.assertEqual(result["values"], [1, 2, 1, 0])
        self.assertEqual(result["exports"], ["is_small", "eq", "main", "same", "memory"])
        validate(result["binary"])

    def test_bool_returning_function_used_as_u32_is_rejected(self):
        source = "fn flag() -> bool { return true }\nfn main() -> u32 { return flag() + 1 }"
        result = run_one(source)
        self.assertEqual((result["error"], result["position"]), (2, source.index("flag() + 1")))

    def test_call_argument_types_are_checked(self):
        cases = [
            ("fn takes(x: u32) -> u32 { return x }\nfn main() -> u32 { return takes(true) }", "true"),
            ("fn takes(b: bool) -> u32 { if b { return 1 } return 0 }\nfn main() -> u32 { return takes(3) }", "3"),
            ("fn num() -> u32 { return 1 }\nfn main() -> u32 { if num() { return 1 } return 0 }", "num()"),
        ]
        for source, marker in cases:
            with self.subTest(source=source):
                result = run_one(source)
                self.assertEqual((result["error"], result["position"]), (2, source.rindex(marker)))

    def test_call_errors_inside_control_flow(self):
        cases = [
            ("fn a(x: u32) -> u32 { if x == 0 { return a(x) } return 0 }\nfn b() -> u32 { return 1 }", 6, "a(x) }"),
            ("fn a(x: u32) -> u32 { if x == 0 { return 1 } else { return nope(x) } }\nfn b() -> u32 { return 1 }", 3, "nope"),
            ("fn f(x: u32) -> bool { return x < 3 }\nfn main(x: u32) -> u32 { if f() { return 1 } return 0 }", 2, "f()"),
        ]
        for source, error, marker in cases:
            with self.subTest(source=source):
                result = run_one(source)
                self.assertEqual((result["error"], result["position"]), (error, source.index(marker)))

    def test_control_flow_errors_in_later_declaration(self):
        unreachable = "fn a() -> u32 { return 1 }\nfn b(x: u32) -> u32 { if x == 0 { return 1 } else { return 2 } return 3 }"
        result = run_one(unreachable)
        self.assertEqual((result["error"], result["position"]), (6, unreachable.index("return 3")))
        missing = "fn a() -> u32 { return 1 }\nfn b(x: u32) -> u32 { if x == 0 { return 1 } }"
        result = run_one(missing)
        self.assertEqual((result["error"], result["position"]), (6, missing.rindex("}")))

    def test_unclosed_call_is_a_syntax_error(self):
        source = "fn f(x: u32) -> u32 { return x }\nfn main() -> u32 { return f(1 }"
        result = run_one(source)
        self.assertEqual((result["error"], result["position"]), (1, source.rindex("}")))

    def test_nested_calls_in_conditions(self):
        source = (
            "fn twice(y: u32) -> u32 { return y + y }\n"
            "fn one() -> u32 { return 1 }\n"
            "fn main(x: u32) -> u32 { if twice(x) < 7 { if one() == 1 { return 5 } return 6 } return 7 }"
        )
        result = run_one(source, [call("main", 0), call("main", 3), call("main", 4)])
        self.assertEqual(result["values"], [5, 5, 7])
        validate(result["binary"])


if __name__ == "__main__":
    unittest.main()
