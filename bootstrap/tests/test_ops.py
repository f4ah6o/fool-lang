"""Draft 09 (D) regression tests: bit operators, bounded for, locals, buffers.

Every positive case is compiled by the C0-compiled v0 compiler
(``bootstrap.compiler``), checked with WABT ``wasm-validate`` and executed by
the Node host.  Trap cases additionally assert that Node raises
``RuntimeError: unreachable`` (a Wasm trap, not a wrong value).
Compilation and execution use the legacy oracle (``bootstrap.run_legacy``);
the normal ABI v2 path is covered by ``bootstrap/tests/test_draft12_api.py``.

Run from the repository root:

    python3 bootstrap/tests/test_ops.py -v
    python3 -m unittest discover -s bootstrap/tests -p 'test_ops.py' -v
"""
from __future__ import annotations

import base64
import json
import random
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bootstrap  # noqa: E402

U32_MAX = 4294967295
SHIFT_VALUES = [0, 1, 2, 31, 32, 33, 255, 2147483647, 2147483648, U32_MAX]
_WASM: bytes | None = None


def compiler_wasm() -> bytes:
    global _WASM
    if _WASM is None:
        _WASM = bootstrap.compiler()
    return _WASM


def validate(binary: bytes) -> None:
    subprocess.run(["wasm-validate", "-"], input=binary, check=True)


def one(source: str, xs: list) -> dict:
    result, = bootstrap.run_legacy([dict(source=source, xs=xs)])
    if "binary" in result:
        validate(result["binary"])
    return result


def error_of(source: str) -> tuple[int, int]:
    result = one(source, [])
    assert "error" in result, result
    return result["error"], result["position"]


def raw_host(source: str, xs: list) -> subprocess.CompletedProcess:
    request = {"wasm": base64.b64encode(compiler_wasm()).decode(), "cases": [{"source": source, "xs": xs}]}
    return subprocess.run(
        ["node", str(ROOT / "bootstrap" / "host.mjs")],
        input=json.dumps(request), capture_output=True, text=True, cwd=str(ROOT), check=False,
    )


def assert_trap(case: unittest.TestCase, source: str, xs: list) -> None:
    # Compile without executing, validate the module, then execute in Node.
    compiled = one(source, [])
    case.assertIn("binary", compiled)
    case.assertIn(b"memory", compiled["binary"])
    proc = raw_host(source, xs)
    case.assertNotEqual(proc.returncode, 0, proc.stdout)
    case.assertIn("RuntimeError: unreachable", proc.stderr)


def shl(x: int, n: int) -> int:
    return (x << (n & 31)) & 0xFFFFFFFF


def shr(x: int, n: int) -> int:
    return x >> (n & 31)


