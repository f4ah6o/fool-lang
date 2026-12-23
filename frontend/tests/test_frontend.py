"""CPU frontend tests: lexer, parser, type checker, linter, IR, formatter.

Run from repository root:
    .venv/bin/python -m unittest discover -s frontend/tests -t . -v
"""

from __future__ import annotations

import copy
import json
import random
import unittest
from pathlib import Path
from unittest import mock

from frontend import analyze, format_source
from frontend.analyzer import TypeChecker
from frontend.rules import RuleError, normalize_rules

ROOT = Path(__file__).resolve().parents[2]
FIXTURE_RULES = json.loads((ROOT / "frontend" / "fixtures" / "v1_rules.json").read_text(encoding="utf-8"))
REVERSED_RULES = {
    "ops": [[43, 20, 0, 1], [42, 10, 0, 2]],
    "types": [[1, 1, 1, 1], [2, 1, 1, 1]],
}
BASE = "fn f(x:u32)->u32{return 1+x*2}"
BASE_FORMATTED = "fn f(x: u32) -> u32 {\n  return 1 + x * 2\n}\n"


def load_json(name: str):
    return json.loads((ROOT / "conformance" / name).read_text(encoding="utf-8"))


def comment_texts(result):
    return [t["text"] for t in result["trivia"] if t["kind"] in ("line_comment", "block_comment")]


def positions_stripped(ir):
    return ir


class FrozenConformanceTests(unittest.TestCase):
    def setUp(self):
        self.v1 = load_json("expected_v1.json")
        self.edges = load_json("expected_edges.json")

    def test_section11_tokens_ir_diagnostics(self):
        result = analyze(self.v1["source"], FIXTURE_RULES)
        self.assertEqual(result["tokens"], self.v1["tokens"])
        self.assertEqual(result["ir"], self.v1["ir"])
        self.assertEqual(result["diagnostics"], [])

    def test_empty_document(self):
        result = analyze(self.edges["empty_document"]["source"], FIXTURE_RULES)
        self.assertEqual(result["tokens"], [])
        self.assertEqual(result["ir"], [])
        self.assertEqual(result["diagnostics"], [])
        self.assertEqual(result["tree"]["functions"], [])

    def test_generalization_ir(self):
        for case in self.v1["generalization"]:
            with self.subTest(case=case["id"]):
                result = analyze(case["source"], FIXTURE_RULES)
                self.assertEqual(result["diagnostics"], [])
                self.assertEqual(result["ir"], case["ir"])

    def test_parenthesized_ir(self):
        result = analyze(self.v1["eval"]["paren_source"], FIXTURE_RULES)
        self.assertEqual(result["ir"], self.v1["eval"]["paren_ir"])
        self.assertEqual(result["diagnostics"], [])

    def test_formatter_frozen_cases(self):
        for case in self.v1["formatter_cases"]:
            with self.subTest(case=case["id"]):
                out = format_source(case["input"], FIXTURE_RULES)
                self.assertEqual(out, case["expected"])
                self.assertEqual(format_source(out, FIXTURE_RULES), out)

    def test_linter_frozen_cases(self):
        for case in self.v1["linter_cases"]:
            with self.subTest(case=case["id"]):
                result = analyze(case["source"], FIXTURE_RULES)
                self.assertEqual(result["diagnostics"], case["diagnostics"])
                self.assertEqual(result["ir"], case["ir"])

    def test_diagnostic_frozen_cases(self):
        for case in self.edges["diagnostic_cases"]:
            with self.subTest(case=case["id"]):
                result = analyze(case["source"], FIXTURE_RULES)
                self.assertEqual(result["diagnostics"], case["diagnostics"])
                self.assertEqual(result["ir"], case["ir"])

    def test_rejection_cases(self):
        for case in self.edges["rejection_cases"]:
            with self.subTest(case=case["id"]):
                result = analyze(case["source"], FIXTURE_RULES)
                self.assertEqual(result["ir"], [])
                self.assertTrue(any(d["severity"] == "error" for d in result["diagnostics"]))

    def test_unsupported_v1_forms_are_rejected(self):
        cases = self.edges.get("unsupported_v1_forms", {}).get("cases", [])
        self.assertTrue(cases, "frozen unsupported v1 forms missing")
        for case in cases:
            with self.subTest(case=case["id"]):
                result = analyze(case["source"], FIXTURE_RULES)
                self.assertEqual(result["ir"], [])
                self.assertTrue(any(d["severity"] == "error" for d in result["diagnostics"]))
                self.assertEqual(format_source(case["source"], FIXTURE_RULES), case["source"])

    def test_valid_arithmetic_and_multi_function(self):
        case = self.edges["valid_arithmetic_cases"][0]
        result = analyze(case["source"], FIXTURE_RULES)
        self.assertEqual(result["ir"], case["ir"])
        self.assertEqual(result["diagnostics"], [])
        multi = self.edges["multi_function_case"]
        result = analyze(multi["source"], FIXTURE_RULES)
        self.assertEqual(result["ir"], multi["ir"])
        self.assertEqual(result["diagnostics"], [])


