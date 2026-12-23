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

Module framing on the GPU
-------------------------
The expression instruction bytes are produced by ``wasm_bytes`` on the GPU.
The surrounding Wasm module is *also* written on the GPU by the
``wasm_frame_*`` kernels further down this file: magic/version, the
type/memory sections, every section id with its ULEB payload length and vector
count, function-section entries, export entries (ULEB name length, raw UTF-8
name bytes, kind byte, ULEB index), the ``memory``/``$memory`` export entry,
the per-function code-body length ULEB, the ``locals`` declaration ``0x00``,
a GPU-side copy of the GPU-emitted expression bytes and the ``end`` opcode
``0x0B``.  The host only reads the resulting module byte buffer back; it does
not assemble, patch or re-encode any module byte.  ``engine.wasm_plan``
reports this in ``gpu_computed`` / ``cpu_computed``.

The same module also contains a pure-Python CPU reference path used for
independent comparison and GPU-free reproduction
(``uleb32``, ``sleb32``, ``encode_instruction``, ``assemble_module``,
``reference_module_from_ir``, ``reference_module``) and a GPU-free runner
(``python -m gpu.compiler.wasm_wgsl``) so the Wasm bytes can be reproduced
without wgpu.  The reference path is independent of the WGSL kernels: it
walks the contract IR on the CPU.  The GPU path never calls
``assemble_module``.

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

_LEB_HELPERS = """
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
"""

# Extra helper for the lowering kernels that map a slot to its function.
_HELPERS = _LEB_HELPERS + """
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
    the function's Wasm code body (after the locals declaration, which
    ``wasm_frame_bodies`` writes on the GPU).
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
# GPU Wasm module framing
# ===========================================================================
#
# The original GPU backend stopped at the expression instruction bytes and
# let the host wrap them into a Wasm module.  The kernels below move the whole
# module frame onto the GPU as well:
#
#   * ``wasm_frame_sizes``           per function: ULEB-prefixed body entry
#                                    length and export entry length;
#   * ``scan_u32_*`` (existing)      inclusive prefix sums over the functions;
#   * ``wasm_frame_plan``            single invocation: section payload and
#                                    ULEB section sizes, module offsets,
#                                    magic/version, type/memory sections,
#                                    section headers, the memory export entry
#                                    (``memory`` / ``$memory``) and the
#                                    module size, all written as bytes;
#   * ``wasm_frame_function_section`` per function: its function-section entry
#                                    (ULEB type index 0);
#   * ``wasm_frame_exports``         per function: ULEB export-name length,
#                                    raw UTF-8 name bytes, kind 0x00 and ULEB
#                                    function index;
#   * ``wasm_frame_bodies``          per function: ULEB body length, locals
#                                    declaration 0x00, a GPU-side copy of the
#                                    GPU-emitted expression bytes and the
#                                    ``end`` opcode 0x0B.
#
# Every byte of the returned module is therefore written by a compute shader
# into one flat u32-per-byte buffer; the host only reads that buffer back.
# The only host-side value is the module length reported by
# ``wasm_frame_plan`` in ``frame_info[0]``.

# Offsets of the fields written by ``wasm_frame_plan`` into ``frame_info``.
FRAME_MODULE_SIZE = 0
FRAME_TYPE_OFFSET = 1
FRAME_FUNC_OFFSET = 2
FRAME_MEM_OFFSET = 3
FRAME_EXPORT_OFFSET = 4
FRAME_CODE_OFFSET = 5
FRAME_FUNC_ENTRIES_START = 6
FRAME_EXPORT_ENTRIES_START = 7
FRAME_BODY_ENTRIES_START = 8
FRAME_INFO_FIELDS = 16


def frame_sizes_shader(reverse: bool = False) -> str:
    """Per function: byte length of its code/export entries incl. ULEB prefixes."""
    index = _function_index("totals", reverse)
    return _LEB_HELPERS + """
@group(0) @binding(0) var<storage, read> totals: array<u32>;
@group(0) @binding(1) var<storage, read> f_result: array<u32>;
@group(0) @binding(2) var<storage, read_write> body_entry_len: array<u32>;
@group(0) @binding(3) var<storage, read_write> export_entry_len: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
__INDEX__
  let name_start = f_result[f * 8u + 0u];
  let name_end = f_result[f * 8u + 1u];
  let name_len = name_end - name_start;
  // Code body = locals declaration (1 byte) + expression bytes + end (1 byte).
  let body_len = totals[f] + 2u;
  body_entry_len[f] = uleb32_len(body_len) + body_len;
  // Function export = ULEB(name len) + name + kind byte + ULEB(function index).
  export_entry_len[f] = uleb32_len(name_len) + name_len + 1u + uleb32_len(f);
}
""".replace("__INDEX__", index)


def frame_plan_shader(reverse: bool = False) -> str:
    """Single invocation: module layout, section lengths/headers and memory export.

    ``body_prefix`` and ``export_prefix`` are the inclusive u32 prefix sums of
    the per-function entry lengths computed by ``wasm_frame_sizes``; their
    last elements are the totals.  This kernel writes the fixed module bytes
    (magic/version, type section, memory section), every section header with
    its ULEB payload length and vector count, the memory export entry and the
    layout record ``frame_info``.  ``reverse`` is accepted for pipeline-name
    symmetry; the kernel has a single invocation and is order independent.
    """
    return _LEB_HELPERS + """
