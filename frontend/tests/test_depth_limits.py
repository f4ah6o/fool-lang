"""Regression tests for deep expressions and the explicit frontend limit.

The two inputs below are valid section-11-style functions whose expression
tree is about 500 levels deep.  They used to raise RecursionError on the CPU
path while the GPU path succeeded.  Deeper input must yield the explicit
E0006 diagnostic instead of a crash, and formatting must stay non-destructive.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from frontend import MAX_EXPR_DEPTH, analyze, format_source

ROOT = Path(__file__).resolve().parents[2]
FIXTURE_RULES = json.loads((ROOT / "frontend" / "fixtures" / "v1_rules.json").read_text(encoding="utf-8"))
RIGHT_ASSOC_RULES = {
    "ops": [[43, 10, 1, 1], [42, 20, 0, 2]],
    "types": [[1, 1, 1, 1], [2, 1, 1, 1]],
}
PREFIX = "fn f(x:u32)->u32{return "
SUFFIX = "}"


def source_of(expr: str) -> str:
    return PREFIX + expr + SUFFIX


CHAIN_498 = "+".join(["x"] * 498)
PARENS_496 = "(" * 496 + "x" + ")" * 496


class DeepAcceptedInputsTests(unittest.TestCase):
    def test_left_deep_chain_498_analyzes_and_formats(self):
        source = source_of(CHAIN_498)
        result = analyze(source, FIXTURE_RULES)
        self.assertEqual(result["diagnostics"], [])
        self.assertEqual(len(result["ir"]), 1)
        body = result["ir"][0]["body"]
        # 497 left-associative additions, all with x as the leftmost leaf.
        count = 0
        node = body
        while isinstance(node, list) and node[:2] == [1, 1] and len(node) == 4 and isinstance(node[2], list):
            self.assertEqual(node[3], ["arg", 1, 0])
            count += 1
            node = node[2]
        self.assertEqual(count, 497)
        self.assertEqual(node, ["arg", 1, 0])
        # Lossless tree keeps every operator and operand.
        tree_body = result["tree"]["functions"][0]["body"]
        tree_count = 0
        while tree_body["kind"] == "binary":
            tree_count += 1
            tree_body = tree_body["left"]
        self.assertEqual(tree_count, 497)
        self.assertEqual(tree_body["kind"], "name")

        formatted = format_source(source, FIXTURE_RULES)
        self.assertEqual(
            formatted,
            "fn f(x: u32) -> u32 {\n  return " + " + ".join(["x"] * 498) + "\n}\n",
        )
        self.assertEqual(format_source(formatted, FIXTURE_RULES), formatted)
        reparsed = analyze(formatted, FIXTURE_RULES)
        self.assertEqual(reparsed["diagnostics"], [])
        self.assertEqual(reparsed["ir"], result["ir"])

    def test_paren_nest_496_analyzes_and_formats(self):
        source = source_of(PARENS_496)
        result = analyze(source, FIXTURE_RULES)
        self.assertEqual(result["diagnostics"], [])
        self.assertEqual(result["ir"], [{"name": "f", "param": "x", "body": ["arg", 1, 0]}])
        # The lossless tree retains all 496 explicit paren nodes.
        node = result["tree"]["functions"][0]["body"]
        count = 0
        while node["kind"] == "paren":
            count += 1
            node = node["inner"]
        self.assertEqual(count, 496)
        self.assertEqual(node["kind"], "name")
        self.assertEqual(result["missing"], [])

        formatted = format_source(source, FIXTURE_RULES)
        self.assertEqual(formatted, "fn f(x: u32) -> u32 {\n  return x\n}\n")
        self.assertEqual(format_source(formatted, FIXTURE_RULES), formatted)
        self.assertEqual(analyze(formatted, FIXTURE_RULES)["ir"], result["ir"])

    def test_deep_expression_still_type_checks_and_warns(self):
        # W0001 must keep working when the multiplication sits deep in a tree.
        inner = "x*1"
        expr = "(" * 300 + inner + ")" * 300
        source = source_of(expr)
        result = analyze(source, FIXTURE_RULES)
        self.assertEqual(
            result["diagnostics"],
            [{
                "code": "W0001",
                "severity": "warning",
                "start": len(PREFIX) + 300,
                "end": len(PREFIX) + 300 + len(inner),
                "args": [],
            }],
        )
        self.assertEqual(result["ir"], [{"name": "f", "param": "x", "body": [2, 1, ["arg", 1, 0], ["lit", 1, 1]]}])

        # A type error deep in a left-deep chain is still reported at `true`.
        source = source_of("+".join(["x"] * 497 + ["true"]))
        result = analyze(source, FIXTURE_RULES)
        self.assertEqual(result["ir"], [])
        self.assertEqual(
            [(d["code"], d["start"], d["end"]) for d in result["diagnostics"]],
            [("E0002", len(PREFIX) + 2 * 497, len(PREFIX) + 2 * 497 + 4)],
        )

    def test_right_associative_chain_uses_iterative_parser(self):
        expr = "+".join(["x"] * 600)
        source = source_of(expr)
        result = analyze(source, RIGHT_ASSOC_RULES)
        self.assertEqual(result["diagnostics"], [])
        body = result["ir"][0]["body"]
        count = 0
        node = body
        while isinstance(node, list) and node[:2] == [1, 1] and len(node) == 4 and isinstance(node[3], list):
            self.assertEqual(node[2], ["arg", 1, 0])
            count += 1
            node = node[3]
        self.assertEqual(count, 599)
        self.assertEqual(node, ["arg", 1, 0])
        formatted = format_source(source, RIGHT_ASSOC_RULES)
        self.assertEqual(format_source(formatted, RIGHT_ASSOC_RULES), formatted)
        self.assertEqual(analyze(formatted, RIGHT_ASSOC_RULES)["ir"], result["ir"])


class ExplicitDepthLimitTests(unittest.TestCase):
    def test_boundary_at_limit_is_accepted(self):
        expr = "(" * (MAX_EXPR_DEPTH - 1) + "x" + ")" * (MAX_EXPR_DEPTH - 1)
        result = analyze(source_of(expr), FIXTURE_RULES)
        self.assertEqual(result["diagnostics"], [])
        self.assertEqual(result["ir"][0]["body"], ["arg", 1, 0])
        # The accepted tree is serialisable as JSON without hitting a limit.
        self.assertGreater(len(json.dumps(result, ensure_ascii=False, separators=(",", ":"))), 0)

    def test_operator_chain_boundaries_at_limit(self):
        # A chain of n operands has n expression nodes on its longest path.
        for rules, name in ((FIXTURE_RULES, "left"), (RIGHT_ASSOC_RULES, "right")):
            with self.subTest(name=name):
                accepted = source_of("+".join(["x"] * MAX_EXPR_DEPTH))
                result = analyze(accepted, rules)
                self.assertEqual(result["diagnostics"], [])
                self.assertEqual(len(result["ir"]), 1)
                formatted = format_source(accepted, rules)
                self.assertEqual(format_source(formatted, rules), formatted)
                self.assertEqual(analyze(formatted, rules)["ir"], result["ir"])

                rejected = source_of("+".join(["x"] * (MAX_EXPR_DEPTH + 1)))
                result = analyze(rejected, rules)
                self.assertEqual(result["ir"], [])
                self.assertEqual(
                    result["diagnostics"],
                    [{
                        "code": "E0006",
                        "severity": "error",
                        "start": len(PREFIX),
                        "end": len(rejected) - len(SUFFIX),
                        "args": [str(MAX_EXPR_DEPTH)],
                    }],
                )
                self.assertEqual(format_source(rejected, rules), rejected)

    def test_one_level_over_limit_reports_E0006(self):
        expr = "(" * MAX_EXPR_DEPTH + "x" + ")" * MAX_EXPR_DEPTH
        source = source_of(expr)
        result = analyze(source, FIXTURE_RULES)
        self.assertEqual(result["ir"], [])
        self.assertEqual(
            result["diagnostics"],
            [{
                "code": "E0006",
                "severity": "error",
                "start": len(PREFIX),
                "end": len(source) - len(SUFFIX),
                "args": [str(MAX_EXPR_DEPTH)],
            }],
        )
        self.assertEqual(format_source(source, FIXTURE_RULES), source)
        # Same for the reverse function-processing order.
        self.assertEqual(analyze(source, FIXTURE_RULES, reverse=True), result)

    def test_much_deeper_inputs_do_not_crash(self):
        for name, expr in (
            ("parens-5000", "(" * 5000 + "x" + ")" * 5000),
            ("parens-30000", "(" * 30000 + "x" + ")" * 30000),
            ("chain-5000", "+".join(["x"] * 5000)),
        ):
            with self.subTest(name=name):
                source = source_of(expr)
                result = analyze(source, FIXTURE_RULES)
                self.assertEqual(result["ir"], [])
                self.assertEqual([d["code"] for d in result["diagnostics"]], ["E0006"])
                diag = result["diagnostics"][0]
                self.assertEqual(diag["severity"], "error")
                self.assertEqual(diag["args"], [str(MAX_EXPR_DEPTH)])
                self.assertEqual(diag["start"], len(PREFIX))
                self.assertEqual(diag["end"], len(source) - len(SUFFIX))
                self.assertEqual(format_source(source, FIXTURE_RULES), source)
                # The returned tree is cut at the documented budget: it is
                # finite, JSON-serialisable and never unbounded recursion.
                serialized = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
                self.assertIn('"kind":"truncated"', serialized)
                body = result["tree"]["functions"][0]["body"]
                depth = 0
                while body["kind"] in ("paren", "binary"):
                    depth += 1
                    body = body["inner"] if body["kind"] == "paren" else body["left"]
                self.assertLessEqual(depth, MAX_EXPR_DEPTH)
                self.assertEqual(body["kind"], "truncated")

    def test_deep_right_associative_chain_over_limit_reports_E0006(self):
        source = source_of("+".join(["x"] * 3000))
        result = analyze(source, RIGHT_ASSOC_RULES)
        self.assertEqual(result["ir"], [])
        self.assertEqual([d["code"] for d in result["diagnostics"]], ["E0006"])
        self.assertEqual(format_source(source, RIGHT_ASSOC_RULES), source)


if __name__ == "__main__":
    unittest.main()
