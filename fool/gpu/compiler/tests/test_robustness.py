"""Robustness: surplus invocations, empty/non-power-of-two, invalid brackets,
overflow, multiple functions and rule-driven behaviour."""

import unittest

from gpu.compiler import analyze, analyze_detailed, analyze as gpu_analyze
from .common import RULES, RULES_REVERSED, MAX_U32, fn, lit, arg, add, mul, ir_single
from .oracle import analyze_valid

ERROR = "error"


def diag(code, start, end):
    return {"code": code, "severity": ERROR, "start": start, "end": end, "args": []}


class TestEmptyAndPadding(unittest.TestCase):
    def test_R01_empty_document_zero_functions(self):
        for src in ("", "   ", "\n\t\r\n", " " * 65, " " * 128, "\n" * 129):
            got = analyze(src, RULES)
            self.assertEqual(got, {"tokens": [], "ir": [], "diagnostics": []}, repr(src))

    def test_R02_tokenizer_workgroup_surplus_and_non_power_of_two_lengths(self):
        base = fn("1+x*2")  # 30 bytes
        for target in (31, 63, 64, 65, 95, 127, 128, 129, 191, 192, 193, 255, 256, 257, 511, 512, 513, 1023, 1024, 1025):
            for where in ("before", "after"):
                pad = target - len(base)
                src = (" " * pad + base) if where == "before" else (base + " " * pad)
                self.assertEqual(len(src), target)
                expected = analyze_valid(src, RULES)
                got = analyze_detailed(src, RULES)
                self.assertEqual(got["tokens"], expected["tokens"], f"{where} target={target}")
                self.assertEqual(got["ir"], expected["ir"], f"{where} target={target}")
                self.assertEqual(got["diagnostics"], [], f"{where} target={target}")
                self.assertEqual(got["details"]["depth"], expected["depth"], f"{where} target={target}")

    def test_R03_long_flat_expression_left_fold(self):
        n = 300
        src = fn("+".join("x" if i % 2 == 0 else str(i % 100) for i in range(n)))
        expected = analyze_valid(src, RULES)
        got = analyze(src, RULES)
        self.assertEqual(got["tokens"], expected["tokens"])
        self.assertEqual(got["ir"], expected["ir"])
        self.assertEqual(got["diagnostics"], [])

    def test_R04_deep_parentheses(self):
        for depth in (16, 128, 512, 1024):
            src = fn("(" * depth + "x" + ")" * depth)
            got = analyze_detailed(src, RULES)
            self.assertEqual(got["ir"], ir_single(arg(0)), f"depth={depth}")
            self.assertEqual(got["diagnostics"], [], f"depth={depth}")
            # All opening parentheses are at increasing depth before the x token.
            depth_list = got["details"]["depth"]
            x_index = next(i for i, t in enumerate(got["tokens"]) if t[1] == src.rindex("x"))
            self.assertEqual(depth_list[x_index], depth, f"depth={depth}")
            self.assertEqual(depth_list[-1], 0)

    def test_R05_long_flat_expression_parent_links(self):
        n = 64
        src = fn("+".join("x" if i % 2 == 0 else str(i % 100) for i in range(n)))
        expected = analyze_valid(src, RULES)
        got = analyze_detailed(src, RULES)
        parents = {node["anchor"]: node["parent_anchor"] for node in got["details"]["nodes"]}
        self.assertEqual(parents, dict(expected["parents"]))