@group(0) @binding(0) var<storage, read> body_prefix: array<u32>;
@group(0) @binding(1) var<storage, read> export_prefix: array<u32>;
@group(0) @binding(2) var<storage, read> f_result: array<u32>;
@group(0) @binding(3) var<storage, read> src: array<u32>;
@group(0) @binding(4) var<storage, read_write> module_bytes: array<u32>;
@group(0) @binding(5) var<storage, read_write> frame_info: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x != 0u) { return; }
  let F = arrayLength(&body_prefix);
  // A function literally named "memory" would collide with the memory export,
  // so the memory object is exported as "$memory" in that case (same rule as
  // the CPU reference framing).
  var has_memory = false;
  for (var f = 0u; f < F; f += 1u) {
    let ns = f_result[f * 8u + 0u];
    let ne = f_result[f * 8u + 1u];
    if (ne - ns == 6u) {
      if (src[ns] == 109u && src[ns + 1u] == 101u && src[ns + 2u] == 109u
          && src[ns + 3u] == 111u && src[ns + 4u] == 114u && src[ns + 5u] == 121u) {
        has_memory = true;
      }
    }
  }
  let mem_len = select(6u, 7u, has_memory);
  // Memory export entry: ULEB(mem name len) + name + kind 0x02 + ULEB(0).
  let mem_entry_len = uleb32_len(mem_len) + mem_len + 2u;
  let body_entry_total = body_prefix[F - 1u];
  let export_entry_total = export_prefix[F - 1u];

  // Payload lengths (bytes after each section's id + ULEB length).
  let func_payload_len = uleb32_len(F) + F;
  let export_payload_len = uleb32_len(F + 1u) + export_entry_total + mem_entry_len;
  let code_payload_len = uleb32_len(F) + body_entry_total;
  // Type section: vec(1) functype(0x60, vec(1) i32, vec(1) i32) = 6 bytes.
  // Memory section: vec(1) limits(flags 0, min 1) = 3 bytes.
  let type_size = 1u + uleb32_len(6u) + 6u;
  let func_size = 1u + uleb32_len(func_payload_len) + func_payload_len;
  let mem_size = 1u + uleb32_len(3u) + 3u;
  let export_size = 1u + uleb32_len(export_payload_len) + export_payload_len;
  let code_size = 1u + uleb32_len(code_payload_len) + code_payload_len;

  let type_off = 8u;
  let func_off = type_off + type_size;
  let mem_off = func_off + func_size;
  let export_off = mem_off + mem_size;
  let code_off = export_off + export_size;
  let module_size = code_off + code_size;

  // ---- magic + version -------------------------------------------------
  module_bytes[0] = 0u;
  module_bytes[1] = 97u;
  module_bytes[2] = 115u;
  module_bytes[3] = 109u;
  module_bytes[4] = 1u;
  module_bytes[5] = 0u;
  module_bytes[6] = 0u;
  module_bytes[7] = 0u;

  // ---- type section: 01 06 01 60 01 7f 01 7f ----------------------------
  var p = type_off;
  module_bytes[p] = 1u;
  module_bytes[p + 1u] = 6u;
  module_bytes[p + 2u] = 1u;
  module_bytes[p + 3u] = 96u;
  module_bytes[p + 4u] = 1u;
  module_bytes[p + 5u] = 127u;
  module_bytes[p + 6u] = 1u;
  module_bytes[p + 7u] = 127u;

  // ---- function section header: id 3, ULEB payload len, vec count F -----
  p = func_off;
  module_bytes[p] = 3u;
  p += 1u;
  var u1 = func_payload_len;
  var k1 = 0u;
  loop {
    let b = u1 & 127u;
    u1 = u1 >> 7u;
    if (u1 == 0u) { module_bytes[p + k1] = b; k1 += 1u; break; }
    module_bytes[p + k1] = b | 128u;
    k1 += 1u;
  }
  p += k1;
  var u2 = F;
  var k2 = 0u;
  loop {
    let b = u2 & 127u;
    u2 = u2 >> 7u;
    if (u2 == 0u) { module_bytes[p + k2] = b; k2 += 1u; break; }
    module_bytes[p + k2] = b | 128u;
    k2 += 1u;
  }
  p += k2;
  let func_entries_start = p;

  // ---- memory section: 05 03 01 00 01 -----------------------------------
  module_bytes[mem_off] = 5u;
  module_bytes[mem_off + 1u] = 3u;
  module_bytes[mem_off + 2u] = 1u;
  module_bytes[mem_off + 3u] = 0u;
  module_bytes[mem_off + 4u] = 1u;

  // ---- export section header: id 7, ULEB payload len, vec count F+1 -----
  p = export_off;
  module_bytes[p] = 7u;
  p += 1u;
  var u3 = export_payload_len;
  var k3 = 0u;
  loop {
    let b = u3 & 127u;
    u3 = u3 >> 7u;
    if (u3 == 0u) { module_bytes[p + k3] = b; k3 += 1u; break; }
    module_bytes[p + k3] = b | 128u;
    k3 += 1u;
  }
  p += k3;
  var u4 = F + 1u;
  var k4 = 0u;
  loop {
    let b = u4 & 127u;
    u4 = u4 >> 7u;
    if (u4 == 0u) { module_bytes[p + k4] = b; k4 += 1u; break; }
    module_bytes[p + k4] = b | 128u;
    k4 += 1u;
  }
  p += k4;
  let export_entries_start = p;

  // ---- code section header: id 10, ULEB payload len, vec count F ---------
  p = code_off;
  module_bytes[p] = 10u;
  p += 1u;
  var u5 = code_payload_len;
  var k5 = 0u;
  loop {
    let b = u5 & 127u;
    u5 = u5 >> 7u;
    if (u5 == 0u) { module_bytes[p + k5] = b; k5 += 1u; break; }
    module_bytes[p + k5] = b | 128u;
    k5 += 1u;
  }
  p += k5;
  var u6 = F;
  var k6 = 0u;
  loop {
    let b = u6 & 127u;
    u6 = u6 >> 7u;
    if (u6 == 0u) { module_bytes[p + k6] = b; k6 += 1u; break; }
    module_bytes[p + k6] = b | 128u;
    k6 += 1u;
  }
  p += k6;
  let body_entries_start = p;

  // ---- memory export entry (after all function exports) ------------------
  var q = export_entries_start + export_entry_total;
  var u7 = mem_len;
  var k7 = 0u;
  loop {
    let b = u7 & 127u;
    u7 = u7 >> 7u;
    if (u7 == 0u) { module_bytes[q + k7] = b; k7 += 1u; break; }
    module_bytes[q + k7] = b | 128u;
    k7 += 1u;
  }
  q += k7;
  if (has_memory) {
    module_bytes[q] = 36u;
    module_bytes[q + 1u] = 109u;
    module_bytes[q + 2u] = 101u;
    module_bytes[q + 3u] = 109u;
    module_bytes[q + 4u] = 111u;
    module_bytes[q + 5u] = 114u;
    module_bytes[q + 6u] = 121u;
  } else {
    module_bytes[q] = 109u;
    module_bytes[q + 1u] = 101u;
    module_bytes[q + 2u] = 109u;
    module_bytes[q + 3u] = 111u;
    module_bytes[q + 4u] = 114u;
    module_bytes[q + 5u] = 121u;
  }
  q += mem_len;
  module_bytes[q] = 2u;
  module_bytes[q + 1u] = 0u;

  frame_info[0] = module_size;
  frame_info[1] = type_off;
  frame_info[2] = func_off;
  frame_info[3] = mem_off;
  frame_info[4] = export_off;
  frame_info[5] = code_off;
  frame_info[6] = func_entries_start;
  frame_info[7] = export_entries_start;
  frame_info[8] = body_entries_start;
}
"""


def frame_function_section_shader(reverse: bool = False) -> str:
    """Per function: one function-section entry (ULEB type index 0)."""
    index = _function_index("totals", reverse)
    return _LEB_HELPERS + """