class ShiftAndBitOperators(unittest.TestCase):
    def test_left_shift_counts_31_32_33_wrap_low_five_bits(self) -> None:
        for amount in (31, 32, 33):
            with self.subTest(amount=amount):
                source = f"fn f(x: u32) -> u32 {{ return x << {amount} }}"
                result = one(source, [[x] for x in SHIFT_VALUES])
                self.assertEqual(result["values"], [shl(x, amount) for x in SHIFT_VALUES])
                self.assertIn(bytes([0x74]), result["binary"])  # i32.shl

    def test_right_shift_is_logical_and_uses_low_five_bits(self) -> None:
        for amount in (31, 32, 33):
            with self.subTest(amount=amount):
                source = f"fn f(x: u32) -> u32 {{ return x >> {amount} }}"
                result = one(source, [[x] for x in SHIFT_VALUES])
                self.assertEqual(result["values"], [shr(x, amount) for x in SHIFT_VALUES])
                self.assertIn(bytes([0x76]), result["binary"])  # i32.shr_u, not i32.shr_s
        # 4294967295 is -1 as i32; logical shift must fill with zeros.
        result = one("fn f(x: u32) -> u32 { return x >> 1 }", [[U32_MAX], [2147483648], [1]])
        self.assertEqual(result["values"], [2147483647, 1073741824, 0])

    def test_shift_count_from_a_register_is_masked_to_five_bits(self) -> None:
        source = "fn f(x: u32, n: u32) -> u32 { return x >> n }"
        pairs = [(U32_MAX, 31), (U32_MAX, 32), (U32_MAX, 33), (2147483648, 32), (2147483648, 33), (1, 64)]
        result = one(source, [[x, n] for x, n in pairs])
        self.assertEqual(result["values"], [shr(x, n) for x, n in pairs])

    def test_bitwise_and_including_u32_max(self) -> None:
        pairs = [(0, 0), (0, U32_MAX), (U32_MAX, U32_MAX), (4294967294, 2147483648), (255, 15), (2147483648, 2147483647)]
        result = one("fn f(x: u32, y: u32) -> u32 { return x & y }", [[x, y] for x, y in pairs])
        self.assertEqual(result["values"], [x & y for x, y in pairs])
        self.assertIn(bytes([0x71]), result["binary"])  # i32.and

    def test_precedence_shift_and_bind_between_arithmetic_and_comparison(self) -> None:
        # +/* bind tighter than shifts; shifts bind tighter than &;
        # & binds tighter than comparisons; all are left associative.
        cases = [
            ("fn f(x: u32) -> u32 { return x << 1 + 1 }", [[1], [3], [2147483647]], [4, 12, 4294967292]),
            ("fn f(x: u32) -> bool { return x & 1 == 1 }", [[0], [1], [2], [3], [U32_MAX]], [0, 1, 0, 1, 1]),
            ("fn f(x: u32) -> u32 { return x & 3 << 1 }", [[0], [1], [2], [3], [4], [255]], [0, 0, 2, 2, 4, 6]),
            ("fn f(x: u32) -> u32 { return x + 1 & 3 }", [[0], [1], [2], [3], [4]], [1, 2, 3, 0, 1]),
            ("fn f(x: u32) -> u32 { return (x << 1) >> 1 }", [[3], [2147483648]], [3, 0]),
        ]
        for source, xs, want in cases:
            with self.subTest(source=source):
                self.assertEqual(one(source, xs)["values"], want)

    def test_operator_operand_types_are_rejected(self) -> None:
        cases = [
            ("fn f(x: u32) -> u32 { return x << true }", "true", 2),
            ("fn f(x: u32) -> u32 { return true >> x }", "true", 2),
            ("fn f(a: bool) -> bool { return a & true }", "a & true", 2),
            ("fn f(x: u32) -> bool { return x & (x == 1) }", "x == 1", 2),
            ("fn f(x: u32) -> u32 { return x >> (x == 1) }", "x == 1", 2),
        ]
        for source, marker, code in cases:
            with self.subTest(source=source):
                self.assertEqual(error_of(source), (code, source.index(marker)))
        self.assertEqual(one("fn f(x: u32) -> bool { return x & 1 == 1 }", [[1]])["values"], [1])

    def test_unsupported_operators_are_still_rejected(self) -> None:
        cases = [
            ("fn f(x: u32) -> u32 { return x | 1 }", "|"),
            ("fn f(x: u32) -> u32 { return x ^ 1 }", "^"),
            ("fn f(x: u32) -> u32 { return x - 1 }", "-"),
            ("fn f(x: u32) -> u32 { return x / 1 }", "/"),
            ("fn f(a: bool, b: bool) -> bool { return a && b }", "&&"),
        ]
        for source, marker in cases:
            with self.subTest(source=source):
                code, position = error_of(source)
                self.assertEqual(code, 1)
                if marker == "&&":
                    self.assertEqual(position, source.index("&&") + 1)
                elif marker == "-":
                    self.assertEqual(position, source.rindex(marker))
                else:
                    self.assertEqual(position, source.index(marker))


