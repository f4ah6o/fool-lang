"""Independent QA for the Draft 10 compiler ABI (docs/DRAFT10-ABI.md).

This module is deliberately independent of the compiler's own tests:

* every unseen program is compiled through the new launcher
  (``bootstrap/host10.mjs``) via the thin Python binding ``bootstrap.abi``;
* every generated module is checked with WABT ``wasm-validate`` and executed
  by Node (``seed/wasm.py`` -> ``seed/runtime.mjs``); expected values come
  from the small Python reference below, never from the compiler under test;
* the same expectations are cross-checked against the legacy JS compiler
  (``bootstrap/host.mjs`` runD) in :class:`LegacyOracleControl`, which only
  validates the oracle and does not participate in the new path;
* negative controls show the new path is self-contained: no legacy compiler
  import, no Wasm imports, and a successful run from an empty directory that
  contains only host10.mjs, the compiler Wasm and one source;
* one compiler instance is reused for many sources, including failures and
  capacity overruns, and every answer is compared with a fresh instance;
* the rules experiment changes only the precedence rows of
  ``language/v1.fool`` (``language/v1_precedence_flipped.fool``), feeds that
  compiler / that S' through the new ABI, checks the generated program changes
  behaviour as intended, and checks the original rules restore it.

The new compiler is ``bootstrap.compiler()`` once it returns the Draft 10 S
(rules + lexer + parser + wasm + module + driver).  While that is not yet
available, running this file prints ``UNAVAILABLE`` and exits with code 77
(not a skip and not a pass).  ``--require`` turns the missing ABI into a
failure, ``--reference`` runs only the legacy oracle checks, and
``--compiler WASM`` uses a prebuilt compiler artifact (for example a Stage2
output) instead of building S with C0.

Run from the repository root:

    python3 bootstrap/tests/test_draft10_qa.py -v
    python3 bootstrap/tests/test_draft10_qa.py --reference
    python3 -m unittest discover -s bootstrap/tests -p 'test_draft10_qa.py' -v
"""
from __future__ import annotations

import base64
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bootstrap  # noqa: E402
from bootstrap import abi  # noqa: E402
from seed import api as seed_api  # noqa: E402
from seed import wasm as seed_wasm  # noqa: E402

MASK = 0xFFFFFFFF
U32_VALUES = (0, 1, 2, 3, 2147483647, 2147483648, 4294967294, 4294967295)
PROBE_SOURCE = "fn f(x: u32) -> u32 { return x + 1 }"
EMPTY_SOURCES = (b"", "")
FLIPPED_RULES = ROOT / "language" / "v1_precedence_flipped.fool"
ORIGINAL_RULES = ROOT / "language" / "v1.fool"


# ---------------------------------------------------------------------------
# Availability of the new compiler
# ---------------------------------------------------------------------------


class NewCompilerUnavailable(RuntimeError):
    """The built compiler does not expose the Draft 10 ABI yet (not executed)."""


class NewCompilerBroken(RuntimeError):
    """The Draft 10 compiler exists but failed to build or to compile a probe."""


_STATE: dict = {}


def _probe_abi(wasm: bytes) -> dict:
    return abi.compile(wasm, PROBE_SOURCE, timeout=600)


def new_compiler_wasm() -> bytes:
    """Return the Draft 10 compiler Wasm (``bootstrap.compiler()`` or override).

    Raises :class:`NewCompilerUnavailable` when the ABI is not there yet and
    :class:`NewCompilerBroken` when the new compiler exists but is broken.
    """
    if "wasm" in _STATE:
        return _STATE["wasm"]
    if "error" in _STATE:
        raise _STATE["error"]
    override = os.environ.get("FOOL_QA_COMPILER")
    try:
        if override:
            try:
                wasm = Path(override).read_bytes()
            except OSError as exc:
                raise NewCompilerBroken("cannot read FOOL_QA_COMPILER %r: %s" % (override, exc)) from exc
            source_kind = "FOOL_QA_COMPILER=%s" % override
        else:
            try:
                wasm = bootstrap.compiler()
            except Exception as exc:  # noqa: BLE001 - reported as a QA failure
                source = ""
                try:
                    source = bootstrap.compiler_source()
                except Exception:  # noqa: BLE001
                    pass
                if "driver" in source:
                    raise NewCompilerBroken("bootstrap.compiler() failed to build the Draft 10 S: %s: %s" % (type(exc).__name__, exc)) from exc
                raise NewCompilerUnavailable(
                    "bootstrap.compiler() does not build the Draft 10 S yet (driver.fool is not part of it): %s: %s" % (type(exc).__name__, exc)
                ) from exc
            source_kind = "bootstrap.compiler()"
    except NewCompilerBroken as exc:
        _STATE["error"] = exc
        raise
    except NewCompilerUnavailable as exc:
        _STATE["error"] = exc
        raise
    try:
        probe = _probe_abi(wasm)
    except abi.HostError as exc:
        error = NewCompilerUnavailable(
            "%s does not expose the Draft 10 ABI (compile/result_len/result_error/"
            "result_position/workspace_required/memory): %s" % (source_kind, exc)
        )
        _STATE["error"] = error
        raise error from exc
    if probe.get("status") != 0 or not probe.get("binary"):
        error = NewCompilerBroken(
            "%s exposes the ABI but rejected the probe %r: %s"
            % (source_kind, PROBE_SOURCE, _describe(probe))
        )
        _STATE["error"] = error
        raise error
    _STATE["wasm"] = wasm
    return wasm


def _describe(result: dict) -> str:
    return "status=%s error=%s (%s) position=%s message=%s" % (
        result.get("status"),
        result.get("error"),
        result.get("error_name"),
        result.get("position"),
        result.get("message"),
    )


def stage_chain() -> tuple[bytes, bytes, bytes]:
    """Return (Stage1, Stage2, Stage3) = (C0(S), Stage1(S), Stage2(S)) via the new ABI."""
    if "chain" in _STATE:
        return _STATE["chain"]
    stage1 = new_compiler_wasm()
    source = bootstrap.compiler_source()
    try:
        second = abi.compile(stage1, source, timeout=1800)
    except abi.HostError as exc:
        raise AssertionError("Stage1 trapped or violated the ABI while compiling S: %s" % exc) from exc
    if second.get("status") != 0 or not second.get("binary"):
        raise AssertionError("Stage2 = Stage1(S) was not produced: %s" % _describe(second))
    stage2 = second["binary"]
    validate_wasm(stage2, "Stage2")
    try:
        third = abi.compile(stage2, source, timeout=1800)
    except abi.HostError as exc:
        raise AssertionError("Stage2 trapped or violated the ABI while compiling S: %s" % exc) from exc
    if third.get("status") != 0 or not third.get("binary"):
        raise AssertionError("Stage3 = Stage2(S) was not produced: %s" % _describe(third))
    stage3 = third["binary"]
    validate_wasm(stage3, "Stage3")
    _STATE["chain"] = (stage1, stage2, stage3)
    return _STATE["chain"]


# ---------------------------------------------------------------------------
# Independent Python reference (u32 arithmetic, AST interpreter, Node runner)
# ---------------------------------------------------------------------------


def ref_add(a: int, b: int) -> int:
    return (a + b) & MASK


def ref_mul(a: int, b: int) -> int:
    return (a * b) & MASK


def ref_shl(a: int, n: int) -> int:
    return (a << (n & 31)) & MASK


def ref_shr(a: int, n: int) -> int:
    return a >> (n & 31)


def ref_and(a: int, b: int) -> int:
    return a & b


class _Env:
    def __init__(self, parent: "_Env | None" = None) -> None:
        self.parent = parent
        self.vars: dict[str, int] = {}

    def declare(self, name: str, value: int) -> None:
        self.vars[name] = value

    def lookup(self, name: str) -> int:
        env: "_Env | None" = self
        while env is not None:
            if name in env.vars:
                return env.vars[name]
            env = env.parent
        raise KeyError("undefined name in reference interpreter: %s" % name)

    def assign(self, name: str, value: int) -> None:
        env: "_Env | None" = self
        while env is not None:
            if name in env.vars:
                env.vars[name] = value
                return
            env = env.parent
        raise KeyError("assignment to undefined name in reference interpreter: %s" % name)


def _eval_u32(node: tuple, env: _Env) -> int:
    kind = node[0]
    if kind == "lit":
        return node[1] & MASK
    if kind == "x":
        return env.lookup("x")
    if kind == "var":
        return env.lookup(node[1])
    if kind == "bin":
        op = node[1]
        left = _eval_u32(node[2], env)
        right = _eval_u32(node[3], env)
        if op == "+":
            return ref_add(left, right)
        if op == "*":
            return ref_mul(left, right)
        if op == "<<":
            return ref_shl(left, right)
        if op == ">>":
            return ref_shr(left, right)
        if op == "&":
            return ref_and(left, right)
        raise AssertionError("unknown operator %r" % op)
    raise AssertionError("unknown expression node %r" % (node,))