class LexerTests(unittest.TestCase):
    def test_token_kinds_and_half_open_byte_ranges(self):
        source = "fn f(x:u32)->u32{return 1+x*2}"
        result = analyze(source, FIXTURE_RULES)
        raw = source.encode("utf-8")
        for kind, start, end in result["tokens"]:
            self.assertIn(kind, (1, 2, 3, 4))
            self.assertGreater(end, start)
            self.assertLessEqual(end, len(raw))
        self.assertEqual([t[0] for t in result["tokens"]].count(2), 2)
        self.assertEqual(result["tokens"][-1], [3, 29, 30])

    def test_comments_and_whitespace_are_trivia_not_tokens(self):
        source = "// 先頭😀\nfn f(x:u32)->u32{ /* 日本語 */ return 1+x*2 } // 末尾\n"
        result = analyze(source, FIXTURE_RULES)
        self.assertEqual(result["diagnostics"], [])
        self.assertEqual(result["ir"], analyze(BASE, FIXTURE_RULES)["ir"])
        self.assertNotIn("comment", {t[0] for t in result["tokens"]})
        self.assertEqual(comment_texts(result), ["// 先頭😀", "/* 日本語 */", "// 末尾"])
        # Every byte of the source is covered by exactly one token or trivia.
        covered = [(t[1], t[2]) for t in result["tokens"]] + [(t["start"], t["end"]) for t in result["trivia"]]
        covered.sort()
        cursor = 0
        for start, end in covered:
            self.assertEqual(start, cursor)
            self.assertGreater(end, start)
            cursor = end
        self.assertEqual(cursor, len(source.encode("utf-8")))

    def test_utf8_byte_offsets_after_emoji(self):
        source = "fn f(x:u32)->u32{return /*😀*/ x*true}"
        result = analyze(source, FIXTURE_RULES)
        self.assertEqual(len(result["diagnostics"]), 1)
        diag = result["diagnostics"][0]
        self.assertEqual(diag["code"], "E0002")
        true_text = source.index("true")
        prefix = source[:true_text]
        self.assertEqual(diag["start"], len(prefix.encode("utf-8")))
        self.assertEqual(diag["end"], len((prefix + "true").encode("utf-8")))
        emoji_trivia = [t for t in result["trivia"] if t["kind"] == "block_comment"][0]
        self.assertEqual(emoji_trivia["text"], "/*😀*/")
        self.assertEqual(emoji_trivia["end"] - emoji_trivia["start"], len("/*😀*/".encode("utf-8")))

    def test_invalid_character_is_kind4_and_E0001(self):
        source = "fn f(x:u32)->u32{return x@1}"
        result = analyze(source, FIXTURE_RULES)
        invalid = [t for t in result["tokens"] if t[0] == 4]
        self.assertEqual(len(invalid), 1)
        at = source.index("@")
        self.assertEqual(invalid[0], [4, at, at + 1])
        self.assertTrue(result["diagnostics"])
        self.assertEqual(result["diagnostics"][0]["code"], "E0001")
        self.assertEqual(result["ir"], [])

    def test_non_ascii_outside_comment_is_invalid_spanning_utf8_bytes(self):
        source = "fn f(x:u32)->u32{return x😀}"
        result = analyze(source, FIXTURE_RULES)
        invalid = [t for t in result["tokens"] if t[0] == 4]
        self.assertEqual(len(invalid), 1)
        at = len("fn f(x:u32)->u32{return x".encode("utf-8"))
        self.assertEqual(invalid[0], [4, at, at + 4])
        self.assertEqual(result["ir"], [])

    def test_unterminated_block_comment_is_syntax_error_and_formatter_preserves(self):
        source = "fn f(x:u32)->u32{return 1+x /* 未終端"
        result = analyze(source, FIXTURE_RULES)
        self.assertTrue(any(d["code"] == "E0001" for d in result["diagnostics"]))
        self.assertEqual(result["ir"], [])
        self.assertEqual(format_source(source, FIXTURE_RULES), source)