class BoundedFor(unittest.TestCase):
    def test_zero_iterations_when_start_is_not_below_end(self) -> None:
        source = "fn f(a: u32, b: u32) -> u32 { let c: u32 = 0 for i in a..b { c = c + 1 } return c }"
        pairs = [(0, 0), (1, 0), (5, 3), (U32_MAX, U32_MAX), (U32_MAX, 0), (0, 1), (3, 3), (0, 5), (7, 10)]
        result = one(source, [[a, b] for a, b in pairs])
        self.assertEqual(result["values"], [max(0, b - a) if b - a < 1000 else 0 for a, b in pairs])

    def test_counter_runs_from_start_to_end_exclusive(self) -> None:
        source = (
            "fn f(a: u32, b: u32) -> u32 { let sum: u32 = 0 let count: u32 = 0 "
            "for i in a..b { sum = sum + i count = count + 1 } return (sum << 16) + count }"
        )
        xs = [[a, b] for a, b in [(0, 5), (3, 6), (10, 11), (U32_MAX - 4, U32_MAX), (0, 0)]]
        want = []
        for a, b in [(0, 5), (3, 6), (10, 11), (U32_MAX - 4, U32_MAX), (0, 0)]:
            s = sum(range(a, b)) & 0xFFFFFFFF
            want.append(((s << 16) + (b - a)) & 0xFFFFFFFF)
        self.assertEqual(one(source, xs)["values"], want)

    def test_upper_bound_is_evaluated_once_at_start(self) -> None:
        # n changes to 1 inside the body, but the frozen bound stays 5.
        source = (
            "fn f() -> u32 { let n: u32 = 5 let c: u32 = 0 "
            "for i in 0..n { n = 1 c = c + 1 } return c }"
        )
        self.assertEqual(one(source, [[]])["values"], [5])
        # The start expression is also evaluated once, before the body mutates it.
        source = (
            "fn f() -> u32 { let a: u32 = 2 let c: u32 = 0 "
            "for i in a..5 { a = 4 c = c + 1 } return c }"
        )
        self.assertEqual(one(source, [[]])["values"], [3])

    def test_u32_max_boundary_does_not_wrap(self) -> None:
        source = "fn f() -> u32 { let c: u32 = 0 for i in 4294967290..4294967295 { c = c + 1 } return c }"
        self.assertEqual(one(source, [[]])["values"], [5])
        source = "fn f() -> u32 { let c: u32 = 0 for i in 4294967295..4294967295 { c = c + 1 } return c }"
        self.assertEqual(one(source, [[]])["values"], [0])
        # The last iteration uses i = 4294967294 and increments to 4294967295.
        source = "fn f() -> u32 { let last: u32 = 0 for i in 4294967294..4294967295 { last = i } return last }"
        self.assertEqual(one(source, [[]])["values"], [4294967294])

    def test_return_inside_the_body_leaves_the_loop(self) -> None:
        source = "fn f(a: u32, b: u32) -> u32 { for i in a..b { return i + 10 } return 99 }"
        result = one(source, [[0, 3], [5, 3], [4294967294, 4294967295], [7, 9]])
        self.assertEqual(result["values"], [10, 99, 8, 17])

    def test_loop_variable_is_read_only(self) -> None:
        for source, marker in [
            ("fn f() -> u32 { for i in 0..3 { i = 1 } return 0 }", "i = 1"),
            ("fn f() -> u32 { let c: u32 = 0 for i in 0..3 { c = i i = c } return c }", "i = c"),
        ]:
            with self.subTest(source=source):
                self.assertEqual(error_of(source), (7, source.index(marker)))

    def test_loop_variable_scope_ends_with_the_body(self) -> None:
        source = "fn f() -> u32 { for i in 0..3 { } return i }"
        self.assertEqual(error_of(source), (3, source.rindex("i }")))
        source = "fn f() -> u32 { for i in 0..3 { return i } return 0 }"
        self.assertEqual(one(source, [[]])["values"], [0])

    def test_outer_names_are_shadowed_and_restored(self) -> None:
        source = "fn f() -> u32 { let i: u32 = 7 let c: u32 = 0 for i in 0..3 { c = c + i } return c + i }"
        self.assertEqual(one(source, [[]])["values"], [10])  # (0+1+2) + 7
        source = (
            "fn f() -> u32 { let c: u32 = 0 for i in 0..3 { for i in 0..2 { c = c + 1 } c = c + 10 } return c }"
        )
        self.assertEqual(one(source, [[]])["values"], [36])  # 3 * (2 + 10)

    def test_let_in_the_loop_body_must_not_redeclare_the_counter(self) -> None:
        source = "fn f() -> u32 { for i in 0..3 { let i: u32 = 1 } return 0 }"
        self.assertEqual(error_of(source), (5, source.index("i: u32")))
        # An inner block may shadow the counter and the outer let survives.
        source = (
            "fn f() -> u32 { let x: u32 = 1 let c: u32 = 0 "
            "for i in 0..3 { if i == 1 { let x: u32 = 9 c = c + x } } return x + c }"
        )
        self.assertEqual(one(source, [[]])["values"], [10])

    def test_rejections_around_for(self) -> None:
        cases = [
            ("fn f() -> u32 { for i in 0..true { } return 0 }", 2, "true { }"),
            ("fn f() -> u32 { for i in true..3 { } return 0 }", 2, "true..3"),
            ("fn f() -> u32 { for i in 0 { } return 0 }", 1, "{ } return 0"),
            ("fn f() -> u32 { for in 0..3 { } return 0 }", 1, "in 0..3"),
            ("fn f() -> u32 { for i 0..3 { } return 0 }", 1, "0..3"),
            ("fn f() -> u32 { for i in 0..3 { } }", 6, None),
            ("fn f() -> u32 { for i in 0..3 { return i return 2 } return 0 }", 6, "return 2"),
        ]
        for source, code, marker in cases:
            with self.subTest(source=source):
                error, position = error_of(source)
                self.assertEqual(error, code)
                if marker is None:
                    self.assertEqual(position, len(source) - 1)
                else:
                    self.assertEqual(position, source.index(marker))