@group(0) @binding(0) var<storage, read> totals: array<u32>;
@group(0) @binding(1) var<storage, read> frame_info: array<u32>;
@group(0) @binding(2) var<storage, read_write> module_bytes: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
__INDEX__
  // Every function shares type index 0, whose ULEB128 encoding is one byte.
  module_bytes[frame_info[6] + f] = 0u;
}
""".replace("__INDEX__", index)


def frame_exports_shader(reverse: bool = False) -> str:
    """Per function: export entry = ULEB(name len) + name + kind + ULEB(index)."""
    index = _function_index("totals", reverse)
    return _LEB_HELPERS + """
@group(0) @binding(0) var<storage, read> totals: array<u32>;
@group(0) @binding(1) var<storage, read> f_result: array<u32>;
@group(0) @binding(2) var<storage, read> src: array<u32>;
@group(0) @binding(3) var<storage, read> export_prefix: array<u32>;
@group(0) @binding(4) var<storage, read> frame_info: array<u32>;
@group(0) @binding(5) var<storage, read_write> module_bytes: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
__INDEX__
  var off = frame_info[7];
  if (f > 0u) { off += export_prefix[f - 1u]; }
  let ns = f_result[f * 8u + 0u];
  let name_len = f_result[f * 8u + 1u] - ns;
  // ULEB128 export-name byte length.
  var u1 = name_len;
  var k1 = 0u;
  loop {
    let b = u1 & 127u;
    u1 = u1 >> 7u;
    if (u1 == 0u) { module_bytes[off + k1] = b; k1 += 1u; break; }
    module_bytes[off + k1] = b | 128u;
    k1 += 1u;
  }
  off += k1;
  // Raw UTF-8 export-name bytes, straight from the uploaded source buffer.
  for (var j = 0u; j < name_len; j += 1u) {
    module_bytes[off + j] = src[ns + j];
  }
  off += name_len;
  // Export kind: function.
  module_bytes[off] = 0u;
  off += 1u;
  // ULEB128 export index (= function index in declaration order).
  var u2 = f;
  var k2 = 0u;
  loop {
    let b = u2 & 127u;
    u2 = u2 >> 7u;
    if (u2 == 0u) { module_bytes[off + k2] = b; k2 += 1u; break; }
    module_bytes[off + k2] = b | 128u;
    k2 += 1u;
  }
}
""".replace("__INDEX__", index)


def frame_bodies_shader(reverse: bool = False) -> str:
    """Per function: ULEB body length, locals 0x00, GPU expr bytes, end 0x0B."""
    index = _function_index("totals", reverse)
    return _LEB_HELPERS + """