def _eval_bool(node: tuple, env: _Env) -> bool:
    kind = node[0]
    if kind == "bool":
        return bool(node[1])
    if kind == "cmp":
        op = node[1]
        left = _eval_u32(node[2], env)
        right = _eval_u32(node[3], env)
        if op == "==":
            return left == right
        if op == "!=":
            return left != right
        if op == "<":
            return left < right
        if op == "<=":
            return left <= right
        if op == ">":
            return left > right
        if op == ">=":
            return left >= right
        raise AssertionError("unknown comparison %r" % op)
    if kind == "boolbin":
        left = _eval_bool(node[2], env)
        right = _eval_bool(node[3], env)
        return (left == right) if node[1] == "==" else (left != right)
    raise AssertionError("unknown boolean node %r" % (node,))


def _exec_block(stmts: list, env: _Env) -> None:
    for stmt in stmts:
        kind = stmt[0]
        if kind == "let":
            env.declare(stmt[1], _eval_u32(stmt[2], env))
        elif kind == "assign":
            env.assign(stmt[1], _eval_u32(stmt[2], env))
        elif kind == "if":
            branch = stmt[2] if _eval_bool(stmt[1], env) else stmt[3]
            _exec_block(branch, _Env(env))
        elif kind == "for":
            lower = _eval_u32(stmt[2], env)
            upper = _eval_u32(stmt[3], env)
            for value in range(lower, upper):
                child = _Env(env)
                child.declare(stmt[1], value)
                _exec_block(stmt[4], child)
        else:
            raise AssertionError("unknown statement %r" % (stmt,))


def _run_program(program: dict, x: int) -> int:
    env = _Env()
    env.declare("x", x & MASK)
    _exec_block(program["stmts"], env)
    return _eval_u32(program["return"], env)


# ---------------------------------------------------------------------------
# Random program generator (source text is fully parenthesised so that the
# oracle does not depend on the precedence table under test)
# ---------------------------------------------------------------------------


_BOUNDARY_LITERALS = (0, 1, 2, 3, 7, 8, 31, 32, 255, 65535, 2147483647, 2147483648, 4294967295)


class _Gen:
    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.counter = 0

    def fresh(self, prefix: str = "v") -> str:
        name = "%s%d" % (prefix, self.counter)
        self.counter += 1
        return name

    def literal(self) -> int:
        rng = self.rng
        if rng.random() < 0.6:
            return rng.choice(_BOUNDARY_LITERALS)
        return rng.getrandbits(32)

    def u32(self, readable: list[str], depth: int) -> tuple:
        rng = self.rng
        if depth <= 0 or rng.random() < 0.32:
            roll = rng.random()
            if readable and roll < 0.42:
                return ("var", rng.choice(readable))
            if roll < 0.68:
                return ("x",)
            return ("lit", self.literal())
        op = rng.choice(["+", "*", "<<", ">>", "&"])
        return ("bin", op, self.u32(readable, depth - 1), self.u32(readable, depth - 1))

    def boolean(self, readable: list[str], depth: int) -> tuple:
        rng = self.rng
        if depth <= 0:
            if rng.random() < 0.2:
                return ("bool", rng.choice([True, False]))
            return ("cmp", rng.choice(["==", "!=", "<", "<=", ">", ">="]), self.u32(readable, 1), self.u32(readable, 1))
        if rng.random() < 0.45:
            return ("boolbin", rng.choice(["==", "!="]), self.boolean(readable, depth - 1), self.boolean(readable, depth - 1))
        return ("cmp", rng.choice(["==", "!=", "<", "<=", ">", ">="]), self.u32(readable, 2), self.u32(readable, 2))

    def block(self, readable: list[str], assignable: list[str], depth: int, allow_for: bool) -> tuple[list, list[str], list[str]]:
        rng = self.rng
        stmts: list = []
        readable = list(readable)
        assignable = list(assignable)
        for _ in range(rng.randint(1, 3)):
            choices = ["let"]
            if assignable:
                choices += ["assign", "assign"]
            if depth > 0:
                choices += ["if"]
                if allow_for:
                    choices += ["for"]
            kind = rng.choice(choices)
            if kind == "let":
                name = self.fresh()
                stmts.append(("let", name, self.u32(readable, rng.randint(1, 3))))
                readable.append(name)
                assignable.append(name)
            elif kind == "assign":
                target = rng.choice(assignable)
                stmts.append(("assign", target, self.u32(readable, rng.randint(1, 3))))
            elif kind == "if":
                cond = self.boolean(readable, rng.randint(0, 2))
                then = self.block(readable, assignable, depth - 1, False)[0]
                els = self.block(readable, assignable, depth - 1, False)[0] if rng.random() < 0.7 else []
                stmts.append(("if", cond, then, els))
            else:
                var = self.fresh("i")
                lower = rng.choice([("lit", rng.randint(0, 3)), ("bin", "&", ("x",), ("lit", 3))])
                upper = rng.choice(
                    [
                        ("lit", rng.randint(0, 6)),
                        ("bin", "+", ("bin", "&", ("x",), ("lit", 3)), ("lit", rng.randint(0, 2))),
                    ]
                )
                body = self.block(readable + [var], assignable, depth - 1, False)[0]
                stmts.append(("for", var, lower, upper, body))
        return stmts, readable, assignable


def _source_expr(node: tuple) -> str:
    kind = node[0]
    if kind == "lit":
        return str(node[1])
    if kind == "x":
        return "x"
    if kind == "var":
        return node[1]
    if kind == "bin":
        return "(%s %s %s)" % (_source_expr(node[2]), node[1], _source_expr(node[3]))
    if kind == "cmp":
        return "(%s %s %s)" % (_source_expr(node[2]), node[1], _source_expr(node[3]))
    if kind == "bool":
        return "true" if node[1] else "false"
    if kind == "boolbin":
        return "(%s %s %s)" % (_source_expr(node[2]), node[1], _source_expr(node[3]))
    raise AssertionError("unknown expression node %r" % (node,))


def _source_block(stmts: list) -> str:
    parts = []
    for stmt in stmts:
        kind = stmt[0]
        if kind == "let":
            parts.append("let %s: u32 = %s " % (stmt[1], _source_expr(stmt[2])))
        elif kind == "assign":
            parts.append("%s = %s " % (stmt[1], _source_expr(stmt[2])))
        elif kind == "if":
            text = "if %s { %s}" % (_source_expr(stmt[1]), _source_block(stmt[2]))
            if stmt[3]:
                text += " else { %s}" % _source_block(stmt[3])
            parts.append(text + " ")
        elif kind == "for":
            parts.append(
                "for %s in %s..%s { %s} "
                % (stmt[1], _source_expr(stmt[2]), _source_expr(stmt[3]), _source_block(stmt[4]))
            )
        else:
            raise AssertionError("unknown statement %r" % (stmt,))
    return "".join(parts)


# ---------------------------------------------------------------------------
# Case tables
# ---------------------------------------------------------------------------


def fcase(name: str, source: str, xs: list, expected: list, memory: dict | None = None) -> dict:
    """A case whose entry point is ``f`` (each x is one argument or an arg list)."""
    calls = []
    for x in xs:
        args = list(x) if isinstance(x, (list, tuple)) else [x]
        calls.append(("f", args))
    return {"name": name, "source": source, "calls": calls, "expected": list(expected), "memory": memory}


def mcase(name: str, source: str, calls: list, expected: list, memory: dict | None = None) -> dict:
    return {
        "name": name,
        "source": source,
        "calls": [(export, list(args)) for export, args in calls],
        "expected": list(expected),
        "memory": memory,
    }


def ecase(name: str, source: str, code: int, marker: str | None = None, *, last: bool = False, position: int | None = None) -> dict:
    if position is None:
        if marker is None:
            raise ValueError("ecase %s needs a marker or an explicit position" % name)
        position = source.rindex(marker) if last else source.index(marker)
    return {"name": name, "source": source, "error": code, "position": position}


def _chain_source(count: int) -> str:
    functions = [
        "fn f%d(x: u32) -> u32 { return f%d(x) + 1 }" % (i, i + 1) for i in range(count - 1)
    ]
    functions.append("fn f%d(x: u32) -> u32 { return x + %d }" % (count - 1, count - 1))
    return "\n".join(functions)