class TestInvalidBrackets(unittest.TestCase):
    def test_B01_unclosed_open_paren_reported_at_open_token(self):
        src = fn("(1+x")
        brace = src.rindex("}")
        got = analyze(src, RULES)
        self.assertEqual(got["ir"], [])
        self.assertEqual(got["diagnostics"], [diag("E0001", brace, brace)])

    def test_B02_extra_close_paren_reported_at_close_token(self):
        src = fn("1+x)")
        cp_ = src.index(")", src.index("return"))
        got = analyze(src, RULES)
        self.assertEqual(got["ir"], [])
        self.assertEqual(got["diagnostics"], [diag("E0001", cp_, cp_)])

    def test_B03_empty_parentheses_missing_operand(self):
        src = fn("()")
        cp_ = src.index(")", src.index("return"))
        got = analyze(src, RULES)
        self.assertEqual(got["diagnostics"], [diag("E0001", cp_, cp_)])

    def test_B04_missing_operand_before_close_paren(self):
        src = fn("(1+)")
        cp_ = src.index(")", src.index("return"))
        got = analyze(src, RULES)
        self.assertEqual(got["diagnostics"], [diag("E0001", cp_, cp_)])

    def test_B05_unmatched_close_paren_inside_parens(self):
        src = fn("(1+2))")
        got = analyze(src, RULES)
        self.assertEqual(got["diagnostics"], [diag("E0001", src.rindex(")"), src.rindex(")") )])

    def test_B06_unclosed_paren_before_brace(self):
        src = fn("(1+x}")
        brace = src.index("}", src.index("return"))
        got = analyze(src, RULES)
        self.assertEqual(got["ir"], [])
        self.assertEqual(got["diagnostics"], [diag("E0001", brace, brace)])

    def test_B07_missing_closing_brace_at_eof(self):
        src = "fn f(x:u32)->u32{return 1+x"
        got = analyze(src, RULES)
        self.assertEqual(got["ir"], [])
        self.assertEqual(got["diagnostics"], [diag("E0001", len(src), len(src))])

    def test_B08_missing_left_operand_empty_at_operator(self):
        src = fn("1++2")
        second = src.index("++") + 1
        got = analyze(src, RULES)
        # Matches the CPU frontend's recovery: unexpected operator as a whole
        # token, then the missing '}' at the following token.
        self.assertEqual(got["diagnostics"], [diag("E0001", second, second + 1), diag("E0001", second + 1, second + 1)])
        src = fn("1+*2")
        star = src.index("*")
        got = analyze(src, RULES)
        self.assertEqual(got["diagnostics"], [diag("E0001", star, star + 1), diag("E0001", star + 1, star + 1)])
        src = fn("x++2")
        second = src.index("++") + 1
        got = analyze(src, RULES)
        self.assertEqual(got["diagnostics"], [diag("E0001", second, second + 1), diag("E0001", second + 1, second + 1)])
        # An unexpected operator directly before '}' only produces the whole-token error.
        src = fn("+")
        got = analyze(src, RULES)
        self.assertEqual(got["diagnostics"], [diag("E0001", 24, 25)])

    def test_B09_extra_operand_token_reported_whole(self):
        src = fn("1 2")
        two = src.index("2", src.index("return"))
        got = analyze(src, RULES)
        self.assertEqual(got["diagnostics"], [diag("E0001", two, two)])

    def test_B10_missing_close_paren_before_brace_operand_missing(self):
        src = fn("(1+x")
        self.assertEqual(analyze(src, RULES)["ir"], [])
        src = fn("(1+x*")
        got = analyze(src, RULES)
        brace = src.rindex("}")
        self.assertEqual(got["diagnostics"], [diag("E0001", brace, brace)])
        # The same text with the closing brace removed hits EOF.
        eof_src = src[:-1]
        got = analyze(eof_src, RULES)
        self.assertEqual(got["diagnostics"], [diag("E0001", len(eof_src), len(eof_src))])

    def test_B11_trailing_tokens_after_function(self):
        src = fn("1") + " trailing"
        got = analyze(src, RULES)
        self.assertEqual(got["ir"], [])
        self.assertEqual(got["diagnostics"], [diag("E0001", len(fn("1")) + 1, len(fn("1")) + 9)])

    def test_B12_junk_before_first_function(self):
        src = "junk " + fn("1")
        got = analyze(src, RULES)
        self.assertEqual(got["ir"], [])
        self.assertEqual(got["diagnostics"], [diag("E0001", 0, 4)])