@group(0) @binding(0) var<storage, read> totals: array<u32>;
@group(0) @binding(1) var<storage, read> bases: array<u32>;
@group(0) @binding(2) var<storage, read> body_prefix: array<u32>;
@group(0) @binding(3) var<storage, read> frame_info: array<u32>;
@group(0) @binding(4) var<storage, read> expr_bytes: array<u32>;
@group(0) @binding(5) var<storage, read_write> module_bytes: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
__INDEX__
  var off = frame_info[8];
  if (f > 0u) { off += body_prefix[f - 1u]; }
  let expr_size = totals[f];
  let body_len = expr_size + 2u;
  // ULEB128 code-body byte length.
  var u1 = body_len;
  var k1 = 0u;
  loop {
    let b = u1 & 127u;
    u1 = u1 >> 7u;
    if (u1 == 0u) { module_bytes[off + k1] = b; k1 += 1u; break; }
    module_bytes[off + k1] = b | 128u;
    k1 += 1u;
  }
  off += k1;
  // Locals declaration: zero local groups (the parameter is implicit).
  module_bytes[off] = 0u;
  off += 1u;
  // Copy the expression bytes that wasm_bytes already emitted on the GPU.
  let gbase = bases[f];
  for (var j = 0u; j < expr_size; j += 1u) {
    module_bytes[off + j] = expr_bytes[gbase + j];
  }
  off += expr_size;
  // end opcode.
  module_bytes[off] = 11u;
}
""".replace("__INDEX__", index)


# ===========================================================================
# Draft 11: GPU Wasm backend for the typed control-flow instruction plan
# ===========================================================================
#
# The GPU control frontend (``gpu.compiler.control_ir``) returns a typed
# Wasm-style instruction plan::
#
#     {"functions": [{"name": str, "param_count": u32, "param_names": [str],
#                     "local_count": u32, "instructions": [{"op": u8, "imm": u32}]}]}
#
# All parameters and locals are i32 (the plan is a Wasm 1.0 subset where u32
# values are represented by their i32 bit pattern).  Every function has one
# result i32 and its instruction list ends with ``end`` (0x0B).  The kernels
# below turn that plan into a complete Wasm 1.0 module entirely on the GPU:
#
#   * ``control_ops``           per instruction: validates the opcode and
#                               computes the instruction byte length
#                               (ULEB for local/br immediates, SLEB for
#                               i32.const, 1 or 2 bytes for the rest);
#   * ``scan_u32_*`` (existing) inclusive Hillis-Steele prefix sum of lengths;
#   * ``control_offsets``       per instruction: global exclusive byte offset
#                               in the flat instruction byte stream;
#   * ``control_totals``        per function: instruction byte total and byte
#                               base, plus the full code body length including
#                               the locals declaration (one i32 local group,
#                               or zero groups when the function has no
#                               additional locals);
#   * ``control_bytes``         per instruction: opcode and immediate bytes;
#   * ``control_frame_plan``    single invocation: magic/version, type
#                               section (shared (i32 x P)->(i32) signature),
#                               function section header, memory section,
#                               export header, code section header, memory
#                               export entry, module size and section offsets;
#   * ``control_frame_functions`` per function: function-section type index,
#                               export entry (name length ULEB, raw UTF-8 name
#                               bytes, kind 0x00, index ULEB), code body length
#                               ULEB and the locals declaration;
#   * ``control_frame_bodies``  per function: copies the GPU-emitted
#                               instruction bytes into the module buffer after
#                               the locals declaration.
#
# Host duties: upload the plan arrays (function metadata + instruction arrays
# produced by the GPU frontend), allocate buffers, dispatch, read back.

# Draft 11 control opcodes (Wasm 1.0).
CTRL_OP_UNREACHABLE = 0x00
CTRL_OP_BLOCK = 0x02
CTRL_OP_LOOP = 0x03
CTRL_OP_IF = 0x04
CTRL_OP_ELSE = 0x05
CTRL_OP_END = 0x0B
CTRL_OP_BR = 0x0C
CTRL_OP_BR_IF = 0x0D
CTRL_OP_RETURN = 0x0F
CTRL_OP_LOCAL_GET = 0x20
CTRL_OP_LOCAL_SET = 0x21
CTRL_OP_LOCAL_TEE = 0x22
CTRL_OP_I32_CONST = 0x41
CTRL_OP_I32_EQZ = 0x45
CTRL_OP_I32_EQ = 0x46
CTRL_OP_I32_NE = 0x47
CTRL_OP_I32_LT_U = 0x49
CTRL_OP_I32_GT_U = 0x4B
CTRL_OP_I32_LE_U = 0x4D
CTRL_OP_I32_GE_S = 0x4E
CTRL_OP_I32_GE_U = 0x4F
CTRL_OP_I32_ADD = 0x6A
CTRL_OP_I32_SUB = 0x6B
CTRL_OP_I32_MUL = 0x6C
CTRL_OP_I32_AND = 0x71
CTRL_OP_I32_OR = 0x72
CTRL_OP_I32_SHL = 0x74
CTRL_OP_I32_SHR_U = 0x76

#: Opcodes that take no immediate and occupy exactly one byte.
CTRL_SINGLE_BYTE_OPS = frozenset({
    CTRL_OP_UNREACHABLE, CTRL_OP_ELSE, CTRL_OP_END, CTRL_OP_RETURN,
    CTRL_OP_I32_EQZ, CTRL_OP_I32_EQ, CTRL_OP_I32_NE, CTRL_OP_I32_LT_U,
    CTRL_OP_I32_GT_U, CTRL_OP_I32_LE_U, CTRL_OP_I32_GE_U,
    CTRL_OP_I32_ADD, CTRL_OP_I32_SUB, CTRL_OP_I32_MUL, CTRL_OP_I32_AND,
    CTRL_OP_I32_OR, CTRL_OP_I32_SHL, CTRL_OP_I32_SHR_U,
})
#: Block-type opcodes: one opcode byte followed by the block type byte 0x40
#: (empty result type; the typed plan carries no block result types).
CTRL_BLOCK_OPS = frozenset({CTRL_OP_BLOCK, CTRL_OP_LOOP, CTRL_OP_IF})
#: Opcodes with a ULEB128 local index immediate.
CTRL_LOCAL_OPS = frozenset({CTRL_OP_LOCAL_GET, CTRL_OP_LOCAL_SET, CTRL_OP_LOCAL_TEE})
#: Opcodes with a ULEB128 label depth immediate.
CTRL_LABEL_OPS = frozenset({CTRL_OP_BR, CTRL_OP_BR_IF})
#: Every opcode accepted by the Draft 11 control encoder.
CTRL_KNOWN_OPS = CTRL_SINGLE_BYTE_OPS | CTRL_BLOCK_OPS | CTRL_LOCAL_OPS | CTRL_LABEL_OPS | {CTRL_OP_I32_CONST}

CTRL_WORKGROUP_SIZE = 64
CTRL_BLOCK_TYPE_EMPTY = 0x40
#: Wasm 1.0 max function params for our shared type section (and the minimum).
CTRL_MAX_PARAMS = 32

# Layout of one function metadata row read by the control kernels (u32 each):
#   [0] name start (byte offset in the concatenated name buffer)
#   [1] name length (bytes)
#   [2] param_count
#   [3] local_count (params + lets/for vars; additional locals = local_count - param_count)
#   [4] instruction start (index in the flat instruction arrays)
#   [5] instruction count
#   [6] code body length (filled by control_totals)
#   [7] reserved
CTRL_FUNCTION_FIELDS = 8

# Layout of one instruction row read by the control kernels (u32 each):
#   [0] opcode (u8 value)
#   [1] imm (u32 bit pattern; for i32.const the signed i32 is bitcast)
#   [2] state (0 invalid, 1 ok)
#   [3] length (filled by control_ops)
CTRL_INSTRUCTION_FIELDS = 4
CTRL_STATE_NONE = 0
CTRL_STATE_OK = 1
CTRL_STATE_BAD_OPCODE = 2
CTRL_STATE_BAD_LOCAL = 3
CTRL_STATE_BAD_DEPTH = 4
CTRL_STATE_BAD_LIMIT = 5

# Offsets inside the ``control_frame_info`` buffer written by
# ``control_frame_plan``.
CFI_MODULE_SIZE = 0
CFI_TYPE_OFFSET = 1
CFI_FUNC_OFFSET = 2
CFI_MEM_OFFSET = 3
CFI_EXPORT_OFFSET = 4
CFI_CODE_OFFSET = 5
CFI_FUNC_ENTRIES_START = 6
CFI_EXPORT_ENTRIES_START = 7
CFI_BODY_ENTRIES_START = 8
CFI_TYPE_PAYLOAD_LEN = 9
CFI_EXPORT_PAYLOAD_LEN = 10
CFI_CODE_PAYLOAD_LEN = 11
CFI_FIELDS = 16

# WGSL helpers shared by the control kernels: ULEB/SLEB length + emission and
# a bounds-checked byte writer.
_CONTROL_HELPERS = """
fn c_uleb_len(v: u32) -> u32 {
  var x = v >> 7u;
  var n = 1u;
  loop {
    if (x == 0u) { break; }
    n += 1u;
    x = x >> 7u;
  }
  return n;
}

