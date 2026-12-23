"""Integration comparison with the shared CPU frontend (tools/D).

These tests are skipped when the frontend is not present yet.  The GPU
compiler does not import or call the frontend in its implementation; this file
only compares the two independent paths after the fact.
"""

import random
import unittest

from gpu.compiler import analyze
from .common import RULES
from .test_differential import gen_function, gen_expr, render

try:
    from frontend import analyze as cpu_analyze
except Exception:  # pragma: no cover - frontend may not be ready
    cpu_analyze = None

ERROR = "error"


def diag(code, start, end):
    return {"code": code, "severity": ERROR, "start": start, "end": end, "args": []}


# Hand-fixed single-error inputs agreed with the tools owner.  Every one of
# these yields one diagnostic on the CPU side and must match the GPU exactly.
SINGLE_ERROR_CASES = [
    ("fn f(x:u32)->u32{return 1+x*}", [diag("E0001", 28, 28)]),
    ("fn f(x:u32)->u32{return 1+x*", [diag("E0001", 28, 28)]),
    ("fn f(x:u32)->u32{return x*true}", [diag("E0002", 26, 30)]),
    ("fn f(x:u32)->u32{return true}", [diag("E0002", 24, 28)]),
    ("fn f(x:u32)->u32{return true+false}", [diag("E0002", 24, 28), diag("E0002", 29, 34)]),
    ("fn f(x:u32)->u32{return 4294967296}", [diag("E0004", 24, 34)]),
    ("fn f(x:u32)->u32{return 99999999999999999999999999}", [diag("E0004", 24, 50)]),
    ("fn f(x:u32)->u32{return x/2}", [diag("E0001", 25, 25)]),
    ("fn f(x:u32)->u32{return y}", [diag("E0003", 24, 25)]),
    ("fn f(x:u32)->u32{return (1+x}", [diag("E0001", 28, 28)]),
    ("fn f(x:u32)->u32{return 1+x)}", [diag("E0001", 27, 27)]),
    ("fn f(x:u32)->u32{return ()}", [diag("E0001", 25, 25)]),
    ("fn f(x:u32)->u32{return (1+)}", [diag("E0001", 27, 27)]),
    ("fn f(x:u32)->u32{return 1 2}", [diag("E0001", 26, 26)]),
    ("fn f(x:u32)->u32{return 12abc}", [diag("E0001", 26, 26)]),
    ("fn f(x:u32)->u32{return @}", [diag("E0001", 24, 25)]),
    ("fn f(x:u32)->u32{return 1@}", [diag("E0001", 25, 25)]),
    ("fn f(x:u32)->u32{return u32}", [diag("E0001", 24, 27)]),
    ("fn f(x:u32)->u32{return 1+2} trailing", [diag("E0001", 29, 37)]),
    ("junk fn f(x:u32)->u32{return 1}", [diag("E0001", 0, 4)]),
    ("fn f(x:u32)->u32{return 1} fn f(y:u32)->u32{return y+1}", [diag("E0005", 30, 31)]),
    ("fn f(x:u32)->u32{return 1}fn g(y:u32)->u32{return y+}fn h(z:u32)->u32{return z*3}", [diag("E0001", 52, 52)]),
]


@unittest.skipUnless(cpu_analyze is not None, "frontend not ready")
class TestFrontendComparison(unittest.TestCase):
    def test_FE01_hand_fixed_single_error_matrix(self):
        for src, expected_diags in SINGLE_ERROR_CASES:
            with self.subTest(src=src):
                cpu = cpu_analyze(src, RULES)
                gpu = analyze(src, RULES)
                self.assertEqual(cpu["diagnostics"], expected_diags)
                self.assertEqual(gpu["diagnostics"], expected_diags)
                self.assertEqual(gpu["ir"], [])
                self.assertEqual(gpu["tokens"], cpu["tokens"])

    def test_FE02_contract_examples_match_cpu(self):
        for src in (
            "fn f(x:u32)->u32{return 1+x*2}",
            "fn f(x:u32)->u32{return (1+x)*2}",
            "fn f(x:u32)->u32{return 1+2*3+4}",
            "fn f(x:u32)->u32{return 1*2+3*4}",
            "fn f(x:u32)->u32{return 1+2+3+4}",
            "",
            "   \n",
            "fn f(x:u32)->u32{return 4294967295}",
            "fn f(x:u32)->u32{return 0}",
            "fn f(x:u32)->u32{return x}",
        ):
            with self.subTest(src=src):
                cpu = cpu_analyze(src, RULES)
                gpu = analyze(src, RULES)
                self.assertEqual(gpu["tokens"], cpu["tokens"])
                self.assertEqual(gpu["ir"], cpu["ir"])
                self.assertEqual(gpu["diagnostics"], cpu["diagnostics"])

    def test_FE03_random_valid_documents_match_cpu(self):
        rng = random.Random(314159)
        for i in range(80):
            n = rng.randint(1, 3)
            parts = [gen_function(rng, j, ["+", "*"], rng.random() < 0.5) for j in range(n)]
            src = rng.choice(["", " ", "\n", "\t"]).join(parts)
            with self.subTest(i=i, src=src[:80]):
                cpu = cpu_analyze(src, RULES)
                gpu = analyze(src, RULES)
                # W0001 (x * 1) is a D-only linter warning and is not part of
                # the GPU comparison target; errors must be absent on both.
                cpu_errors = [d for d in cpu["diagnostics"] if d["severity"] == "error"]
                self.assertEqual(cpu_errors, [])
                self.assertEqual(gpu["tokens"], cpu["tokens"])
                self.assertEqual(gpu["ir"], cpu["ir"])
                self.assertEqual(gpu["diagnostics"], [])

    def test_FE04_multi_function_with_one_bad_function_matches_cpu(self):
        src = (
            "fn a(x:u32)->u32{return 1+x*2}"
            "fn b(y:u32)->u32{return 4294967296}"
            "fn c(z:u32)->u32{return z*3+1}"
        )
        cpu = cpu_analyze(src, RULES)
        gpu = analyze(src, RULES)
        self.assertEqual(gpu["diagnostics"], cpu["diagnostics"])
        self.assertEqual(gpu["tokens"], cpu["tokens"])
        self.assertEqual(gpu["ir"], [])
        self.assertEqual(cpu["ir"], [])

    def test_FE05_continuous_operator_recovery_matches_cpu(self):
        # Recovery sequences agreed after aligning with the tools owner.
        for body in ("1++2", "1+*2", "x++2", "+", "*2", "1+*"):
            src = f"fn f(x:u32)->u32{{return {body}}}"
            with self.subTest(body=body):
                cpu = cpu_analyze(src, RULES)
                gpu = analyze(src, RULES)
                self.assertEqual(gpu["diagnostics"], cpu["diagnostics"])
                self.assertEqual(gpu["tokens"], cpu["tokens"])
                self.assertEqual(gpu["ir"], [])

    def test_FE06_header_single_errors_match_cpu(self):
        for src in (
            "fn f(x u32)->u32{return x}",
            "fn f(x:u32)->u32 return x}",
            "fn (x:u32)->u32{return x}",
            "fn f(x:u32->u32{return x}",
            "fn f(x:u32)->u32{return x",
        ):
            with self.subTest(src=src):
                cpu = cpu_analyze(src, RULES)
                gpu = analyze(src, RULES)
                self.assertEqual(gpu["diagnostics"], cpu["diagnostics"])
                self.assertEqual(gpu["tokens"], cpu["tokens"])
                self.assertEqual(gpu["ir"], [])


if __name__ == "__main__":
    unittest.main()
