"""WGSL kernels for the GPU Wasm backend (postorder, bytes, module parts).

Scope of this module
--------------------
The kernels read the normalized **prefix-order** IR that the existing GPU
phase 2 emits into ``ir_nodes`` (one ``IrNode(kind, sem, ty, val, start, end)``
per node) together with the GPU-produced ``f_result`` / ``f_start`` arrays.
They compute, on the GPU:

* ``wasm_place``   -- a deterministic left-to-right postorder placement of the
                      prefix IR.  For every function it writes ``post_nodes``
                      (postorder node stream), ``slot_rank`` (prefix slot ->
                      postorder rank) and ``post_slot`` (postorder rank ->
                      prefix slot).  One invocation per function; the subtree
                      sizes are computed right-to-left in the prefix stream and
                      an explicit-stack traversal emits operands before their
                      operator (leaf, left subtree, right subtree, root).
* ``wasm_lower``   -- per **postorder** slot: Wasm opcode, raw immediate value
                      and the encoded instruction length (opcode byte +
                      ULEB/SLEB32).
* ``wasm_offsets`` -- per postorder slot: exclusive start offset inside its
                      function, using the inclusive u32 Hillis-Steele scan of
                      lengths (``wgsl.scan_u32_shader``).
* ``wasm_totals``  -- per function: total lowered expression bytes and the
                      global byte base of the function's first instruction.
* ``wasm_bytes``   -- per postorder slot: writes the actual instruction bytes
                      (opcode, SLEB128 continuation bytes, ULEB128 continuation
                      bytes) into a flat byte buffer at the global exclusive
                      prefix offset.  The buffer element type is u32; each
                      element holds one byte value 0..255.

What the GPU does *not* frame
-----------------------------
The expression instruction bytes are produced by ``wasm_bytes`` on the GPU and
copied verbatim by the host.  The surrounding Wasm module (magic/version,
type/function/memory/export/code section headers and their ULEB lengths, the
per-function ``locals`` declaration ``0x00`` and ``end`` opcode ``0x0B``, and
the export-name ULEB prefixes) is assembled on the **CPU** by
``assemble_module`` from the GPU readback.  ``engine.wasm_plan`` reports this
honestly: ``bytes_emitted`` / ``module_framed`` are True only when every
instruction byte came from the GPU byte buffer and the module was framed; the
``gpu_computed`` / ``cpu_computed`` fields list the split.

The same module also contains a pure-Python CPU reference path
(``uleb32``, ``sleb32``, ``encode_instruction``, ``assemble_module``,
``reference_module_from_ir``, ``reference_module``) and a GPU-free runner
(``python -m gpu.compiler.wasm_wgsl``) so the Wasm bytes can be reproduced
without wgpu.  The reference path is independent of the WGSL kernels: it
walks the contract IR on the CPU.

Semantic IDs follow CONTRACT.md 1.0 (1 = add, 2 = mul).  They are not baked
into the shader: the host uploads ``OPCODE_TABLE`` as ``[sem, opcode]`` pairs
and the kernel looks the opcode up from that buffer.  A semantic ID outside
the table is reported as ``STATE_UNSUPPORTED`` instead of being lowered
silently.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

WORKGROUP_SIZE = 64

# Layout of one WasmOp row read back by the host: four u32 fields.
WASM_OP_FIELDS = 4
WASM_OP_SIZE = WASM_OP_FIELDS * 4

# Per-slot lowering state.
STATE_NONE = 0         # not a valid IR node slot (gap, padding, failed function)
STATE_LOWERED = 1      # opcode/imm/length are valid
STATE_UNSUPPORTED = 2  # an IR node we cannot lower (unknown semantic or type)

# Wasm 1.0 opcodes used by the contract 1.0 arithmetic subset.
OP_I32_CONST = 0x41
OP_LOCAL_GET = 0x20
OP_I32_ADD = 0x6A
OP_I32_MUL = 0x6C
OP_END = 0x0B
I32_TYPE = 0x7F

# Contract 1.0 semantic ID -> Wasm opcode.  Uploaded to the GPU as u32 pairs.
OPCODE_TABLE = ((1, OP_I32_ADD), (2, OP_I32_MUL))

_HELPERS = """
struct IrNode { kind: u32, sem: u32, ty: u32, val: u32, start: u32, end: u32 };
struct WasmOp { opcode: u32, imm: u32, length: u32, state: u32 };