fn c_sleb_len(value: i32) -> u32 {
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

fn c_classify(op: u32) -> u32 {
  // 1: single byte, 2: block type 0x40, 3: ULEB local, 4: ULEB label,
  // 5: i32.const SLEB, 0: unknown.
  if (op == 0u || op == 5u || op == 11u || op == 15u
      || (op >= 69u && op <= 71u) || (op >= 73u && op <= 79u)
      || (op >= 106u && op <= 108u) || op == 113u || op == 114u
      || op == 116u || op == 118u) {
    return 1u;
  }
  if (op == 2u || op == 3u || op == 4u) { return 2u; }
  if (op >= 32u && op <= 34u) { return 3u; }
  if (op == 12u || op == 13u) { return 4u; }
  if (op == 65u) { return 5u; }
  return 0u;
}

"""


def control_ops_shader() -> str:
    """Per instruction: validate opcode/immediate and compute its byte length."""
    return _CONTROL_HELPERS + """
struct CtrlInstr { op: u32, imm: u32, state: u32, length: u32 };

@group(0) @binding(0) var<storage, read> instrs: array<CtrlInstr>;
@group(0) @binding(1) var<storage, read> funcs: array<u32>;
@group(0) @binding(2) var<storage, read_write> ops_out: array<CtrlInstr>;
@group(0) @binding(3) var<storage, read_write> lengths_a: array<u32>;
@group(0) @binding(4) var<storage, read_write> lengths_src: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let i = gid.x;
  if (i >= arrayLength(&lengths_a)) { return; }
  var out = CtrlInstr(0u, 0u, 0u, 0u);
  if (i < arrayLength(&instrs)) {
    let ins = instrs[i];
    let cls = c_classify(ins.op);
    if (cls == 0u) {
      out = CtrlInstr(ins.op, ins.imm, 2u, 0u);
    } else if (cls == 1u) {
      out = CtrlInstr(ins.op, ins.imm, 1u, 1u);
    } else if (cls == 2u) {
      out = CtrlInstr(ins.op, 64u, 1u, 2u);
    } else if (cls == 3u) {
      out = CtrlInstr(ins.op, ins.imm, 1u, 1u + c_uleb_len(ins.imm));
    } else if (cls == 4u) {
      out = CtrlInstr(ins.op, ins.imm, 1u, 1u + c_uleb_len(ins.imm));
    } else {
      out = CtrlInstr(ins.op, ins.imm, 1u, 1u + c_sleb_len(bitcast<i32>(ins.imm)));
    }
  }
  ops_out[i] = out;
  lengths_a[i] = out.length;
  lengths_src[i] = out.length;
}
"""


def control_offsets_shader() -> str:
    """Per instruction: global exclusive byte offset from the inclusive scan."""
    return _CONTROL_HELPERS + """
@group(0) @binding(0) var<storage, read> lengths_src: array<u32>;
@group(0) @binding(1) var<storage, read> scan: array<u32>;
@group(0) @binding(2) var<storage, read_write> offsets: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let i = gid.x;
  if (i >= arrayLength(&offsets)) { return; }
  let len = lengths_src[i];
  if (len == 0u) {
    offsets[i] = 0u;
    return;
  }
  offsets[i] = scan[i] - len;
}
"""


def control_totals_shader() -> str:
    """Per function: instruction byte total, byte base, body length, entry length.

    ``funcs`` is the flat metadata array (CTRL_FUNCTION_FIELDS u32 per
    function).  ``total`` and ``base`` are the instruction byte total and the
    global byte base of the first instruction (both from the inclusive scan
    over the instruction lengths).  ``body_len`` includes the locals
    declaration: ``1 + 1 + 1 = 3`` bytes for a function with additional
    locals (one local group: count, i32) or one byte for none; the
    instruction bytes and the final ``end`` follow.
    """
    return _CONTROL_HELPERS + """
@group(0) @binding(0) var<storage, read> funcs: array<u32>;
@group(0) @binding(1) var<storage, read> scan: array<u32>;
@group(0) @binding(2) var<storage, read> lengths_src: array<u32>;
@group(0) @binding(3) var<storage, read_write> totals: array<u32>;
@group(0) @binding(4) var<storage, read_write> bases: array<u32>;
@group(0) @binding(5) var<storage, read_write> body_lens: array<u32>;
@group(0) @binding(6) var<storage, read_write> body_entries: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let f = gid.x;
  if (f >= arrayLength(&totals)) { return; }
  let start = funcs[f * 8u + 4u];
  let count = funcs[f * 8u + 5u];
  var total = 0u;
  var base_bytes = 0u;
  if (count > 0u) {
    let last = start + count - 1u;
    let base_prefix = scan[start] - lengths_src[start];
    total = scan[last] - base_prefix;
    base_bytes = base_prefix;
  }
  let param_count = funcs[f * 8u + 2u];
  let local_count = funcs[f * 8u + 3u];
  let extra = local_count - param_count;
  let locals_decl_len = select(1u, 2u + c_uleb_len(extra), extra > 0u);
  let body_len = locals_decl_len + total;
  totals[f] = total;
  bases[f] = base_bytes;
  body_lens[f] = body_len;
  body_entries[f] = c_uleb_len(body_len) + body_len;
}
"""


def control_bytes_shader() -> str:
    """Per instruction: write opcode + immediate bytes at the global offset."""
    return _CONTROL_HELPERS + """
