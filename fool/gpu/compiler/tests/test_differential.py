"""Randomized differential tests: GPU result vs independent CPU oracle.

The oracle in ``oracle.py`` uses precedence climbing; the GPU uses
shunting-yard in WGSL.  Expected values are never produced by the compiler
under test.
"""

import random
import unittest

from gpu.compiler import analyze, analyze_detailed
from .common import RULES, RULES_REVERSED, RULES_RIGHT, RULES_SAME, RULES_SWAPPED, MAX_U32
from .oracle import analyze_valid

RULE_SETS = {
    "default": RULES,
    "reversed_precedence": RULES_REVERSED,
    "right_assoc": RULES_RIGHT,
    "same_precedence": RULES_SAME,
    "swapped_semantics": RULES_SWAPPED,
}
LITERALS = ["0", "1", "2", "3", "7", "9", "10", "42", "99", "100", "12345", "4294967295", "2147483648", "007", "0000000001"]
WS = ["", " ", "  ", "\t", "\n", " \n ", "\r\n"]


def gen_expr(rng: random.Random, depth: int, param: str, ops: list[str]) -> list[str]:
    """Return a token-string list for a valid u32 expression."""
    if depth <= 0 or rng.random() < 0.34:
        return [rng.choice([param] + LITERALS)]
    r = rng.random()
    if r < 0.28:
        return ["("] + gen_expr(rng, depth - 1, param, ops) + [")"]
    left = gen_expr(rng, depth - 1, param, ops)
    right = gen_expr(rng, depth - 1, param, ops)
    op = rng.choice(ops)
    # Avoid accidental token merging across generated pieces: pieces are tokens.
    return left + [op] + right


def render(tokens: list[str], rng: random.Random, spaced: bool) -> str:
    out = []
    for i, tok in enumerate(tokens):
        if i:
            if spaced:
                ws = rng.choice(WS)
            else:
                ws = ""
            prev = tokens[i - 1]
            # Never glue two word-like tokens into one lexeme.
            a = prev[-1].isalnum() or prev[-1] == "_"
            b = tok[0].isalnum() or tok[0] == "_"
            if ws == "" and a and b:
                ws = " "
            out.append(ws)
        out.append(tok)
    return "".join(out)


def gen_function(rng: random.Random, index: int, ops: list[str], spaced: bool) -> str:
    name = ["f", "g", "h", "main", "add1", "f_2", "X"][index % 7]
    param = ["x", "y", "z", "arg0", "_p"][index % 5]
    expr = gen_expr(rng, rng.randint(0, 5), param, ops)
    toks = ["fn", name, "(", param, ":", "u32", ")", "->", "u32", "{", "return"] + expr + ["}"]
    if spaced:
        # Whitespace is allowed between any two tokens in this subset.
        return render(toks, rng, True)
    return render(toks, rng, False)


class TestDifferentialValid(unittest.TestCase):
    def _check(self, src: str, rules: dict, label: str):
        expected = analyze_valid(src, rules)
        got = analyze_detailed(src, rules)
        self.assertEqual(got["diagnostics"], [], label)
        self.assertEqual(got["tokens"], expected["tokens"], label)
        self.assertEqual(got["ir"], expected["ir"], label)
        self.assertEqual(got["details"]["depth"], expected["depth"], label)
        parents = {node["anchor"]: node["parent_anchor"] for node in got["details"]["nodes"]}
        self.assertEqual(parents, dict(expected["parents"]), label)
        # analyze() must be the contract projection of analyze_detailed().
        plain = analyze(src, rules)
        self.assertEqual(plain, {"tokens": got["tokens"], "ir": got["ir"], "diagnostics": got["diagnostics"]}, label)

    def test_DIFF01_random_single_functions_all_rule_sets(self):
        rng = random.Random(20261223)
        count = 0
        for rule_name, rules in RULE_SETS.items():
            ops = [chr(row[0]) for row in rules["ops"]]
            for i in range(60):
                spaced = (i % 2 == 1)
                src = gen_function(rng, i, ops, spaced)
                self._check(src, rules, f"{rule_name} #{i}: {src!r}")
                count += 1
        self.assertEqual(count, 300)

    def test_DIFF02_random_multi_function_documents(self):
        rng = random.Random(77)
        for rule_name, rules in RULE_SETS.items():
            ops = [chr(row[0]) for row in rules["ops"]]
            for case in range(12):
                n = rng.randint(1, 4)
                parts = [gen_function(rng, i, ops, rng.random() < 0.5) for i in range(n)]
                src = rng.choice(["", " ", "\n", "\t"]).join(parts)
                self._check(src, rules, f"{rule_name} multi#{case}: {src!r}")

    def test_DIFF03_long_and_deep_random(self):
        rng = random.Random(4242)
        ops = ["+", "*"]
        for case in range(12):
            depth = rng.choice([6, 7, 8])
            expr = gen_expr(rng, depth, "x", ops)
            # Keep source size moderate while still forcing many workgroups.
            while len(" ".join(expr)) > 6000:
                expr = gen_expr(rng, depth - 1, "x", ops)
            src = render(["fn", "big", "(", "x", ":", "u32", ")", "->", "u32", "{", "return"] + expr + ["}"], rng, False)
            self._check(src, RULES, f"long#{case} len={len(src)}")


if __name__ == "__main__":
    unittest.main()