class ParserAndRulesTests(unittest.TestCase):
    def test_precedence_and_associativity_come_from_rules(self):
        # Default: + 10 left, * 20 left.
        self.assertEqual(analyze("fn f(x:u32)->u32{return 1+x*2}", FIXTURE_RULES)["ir"][0]["body"],
                         [1, 1, ["lit", 1, 1], [2, 1, ["arg", 1, 0], ["lit", 1, 2]]])
        self.assertEqual(analyze("fn f(x:u32)->u32{return 1+2+x}", FIXTURE_RULES)["ir"][0]["body"],
                         [1, 1, [1, 1, ["lit", 1, 1], ["lit", 1, 2]], ["arg", 1, 0]])
        self.assertEqual(analyze("fn f(x:u32)->u32{return x*2*3}", FIXTURE_RULES)["ir"][0]["body"],
                         [2, 1, [2, 1, ["arg", 1, 0], ["lit", 1, 2]], ["lit", 1, 3]])
        # Reversed precedence: * 10, + 20.  The same source now groups + first.
        result = analyze("fn f(x:u32)->u32{return 1+x*2}", REVERSED_RULES)
        self.assertEqual(result["ir"][0]["body"], [2, 1, [1, 1, ["lit", 1, 1], ["arg", 1, 0]], ["lit", 1, 2]])
        self.assertEqual(result["diagnostics"], [])
        # Right-associative +: x+x+x groups to the right.
        right_assoc = {"ops": [[43, 10, 1, 1], [42, 20, 0, 2]], "types": FIXTURE_RULES["types"]}
        result = analyze("fn f(x:u32)->u32{return x+x+x}", right_assoc)
        self.assertEqual(result["ir"][0]["body"],
                         [1, 1, ["arg", 1, 0], [1, 1, ["arg", 1, 0], ["arg", 1, 0]]])

    def test_operator_symbols_come_from_rules(self):
        # Replace '*' (42) by '-' (45), same precedence/meaning.
        rules = {"ops": [[43, 10, 0, 1], [45, 20, 0, 2]], "types": FIXTURE_RULES["types"]}
        source = "fn f(x:u32)->u32{return 1+x-2}"
        result = analyze(source, rules)
        self.assertEqual(result["diagnostics"], [])
        self.assertEqual(result["ir"][0]["body"], [1, 1, ["lit", 1, 1], [2, 1, ["arg", 1, 0], ["lit", 1, 2]]])
        self.assertEqual(format_source(source, rules), "fn f(x: u32) -> u32 {\n  return 1 + x - 2\n}\n")
        # '*' is no longer an operator under this rule value.
        rejected = analyze("fn f(x:u32)->u32{return x*2}", rules)
        self.assertEqual(rejected["ir"], [])
        self.assertTrue(any(d["code"] == "E0001" for d in rejected["diagnostics"]))

    def test_invalid_rules_are_rejected(self):
        bad_values = [
            None,
            {},
            {"ops": [[43, 10, 0, 1]], "types": []},
            {"ops": [[43, 10, 0, 1], [43, 20, 0, 2]], "types": [[1, 1, 1, 1], [2, 1, 1, 1]]},
            {"ops": [[43, 10, 2, 1]], "types": [[1, 1, 1, 1]]},
            {"ops": [[43, 10, 0, 9]], "types": [[1, 1, 1, 1]]},
            {"ops": [[41, 10, 0, 1]], "types": [[1, 1, 1, 1]]},
            {"ops": [[43, 10, 0, 1]], "types": [[1, 1, 1, 7]]},
            {"ops": [[43, 10, 0, 1]], "types": [[1, 1, 1, 1], [1, 1, 1, 1]]},
        ]
        for value in bad_values:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    normalize_rules(value)

    def test_ir_ignores_parentheses_and_reparse_is_semantic(self):
        cases = [
            "fn f(x:u32)->u32{return (1+x)*2}",
            "fn f(x:u32)->u32{return ((1)+(x))*((2))}",
            "fn f(x:u32)->u32{return (1+(x*2))}",
            "fn f(x:u32)->u32{return (((x)))*((1))}",
        ]
        for source in cases:
            with self.subTest(source=source):
                result = analyze(source, FIXTURE_RULES)
                self.assertFalse([d for d in result["diagnostics"] if d["severity"] == "error"])
                formatted = format_source(source, FIXTURE_RULES)
                reparsed = analyze(formatted, FIXTURE_RULES)
                self.assertEqual(reparsed["ir"], result["ir"])
                self.assertEqual([(d["code"], d["severity"]) for d in reparsed["diagnostics"]],
                                 [(d["code"], d["severity"]) for d in result["diagnostics"]])
                self.assertEqual(format_source(formatted, FIXTURE_RULES), formatted)

    def test_trivia_parens_and_missing_nodes_are_retained(self):
        source = "fn f( /*p*/ x : u32 ) -> u32 { return ( /*a*/ 1 + x /*b*/ ) * 2 }"
        result = analyze(source, FIXTURE_RULES)
        self.assertEqual(result["diagnostics"], [])
        body = result["tree"]["functions"][0]["body"]
        self.assertEqual(body["kind"], "binary")
        self.assertEqual(body["operator"], "*")
        self.assertEqual(body["left"]["kind"], "paren")
        self.assertEqual(body["left"]["inner"]["kind"], "binary")
        self.assertEqual([t["text"] for t in result["trivia"] if t["kind"] == "block_comment"],
                         ["/*p*/", "/*a*/", "/*b*/"])
        missing = analyze("fn f(x:u32)->u32{return 1+x*}", FIXTURE_RULES)
        self.assertEqual(missing["missing"], [{"kind": "expression", "start": 28, "end": 28, "expected": "expression"}])
        product = missing["tree"]["functions"][0]["body"]["right"]
        self.assertEqual(product["operator"], "*")
        right = product["right"]
        self.assertEqual(right["kind"], "missing")
        self.assertEqual(right["range"], [28, 28])
        self.assertEqual(right["valid"], False)

    def test_recovery_reports_multiple_errors_without_crash(self):
        cases = [
            "fn f(x:u32)->u32{return 1+x*}\nfn g(y:u32)->u32{return y*true}",
            "fn f(x:u32)->u32{return 1+}\nfn g(y:u32)->u32{return z}",
            "fn f(x:u32)->u32{return x}\nfn g(y:u32)->u32{return 1+y*2+}",
            "fn f(x:u32)->u32{return (1+x*2}",
            "fn f(x:u32)->u32{return x y}",
            "fn f(x:u32)->u32{return x+*2}",
            "fn f(x:u32)->u32{}",
            "fn f(x:u32)->u32{return}",
            "fn f(x:u32)->u32",
            "fn f(x:u32)->u32{return x",
            "fn f(x:u32)->u32{return (x}",
            "fn f(x:u32)->u32{return x+}",
            "fn f(x:u32)->u32{return }",
            "fn f(->u32{return x}",
            "fn (x:u32)->u32{return x}",
            "fn f(x:u32)->u32{return x}}",
        ]
        for source in cases:
            with self.subTest(source=source):
                result = analyze(source, FIXTURE_RULES)
                self.assertEqual(result["ir"], [])
                self.assertTrue(result["diagnostics"])
                for diag in result["diagnostics"]:
                    self.assertEqual(set(diag), {"code", "severity", "start", "end", "args"})
                    self.assertIn(diag["severity"], ("error", "warning"))
                    self.assertLessEqual(diag["start"], diag["end"])
                    self.assertLessEqual(diag["end"], len(source.encode("utf-8")))
                # Diagnostics are sorted by start, end, code, args.
                keys = [(d["start"], d["end"], d["code"], tuple(d["args"])) for d in result["diagnostics"]]
                self.assertEqual(keys, sorted(keys))
                # Formatter is non-destructive on every syntax error.
                self.assertEqual(format_source(source, FIXTURE_RULES), source)

    def test_multiple_diagnostics_are_sorted(self):
        source = "fn f(x:u32)->u32{return true+4294967296+y}"
        result = analyze(source, FIXTURE_RULES)
        codes = [(d["code"], d["start"]) for d in result["diagnostics"]]
        self.assertEqual(codes, sorted(codes, key=lambda item: (item[1], item[0])))
        self.assertEqual([d["code"] for d in result["diagnostics"]], ["E0002", "E0004", "E0003"])
        self.assertEqual(result["ir"], [])