struct CtrlInstr { op: u32, imm: u32, state: u32, length: u32 };

@group(0) @binding(0) var<storage, read> ops_in: array<CtrlInstr>;
@group(0) @binding(1) var<storage, read> lengths_src: array<u32>;
@group(0) @binding(2) var<storage, read> offsets: array<u32>;
@group(0) @binding(3) var<storage, read_write> bytes: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let i = gid.x;
  if (i >= arrayLength(&lengths_src)) { return; }
  let len = lengths_src[i];
  if (len == 0u) { return; }
  let op = ops_in[i];
  if (op.state != 1u) { return; }
  let off = offsets[i];
  bytes[off] = op.op;
  let cls = c_classify(op.op);
  if (cls == 2u) {
    bytes[off + 1u] = 64u;
  } else if (cls == 3u || cls == 4u) {
    var u = op.imm;
    var k = 0u;
    loop {
      let b = u & 127u;
      u = u >> 7u;
      if (u == 0u) { bytes[off + 1u + k] = b; break; }
      bytes[off + 1u + k] = b | 128u;
      k += 1u;
    }
  } else if (cls == 5u) {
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
  }
}
"""


def control_frame_plan_shader() -> str:
    """Single invocation: module layout, headers, type/memory sections, memory export."""
    return _CONTROL_HELPERS + """
@group(0) @binding(0) var<storage, read> funcs: array<u32>;
@group(0) @binding(1) var<storage, read> names: array<u32>;
@group(0) @binding(2) var<storage, read> body_entries: array<u32>;
@group(0) @binding(3) var<storage, read_write> export_entries: array<u32>;
@group(0) @binding(4) var<storage, read_write> module_bytes: array<u32>;
@group(0) @binding(5) var<storage, read_write> info: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x != 0u) { return; }
  let F = arrayLength(&body_entries);
  let param_count = funcs[2u];

  // A function literally named "memory" would collide with the memory export,
  // so the memory object is exported as "$memory" in that case.
  var has_memory = false;
  for (var f = 0u; f < F; f += 1u) {
    let ns = funcs[f * 8u + 0u];
    let nl = funcs[f * 8u + 1u];
    if (nl == 6u) {
      if (names[ns] == 109u && names[ns + 1u] == 101u && names[ns + 2u] == 109u
          && names[ns + 3u] == 111u && names[ns + 4u] == 114u && names[ns + 5u] == 121u) {
        has_memory = true;
      }
    }
  }
  let mem_len = select(6u, 7u, has_memory);
  // Memory export entry: ULEB(mem_len) + name + kind 0x02 + ULEB(0).
  let mem_entry_len = c_uleb_len(mem_len) + mem_len + 2u;

  // Type section: one functype (0x60) with param_count i32 params and one i32 result.
  //   vec(1) + 0x60 + vec(P) + P*0x7f + vec(1) + 0x7f
  let type_payload_len = 1u + 1u + 1u + param_count + 1u + 1u;

  // Function section: vec(F) of ULEB(0) = F bytes.
  let func_payload_len = c_uleb_len(F) + F;

  // Export section: F function exports + memory export.
  var export_entry_total_bytes = 0u;
  for (var f = 0u; f < F; f += 1u) {
    let nl = funcs[f * 8u + 1u];
    let entry = c_uleb_len(nl) + nl + 1u + c_uleb_len(f);
    export_entries[f] = entry;
    export_entry_total_bytes += entry;
  }
  let export_payload_len = c_uleb_len(F + 1u) + export_entry_total_bytes + mem_entry_len;

  // Code section: vec(F) of (ULEB(body_len) + body_len).
  var body_entry_total = 0u;
  for (var f = 0u; f < F; f += 1u) { body_entry_total += body_entries[f]; }
  let code_payload_len = c_uleb_len(F) + body_entry_total;

  let type_size = 1u + c_uleb_len(type_payload_len) + type_payload_len;
  let func_size = 1u + c_uleb_len(func_payload_len) + func_payload_len;
  let mem_size = 1u + c_uleb_len(3u) + 3u;
  let export_size = 1u + c_uleb_len(export_payload_len) + export_payload_len;
  let code_size = 1u + c_uleb_len(code_payload_len) + code_payload_len;

  let type_off = 8u;
  let func_off = type_off + type_size;
  let mem_off = func_off + func_size;
  let export_off = mem_off + mem_size;
  let code_off = export_off + export_size;
  let module_size = code_off + code_size;

  // ---- magic + version -------------------------------------------------
  module_bytes[0] = 0u;
  module_bytes[1] = 97u;
  module_bytes[2] = 115u;
  module_bytes[3] = 109u;
  module_bytes[4] = 1u;
  module_bytes[5] = 0u;
  module_bytes[6] = 0u;
  module_bytes[7] = 0u;

  // ---- type section ------------------------------------------------------
  var p = type_off;
  module_bytes[p] = 1u;
  p += 1u;
{
  var u = type_payload_len;
  loop {
    let b = u & 127u;
    u = u >> 7u;
    if (u == 0u) { module_bytes[p] = b; p += 1u; break; }
    module_bytes[p] = b | 128u;
    p += 1u;
  }
}
  module_bytes[p] = 1u;
  module_bytes[p + 1u] = 96u;
  module_bytes[p + 2u] = param_count;
  for (var j = 0u; j < param_count; j += 1u) { module_bytes[p + 3u + j] = 127u; }
  p += 3u + param_count;
  module_bytes[p] = 1u;
  module_bytes[p + 1u] = 127u;

  // ---- function section --------------------------------------------------
  p = func_off;
  module_bytes[p] = 3u;
  p += 1u;
{
  var u = func_payload_len;
  loop {
    let b = u & 127u;
    u = u >> 7u;
    if (u == 0u) { module_bytes[p] = b; p += 1u; break; }
    module_bytes[p] = b | 128u;
    p += 1u;
  }
}
{
  var u = F;
  loop {
    let b = u & 127u;
    u = u >> 7u;
    if (u == 0u) { module_bytes[p] = b; p += 1u; break; }
    module_bytes[p] = b | 128u;
    p += 1u;
  }
}
  let func_entries_start = p;

  // ---- memory section: vec(1) limits(flags 0, min 1) ---------------------
  module_bytes[mem_off] = 5u;
  module_bytes[mem_off + 1u] = 3u;
  module_bytes[mem_off + 2u] = 1u;
  module_bytes[mem_off + 3u] = 0u;
  module_bytes[mem_off + 4u] = 1u;

  // ---- export section header ---------------------------------------------
  p = export_off;
  module_bytes[p] = 7u;
  p += 1u;
{
  var u = export_payload_len;
  loop {
    let b = u & 127u;
    u = u >> 7u;
    if (u == 0u) { module_bytes[p] = b; p += 1u; break; }
    module_bytes[p] = b | 128u;
    p += 1u;
  }
}
{
  var u = F + 1u;
  loop {
    let b = u & 127u;
    u = u >> 7u;
    if (u == 0u) { module_bytes[p] = b; p += 1u; break; }
    module_bytes[p] = b | 128u;
    p += 1u;
  }
}
  let export_entries_start = p;

  // ---- code section header -----------------------------------------------
  p = code_off;
  module_bytes[p] = 10u;
  p += 1u;
{
  var u = code_payload_len;
  loop {
    let b = u & 127u;
    u = u >> 7u;
    if (u == 0u) { module_bytes[p] = b; p += 1u; break; }
    module_bytes[p] = b | 128u;
    p += 1u;
  }
}
{
  var u = F;
  loop {
    let b = u & 127u;
    u = u >> 7u;
    if (u == 0u) { module_bytes[p] = b; p += 1u; break; }
    module_bytes[p] = b | 128u;
    p += 1u;
  }
}
  let body_entries_start = p;

  // ---- memory export entry (after all function exports) ------------------
  var q = export_entries_start + export_entry_total_bytes;
{
  var u = mem_len;
  loop {
    let b = u & 127u;
    u = u >> 7u;
    if (u == 0u) { module_bytes[q] = b; q += 1u; break; }
    module_bytes[q] = b | 128u;
    q += 1u;
  }
}
  if (has_memory) {
    module_bytes[q] = 36u;
    module_bytes[q + 1u] = 109u;
    module_bytes[q + 2u] = 101u;
    module_bytes[q + 3u] = 109u;
    module_bytes[q + 4u] = 111u;
    module_bytes[q + 5u] = 114u;
    module_bytes[q + 6u] = 121u;
  } else {
    module_bytes[q] = 109u;
    module_bytes[q + 1u] = 101u;
    module_bytes[q + 2u] = 109u;
    module_bytes[q + 3u] = 111u;
    module_bytes[q + 4u] = 114u;
    module_bytes[q + 5u] = 121u;
  }
  q += mem_len;
  module_bytes[q] = 2u;
  module_bytes[q + 1u] = 0u;

  info[0] = module_size;
  info[1] = type_off;
  info[2] = func_off;
  info[3] = mem_off;
  info[4] = export_off;
  info[5] = code_off;
  info[6] = func_entries_start;
  info[7] = export_entries_start;
  info[8] = body_entries_start;
  info[9] = type_payload_len;
  info[10] = export_payload_len;
  info[11] = code_payload_len;
}
"""


def control_frame_functions_shader() -> str:
    """Per function: function-section index, export entry, body length, locals."""
    return _CONTROL_HELPERS + """