class TestNumbersAndNames(unittest.TestCase):
    def test_N01_overflow_variants(self):
        for text in ("4294967296", "42949672950", "5000000000", "9999999999", "0004294967296"):
            src = fn(text)
            got = analyze(src, RULES)
            self.assertEqual(got["ir"], [], text)
            self.assertEqual(got["diagnostics"], [diag("E0004", 24, 24 + len(text))], text)

    def test_N02_large_in_range_numbers(self):
        for text in ("0004294967295", "4000000000", "3000000000", "2147483648", "1000000000"):
            src = fn(text)
            got = analyze(src, RULES)
            self.assertEqual(got["ir"], ir_single(lit(int(text))), text)
            self.assertEqual(got["diagnostics"], [], text)

    def test_N03_undefined_name_each_occurrence(self):
        src = fn("y+y")
        got = analyze(src, RULES)
        self.assertEqual(got["ir"], [])
        self.assertEqual(got["diagnostics"], [diag("E0003", 24, 25), diag("E0003", 26, 27)])

    def test_N04_reserved_word_in_expression_is_syntax_error(self):
        for body in ("u32", "return", "fn"):
            src = fn(body)
            got = analyze(src, RULES)
            self.assertEqual(got["ir"], [], body)
            self.assertEqual(got["diagnostics"], [diag("E0001", 24, 24 + len(body))], body)

    def test_N05_invalid_character_is_E0001_whole(self):
        src = fn("@")
        got = analyze(src, RULES)
        self.assertEqual(got["diagnostics"], [diag("E0001", 24, 25)])
        # 12abc is one invalid token (number run glued to word characters).
        src = fn("12abc")
        got = analyze(src, RULES)
        # The lexer follows the CPU frontend: number 12 then word abc; after a
        # complete operand the parser reports the missing '}' at abc's start.
        self.assertEqual(got["diagnostics"], [diag("E0001", 26, 26)])
        self.assertEqual(got["tokens"][11], [2, 24, 26])
        self.assertEqual(got["tokens"][12], [1, 26, 29])


class TestRulesDriven(unittest.TestCase):
    def test_D01_operator_removed_from_rules_is_not_an_operator(self):
        rules = {"ops": [[42, 20, 0, 2]], "types": [[1, 1, 1, 1], [2, 1, 1, 1]]}
        src = fn("1+x")
        got = analyze(src, rules)
        self.assertEqual(got["ir"], [])
        plus = src.index("+")
        plus_tok = next(t for t in got["tokens"] if t[1] == plus)
        self.assertEqual(plus_tok, [4, plus, plus + 1])  # '+' is an invalid token now
        self.assertEqual(got["diagnostics"], [diag("E0001", plus, plus)])

    def test_D02_all_rules_rows_are_used(self):
        # Only '+' is defined; '*' becomes invalid.
        rules = {"ops": [[43, 10, 0, 1]], "types": [[1, 1, 1, 1], [2, 1, 1, 1]]}
        src = fn("1+2*3")
        got = analyze(src, rules)
        star = src.index("*")
        star_tok = next(t for t in got["tokens"] if t[1] == star)
        self.assertEqual(star_tok, [4, star, star + 1])
        self.assertEqual(got["diagnostics"], [diag("E0001", star, star)])

    def test_D03_invalid_rules_rejected_on_host(self):
        from gpu.compiler import get_engine
        with self.assertRaises(ValueError):
            get_engine({"ops": [[43, 10, 0, 1], [43, 20, 0, 2]], "types": [[1, 1, 1, 1]]})
        with self.assertRaises(ValueError):
            get_engine({"ops": [[43, 10, 0, 1]], "types": []})
        with self.assertRaises(ValueError):
            get_engine({"ops": [[43, 10, 2, 1]], "types": [[1, 1, 1, 1]]})