class TypeAndLintTests(unittest.TestCase):
    def diag(self, source, rules=FIXTURE_RULES):
        return analyze(source, rules)["diagnostics"]

    def test_w0001_only_for_confirmed_multiplication_by_literal_one(self):
        cases = {
            "fn f(x:u32)->u32{return x*1}": [("W0001", "warning", 24, 27)],
            "fn f(x:u32)->u32{return x*2}": [],
            "fn f(x:u32)->u32{return 1*x}": [],
            "fn f(x:u32)->u32{return x+1}": [],
            "fn f(x:u32)->u32{return x*true}": [("E0002", "error", 26, 30)],
            "fn f(x:u32)->u32{return x*false}": [("E0002", "error", 26, 31)],
            "fn f(x:u32)->u32{return x*true*1}": [("E0002", "error", 26, 30)],
            "fn f(x:u32)->u32{return x*(1)}": [("W0001", "warning", 24, 29)],
            "fn f(x:u32)->u32{return 1+x*1}": [("W0001", "warning", 26, 29)],
            "fn f(x:u32)->u32{return x*1*1}": [("W0001", "warning", 24, 27), ("W0001", "warning", 24, 29)],
            "fn f(x:u32)->u32{return (x*1)+x}": [("W0001", "warning", 25, 28)],
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                result = analyze(source, FIXTURE_RULES)
                got = [(d["code"], d["severity"], d["start"], d["end"]) for d in result["diagnostics"]]
                self.assertEqual(got, expected)
                if any(sev == "error" for _, sev, _, _ in got):
                    self.assertEqual(result["ir"], [])
                else:
                    self.assertTrue(result["ir"], "warnings alone must not reject the program")

    def test_no_implicit_cast_bool_and_u32(self):
        result = analyze("fn f(x:u32)->u32{return x*true}", FIXTURE_RULES)
        self.assertEqual(result["diagnostics"], [{"code": "E0002", "severity": "error", "start": 26, "end": 30, "args": []}])
        self.assertEqual(result["ir"], [])
        result = analyze("fn f(x:bool)->u32{return x}", FIXTURE_RULES)
        self.assertEqual(result["diagnostics"], [{"code": "E0002", "severity": "error", "start": 25, "end": 26, "args": []}])
        self.assertEqual(result["ir"], [])
        result = analyze("fn f(x:bool)->bool{return x}", FIXTURE_RULES)
        self.assertEqual(result["diagnostics"], [])
        self.assertEqual(result["ir"], [{"name": "f", "param": "x", "body": ["arg", 2, 0]}])
        result = analyze("fn f(x:bool)->bool{return true}", FIXTURE_RULES)
        self.assertEqual(result["diagnostics"], [])
        self.assertEqual(result["ir"], [{"name": "f", "param": "x", "body": ["lit", 2, True]}])
        result = analyze("fn f(x:u32)->bool{return x*2}", FIXTURE_RULES)
        self.assertEqual(result["diagnostics"], [{"code": "E0002", "severity": "error", "start": 25, "end": 28, "args": []}])
        self.assertEqual(result["ir"], [])

    def test_undefined_name_and_number_range_ranges(self):
        result = analyze("fn f(x:u32)->u32{return y}", FIXTURE_RULES)
        self.assertEqual(result["diagnostics"][0], {"code": "E0003", "severity": "error", "start": 24, "end": 25, "args": []})
        result = analyze("fn f(x:u32)->u32{return 4294967296}", FIXTURE_RULES)
        self.assertEqual(result["diagnostics"], [{"code": "E0004", "severity": "error", "start": 24, "end": 34, "args": []}])
        self.assertEqual(analyze("fn f(x:u32)->u32{return 4294967295}", FIXTURE_RULES)["diagnostics"], [])
        self.assertEqual(analyze("fn f(x:u32)->u32{return 0}", FIXTURE_RULES)["diagnostics"], [])

    def test_duplicate_names_report_later_name(self):
        result = analyze("fn f(x:u32)->u32{return x}\nfn f(y:u32)->u32{return y}", FIXTURE_RULES)
        self.assertEqual(result["diagnostics"], [{"code": "E0005", "severity": "error", "start": 30, "end": 31, "args": []}])
        result = analyze("fn f(x:u32,x:u32)->u32{return x}", FIXTURE_RULES)
        self.assertEqual(result["diagnostics"], [{"code": "E0005", "severity": "error", "start": 11, "end": 12, "args": []}])
        self.assertEqual(result["ir"], [])

    def test_reverse_processing_order_is_actually_reversed_but_results_equal(self):
        sources = [
            BASE,
            "fn f(x:u32)->u32{return 1+x*2}\nfn g(y:u32)->u32{return y*3+1}",
            "fn f(x:u32)->u32{return 1+x*}\nfn g(y:u32)->u32{return y*true}\nfn h(z:u32)->u32{return z*1}",
        ]
        for source in sources:
            forward = analyze(source, FIXTURE_RULES)
            backward = analyze(source, FIXTURE_RULES, reverse=True)
            self.assertEqual(backward["tokens"], forward["tokens"])
            self.assertEqual(backward["ir"], forward["ir"])
            self.assertEqual(backward["diagnostics"], forward["diagnostics"])

        processed = []

        def fake_check(self):
            processed.append(self.function.name)

        with mock.patch.object(TypeChecker, "check_function", fake_check):
            analyze("fn f(x:u32)->u32{return x}\nfn g(y:u32)->u32{return y}", FIXTURE_RULES)
            self.assertEqual(processed, ["f", "g"])
            processed.clear()
            analyze("fn f(x:u32)->u32{return x}\nfn g(y:u32)->u32{return y}", FIXTURE_RULES, reverse=True)
            self.assertEqual(processed, ["g", "f"])


class FormatterTests(unittest.TestCase):
    def test_base_expected_and_trailing_lf_count(self):
        out = format_source(BASE, FIXTURE_RULES)
        self.assertEqual(out, BASE_FORMATTED)
        self.assertEqual(out.count("\n") - out.rstrip("\n").count("\n"), 1)
        self.assertTrue(out.endswith("\n"))
        self.assertFalse(out.endswith("\n\n"))

    def test_reversed_precedence_changes_parentheses_and_keeps_meaning(self):
        normal = format_source("fn f(x:u32)->u32{return (1+x)*2}", FIXTURE_RULES)
        reversed_out = format_source("fn f(x:u32)->u32{return (1+x)*2}", REVERSED_RULES)
        self.assertEqual(normal, "fn f(x: u32) -> u32 {\n  return (1 + x) * 2\n}\n")
        self.assertEqual(reversed_out, "fn f(x: u32) -> u32 {\n  return 1 + x * 2\n}\n")
        self.assertNotEqual(normal, reversed_out)
        for rules, source in ((FIXTURE_RULES, "fn f(x:u32)->u32{return (1+x)*2}"), (REVERSED_RULES, "fn f(x:u32)->u32{return (1+x)*2}")):
            self.assertEqual(analyze(format_source(source, rules), rules)["ir"], analyze(source, rules)["ir"])
        normal2 = format_source("fn f(x:u32)->u32{return 1+(x*2)}", FIXTURE_RULES)
        reversed2 = format_source("fn f(x:u32)->u32{return 1+(x*2)}", REVERSED_RULES)
        self.assertEqual(normal2, "fn f(x: u32) -> u32 {\n  return 1 + x * 2\n}\n")
        self.assertEqual(reversed2, "fn f(x: u32) -> u32 {\n  return 1 + (x * 2)\n}\n")

    def test_redundant_parentheses_removed_but_meaning_preserved(self):
        for source in [
            "fn f(x:u32)->u32{return (x)}",
            "fn f(x:u32)->u32{return ((1))}",
            "fn f(x:u32)->u32{return (1+2)+x}",
            "fn f(x:u32)->u32{return 1+(2+x)}",
        ]:
            with self.subTest(source=source):
                out = format_source(source, FIXTURE_RULES)
                self.assertEqual(analyze(out, FIXTURE_RULES)["ir"], analyze(source, FIXTURE_RULES)["ir"])
                self.assertEqual(format_source(out, FIXTURE_RULES), out)

    def test_multiple_functions_bool_and_whitespace_normalization(self):
        source = "fn   f( x : u32 )->u32{\n\treturn   1+x*2\n}\n\n\nfn g( y : bool )->bool{return  true }"
        out = format_source(source, FIXTURE_RULES)
        self.assertEqual(
            out,
            "fn f(x: u32) -> u32 {\n  return 1 + x * 2\n}\nfn g(y: bool) -> bool {\n  return true\n}\n",
        )
        self.assertEqual(format_source(out, FIXTURE_RULES), out)
        self.assertEqual(analyze(out, FIXTURE_RULES)["ir"], analyze(source, FIXTURE_RULES)["ir"])

    def test_crlf_and_missing_trailing_lf_normalized(self):
        source = "fn f(x:u32)->u32{\r\n\treturn 1+x*2\r\n}"
        self.assertEqual(format_source(source, FIXTURE_RULES), BASE_FORMATTED)
        self.assertEqual(format_source(BASE, FIXTURE_RULES), BASE_FORMATTED)

    def test_empty_and_comments_only_documents(self):
        self.assertEqual(format_source("", FIXTURE_RULES), "")
        self.assertEqual(format_source("   \n\t", FIXTURE_RULES), "")
        self.assertEqual(format_source("// 日本語😀\n", FIXTURE_RULES), "// 日本語😀\n")
        self.assertEqual(format_source("// a\n// b", FIXTURE_RULES), "// a\n// b\n")
        self.assertEqual(format_source("/* block\n multi */", FIXTURE_RULES), "/* block\n multi */\n")
        self.assertEqual(format_source("// 日本語😀\n", FIXTURE_RULES), "// 日本語😀\n")

    def test_comment_order_content_and_idempotence(self):
        cases = [
            "// lead\nfn f(x:u32)->u32{ // open\n  return /*a*/ 1 + // mid\n    x * 2 // tail\n}\n",
            "fn f(/*p*/x:u32)->u32{return x/*z*/}",
            "fn f(x:u32)->u32{return ( /*a*/ 1 + x /*b*/ ) * 2}",
            "fn f(x:u32)->u32{return 1+x*2} // end",
            "/* block\n   multi 😀 */\nfn f(x:u32)->u32{return x}\n// last",
            "fn f(x:u32)->u32{return x}\n\n\n// between\nfn g(y:u32)->u32{return y+1}\n",
            "fn f(x:u32)->u32{return x//c\n*1}",
            "fn f(x:u32)->u32{return /* 日本語 */ x*true} // 警告ではない",
            "fn f(x:u32)->u32{// only body\nreturn x}",
        ]
        for rules in (FIXTURE_RULES, REVERSED_RULES):
            for source in cases:
                with self.subTest(rules=rules["ops"], source=source):
                    before = analyze(source, rules)
                    out = format_source(source, rules)
                    self.assertEqual(format_source(out, rules), out)
                    after = analyze(out, rules)
                    self.assertEqual(comment_texts(after), comment_texts(before))
                    self.assertEqual(after["ir"], before["ir"])
                    self.assertEqual(
                        [(d["code"], d["severity"]) for d in after["diagnostics"]],
                        [(d["code"], d["severity"]) for d in before["diagnostics"]],
                    )

    def test_randomized_comments_preserved_in_order_and_idempotent(self):
        rng = random.Random(77)
        comments = ["// c\n", "/*b*/", "// 日本語😀\n", "/* 日本\n 語 */"]
        base = "fn f(x:u32)->u32{return (1+x)*2}"
        analysis = analyze(base, FIXTURE_RULES)
        raw = base.encode("utf-8")
        items = sorted(
            [(t[1], t[2]) for t in analysis["tokens"]] + [(t["start"], t["end"]) for t in analysis["trivia"]]
        )
        for trial in range(120):
            out = bytearray()
            pos = 0
            for start, end in items:
                out += raw[pos:start]
                if rng.random() < 0.25:
                    out += rng.choice([b" ", b"\n", b"  "])
                    out += rng.choice(comments).encode("utf-8")
                    if rng.random() < 0.5:
                        out += b" "
                out += raw[start:end]
                pos = end
            out += raw[pos:]
            if rng.random() < 0.2:
                out = rng.choice(comments).encode("utf-8") + bytes(out)
            source = out.decode("utf-8")
            for rules in (FIXTURE_RULES, REVERSED_RULES):
                with self.subTest(trial=trial, rules=rules["ops"]):
                    before = analyze(source, rules)
                    self.assertFalse([d for d in before["diagnostics"] if d["code"] == "E0001"])
                    formatted = format_source(source, rules)
                    self.assertEqual(format_source(formatted, rules), formatted)
                    after = analyze(formatted, rules)
                    self.assertEqual(comment_texts(after), comment_texts(before))
                    self.assertEqual(after["ir"], before["ir"])
                    self.assertEqual(
                        [(d["code"], d["severity"]) for d in after["diagnostics"]],
                        [(d["code"], d["severity"]) for d in before["diagnostics"]],
                    )

    def test_syntax_errors_are_non_destructive(self):
        cases = [
            "fn f(x:u32)->u32{return 1+x*}",
            "fn f(x:u32)->u32{return 1+x*",
            "fn f(x:u32)->u32{return 1+}",
            "fn f(x:u32)->u32{return 1+x*}\r\n",
            "  fn f(x:u32)->u32{return 1+x*}   ",
            "fn f(x:u32)->u32{return /* 未終端😀",
            "fn f(x:u32)->u32{return x@1}",
            "@@@",
        ]
        for source in cases:
            with self.subTest(source=source):
                self.assertEqual(format_source(source, FIXTURE_RULES), source)

    def test_type_errors_do_not_block_formatting(self):
        source = "fn f(x:u32)->u32{return x*true}"
        out = format_source(source, FIXTURE_RULES)
        self.assertEqual(out, "fn f(x: u32) -> u32 {\n  return x * true\n}\n")
        after = analyze(out, FIXTURE_RULES)["diagnostics"]
        before = analyze(source, FIXTURE_RULES)["diagnostics"]
        self.assertEqual([(d["code"], d["severity"]) for d in after], [(d["code"], d["severity"]) for d in before])
        self.assertEqual(after[0]["end"] - after[0]["start"], 4)

    def test_randomized_idempotence_and_meaning_preservation(self):
        rng = random.Random(1234)
        atoms = ["x", "0", "1", "2", "3", "4294967295", "2147483648"]
        ops = ["+", "*"]

        def gen(depth):
            if depth <= 0 or rng.random() < 0.32:
                atom = rng.choice(atoms)
            else:
                atom = gen(depth - 1) + rng.choice(ops) + gen(depth - 1)
            if rng.random() < 0.45:
                atom = "(" + atom + ")"
            return atom

        for index in range(250):
            expr = gen(3)
            source = "fn f(x:u32)->u32{return " + expr + "}"
            for rules in (FIXTURE_RULES, REVERSED_RULES):
                with self.subTest(index=index, expr=expr, rules=rules["ops"]):
                    before = analyze(source, rules)
                    out = format_source(source, rules)
                    self.assertEqual(format_source(out, rules), out)
                    self.assertTrue(out.endswith("}\n"))
                    self.assertFalse(out.endswith("\n\n"))
                    after = analyze(out, rules)
                    self.assertEqual(after["ir"], before["ir"])
                    self.assertEqual(
                        [(d["code"], d["severity"]) for d in after["diagnostics"]],
                        [(d["code"], d["severity"]) for d in before["diagnostics"]],
                    )


class LiteralLimitTests(unittest.TestCase):
    def test_huge_literals_are_range_checked_not_conversion_crashes(self):
        nine = "9" * 5000
        result = analyze("fn f(x:u32)->u32{return " + nine + "}", FIXTURE_RULES)
        self.assertEqual(
            result["diagnostics"],
            [{"code": "E0004", "severity": "error", "start": 24, "end": 5024, "args": []}],
        )
        self.assertEqual(result["ir"], [])

        # All zeros are the value 0 regardless of length; leading zeros never
        # count as magnitude.
        zeros = "0" * 5000
        result = analyze("fn f(x:u32)->u32{return " + zeros + "}", FIXTURE_RULES)
        self.assertEqual(result["diagnostics"], [])
        self.assertEqual(result["ir"], [{"name": "f", "param": "x", "body": ["lit", 1, 0]}])
        result = analyze("fn f(x:u32)->u32{return " + "0" * 4999 + "1}", FIXTURE_RULES)
        self.assertEqual(result["diagnostics"], [])
        self.assertEqual(result["ir"], [{"name": "f", "param": "x", "body": ["lit", 1, 1]}])

        # W0001 still sees the value 1 through 4,999 leading zeros.
        result = analyze("fn f(x:u32)->u32{return x*" + "0" * 4999 + "1}", FIXTURE_RULES)
        self.assertEqual(
            result["diagnostics"],
            [{"code": "W0001", "severity": "warning", "start": 24, "end": 5026, "args": []}],
        )
        self.assertEqual(result["ir"], [{"name": "f", "param": "x", "body": [2, 1, ["arg", 1, 0], ["lit", 1, 1]]}])

    def test_u32_boundaries_survive_leading_zeros(self):
        cases = {
            "0": [],
            "01": [],
            "4294967295": [],
            "0004294967295": [],
            "0" * 4300 + "4294967295": [],
            "4294967296": ["E0004"],
            "0004294967296": ["E0004"],
            "0" * 4300 + "4294967296": ["E0004"],
            "9" * 4300: ["E0004"],
            "9" * 4301: ["E0004"],
        }
        for literal, codes in cases.items():
            with self.subTest(digits=len(literal), suffix=literal[-12:]):
                result = analyze("fn f(x:u32)->u32{return " + literal + "}", FIXTURE_RULES)
                self.assertEqual([d["code"] for d in result["diagnostics"]], codes)
                if codes:
                    self.assertEqual(result["ir"], [])
                    self.assertEqual(result["diagnostics"][0]["start"], 24)
                    self.assertEqual(result["diagnostics"][0]["end"], 24 + len(literal))
                else:
                    self.assertEqual(result["ir"][0]["body"], ["lit", 1, int(literal[-10:])])

    def test_huge_literals_do_not_depend_on_python_conversion_limit(self):
        import sys

        if not hasattr(sys, "set_int_max_str_digits"):
            self.skipTest("this Python has no int-string conversion limit")
        previous = sys.get_int_max_str_digits()
        try:
            sys.set_int_max_str_digits(640)
            # Confirm the process limit is really active for a one-shot int().
            with self.assertRaises(ValueError):
                int("9" * 641)
            cases = [
                ("9" * 5000, "E0004"),
                ("0" * 5000, None),
                ("9" * 641, "E0004"),
                ("0" * 640 + "4294967295", None),
                ("0" * 640 + "4294967296", "E0004"),
            ]
            for literal, expected in cases:
                with self.subTest(digits=len(literal), suffix=literal[-10:]):
                    result = analyze("fn f(x:u32)->u32{return " + literal + "}", FIXTURE_RULES)
                    got = [d["code"] for d in result["diagnostics"]]
                    self.assertEqual(got, [] if expected is None else [expected])
                    if expected is None:
                        self.assertEqual(result["ir"][0]["body"], ["lit", 1, int(literal[-10:])])
                    else:
                        self.assertEqual(result["ir"], [])
        finally:
            sys.set_int_max_str_digits(previous)

    def test_huge_literals_format_without_dropping_digits(self):
        nine = "9" * 5000
        source = "fn f(x:u32)->u32{return " + nine + "}"
        formatted = format_source(source, FIXTURE_RULES)
        self.assertEqual(formatted, "fn f(x: u32) -> u32 {\n  return " + nine + "\n}\n")
        self.assertEqual(format_source(formatted, FIXTURE_RULES), formatted)
        result = analyze(formatted, FIXTURE_RULES)
        self.assertEqual(
            [(d["code"], d["start"], d["end"]) for d in result["diagnostics"]],
            [("E0004", 31, 5031)],
        )

        zeros = "0" * 5000
        source = "fn f(x:u32)->u32{return " + zeros + "}"
        formatted = format_source(source, FIXTURE_RULES)
        self.assertEqual(formatted, "fn f(x: u32) -> u32 {\n  return " + zeros + "\n}\n")
        self.assertEqual(format_source(formatted, FIXTURE_RULES), formatted)
        result = analyze(formatted, FIXTURE_RULES)
        self.assertEqual(result["diagnostics"], [])
        self.assertEqual(result["ir"], [{"name": "f", "param": "x", "body": ["lit", 1, 0]}])


class SeedIntegrationTests(unittest.TestCase):
    def test_real_seed_rules_match_fixture_and_analyze(self):
        try:
            from seed.api import load_rules
        except Exception as exc:  # pragma: no cover - environment dependent
            self.skipTest(f"seed.api unavailable: {exc}")
        rules = load_rules()
        self.assertEqual(rules, FIXTURE_RULES)
        result = analyze(BASE, rules)
        self.assertEqual(result["ir"], load_json("expected_v1.json")["ir"])
        self.assertEqual(format_source(BASE, rules), BASE_FORMATTED)


if __name__ == "__main__":
    unittest.main()
