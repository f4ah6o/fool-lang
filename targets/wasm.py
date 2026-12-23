"""Wasm 1.0 binary generation from contract-1.0 typed IR.

Semantics of the generated code: every value is a 32-bit vector.  ``i32.add``
and ``i32.mul`` are the same bit-level operations as u32 wrapping addition and
multiplication modulo 2^32; the host reads the i32 result back as unsigned.

The module exports the IR function name (and ``memory``).  It is a real Wasm
binary, so an independent engine (Node's V8 WebAssembly) validates and runs it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .ir import ADD, MUL, Arg, Bin, Expr, Lit, check_function, check_inputs

# ---------------------------------------------------------------- LEB128 ----


def uleb(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def sleb(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if (value == 0 and not (byte & 0x40)) or (value == -1 and (byte & 0x40)):
            out.append(byte)
            return bytes(out)
        out.append(byte | 0x80)


def _section(sid: int, payload: bytes) -> bytes:
    return bytes([sid]) + uleb(len(payload)) + payload


def _vec(items: list[bytes]) -> bytes:
    return uleb(len(items)) + b"".join(items)


def _name(text: str) -> bytes:
    raw = text.encode("utf-8")
    return uleb(len(raw)) + raw


# ------------------------------------------------------------- codegen -----

I32 = 0x7F
OP_ADD = 0x6A
OP_MUL = 0x6C
OP_END = 0x0B


def _emit_expr(e: Expr, out: bytearray) -> None:
    # Explicit post-order stack: the byte stream is still left, right, op.
    stack: list[tuple[Expr, bool]] = [(e, False)]
    while stack:
        node, visited = stack.pop()
        if isinstance(node, Lit):
            out.append(0x41)  # i32.const
            out += sleb(node.value if node.value < 2**31 else node.value - 2**32)
            continue
        if isinstance(node, Arg):
            out.append(0x20)  # local.get
            out += uleb(node.index)
            continue
        assert isinstance(node, Bin)
        if not visited:
            stack.append((node, True))
            stack.append((node.right, False))
            stack.append((node.left, False))
            continue
        out.append(OP_ADD if node.sem == ADD else OP_MUL)


def emit_wasm(ir: Any) -> bytes:
    """Return a complete Wasm 1.0 module for one contract-1.0 IR function."""
    fn = check_function(ir)
    body = bytearray()
    body += uleb(0)  # no locals beyond the parameter
    _emit_expr(fn.body, body)
    body.append(OP_END)
    func = uleb(len(body)) + bytes(body)

    type_sec = _section(1, _vec([b"\x60" + _vec([bytes([I32])]) + _vec([bytes([I32])])]))
    func_sec = _section(3, _vec([uleb(0)]))
    # One page of linear memory, exported as "memory", mirroring the seed's
    # convention; the arithmetic function itself does not touch memory.
    mem_sec = _section(5, _vec([b"\x00" + uleb(1)]))
    # The v1 arithmetic ABI does not require linear memory. Keep its usual
    # name unless it would mask the caller's function export.
    exports = _vec([
        _name(fn.name) + b"\x00" + uleb(0),
        _name("$memory" if fn.name == "memory" else "memory") + b"\x02" + uleb(0),
    ])
    export_sec = _section(7, exports)
    code_sec = _section(10, _vec([func]))
    return b"\x00asm" + b"\x01\x00\x00\x00" + type_sec + func_sec + mem_sec + export_sec + code_sec


# ------------------------------------------------------------- runtime -----

_DRIVER = Path(__file__).with_name("wasm_driver.mjs")


def _node() -> str:
    found = os.environ.get("FOOL_NODE") or shutil.which("node")
    if not found:
        raise FileNotFoundError(
            "Node.js (WebAssembly runtime) not found; set FOOL_NODE or add node to PATH"
        )
    return found


def run_wasm(ir: Any, xs: Any) -> list[int]:
    """Validate, instantiate and execute the generated Wasm on ``xs``.

    Node's V8 WebAssembly engine is the independent validator and runtime.
    A trap or validation failure raises ``RuntimeError``.
    """
    fn = check_function(ir)
    values = check_inputs(xs)
    wasm = emit_wasm(fn_to_dict(fn))
    node = _node()
    with tempfile.TemporaryDirectory(prefix="fool-wasm-") as tmp:
        path = Path(tmp) / "module.wasm"
        path.write_bytes(wasm)
        proc = subprocess.run(
            [node, str(_DRIVER), str(path), json.dumps(values), fn.name],
            capture_output=True,
            text=True,
            timeout=60,
        )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"wasm runtime failed: {detail}")
    try:
        reply = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"wasm driver returned non-JSON output: {proc.stdout!r}") from exc
    if not reply.get("ok"):
        raise RuntimeError(f"wasm execution failed: {reply.get('error')}")
    return [int(v) for v in reply["results"]]


def fn_to_dict(fn: Any) -> dict:
    # Iterative re-encoder for run_wasm; output equals the nested contract form.
    results: dict[int, list] = {}
    stack: list[tuple[Expr, bool]] = [(fn.body, False)]
    while stack:
        node, visited = stack.pop()
        if isinstance(node, Lit):
            results[id(node)] = ["lit", node.type, node.value]
            continue
        if isinstance(node, Arg):
            results[id(node)] = ["arg", node.type, node.index]
            continue
        if not visited:
            stack.append((node, True))
            stack.append((node.right, False))
            stack.append((node.left, False))
            continue
        results[id(node)] = [node.sem, node.type, results[id(node.left)], results[id(node.right)]]
    return {"name": fn.name, "param": fn.param, "body": results[id(fn.body)]}
