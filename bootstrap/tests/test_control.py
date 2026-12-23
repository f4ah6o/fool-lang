"""Control-flow regression tests for the v0 compiler that compiles itself.

Every case goes through the C0-compiled compiler (bootstrap.compiler) and the
legacy Node host oracle (``bootstrap.run_legacy``: these tests assert the old
``ir``/token fields as well as values); generated modules are checked with
wasm-validate and executed.

Run from the repository root:

    python3 bootstrap/tests/test_control.py -v
    python3 -m unittest discover -s bootstrap/tests -p 'test_control.py' -v
"""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bootstrap  # noqa: E402
from seed import api as seed_api  # noqa: E402

U32 = [0, 1, 2, 2147483647, 2147483648, 4294967294, 4294967295]
ORDERING = {
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
}
OPCODES = {"==": 0x46, "!=": 0x47, "<": 0x49, "<=": 0x4d, ">": 0x4b, ">=": 0x4f}


def validate(binary: bytes) -> None:
    subprocess.run(["wasm-validate", "-"], input=binary, check=True)


def one(source: str, xs: list) -> dict:
    result, = bootstrap.run_legacy([dict(source=source, xs=xs)])
    if "binary" in result:
        validate(result["binary"])
    return result


def error_of(source: str) -> tuple[int, int]:
    result = one(source, [])
    return result["error"], result["position"]


class Comparisons(unittest.TestCase):
    def test_unsigned_matrix_with_boundary_values(self) -> None:
        for symbol, expected in ORDERING.items():
            cases = [
                (f"fn f(x: u32) -> bool {{ return x {symbol} 2147483648 }}",
                 [int(expected(x, 2147483648)) for x in U32]),
                (f"fn f(x: u32) -> bool {{ return 2147483648 {symbol} x }}",
                 [int(expected(2147483648, x)) for x in U32]),
                (f"fn f(x: u32) -> bool {{ return x {symbol} 4294967295 }}",
                 [int(expected(x, 4294967295)) for x in U32]),
                (f"fn f(x: u32) -> bool {{ return x {symbol} 0 }}",
                 [int(expected(x, 0)) for x in U32]),
            ]
            for source, want in cases:
                with self.subTest(source=source):
                    result = one(source, [[x] for x in U32])
                    self.assertNotIn("error", result)
                    self.assertEqual(result["values"], want)

    def test_unsigned_ordering_is_not_signed(self) -> None:
        # 4294967295 is -1 as i32; unsigned comparisons must treat it as the maximum.
        source = "fn f(x: u32) -> bool { return x > 2147483647 }"
        result = one(source, [[x] for x in U32])
        self.assertEqual(result["values"], [0, 0, 0, 0, 1, 1, 1])
        source = "fn f(x: u32) -> bool { return x < 2147483648 }"
        result = one(source, [[x] for x in U32])
        self.assertEqual(result["values"], [1, 1, 1, 1, 0, 0, 0])
        source = "fn f(x: u32) -> bool { return x >= 4294967295 }"
        result = one(source, [[x] for x in U32])
        self.assertEqual(result["values"], [0, 0, 0, 0, 0, 0, 1])

    def test_each_comparison_emits_its_unsigned_opcode(self) -> None:
        for symbol, opcode in OPCODES.items():
            with self.subTest(symbol=symbol):
                source = f"fn f(x: u32) -> bool {{ return x {symbol} 1 }}"
                result = one(source, [[0], [1], [2]])
                self.assertIn(bytes([opcode]), result["binary"])
                self.assertEqual(result["values"], [int(ORDERING[symbol](x, 1)) for x in (0, 1, 2)])

    def test_precedence_arithmetic_binds_tighter_than_comparison(self) -> None:
        result = one("fn f(x: u32) -> bool { return 1 + 2 < 3 * 4 }", [[0]])
        self.assertEqual(result["values"], [1])
        result = one("fn f(x: u32) -> bool { return x == 1 + 2 * 3 }", [[x] for x in (6, 7, 8)])
        self.assertEqual(result["values"], [0, 1, 0])
        result = one("fn f(x: u32) -> bool { return (x + 1) == (2 * 3) }", [[x] for x in (4, 5, 6)])
        self.assertEqual(result["values"], [0, 1, 0])
        result = one("fn f(x: u32) -> bool { return x < 3 == true }", [[x] for x in (2, 3, 4)])
        self.assertEqual(result["values"], [1, 0, 0])