// Number of bytes in the unsigned LEB128 encoding of a u32.
fn uleb32_len(v: u32) -> u32 {
  var x = v >> 7u;
  var n = 1u;
  loop {
    if (x == 0u) { break; }
    n += 1u;
    x = x >> 7u;
  }
  return n;
}

// Number of bytes in the signed LEB128 encoding of an i32, using the same
// termination rule as targets/wasm.py::sleb: stop after a byte when the
// remaining value is 0 with the sign bit clear, or -1 with the sign bit set.
// The value is the two's-complement interpretation of the u32 literal, so
// 0xFFFFFFFF (-1) takes one byte while 0x80000000 takes five.
fn sleb32_len(value: i32) -> u32 {
  var v = value;
  var n = 1u;
  loop {
    let byte = v & 127;
    v = v >> 7u;
    let sign_set = (byte & 64) != 0;
    if ((v == 0 && !sign_set) || (v == -1 && sign_set)) { break; }
    n += 1u;
  }
  return n;
}

// Owner function of token/IR slot i: the greatest f with f_start[f] <= i.
// Function regions are contiguous and start at 0, so a binary search is enough.
fn find_owner(i: u32) -> u32 {
  var lo = 0u;
  var hi = arrayLength(&f_start);
  while (lo + 1u < hi) {
    let mid = (lo + hi) >> 1u;
    if (f_start[mid] <= i) { lo = mid; } else { hi = mid; }
  }
  return lo;
}
"""


def _slot_index(array_name: str, reverse: bool) -> str:
    """WGSL lines computing the slot index ``i``; reverse audits order."""
    if reverse:
        return (
            "  let inv = gid.x;\n"
            f"  if (inv >= arrayLength(&{array_name})) {{ return; }}\n"
            f"  let i = arrayLength(&{array_name}) - 1u - inv;"
        )
    return (
        "  let i = gid.x;\n"
        f"  if (i >= arrayLength(&{array_name})) {{ return; }}"
    )


def _function_index(array_name: str, reverse: bool) -> str:
    """WGSL lines computing the function index ``f``; reverse audits order."""
    if reverse:
        return (
            "  let inv = gid.x;\n"
            f"  if (inv >= arrayLength(&{array_name})) {{ return; }}\n"
            f"  let f = arrayLength(&{array_name}) - 1u - inv;"
        )
    return (
        "  let f = gid.x;\n"
        f"  if (f >= arrayLength(&{array_name})) {{ return; }}"
    )


def place_shader(reverse: bool = False) -> str:
    """Deterministic postorder placement of the GPU prefix IR.

    One invocation per function.  ``ir_nodes[base + i]`` is the prefix stream:
    the root is slot 0 and for a binary node at slot ``i`` the left child is
    ``i + 1`` and the right child is ``i + 1 + subtree_size(left)``.  Subtree
    sizes are computed by a right-to-left pass over the prefix slots, then an
    explicit stack emits each node after both operands (left before right).
    The stack entry is ``(prefix_slot << 1) | expanded``.  The maximum stack
    depth is ``2 * n - 1`` for a function of ``n`` nodes, and the host
    allocates ``2 * T`` stack slots where ``T`` is the token count (``n <= T``
    for every function region).
    """
    index = _function_index("f_start", reverse)
    return _HELPERS + """