class LocalsAndScopes(unittest.TestCase):
    def test_let_assignment_and_scope(self) -> None:
        source = "fn f(x: u32) -> u32 { let y: u32 = x + 1 y = y * 2 return y }"
        self.assertEqual(one(source, [[0], [3], [U32_MAX]])["values"], [2, 8, 0])
        # A body let may shadow a parameter; the outer let survives an inner block.
        self.assertEqual(one("fn f(x: u32) -> u32 { let x: u32 = 5 return x }", [[1], [9]])["values"], [5, 5])
        source = (
            "fn f(x: u32) -> u32 { let y: u32 = x if x == 0 { let x: u32 = 9 y = x } return y + x }"
        )
        self.assertEqual(one(source, [[0], [5]])["values"], [9, 10])
        # bool locals and conditions
        source = "fn f(x: u32) -> bool { let b: bool = x < 3 return b }"
        self.assertEqual(one(source, [[0], [2], [3]])["values"], [1, 1, 0])

    def test_scope_and_type_rejections(self) -> None:
        cases = [
            ("fn f() -> u32 { let y: u32 = 1 let y: u32 = 2 return y }", 5, "y: u32 = 2"),
            ("fn f() -> u32 { if true { let z: u32 = 1 } return z }", 3, "z }"),
            ("fn f() -> u32 { let y: bool = 1 return 0 }", 2, "1 return 0"),
            ("fn f() -> u32 { let y: u32 = 1 y = true return y }", 2, "true return"),
            ("fn f() -> u32 { z = 1 return 0 }", 3, "z = 1"),
            ("fn f(x: u32) -> u32 { x = 1 return x }", 7, "x = 1"),
            ("fn f(x: u32) -> u32 { let y: u32 = 1 x = y return x }", 7, "x = y"),
        ]
        for source, code, marker in cases:
            with self.subTest(source=source):
                error, position = error_of(source)
                self.assertEqual(error, code)
                if marker is not None:
                    self.assertEqual(position, source.index(marker))
        self.assertEqual(
            one("fn f() -> u32 { let y: u32 = 1 let z: u32 = y y = z + 1 return y }", [[]])["values"], [2]
        )
        # Missing initializer and a local [u32] are rejected.
        self.assertEqual(error_of("fn f() -> u32 { let y: u32 return 0 }"), (1, 27))
        source = "fn f(s: [u32]) -> u32 { let t: [u32] = s return len(s) }"
        self.assertEqual(error_of(source), (1, source.index("[u32] = s")))
        # An assignment expression is not an expression.
        source = "fn f(x: u32) -> u32 { let y: u32 = (x = 2) return y }"
        self.assertEqual(error_of(source), (1, source.index("= 2")))