class Booleans(unittest.TestCase):
    def test_bool_literals_and_return_type(self) -> None:
        self.assertEqual(one("fn f() -> bool { return true }", [[]])["values"], [1])
        self.assertEqual(one("fn f() -> bool { return false }", [[]])["values"], [0])
        result = one("fn f(x: u32) -> bool { return x == 0 }", [[0], [1]])
        self.assertEqual(result["ir"][0]["body"], [3, 2, ["arg", 1, 0], ["lit", 1, 0]])
        result = one("fn f() -> bool { return true }", [[]])
        self.assertEqual(result["ir"][0]["body"], ["lit", 2, 1])

    def test_bool_parameters_and_equality(self) -> None:
        result = one(
            "fn f(a: bool, b: bool) -> bool { if a == b { return true } return false }",
            [[1, 1], [1, 0], [0, 1], [0, 0], [True, False], [False, False]],
        )
        self.assertEqual(result["values"], [1, 0, 0, 1, 0, 1])
        result = one("fn f(a: bool, b: bool) -> bool { return a != b }", [[1, 1], [1, 0], [0, 1], [0, 0]])
        self.assertEqual(result["values"], [0, 1, 1, 0])

    def test_bool_parameter_used_as_condition(self) -> None:
        result = one(
            "fn f(flag: bool, x: u32) -> u32 { if flag { return x } return 4294967295 }",
            [[1, 7], [0, 7], [1, 0], [0, 0]],
        )
        self.assertEqual(result["values"], [7, 4294967295, 0, 4294967295])

    def test_equality_of_comparison_results(self) -> None:
        result = one(
            "fn f(x: u32) -> bool { return (x < 3) == (x < 4) }",
            [[x] for x in (0, 2, 3, 4, 4294967295)],
        )
        self.assertEqual(result["values"], [1, 1, 0, 1, 1])
        result = one(
            "fn f(x: u32) -> bool { return (x < 3) != (x < 4) }",
            [[x] for x in (0, 2, 3, 4, 4294967295)],
        )
        self.assertEqual(result["values"], [0, 0, 1, 0, 0])


class IfElse(unittest.TestCase):
    def test_both_branches_are_executed(self) -> None:
        source = "fn f(x: u32) -> u32 { if x < 3 { return 1 } else { return 2 } }"
        result = one(source, [[0], [2], [3], [4294967295]])
        self.assertEqual(result["values"], [1, 1, 2, 2])

    def test_nested_if_and_early_return(self) -> None:
        source = (
            "fn f(x: u32) -> u32 { if x > 0 { if x > 5 { return 2 } return 1 } return 0 }"
        )
        result = one(source, [[x] for x in (0, 1, 5, 6, 4294967295)])
        self.assertEqual(result["values"], [0, 1, 1, 2, 2])

    def test_else_if_chain(self) -> None:
        source = (
            "fn f(x: u32) -> u32 { if x == 0 { return 10 } else if x == 1 { return 20 } "
            "else if x == 2 { return 30 } else { return 40 } }"
        )
        result = one(source, [[x] for x in (0, 1, 2, 3, 4294967295)])
        self.assertEqual(result["values"], [10, 20, 30, 40, 40])

    def test_else_if_without_final_else_needs_trailing_return(self) -> None:
        source = (
            "fn f(x: u32) -> u32 { if x == 0 { return 10 } else if x == 1 { return 20 } return 30 }"
        )
        result = one(source, [[x] for x in (0, 1, 2)])
        self.assertEqual(result["values"], [10, 20, 30])
        missing = (
            "fn f(x: u32) -> u32 { if x == 0 { return 10 } else if x == 1 { return 20 } }"
        )
        error, position = error_of(missing)
        self.assertEqual(error, 6)
        self.assertEqual(position, len(missing) - 1)

    def test_deep_nesting_of_both_forms(self) -> None:
        depth = 24
        inner = "return 999"
        for k in reversed(range(depth)):
            inner = f"if x == {k} {{ return {100 + k} }} else {{ {inner} }}"
        result = one("fn f(x: u32) -> u32 { " + inner + " }",
                     [[x] for x in list(range(depth)) + [depth, 4294967295]])
        self.assertEqual(result["values"], [100 + k for k in range(depth)] + [999, 999])
        inner = "return 999"
        for k in reversed(range(depth)):
            inner = f"if x > {k} {{ {inner} }} return {100 + k}"
        result = one("fn f(x: u32) -> u32 { " + inner + " }",
                     [[x] for x in range(depth + 1)])
        self.assertEqual(result["values"], [100 + k for k in range(depth)] + [999])

    def test_boolean_return_from_branches(self) -> None:
        source = "fn f(x: u32) -> bool { if x < 3 { return true } else { return false } }"
        result = one(source, [[x] for x in (0, 2, 3, 4294967295)])
        self.assertEqual(result["values"], [1, 1, 0, 0])

    def test_one_sided_return_followed_by_shared_return(self) -> None:
        source = (
            "fn f(x: u32) -> u32 { if x == 0 { return 7 } if x == 1 { return 8 } return x + 1 }"
        )
        result = one(source, [[x] for x in (0, 1, 2, 4294967295)])
        self.assertEqual(result["values"], [7, 8, 3, 0])


