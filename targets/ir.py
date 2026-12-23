"""Typed IR accepted by the three E targets (Wasm, WGSL, Lean).

The exchange shape is the one fixed by 共有契約 1.0 (fool/CONTRACT.md):

    {"name": "f", "param": "x", "body": <expr>}

    <expr> ::= [semantic_id, type_id, <expr>, <expr>]   binary operator
             | ["lit", type_id, value]                 integer literal
             | ["arg", type_id, index]                 formal parameter

Only the two semantic IDs of contract 1.0 are defined here:

    1 = Add  (u32, u32 -> u32)     2 = Mul (u32, u32 -> u32)

and type ID 1 = u32.  Every target is generated from the *same* validated
IR; no target contains the answer of an example.

This module deliberately does not import the frontend, the GPU compiler or
the seed.  E must be usable on hand-written contract IR alone.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

U32 = 1
BOOL = 2

ADD = 1
MUL = 2

SEMANTICS = {
    ADD: {"name": "add", "left": U32, "right": U32, "result": U32, "wasm": "i32.add", "wgsl": "+"},
    MUL: {"name": "mul", "left": U32, "right": U32, "result": U32, "wasm": "i32.mul", "wgsl": "*"},
}

U32_MAX = 2**32 - 1


class IrError(ValueError):
    """The supplied value is not a well-typed contract-1.0 IR function."""


@dataclass(frozen=True)
class Lit:
    type: int
    value: int


@dataclass(frozen=True)
class Arg:
    type: int
    index: int


@dataclass(frozen=True)
class Bin:
    sem: int
    type: int
    left: "Expr"
    right: "Expr"


Expr = Lit | Arg | Bin


@dataclass(frozen=True)
class Function:
    name: str
    param: str
    body: Expr


def _is_int(value: Any) -> bool:
    # bool is a subclass of int in Python; a boolean is not a u32 literal.
    return isinstance(value, int) and not isinstance(value, bool)


def _expr(node: Any, path: str) -> Expr:
    if not isinstance(node, (list, tuple)) or len(node) == 0:
        raise IrError(f"{path}: expression must be a non-empty list, got {node!r}")
    head = node[0]
    if head == "lit":
        if len(node) != 3:
            raise IrError(f"{path}: literal must be ['lit', type, value], got {node!r}")
        ty, value = node[1], node[2]
        if not _is_int(ty) or ty != U32:
            raise IrError(f"{path}: literal type must be u32 (1), got {ty!r}")
        if not _is_int(value):
            raise IrError(f"{path}: u32 literal value must be an integer, got {value!r}")
        if not 0 <= value <= U32_MAX:
            raise IrError(f"{path}: u32 literal out of range: {value}")
        return Lit(U32, value)
    if head == "arg":
        if len(node) != 3:
            raise IrError(f"{path}: argument must be ['arg', type, index], got {node!r}")
        ty, index = node[1], node[2]
        if not _is_int(ty) or ty != U32:
            raise IrError(f"{path}: argument type must be u32 (1), got {ty!r}")
        if not _is_int(index) or index != 0:
            raise IrError(f"{path}: a contract-1.0 function has exactly one u32 argument (index 0), got {index!r}")
        return Arg(U32, 0)
    if _is_int(head):
        if len(node) != 4:
            raise IrError(f"{path}: operator node must be [semantic_id, type_id, left, right], got {node!r}")
        sem, ty = head, node[1]
        if sem not in SEMANTICS:
            raise IrError(f"{path}: unsupported semantic ID {sem!r} (contract 1.0 defines Add=1, Mul=2)")
        info = SEMANTICS[sem]
        if not _is_int(ty) or ty != info["result"]:
            raise IrError(f"{path}: operator {info['name']} has result type u32 (1), got type {ty!r}")
        left = _expr(node[2], path + ".left")
        right = _expr(node[3], path + ".right")
        if left.type != info["left"]:
            raise IrError(f"{path}: left operand of {info['name']} must be u32")
        if right.type != info["right"]:
            raise IrError(f"{path}: right operand of {info['name']} must be u32")
        return Bin(sem, ty, left, right)
    raise IrError(f"{path}: unknown expression head {head!r}")


def check_function(ir: Any) -> Function:
    """Validate one contract-1.0 IR function and return a typed tree.

    A one-element list is accepted as a convenience for callers that hold the
    ``ir`` array of ``analyze(...)`` without selecting its only element.
    """
    if isinstance(ir, (list, tuple)):
        if len(ir) != 1:
            raise IrError(f"targets expect exactly one function, got {len(ir)}")
        ir = ir[0]
    if not isinstance(ir, dict):
        raise IrError(f"IR function must be a dict, got {type(ir).__name__}")
    for key in ("name", "param", "body"):
        if key not in ir:
            raise IrError(f"IR function is missing field {key!r}")
    name, param, body = ir["name"], ir["param"], ir["body"]
    if not isinstance(name, str) or not name:
        raise IrError(f"function name must be a non-empty string, got {name!r}")
    if not isinstance(param, str) or not param:
        raise IrError(f"parameter name must be a non-empty string, got {param!r}")
    return Function(name, param, _expr(body, "body"))


def check_inputs(xs: Any) -> list[int]:
    """Validate the list of u32 inputs given to run_wasm / run_wgsl."""
    if isinstance(xs, (str, bytes)) or not hasattr(xs, "__iter__"):
        raise ValueError(f"xs must be a list of integers, got {type(xs).__name__}")
    out: list[int] = []
    for i, x in enumerate(xs):
        if not _is_int(x):
            raise ValueError(f"xs[{i}] must be an integer, got {x!r}")
        if not 0 <= x <= U32_MAX:
            raise ValueError(f"xs[{i}] is outside u32: {x}")
        out.append(int(x))
    return out


def eval_ir(ir: Any, x: int) -> int:
    """Reference evaluation of a contract-1.0 function on one u32 input.

    This is a small Python model kept in E only for cross-checking targets.
    It is *not* used to produce expected values in the conformance tests.
    """
    fn = check_function(ir)
    x = check_inputs([x])[0]

    def go(e: Expr) -> int:
        if isinstance(e, Lit):
            return e.value
        if isinstance(e, Arg):
            return x
        a, b = go(e.left), go(e.right)
        if e.sem == ADD:
            return (a + b) & U32_MAX
        return (a * b) & U32_MAX

    return go(fn.body)


def lean_ident(text: str) -> str:
    """Make an ASCII Lean identifier fragment from an arbitrary fool name.

    Only ASCII letters, digits and ``_`` survive; every other code point
    (Unicode letters, quotes, newlines, ...) becomes ``_``.  The result is
    only ever used after the ``fool_`` prefix, so it cannot be a Lean keyword.
    """
    frag = "".join(ch if (ch.isascii() and (ch.isalnum() or ch == "_")) else "_" for ch in text)
    if not frag or not (frag[0].isalpha() or frag[0] == "_"):
        frag = "_" + frag
    return frag