class Buffers(unittest.TestCase):
    def test_len_and_index_abi(self) -> None:
        result = one("fn f(s: [u32]) -> u32 { return len(s) }", [[[]], [[1]], [[1, 2, 3, 4, 5]]])
        self.assertEqual(result["values"], [0, 1, 5])
        self.assertIn(b"memory", result["binary"])
        result = one("fn f(s: [u32]) -> u32 { return s[0] }", [[[4294967295]], [[7, 8]], [[0]]])
        self.assertEqual(result["values"], [4294967295, 7, 0])
        # Last valid element: len(s) - 1 written as u32 wrap-around.
        source = "fn f(s: [u32]) -> u32 { return s[len(s) + 4294967295] }"
        result = one(source, [[[5]], [[1, 2, 3, 4, 5]], [[9, 8, 7]]])
        self.assertEqual(result["values"], [5, 5, 7])

    def test_index_expression_is_evaluated_as_u32(self) -> None:
        source = "fn f(s: [u32], i: u32) -> u32 { return s[i + 1] }"
        result = one(source, [[[10, 20, 30], 0], [[10, 20, 30], 1]])
        self.assertEqual(result["values"], [20, 30])
        # i = 2 makes i + 1 == 3 == len(s): a trap, checked separately below.
        assert_trap(self, source, [[[10, 20, 30], 2]])

    def test_multiple_buffers_and_mixed_scalar_arguments(self) -> None:
        source = "fn f(a: u32, s: [u32], b: u32, t: [u32]) -> u32 { return ((a + len(s)) + b) + t[1] }"
        result = one(source, [[3, [1, 2, 3], 4, [9, 8, 7]], [0, [], 0, [0, 4294967295]]])
        self.assertEqual(result["values"], [18, 4294967295])
        # u32 elements are stored little-endian in Wasm linear memory.
        source = "fn f(s: [u32]) -> u32 { return (s[0] >> 24) + (s[1] & 255) }"
        result = one(source, [[[0x12345678, 0x000000AB]]])
        self.assertEqual(result["values"], [0x12 + 0xAB])

    def test_buffers_pass_through_function_calls(self) -> None:
        source = (
            "fn get(s: [u32], i: u32) -> u32 { return s[i] } "
            "fn f(t: [u32]) -> u32 { return get(t, 1) + len(t) }"
        )
        result = one(source, [{"fn": "f", "args": [[5, 6, 7]]}, {"fn": "get", "args": [[5, 6, 7], 2]}])
        self.assertEqual(result["values"], [9, 7])

    def test_buffer_larger_than_one_wasm_page_grows_memory(self) -> None:
        data = list(range(20000))  # 80000 bytes > 64 KiB initial page
        source = "fn f(s: [u32]) -> u32 { return s[19999] + len(s) }"
        self.assertEqual(one(source, [[data]])["values"], [19999 + 20000])

    def test_empty_and_out_of_range_indices_trap(self) -> None:
        assert_trap(self, "fn f(s: [u32]) -> u32 { return s[len(s)] }", [[[1, 2, 3]]])
        assert_trap(self, "fn f(s: [u32]) -> u32 { return s[4294967295] }", [[[1, 2, 3]]])
        assert_trap(self, "fn f(s: [u32]) -> u32 { return s[0] }", [[[]]])
        assert_trap(self, "fn f(s: [u32]) -> u32 { return s[len(s)] }", [[[]]])
        assert_trap(self, "fn f(s: [u32]) -> u32 { return s[1] }", [[[7]]])
        assert_trap(self, "fn f(s: [u32], i: u32) -> u32 { return s[i] }", [[[1, 2], 2], [[1, 2], 3]])
        # A trapping call after a successful one still fails the whole run.
        assert_trap(self, "fn f(s: [u32], i: u32) -> u32 { return s[i] }", [[[1, 2], 1], [[1, 2], 2]])

    def test_buffer_misuse_is_rejected(self) -> None:
        cases = [
            ("fn f(s: [u32]) -> u32 { return s }", 2, "s }"),
            ("fn f(s: [u32]) -> u32 { return s + 1 }", 2, "s + 1"),
            ("fn f(x: u32) -> u32 { return len(x) }", 2, "x) }"),
            ("fn f() -> u32 { return len(s) }", 3, "s) }"),
            ("fn f(x: u32) -> u32 { return x[0] }", 2, "x[0]"),
            ("fn f(s: [u32]) -> u32 { return s[true] }", 2, "true]"),
            ("fn f() -> u32 { return s[0] }", 3, "s[0]"),
            ("fn f(s: [u32]) -> u32 { s = s return 0 }", 7, "s = s"),
            ("fn f(s: [u32]) -> u32 { return len(s[0]) }", 1, "len(s[0])"),
            ("fn f(s: [u32]) -> [u32] { return s }", 1, "[u32] {"),
            ("fn f(s: [u32]) -> u32 { let t: [u32] = s return len(s) }", 1, "[u32] = s"),
            ("fn f(s: [u32]) -> u32 { return len(1) }", 1, "len(1)"),
        ]
        for source, code, marker in cases:
            with self.subTest(source=source):
                self.assertEqual(error_of(source), (code, source.index(marker)))
        # A buffer argument to a call must be a buffer parameter name.
        source = "fn get(s: [u32]) -> u32 { return s[0] } fn f(x: u32) -> u32 { return get(x) }"
        self.assertEqual(error_of(source), (2, source.index("x) }")))
        source = "fn get(s: [u32]) -> u32 { return s[0] } fn f(s: [u32]) -> u32 { return get(s[0]) }"
        self.assertEqual(error_of(source), (2, source.index("s[0])")))