class Rejections(unittest.TestCase):
    def test_condition_must_be_bool(self) -> None:
        cases = [
            ("fn f(x: u32) -> u32 { if x { return 1 } return 0 }", "x {"),
            ("fn f(x: u32) -> u32 { if 1 { return 1 } return 0 }", "1 {"),
            ("fn f(x: u32) -> u32 { if x + 1 { return 1 } return 0 }", "x + 1 {"),
        ]
        for source, marker in cases:
            with self.subTest(source=source):
                self.assertEqual(error_of(source), (2, source.index(marker)))
        self.assertEqual(
            one("fn f(x: u32) -> u32 { if true { return 1 } return 0 }", [[3]])["values"], [1]
        )

    def test_operator_operand_types(self) -> None:
        cases = [
            # ordering requires u32 on both sides
            ("fn f(x: u32) -> bool { return x < true }", "true"),
            ("fn f(x: u32) -> bool { return true < x }", "true"),
            ("fn f(x: u32) -> bool { return (x < 3) < 4 }", "x < 3) < 4"),
            # equality requires two operands of the same type
            ("fn f(x: u32) -> bool { return x == true }", "=="),
            ("fn f(x: u32) -> bool { return true == x }", "=="),
            ("fn f(x: u32) -> bool { return true == 1 }", "=="),
            # arithmetic requires u32
            ("fn f(x: u32) -> u32 { if x + true { return 1 } return 0 }", "true"),
            ("fn f(x: u32) -> bool { return x == 1 + true }", "true"),
            ("fn f(x: u32) -> u32 { return true * 2 }", "true"),
        ]
        for source, marker in cases:
            with self.subTest(source=source):
                self.assertEqual(error_of(source), (2, source.index(marker)))

    def test_return_type_must_match(self) -> None:
        cases = [
            ("fn f(x: u32) -> u32 { return x == 1 }", "x == 1"),
            ("fn f(x: u32) -> bool { return 1 }", "1 }"),
            ("fn f(x: u32) -> bool { return x }", "x }"),
            ("fn f(x: u32) -> u32 { if true { return true } return 0 }", "true }"),
            ("fn f(x: u32) -> bool { if x < 3 { return 1 } return false }", "1 }"),
        ]
        for source, marker in cases:
            with self.subTest(source=source):
                self.assertEqual(error_of(source), (2, source.index(marker)))

    def test_every_path_must_return(self) -> None:
        for source in [
            "fn f(x: u32) -> u32 { if true { return 1 } }",
            "fn f(x: u32) -> u32 { if x == 0 { return 1 } else { } }",
            "fn f(x: u32) -> u32 { if x == 0 { return 1 } else if x == 1 { return 2 } }",
            "fn f(x: u32) -> u32 { if x == 0 { return 1 } else { if x == 1 { return 2 } } }",
            "fn f(x: u32) -> u32 { }",
        ]:
            with self.subTest(source=source):
                error, position = error_of(source)
                self.assertEqual(error, 6)
                self.assertEqual(position, len(source) - 1)
        # Both branches return: no trailing return is needed.
        source = "fn f(x: u32) -> u32 { if x == 0 { return 1 } else { return 2 } }"
        self.assertEqual(one(source, [[0], [1]])["values"], [1, 2])

    def test_unreachable_statements_are_rejected(self) -> None:
        cases = [
            ("fn f() -> u32 { return 1 return 2 }", "return 2"),
            ("fn f(x: u32) -> u32 { if x == 0 { return 1 } else { return 2 } return 3 }", "return 3"),
            ("fn f(x: u32) -> u32 { if x == 0 { return 1 return 2 } return 0 }", "return 2"),
            (
                "fn f(x: u32) -> u32 { if x == 0 { return 1 } else if x == 1 { return 2 } "
                "else { return 3 } return 4 }",
                "return 4",
            ),
        ]
        for source, marker in cases:
            with self.subTest(source=source):
                self.assertEqual(error_of(source), (6, source.index(marker)))
        # A one-sided if does not make the following statement unreachable.
        source = "fn f(x: u32) -> u32 { if x == 0 { return 1 } if x == 1 { return 2 } return 3 }"
        self.assertEqual(one(source, [[0], [1], [2]])["values"], [1, 2, 3])

    def test_syntax_errors(self) -> None:
        cases = [
            ("fn f(x: u32) -> u32 { if x == 0 return 1 } return 0 }", "return 1"),
            ("fn f(x: u32) -> u32 { if x == 0 { return 1 } else return 2 }", "return 2"),
            ("fn f(x: u32) -> u32 { else { return 1 } }", "else"),
            ("fn f(x: u32) -> u32 { if { return 1 } return 0 }", "{ return 1"),
            ("fn f(x: u32) -> u32 { return }", "}"),
            ("fn f(x: u32) -> u32 { if x == 0 { return 1 } return 0", None),
            ("fn f(x: u32) -> u32 { if x == 0 { return 1 } else { return 2 }", "}"),
            ("fn f(x: u32) -> u32 { if x == 0 { return 1 } else if x == 1 { return 2 }", "}"),
            (
                "fn f(x: u32) -> u32 { if x == 0 { return 1 } else { return 2 } else { return 3 } }",
                "else { return 3",
            ),
            ("fn f(x: u32) -> u32 { return x ! 1 }", "!"),
            ("fn f(x: u32) -> u32 { return x = 1 }", "="),
            ("fn f(x: u32) -> u32 { if x == 0 { return 1 } return 0 } }", "} }"),
        ]
        for source, marker in cases:
            with self.subTest(source=source):
                position = len(source) if marker is None else source.rindex(marker) if marker == "}" else source.index(marker)
                self.assertEqual(error_of(source), (1, position))

    def test_let_and_for_are_accepted_and_while_is_still_the_next_boundary(self) -> None:
        # Draft 09 (D): let/for are now compiled; features outside the current
        # subset are still reported as syntax errors at their keyword.
        self.assertEqual(
            one("fn f(x: u32) -> u32 { for i in 0..x { return i } return 0 }", [[0], [1], [3]])["values"],
            [0, 0, 0],
        )
        self.assertEqual(one("fn f(x: u32) -> u32 { let y: u32 = x return y }", [[7]])["values"], [7])
        source = "fn f(x: u32) -> u32 { while x > 0 { return 1 } return 0 }"
        error, position = error_of(source)
        self.assertEqual(error, 1)
        self.assertEqual(position, source.index("while"))