@group(0) @binding(0) var<storage, read> ir_nodes: array<IrNode>;
@group(0) @binding(1) var<storage, read> f_start: array<u32>;
@group(0) @binding(2) var<storage, read> f_result: array<u32>;
@group(0) @binding(3) var<storage, read_write> post_nodes: array<IrNode>;
@group(0) @binding(4) var<storage, read_write> slot_rank: array<u32>;
@group(0) @binding(5) var<storage, read_write> post_slot: array<u32>;
@group(0) @binding(6) var<storage, read_write> subtree: array<u32>;
@group(0) @binding(7) var<storage, read_write> place_stack: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
__INDEX__
  let n = f_result[f * 8u + 5u];
  if (f_result[f * 8u + 7u] != 1u || n == 0u) { return; }
  let base = f_start[f];
  // Subtree sizes: operands of prefix slot i live at slots > i, so a single
  // descending pass sees both children already sized.
  for (var k = n; k > 0u; k -= 1u) {
    let i = k - 1u;
    let nd = ir_nodes[base + i];
    var sz = 1u;
    if (nd.kind == 2u) {
      let l = i + 1u;
      let ls = subtree[base + l];
      let r = l + ls;
      sz = 1u + ls + subtree[base + r];
    }
    subtree[base + i] = sz;
  }
  // Explicit-stack postorder: operands first, left subtree before right.
  var sp = 0u;
  place_stack[base + sp] = 0u;
  sp += 1u;
  var out = 0u;
  loop {
    if (sp == 0u) { break; }
    sp -= 1u;
    let e = place_stack[base + sp];
    let i = e >> 1u;
    if ((e & 1u) == 1u || ir_nodes[base + i].kind != 2u) {
      post_nodes[base + out] = ir_nodes[base + i];
      slot_rank[base + i] = out;
      post_slot[base + out] = i;
      out += 1u;
    } else {
      place_stack[base + sp] = (i << 1u) | 1u;
      sp += 1u;
      let l = i + 1u;
      let ls = subtree[base + l];
      let r = l + ls;
      place_stack[base + sp] = r << 1u;
      sp += 1u;
      place_stack[base + sp] = l << 1u;
      sp += 1u;
    }
  }
}
""".replace("__INDEX__", index)


def lower_shader(reverse: bool = False) -> str:
    """Per postorder IR slot: (opcode, imm, length, state) and the length array."""
    index = _slot_index("lengths_scan", reverse)
    return _HELPERS + """
@group(0) @binding(0) var<storage, read> post_nodes: array<IrNode>;
@group(0) @binding(1) var<storage, read> f_start: array<u32>;
@group(0) @binding(2) var<storage, read> f_result: array<u32>;
@group(0) @binding(3) var<storage, read> opcode_table: array<u32>;
@group(0) @binding(4) var<storage, read_write> ops: array<WasmOp>;
@group(0) @binding(5) var<storage, read_write> lengths_scan: array<u32>;
@group(0) @binding(6) var<storage, read_write> lengths_src: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
__INDEX__
  ops[i] = WasmOp(0u, 0u, 0u, 0u);
  lengths_scan[i] = 0u;
  lengths_src[i] = 0u;
  if (i >= arrayLength(&post_nodes)) { return; }
  let f = find_owner(i);
  let base = f_start[f];
  let n = f_result[f * 8u + 5u];
  // Only the first n slots of a syntactically successful function hold IR.
  if (f_result[f * 8u + 7u] != 1u || i < base || i - base >= n) { return; }
  let nd = post_nodes[i];
  var opcode = 0u;
  var imm = 0u;
  var length = 0u;
  var state = 2u;
  if (nd.kind == 0u) {
    // Literal: i32.const + SLEB128 of the u32 bit pattern read as i32.
    if (nd.ty == 1u) {
      opcode = 65u;
      imm = nd.val;
      length = 1u + sleb32_len(bitcast<i32>(nd.val));
      state = 1u;
    }
  } else if (nd.kind == 1u) {
    // Parameter reference: local.get + ULEB128 of the argument index.
    if (nd.ty == 1u) {
      opcode = 32u;
      imm = nd.val;
      length = 1u + uleb32_len(nd.val);
      state = 1u;
    }
  } else if (nd.kind == 2u) {
    // Binary operator: opcode chosen from the uploaded semantic table.
    var found = false;
    for (var k = 0u; k < arrayLength(&opcode_table); k += 2u) {
      if (opcode_table[k] == nd.sem) {
        opcode = opcode_table[k + 1u];
        found = true;
      }
    }
    if (found) {
      imm = 0u;
      length = 1u;
      state = 1u;
    }
  }
  ops[i] = WasmOp(opcode, imm, length, state);
  // lengths_scan is the input of the ping-pong scan; lengths_src is never
  // overwritten and is what the offsets/totals/bytes kernels subtract from.
  lengths_scan[i] = length;
  lengths_src[i] = length;
}
""".replace("__INDEX__", index)


def offsets_shader(reverse: bool = False) -> str:
    """Per postorder slot: exclusive start offset inside its function.

    ``scan`` is the inclusive u32 Hillis-Steele prefix sum of ``lengths`` over
    all T slots (non-IR slots are zero).  The exclusive offset of slot i is
    ``scan[i] - lengths[i]``; subtracting the exclusive offset at the function
    base removes everything before the function.  Because the slots are in
    postorder, this offset is the final byte position of the instruction in
    the function's Wasm code body (after the locals declaration, which the
    CPU framing adds).
    """
    index = _slot_index("lengths", reverse)
    return _HELPERS + """