@group(0) @binding(0) var<storage, read> funcs: array<u32>;
@group(0) @binding(1) var<storage, read> names: array<u32>;
@group(0) @binding(2) var<storage, read> body_lens: array<u32>;
@group(0) @binding(3) var<storage, read> body_prefix: array<u32>;
@group(0) @binding(4) var<storage, read> export_prefix: array<u32>;
@group(0) @binding(5) var<storage, read> info: array<u32>;
@group(0) @binding(6) var<storage, read_write> module_bytes: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let f = gid.x;
  if (f >= arrayLength(&body_lens)) { return; }

  // ---- function section: type index 0 (single byte) ---------------------
  module_bytes[info[6] + f] = 0u;

  // ---- export entry -----------------------------------------------------
  var off = info[7];
  if (f > 0u) { off += export_prefix[f - 1u]; }
  let ns = funcs[f * 8u + 0u];
  let name_len = funcs[f * 8u + 1u];
{
  var u = name_len;
  loop {
    let b = u & 127u;
    u = u >> 7u;
    if (u == 0u) { module_bytes[off] = b; off += 1u; break; }
    module_bytes[off] = b | 128u;
    off += 1u;
  }
}
  for (var j = 0u; j < name_len; j += 1u) {
    module_bytes[off + j] = names[ns + j];
  }
  off += name_len;
  module_bytes[off] = 0u;
  off += 1u;
{
  var u = f;
  loop {
    let b = u & 127u;
    u = u >> 7u;
    if (u == 0u) { module_bytes[off] = b; off += 1u; break; }
    module_bytes[off] = b | 128u;
    off += 1u;
  }
}

  // ---- code body entry prefix: length ULEB + locals declaration ----------
  var boff = info[8];
  if (f > 0u) { boff += body_prefix[f - 1u]; }
{
  var u = body_lens[f];
  loop {
    let b = u & 127u;
    u = u >> 7u;
    if (u == 0u) { module_bytes[boff] = b; boff += 1u; break; }
    module_bytes[boff] = b | 128u;
    boff += 1u;
  }
}
  let param_count = funcs[f * 8u + 2u];
  let local_count = funcs[f * 8u + 3u];
  let extra = local_count - param_count;
  if (extra > 0u) {
    // one local group: count, type i32
    module_bytes[boff] = 1u;
    boff += 1u;
{
  var u = extra;
  loop {
    let b = u & 127u;
    u = u >> 7u;
    if (u == 0u) { module_bytes[boff] = b; boff += 1u; break; }
    module_bytes[boff] = b | 128u;
    boff += 1u;
  }
}
    module_bytes[boff] = 127u;
  } else {
    module_bytes[boff] = 0u;
  }
}
"""


def control_frame_bodies_shader() -> str:
    """Per function: copy GPU instruction bytes into the module body.

    The destination is ``body_entry_start + ULEB(body_len) + locals_decl_len``.
    ``body_layout`` (computed by control_totals) holds the per-function
    instruction destination start inside the module buffer, so this kernel
    only copies ``total`` bytes.
    """
    return _CONTROL_HELPERS + """