class TestMultipleFunctions(unittest.TestCase):
    def test_M01_three_functions_declaration_order(self):
        src = (
            "fn a(x:u32)->u32{return 1+x*2}"
            "fn b(y:u32)->u32{return y+3}"
            "fn c(z:u32)->u32{return z}"
        )
        expected_ir = [
            {"name": "a", "param": "x", "body": add(lit(1), mul(arg(0), lit(2)))},
            {"name": "b", "param": "y", "body": add(arg(0), lit(3))},
            {"name": "c", "param": "z", "body": arg(0)},
        ]
        expected = analyze_valid(src, RULES)
        got = analyze(src, RULES)
        self.assertEqual(got["tokens"], expected["tokens"])
        self.assertEqual(got["ir"], expected_ir)
        self.assertEqual(got["diagnostics"], [])
        # deterministic on repetition
        for _ in range(5):
            self.assertEqual(analyze(src, RULES), got)

    def test_M02_function_order_permutation_permutes_ir_and_offsets(self):
        f1 = "fn a(x:u32)->u32{return 1+x}"
        f2 = "fn b(y:u32)->u32{return y*2}"
        f3 = "fn c(z:u32)->u32{return z*3+1}"
        orders = [(f1, f2, f3), (f3, f1, f2), (f2, f3, f1), (f3, f2, f1)]
        for parts in orders:
            src = "".join(parts)
            expected = analyze_valid(src, RULES)
            got = analyze_detailed(src, RULES)
            self.assertEqual(got["ir"], expected["ir"])
            self.assertEqual(got["tokens"], expected["tokens"])
            self.assertEqual([f["name"] for f in got["ir"]], [p.split()[1].split("(")[0] for p in parts])
            self.assertEqual([f["name"] for f in got["details"]["functions"]], [p.split()[1].split("(")[0] for p in parts])
            self.assertEqual(got["details"]["function_count"], 3)

    def test_M03_diagnostics_from_multiple_functions_sorted(self):
        src = (
            "fn a(x:u32)->u32{return 1+x*}"       # E0001 at its '}'
            "fn b(y:u32)->u32{return 4294967296}"  # E0004
            "fn c(z:u32)->u32{return z+1}"
        )
        got = analyze(src, RULES)
        self.assertEqual(got["ir"], [])
        a_brace = src.index("}")
        b_num = src.index("4294967296")
        self.assertEqual(
            got["diagnostics"],
            [diag("E0001", a_brace, a_brace), diag("E0004", b_num, b_num + 10)],
        )

    def test_M04_same_name_different_params_is_still_duplicate(self):
        src = "fn f(x:u32)->u32{return x}fn f(y:u32)->u32{return y}"
        got = analyze(src, RULES)
        second = src.rindex("fn f") + 3
        self.assertEqual(got["ir"], [])
        self.assertEqual(got["diagnostics"], [diag("E0005", second, second + 1)])

    def test_M05_three_same_names_only_later_ones_flagged(self):
        src = "fn f(x:u32)->u32{return x}fn f(y:u32)->u32{return y}fn f(z:u32)->u32{return z}"
        got = analyze(src, RULES)
        names = []
        pos = 0
        while True:
            pos = src.find("fn f", pos)
            if pos < 0:
                break
            names.append(pos + 3)
            pos += 4
        self.assertEqual(got["diagnostics"], [diag("E0005", names[1], names[1] + 1), diag("E0005", names[2], names[2] + 1)])

    def test_M06_function_without_body_brace_then_next_function(self):
        src = "fn a(x:u32)->u32{return 1+x fn b(y:u32)->u32{return y*2}"
        got = analyze(src, RULES)
        self.assertEqual(got["ir"], [])
        # The inner 'fn' is at brace depth 1, so it is not a declaration start.
        # It is reported as an unexpected token in the expression of 'a'.
        # (D may recover and also parse 'b'; see README limitations.)
        nxt = src.index("fn b")
        self.assertEqual(got["diagnostics"], [diag("E0001", nxt, nxt)])

    def test_M07_reverse_invocation_mapping_matches_forward(self):
        from gpu.compiler import analyze_detailed, get_engine
        valid = (
            "fn a(x:u32)->u32{return 1+x*2}"
            "fn b(y:u32)->u32{return y+3}"
            "fn c(z:u32)->u32{return (z+1)*4}"
        )
        many = "".join(f"fn f{i}(x:u32)->u32{{return x*{i % 7 + 1}+{i}}}" for i in range(130))
        bad = (
            "fn a(x:u32)->u32{return 1+x*2}"
            "fn b(y:u32)->u32{return 4294967296}"
            "fn c(z:u32)->u32{return z*true}"
            "fn d(w:u32)->u32{return w+1}"
        )
        for label, src in (("three", valid), ("many", many), ("bad", bad)):
            with self.subTest(label=label):
                fwd = analyze_detailed(src, RULES)
                rev = analyze_detailed(src, RULES, reverse_functions=True)
                self.assertEqual(rev["tokens"], fwd["tokens"])
                self.assertEqual(rev["ir"], fwd["ir"])
                self.assertEqual(rev["diagnostics"], fwd["diagnostics"])
                self.assertEqual(rev["details"]["depth"], fwd["details"]["depth"])
                self.assertEqual(rev["details"]["nodes"], fwd["details"]["nodes"])
                self.assertEqual(rev["details"]["ir_prefix"], fwd["details"]["ir_prefix"])
                self.assertEqual(rev["details"]["function_starts_gpu"], fwd["details"]["function_starts_gpu"])
                self.assertEqual(rev["details"]["functions"], fwd["details"]["functions"])
                # The contract entry point (always forward) agrees too.
                self.assertEqual(analyze(src, RULES), {"tokens": fwd["tokens"], "ir": fwd["ir"], "diagnostics": fwd["diagnostics"]})
        engine = get_engine(RULES)
        for key in ("parse_rev", "emit_ir_rev", "typecheck_rev"):
            self.assertIn(key, engine._pipelines)


if __name__ == "__main__":
    unittest.main()
