"""Seed B test suite: MoonBit C0, v0 rules, Wasm execution, mutations, diagnostics.

Run from repository root:
    .venv/bin/python seed/tests/test_seed.py
or:
    .venv/bin/python -m unittest discover -s seed/tests -v

Exit code: 0 = pass, 1 = failure, 77 = environment not ready
(node / wasm-validate / MoonBit missing).
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import unittest

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from seed.api import (  # noqa: E402
    C0_EXECUTABLE,
    DEFAULT_RULES,
    WasmTrap,
    compile_v0,
    evaluate,
    load_rules,
    rules_source,
)
from seed.wasm import run_calls, run_function  # noqa: E402

FOOL_DIR = Path(__file__).resolve().parents[2]
LANGUAGE_DIR = FOOL_DIR / "language"
NODE = shutil.which("node")
WASM_VALIDATE = shutil.which("wasm-validate")
WASM_INTERP = shutil.which("wasm-interp")
_VALIDATED: set[str] = set()
_TMP = tempfile.TemporaryDirectory(prefix="fool-seed-test-")
_TMP_PATH = Path(_TMP.name)

MUL32_SOURCE = """fn mul32(a: u32, b: u32) -> u32 {
  let acc: u32 = 0
  for i in 0..32 {
    if ((b >> i) & 1) == 1 {
      acc = acc + (a << i)
    }
  }
  return acc
}"""

DEFAULT_IR = {
    "name": "f",
    "param": "x",
    "body": [1, 1, ["lit", 1, 1], [2, 1, ["arg", 1, 0], ["lit", 1, 2]]],
}
FLIPPED_IR = {
    "name": "f",
    "param": "x",
    "body": [2, 1, [1, 1, ["lit", 1, 1], ["arg", 1, 0]], ["lit", 1, 2]],
}


def validate_wasm(wasm: bytes, label: str = "") -> None:
    digest = hashlib.sha256(wasm).hexdigest()
    if digest in _VALIDATED:
        return
    path = _TMP_PATH / ("module_%s.wasm" % digest[:16])
    path.write_bytes(wasm)
    proc = subprocess.run([WASM_VALIDATE, str(path)], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise AssertionError("wasm-validate failed for %s: %s" % (label, proc.stderr.strip()))
    _VALIDATED.add(digest)


def pos_of(src: str, needle: str, start: int = 0) -> int:
    """UTF-8 byte position of needle in src."""
    return src.encode("utf-8").index(needle.encode("utf-8"), start)


def build_tree(expr: str, rules: dict) -> list:
    """Test-only precedence-climbing parser driven by rules["ops"].

    This is not part of the Seed runtime: it exists to show that the operator
    table read from the v0 rules source changes the v1 tree, including the
    precedence-flip experiment.  It contains no operator table of its own.
    """
    ops = {row[0]: row for row in rules["ops"]}
    tokens: list[tuple[str, object]] = []
    i = 0
    while i < len(expr):
        c = expr[i]
        if c.isspace():
            i += 1
        elif c.isdigit():
            j = i
            while j < len(expr) and expr[j].isdigit():
                j += 1
            tokens.append(("num", int(expr[i:j])))
            i = j
        elif c.isalpha() or c == "_":
            j = i
            while j < len(expr) and (expr[j].isalnum() or expr[j] == "_"):
                j += 1
            tokens.append(("ident", expr[i:j]))
            i = j
        elif c in "()":
            tokens.append((c, c))
            i += 1
        else:
            tokens.append(("op", ord(c)))
            i += 1
    pos = 0

    def parse(min_prec: int) -> list:
        nonlocal pos
        kind, value = tokens[pos]
        if kind == "num":
            node = ["lit", 1, value]
            pos += 1
        elif kind == "ident":
            if value != "x":
                raise ValueError("unknown test variable %r" % (value,))
            node = ["arg", 1, 0]
            pos += 1
        elif kind == "(":
            pos += 1
            node = parse(0)
            if tokens[pos][0] != ")":
                raise ValueError("missing ')'")
            pos += 1
        else:
            raise ValueError("unexpected token %r" % (value,))
        while pos < len(tokens) and tokens[pos][0] == "op" and tokens[pos][1] in ops:
            row = ops[tokens[pos][1]]
            _ascii, prec, direction, meaning = row
            if prec < min_prec:
                break
            pos += 1
            rhs = parse(prec if direction == 1 else prec + 1)
            node = [meaning, 1, node, rhs]
        return node

    tree = parse(0)
    if pos != len(tokens):
        raise ValueError("trailing tokens in expression")
    return tree


def ref_mul32(a: int, b: int) -> int:
    return (a * b) & 0xFFFFFFFF


class SeedTest(unittest.TestCase):
    maxDiff = None

    def compile_ok(self, src: str) -> bytes:
        wasm = compile_v0(src)
        self.assertTrue(wasm[:8] == b"\x00asm\x01\x00\x00\x00", "Wasm header")
        validate_wasm(wasm, src[:60])
        return wasm

    def call(self, src: str, export: str = "f", args=(), memory=None) -> int:
        return run_function(self.compile_ok(src), export, args, memory)

    def assert_error(self, src: str, pos: int, *needles: str) -> str:
        with self.assertRaises(ValueError) as ctx:
            compile_v0(src)
        msg = str(ctx.exception)
        self.assertTrue(msg.startswith("byte %d: " % pos), "expected byte %d, got: %s" % (pos, msg))
        for needle in needles:
            self.assertIn(needle, msg)
        return msg


class TestDiagnostics(SeedTest):
    def test_v1_multiplication_rejected_at_operator_position(self):
        src = "fn f(x:u32)->u32{return 1+x*2}"
        self.assert_error(src, pos_of(src, "*"), "operator '*'", "multiplication", "v1")
        self.assertEqual(pos_of(src, "*"), 27)

    def test_star_rejected_with_or_without_parentheses(self):
        for src in (
            "fn f(x:u32)->u32{return x*2}",
            "fn f(x:u32)->u32{return (x*2)}",
            "fn f(x:u32)->u32{return 1+(x*2)}",
            "fn f(x:u32)->u32{return (1+x)*2}",
        ):
            with self.subTest(src=src):
                self.assert_error(src, pos_of(src, "*"), "operator '*'", "multiplication")

    def test_unsupported_operators(self):
        cases = [
            ("/", "return x/2"),
            ("%", "return x%2"),
            ("-", "return x-2"),
            ("|", "return x|2"),
            ("^", "return x^2"),
            ("!", "return !x"),
            ("~", "return ~x"),
            ("&&", "return x<2 && true"),
            ("||", "return x<2 || true"),
        ]
        for op, body in cases:
            src = "fn f(x:u32)->u32{%s}" % body if op not in ("&&", "||") else "fn f(x:u32)->bool{%s}" % body
            with self.subTest(op=op):
                msg = self.assert_error(src, pos_of(src, op, pos_of(src, "return")), "not supported")
                self.assertIn(op, msg)

    def test_nested_binary_requires_parentheses(self):
        src = "fn f(x:u32)->u32{return 1+2+3}"
        self.assert_error(src, pos_of(src, "+3"), "parentheses")
        # Explicit parentheses are accepted and associate as written.
        self.assertEqual(self.call("fn f(x:u32)->u32{return (1+2)+x}", args=[4]), 7)
        self.assertEqual(self.call("fn f(x:u32)->u32{return 1+(2+x)}", args=[4]), 7)

    def test_missing_tokens(self):
        cases = [
            ("fn f(x:u32)->u32{return 1+}", "}", "expected expression"),
            ("fn f(x:u32)->u32{return 1+", None, "expected expression"),
            ("fn f(x:u32)->u32{return (1+2}", "}", "expected ')'"),
            ("fn f(x:u32)->u32{return 1", None, "expected '}'"),
            ("fn f(x:u32)->u32{return }", "}", "expected expression"),
            ("fn f(x:u32)->u32{return true}", "true", "return type mismatch"),
        ]
        for src, needle, reason in cases:
            pos = len(src.encode("utf-8")) if needle is None else pos_of(src, needle, pos_of(src, "return"))
            with self.subTest(src=src):
                self.assert_error(src, pos, reason)

    def test_semicolon_and_unexpected_character(self):
        src = "fn f(x:u32)->u32{return 1; return 2}"
        self.assert_error(src, pos_of(src, ";"), "unexpected character ';'")
        src2 = "fn f(x:u32)->u32{return 1 @ 2}"
        self.assert_error(src2, pos_of(src2, "@"), "unexpected character '@'")
        # No semicolons are needed; newlines are ordinary whitespace.
        self.assertEqual(self.call("fn f(x:u32)->u32{\n return 1\n}", args=[0]), 1)

    def test_integer_literal_range(self):
        for literal in ("4294967296", "999999999999999999999999", "18446744073709551616"):
            src = "fn f(x:u32)->u32{return %s}" % literal
            with self.subTest(literal=literal):
                self.assert_error(src, pos_of(src, literal), "does not fit in u32")
        self.assertEqual(self.call("fn f(x:u32)->u32{return 4294967295}", args=[0]), 0xFFFFFFFF)
        self.assertEqual(self.call("fn f(x:u32)->u32{return 00000000000000000001}", args=[0]), 1)

    def test_utf8_positions_and_comments(self):
        # An emoji is four UTF-8 bytes; positions must count bytes, not code points.
        src = "fn f(x:u32)->u32{ // 😀 あ\n return y }"
        self.assert_error(src, pos_of(src, "y", pos_of(src, "return")), "undefined variable 'y'")
        src2 = "fn f(x:u32)->u32{ // 日本語\n return 1+ }"
        self.assert_error(src2, pos_of(src2, "}"), "expected expression")
        src3 = "fn f(x:u32)->u32{ // あ\n return 1+x*2 }"
        self.assert_error(src3, pos_of(src3, "*"), "operator '*'")
        # Non-ASCII outside a comment is rejected at its first UTF-8 byte.
        src4 = "fn f(x:u32)->u32{return 1 + あ}"
        self.assert_error(src4, pos_of(src4, "あ"), "non-ASCII byte")
        # UTF-8 is fine inside line comments, including CRLF input.
        self.assertEqual(self.call("fn f(x:u32)->u32{ // あ😀\r\n return x+1\r\n}", args=[2]), 3)

    def test_duplicate_function_parameter_local(self):
        src = "fn f(x:u32)->u32{return x} fn f(x:u32)->u32{return 1}"
        self.assert_error(src, pos_of(src, "} fn f") + 5, "duplicate function definition 'f'")
        src2 = "fn f(x:u32, x:u32)->u32{return x}"
        self.assert_error(src2, pos_of(src2, ", x") + 2, "duplicate parameter 'x'")
        src3 = "fn f(x:u32)->u32{let y:u32=1 let y:u32=2 return y}"
        self.assert_error(src3, pos_of(src3, "let y:u32=2") + 4, "duplicate local variable 'y'")
        src4 = "fn f(x:u32)->u32{for i in 0..3 {let i:u32=2} return 0}"
        self.assert_error(src4, pos_of(src4, "let i:u32=2") + 4, "duplicate local variable 'i'")

    def test_recursion_direct_and_indirect(self):
        src = "fn f(x:u32)->u32{return f(x)}"
        self.assert_error(src, pos_of(src, "f", pos_of(src, "return")), "recursive call to 'f'")
        src2 = "fn f(x:u32)->u32{return g(x)} fn g(x:u32)->u32{return f(x)}"
        self.assert_error(src2, pos_of(src2, "f(x)}"), "recursive call to 'f'", "indirect")
        src3 = "fn a(x:u32)->u32{return b(x)} fn b(x:u32)->u32{return c(x)} fn c(x:u32)->u32{return a(x)}"
        self.assert_error(src3, pos_of(src3, "a(x)}"), "recursive call to 'a'")

    def test_calls_undefined_arity_and_argument_types(self):
        src = "fn f(x:u32)->u32{return g(x)}"
        self.assert_error(src, pos_of(src, "g", pos_of(src, "return")), "undefined function 'g'")
        src2 = "fn f(x:u32)->u32{return g(1,2)} fn g(x:u32)->u32{return x}"
        self.assert_error(src2, pos_of(src2, "g", pos_of(src2, "return")), "expects 1 argument(s), got 2")
        src3 = "fn f(x:u32)->u32{return g(true)} fn g(x:u32)->u32{return x}"
        self.assert_error(src3, pos_of(src3, "true"), "argument 1 of 'g' expects u32, found bool")
        src4 = "fn g(xs:[u32])->u32{return len(xs)} fn f(x:u32)->u32{return g(x)}"
        self.assert_error(src4, pos_of(src4, "g(x)}") + 2, "argument 1 of 'g' expects [u32], found u32")
        src5 = "fn g(x:u32)->u32{return x} fn f(xs:[u32])->u32{return g(xs)}"
        self.assert_error(src5, pos_of(src5, "g(xs)}") + 2, "buffer 'xs' cannot be used as a scalar value")

    def test_types_and_scopes(self):
        cases = [
            ("fn f(x:u32)->u32{return x+true}", "+", "operator requires u32 and u32, found u32 and bool"),
            ("fn f(x:u32)->bool{return x+1}", "+", "return type mismatch in 'f': expected bool, found u32"),
            ("fn f(x:u32)->u32{if x {return 1} return 0}", "x {", "if condition must have type bool, found u32"),
            ("fn f(x:u32)->u32{return y}", "y}", "undefined variable 'y'"),
            ("fn f(x:u32)->u32{let y:bool=1 return 0}", "1 return", "type mismatch in let 'y': declared bool, initializer has type u32"),
            ("fn f(x:u32)->u32{let y:u32=true return 0}", "true return", "type mismatch in let 'y': declared u32, initializer has type bool"),
            ("fn f(x:u32)->u32{return true==1}", "==", "equality requires two operands of the same type"),
            ("fn f(x:u32)->u32{return true<false}", "<", "ordering comparison requires u32 and u32"),
            ("fn f(x:u32)->u32{x=1 return x}", "x=1", "cannot assign to read-only variable 'x'"),
            ("fn f(x:u32)->u32{for i in 0..3 {i=2} return 0}", "i=2", "cannot assign to read-only variable 'i'"),
            ("fn f(x:u32)->u32{if x==1 {let z:u32=1} return z}", "z}", "undefined variable 'z'"),
            ("fn f(x:u32)->u32{for i in 0..3 {let z:u32=1} return i}", "i}", "undefined variable 'i'"),
            ("fn f(x:u32)->u32{for i in 0..3 {let z:u32=1} return z}", "z}", "undefined variable 'z'"),
            ("fn f(x:u32)->u32{let y:u32=true return y}", "true return", "type mismatch in let 'y'"),
            ("fn f(x:u32)->bool{return true<false}", "<", "ordering comparison"),
        ]
        for src, needle, reason in cases:
            with self.subTest(src=src):
                self.assert_error(src, pos_of(src, needle), reason)

    def test_return_paths(self):
        msg = self.assert_error("fn f(x:u32)->u32{if x==1 {return 1}}", 3, "does not return a value on every path")
        self.assertIn("'f'", msg)
        self.assert_error("fn f(x:u32)->u32{for i in 0..2 {return 1}}", 3, "does not return a value on every path")
        self.assert_error("fn f(x:u32)->u32{let y:u32=1}", 3, "does not return a value on every path")
        self.assert_error("fn g(x:u32)->u32{let y:u32=x+1}", 3, "does not return a value on every path")
        # Both branches return, so no trailing return is needed.
        self.assertEqual(self.call("fn f(x:u32)->u32{if x==0 {return 10} else {return 20}}", args=[1]), 20)
        # A trailing return after a non-returning if is enough.
        self.assertEqual(self.call("fn f(x:u32)->u32{if x==0 {return 10} return 20}", args=[1]), 20)

    def test_reserved_names_and_return_types(self):
        self.assert_error("fn len(x:u32)->u32{return x}", 3, "expected function name after 'fn'")
        self.assert_error("fn f(x:u32)->[u32]{return x}", pos_of("fn f(x:u32)->[u32]{return x}", "[u32]"), "return type '[u32]' is not supported")
        self.assert_error("fn f(x:u32)->u32{let b:[u32]=x return 1}", pos_of("fn f(x:u32)->u32{let b:[u32]=x return 1}", "[u32]"), "local buffer variables are not supported")
        self.assert_error("fn f(x:u32)->u32{return 1} garbage", pos_of("fn f(x:u32)->u32{return 1} garbage", "garbage"), "expected a function declaration")

    def test_buffer_diagnostics(self):
        cases = [
            ("fn f(xs:[u32])->u32{return xs}", "xs}", "buffer 'xs' cannot be used as a scalar value"),
            ("fn f(xs:[u32])->u32{return len(1)}", "1)", "len expects a [u32] parameter name"),
            ("fn f(xs:[u32])->u32{return len(xs[0])}", "xs[0])", "len expects a [u32] parameter name"),
            ("fn f(xs:[u32])->u32{return xs[true]}", "true", "buffer index must have type u32, found bool"),
            ("fn f(x:u32)->u32{return x[0]}", "x[0]", "indexing requires a [u32] buffer, but 'x' has type u32"),
            ("fn f(xs:[u32])->u32{return xs+1}", "xs+1", "buffer 'xs' cannot be used as a scalar value"),
            ("fn f(xs:[u32])->u32{return xs[0]+true}", "+", "operator requires u32 and u32, found u32 and bool"),
            ("fn f(xs:[u32])->u32{xs[0]=1 return 0}", "xs[0]=1", "expression statements are not allowed"),
            ("fn f(xs:[u32])->u32{let ys:[u32]=xs return 0}", "[u32]", "local buffer variables are not supported"),
        ]
        for src, needle, reason in cases:
            with self.subTest(src=src):
                start = pos_of(src, "let ys") if needle == "[u32]" else 0
                self.assert_error(src, pos_of(src, needle, start), reason)

    def test_nul_byte_rejected(self):
        src = "fn f(x:u32)->u32{return 1}\x00"
        with self.assertRaises(ValueError) as ctx:
            compile_v0(src)
        self.assertIn("byte %d" % len("fn f(x:u32)->u32{return 1}"), str(ctx.exception))
        self.assertIn("NUL", str(ctx.exception))


class TestV0Execution(SeedTest):
    def test_generic_linear_memory_primitives(self):
        # Draft 10: four byte-addressed primitives let a fool program build
        # data in linear memory without adding language-specific host logic.
        src = """fn f() -> u32 {
  let a: u32 = mstore32(64, 305419896)
  let b: u32 = mstore8(68, 171)
  let c: u32 = mstore8(69, 205)
  let w: u32 = mload32(64)
  let h: u32 = mload8(68)
  let l: u32 = mload8(69)
  return w + ((h << 8) + l)
}"""
        # h is the byte at 68 (0xab), l the byte at 69 (0xcd): (h << 8) + l = 0xabcd.
        self.assertEqual(self.call(src), (0x12345678 + 0xABCD) & 0xFFFFFFFF)
        # Stores return 0 and the low byte is stored.
        src2 = """fn f() -> u32 {
  let z: u32 = mstore8(0, 511)
  let x: u32 = mload8(0)
  return x + z
}"""
        self.assertEqual(self.call(src2), 255)
        # memgrow returns the previous page count and exposes the new page.
        src3 = """fn f() -> u32 {
  let old: u32 = memgrow(1)
  let z: u32 = mstore32(70000, 12345)
  return old + mload32(70000)
}"""
        self.assertEqual(self.call(src3), 12346)

    def test_arithmetic_and_bitwise_u32(self):
        self.assertEqual(self.call("fn f(x:u32)->u32{return x+1}", args=[0xFFFFFFFF]), 0)
        self.assertEqual(self.call("fn f(a:u32,b:u32)->u32{return a+b}", args=[0x80000000, 0x80000000]), 0)
        self.assertEqual(self.call("fn f(a:u32,b:u32)->u32{return a+b}", args=[0xFFFFFFFF, 0xFFFFFFFF]), 0xFFFFFFFE)
        self.assertEqual(self.call("fn f(a:u32,b:u32)->u32{return a&b}", args=[0xFFFFFFFF, 0x80000001]), 0x80000001)
        self.assertEqual(self.call("fn f(a:u32,b:u32)->u32{return a&b}", args=[0xF0F0F0F0, 0x0FF00FF0]), 0x00F000F0)

    def test_shift_amount_uses_low_five_bits(self):
        shl = "fn f(x:u32,n:u32)->u32{return x<<n}"
        shr = "fn f(x:u32,n:u32)->u32{return x>>n}"
        for x in (0, 1, 3, 0x80000000, 0xFFFFFFFF, 0x12345678):
            for n in (0, 1, 5, 31, 32, 33, 34, 63, 64, 0xFFFFFFFF):
                with self.subTest(x=x, n=n):
                    k = n & 31
                    self.assertEqual(self.call(shl, args=[x, n]), (x << k) & 0xFFFFFFFF)
                    self.assertEqual(self.call(shr, args=[x, n]), x >> k)
        # Logical right shift fills with zero even for the top bit.
        self.assertEqual(self.call("fn f(x:u32)->u32{return x>>1}", args=[0x80000000]), 0x40000000)
        self.assertEqual(self.call("fn f(x:u32)->u32{return x>>31}", args=[0x80000000]), 1)

    def test_comparisons_are_unsigned_and_boolean(self):
        pairs = [(0, 0), (0, 1), (1, 0), (0x7FFFFFFF, 0x80000000), (0x80000000, 0x7FFFFFFF), (0xFFFFFFFF, 0), (0, 0xFFFFFFFF), (0x80000000, 0x80000000)]
        checks = {
            "==": lambda a, b: int(a == b),
            "!=": lambda a, b: int(a != b),
            "<": lambda a, b: int(a < b),
            "<=": lambda a, b: int(a <= b),
            ">": lambda a, b: int(a > b),
            ">=": lambda a, b: int(a >= b),
        }
        for op, oracle in checks.items():
            src = "fn f(a:u32,b:u32)->bool{return a %s b}" % op
            for a, b in pairs:
                with self.subTest(op=op, a=a, b=b):
                    self.assertEqual(self.call(src, args=[a, b]), oracle(a, b))
        for op, oracle in (("==", lambda a, b: int(a == b)), ("!=", lambda a, b: int(a != b))):
            src = "fn f(a:bool,b:bool)->bool{return a %s b}" % op
            for a, b in ((0, 0), (0, 1), (1, 0), (1, 1)):
                with self.subTest(op=op, a=a, b=b):
                    self.assertEqual(self.call(src, args=[a, b]), oracle(a, b))

    def test_bool_literals_params_and_returns(self):
        self.assertEqual(self.call("fn f(x:u32)->bool{return true}", args=[0]), 1)
        self.assertEqual(self.call("fn f(x:u32)->bool{return false}", args=[0]), 0)
        self.assertEqual(self.call("fn f(b:bool)->u32{if b {return 1} else {return 2}}", args=[1]), 1)
        self.assertEqual(self.call("fn f(b:bool)->u32{if b {return 1} else {return 2}}", args=[0]), 2)
        self.assertEqual(self.call("fn f(x:u32)->bool{return x==1}", args=[1]), 1)
        self.assertEqual(self.call("fn f(x:u32)->bool{return x==1}", args=[2]), 0)
        self.assertEqual(self.call("fn f(x:u32)->u32{return x}", args=[0xFFFFFFFF]), 0xFFFFFFFF)

    def test_let_assignment_and_block_scopes(self):
        self.assertEqual(self.call("fn f(x:u32)->u32{let y:u32=x+1 return y+2}", args=[1]), 4)
        self.assertEqual(self.call("fn f(x:u32)->u32{let y:u32=x if x<10 {y=5} return y}", args=[3]), 5)
        self.assertEqual(self.call("fn f(x:u32)->u32{let y:u32=x if x<10 {y=5} else {y=7} return y}", args=[13]), 7)
        # Inner block shadows the outer local and does not modify it.
        self.assertEqual(self.call("fn f(x:u32)->u32{let y:u32=1 if true {let y:u32=5 y=y+1} return y}", args=[0]), 1)
        # Assignment inside a nested block updates a visible outer local.
        self.assertEqual(self.call("fn f(x:u32)->u32{let y:u32=1 if true {y=y+x} return y}", args=[4]), 5)
        # A fresh inner local is re-initialised on every loop iteration.
        src = "fn f(x:u32)->u32{let acc:u32=0 for i in 0..x {let t:u32=i+1 acc=acc+t} return acc}"
        self.assertEqual(self.call(src, args=[4]), 10)

    def test_if_else_if_else_and_early_return(self):
        src = "fn f(x:u32)->u32{let y:u32=x if x<5 {y=1} else if x<10 {y=2} else {y=3} return y}"
        for x, want in ((0, 1), (4, 1), (5, 2), (9, 2), (10, 3), (0xFFFFFFFF, 3)):
            self.assertEqual(self.call(src, args=[x]), want)
        src2 = "fn f(x:u32)->u32{for i in 0..x {if i==3 {return i+10}} return 99}"
        self.assertEqual(self.call(src2, args=[5]), 13)
        self.assertEqual(self.call(src2, args=[2]), 99)
        self.assertEqual(self.call(src2, args=[0]), 99)

    def test_bounded_for_semantics(self):
        sum_src = "fn f(x:u32)->u32{let acc:u32=0 for i in 0..x {acc=acc+i} return acc}"
        self.assertEqual(self.call(sum_src, args=[0]), 0)
        self.assertEqual(self.call(sum_src, args=[1]), 0)
        self.assertEqual(self.call(sum_src, args=[5]), 10)
        self.assertEqual(self.call(sum_src, args=[100]), 4950)
        # start >= end gives zero iterations; start is inclusive, end exclusive.
        self.assertEqual(self.call("fn f(x:u32)->u32{let acc:u32=99 for i in x..5 {acc=acc+1} return acc}", args=[10]), 99)
        self.assertEqual(self.call("fn f(x:u32)->u32{let acc:u32=99 for i in x..5 {acc=acc+1} return acc}", args=[5]), 99)
        self.assertEqual(self.call("fn f(x:u32)->u32{let acc:u32=0 for i in 2..5 {acc=acc+i} return acc}", args=[0]), 2 + 3 + 4)
        # The end bound is evaluated once at loop entry.
        src = "fn f(x:u32)->u32{let n:u32=5 let acc:u32=0 for i in 0..n {n=1 acc=acc+1} return acc}"
        self.assertEqual(self.call(src, args=[0]), 5)
        # The start bound is also captured once at loop entry.
        src2 = "fn f(x:u32)->u32{let s:u32=2 let acc:u32=0 for i in s..5 {s=0 acc=acc+1} return acc}"
        self.assertEqual(self.call(src2, args=[0]), 3)
        # Nested loops.
        src3 = "fn f(x:u32)->u32{let acc:u32=0 for i in 0..3 {for j in 0..4 {acc=acc+1}} return acc}"
        self.assertEqual(self.call(src3, args=[0]), 12)
        # A for variable may shadow an outer name; the outer binding is restored.
        src4 = "fn f(x:u32)->u32{let i:u32=100 let acc:u32=0 for i in 0..3 {acc=acc+i} return acc+i}"
        self.assertEqual(self.call(src4, args=[0]), 3 + 100)
        # Iterating up to the largest u32 terminates without wrapping the counter.
        src5 = "fn f(x:u32)->u32{let acc:u32=0 for i in 0xFFFFFFFE..0xFFFFFFFF {acc=acc+1} return acc}" if False else "fn f(x:u32)->u32{let acc:u32=0 for i in 4294967294..4294967295 {acc=acc+1} return acc}"
        self.assertEqual(self.call(src5, args=[0]), 1)

    def test_function_calls_forward_backward_and_multiarg(self):
        self.assertEqual(self.call("fn g(a:u32,b:u32)->u32{return a+b} fn f(x:u32)->u32{return g(x,2)}", args=[3]), 5)
        self.assertEqual(self.call("fn f(x:u32)->u32{return g(x)} fn g(x:u32)->u32{return x+1}", args=[3]), 4)
        self.assertEqual(self.call("fn answer()->u32{return 42} fn f(x:u32)->u32{return answer()+x}", args=[1]), 43)
        self.assertEqual(self.call("fn f(x:u32)->u32{return h(x,true)} fn h(a:u32,b:bool)->u32{if b {return a+1} else {return a}}", args=[41]), 42)
        self.assertEqual(self.call("fn f(x:u32)->bool{return even(x)} fn even(a:u32)->bool{return (a&1)==0}", args=[4]), 1)
        self.assertEqual(self.call("fn f(x:u32)->bool{return even(x)} fn even(a:u32)->bool{return (a&1)==0}", args=[5]), 0)
        # Nested calls as operands and as indices.
        self.assertEqual(self.call("fn inc(a:u32)->u32{return a+1} fn f(x:u32)->u32{return inc(inc(x))}", args=[1]), 3)
        src = "fn one()->u32{return 1} fn f(xs:[u32])->u32{return xs[one()]}"
        self.assertEqual(self.call(src, args=[1024, 2], memory={"offset": 1024, "u32": [5, 7]}), 7)

    def test_empty_program_and_determinism(self):
        for src in ("", "// only a comment あ\n", "   \n\t"):
            with self.subTest(src=src):
                wasm = self.compile_ok(src)
                self.assertEqual(run_calls(wasm, []), [])
        src = "fn f(x:u32)->u32{return x+1}"
        self.assertEqual(compile_v0(src), compile_v0(src))
        # Directly invoke the C0 executable twice to confirm deterministic output.
        a = subprocess.run([str(C0_EXECUTABLE), src], capture_output=True, text=True, check=True)
        b = subprocess.run([str(C0_EXECUTABLE), src], capture_output=True, text=True, check=True)
        self.assertEqual(a.stdout, b.stdout)
        self.assertEqual(bytes.fromhex(a.stdout.strip()), compile_v0(src))

    def test_buffers_read_only_bounds_and_abi(self):
        sum_src = """fn sum(xs: [u32]) -> u32 {
  let acc: u32 = 0
  for i in 0..len(xs) {
    acc = acc + xs[i]
  }
  return acc
}"""
        values = [1, 2, 3, 0xFFFFFFFF]
        self.assertEqual(self.call(sum_src, export="sum", args=[1024, 4], memory={"offset": 1024, "u32": values}), sum(values) & 0xFFFFFFFF)
        self.assertEqual(self.call(sum_src, export="sum", args=[1024, 0], memory={"offset": 1024, "u32": []}), 0)
        self.assertEqual(self.call(sum_src, export="sum", args=[1024, 1], memory={"offset": 1024, "u32": values}), 1)
        # A shifted pointer is a valid read-only subrange.
        get0 = "fn f(xs:[u32])->u32{return xs[0]}"
        self.assertEqual(self.call(get0, args=[1028, 1], memory={"offset": 1024, "u32": [5, 7]}), 7)
        # len() reflects the passed count, not the allocated size.
        self.assertEqual(self.call("fn f(xs:[u32])->u32{return len(xs)}", args=[1024, 3], memory={"offset": 1024, "u32": [1, 2, 3, 4, 5]}), 3)
        self.assertEqual(self.call("fn f(xs:[u32])->u32{return len(xs)}", args=[0, 0]), 0)
        # The same buffer (overlapping ranges) may be passed twice.
        alias = "fn first(xs:[u32])->u32{return xs[0]} fn second(xs:[u32])->u32{return xs[1]} fn both(xs:[u32],ys:[u32])->u32{return first(xs)+second(ys)}"
        self.assertEqual(self.call(alias, export="both", args=[2048, 2, 2048, 2], memory={"offset": 2048, "u32": [5, 7]}), 12)
        # Two distinct buffers and mixed scalar/buffer/bool parameters.
        mix = "fn mix(a:u32,xs:[u32],b:bool,ys:[u32])->u32{if b {return (a+xs[0])+ys[1]} else {return (a+xs[1])+ys[0]}}"
        mem = {"offset": 4096, "u32": [10, 20, 30, 40, 50, 60]}
        self.assertEqual(self.call(mix, export="mix", args=[1, 4096, 2, 1, 4108, 2], memory=mem), 1 + 10 + 50)
        self.assertEqual(self.call(mix, export="mix", args=[1, 4096, 2, 0, 4108, 2], memory=mem), 1 + 20 + 40)
        # A buffer parameter is forwarded as (ptr, len) to another function.
        forward = "fn second(xs:[u32])->u32{return xs[1]} fn f(xs:[u32])->u32{return second(xs)+len(xs)}"
        self.assertEqual(self.call(forward, args=[1024, 3], memory={"offset": 1024, "u32": [4, 9, 6]}), 9 + 3)
        # A buffer larger than one page grows the exported memory.
        big = list(range(20000))
        self.assertEqual(self.call(sum_src, export="sum", args=[1024, len(big)], memory={"offset": 1024, "u32": big}), sum(big) & 0xFFFFFFFF)
        # Little-endian storage is observable through u32 loads.
        self.assertEqual(self.call(get0, args=[1024, 1], memory={"offset": 1024, "u32": [0x01020304]}), 0x01020304)

    def test_buffer_out_of_range_traps(self):
        get0 = "fn f(xs:[u32])->u32{return xs[0]}"
        sum_src = "fn sum(xs:[u32])->u32{let acc:u32=0 for i in 0..len(xs) {acc=acc+xs[i]} return acc}"
        last = "fn f(xs:[u32])->u32{return xs[1]}"
        # index == len is out of range even though memory exists at that address.
        with self.assertRaises(WasmTrap):
            self.call(get0, args=[1024, 0], memory={"offset": 1024, "u32": [1, 2, 3]})
        with self.assertRaises(WasmTrap):
            self.call(last, args=[1024, 1], memory={"offset": 1024, "u32": [1, 2, 3]})
        bad = "fn f(xs:[u32])->u32{return xs[len(xs)]}"
        with self.assertRaises(WasmTrap):
            self.call(bad, args=[1024, 2], memory={"offset": 1024, "u32": [1, 2, 3]})
        huge = "fn f(xs:[u32])->u32{return xs[4294967295]}"
        with self.assertRaises(WasmTrap):
            self.call(huge, args=[1024, 1], memory={"offset": 1024, "u32": [1]})
        # A huge count is a u32 length: index 0 is in range when len is 0xFFFFFFFF.
        self.assertEqual(self.call(get0, args=[1024, 0xFFFFFFFF], memory={"offset": 1024, "u32": [1]}), 1)
        # A pointer outside allocated memory traps on the load.
        with self.assertRaises(WasmTrap):
            self.call(get0, args=[0xFFFFFFFC, 1], memory={"offset": 1024, "u32": [1]})
        with self.assertRaises(WasmTrap):
            self.call(get0, args=[65534, 1], memory={"offset": 0, "u32": [1]})
        # The last fully in-range element at the end of a page is readable.
        self.assertEqual(self.call(get0, args=[65532, 1], memory={"offset": 65532, "u32": [0xDEADBEEF]}), 0xDEADBEEF)
        # The same trap is observable by a later call after a successful one.
        wasm = self.compile_ok(get0)
        self.assertEqual(run_calls(wasm, [{"export": "f", "args": [1024, 1]}], memory={"offset": 1024, "u32": [1, 2]})[0], 1)
        with self.assertRaises(WasmTrap):
            run_calls(wasm, [{"export": "f", "args": [1024, 0]}], memory={"offset": 1024, "u32": [1, 2]})


class TestRulesAndReferenceEvaluation(SeedTest):
    def setUp(self):
        self.base = DEFAULT_RULES.read_text(encoding="utf-8")
        self.flipped = (LANGUAGE_DIR / "v1_precedence_flipped.fool").read_text(encoding="utf-8")

    def test_default_rules_equal_handwritten_contract_example(self):
        self.assertEqual(load_rules(), {"ops": [[43, 10, 0, 1], [42, 20, 0, 2]], "types": [[1, 1, 1, 1], [2, 1, 1, 1]]})
        self.assertEqual(load_rules(None), load_rules())
        self.assertEqual(load_rules(str(DEFAULT_RULES)), load_rules())
        self.assertEqual(load_rules(DEFAULT_RULES), load_rules())
        self.assertEqual(load_rules(self.base), load_rules())
        # Fresh lists on every call: mutating a result cannot poison the cache.
        r = load_rules()
        r["ops"][0][1] = 999
        r["ops"].append([1, 1, 1, 1])
        self.assertEqual(load_rules()["ops"], [[43, 10, 0, 1], [42, 20, 0, 2]])

    def test_rules_source_is_v0_and_contains_the_spec_mul32(self):
        self.assertIn(MUL32_SOURCE, self.base)
        wasm = self.compile_ok(self.base)
        # The functions other teams may call are all exported by name.
        self.assertEqual(run_calls(wasm, [{"export": "op_rows", "args": []}, {"export": "type_rows", "args": []}]), [2, 2])
        self.assertEqual(run_calls(wasm, [{"export": "meaning_of", "args": [ord(c)]} for c in "+*/-"]), [1, 2, 0, 0])
        self.assertEqual(
            run_calls(wasm, [{"export": "type_of", "args": [m, l, r]} for m, l, r in ((1, 1, 1), (2, 1, 1), (1, 2, 1), (2, 1, 2), (3, 1, 1), (1, 0, 1))]),
            [1, 1, 0, 0, 0, 0],
        )
        self.assertEqual(
            run_calls(wasm, [{"export": "op_at", "args": [r, c]} for r in range(2) for c in range(4)]),
            [43, 10, 0, 1, 42, 20, 0, 2],
        )
        self.assertEqual(
            run_calls(wasm, [{"export": "type_at", "args": [r, c]} for r in range(2) for c in range(4)]),
            [1, 1, 1, 1, 2, 1, 1, 1],
        )

    def test_actual_mul32_from_rules_source_executes(self):
        wasm = self.compile_ok(self.base)
        cases = [(0, 0), (0, 0xFFFFFFFF), (1, 1), (3, 5), (7, 9), (0xFFFFFFFF, 0xFFFFFFFF), (0xFFFFFFFF, 1), (0x80000000, 2), (2, 0x80000000), (0x12345678, 0x9ABCDEF0), (0xDEADBEEF, 0xCAFEBABE)]
        calls = [{"export": "mul32", "args": [a, b]} for a, b in cases]
        self.assertEqual(run_calls(wasm, calls), [ref_mul32(a, b) for a, b in cases])
        rng = random.Random(20261223)
        pairs = [(rng.getrandbits(32), rng.getrandbits(32)) for _ in range(200)]
        results = run_calls(wasm, [{"export": "mul32", "args": [a, b]} for a, b in pairs])
        self.assertEqual(results, [ref_mul32(a, b) for a, b in pairs])

    def test_evaluate_through_rules_wasm(self):
        for x, want in ((0, 1), (1, 3), (2, 5), (3, 7), (10, 21), (2147483648, 1), (0xFFFFFFFF, 0xFFFFFFFF), (0x7FFFFFFF, 0xFFFFFFFF)):
            with self.subTest(x=x):
                self.assertEqual(evaluate(DEFAULT_IR, x), want)
                self.assertEqual(evaluate(DEFAULT_IR, x, self.base), want)
                self.assertEqual(evaluate(DEFAULT_IR, x, DEFAULT_RULES), want)
        # evaluate accepts a one-element function list as well as the function dict.
        self.assertEqual(evaluate([DEFAULT_IR], 3), 7)
        self.assertEqual(evaluate(DEFAULT_IR, 3, str(DEFAULT_RULES)), 7)

    def test_evaluate_wraps_mod_2_32(self):
        ir = {"name": "g", "param": "x", "body": [1, 1, ["arg", 1, 0], ["lit", 1, 4294967295]]}
        self.assertEqual(evaluate(ir, 0), 0xFFFFFFFF)
        self.assertEqual(evaluate(ir, 1), 0)
        self.assertEqual(evaluate(ir, 0xFFFFFFFF), 0xFFFFFFFE)
        ir2 = {"name": "h", "param": "x", "body": [2, 1, ["arg", 1, 0], ["lit", 1, 4294967295]]}
        self.assertEqual(evaluate(ir2, 3), (3 * 0xFFFFFFFF) & 0xFFFFFFFF)

    def test_flipped_precedence_changes_tree_and_evaluation(self):
        default_rules = load_rules()
        flipped_rules = load_rules(LANGUAGE_DIR / "v1_precedence_flipped.fool")
        self.assertEqual(flipped_rules["ops"], [[43, 20, 0, 1], [42, 10, 0, 2]])
        self.assertEqual(flipped_rules["types"], default_rules["types"])
        tree_default = build_tree("1+x*2", default_rules)
        self.assertEqual(tree_default, DEFAULT_IR["body"])
        self.assertEqual(tree_default[0], 1)  # Add is the root: Add(1, Mul(x, 2))
        self.assertEqual(tree_default[3][0], 2)
        tree_flipped = build_tree("1+x*2", flipped_rules)
        self.assertEqual(tree_flipped, FLIPPED_IR["body"])
        self.assertEqual(tree_flipped[0], 2)  # Mul is the root: Mul(Add(1, x), 2)
        self.assertEqual(tree_flipped[2][0], 1)
        self.assertNotEqual(tree_default, tree_flipped)
        # The same evaluator/rules Wasm evaluates each tree with its own meaning.
        def fn_ir(tree):
            return {"name": "f", "param": "x", "body": tree}
        self.assertEqual(evaluate(fn_ir(tree_default), 3), 7)
        self.assertEqual(evaluate(fn_ir(tree_default), 2147483648), 1)
        self.assertEqual(evaluate(fn_ir(tree_flipped), 3, LANGUAGE_DIR / "v1_precedence_flipped.fool"), 8)
        self.assertEqual(evaluate(fn_ir(tree_flipped), 2147483648, LANGUAGE_DIR / "v1_precedence_flipped.fool"), ((1 + 2147483648) * 2) & 0xFFFFFFFF)
        # Restoring the default rules restores the original tree and values.
        restored = load_rules()
        self.assertEqual(restored, default_rules)
        self.assertEqual(build_tree("1+x*2", restored), tree_default)
        self.assertEqual(evaluate(fn_ir(build_tree("1+x*2", restored)), 3), 7)
        self.assertEqual(evaluate(fn_ir(build_tree("1+x*2", restored)), 2147483648), 1)

    def test_parentheses_in_v1_expression_override_default_precedence(self):
        # This is the v1 side using the default rules, not C0 accepting '*'.
        tree = build_tree("(1+x)*2", load_rules())
        self.assertEqual(tree, FLIPPED_IR["body"])
        self.assertEqual(evaluate({"name": "f", "param": "x", "body": tree}, 3), 8)

    def test_same_c0_binary_and_same_rules_file_restored(self):
        exe_hash_before = hashlib.sha256(C0_EXECUTABLE.read_bytes()).hexdigest()
        rules_hash_before = hashlib.sha256(DEFAULT_RULES.read_bytes()).hexdigest()
        load_rules()
        load_rules(LANGUAGE_DIR / "v1_precedence_flipped.fool")
        load_rules()
        self.assertEqual(hashlib.sha256(C0_EXECUTABLE.read_bytes()).hexdigest(), exe_hash_before)
        self.assertEqual(hashlib.sha256(DEFAULT_RULES.read_bytes()).hexdigest(), rules_hash_before)
        # Both sources compile with the same executable, and only precedence differs.
        w1 = compile_v0(self.base)
        w2 = compile_v0(self.flipped)
        self.assertTrue(w1.startswith(b"\x00asm"))
        self.assertTrue(w2.startswith(b"\x00asm"))
        self.assertNotEqual(w1, w2)

    def test_mutations_in_v0_rules_are_reflected_without_host_tables(self):
        # 1. Operator table mutation: precedence of '+' changes.
        mut = self.base.replace("if row == 0 { return 10 }", "if row == 0 { return 30 }", 1)
        self.assertNotEqual(mut, self.base)
        self.assertEqual(load_rules(mut)["ops"], [[43, 30, 0, 1], [42, 20, 0, 2]])
        # 2. Symbol mutation: swap which ASCII byte maps to which meaning.
        mut2 = self.base.replace("if row == 0 { return 43 } // '+'", "if row == 0 { return 45 } // '-'")
        self.assertNotEqual(mut2, self.base)
        self.assertEqual(load_rules(mut2)["ops"], [[45, 10, 0, 1], [42, 20, 0, 2]])
        # 3. Type table mutation: Add's result type becomes bool (2).
        old_type = "  if col == 3 {\n    if row == 0 { return 1 }\n    if row == 1 { return 1 }\n  }"
        new_type = "  if col == 3 {\n    if row == 0 { return 2 }\n    if row == 1 { return 1 }\n  }"
        self.assertIn(old_type, self.base)
        mut3 = self.base.replace(old_type, new_type)
        self.assertEqual(load_rules(mut3)["types"], [[1, 1, 1, 2], [2, 1, 1, 1]])
        # 4. Reference-evaluation mutation: Add returns a+b+1. evaluate must change.
        mut4 = self.base.replace("return a + b\n", "return (a + b) + 1\n")
        self.assertNotEqual(mut4, self.base)
        self.assertEqual(evaluate(DEFAULT_IR, 3), 7)
        self.assertEqual(evaluate(DEFAULT_IR, 3, mut4), 8)
        self.assertEqual(evaluate(DEFAULT_IR, 3), 7)
        # 5. Reference-evaluation mutation: Mul meaning returns a+b instead of mul32.
        mut5 = self.base.replace("return mul32(a, b)", "return a + b")
        self.assertNotEqual(mut5, self.base)
        self.assertEqual(evaluate(DEFAULT_IR, 3, mut5), 1 + (3 + 2))
        self.assertEqual(evaluate(DEFAULT_IR, 3), 7)

    def test_duplicate_operator_symbols_rejected(self):
        dup = self.base.replace("if row == 1 { return 42 } // '*'", "if row == 1 { return 43 } // '*'")
        self.assertNotEqual(dup, self.base)
        with self.assertRaises(ValueError) as ctx:
            load_rules(dup)
        msg = str(ctx.exception)
        self.assertIn("duplicate operator symbol", msg)
        self.assertIn("ASCII 43", msg)
        self.assertIn("rows 0 and 1", msg)
        # evaluate must reject the same invalid rules source as well.
        with self.assertRaises(ValueError):
            evaluate(DEFAULT_IR, 3, dup)

    def test_new_syntax_self_use_in_v0_source_is_rejected(self):
        bad = self.base + "\nfn bad(a: u32, b: u32) -> u32 { return a * b }\n"
        with self.assertRaises(ValueError) as ctx:
            compile_v0(bad)
        msg = str(ctx.exception)
        self.assertTrue(msg.startswith("byte %d: " % pos_of(bad, "*", pos_of(bad, "fn bad"))))
        self.assertIn("operator '*'", msg)
        with self.assertRaises(ValueError):
            load_rules(bad)
        # Redefining a rules function is a duplicate definition.
        bad2 = self.base + "\nfn op_rows() -> u32 { return 9 }\n"
        with self.assertRaises(ValueError) as ctx2:
            compile_v0(bad2)
        self.assertIn("duplicate function definition 'op_rows'", str(ctx2.exception))

    def test_bad_rules_sources_and_bad_ir(self):
        with self.assertRaises(ValueError) as ctx:
            load_rules("fn not_rules() -> u32 { return 1 }")
        self.assertIn("op_rows", str(ctx.exception))
        with self.assertRaises(ValueError) as ctx2:
            load_rules("fn broken( -> u32 {")
        self.assertTrue(str(ctx2.exception).startswith("byte "))
        for bad_ir, x in (
            ({"body": [3, 1, ["lit", 1, 1], ["lit", 1, 2]]}, 3),
            ({"body": [1, 1, ["lit", 1, 1], ["lit", 1, 2]]}, -1),
            ({"body": [1, 1, ["lit", 1, 1], ["lit", 1, 2]]}, 0x100000000),
            ({"body": ["lit", 1, 4294967296]}, 3),
            ({"body": ["lit", 2, 1]}, 3),
            ({"body": ["arg", 1, 1]}, 3),
            ({"body": ["arg", 2, 0]}, 3),
            ({"body": [1, 1, ["lit", 1, 1]]}, 3),
            ({"body": [1, 1, ["lit", 1, 1], "x"]}, 3),
            ({"body": []}, 3),
            ({"name": "no_body"}, 3),
            ([], 3),
            ([DEFAULT_IR, DEFAULT_IR], 3),
        ):
            with self.subTest(ir=bad_ir, x=x):
                with self.assertRaises((ValueError, TypeError)):
                    evaluate(bad_ir, x)
        with self.assertRaises(TypeError):
            evaluate(DEFAULT_IR, "3")
        with self.assertRaises(TypeError):
            compile_v0(b"fn f() -> u32 { return 1 }")
        with self.assertRaises(TypeError):
            load_rules(123)


class TestLimitsFixtures(SeedTest):
    def test_minimal_missing_feature_examples_are_rejected_with_reasons(self):
        fixtures = {
            "left_recursion.fool": "recursive call",
            "mutual_recursion.fool": "recursive call",
            "local_array.fool": "local buffer variables are not supported",
            "dynamic_heap.fool": "local buffer variables are not supported",
            "multiplication_syntax.fool": "operator '*'",
            "subtraction_syntax.fool": "operator '-'",
            "modulo_syntax.fool": "operator '%'",
        }
        for name, reason in fixtures.items():
            path = LANGUAGE_DIR / "limits" / name
            with self.subTest(name=name):
                self.assertTrue(path.is_file(), "missing fixture %s" % path)
                with self.assertRaises(ValueError) as ctx:
                    compile_v0(path.read_text(encoding="utf-8"))
                self.assertIn(reason, str(ctx.exception))


def main() -> int:
    if not NODE or not WASM_VALIDATE:
        print("SKIP environment not ready: node=%r wasm-validate=%r" % (NODE, WASM_VALIDATE), file=sys.stderr)
        return 77
    if not C0_EXECUTABLE.is_file() and not shutil.which("moon"):
        print("SKIP environment not ready: MoonBit C0 executable and moon were not found", file=sys.stderr)
        return 77
    try:
        suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        return 0 if result.wasSuccessful() else 1
    finally:
        _TMP.cleanup()


if __name__ == "__main__":
    sys.exit(main())