@group(0) @binding(0) var<storage, read> lengths: array<u32>;
@group(0) @binding(1) var<storage, read> scan: array<u32>;
@group(0) @binding(2) var<storage, read> f_start: array<u32>;
@group(0) @binding(3) var<storage, read> f_result: array<u32>;
@group(0) @binding(4) var<storage, read_write> offsets: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
__INDEX__
  offsets[i] = 0u;
  if (lengths[i] == 0u) { return; }
  let f = find_owner(i);
  let base = f_start[f];
  let n = f_result[f * 8u + 5u];
  if (f_result[f * 8u + 7u] != 1u || i < base || i - base >= n) { return; }
  let base_prefix = scan[base] - lengths[base];
  let exclusive = scan[i] - lengths[i];
  offsets[i] = exclusive - base_prefix;
}
""".replace("__INDEX__", index)


def totals_shader(reverse: bool = False) -> str:
    """Per function: total expression bytes and the global byte base.

    ``totals[f]`` is the sum of the function's instruction lengths.
    ``bases[f]`` is the exclusive prefix sum of all instruction lengths before
    the function's first postorder slot, i.e. the global byte offset where
    the function's expression bytes start in the concatenated GPU byte stream.
    """
    index = _function_index("totals", reverse)
    return _HELPERS + """
@group(0) @binding(0) var<storage, read> lengths: array<u32>;
@group(0) @binding(1) var<storage, read> scan: array<u32>;
@group(0) @binding(2) var<storage, read> f_start: array<u32>;
@group(0) @binding(3) var<storage, read> f_result: array<u32>;
@group(0) @binding(4) var<storage, read_write> totals: array<u32>;
@group(0) @binding(5) var<storage, read_write> bases: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
__INDEX__
  var total = 0u;
  var base_bytes = 0u;
  let n = f_result[f * 8u + 5u];
  if (f_result[f * 8u + 7u] == 1u && n > 0u) {
    let base = f_start[f];
    let last = base + n - 1u;
    let base_prefix = scan[base] - lengths[base];
    total = scan[last] - base_prefix;
    base_bytes = base_prefix;
  }
  totals[f] = total;
  bases[f] = base_bytes;
}
""".replace("__INDEX__", index)


def bytes_shader(reverse: bool = False) -> str:
    """Emit the actual instruction bytes of each postorder slot.

    ``bytes`` is a flat u32 array holding one byte value (0..255) per element
    at the global exclusive prefix offset ``scan[i] - lengths[i]``.  i32.const
    writes opcode 0x41 followed by the SLEB128 continuation bytes of the u32
    bit pattern read as i32; local.get writes opcode 0x20 followed by the
    ULEB128 continuation bytes of the argument index; i32.add / i32.mul write
    their single opcode byte.  Slots that are not valid lowered IR nodes write
    nothing (the buffer is zero-filled by the host before dispatch).
    """
    index = _slot_index("lengths", reverse)
    return _HELPERS + """