_FIXED_POSITIVE = [
    # --- arithmetic and precedence -----------------------------------------
    fcase(
        "add_wraps",
        "fn f(x: u32) -> u32 { return x + 4294967295 }",
        [0, 1, 2, 4294967295],
        [4294967295, 0, 1, 4294967294],
    ),
    fcase(
        "mul_wraps",
        "fn f(x: u32) -> u32 { return x * x }",
        [0, 1, 2, 3, 65535, 65536, 4294967295],
        [0, 1, 4, 9, 4294836225, 0, 1],
    ),
    fcase(
        "precedence_mul_binds_tighter_than_add",
        "fn f(x: u32) -> u32 { return 1 + x * 2 }",
        [0, 1, 3, 10, 4294967295],
        [1, 3, 7, 21, 4294967295],
    ),
    fcase(
        "parentheses_override_precedence",
        "fn f(x: u32) -> u32 { return (1 + x) * 2 }",
        [0, 1, 3, 10, 4294967295],
        [2, 4, 8, 22, 0],
    ),
    fcase(
        "shift_then_logical_shift",
        "fn f(x: u32) -> u32 { return (x << 3) >> 1 }",
        [0, 1, 3, 2147483648, 4294967295],
        [0, 4, 12, 0, 2147483644],
    ),
    fcase(
        "right_shift_is_logical",
        "fn f(x: u32) -> u32 { return x >> 31 }",
        [0, 1, 2147483647, 2147483648, 4294967295],
        [0, 0, 0, 1, 1],
    ),
    fcase(
        "shift_count_uses_low_five_bits",
        "fn f(x: u32) -> u32 { return 1 << x }",
        [0, 1, 31, 32, 33, 255, 4294967295],
        [1, 2, 2147483648, 1, 2, 2147483648, 2147483648],
    ),
    fcase(
        "bit_and",
        "fn f(x: u32) -> u32 { return x & 255 }",
        [0, 1, 255, 256, 4294967295],
        [0, 1, 255, 0, 255],
    ),
    fcase(
        "mixed_precedence",
        "fn f(x: u32) -> u32 { return x << 1 + 1 & 255 }",
        [0, 1, 3, 255, 4294967295],
        [0, 4, 12, 252, 252],
    ),
    fcase(
        "mixed_precedence_with_parentheses",
        "fn f(x: u32) -> u32 { return (x << 1) + (1 & 3) }",
        [0, 1, 3, 4294967295],
        [1, 3, 7, 4294967295],
    ),
    # --- comparisons and booleans ------------------------------------------
    mcase(
        "comparison_gt_is_unsigned",
        "fn f(x: u32) -> bool { return x > 2147483647 }",
        [("f", [x]) for x in U32_VALUES],
        [0, 0, 0, 0, 0, 1, 1, 1],
    ),
    mcase(
        "comparison_lt_is_unsigned",
        "fn f(x: u32) -> bool { return x < 2147483648 }",
        [("f", [x]) for x in U32_VALUES],
        [1, 1, 1, 1, 1, 0, 0, 0],
    ),
    mcase(
        "comparison_ne",
        "fn f(x: u32) -> bool { return x != 4294967295 }",
        [("f", [x]) for x in U32_VALUES],
        [1, 1, 1, 1, 1, 1, 1, 0],
    ),
    mcase(
        "comparison_ge",
        "fn f(x: u32) -> bool { return x >= 2 }",
        [("f", [x]) for x in U32_VALUES],
        [0, 0, 1, 1, 1, 1, 1, 1],
    ),
    mcase(
        "bool_equality",
        "fn f(a: bool, b: bool) -> bool { return a == b }",
        [("f", [1, 1]), ("f", [1, 0]), ("f", [0, 1]), ("f", [0, 0])],
        [1, 0, 0, 1],
    ),
    mcase(
        "bool_inequality",
        "fn f(a: bool, b: bool) -> bool { return a != b }",
        [("f", [1, 1]), ("f", [1, 0]), ("f", [0, 1]), ("f", [0, 0])],
        [0, 1, 1, 0],
    ),
    mcase(
        "bool_comparison_through_parentheses",
        "fn f(x: u32) -> bool { return (x < 3) == (x < 4) }",
        [("f", [x]) for x in (0, 2, 3, 4, 4294967295)],
        [int((x < 3) == (x < 4)) for x in (0, 2, 3, 4, 4294967295)],
    ),
    # --- branches and locals ------------------------------------------------
    fcase(
        "if_else_if_chain",
        "fn f(x: u32) -> u32 { if x < 3 { return 10 } else if x < 10 { return 20 } else { return 30 } }",
        [0, 2, 3, 9, 10, 4294967295],
        [10, 10, 20, 20, 30, 30],
    ),
    fcase(
        "nested_if_early_return",
        "fn f(x: u32) -> u32 { if x > 0 { if x > 5 { return 2 } return 1 } return 0 }",
        [0, 1, 5, 6, 4294967295],
        [0, 1, 1, 2, 2],
    ),
    fcase(
        "early_return_keeps_local_update",
        "fn f(x: u32) -> u32 { let y: u32 = x if x == 0 { return 9 } y = y + 1 return y }",
        [0, 1, 4294967295],
        [9, 2, 0],
    ),
    fcase(
        "bool_local_updated_in_branch",
        "fn f(x: u32) -> bool { let b: bool = x == 0 if x > 5 { b = x < 10 } return b }",
        [0, 1, 5, 6, 9, 10, 4294967295],
        [1, 0, 0, 1, 1, 0, 0],
    ),
    fcase(
        "inner_shadow_does_not_modify_outer",
        "fn f(x: u32) -> u32 { let y: u32 = 1 if x == 0 { let y: u32 = 5 y = y + 1 } return y }",
        [0, 1],
        [1, 1],
    ),
    fcase(
        "let_may_shadow_parameter_and_is_mutable",
        "fn f(x: u32) -> u32 { let x: u32 = x + 1 x = x + 10 return x }",
        [0, 1, 4294967295],
        [11, 12, 10],
    ),
    fcase(
        "sibling_branches_keep_distinct_bindings",
        "fn f(x: u32) -> u32 { let y: u32 = 1 if x == 0 { let y: u32 = 2 } else if x == 1 { let y: u32 = 3 } else { let y: u32 = 4 } return y }",
        [0, 1, 2],
        [1, 1, 1],
    ),
    # --- bounded loops ------------------------------------------------------
    fcase(
        "for_sum",
        "fn f(x: u32) -> u32 { let s: u32 = 0 for i in 0..x { s = s + i } return s }",
        [0, 1, 2, 5, 100, 1000],
        [(x * (x - 1) // 2) & MASK for x in (0, 1, 2, 5, 100, 1000)],
    ),
    fcase(
        "for_zero_iterations_when_lower_bound_not_below_upper",
        "fn f(x: u32) -> u32 { let s: u32 = 0 for i in 2..(x & 3) { s = s + i } return s }",
        [0, 1, 2, 3, 7, 4294967295],
        [0, 0, 0, 2, 2, 2],
    ),
    fcase(
        "for_upper_bound_evaluated_once",
        "fn f(x: u32) -> u32 { let b: u32 = x let s: u32 = 0 for i in 0..b { b = 0 s = s + 1 } return s }",
        [0, 1, 5, 40],
        [0, 1, 5, 40],
    ),
    mcase(
        "nested_for_accumulates_products",
        "fn f() -> u32 { let s: u32 = 0 for i in 0..3 { for j in 0..4 { s = s + (i * j) } } return s }",
        [("f", [])],
        [18],
    ),
    mcase(
        "early_return_leaves_for",
        "fn f(x: u32) -> u32 { for i in 0..x { if i == 3 { return i * 7 } } return 99 }",
        [("f", [x]) for x in (0, 1, 3, 4, 10, 4294967295)],
        [99, 99, 99, 21, 21, 21],
    ),
    fcase(
        "for_with_shift_and_mask_body",
        "fn f(x: u32) -> u32 { let s: u32 = 0 for i in 0..((x & 7) + 1) { s = s + ((i << 2) & 255) } return s }",
        [0, 1, 7, 8, 255, 4294967295],
        [sum((i << 2) & 255 for i in range((x & 7) + 1)) & MASK for x in (0, 1, 7, 8, 255, 4294967295)],
    ),
    # --- read-only [u32] buffers -------------------------------------------
    mcase(
        "buffer_index",
        "fn f(t: [u32], x: u32) -> u32 { return t[x] }",
        [("f", [64, 3, 0]), ("f", [64, 3, 1]), ("f", [64, 3, 2])],
        [10, 20, 30],
        memory={"offset": 64, "u32": [10, 20, 30]},
    ),
    mcase(
        "buffer_index_high_bit_values",
        "fn f(t: [u32], x: u32) -> u32 { return t[x] }",
        [("f", [128, 2, 0]), ("f", [128, 2, 1])],
        [4294967295, 2147483648],
        memory={"offset": 128, "u32": [4294967295, 2147483648]},
    ),
    mcase(
        "buffer_len",
        "fn f(t: [u32]) -> u32 { return len(t) }",
        [("f", [64, 0]), ("f", [64, 7]), ("f", [0, 0])],
        [0, 7, 0],
    ),
    mcase(
        "buffer_sum_with_len",
        "fn f(t: [u32]) -> u32 { let s: u32 = 0 for i in 0..len(t) { s = s + t[i] } return s }",
        [("f", [64, 4]), ("f", [64, 0]), ("f", [64, 1])],
        [5, 0, 1],
        memory={"offset": 64, "u32": [1, 2, 3, 4294967295]},
    ),
    mcase(
        "buffer_linear_search",
        "fn f(t: [u32], x: u32) -> u32 { for i in 0..len(t) { if t[i] == x { return i } } return 4294967295 }",
        [("f", [64, 4, 5]), ("f", [64, 4, 9]), ("f", [64, 4, 11]), ("f", [64, 4, 4]), ("f", [64, 0, 5])],
        [0, 2, 3, 4294967295, 4294967295],
        memory={"offset": 64, "u32": [5, 7, 9, 11]},
    ),
    mcase(
        "buffer_values_drive_branch",
        "fn f(t: [u32], x: u32) -> u32 { if t[x & 1] > 10 { return t[0] } return t[1] }",
        [("f", [64, 2, 0]), ("f", [64, 2, 1]), ("f", [64, 2, 2]), ("f", [64, 2, 3])],
        [20, 5, 20, 5],
        memory={"offset": 64, "u32": [5, 20]},
    ),
    # --- multiple declarations, forward references and calls ----------------
    mcase(
        "forward_reference",
        "fn main(x: u32) -> u32 { return twice(x) + 1 }\nfn twice(y: u32) -> u32 { return y + y }",
        [("main", [0]), ("main", [5]), ("main", [4294967295]), ("twice", [7])],
        [1, 11, 4294967295, 14],
    ),
    mcase(
        "forward_chain",
        "fn top(x: u32) -> u32 { return mid(x) + 1 }\nfn mid(x: u32) -> u32 { return leaf(x) * 2 }\nfn leaf(x: u32) -> u32 { return x + 3 }",
        [("top", [0]), ("top", [4]), ("top", [4294967295]), ("mid", [4]), ("leaf", [4])],
        [7, 15, 5, 14, 7],
    ),
    mcase(
        "bool_returning_callee",
        "fn is_small(x: u32) -> bool { return x < 3 }\nfn eq(a: bool, b: bool) -> bool { return a == b }\n"
        "fn main(x: u32) -> u32 { if is_small(x) { return 1 } else { return 2 } }\n"
        "fn same(x: u32) -> bool { return eq(x < 3, true) }",
        [("main", [2]), ("main", [3]), ("same", [2]), ("same", [3])],
        [1, 2, 1, 0],
    ),
    mcase(
        "multi_argument_call",
        "fn combine(a: u32, b: u32, c: bool) -> u32 { if c { return a + b } return a * b }\n"
        "fn main(x: u32) -> u32 { return combine(x, 3, x < 4) }",
        [("main", [0]), ("main", [2]), ("main", [4]), ("main", [4294967295])],
        [3, 5, 12, 4294967293],
    ),
    mcase(
        "zero_argument_callee",
        "fn one() -> u32 { return 1 }\nfn main(x: u32) -> u32 { return x + one() }",
        [("main", [0]), ("main", [41])],
        [1, 42],
    ),
    mcase(
        "many_forward_functions",
        _chain_source(40),
        [("f0", [0]), ("f0", [4294967295]), ("f39", [1]), ("f20", [0])],
        [78, 77, 40, 58],
    ),
]


def _random_expression_cases(rng: random.Random) -> list[dict]:
    cases = []
    xs = [0, 1, 2, 3, 7, 31, 32, 255, 2147483648, 4294967295]
    for index in range(24):
        gen = _Gen(rng)
        expr = gen.u32([], 3)
        expected = []
        for x in xs:
            env = _Env()
            env.declare("x", x)
            expected.append(_eval_u32(expr, env))
        cases.append(
            fcase(
                "random_u32_%02d" % index,
                "fn f(x: u32) -> u32 { return %s }" % _source_expr(expr),
                xs,
                expected,
            )
        )
    pairs = [(0, 0), (1, 1), (0, 1), (3, 2), (7, 7), (4294967295, 1), (2147483648, 2147483647), (255, 256)]
    for index in range(16):
        gen = _Gen(rng)
        expr = gen.boolean(["y"], 2)
        expected = []
        for x, y in pairs:
            env = _Env()
            env.declare("x", x)
            env.declare("y", y)
            expected.append(int(_eval_bool(expr, env)))
        cases.append(
            mcase(
                "random_bool_%02d" % index,
                "fn f(x: u32, y: u32) -> bool { return %s }" % _source_expr(expr),
                [("f", [x, y]) for x, y in pairs],
                expected,
            )
        )
    return cases


def _random_program_cases(rng: random.Random) -> list[dict]:
    cases = []
    xs = [0, 1, 2, 3, 5, 7, 8, 255, 2147483648, 4294967295]
    for index in range(14):
        gen = _Gen(rng)
        stmts, readable, _assignable = gen.block([], [], 2, True)
        final = gen.u32(readable, 3)
        program = {"stmts": stmts, "return": final}
        source = "fn f(x: u32) -> u32 { %sreturn %s }" % (_source_block(stmts), _source_expr(final))
        cases.append(
            fcase(
                "random_program_%02d" % index,
                source,
                xs,
                [_run_program(program, x) for x in xs],
            )
        )
    return cases


# Fixed + deterministic random programs.  None of them appears in the
# repository's own tests or in S; they are generated here for this QA file.
POSITIVE_CASES = (
    _FIXED_POSITIVE
    + _random_expression_cases(random.Random(20261223))
    + _random_program_cases(random.Random(20261224))
)

TRAP_CASES = [
    {
        "name": "buffer_index_at_length",
        "source": "fn f(t: [u32], x: u32) -> u32 { return t[x] }",
        "call": ("f", [64, 2, 2]),
        "memory": {"offset": 64, "u32": [10, 20]},
    },
    {
        "name": "buffer_index_past_length",
        "source": "fn f(t: [u32], x: u32) -> u32 { return t[x] }",
        "call": ("f", [64, 2, 4294967295]),
        "memory": {"offset": 64, "u32": [10, 20]},
    },
    {
        "name": "buffer_index_on_empty_buffer",
        "source": "fn f(t: [u32]) -> u32 { return t[0] }",
        "call": ("f", [64, 0]),
        "memory": {"offset": 64, "u32": [10, 20]},
    },
    {
        "name": "buffer_read_inside_loop_at_length",
        "source": "fn f(t: [u32]) -> u32 { let s: u32 = 0 for i in 0..(len(t) + 1) { s = s + t[i] } return s }",
        "call": ("f", [64, 2]),
        "memory": {"offset": 64, "u32": [10, 20]},
    },
]


def _error_cases() -> list[dict]:
    cases: list[dict] = []

    # --- type mismatch (error 2) -------------------------------------------
    cases += [
        ecase("type_eq_result_returned_as_u32", "fn f(x: u32) -> u32 { return x == 1 }", 2, "x == 1"),
        ecase("type_u32_returned_as_bool", "fn f(x: u32) -> bool { return x }", 2, "x }"),
        ecase("type_bool_operand_of_mul", "fn f(x: u32) -> u32 { return true * 2 }", 2, "true"),
        ecase("type_non_bool_if_condition", "fn f(x: u32) -> u32 { if x { return 1 } return 0 }", 2, "x {"),
        ecase("type_bool_add_u32", "fn f(a: bool, b: u32) -> u32 { return a + b }", 2, "a + b"),
        ecase("type_let_initializer_mismatch", "fn f(x: u32) -> u32 { let y: u32 = true return y }", 2, "true"),
        ecase(
            "type_call_argument_mismatch",
            "fn takes(x: u32) -> u32 { return x }\nfn main() -> u32 { return takes(true) }",
            2,
            "true",
        ),
        ecase("type_ordering_on_bool", "fn f(x: u32) -> bool { return true < x }", 2, "true"),
        ecase("type_equality_between_bool_and_u32", "fn f(a: bool) -> u32 { if a == 1 { return 1 } return 0 }", 2, "=="),
        ecase(
            "type_bool_returned_in_u32_branch",
            "fn f(x: u32) -> u32 { if x == 0 { return true } return 0 }",
            2,
            "true }",
        ),
        ecase(
            "type_assignment_mismatch",
            "fn f(x: u32) -> u32 { let y: u32 = 1 y = true return y }",
            2,
            "true",
        ),
        ecase(
            "type_callee_used_as_condition",
            "fn num() -> u32 { return 1 }\nfn main() -> u32 { if num() { return 1 } return 0 }",
            2,
            "num()",
            last=True,
        ),
    ]

    # --- undefined names (error 3) -----------------------------------------
    cases += [
        ecase("undefined_read", "fn f(x: u32) -> u32 { return y + 1 }", 3, "y + 1"),
        ecase("undefined_callee", "fn f(x: u32) -> u32 { return missing(x) }", 3, "missing"),
        ecase("undefined_self_in_initializer", "fn f(x: u32) -> u32 { let y: u32 = y + 1 return y }", 3, "y + 1"),
        ecase("undefined_assignment_target", "fn f(x: u32) -> u32 { y = 1 return x }", 3, "y = 1"),
        ecase("undefined_in_condition", "fn f(x: u32) -> u32 { if y == 0 { return 1 } return 0 }", 3, "y == 0"),
        ecase("undefined_buffer_name", "fn f(x: u32) -> u32 { return t[0] }", 3, "t[0]"),
        ecase(
            "undefined_in_later_declaration",
            "fn a() -> u32 { return 1 }\nfn b(x: u32) -> u32 { return y + 1 }",
            3,
            "y + 1",
        ),
    ]

    # --- duplicates and reserved names (error 5) ----------------------------
    cases += [
        ecase("duplicate_function", "fn a() -> u32 { return 1 }\nfn a() -> u32 { return 2 }", 5, "a()", last=True),
        ecase("reserved_memory_function_name", "fn memory() -> u32 { return 1 }\nfn b() -> u32 { return 2 }", 5, "memory"),
        ecase("duplicate_parameter", "fn f(x: u32, x: u32) -> u32 { return x }", 5, "x: u32", last=True),
        ecase(
            "duplicate_local_in_same_block",
            "fn f(x: u32) -> u32 { let y: u32 = 1 let y: u32 = 2 return y }",
            5,
            "y: u32",
            last=True,
        ),
        ecase(
            "duplicate_parameter_in_later_declaration",
            "fn a() -> u32 { return 1 }\nfn b(x: u32, x: u32) -> u32 { return x }",
            5,
            "x: u32",
            last=True,
        ),
    ]

    # --- read-only assignment (error 7) -------------------------------------
    cases += [
        ecase("readonly_parameter_assignment", "fn f(x: u32) -> u32 { x = 1 return x }", 7, "x = 1"),
        ecase(
            "readonly_for_variable_assignment",
            "fn f(x: u32) -> u32 { let s: u32 = 0 for i in 0..x { i = 2 s = s + i } return s }",
            7,
            "i = 2",
        ),
        ecase("readonly_parameter_self_update", "fn f(x: u32) -> u32 { x = x + 1 return x }", 7, "x = x + 1"),
    ]

    # --- control flow (error 6) ---------------------------------------------
    missing_one = "fn f(x: u32) -> u32 { if x == 0 { return 1 } }"
    missing_two = "fn f(x: u32) -> u32 { if x == 0 { return 1 } else { } }"
    missing_empty = "fn f(x: u32) -> u32 { }"
    cases += [
        ecase("control_missing_return_one_sided_if", missing_one, 6, position=len(missing_one) - 1),
        ecase("control_missing_return_empty_else", missing_two, 6, position=len(missing_two) - 1),
        ecase("control_missing_return_empty_body", missing_empty, 6, position=len(missing_empty) - 1),
        ecase("control_unreachable_after_return", "fn f() -> u32 { return 1 return 2 }", 6, "return 2"),
        ecase(
            "control_unreachable_after_complete_if_else",
            "fn f(x: u32) -> u32 { if x == 0 { return 1 } else { return 2 } return 3 }",
            6,
            "return 3",
        ),
        ecase(
            "control_unreachable_inside_branch",
            "fn f(x: u32) -> u32 { if x == 0 { return 1 return 2 } return 0 }",
            6,
            "return 2",
        ),
        ecase("control_direct_recursion", "fn a(x: u32) -> u32 { return a(x) }", 6, "a(x) }"),
        ecase(
            "control_mutual_recursion",
            "fn a(x: u32) -> u32 { return b(x) }\nfn b(x: u32) -> u32 { return a(x) }",
            6,
            "b(x) }",
        ),
        ecase(
            "control_recursion_in_later_declaration",
            "fn a() -> u32 { return 1 }\nfn b(x: u32) -> u32 { return b(x) }",
            6,
            "b(x) }",
        ),
        ecase(
            "control_unreachable_in_later_declaration",
            "fn a() -> u32 { return 1 }\nfn b(x: u32) -> u32 { if x == 0 { return 1 } else { return 2 } return 3 }",
            6,
            "return 3",
        ),
        ecase(
            "control_missing_return_in_later_declaration",
            "fn a() -> u32 { return 1 }\nfn b(x: u32) -> u32 { if x == 0 { return 1 } }",
            6,
            position=len("fn a() -> u32 { return 1 }\nfn b(x: u32) -> u32 { if x == 0 { return 1 } }") - 1,
        ),
    ]

    # --- integer range (error 4) --------------------------------------------
    cases += [
        ecase("range_literal_above_u32_max", "fn f(x: u32) -> u32 { return 4294967296 }", 4, "4294967296"),
        ecase(
            "range_literal_in_let",
            "fn f(x: u32) -> u32 { let y: u32 = 99999999999999999999 return y }",
            4,
            "99999999999999999999",
        ),
        ecase("range_literal_in_expression", "fn f(x: u32) -> u32 { return x + 4294967296 }", 4, "4294967296"),
        ecase(
            "range_literal_in_later_declaration",
            "fn a() -> u32 { return 1 }\nfn b() -> u32 { return 4294967296 }",
            4,
            "4294967296",
        ),
    ]

    # --- syntax (error 1) ---------------------------------------------------
    cases += [
        ecase("syntax_while_is_not_in_the_subset", "fn f(x: u32) -> u32 { while x > 0 { return 1 } return 0 }", 1, "while"),
        ecase("syntax_minus_is_not_an_operator", "fn f(x: u32) -> u32 { return x - 1 }", 1, "-", last=True),
        ecase("syntax_return_without_expression", "fn f(x: u32) -> u32 { return }", 1, "}"),
        ecase("syntax_bare_exclamation", "fn f(x: u32) -> u32 { return x ! 1 }", 1, "!"),
        ecase("syntax_missing_operand", "fn f(x: u32) -> u32 { return 1 + }", 1, "}"),
        ecase("syntax_missing_condition_braces", "fn f(x: u32) -> u32 { if x == 0 return 1 } return 0 }", 1, "return 1"),
        ecase("syntax_else_without_if", "fn f(x: u32) -> u32 { else { return 1 } }", 1, "else"),
        ecase("syntax_unclosed_call", "fn f(x: u32) -> u32 { return x }\nfn main() -> u32 { return f(1 }", 1, "}", last=True),
    ]
    unclosed = "fn f(x: u32) -> u32 { return x"
    cases.append(ecase("syntax_unclosed_function_body", unclosed, 1, position=len(unclosed)))
    cases.append(ecase("syntax_empty_source", "", 1, position=0))

    # Byte offsets, not character offsets: a multi-byte comment precedes the
    # first error.  Position 42 is len("// あいう\nfn f(x: u32) -> u32 { return ".encode("utf-8")).
    utf8_source = "// あいう\nfn f(x: u32) -> u32 { return y }"
    utf8_prefix = "// あいう\nfn f(x: u32) -> u32 { return "
    cases.append(
        ecase(
            "position_is_a_utf8_byte_offset_after_a_multibyte_comment",
            utf8_source,
            3,
            position=len(utf8_prefix.encode("utf-8")),
        )
    )
    return cases


ERROR_CASES = _error_cases()


# --- precedence experiment (language/v1_precedence_flipped.fool) -----------
#
# Only the precedence rows of '+' and '*' are swapped: v1.fool has '+'=10,
# '*'=20; the flipped file has '+'=20, '*'=10.  All other rows and functions
# are equal.  With the original table `1 + x * 2` at x=3 is 7; with the flipped
# table it is (1 + x) * 2 = 8.  The same holds for the other two probes.
PRECEDENCE_PROBES = [
    {
        "source": "fn f(x: u32) -> u32 { return 1 + x * 2 }",
        "xs": [0, 1, 3, 10, 4294967295],
        "original": [1, 3, 7, 21, 4294967295],
        "flipped": [2, 4, 8, 22, 0],
    },
    {
        "source": "fn f(x: u32) -> u32 { return x + 2 * 3 }",
        "xs": [0, 1, 3, 10, 4294967295],
        "original": [6, 7, 9, 16, 5],
        "flipped": [6, 9, 15, 36, 3],
    },
    {
        "source": "fn f(x: u32) -> u32 { return 1 + 2 * 3 + x }",
        "xs": [0, 1, 3, 10, 4294967295],
        "original": [7, 8, 10, 17, 6],
        "flipped": [9, 12, 18, 39, 6],
    },
]
ORIGINAL_PROBE_VALUES = [probe["original"] for probe in PRECEDENCE_PROBES]
FLIPPED_PROBE_VALUES = [probe["flipped"] for probe in PRECEDENCE_PROBES]


def probe_values(compiler_wasm: bytes) -> list[list[int]]:
    """Compile the precedence probes with ``compiler_wasm`` and run them in Node."""
    results = abi.run(compiler_wasm, [probe["source"] for probe in PRECEDENCE_PROBES], timeout=1800)
    values = []
    for probe, result in zip(PRECEDENCE_PROBES, results):
        if result.get("status") != 0 or not result.get("binary"):
            raise AssertionError("rules probe %r was rejected: %s" % (probe["source"], _describe(result)))
        binary = result["binary"]
        validate_wasm(binary, "rules probe")
        calls = [("f", [x]) for x in probe["xs"]]
        values.append(execute(binary, calls))
    return values


# ---------------------------------------------------------------------------
# Wasm helpers
# ---------------------------------------------------------------------------


def validate_wasm(binary: bytes, label: str = "") -> None:
    """Run WABT wasm-validate on a generated module (a missing tool is a failure)."""
    try:
        proc = subprocess.run(["wasm-validate", "-"], input=binary, capture_output=True, check=False)
    except FileNotFoundError as exc:
        raise AssertionError("wasm-validate is required for the Draft 10 QA but was not found on PATH") from exc
    if proc.returncode != 0:
        raise AssertionError(
            "%s: wasm-validate rejected the generated module: %s"
            % (label or "generated module", proc.stderr.decode("utf-8", "replace")[:600])
        )


def execute(binary: bytes, calls: list, memory: dict | None = None) -> list[int]:
    """Execute exported functions of ``binary`` in Node and return u32 values."""
    return seed_wasm.run_calls(
        binary,
        [{"export": export, "args": list(args)} for export, args in calls],
        memory=memory,
    )


def wasm_module_info(wasm: bytes) -> dict:
    script = (
        "const fs=require('node:fs');"
        "const m=new WebAssembly.Module(fs.readFileSync(0));"
        "process.stdout.write(JSON.stringify({imports:WebAssembly.Module.imports(m),"
        "exports:WebAssembly.Module.exports(m)}));"
    )
    proc = subprocess.run(["node", "-e", script], input=wasm, capture_output=True, check=False)
    if proc.returncode != 0:
        raise AssertionError("could not inspect Wasm module: %s" % proc.stderr.decode("utf-8", "replace")[:500])
    return json.loads(proc.stdout)


# ---------------------------------------------------------------------------
# Legacy oracle (bootstrap/host.mjs runD) - validates the expectations only
# ---------------------------------------------------------------------------

_LEGACY: dict = {}


def legacy_compiler_wasm() -> bytes:
    """Build the pre-Draft-10 compiler S (without driver.fool) with C0."""
    if "wasm" not in _LEGACY:
        parts = [seed_api.rules_source(None)]
        for name in ("lexer", "parser", "wasm", "module"):
            parts.append((ROOT / "bootstrap" / (name + ".fool")).read_text(encoding="utf-8"))
        _LEGACY["wasm"] = seed_api.compile_v0("\n".join(parts))
    return _LEGACY["wasm"]


def legacy_compile_many(sources: list[str]) -> list[dict]:
    return legacy_compile_many_with(legacy_compiler_wasm(), sources)


def legacy_rules_compiler(rules: Path) -> bytes:
    """Build the legacy compiler (no driver.fool) with a different rules file."""
    seed_api.load_rules(rules)
    parts = [seed_api.rules_source(rules)]
    for name in ("lexer", "parser", "wasm", "module"):
        parts.append((ROOT / "bootstrap" / (name + ".fool")).read_text(encoding="utf-8"))
    return seed_api.compile_v0("\n".join(parts))


class LegacyOracleControl(unittest.TestCase):
    """The QA expectations must hold for the legacy JS compiler too.

    This class only checks the oracle and the random generators; it never
    builds or touches the Draft 10 compiler.  The legacy path is the old
    host.mjs (runD) with the old S (rules + lexer + parser + wasm + module).
    """

    maxDiff = None

    def test_positive_expectations_match_legacy_compiler(self) -> None:
        answers = legacy_compile_many([case["source"] for case in POSITIVE_CASES])
        for case, answer in zip(POSITIVE_CASES, answers):
            with self.subTest(case=case["name"]):
                self.assertNotIn("error", answer, "legacy compiler rejected a positive case: %r" % answer)
                binary = answer["binary"]
                validate_wasm(binary, "legacy/" + case["name"])
                self.assertEqual(
                    execute(binary, case["calls"], case["memory"]),
                    case["expected"],
                    "legacy compiler disagrees with the Python reference on %s" % case["name"],
                )

    def test_error_expectations_match_legacy_compiler(self) -> None:
        answers = legacy_compile_many([case["source"] for case in ERROR_CASES])
        for case, answer in zip(ERROR_CASES, answers):
            with self.subTest(case=case["name"]):
                self.assertNotIn("binary", answer, "legacy compiler accepted a rejected case: %r" % case)
                self.assertEqual(
                    (answer.get("error"), answer.get("position")),
                    (case["error"], case["position"]),
                    "legacy diagnostic differs from the fixed expectation for %s" % case["name"],
                )

    def test_trap_expectations_match_legacy_compiler(self) -> None:
        answers = legacy_compile_many([case["source"] for case in TRAP_CASES])
        for case, answer in zip(TRAP_CASES, answers):
            with self.subTest(case=case["name"]):
                self.assertNotIn("error", answer, "legacy compiler rejected a trap case: %r" % answer)
                binary = answer["binary"]
                validate_wasm(binary, "legacy/" + case["name"])
                with self.assertRaises(seed_wasm.WasmTrap):
                    execute(binary, [case["call"]], case["memory"])

    def test_rules_mutation_expectations_match_legacy_compiler(self) -> None:
        flipped_wasm = legacy_rules_compiler(FLIPPED_RULES)
        original_wasm = legacy_compiler_wasm()
        self.assertNotEqual(flipped_wasm, original_wasm)
        sources = [probe["source"] for probe in PRECEDENCE_PROBES]
        for wasm, expected in ((original_wasm, ORIGINAL_PROBE_VALUES), (flipped_wasm, FLIPPED_PROBE_VALUES)):
            answers = legacy_compile_many_with(wasm, sources)
            values = []
            for probe, answer in zip(PRECEDENCE_PROBES, answers):
                self.assertNotIn("error", answer, "legacy rules compiler rejected a probe: %r" % answer)
                binary = answer["binary"]
                validate_wasm(binary, "legacy/rules-probe")
                values.append(execute(binary, [("f", [x]) for x in probe["xs"]]))
            self.assertEqual(values, expected)


def legacy_compile_many_with(wasm: bytes, sources: list[str]) -> list[dict]:
    request = {
        "wasm": base64.b64encode(wasm).decode("ascii"),
        "cases": [{"source": source, "xs": []} for source in sources],
    }
    proc = subprocess.run(
        ["node", str(ROOT / "bootstrap" / "host.mjs")],
        input=json.dumps(request),
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError("legacy host.mjs failed (exit %s): %s" % (proc.returncode, proc.stderr[:800]))
    answers = json.loads(proc.stdout)
    if len(answers) != len(sources):
        raise AssertionError("legacy host.mjs returned %d answers for %d sources" % (len(answers), len(sources)))
    for answer in answers:
        if "binary" in answer:
            answer["binary"] = base64.b64decode(answer["binary"])
    return answers


# ---------------------------------------------------------------------------
# Draft 10 ABI contract through bootstrap.abi / host10.mjs
# ---------------------------------------------------------------------------


class AbiContract(unittest.TestCase):
    def test_probe_compiles_validates_and_runs(self) -> None:
        wasm = new_compiler_wasm()
        result = abi.compile(wasm, PROBE_SOURCE, timeout=600)
        self.assertEqual(result.get("status"), 0, _describe(result))
        self.assertEqual(result.get("error"), 0)
        self.assertEqual(result.get("error_name"), None)
        self.assertEqual(result.get("position"), 0)
        self.assertEqual(result.get("ok"), True)
        binary = result["binary"]
        self.assertIsInstance(binary, bytes)
        validate_wasm(binary, "probe")
        self.assertEqual(execute(binary, [("f", [41]), ("f", [4294967295])]), [42, 0])

    def test_empty_input_is_a_syntax_error_at_byte_zero(self) -> None:
        wasm = new_compiler_wasm()
        for source in EMPTY_SOURCES:
            with self.subTest(source=source):
                result = abi.compile(wasm, source)
                self.assertEqual(result.get("status"), 2, _describe(result))
                self.assertEqual(result.get("error"), 1)
                self.assertEqual(result.get("error_name"), "syntax")
                self.assertEqual(result.get("position"), 0)
                self.assertNotIn("binary", result)

    def test_capacity_too_small_reports_required_length_then_exact_capacity_succeeds(self) -> None:
        wasm = new_compiler_wasm()
        full = abi.compile(wasm, PROBE_SOURCE)
        self.assertEqual(full.get("status"), 0, _describe(full))
        needed = len(full["binary"])
        self.assertGreater(needed, 0)
        # Below 32 bytes the header is unspecified and no required length is claimed.
        for capacity in (0, 1, 8, 16, 31):
            with self.subTest(capacity=capacity):
                result = abi.compile(wasm, PROBE_SOURCE, capacity=capacity)
                self.assertEqual(result.get("status"), 1, _describe(result))
                self.assertEqual(result.get("error_name"), "capacity")
                self.assertNotIn("binary", result)
                self.assertIsNone(result.get("required_bytes"))
        # From 32 bytes on, result_len is the required output length.
        for capacity in (32, 32 + needed - 1):
            with self.subTest(capacity=capacity):
                result = abi.compile(wasm, PROBE_SOURCE, capacity=capacity)
                self.assertEqual(result.get("status"), 1, _describe(result))
                self.assertEqual(result.get("required_bytes"), needed)
                self.assertEqual(result.get("error"), 0xFFFFFFFF)
                self.assertNotIn("binary", result)
        exact = abi.compile(wasm, PROBE_SOURCE, capacity=32 + needed)
        self.assertEqual(exact.get("status"), 0, _describe(exact))
        self.assertEqual(exact["binary"], full["binary"])

    def test_workspace_required_is_reported_and_used_by_the_host(self) -> None:
        wasm = new_compiler_wasm()
        for source in (PROBE_SOURCE, "fn f(x: u32) -> u32 { let s: u32 = 0 for i in 0..x { s = s + i } return s }"):
            with self.subTest(source=source):
                result = abi.compile(wasm, source)
                self.assertEqual(result.get("status"), 0, _describe(result))
                self.assertGreaterEqual(result.get("workspace_required"), 32)
                self.assertEqual(result.get("capacity"), result.get("workspace_required"))
                self.assertGreaterEqual(result.get("workspace_required"), 32 + len(result["binary"]))

    def test_compilation_is_deterministic_across_fresh_instances(self) -> None:
        wasm = new_compiler_wasm()
        first = abi.compile(wasm, PROBE_SOURCE)
        second = abi.compile(wasm, PROBE_SOURCE)
        third = abi.compile(wasm, PROBE_SOURCE)
        self.assertEqual(first.get("status"), 0, _describe(first))
        self.assertEqual(first["binary"], second["binary"])
        self.assertEqual(first["binary"], third["binary"])


# ---------------------------------------------------------------------------
# Stage2 / Stage3 compile unseen programs
# ---------------------------------------------------------------------------


class StageCompilers(unittest.TestCase):
    """Stage1 = C0(S); Stage2 = Stage1(S); Stage3 = Stage2(S), all via the new ABI."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.stage1, cls.stage2, cls.stage3 = stage_chain()

    def test_stage2_and_stage3_are_byte_identical_compilers(self) -> None:
        self.assertEqual(
            len(self.stage2),
            len(self.stage3),
            "Stage2 (%d bytes) and Stage3 (%d bytes) differ in length" % (len(self.stage2), len(self.stage3)),
        )
        self.assertEqual(self.stage2, self.stage3, "Stage2 and Stage3 compiler bytes differ (fixed point not reached)")

    def test_stage2_and_stage3_compile_unseen_programs(self) -> None:
        cases = POSITIVE_CASES
        for label, wasm in (("Stage1", self.stage1), ("Stage2", self.stage2), ("Stage3", self.stage3)):
            results = abi.run(wasm, [case["source"] for case in cases], timeout=600)
            self.assertEqual(len(results), len(cases))
            for case, result in zip(cases, results):
                with self.subTest(stage=label, case=case["name"]):
                    self.assertEqual(
                        result.get("status"),
                        0,
                        "%s rejected %s: %s\nsource: %s"
                        % (label, case["name"], _describe(result), case["source"]),
                    )
                    binary = result["binary"]
                    validate_wasm(binary, "%s/%s" % (label, case["name"]))
                    self.assertEqual(
                        execute(binary, case["calls"], case["memory"]),
                        case["expected"],
                        "%s/%s produced wrong values" % (label, case["name"]),
                    )

    def test_stage2_and_stage3_reject_bad_programs_with_the_same_diagnostics(self) -> None:
        cases = ERROR_CASES
        for label, wasm in (("Stage1", self.stage1), ("Stage2", self.stage2), ("Stage3", self.stage3)):
            results = abi.run(wasm, [case["source"] for case in cases], timeout=600)
            for case, result in zip(cases, results):
                with self.subTest(stage=label, case=case["name"]):
                    self.assertEqual(
                        result.get("status"),
                        2,
                        "%s did not reject %s: %s\nsource: %s"
                        % (label, case["name"], _describe(result), case["source"]),
                    )
                    self.assertEqual(
                        (result.get("error"), result.get("position")),
                        (case["error"], case["position"]),
                        "%s diagnostic for %s differs (source: %r)" % (label, case["name"], case["source"]),
                    )

    def test_stage2_and_stage3_trap_on_out_of_bounds_buffer_reads(self) -> None:
        for label, wasm in (("Stage1", self.stage1), ("Stage2", self.stage2), ("Stage3", self.stage3)):
            results = abi.run(wasm, [case["source"] for case in TRAP_CASES], timeout=600)
            for case, result in zip(TRAP_CASES, results):
                with self.subTest(stage=label, case=case["name"]):
                    self.assertEqual(result.get("status"), 0, "%s rejected %s: %s" % (label, case["name"], _describe(result)))
                    binary = result["binary"]
                    validate_wasm(binary, "%s/%s" % (label, case["name"]))
                    with self.assertRaises(seed_wasm.WasmTrap):
                        execute(binary, [case["call"]], case["memory"])


# ---------------------------------------------------------------------------
# One compiler instance reused for many sources
# ---------------------------------------------------------------------------


class SameInstanceReuse(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Stage2 is the self-hosted compiler; reusing it exercises the real driver.
        cls.compiler = stage_chain()[1]

    SRC_A = "fn f(x: u32) -> u32 { return x + 1 }"
    SRC_B = "fn f(x: u32) -> u32 { return x * 3 }"
    SRC_C = "fn g(x: u32) -> u32 { return (x & 7) + 100 }"
    SRC_D = "fn f(x: u32) -> u32 { return x + 1 }\nfn h(x: u32) -> u32 { return f(x) * 2 }"
    BAD = "fn f(x: u32) -> u32 { return missing(x) }"
    EXPECTED = {
        SRC_A: ("f", [41], 42),
        SRC_B: ("f", [5], 15),
        SRC_C: ("g", [10], 102),
        SRC_D: ("h", [4], 10),
    }

    def _fresh(self, sources: list[str]) -> dict[str, dict]:
        return {source: abi.compile(self.compiler, source) for source in dict.fromkeys(sources)}

    def test_many_sources_in_one_instance_match_fresh_instances(self) -> None:
        wasm = self.compiler
        sources = [
            self.SRC_A,
            self.SRC_B,
            self.SRC_A,
            self.SRC_C,
            self.BAD,
            self.SRC_B,
            self.SRC_D,
            self.SRC_A,
            self.SRC_C,
            self.SRC_B,
            self.SRC_D,
            self.BAD,
            self.SRC_C,
        ]
        results = abi.run(wasm, sources, timeout=600)
        fresh = self._fresh(sources)
        binaries = {source: fresh[source]["binary"] for source in self.EXPECTED}
        # The four programs must produce different modules, otherwise a stale
        # output would go unnoticed.
        self.assertEqual(len(set(binaries.values())), 4)
        for index, (source, result) in enumerate(zip(sources, results)):
            with self.subTest(index=index, source=source):
                expected = fresh[source]
                self.assertEqual(result.get("status"), expected.get("status"), _describe(result))
                if source == self.BAD:
                    self.assertEqual(result.get("status"), 2, _describe(result))
                    self.assertEqual((result.get("error"), result.get("position")), (3, 29))
                else:
                    self.assertEqual(result.get("status"), 0, _describe(result))
                    self.assertEqual(result["binary"], expected["binary"], "stale or wrong output at case %d" % index)
                    export, args, value = self.EXPECTED[source]
                    self.assertEqual(execute(result["binary"], [(export, args)]), [value])
                    self.assertEqual(result.get("error"), 0)
                    self.assertEqual(result.get("position"), 0)

    def test_capacity_failures_and_rejections_do_not_poison_later_compiles(self) -> None:
        wasm = self.compiler
        fresh = self._fresh([self.SRC_A, self.SRC_B, self.SRC_C, self.SRC_D])
        needed_d = len(fresh[self.SRC_D]["binary"])
        cases = [
            {"source": self.SRC_A},
            {"source": self.SRC_B, "capacity": 32},
            {"source": self.SRC_A},
            {"source": self.SRC_C, "capacity": 0},
            {"source": self.SRC_B},
            {"source": self.BAD},
            {"source": self.SRC_A},
            {"source": self.SRC_D, "capacity": 32 + needed_d - 1},
            {"source": self.SRC_D},
            {"source": self.SRC_B, "capacity": 31},
            {"source": self.SRC_C},
        ]
        results = abi.run(wasm, cases, timeout=600)
        statuses = [result.get("status") for result in results]
        self.assertEqual(statuses, [0, 1, 0, 1, 0, 2, 0, 1, 0, 1, 0], [(_describe(r),) for r in results])
        expected_success = {
            0: self.SRC_A,
            2: self.SRC_A,
            4: self.SRC_B,
            6: self.SRC_A,
            8: self.SRC_D,
            10: self.SRC_C,
        }
        for index, source in expected_success.items():
            with self.subTest(index=index):
                self.assertEqual(results[index]["binary"], fresh[source]["binary"])
                self.assertEqual(results[index].get("error"), 0)
        self.assertEqual(results[1].get("required_bytes"), len(fresh[self.SRC_B]["binary"]))
        self.assertEqual(results[3].get("required_bytes"), None)
        self.assertEqual(results[7].get("required_bytes"), needed_d)
        self.assertEqual(results[9].get("required_bytes"), None)
        self.assertEqual((results[5].get("error"), results[5].get("position")), (3, 29))

    def test_repeated_compiles_in_one_instance_are_deterministic(self) -> None:
        results = abi.run(self.compiler, [self.SRC_A, self.SRC_B, self.SRC_A, self.SRC_B, self.SRC_A], timeout=600)
        self.assertEqual([r.get("status") for r in results], [0, 0, 0, 0, 0])
        self.assertEqual(results[0]["binary"], results[2]["binary"])
        self.assertEqual(results[0]["binary"], results[4]["binary"])
        self.assertEqual(results[1]["binary"], results[3]["binary"])
        self.assertNotEqual(results[0]["binary"], results[1]["binary"])


# ---------------------------------------------------------------------------
# Rules experiment: S' with only the precedence rows swapped
# ---------------------------------------------------------------------------


class RulesMutation(unittest.TestCase):
    def test_flipped_rules_compiler_changes_behaviour_and_original_restores(self) -> None:
        rules_before = ORIGINAL_RULES.read_bytes()
        original = new_compiler_wasm()
        original_source = bootstrap.compiler_source()
        flipped_source = bootstrap.compiler_source(FLIPPED_RULES)
        self.assertNotEqual(original_source, flipped_source)
        seed_api.load_rules(FLIPPED_RULES)
        flipped = seed_api.compile_v0(flipped_source)
        self.assertNotEqual(original, flipped)
        # Only the precedence column of the two operator rows differs.
        original_tables = seed_api.load_rules()
        flipped_tables = seed_api.load_rules(FLIPPED_RULES)
        self.assertEqual(original_tables["types"], flipped_tables["types"])
        self.assertEqual([row[0] for row in original_tables["ops"]], [row[0] for row in flipped_tables["ops"]])
        self.assertEqual([row[1] for row in original_tables["ops"]], [10, 20])
        self.assertEqual([row[1] for row in flipped_tables["ops"]], [20, 10])
        self.assertEqual([row[2:] for row in original_tables["ops"]], [row[2:] for row in flipped_tables["ops"]])
        # Before: original compiler, original behaviour.
        self.assertEqual(probe_values(original), ORIGINAL_PROBE_VALUES)
        # Changed: C0(S') with the flipped precedence table changes generated behaviour.
        self.assertEqual(probe_values(flipped), FLIPPED_PROBE_VALUES)
        # Restored: rebuild from the unmodified rules; behaviour is back to the original.
        restored = seed_api.compile_v0(bootstrap.compiler_source())
        self.assertEqual(probe_values(restored), ORIGINAL_PROBE_VALUES)
        self.assertEqual(ORIGINAL_RULES.read_bytes(), rules_before, "the rules file on disk was modified")

    def test_s_prime_fed_as_compiler_input_produces_flipped_behaviour(self) -> None:
        stage1 = new_compiler_wasm()
        flipped_source = bootstrap.compiler_source(FLIPPED_RULES)
        seed_api.load_rules(FLIPPED_RULES)
        result = abi.compile(stage1, flipped_source, timeout=1800)
        self.assertEqual(result.get("status"), 0, "Stage1 rejected S' (only the rules changed): %s" % _describe(result))
        flipped_stage2 = result["binary"]
        validate_wasm(flipped_stage2, "Stage2(S')")
        original_stage2 = stage_chain()[1]
        self.assertNotEqual(flipped_stage2, original_stage2)
        # The compiler produced from S' embeds the flipped rules: its generated
        # program behaves as (1 + x) * 2 at x=3, i.e. 8 instead of 7.
        self.assertEqual(probe_values(flipped_stage2), FLIPPED_PROBE_VALUES)
        # The unmodified compiler (and the unmodified S fed to the same Stage1)
        # still gives the original behaviour: the experiment is reversible.
        self.assertEqual(probe_values(original_stage2), ORIGINAL_PROBE_VALUES)
        self.assertEqual(probe_values(stage1), ORIGINAL_PROBE_VALUES)


# ---------------------------------------------------------------------------
# Negative controls: the new path never uses the legacy JS compiler
# ---------------------------------------------------------------------------


def _strip_js_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return re.sub(r"(?m)//.*$", "", text)


def _strip_python_comments(text: str) -> str:
    text = re.sub(r'"""(?:.|\n)*?"""', "", text)
    text = re.sub(r"'''(?:.|\n)*?'''", "", text)
    return re.sub(r"(?m)#.*$", "", text)


class NegativeControl(unittest.TestCase):
    def test_host10_is_self_contained_and_contains_no_legacy_compiler_logic(self) -> None:
        text = (ROOT / "bootstrap" / "host10.mjs").read_text(encoding="utf-8")
        code = _strip_js_comments(text)
        for forbidden in (
            "host.mjs",
            "runD",
            "child_process",
            "parseAtom",
            "parseBin",
            "compileNode",
            "compileStmt",
            "op_rows",
            "op_at",
            "type_at",
            "eval_ref",
            "mul32",
            "meaning_of",
            "require(",
            "import(",
            "createRequire",
            "Worker(",
            "fetch(",
            "XMLHttpRequest",
        ):
            self.assertNotIn(forbidden, code, "host10.mjs must not contain %r" % forbidden)
        imports = re.findall(r"^import\s+[^;]*?from\s+['\"]([^'\"]+)['\"]", text, flags=re.M)
        self.assertEqual(imports, ["node:fs"], "host10.mjs may only import the Node built-in node:fs")

    def test_new_path_sources_do_not_reference_the_legacy_compiler(self) -> None:
        for rel in ("bootstrap/host10.mjs", "bootstrap/abi.py", "bootstrap/driver.fool"):
            with self.subTest(path=rel):
                text = (ROOT / rel).read_text(encoding="utf-8")
                code = _strip_python_comments(text) if rel.endswith(".py") else _strip_js_comments(text)
                self.assertNotIn("host.mjs", code)
                self.assertNotIn("runD", code)
        self.assertEqual(abi.HOST.name, "host10.mjs")
        self.assertEqual(abi.HOST.resolve(), (ROOT / "bootstrap" / "host10.mjs").resolve())

    def test_compiler_wasm_imports_nothing_and_exports_the_abi(self) -> None:
        info = wasm_module_info(new_compiler_wasm())
        self.assertEqual(info["imports"], [], "the compiler Wasm must not import any host function")
        exports = {entry["name"]: entry["kind"] for entry in info["exports"]}
        for name in ("compile", "result_len", "result_error", "result_position", "workspace_required"):
            self.assertEqual(exports.get(name), "function", "missing ABI export %r" % name)
        self.assertEqual(exports.get("memory"), "memory", "missing exported linear memory")

    def test_isolated_run_succeeds_with_only_host10_compiler_and_source(self) -> None:
        wasm = new_compiler_wasm()
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required for the Draft 10 QA")
        with tempfile.TemporaryDirectory(prefix="fool-d10-qa-isolated-") as directory:
            tmp = Path(directory)
            shutil.copyfile(ROOT / "bootstrap" / "host10.mjs", tmp / "host10.mjs")
            (tmp / "compiler.wasm").write_bytes(wasm)
            source = "fn f(x: u32) -> u32 { return x + 1 }"
            (tmp / "source.fool").write_text(source, encoding="utf-8")
            # The legacy JS compiler is deliberately absent from this directory.
            self.assertFalse((tmp / "host.mjs").exists())
            env = {"PATH": str(Path(node).parent), "HOME": str(tmp), "TMPDIR": str(tmp), "FOOL_NODE": node}
            proc = subprocess.run(
                [node, "host10.mjs", "--wasm", "compiler.wasm", "--source", "source.fool", "--out", "out.wasm"],
                cwd=str(tmp),
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=600,
            )
            self.assertEqual(proc.returncode, 0, "isolated host10 run failed: %s" % proc.stderr[:1000])
            answer = json.loads(proc.stdout)
            self.assertEqual(answer.get("status"), 0, _describe(answer))
            binary = (tmp / "out.wasm").read_bytes()
            self.assertEqual(binary, answer["binary"] and base64.b64decode(answer["binary"]))
            validate_wasm(binary, "isolated output")
            self.assertEqual(execute(binary, [("f", [41]), ("f", [4294967295])]), [42, 0])
            # The same source compiled through the repository's abi binding
            # gives the same bytes, so the isolated run is the same new path.
            reference = abi.compile(wasm, source)
            self.assertEqual(reference.get("status"), 0, _describe(reference))
            self.assertEqual(binary, reference["binary"])


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


_MODULE_SETUP_DISABLED = False


def setUpModule() -> None:
    # Under unittest discovery a missing Draft 10 compiler is a hard error (not
    # a skip and not "Ran 0 tests").  The standalone runner checks availability
    # first and reports exit code 77 (UNAVAILABLE) unless --require is given.
    # --reference runs the legacy oracle only and disables this hook.
    if _MODULE_SETUP_DISABLED:
        return
    new_compiler_wasm()


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Independent Draft 10 ABI QA")
    parser.add_argument("--compiler", metavar="WASM", help="use this prebuilt Draft 10 compiler Wasm instead of bootstrap.compiler()")
    parser.add_argument("--require", action="store_true", help="fail instead of reporting UNAVAILABLE when the new compiler ABI is absent")
    parser.add_argument("--reference", action="store_true", help="run only the legacy-compiler oracle checks (no new compiler needed)")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_known_args(argv)[0]
    if args.compiler:
        os.environ["FOOL_QA_COMPILER"] = args.compiler
    verbosity = 2 if args.verbose else 1
    if args.reference:
        global _MODULE_SETUP_DISABLED
        _MODULE_SETUP_DISABLED = True
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(LegacyOracleControl)
        result = unittest.TextTestRunner(verbosity=verbosity).run(suite)
        return 0 if result.wasSuccessful() else 1
    try:
        new_compiler_wasm()
    except NewCompilerUnavailable as exc:
        if not args.require:
            print("UNAVAILABLE: Draft 10 QA was not executed: %s" % exc)
            return 77
    except NewCompilerBroken as exc:
        print("FAIL: %s" % exc)
        return 1
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=verbosity).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