@group(0) @binding(0) var<storage, read> totals: array<u32>;
@group(0) @binding(1) var<storage, read> bases: array<u32>;
@group(0) @binding(2) var<storage, read> body_prefix: array<u32>;
@group(0) @binding(3) var<storage, read> info: array<u32>;
@group(0) @binding(4) var<storage, read> instr_bytes: array<u32>;
@group(0) @binding(5) var<storage, read> body_lens: array<u32>;
@group(0) @binding(6) var<storage, read> funcs: array<u32>;
@group(0) @binding(7) var<storage, read_write> module_bytes: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let f = gid.x;
  if (f >= arrayLength(&totals)) { return; }
  var boff = info[8];
  if (f > 0u) { boff += body_prefix[f - 1u]; }
  boff += c_uleb_len(body_lens[f]);
  let param_count = funcs[f * 8u + 2u];
  let local_count = funcs[f * 8u + 3u];
  let extra = local_count - param_count;
  // locals declaration: 1 byte when no additional locals, otherwise
  // 0x01 + ULEB(extra) + 0x7f (the ULEB count may be 2..5 bytes).
  boff += select(1u, 2u + c_uleb_len(extra), extra > 0u);
  let size = totals[f];
  let gbase = bases[f];
  for (var j = 0u; j < size; j += 1u) {
    module_bytes[boff + j] = instr_bytes[gbase + j];
  }
}
"""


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
    """CPU reference framing of a Wasm 1.0 module around expression bytes.

    ``functions`` is a declaration-ordered list of ``{"name": str,
    "expr_bytes": bytes}`` where ``expr_bytes`` is the already encoded
    expression instruction stream (in the GPU path these bytes are read back
    from the GPU byte buffer).  Every function gets the shared type
    ``(i32) -> i32``, one page of linear memory is exported as ``memory``
    (``$memory`` if a function is named ``memory``), and the function is
    exported under its IR name.  The locals declaration ``0x00`` and the
    ``end`` opcode ``0x0B`` are added here by this CPU reference framing.
    This helper is used by the CPU-only reference path and by independent
    tests; the real-GPU path writes every module byte with the
    ``wasm_frame_*`` WGSL kernels instead and never calls this function.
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


def ctrl_encode_instruction(op: int, imm: int = 0) -> bytes:
    """CPU reference: encode one Draft 11 control instruction (opcode + imm).

    Test-only reference; the GPU path never calls this.  ``i32.const`` takes
    the u32 bit pattern of the signed i32 immediate (SLEB128); local indices
    and branch depths are ULEB128; block/loop/if carry the empty block type
    ``0x40``; every other accepted opcode is a single byte.
    """
    if op == CTRL_OP_I32_CONST:
        return bytes([op]) + sleb32(imm)
    if op in CTRL_LOCAL_OPS or op in CTRL_LABEL_OPS:
        return bytes([op]) + uleb32(imm)
    if op in CTRL_BLOCK_OPS:
        return bytes([op, CTRL_BLOCK_TYPE_EMPTY])
    if op in CTRL_SINGLE_BYTE_OPS:
        return bytes([op])
    raise ValueError(f"unsupported control opcode: {op!r}")


def ctrl_reference_instructions(instructions: list[dict]) -> bytes:
    """CPU reference: instruction list -> concatenated bytes (tests only)."""
    return b"".join(ctrl_encode_instruction(ins["op"], ins.get("imm", 0)) for ins in instructions)


def ctrl_reference_module(plan: dict) -> bytes:
    """CPU reference: instruction plan -> complete Wasm module (tests only).

    Independent of the WGSL control kernels.  Each function is
    ``(i32 x param_count) -> i32``; functions share one type entry per
    distinct param count in first-declaration order; one page of memory is
    exported as ``memory`` (``$memory`` if a function is named ``memory``).
    """
    functions = plan["functions"]
    param_counts: list[int] = []
    type_index: list[int] = []
    for fn in functions:
        pc = int(fn["param_count"])
        if pc not in param_counts:
            param_counts.append(pc)
        for k, existing in enumerate(param_counts):
            if existing == pc:
                type_index.append(k)
                break
    types = [b"\x60" + uleb32(pc) + b"\x7f" * pc + uleb32(1) + b"\x7f" for pc in param_counts]
    func_sec = _section(3, _vec([uleb32(t) for t in type_index]))
    mem_sec = _section(5, _vec([b"\x00" + uleb32(1)]))
    names = [fn["name"] for fn in functions]
    mem_name = "$memory" if "memory" in names else "memory"
    exports = [_name(name) + b"\x00" + uleb32(i) for i, name in enumerate(names)]
    exports.append(_name(mem_name) + b"\x02" + uleb32(0))
    export_sec = _section(7, _vec(exports))
    bodies: list[bytes] = []
    for fn in functions:
        extra = int(fn["local_count"]) - int(fn["param_count"])
        locals_decl = (b"\x01" + uleb32(extra) + b"\x7f") if extra > 0 else b"\x00"
        body = locals_decl + ctrl_reference_instructions(fn["instructions"])
        bodies.append(uleb32(len(body)) + body)
    code_sec = _section(10, _vec(bodies))
    if len(param_counts) != 1:
        raise ValueError("the shared-type reference encoder supports one parameter count per module")
    return (
        b"\x00asm" + b"\x01\x00\x00\x00"
        + _section(1, _vec(types)) + func_sec + mem_sec + export_sec + code_sec
    )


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