@group(0) @binding(0) var<storage, read> ops: array<WasmOp>;
@group(0) @binding(1) var<storage, read> lengths: array<u32>;
@group(0) @binding(2) var<storage, read> scan: array<u32>;
@group(0) @binding(3) var<storage, read> f_start: array<u32>;
@group(0) @binding(4) var<storage, read> f_result: array<u32>;
@group(0) @binding(5) var<storage, read_write> bytes: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
__INDEX__
  let length = lengths[i];
  if (length == 0u) { return; }
  let f = find_owner(i);
  let base = f_start[f];
  let n = f_result[f * 8u + 5u];
  if (f_result[f * 8u + 7u] != 1u || i < base || i - base >= n) { return; }
  let op = ops[i];
  if (op.state != 1u || op.length != length) { return; }
  // Exclusive prefix over the whole stream: all slots before i, including
  // earlier functions and zero-length non-IR slots.
  let off = scan[i] - length;
  if (op.opcode == 65u) {
    bytes[off] = 65u;
    var v = bitcast<i32>(op.imm);
    var k = 0u;
    loop {
      let b = bitcast<u32>(v & 127);
      v = v >> 7u;
      let sign_set = (b & 64u) != 0u;
      if ((v == 0 && !sign_set) || (v == -1 && sign_set)) {
        bytes[off + 1u + k] = b;
        break;
      }
      bytes[off + 1u + k] = b | 128u;
      k += 1u;
    }
  } else if (op.opcode == 32u) {
    bytes[off] = 32u;
    var u = op.imm;
    var k = 0u;
    loop {
      let b = u & 127u;
      u = u >> 7u;
      if (u == 0u) {
        bytes[off + 1u + k] = b;
        break;
      }
      bytes[off + 1u + k] = b | 128u;
      k += 1u;
    }
  } else {
    bytes[off] = op.opcode;
  }
}
""".replace("__INDEX__", index)


# ===========================================================================
# CPU reference path (no wgpu / numpy needed)
# ===========================================================================


def uleb32(value: int) -> bytes:
    """Unsigned LEB128 of a u32 (reference encoder)."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0xFFFFFFFF:
        raise ValueError(f"uleb32 expects a u32 integer, got {value!r}")
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def sleb32(value: int) -> bytes:
    """Signed LEB128 of a u32 bit pattern interpreted as i32.

    ``0xFFFFFFFF`` is ``-1`` and encodes as one byte ``7f``; ``0x80000000`` is
    ``-2**31`` and encodes as five bytes.  This is the same termination rule
    as ``targets.wasm.sleb`` and the WGSL ``sleb32_len`` helper.
    """
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0xFFFFFFFF:
        raise ValueError(f"sleb32 expects a u32 bit pattern, got {value!r}")
    signed = value - 2**32 if value >= 2**31 else value
    out = bytearray()
    while True:
        byte = signed & 0x7F
        signed >>= 7
        if (signed == 0 and not (byte & 0x40)) or (signed == -1 and (byte & 0x40)):
            out.append(byte)
            return bytes(out)
        out.append(byte | 0x80)


def encode_instruction(opcode: int, imm: int = 0) -> bytes:
    """Encode one lowered instruction (opcode + its immediate bytes)."""
    if opcode == OP_I32_CONST:
        return bytes([OP_I32_CONST]) + sleb32(imm)
    if opcode == OP_LOCAL_GET:
        return bytes([OP_LOCAL_GET]) + uleb32(imm)
    if opcode in (OP_I32_ADD, OP_I32_MUL):
        return bytes([opcode])
    raise ValueError(f"unsupported Wasm opcode for the contract-1.0 subset: {opcode!r}")