class SelfInput(unittest.TestCase):
    def test_document_mode_passes_byte_632(self) -> None:
        full = bootstrap.compiler_source()
        old_failure = full.index("if col == 0")
        self.assertEqual(old_failure, 632)
        result, = bootstrap.run_document([dict(source=full, xs=[], document=True)])
        modules = result["modules"]
        self.assertIn("op_rows", modules)
        self.assertIn("op_at", modules)
        for binary in modules.values():
            validate(binary)
        if "error" in result:
            self.assertGreater(result["position"], old_failure)
            self.assertNotEqual(result["position"], old_failure)

    def test_compiled_op_at_from_the_rules_source_executes(self) -> None:
        rules_text = (ROOT / "language" / "v1.fool").read_text(encoding="utf-8")
        start = rules_text.index("fn op_at")
        end = rules_text.index("\nfn ", start + 1)
        source = rules_text[start:end].strip()
        self.assertIn("if col == 0", source)
        rules = seed_api.load_rules()
        rows = len(rules["ops"])
        xs = [[r, c] for r in range(rows) for c in range(4)]
        xs += [[rows, 0], [0, 4], [4294967295, 0]]
        expected = []
        for r, c in xs:
            expected.append(rules["ops"][r][c] if r < rows and c < 4 else 4294967295)
        result = one(source, xs)
        self.assertNotIn("error", result)
        self.assertEqual(result["values"], expected)
        self.assertEqual(result["values"][:4], [43, 10, 0, 1])
        self.assertEqual(result["values"][4:8], [42, 20, 0, 2])


class Compatibility(unittest.TestCase):
    def test_expression_only_functions_keep_their_behaviour(self) -> None:
        base = "fn f(x: u32) -> u32 { return 1 + x * 2 }"
        result = one(base, [[3], [2147483648], [4294967295]])
        self.assertEqual(result["values"], [7, 1, 4294967295])
        self.assertEqual(
            result["ir"],
            [{"name": "f", "param": "x",
              "body": [1, 1, ["lit", 1, 1], [2, 1, ["arg", 1, 0], ["lit", 1, 2]]]}],
        )

    def test_existing_error_positions_are_preserved(self) -> None:
        base = "fn f(x:u32)->u32{return 1+x*2}"
        for expression, error, position in [
            ("1+x*", 1, 28),
            ("x*true", 2, 26),
            ("truex", 3, 24),
            ("4294967296", 4, 24),
            ("x)", 1, 25),
            ("(x", 1, 26),
        ]:
            with self.subTest(expression=expression):
                source = base.replace("1+x*2", expression)
                self.assertEqual(error_of(source), (error, position))

    def test_boolean_parameters_are_typed_i32(self) -> None:
        source = "fn f(a: bool, b: u32) -> bool { return a }"
        result = one(source, [[1, 0], [0, 0]])
        self.assertEqual(result["values"], [1, 0])


if __name__ == "__main__":
    unittest.main()
