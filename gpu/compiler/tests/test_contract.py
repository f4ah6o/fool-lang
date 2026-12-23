"""Contract examples fixed by hand before running the GPU compiler."""

import unittest

from gpu.compiler import analyze, analyze_detailed
from .common import (
    RULES, RULES_REVERSED, RULES_RIGHT, RULES_SAME, RULES_SWAPPED, MAX_U32,
    fn, lit, arg, add, mul, ir_single,
)

SRC = "fn f(x:u32)->u32{return 1+x*2}"

CONTRACT_TOKENS = [
    [1, 0, 2], [1, 3, 4], [3, 4, 5], [1, 5, 6], [3, 6, 7], [1, 7, 10], [3, 10, 11],
    [3, 11, 13], [1, 13, 16], [3, 16, 17], [1, 17, 23], [2, 24, 25], [3, 25, 26],
    [1, 26, 27], [3, 27, 28], [2, 28, 29], [3, 29, 30],
]


class TestContractExamples(unittest.TestCase):
    def test_C01_contract_example_tokens_and_ir(self):
        got = analyze(SRC, RULES)
        self.assertEqual(set(got), {"tokens", "ir", "diagnostics"})
        self.assertEqual(got["tokens"], CONTRACT_TOKENS)
        self.assertEqual(got["ir"], ir_single(add(lit(1), mul(arg(0), lit(2)))))
        self.assertEqual(got["diagnostics"], [])

    def test_C02_missing_right_operand_contract_range(self):
        got = analyze("fn f(x:u32)->u32{return 1+x*}", RULES)
        self.assertEqual(got["ir"], [])
        self.assertEqual(got["diagnostics"], [{"code": "E0001", "severity": "error", "start": 28, "end": 28, "args": []}])

    def test_C03_missing_right_operand_at_eof_is_document_end(self):
        got = analyze("fn f(x:u32)->u32{return 1+x*", RULES)
        self.assertEqual(got["ir"], [])
        self.assertEqual(got["diagnostics"], [{"code": "E0001", "severity": "error", "start": 28, "end": 28, "args": []}])

    def test_C04_missing_right_operand_before_trailing_whitespace_eof(self):
        src = "fn f(x:u32)->u32{return 1+x*  \n"
        got = analyze(src, RULES)
        self.assertEqual(got["diagnostics"], [{"code": "E0001", "severity": "error", "start": len(src), "end": len(src), "args": []}])

    def test_C05_bool_type_mismatch_points_at_true_whole(self):
        src = "fn f(x:u32)->u32{return x*true}"
        self.assertEqual(src.index("true"), 26)
        got = analyze(src, RULES)
        self.assertEqual(got["ir"], [])
        self.assertEqual(got["diagnostics"], [{"code": "E0002", "severity": "error", "start": 26, "end": 30, "args": []}])

    def test_C06_bool_root_mismatch(self):
        src = "fn f(x:u32)->u32{return true}"
        got = analyze(src, RULES)
        self.assertEqual(got["diagnostics"], [{"code": "E0002", "severity": "error", "start": 24, "end": 28, "args": []}])

    def test_C07_two_bool_operands_sorted(self):
        src = "fn f(x:u32)->u32{return true+false}"
        got = analyze(src, RULES)
        self.assertEqual(got["ir"], [])
        self.assertEqual(
            got["diagnostics"],
            [
                {"code": "E0002", "severity": "error", "start": 24, "end": 28, "args": []},
                {"code": "E0002", "severity": "error", "start": 29, "end": 34, "args": []},
            ],
        )

    def test_C08_parenthesized_grouping(self):
        got = analyze("fn f(x:u32)->u32{return (1+x)*2}", RULES)
        self.assertEqual(got["ir"], ir_single(mul(add(lit(1), arg(0)), lit(2))))

    def test_C09_parentheses_do_not_change_ir(self):
        plain = analyze(fn("1+x*2"), RULES)
        wrapped = analyze(fn("((1)+((x)*(2)))"), RULES)
        self.assertEqual(plain["ir"], wrapped["ir"])
        self.assertEqual(plain["ir"], ir_single(add(lit(1), mul(arg(0), lit(2)))))

    def test_C10_left_associativity_and_precedence(self):
        self.assertEqual(analyze(fn("1+2+3"), RULES)["ir"], ir_single(add(add(lit(1), lit(2)), lit(3))))
        self.assertEqual(analyze(fn("1*2*3"), RULES)["ir"], ir_single(mul(mul(lit(1), lit(2)), lit(3))))
        self.assertEqual(analyze(fn("1+2*3+4"), RULES)["ir"], ir_single(add(add(lit(1), mul(lit(2), lit(3))), lit(4))))
        self.assertEqual(analyze(fn("1*2+3*4"), RULES)["ir"], ir_single(add(mul(lit(1), lit(2)), mul(lit(3), lit(4)))))

    def test_C11_reversed_precedence_changes_tree(self):
        got = analyze(fn("1+x*2"), RULES_REVERSED)
        self.assertEqual(got["ir"], ir_single(mul(add(lit(1), arg(0)), lit(2))))
        self.assertNotEqual(got["ir"], analyze(fn("1+x*2"), RULES)["ir"])

    def test_C12_right_associativity(self):
        got = analyze(fn("1+2+3"), RULES_RIGHT)
        self.assertEqual(got["ir"], ir_single(add(lit(1), add(lit(2), lit(3)))))
        got = analyze(fn("1*2*3"), RULES_RIGHT)
        self.assertEqual(got["ir"], ir_single(mul(lit(1), mul(lit(2), lit(3)))))

    def test_C13_same_precedence_uses_direction_of_incoming_op(self):
        # Both left associative at equal precedence: (((1+2)*3)+4) style grouping.
        got = analyze(fn("1+2*3+4"), RULES_SAME)
        self.assertEqual(got["ir"], ir_single(add(mul(add(lit(1), lit(2)), lit(3)), lit(4))))

    def test_C14_semantic_ids_come_from_rules_not_symbol_names(self):
        # '+' is mapped to semantic id 2 and '*' to semantic id 1 in this fixture.
        got = analyze(fn("1+x*2"), RULES_SWAPPED)
        self.assertEqual(got["ir"], ir_single([2, 1, lit(1), [1, 1, arg(0), lit(2)]]))
        # The same text under the contract rules is the mirror image.
        self.assertEqual(analyze(fn("1+x*2"), RULES)["ir"], ir_single([1, 1, lit(1), [2, 1, arg(0), lit(2)]]))
        # 1*2+3 under swapped ids: '*' is Add(1), '+' is Mul(2), '*' higher.
        got = analyze(fn("1*2+3"), RULES_SWAPPED)
        self.assertEqual(got["ir"], ir_single([2, 1, [1, 1, lit(1), lit(2)], lit(3)]))

    def test_C15_u32_boundaries_and_leading_zeros(self):
        self.assertEqual(analyze(fn("0"), RULES)["ir"], ir_single(lit(0)))
        self.assertEqual(analyze(fn("007"), RULES)["ir"], ir_single(lit(7)))
        self.assertEqual(analyze(fn(str(MAX_U32)), RULES)["ir"], ir_single(lit(MAX_U32)))
        self.assertEqual(analyze(fn("2147483648"), RULES)["ir"], ir_single(lit(2147483648)))

    def test_C16_number_overflow_E0004(self):
        for text in ("4294967296", "99999999999999999999999999"):
            src = fn(text)
            got = analyze(src, RULES)
            self.assertEqual(got["ir"], [], text)
            self.assertEqual(
                got["diagnostics"],
                [{"code": "E0004", "severity": "error", "start": 24, "end": 24 + len(text), "args": []}],
                text,
            )

    def test_C17_undefined_name_E0003_only(self):
        src = fn("x+y")
        got = analyze(src, RULES)
        self.assertEqual(got["ir"], [])
        self.assertEqual(got["diagnostics"], [{"code": "E0003", "severity": "error", "start": 26, "end": 27, "args": []}])
        # y inside a parenthesized binary does not add a cascading E0002.
        self.assertEqual(analyze(fn("y*true"), RULES)["diagnostics"],
                         [{"code": "E0003", "severity": "error", "start": 24, "end": 25, "args": []},
                          {"code": "E0002", "severity": "error", "start": 26, "end": 30, "args": []}])

    def test_C18_duplicate_function_name_E0005_at_later_name(self):
        src = "fn f(x:u32)->u32{return 1} fn f(y:u32)->u32{return y+1}"
        got = analyze(src, RULES)
        self.assertEqual(got["ir"], [])
        second = src.rindex("f")
        self.assertEqual(got["diagnostics"], [{"code": "E0005", "severity": "error", "start": second, "end": second + 1, "args": []}])

    def test_C19_detailed_depth_and_parents_for_contract_example(self):
        d = analyze_detailed(SRC, RULES)
        # Global parenthesis depth before each token (parameter parentheses included).
        self.assertEqual(d["details"]["depth"], [0, 0, 0, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0])
        parents = {n["anchor"]: n["parent_anchor"] for n in d["details"]["nodes"]}
        # 1 at 24 -> root + at 25; x at 26 -> * at 27; 2 at 28 -> * at 27; * -> +; + -> root.
        self.assertEqual(parents, {24: 25, 26: 27, 28: 27, 27: 25, 25: None})
        self.assertEqual(d["details"]["function_count"], 1)
        self.assertEqual(d["details"]["adapter"]["backend_type"], "Metal")


if __name__ == "__main__":
    unittest.main()