def _section(section_id: int, payload: bytes) -> bytes:
    return bytes([section_id]) + uleb32(len(payload)) + payload


def _vec(items: list[bytes]) -> bytes:
    return uleb32(len(items)) + b"".join(items)


def _name(text: str) -> bytes:
    raw = text.encode("utf-8")
    return uleb32(len(raw)) + raw


def assemble_module(functions: list[dict]) -> bytes:
    """CPU framing of a complete Wasm 1.0 module around expression bytes.

    ``functions`` is a declaration-ordered list of ``{"name": str,
    "expr_bytes": bytes}`` where ``expr_bytes`` is the already encoded
    expression instruction stream (in the GPU path these bytes are read back
    from the GPU byte buffer).  Every function gets the shared type
    ``(i32) -> i32``, one page of linear memory is exported as ``memory``
    (``$memory`` if a function is named ``memory``), and the function is
    exported under its IR name.  The locals declaration ``0x00`` and the
    ``end`` opcode ``0x0B`` are added here by the CPU framing.
    """
    if not isinstance(functions, list):
        raise TypeError("assemble_module expects a list of function parts")
    names: list[str] = []
    bodies: list[bytes] = []
    for index, part in enumerate(functions):
        if not isinstance(part, dict) or "name" not in part or "expr_bytes" not in part:
            raise ValueError(f"function part {index} must have 'name' and 'expr_bytes'")
        name = part["name"]
        expr = part["expr_bytes"]
        if not isinstance(name, str) or not name:
            raise ValueError(f"function part {index}: name must be a non-empty string")
        if not isinstance(expr, (bytes, bytearray)):
            raise ValueError(f"function part {index}: expr_bytes must be bytes")
        if name in names:
            raise ValueError(f"duplicate function name in module: {name!r}")
        names.append(name)
        bodies.append(uleb32(len(expr) + 2) + b"\x00" + bytes(expr) + bytes([OP_END]))
    type_sec = _section(1, _vec([b"\x60" + _vec([bytes([I32_TYPE])]) + _vec([bytes([I32_TYPE])])]))
    func_sec = _section(3, _vec([uleb32(0) for _ in names]))
    mem_sec = _section(5, _vec([b"\x00" + uleb32(1)]))
    mem_name = "$memory" if "memory" in names else "memory"
    exports = [_name(name) + b"\x00" + uleb32(index) for index, name in enumerate(names)]
    exports.append(_name(mem_name) + b"\x02" + uleb32(0))
    export_sec = _section(7, _vec(exports))
    code_sec = _section(10, _vec(bodies))
    return (
        b"\x00asm" + b"\x01\x00\x00\x00"
        + type_sec + func_sec + mem_sec + export_sec + code_sec
    )


def reference_instructions(body: Any) -> list[tuple[int, int]]:
    """Iterative postorder lowering of one contract-1.0 expression.

    Returns ``(opcode, imm)`` pairs in left-to-right postorder (operands
    before operator).  Sharing in the nested list is expanded into repeated
    instructions, exactly like ``targets.wasm._emit_expr``.  No Python
    recursion is used.
    """
    out: list[tuple[int, int]] = []
    stack: list[tuple[Any, bool]] = [(body, False)]
    while stack:
        node, expanded = stack.pop()
        if not isinstance(node, (list, tuple)) or len(node) == 0:
            raise ValueError(f"malformed contract IR expression: {node!r}")
        head = node[0]
        if head == "lit":
            if len(node) != 3 or node[1] != 1 or isinstance(node[2], bool) or not isinstance(node[2], int) or not 0 <= node[2] <= 0xFFFFFFFF:
                raise ValueError(f"malformed u32 literal: {node!r}")
            out.append((OP_I32_CONST, node[2]))
            continue
        if head == "arg":
            if len(node) != 3 or node[1] != 1 or isinstance(node[2], bool) or node[2] != 0:
                raise ValueError(f"malformed contract argument: {node!r}")
            out.append((OP_LOCAL_GET, 0))
            continue
        if head not in (1, 2) or len(node) != 4 or node[1] != 1:
            raise ValueError(f"unsupported contract IR node: {node!r}")
        if not expanded:
            stack.append((node, True))
            stack.append((node[3], False))
            stack.append((node[2], False))
            continue
        out.append((OP_I32_ADD if head == 1 else OP_I32_MUL, 0))
    return out