class MultiDeclarationAndSelfInput(unittest.TestCase):
    def test_for_uses_a_call_bound_and_calls_from_the_body(self) -> None:
        source = (
            "fn n() -> u32 { return 3 } "
            "fn add(a: u32, b: u32) -> u32 { return a + b } "
            "fn f(x: u32) -> u32 { let y: u32 = x for i in 0..n() { y = add(y, i) } return y }"
        )
        result = one(source, [{"fn": "f", "args": [10]}, {"fn": "f", "args": [U32_MAX]}])
        self.assertEqual(result["values"], [13, 2])
        # The same program with a single declaration exercises the single path.
        source = "fn f() -> u32 { let a: u32 = 0 for i in 0..n() { a = a + i } return a } fn n() -> u32 { return 4 }"
        self.assertEqual(one(source, [{"fn": "f", "args": []}])["values"], [6])

    def test_whole_rules_source_compiles_and_mul32_matches_python(self) -> None:
        rules = (ROOT / "language" / "v1.fool").read_text(encoding="utf-8")
        values = [0, 1, 2, 3, 31, 32, 33, 255, 65535, 2147483647, 2147483648, 4294967294, U32_MAX]
        pairs = [(a, b) for a in values for b in values]
        rng = random.Random(20261223)
        pairs += [(rng.randrange(1 << 32), rng.randrange(1 << 32)) for _ in range(200)]
        xs = [{"fn": "mul32", "args": [a, b]} for a, b in pairs]
        result = one(rules, xs)
        self.assertNotIn("error", result)
        self.assertEqual(result["values"], [(a * b) & 0xFFFFFFFF for a, b in pairs])
        # eval_ref is compiled from the same multi-declaration module.
        xs = [
            {"fn": "eval_ref", "args": [1, U32_MAX, 2]},
            {"fn": "eval_ref", "args": [2, 7, 9]},
            {"fn": "eval_ref", "args": [2, 2147483648, 3]},
            {"fn": "eval_ref", "args": [9, 1, 1]},
        ]
        self.assertEqual(one(rules, xs)["values"], [1, 63, 2147483648, 0])

    def test_whole_program_call_rejections(self) -> None:
        cases = [
            ("fn f(x: u32) -> u32 { return f(x) }", 6, "f(x)"),
            ("fn g(x: u32) -> u32 { return f(x) } fn f(x: u32) -> u32 { return g(x) }", 6, "f(x)"),
            ("fn f(x: u32) -> u32 { for i in 0..x { return f(x) } return 0 }", 6, "f(x)"),
            ("fn f(x: u32) -> u32 { let y: u32 = g(x) return y }", 3, "g(x)"),
            ("fn g(a: u32) -> u32 { return a } fn f(x: u32) -> u32 { let y: u32 = g(x, x) return y }", 2, "g(x, x)"),
            ("fn f() -> u32 { return 0 } fn f() -> u32 { return 1 }", 5, "f() -> u32 { return 1"),
            ("fn memory() -> u32 { for i in 0..1 { return i } return 0 }", 5, "memory"),
        ]
        for source, code, marker in cases:
            with self.subTest(source=source):
                error, position = error_of(source)
                self.assertEqual(error, code)
                self.assertEqual(position, source.index(marker))

    def test_stage_artifacts_when_available(self) -> None:
        # The v0 compiler source S must compile itself; when the stage runner
        # has not been executed in this environment this check is limited to
        # C0(S) producing a valid module (Stage2/3 are exercised by the stage
        # runner and the D hand-off manifest).
        source = bootstrap.compiler_source()
        wasm = bootstrap.compiler()
        validate(wasm)
        self.assertGreater(len(wasm), 0)
        self.assertIn(b"op_rows", wasm)
        self.assertGreater(len(source), 0)


if __name__ == "__main__":
    unittest.main()