def reference_expr_bytes(body: Any) -> bytes:
    """CPU reference encoding of one expression's Wasm instruction bytes."""
    return b"".join(encode_instruction(opcode, imm) for opcode, imm in reference_instructions(body))


def reference_module_from_ir(functions: Any) -> bytes:
    """CPU reference: contract IR function(s) -> complete Wasm module bytes."""
    if isinstance(functions, dict):
        functions = [functions]
    if not isinstance(functions, (list, tuple)):
        raise TypeError("reference_module_from_ir expects a contract IR function or list of functions")
    parts: list[dict] = []
    for index, fn in enumerate(functions):
        if not isinstance(fn, dict) or "name" not in fn or "body" not in fn:
            raise ValueError(f"function {index} must be a contract IR dict with name/body")
        parts.append({"name": fn["name"], "expr_bytes": reference_expr_bytes(fn["body"])})
    return assemble_module(parts)


def _default_rules() -> dict:
    root = Path(__file__).resolve().parents[2]
    return json.loads((root / "frontend" / "fixtures" / "v1_rules.json").read_text(encoding="utf-8"))


def reference_module(source: str, rules: dict | None = None) -> bytes:
    """GPU-free CPU reference runner: fool source -> Wasm module bytes.

    Uses the CPU frontend (``frontend.analyze``) for lexing/parsing/typing and
    then the reference encoder above.  It never imports wgpu or the GPU
    compiler.  A document with error diagnostics raises ``ValueError``.
    """
    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from frontend import analyze as cpu_analyze  # local import: CPU-only path

    if rules is None:
        rules = _default_rules()
    result = cpu_analyze(source, rules)
    errors = [d for d in result["diagnostics"] if d.get("severity") == "error"]
    if errors:
        raise ValueError(f"source has diagnostics: {errors}")
    return reference_module_from_ir(result["ir"])


def main(argv: list[str] | None = None) -> int:
    """GPU-free reproducible runner: ``python -m gpu.compiler.wasm_wgsl``.

    Reads fool source from SOURCE or stdin, compiles it with the CPU frontend
    and emits the Wasm module bytes to ``--out`` or stdout.  This is the CPU
    reference path; the real-GPU path is ``gpu.compiler.wasm_plan``.
    """
    parser = argparse.ArgumentParser(
        prog="python -m gpu.compiler.wasm_wgsl",
        description="CPU reference runner: fool source -> Wasm module bytes (no GPU required)",
    )
    parser.add_argument("source", nargs="?", help="fool source text; omitted means stdin")
    parser.add_argument("--out", help="write module bytes to this file instead of stdout")
    parser.add_argument("--rules", help="JSON rules file (default: frontend/fixtures/v1_rules.json)")
    args = parser.parse_args(argv)
    text = args.source if args.source is not None else sys.stdin.read()
    rules = json.loads(Path(args.rules).read_text(encoding="utf-8")) if args.rules else None
    try:
        module = reference_module(text, rules)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.out:
        Path(args.out).write_bytes(module)
    else:
        sys.stdout.buffer.write(module)
        sys.stdout.buffer.flush()
    print(
        f"cpu-reference module: {len(module)} bytes sha256={hashlib.sha256(module).hexdigest()}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - manual runner
    raise SystemExit(main())
