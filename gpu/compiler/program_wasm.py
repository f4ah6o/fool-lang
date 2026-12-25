"""Draft 12/13: GPU Wasm encoder for multi-function program plans.

The Draft 12 GPU frontend (``gpu.compiler.program_ir``) produces a plan::

    {"status": "ok",
     "functions": [{"name": str, "param_count": int, "local_count": int,
                    "instructions": [{"op": int, "imm": int}, ...], ...}, ...]}

where ``call`` (0x10) carries the callee function ID (declaration order) as
its immediate and every function body already ends with the frontend-emitted
``unreachable`` (0x00) and ``end`` (0x0B) instructions.

This module implements the Draft 12 "Encoder layout" from
``docs/DRAFT12-GPU-CONTROL-IR.md``.  **Every byte of the module is written by
WGSL compute kernels on the wgpu device.**  The CPU host only validates the
plan shape, packs the GPU-computed integer fields for upload (u32 rows), maps
the concatenated UTF-8 function names to one byte per u32 slot, allocates
buffers, submits dispatches, reads back the GPU-written module buffer and
slices it to the GPU-reported module size.  It never encodes an instruction,
computes a LEB length, lays out a section, emits locals or assembles bytes.

Kernel stages (all in this file, one pipeline per kernel):

1. ``program_ops``        per instruction: Draft 11 opcode classification +
                           ``call`` and ``i32.load`` (fixed memarg), bounds
                           validation against
                           the instruction's own function (local index <
                           local_count, call target < function count, label
                           depth <= enclosing control depth), byte length.
2. ``scan_u32``           inclusive Hillis-Steele prefix scan of instruction
                           lengths (ping-pong, from :mod:`gpu.compiler.wgsl`).
3. ``program_offsets``    exclusive global byte offset per instruction.
4. ``program_totals``     per function: instruction byte total and byte base.
5. ``program_bytes``      per instruction: opcode, block type 0x40, ULEB
                           local/label/call immediates, SLEB i32.const,
                           fixed memarg 02 00 for i32.load.
6. ``program_frame_sizes`` single invocation: multi-signature type section
                           sizes, function/export/code payload sizes, section
                           offsets and module size (all from the actual
                           encoded lengths).
7. ``program_frame_layout`` single invocation: magic/version, the type section
                           (one ``(i32 x P)->i32`` entry per function),
                           function section header, memory section, export and
                           code headers, memory export entry.  ULEB32 emission
                           is loop-free (five guarded straight-line byte
                           positions) because the pinned wgpu 0.33 shader
                           compiler miscompiles variable-length ULEB loops with
                           runtime values.
8. ``program_frame_funcs`` per function: type index ULEB, export entry (name
                           length ULEB, raw UTF-8 name bytes, kind, index
                           ULEB), body length ULEB and locals declaration
                           (``00`` or ``01 ULEB(local_count - param_count) 7f``).
9. ``program_frame_bodies`` per function: GPU-side copy of the GPU-written
                           instruction bytes into the code body.

Variable-length layout: instruction lengths (ULEB/SLEB), instruction
offsets, per-function totals, body sizes, code payload size, section sizes,
the module size and every section offset all depend on the actual encoded
lengths and are computed by the kernels with canonical minimal LEB128.

Local slots: the encoder does not cap the number of locals per function; any
u32 ``local_count >= param_count`` is encoded (the only per-function state is
the 8-u32 metadata row and the u32 ``local_count`` field, and the locals
declaration is a ULEB of ``local_count - param_count``).  The resource report
(``result["resources"]``) lists every GPU buffer and its capacity.

Public API:

* ``encode_program_gpu(plan, engine)`` -> result dict (same shape family as
  ``control_wasm.encode_plan_gpu``);
* ``program_reference_module(plan)`` -> canonical CPU reference encoder, used
  only by tests for byte comparison; independent of the WGSL kernels;
* ``program_compile(source, rules)`` -> GPU frontend + GPU encoder result;
* ``program_wasm(source, rules)`` -> module bytes (raises ``ValueError`` when
  rejected).
"""

from __future__ import annotations

import hashlib
import time
from typing import Any

from . import wasm_wgsl, wgsl

__all__ = [
    "encode_program_gpu",
    "program_reference_module",
    "program_compile",
    "program_wasm",
    "MAX_FUNCTIONS",
    "MAX_PARAMS",
    "MAX_NAME_BYTES",
]

#: Function count limit of the GPU encoder (the frontend contract requires at
#: least 2048; over-limit plans are rejected with ``unsupported``).
MAX_FUNCTIONS = 2048
#: Parameters per function (Wasm 1.0 and Draft 12 contract).
MAX_PARAMS = 32
#: Function name bytes (Draft 12 contract).
MAX_NAME_BYTES = 255

#: Workgroup size used by every Draft 12 kernel (matches the engine).
WG = 64

#: Upper bound of encoded bytes per instruction used for buffer sizing:
#: 1 opcode + 1 block type + 5 SLEB + slack.
INSTR_BYTES_MAX = 11
#: Draft 13: i32.load (0x28) has one fixed memarg: align=2 (u32), offset=0.
#: The plan immediate is reserved and must be 0; any other value is reported
#: as ``unsupported`` (state ST_BAD_MEMARG) rather than given a second meaning.
OP_I32_LOAD = 0x28
OP_I32_LOAD8_U = 0x2D
OP_I32_STORE = 0x36
OP_I32_STORE8 = 0x3A
OP_MEMORY_GROW = 0x40
I32_LOAD_ALIGN = 2
I32_LOAD_OFFSET = 0
#: Upper bound of the fixed module framing written by the frame kernels:
#: magic/version + 5 section ids + 5 x 5 section payload length ULEBs + 5
#: vector count ULEBs + memory section payload + memory export entry.
FRAME_SLACK = 512

# ---- instruction rows (4 u32: op, imm, state, length) ----------------------
INSTR_FIELDS = 4
# ---- function rows (8 u32) -------------------------------------------------
#   [0] name start (byte offset in the concatenated name buffer)
#   [1] name length (bytes)
#   [2] param_count
#   [3] local_count
#   [4] instruction start (index in the flat instruction array)
#   [5] instruction count
#   [6] reserved
#   [7] reserved
FUNC_FIELDS = 8
# ---- instruction state codes -------------------------------------------------
ST_OK = 1
ST_BAD_OPCODE = 2
ST_BAD_LOCAL = 3
ST_BAD_DEPTH = 4
ST_BAD_CALL = 6
ST_BAD_STACK = 7
ST_BAD_MEMARG = 8

# ---- frame info layout (16 u32) ---------------------------------------------
FI_MODULE_SIZE = 0
FI_TYPE_OFFSET = 1
FI_FUNC_OFFSET = 2
FI_MEM_OFFSET = 3
FI_EXPORT_OFFSET = 4
FI_CODE_OFFSET = 5
FI_TYPE_ENTRIES_START = 6
FI_FUNC_ENTRIES_START = 7
FI_EXPORT_ENTRIES_START = 8
FI_BODY_ENTRIES_START = 9
FI_TYPE_PAYLOAD_LEN = 10
FI_FUNC_PAYLOAD_LEN = 11
FI_EXPORT_PAYLOAD_LEN = 12
FI_CODE_PAYLOAD_LEN = 13
FI_COUNT = 16

# ---- opcodes -----------------------------------------------------------------
OP_UNREACHABLE = 0x00
OP_BLOCK = 0x02
OP_LOOP = 0x03
OP_IF = 0x04
OP_ELSE = 0x05
OP_END = 0x0B
OP_BR = 0x0C
OP_BR_IF = 0x0D
OP_RETURN = 0x0F
OP_CALL = 0x10
OP_LOCAL_GET = 0x20
OP_LOCAL_SET = 0x21
OP_LOCAL_TEE = 0x22
OP_I32_CONST = 0x41

BLOCK_TYPE_EMPTY = 0x40
I32_TYPE = 0x7F

#: Human-readable work split reported in every GPU encoder result.
GPU_COMPUTED = [
    "opcode validation and instruction byte length incl. canonical ULEB/SLEB (program_ops): Draft 11 control ops + call (0x10) with ULEB function-index immediate + i32.load (0x28, fixed memarg imm=0 -> align=2 offset=0, 3 bytes); local index < local_count, call target < function count, label depth <= enclosing control depth, block/else/end nesting",
    "inclusive instruction length prefix scan (scan_u32)",
    "global exclusive instruction byte offsets (program_offsets)",
    "per-function instruction byte totals and byte bases (program_totals)",
    "instruction bytes: opcode, block type 0x40, ULEB local/label/call immediates, SLEB i32.const, fixed memarg 02 00 for i32.load, single-byte ops (program_bytes)",
    "section payload sizes, section offsets and module size (program_frame_sizes); module framing: magic/version, multi-signature type section (one (i32 x P)->i32 entry per function), function section header, memory section, export/code headers, memory export entry, section payload ULEBs (program_frame_layout)",
    "per-function type index ULEB, export entries (name length ULEB, raw UTF-8 name bytes, kind, index ULEB), code body length ULEB and locals declaration 00 / 01 ULEB(extra) 7f (program_frame_funcs)",
    "copy of GPU instruction bytes into each code body (program_frame_bodies)",
]
CPU_COMPUTED = [
    "WebGPU host duties only: buffer allocation, upload of the GPU frontend's plan arrays, dispatch encoding/submission, readback of the GPU-written module buffer and slicing to the GPU-reported size",
    "No CPU instruction encoding, length/offset computation, locals emission or module framing",
]


def _next_pow2(n: int) -> int:
    p = 1
    while p < n:
        p <<= 1
    return p


def _u32(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0xFFFFFFFF:
        raise ValueError(f"{what} must be a u32 integer, got {value!r}")
    return value


# ===========================================================================
# WGSL kernels
# ===========================================================================

#: Shared helpers: canonical LEB length/emit, opcode classification.
_PROGRAM_HELPERS = """
fn p_uleb_len(v: u32) -> u32 {
  var x = v >> 7u;
  var n = 1u;
  loop {
    if (x == 0u) { break; }
    n += 1u;
    x = x >> 7u;
  }
  return n;
}

fn p_sleb_len(value: i32) -> u32 {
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

// 1: single byte, 2: block type 0x40, 3: ULEB local index, 4: ULEB label
// depth, 5: i32.const SLEB, 6: ULEB call target, 7: i32.load fixed memarg
// (align=2, offset=0), 0: unknown.
fn p_classify(op: u32) -> u32 {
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
  if (op == 16u) { return 6u; }
  if (op == 40u || op == 54u) { return 7u; }
  if (op == 45u || op == 58u) { return 8u; }
  if (op == 64u) { return 9u; }
  return 0u;
}

"""


def program_ops_shader() -> str:
    """Per instruction: validate opcode/immediate and compute its byte length.

    Validation per instruction (the instruction's owner function is found by
    binary search over the function table):
    * unknown opcode -> ST_BAD_OPCODE;
    * local.get/set/tee with imm >= local_count -> ST_BAD_LOCAL;
    * call with imm >= function count -> ST_BAD_CALL;
    * br/br_if with imm > enclosing control depth -> ST_BAD_DEPTH;
    * i32.load with imm != 0 -> ST_BAD_MEMARG (8) (the only memarg is 02 00);
    * else/end nesting mismatch, label depth > 31 -> ST_BAD_STACK.
    """
    return _PROGRAM_HELPERS + """
struct PInstr { op: u32, imm: u32, state: u32, length: u32 };

@group(0) @binding(0) var<storage, read> instrs: array<PInstr>;
@group(0) @binding(1) var<storage, read> funcs: array<u32>;
@group(0) @binding(2) var<storage, read_write> ops_out: array<PInstr>;
@group(0) @binding(3) var<storage, read_write> lengths_a: array<u32>;
@group(0) @binding(4) var<storage, read_write> lengths_src: array<u32>;

fn p_owner(i: u32) -> u32 {
  let F = arrayLength(&funcs) / 8u;
  var lo = 0u;
  var hi = F;
  while (lo + 1u < hi) {
    let mid = (lo + hi) >> 1u;
    if (funcs[mid * 8u + 4u] <= i) { lo = mid; } else { hi = mid; }
  }
  return lo;
}

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let i = gid.x;
  if (i >= arrayLength(&lengths_a)) { return; }
  var out = PInstr(0u, 0u, 0u, 0u);
  if (i < arrayLength(&instrs)) {
    let ins = instrs[i];
    let cls = p_classify(ins.op);
    let F = arrayLength(&funcs) / 8u;
    if (cls == 0u) {
      out = PInstr(ins.op, ins.imm, 2u, 0u);
    } else {
      var state = 1u;
      if (cls == 3u) {
        let f = p_owner(i);
        if (ins.imm >= funcs[f * 8u + 3u]) { state = 3u; }
      } else if (cls == 6u) {
        if (ins.imm >= F) { state = 6u; }
      } else if (cls == 7u || cls == 8u || cls == 9u) {
        if (ins.imm != 0u) { state = 8u; }
      }
      if (state == 1u && (cls == 4u || cls == 1u)) {
        let f = p_owner(i);
        let start = funcs[f * 8u + 4u];
        var depth = 0u;
        var over = false;
        for (var j = start; j < i; j += 1u) {
          let o = instrs[j].op;
          if (o == 2u || o == 3u || o == 4u) { depth += 1u; }
          if (o == 11u) {
            if (depth == 0u) { over = true; } else { depth -= 1u; }
          }
        }
        if (over) {
          state = 7u;
        } else if (cls == 4u) {
          if (ins.imm > depth || ins.imm > 31u) { state = 4u; }
        } else if (ins.op == 5u) {
          if (depth == 0u) { state = 7u; }
        } else if (ins.op == 11u) {
          if (depth == 0u && i + 1u != start + funcs[f * 8u + 5u]) { state = 7u; }
        }
      }
      if (state != 1u) {
        out = PInstr(ins.op, ins.imm, state, 0u);
      } else if (cls == 1u) {
        out = PInstr(ins.op, ins.imm, 1u, 1u);
      } else if (cls == 2u) {
        out = PInstr(ins.op, 64u, 1u, 2u);
      } else if (cls == 3u || cls == 4u || cls == 6u) {
        out = PInstr(ins.op, ins.imm, 1u, 1u + p_uleb_len(ins.imm));
      } else if (cls == 7u || cls == 8u) {
        out = PInstr(ins.op, 0u, 1u, 3u);
      } else if (cls == 9u) {
        out = PInstr(ins.op, 0u, 1u, 2u);
      } else {
        out = PInstr(ins.op, ins.imm, 1u, 1u + p_sleb_len(bitcast<i32>(ins.imm)));
      }
    }
  }
  ops_out[i] = out;
  lengths_a[i] = out.length;
  lengths_src[i] = out.length;
}
"""


def program_offsets_shader() -> str:
    """Per instruction: global exclusive byte offset from the inclusive scan."""
    return _PROGRAM_HELPERS + """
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


def program_totals_shader() -> str:
    """Per function: instruction byte total and global byte base."""
    return _PROGRAM_HELPERS + """
@group(0) @binding(0) var<storage, read> funcs: array<u32>;
@group(0) @binding(1) var<storage, read> scan: array<u32>;
@group(0) @binding(2) var<storage, read> lengths_src: array<u32>;
@group(0) @binding(3) var<storage, read_write> totals: array<u32>;
@group(0) @binding(4) var<storage, read_write> bases: array<u32>;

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
  totals[f] = total;
  bases[f] = base_bytes;
}
"""


def program_bytes_shader() -> str:
    """Per instruction: write opcode + immediate bytes at the global offset."""
    return _PROGRAM_HELPERS + """
struct PInstr { op: u32, imm: u32, state: u32, length: u32 };

@group(0) @binding(0) var<storage, read> ops_in: array<PInstr>;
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
  let cls = p_classify(op.op);
  if (cls == 2u) {
    bytes[off + 1u] = 64u;
  } else if (cls == 3u || cls == 4u || cls == 6u) {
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
  } else if (cls == 7u) {
    bytes[off + 1u] = 2u;
    bytes[off + 2u] = 0u;
  } else if (cls == 8u) {
    bytes[off + 1u] = 0u;
    bytes[off + 2u] = 0u;
  } else if (cls == 9u) {
    bytes[off + 1u] = 0u;
  }
}
"""


def program_frame_sizes_shader() -> str:
    """Single invocation: section payload sizes, section offsets and module
    size -> ``info`` (and the ``info`` entries needed by the layout kernel)."""
    return _PROGRAM_HELPERS + """
@group(0) @binding(0) var<storage, read> funcs: array<u32>;
@group(0) @binding(1) var<storage, read> body_entries: array<u32>;
@group(0) @binding(2) var<storage, read_write> info: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x != 0u) { return; }
  let F = arrayLength(&body_entries);

  var type_entries_total = 0u;
  for (var f = 0u; f < F; f += 1u) {
    let pc = funcs[f * 8u + 2u];
    type_entries_total += 1u + p_uleb_len(pc) + pc + 2u;
  }
  let type_payload_len = p_uleb_len(F) + type_entries_total;

  var func_entries_total = 0u;
  for (var f = 0u; f < F; f += 1u) { func_entries_total += p_uleb_len(f); }
  let func_payload_len = p_uleb_len(F) + func_entries_total;

  let mem_payload_len = 3u;

  var export_entries_total = 0u;
  for (var f = 0u; f < F; f += 1u) {
    let nl = funcs[f * 8u + 1u];
    export_entries_total += p_uleb_len(nl) + nl + 1u + p_uleb_len(f);
  }
  // memory export entry: ULEB(6) "memory" kind 02 ULEB(0)
  let mem_entry_len = 1u + 6u + 1u + 1u;
  let export_payload_len = p_uleb_len(F + 1u) + export_entries_total + mem_entry_len;

  var body_entries_total = 0u;
  for (var f = 0u; f < F; f += 1u) { body_entries_total += body_entries[f]; }
  let code_payload_len = p_uleb_len(F) + body_entries_total;

  let type_size = 1u + p_uleb_len(type_payload_len) + type_payload_len;
  let func_size = 1u + p_uleb_len(func_payload_len) + func_payload_len;
  let mem_size = 1u + p_uleb_len(mem_payload_len) + mem_payload_len;
  let export_size = 1u + p_uleb_len(export_payload_len) + export_payload_len;
  let code_size = 1u + p_uleb_len(code_payload_len) + code_payload_len;

  let type_off = 8u;
  let func_off = type_off + type_size;
  let mem_off = func_off + func_size;
  let export_off = mem_off + mem_size;
  let code_off = export_off + export_size;
  let module_size = code_off + code_size;

  info[0] = module_size;
  info[1] = type_off;
  info[2] = func_1u();
  info[2] = func_off;
  info[3] = mem_off;
  info[4] = export_off;
  info[5] = code_off;
  info[6] = type_off + 1u + p_uleb_len(type_payload_len) + p_uleb_len(F);
  info[7] = func_off + 1u + p_uleb_len(func_payload_len) + p_uleb_len(F);
  info[8] = export_off + 1u + p_uleb_len(export_payload_len) + p_uleb_len(F + 1u);
  info[9] = code_off + 1u + p_uleb_len(code_payload_len) + p_uleb_len(F);
  info[10] = type_payload_len;
  info[11] = func_payload_len;
  info[12] = export_payload_len;
  info[13] = code_payload_len;
  info[14] = export_entries_total;
  info[15] = func_entries_total;
}
""".replace('  info[2] = func_1u();\n', '')


def program_frame_layout_shader() -> str:
    """Single invocation: magic/version, all section headers, the multi-
    signature type section and the memory export entry.

    Every u32 is emitted by the loop-free macro ``_emit_u32``: the canonical
    minimal ULEB32 of a value (1..5 bytes) is written as straight-line
    ``if`` statements.  No ``for``/``loop`` is used for the variable-length
    emission: the shader compiler in the pinned wgpu 0.33 miscompiles
    ``for`` loops that write variable-length ULEB bytes with a runtime value
    (the loop is dropped or the written byte is wrong), so emission is
    unrolled to the 5 possible byte positions with explicit ``if`` guards.
    """
    def emit(value: str, var: str, ind: str) -> str:
        return (
            f"{ind}{{\n"
            f"{ind}  let _val = {value};\n"
            f"{ind}  var _n = 1u;\n"
            f"{ind}  if (_val >= 128u) {{ _n = 2u; }}\n"
            f"{ind}  if (_val >= 16384u) {{ _n = 3u; }}\n"
            f"{ind}  if (_val >= 2097152u) {{ _n = 4u; }}\n"
            f"{ind}  if (_val >= 268435456u) {{ _n = 5u; }}\n"
            f"{ind}  module_bytes[{var}] = (_val & 127u) | select(0u, 128u, _n > 1u);\n"
            f"{ind}  {var} += 1u;\n"
            f"{ind}  if (_n > 1u) {{ module_bytes[{var}] = ((_val >> 7u) & 127u) | select(0u, 128u, _n > 2u); {var} += 1u; }}\n"
            f"{ind}  if (_n > 2u) {{ module_bytes[{var}] = ((_val >> 14u) & 127u) | select(0u, 128u, _n > 3u); {var} += 1u; }}\n"
            f"{ind}  if (_n > 3u) {{ module_bytes[{var}] = ((_val >> 21u) & 127u) | select(0u, 128u, _n > 4u); {var} += 1u; }}\n"
            f"{ind}  if (_n > 4u) {{ module_bytes[{var}] = (_val >> 28u) & 127u; {var} += 1u; }}\n"
            f"{ind}}}\n"
        )

    parts: list[str] = []
    add = parts.append
    add("""@group(0) @binding(0) var<storage, read> funcs: array<u32>;
@group(0) @binding(1) var<storage, read> info: array<u32>;
@group(0) @binding(2) var<storage, read_write> module_bytes: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  if (gid.x != 0u) { return; }
  let F = arrayLength(&funcs) / 8u;
  let type_off = info[1];
  let func_off = info[2];
  let mem_off = info[3];
  let export_off = info[4];
  let code_off = info[5];
  let type_payload_len = info[10];
  let func_payload_len = info[11];
  let export_payload_len = info[12];
  let code_payload_len = info[13];
  let export_entries_total = info[14];

  // ---- magic + version ---------------------------------------------------
  module_bytes[0] = 0u;
  module_bytes[1] = 97u;
  module_bytes[2] = 115u;
  module_bytes[3] = 109u;
  module_bytes[4] = 1u;
  module_bytes[5] = 0u;
  module_bytes[6] = 0u;
  module_bytes[7] = 0u;

  // ---- type section: id 1, vec(F), entry f = 60 ULEB(P[f]) 7f*P[f] 01 7f --
  {
    var p = type_off;
    module_bytes[p] = 1u;
    p += 1u;
""")
    add(emit("type_payload_len", "p", "    "))
    add(emit("F", "p", "    "))
    add("""    for (var f = 0u; f < F; f += 1u) {
      let pc = funcs[f * 8u + 2u];
      module_bytes[p] = 96u;
      p += 1u;
""")
    add(emit("pc", "p", "      "))
    add("""      for (var j = 0u; j < pc; j += 1u) { module_bytes[p] = 127u; p += 1u; }
      module_bytes[p] = 1u;
      module_bytes[p + 1u] = 127u;
      p += 2u;
    }
  }

  // ---- function section: id 3, vec(F), ULEB(f) per function ---------------
  {
    var p = func_off;
    module_bytes[p] = 3u;
    p += 1u;
""")
    add(emit("func_payload_len", "p", "    "))
    add(emit("F", "p", "    "))
    add("""    for (var f = 0u; f < F; f += 1u) {
""")
    add(emit("f", "p", "      "))
    add("""    }
  }

  // ---- memory section: id 5, vec(1) limits(flags 0, min 1) ----------------
  module_bytes[mem_off] = 5u;
  module_bytes[mem_off + 1u] = 3u;
  module_bytes[mem_off + 2u] = 1u;
  module_bytes[mem_off + 3u] = 0u;
  module_bytes[mem_off + 4u] = 1u;

  // ---- export section header: id 7, ULEB(payload), ULEB(F + 1) ------------
  {
    var p = export_off;
    module_bytes[p] = 7u;
    p += 1u;
""")
    add(emit("export_payload_len", "p", "    "))
    add(emit("F + 1u", "p", "    "))
    add("""  }

  // ---- memory export entry after the F function exports: ULEB(6) "memory" 02 00
  {
    var q = export_off + 1u + p_uleb_len(export_payload_len) + p_uleb_len(F + 1u) + export_entries_total;
    module_bytes[q] = 6u;
    module_bytes[q + 1u] = 109u;
    module_bytes[q + 2u] = 101u;
    module_bytes[q + 3u] = 109u;
    module_bytes[q + 4u] = 111u;
    module_bytes[q + 5u] = 114u;
    module_bytes[q + 6u] = 121u;
    module_bytes[q + 7u] = 2u;
    module_bytes[q + 8u] = 0u;
  }

  // ---- code section header: id 10, ULEB(payload), ULEB(F) -----------------
  {
    var p = code_off;
    module_bytes[p] = 10u;
    p += 1u;
""")
    add(emit("code_payload_len", "p", "    "))
    add(emit("F", "p", "    "))
    add("""  }
}
""")
    return _PROGRAM_HELPERS + "".join(parts)


def program_frame_funcs_shader() -> str:
    """Per function: type index, export entry, body length, locals declaration."""
    return _PROGRAM_HELPERS + """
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

  // ---- function section: type index = function index (ULEB) --------------
  var p = info[7];
  for (var g = 0u; g < f; g += 1u) { p += p_uleb_len(g); }
  {
    var u = f;
    for (var k = 0u; k < 5u; k += 1u) {
      let b = u & 127u;
      u = u >> 7u;
      if (u == 0u) {
        module_bytes[p] = b;
        p += 1u;
        break;
      } else {
        module_bytes[p] = b | 128u;
        p += 1u;
      }
    }
  }

  // ---- export entry: ULEB(name_len) name 00 ULEB(f) -----------------------
  var off = info[8];
  if (f > 0u) { off += export_prefix[f - 1u]; }
  let ns = funcs[f * 8u + 0u];
  let name_len = funcs[f * 8u + 1u];
  {
    var u = name_len;
    for (var k = 0u; k < 5u; k += 1u) {
      let b = u & 127u;
      u = u >> 7u;
      if (u == 0u) {
        module_bytes[off] = b;
        off += 1u;
        break;
      } else {
        module_bytes[off] = b | 128u;
        off += 1u;
      }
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
    for (var k = 0u; k < 5u; k += 1u) {
      let b = u & 127u;
      u = u >> 7u;
      if (u == 0u) {
        module_bytes[off] = b;
        off += 1u;
        break;
      } else {
        module_bytes[off] = b | 128u;
        off += 1u;
      }
    }
  }

  // ---- code body entry: ULEB(body_len) locals declaration ----------------
  var boff = info[9];
  if (f > 0u) { boff += body_prefix[f - 1u]; }
  {
    var u = body_lens[f];
    for (var k = 0u; k < 5u; k += 1u) {
      let b = u & 127u;
      u = u >> 7u;
      if (u == 0u) {
        module_bytes[boff] = b;
        boff += 1u;
        break;
      } else {
        module_bytes[boff] = b | 128u;
        boff += 1u;
      }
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
      for (var k = 0u; k < 5u; k += 1u) {
        let b = u & 127u;
        u = u >> 7u;
        if (u == 0u) {
          module_bytes[boff] = b;
          boff += 1u;
          break;
        } else {
          module_bytes[boff] = b | 128u;
          boff += 1u;
        }
      }
    }
    module_bytes[boff] = 127u;
  } else {
    module_bytes[boff] = 0u;
  }
}
"""


def program_frame_bodies_shader() -> str:
    """Per function: copy GPU instruction bytes into the module code body."""
    return _PROGRAM_HELPERS + """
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
  var boff = info[9];
  if (f > 0u) { boff += body_prefix[f - 1u]; }
  boff += p_uleb_len(body_lens[f]);
  let param_count = funcs[f * 8u + 2u];
  let local_count = funcs[f * 8u + 3u];
  let extra = local_count - param_count;
  // locals declaration: 1 byte when no additional locals, otherwise
  // 0x01 + ULEB(extra) + 0x7f (the ULEB count may be 2..5 bytes).
  boff += select(1u, 2u + p_uleb_len(extra), extra > 0u);
  let size = totals[f];
  let gbase = bases[f];
  for (var j = 0u; j < size; j += 1u) {
    module_bytes[boff + j] = instr_bytes[gbase + j];
  }
}
"""


# ===========================================================================
# Host packing (no encoding)
# ===========================================================================


def _pack_plan(plan: dict) -> dict[str, Any]:
    """Validate the plan shape and lay the already-computed integer fields
    into flat u32 upload arrays.  No opcode validation, no length, no LEB, no
    section or module byte is produced here."""
    if not isinstance(plan, dict) or not isinstance(plan.get("functions"), list):
        raise ValueError("plan must be a dict with a 'functions' list")
    status = plan.get("status", "ok")
    if status != "ok":
        raise ValueError(f"plan status {status!r} is not encodable")
    functions = plan["functions"]
    if not functions:
        raise ValueError("plan has no functions")
    if len(functions) > MAX_FUNCTIONS:
        raise ValueError(f"function count {len(functions)} exceeds the encoder limit {MAX_FUNCTIONS}")
    func_rows: list[int] = []
    name_bytes = bytearray()
    instr_rows: list[int] = []
    for f, fn in enumerate(functions):
        if not isinstance(fn, dict):
            raise ValueError(f"function {f} must be a dict")
        name = fn.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError(f"function {f}: name must be a non-empty string")
        raw_name = name.encode("utf-8")
        if len(raw_name) == 0 or len(raw_name) > MAX_NAME_BYTES:
            raise ValueError(f"function {f}: name is {len(raw_name)} bytes, limit {MAX_NAME_BYTES}")
        param_count = _u32(fn.get("param_count"), f"function {f} param_count")
        local_count = _u32(fn.get("local_count"), f"function {f} local_count")
        if param_count > MAX_PARAMS:
            raise ValueError(f"function {f}: param_count {param_count} outside 0..{MAX_PARAMS}")
        if local_count < param_count:
            raise ValueError(f"function {f}: local_count < param_count")
        instructions = fn.get("instructions")
        if not isinstance(instructions, list) or not instructions:
            raise ValueError(f"function {f}: instructions must be a non-empty list")
        instr_start = len(instr_rows) // INSTR_FIELDS
        for j, ins in enumerate(instructions):
            if not isinstance(ins, dict):
                raise ValueError(f"function {f} instruction {j} must be a dict")
            op = _u32(ins.get("op"), f"function {f} instruction {j} op")
            imm = _u32(ins.get("imm", 0), f"function {f} instruction {j} imm")
            instr_rows.extend((op, imm, 0, 0))
        func_rows.extend((len(name_bytes), len(raw_name), param_count, local_count, instr_start, len(instructions), 0, 0))
        name_bytes.extend(raw_name)
    return {
        "functions": func_rows,
        "names": bytes(name_bytes),
        "instrs": instr_rows,
        "nfuncs": len(functions),
        "ninstrs": len(instr_rows) // INSTR_FIELDS,
    }


def _name_byte_slots(name_bytes: bytes) -> bytes:
    """One u32 slot (little endian) per name byte: the storage-buffer element
    type is u32, so each byte is uploaded in its own u32 slot."""
    import numpy as np  # lazy

    return np.frombuffer(name_bytes, dtype=np.uint8).astype(np.uint32).tobytes()


class _ProgramEncoder:
    """Buffers + kernels for encoding one Draft 12 plan on a wgpu Engine."""

    def __init__(self, engine: Any, packed: dict[str, Any]):
        self.engine = engine
        self.packed = packed
        import numpy as np  # lazy

        self.np = np
        self.dispatches = 0
        self.stage_dispatches: dict[str, int] = {}
        self.stage_ms: dict[str, float] = {}
        self._alloc()

    def _alloc(self) -> None:
        np = self.np
        U32 = np.uint32
        e = self.engine
        F = self.packed["nfuncs"]
        N = self.packed["ninstrs"]
        self.F, self.N = F, N
        self.P = max(1, _next_pow2(N))
        pad = self.P - N
        instrs = np.array(self.packed["instrs"], dtype=U32)
        padded = np.zeros((self.P, INSTR_FIELDS), dtype=U32)
        padded[:N] = instrs.reshape(N, INSTR_FIELDS)
        self.instrs_buf = e._upload(padded.tobytes(), "program.instrs")
        funcs = np.array(self.packed["functions"], dtype=U32).reshape(F, FUNC_FIELDS)
        self.funcs_buf = e._upload(funcs.tobytes(), "program.funcs")
        name_slots = np.frombuffer(_name_byte_slots(self.packed["names"]), dtype=U32)
        self.names_len = int(name_slots.size)
        self.names_buf = e._upload(name_slots.tobytes(), "program.names")
        self.ops_buf = e._storage(self.P * INSTR_FIELDS * 4, "program.ops")
        self.len_a = e._storage(self.P * 4, "program.lengths_a")
        self.len_b = e._storage(self.P * 4, "program.lengths_b")
        self.len_src = e._storage(self.P * 4, "program.lengths_src")
        self.offsets = e._storage(self.P * 4, "program.offsets")
        self.totals = e._storage(F * 4, "program.totals")
        self.bases = e._storage(F * 4, "program.bases")
        self.body_lens = e._storage(F * 4, "program.body_lens")
        self.body_entries = e._storage(F * 4, "program.body_entries")
        self.body_prefix_a = e._storage(F * 4, "program.body_prefix_a")
        self.body_prefix_b = e._storage(F * 4, "program.body_prefix_b")
        self.export_entries = e._storage(F * 4, "program.export_entries")
        self.export_prefix_a = e._storage(F * 4, "program.export_prefix_a")
        self.export_prefix_b = e._storage(F * 4, "program.export_prefix_b")
        self.info = e._storage(FI_COUNT * 4, "program.info")
        # Byte buffer capacity (u32 slots): every instruction <= 11 bytes;
        # per function: name bytes + export entry (<= 6 ULEB + 1 kind + 6
        # index) + body length ULEB (<= 5) + locals declaration (<= 7) + slack;
        # plus fixed framing slack.  Padding instruction slots produce no
        # bytes and padding function slots are never written.
        self.names_cap = self.names_len
        self.bytes_cap = INSTR_BYTES_MAX * N + self.names_len + 40 * F + FRAME_SLACK
        self.bytes_buf = e._storage(self.bytes_cap * 4, "program.bytes")
        self.module_buf = e._storage(self.bytes_cap * 4, "program.module")
        self.module_cap = self.bytes_cap
        self.scan_pad = pad

    # -- resource report ------------------------------------------------------
    def resources(self) -> dict[str, Any]:
        """GPU buffer capacities and private WGSL array usage."""
        bufs = [
            ("program.instrs", self.P * INSTR_FIELDS * 4, "upload"),
            ("program.funcs", self.F * FUNC_FIELDS * 4, "upload"),
            ("program.names", self.names_cap * 4, "upload"),
            ("program.ops", self.P * INSTR_FIELDS * 4, "storage"),
            ("program.lengths_a", self.P * 4, "storage"),
            ("program.lengths_b", self.P * 4, "storage"),
            ("program.lengths_src", self.P * 4, "storage"),
            ("program.offsets", self.P * 4, "storage"),
            ("program.totals", self.F * 4, "storage"),
            ("program.bases", self.F * 4, "storage"),
            ("program.body_lens", self.F * 4, "storage"),
            ("program.body_entries", self.F * 4, "storage"),
            ("program.body_prefix_a", self.F * 4, "storage"),
            ("program.body_prefix_b", self.F * 4, "storage"),
            ("program.export_entries", self.F * 4, "storage"),
            ("program.export_prefix_a", self.F * 4, "storage"),
            ("program.export_prefix_b", self.F * 4, "storage"),
            ("program.info", FI_COUNT * 4, "storage"),
            ("program.bytes", self.bytes_cap * 4, "storage"),
            ("program.module", self.bytes_cap * 4, "storage"),
        ]
        return {
            "n_funcs": self.F,
            "n_instrs": self.N,
            "instr_padded": self.P,
            "instr_scan_padding_slots": self.scan_pad,
            "func_scan_steps": len(self.engine._scan_steps(self.F)),
            "instr_scan_steps": len(self.engine._scan_steps(self.P)),
            "module_buffer_capacity_bytes": self.module_cap,
            "name_buffer_capacity_bytes": self.names_cap * 4,
            "total_buffer_bytes": sum(size for _, size, _ in bufs),
            "storage_buffer_bytes": sum(size for _, size, kind in bufs if kind == "storage"),
            "upload_buffer_bytes": sum(size for _, size, kind in bufs if kind == "upload"),
            "buffers": [{"label": label, "bytes": size, "kind": kind} for label, size, kind in bufs],
            # Private (function-scope) WGSL arrays used by the kernels: none.
            # ULEB emission is loop-free straight-line code; no kernel keeps a
            # per-function local-slot array.  The resource report is identical
            # for the 7/8/9-local boundary and beyond: local_count only lives
            # in the function metadata row.
            "private_arrays": {},
            "private_array_u32_total": 0,
            "locals_per_function_cap": 0xFFFFFFFF,
            "locals_note": (
                "no per-function local-slot array exists on the GPU encoder: a "
                "function's locals are only the u32 local_count field of its "
                "8-u32 metadata row and the ULEB(local_count - param_count) of "
                "the locals declaration; the Draft 11 8-slot limit is not an "
                "encoder limit"
            ),
            "workgroup_size": WG,
        }

    # -- encode ----------------------------------------------------------------
    def _scan(self, cp: Any, src: Any, dst: Any, n: int, name: str) -> Any:
        """Inclusive u32 Hillis-Steele scan; returns the buffer holding the
        final inclusive prefix."""
        e = self.engine
        t0 = time.perf_counter_ns()
        steps = e._scan_steps(n)
        cur, other = src, dst
        for off in steps:
            e._encode(cp, f"scan_u32_{off}", wgsl.scan_u32_shader(off), ["ro", "rw"], [cur, other], n)
            cur, other = other, cur
        self.dispatches += len(steps)
        self.stage_dispatches[name] = len(steps)
        self.stage_ms[name] = self.stage_ms.get(name, 0.0) + (time.perf_counter_ns() - t0) / 1e6
        return cur

    def _dispatch(self, cp: Any, name: str, code: str, bindings: list[str], buffers: list[Any], count: int) -> None:
        t0 = time.perf_counter_ns()
        self.engine._encode(cp, name, code, bindings, buffers, count)
        self.dispatches += 1
        self.stage_dispatches[name] = 1
        self.stage_ms[name] = self.stage_ms.get(name, 0.0) + (time.perf_counter_ns() - t0) / 1e6

    def encode(self) -> None:
        e = self.engine
        t_start = time.perf_counter_ns()
        enc = e.device.create_command_encoder(label="program-encode")
        cp = enc.begin_compute_pass(label="program-encode")
        # 1. opcode validation + instruction lengths
        self._dispatch(
            cp, "program_ops", program_ops_shader(), ["ro", "ro", "rw", "rw", "rw"],
            [self.instrs_buf, self.funcs_buf, self.ops_buf, self.len_a, self.len_src], self.P,
        )
        # 2. inclusive length scan (ping-pong over the padded instruction slots)
        scan_buf = self._scan(cp, self.len_a, self.len_b, self.P, "scan_u32")
        # 3. per-instruction global offsets
        self._dispatch(
            cp, "program_offsets", program_offsets_shader(), ["ro", "ro", "rw"],
            [self.len_src, scan_buf, self.offsets], self.P,
        )
        # 4. per-function totals and bases
        self._dispatch(
            cp, "program_totals", program_totals_shader(), ["ro", "ro", "ro", "rw", "rw"],
            [self.funcs_buf, scan_buf, self.len_src, self.totals, self.bases], self.F,
        )
        # 5. instruction bytes
        self._dispatch(
            cp, "program_bytes", program_bytes_shader(), ["ro", "ro", "ro", "rw"],
            [self.ops_buf, self.len_src, self.offsets, self.bytes_buf], self.P,
        )
        # 6. per-function body entry lengths (ULEB(body_len) + body_len), on GPU
        self._dispatch(
            cp, "program_body_entries", program_body_entries_shader(), ["ro", "ro", "rw"],
            [self.funcs_buf, self.totals, self.body_entries], self.F,
        )
        self._dispatch(
            cp, "program_body_lens", program_body_lens_shader(), ["ro", "ro", "rw"],
            [self.funcs_buf, self.totals, self.body_lens], self.F,
        )
        # 7. module framing: section sizes/offsets/module size (sizes kernel),
        # then headers, multi-signature type section and memory export entry
        # (layout kernel).  Layout reads the sizes kernel's info buffer.
        self._dispatch(
            cp, "program_frame_sizes", program_frame_sizes_shader(), ["ro", "ro", "rw"],
            [self.funcs_buf, self.body_entries, self.info], 1,
        )
        # 7b. inclusive scans over functions: body entries and export entries
        self.body_prefix = self._scan(cp, self.body_entries, self.body_prefix_a, self.F, "scan_body_entries")
        self._dispatch(
            cp, "program_export_entries", program_export_entries_shader(), ["ro", "ro", "rw"],
            [self.funcs_buf, self.body_prefix, self.export_entries], self.F,
        )
        self.export_prefix = self._scan(cp, self.export_entries, self.export_prefix_a, self.F, "scan_export_entries")
        # 8. instruction bytes into the code bodies (first: no header bytes yet)
        self._dispatch(
            cp, "program_frame_bodies", program_frame_bodies_shader(),
            ["ro", "ro", "ro", "ro", "ro", "ro", "ro", "rw"],
            [self.totals, self.bases, self.body_prefix, self.info, self.bytes_buf, self.body_lens, self.funcs_buf, self.module_buf],
            self.F,
        )
        # 9. per-function headers: type index, export entry, body length, locals
        self._dispatch(
            cp, "program_frame_funcs", program_frame_funcs_shader(),
            ["ro", "ro", "ro", "ro", "ro", "ro", "rw"],
            [self.funcs_buf, self.names_buf, self.body_lens, self.body_prefix, self.export_prefix, self.info, self.module_buf],
            self.F,
        )
        # 10. module layout: headers, multi-signature type section, memory export.
        # Written after the per-function writes so the single-invocation layout
        # kernel's stores are the last stores to each header byte.
        self._dispatch(
            cp, "program_frame_layout", program_frame_layout_shader(), ["ro", "ro", "rw"],
            [self.funcs_buf, self.info, self.module_buf], 1,
        )
        cp.end()
        t0 = time.perf_counter_ns()
        e.device.queue.submit([enc.finish()])
        self.stage_ms["submit"] = (time.perf_counter_ns() - t0) / 1e6
        self.stage_ms["total_encode"] = (time.perf_counter_ns() - t_start) / 1e6

    # -- readback ---------------------------------------------------------------
    def read_info(self) -> list[int]:
        raw = self.engine._read(self.info)
        return [int(v) for v in self.np.frombuffer(raw, dtype=self.np.uint32)[:FI_COUNT]]

    def read_module(self, module_size: int) -> bytes:
        np = self.np
        if module_size <= 0 or module_size > self.module_cap:
            raise RuntimeError(f"GPU module size {module_size} outside buffer capacity {self.module_cap}")
        words = np.frombuffer(self.engine._read(self.module_buf, 0, module_size * 4), dtype=np.uint32)
        if words.size and int(words.max()) > 255:
            raise RuntimeError("GPU module buffer contains a value larger than 255")
        return words.astype(np.uint8).tobytes()

    def read_ops(self) -> list[list[int]]:
        np = self.np
        words = np.frombuffer(self.engine._read(self.ops_buf), dtype=np.uint32).reshape(self.P, INSTR_FIELDS)
        return [[int(v) for v in row] for row in words[: self.N]]

    def read_lengths(self) -> list[int]:
        np = self.np
        return [int(v) for v in np.frombuffer(self.engine._read(self.len_src), dtype=np.uint32)[: self.N]]

    def read_offsets(self) -> list[int]:
        np = self.np
        return [int(v) for v in np.frombuffer(self.engine._read(self.offsets), dtype=np.uint32)[: self.N]]

    def read_totals(self) -> list[int]:
        np = self.np
        return [int(v) for v in np.frombuffer(self.engine._read(self.totals), dtype=np.uint32)[: self.F]]


def program_body_entries_shader() -> str:
    """Per function: ULEB(body_len) + body_len."""
    return _PROGRAM_HELPERS + """
@group(0) @binding(0) var<storage, read> funcs: array<u32>;
@group(0) @binding(1) var<storage, read> totals: array<u32>;
@group(0) @binding(2) var<storage, read_write> body_entries: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let f = gid.x;
  if (f >= arrayLength(&totals)) { return; }
  let param_count = funcs[f * 8u + 2u];
  let local_count = funcs[f * 8u + 3u];
  let extra = local_count - param_count;
  let locals_decl_len = select(1u, 2u + p_uleb_len(extra), extra > 0u);
  let body_len = locals_decl_len + totals[f];
  body_entries[f] = p_uleb_len(body_len) + body_len;
}
"""


def program_body_lens_shader() -> str:
    """Per function: code body length (locals declaration + instruction bytes)."""
    return _PROGRAM_HELPERS + """
@group(0) @binding(0) var<storage, read> funcs: array<u32>;
@group(0) @binding(1) var<storage, read> totals: array<u32>;
@group(0) @binding(2) var<storage, read_write> body_lens: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let f = gid.x;
  if (f >= arrayLength(&totals)) { return; }
  let param_count = funcs[f * 8u + 2u];
  let local_count = funcs[f * 8u + 3u];
  let extra = local_count - param_count;
  let locals_decl_len = select(1u, 2u + p_uleb_len(extra), extra > 0u);
  body_lens[f] = locals_decl_len + totals[f];
}
"""


def program_export_entries_shader() -> str:
    """Per function: export entry byte length = ULEB(nl) + nl + kind + ULEB(f)."""
    return _PROGRAM_HELPERS + """
@group(0) @binding(0) var<storage, read> funcs: array<u32>;
@group(0) @binding(1) var<storage, read> body_prefix: array<u32>;
@group(0) @binding(2) var<storage, read_write> export_entries: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let f = gid.x;
  if (f >= arrayLength(&body_prefix)) { return; }
  let nl = funcs[f * 8u + 1u];
  export_entries[f] = p_uleb_len(nl) + nl + 1u + p_uleb_len(f);
}
"""


def encode_program_gpu(plan: dict, engine: Any = None) -> dict:
    """Encode a Draft 12 multi-function plan into a complete Wasm module on
    the GPU.  ``plan`` comes from ``gpu.compiler.program_ir`` (or, in tests, a
    clearly marked injected plan)."""
    if engine is None:
        raise ValueError("encode_program_gpu requires an engine")
    packed = _pack_plan(plan)
    enc = _ProgramEncoder(engine, packed)
    enc.encode()
    info = enc.read_info()
    module_size = int(info[FI_MODULE_SIZE])
    ops = enc.read_ops()
    bad = [
        {"function": f, "index": j, "op": row[0], "imm": row[1], "state": row[2]}
        for f, j, row in _iter_bad(plan, ops)
    ]
    module: bytes | None = None
    if bad:
        status = "unsupported"
    else:
        module = enc.read_module(module_size)
        status = "ok"
    return {
        "status": status,
        "module": module,
        "module_size": len(module) if module is not None else 0,
        "module_sha256": hashlib.sha256(module).hexdigest() if module is not None else None,
        "adapter": dict(engine.adapter_info),
        "dispatches": enc.dispatches,
        "stage_dispatches": dict(enc.stage_dispatches),
        "stage_ms": dict(enc.stage_ms),
        "n_instrs": enc.N,
        "n_funcs": enc.F,
        "instructions": [
            {"op": row[0], "imm": row[1], "state": row[2], "length": row[3]} for row in ops
        ],
        "instruction_lengths": enc.read_lengths(),
        "instruction_offsets": enc.read_offsets(),
        "body_totals": enc.read_totals(),
        "frame_info": info,
        "resources": enc.resources(),
        "gpu_computed": GPU_COMPUTED,
        "cpu_computed": CPU_COMPUTED,
        "gpu_computed_work": True,
        "cpu_computed_work": False,
        "unsupported_instructions": bad,
    }


def _iter_bad(plan: dict, ops: list[list[int]]):
    """Pair GPU instruction states with their (function, local index)."""
    k = 0
    for f, fn in enumerate(plan["functions"]):
        for j in range(len(fn["instructions"])):
            row = ops[k]
            if row[2] != ST_OK:
                yield f, j, row
            k += 1


# ===========================================================================
# Independent canonical CPU reference encoder (tests only)
# ===========================================================================

REF_SINGLE_BYTE_OPS = frozenset({
    0x00, 0x05, 0x0B, 0x0F,
    0x45, 0x46, 0x47, 0x48, 0x49, 0x4A, 0x4B, 0x4C, 0x4D, 0x4E, 0x4F,
    0x6A, 0x6B, 0x6C, 0x6D, 0x6E, 0x6F, 0x70, 0x71, 0x72, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78,
})
REF_BLOCK_OPS = frozenset({0x02, 0x03, 0x04})
REF_LOCAL_OPS = frozenset({0x20, 0x21, 0x22})
REF_LABEL_OPS = frozenset({0x0C, 0x0D})
REF_CALL_OP = 0x10
REF_CONST_OP = 0x41
REF_I32_LOAD_OP = 0x28
REF_I32_LOAD8_U_OP = 0x2D
REF_I32_STORE_OP = 0x36
REF_I32_STORE8_OP = 0x3A
REF_MEMORY_GROW_OP = 0x40


def _ref_uleb(value: int) -> bytes:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0xFFFFFFFF:
        raise ValueError(f"not a u32: {value!r}")
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _ref_sleb(value: int) -> bytes:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0xFFFFFFFF:
        raise ValueError(f"not a u32 bit pattern: {value!r}")
    v = value - (1 << 32) if value & 0x80000000 else value
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if (v == 0 and not (b & 0x40)) or (v == -1 and (b & 0x40)):
            out.append(b)
            return bytes(out)
        out.append(b | 0x80)


def _ref_instr(op: int, imm: int) -> bytes:
    if op in (REF_I32_LOAD_OP, REF_I32_STORE_OP):
        if imm != 0:
            raise ValueError(f"memarg must be 0 (fixed align=2 offset=0), got {imm!r}")
        return bytes([op, 0x02, 0x00])
    if op in (REF_I32_LOAD8_U_OP, REF_I32_STORE8_OP):
        if imm != 0:
            raise ValueError(f"memarg must be 0 (fixed align=0 offset=0), got {imm!r}")
        return bytes([op, 0x00, 0x00])
    if op == REF_MEMORY_GROW_OP:
        if imm != 0:
            raise ValueError(f"memory.grow memidx must be 0, got {imm!r}")
        return bytes([op, 0x00])
    if op == REF_CONST_OP:
        return bytes([op]) + _ref_sleb(imm)
    if op in REF_LOCAL_OPS or op in REF_LABEL_OPS or op == REF_CALL_OP:
        return bytes([op]) + _ref_uleb(imm)
    if op in REF_BLOCK_OPS:
        return bytes([op, 0x40])
    if op in REF_SINGLE_BYTE_OPS:
        return bytes([op])
    raise ValueError(f"unsupported opcode {op:#x}")


def _ref_section(sid: int, payload: bytes) -> bytes:
    return bytes([sid]) + _ref_uleb(len(payload)) + payload


def program_reference_module(plan: dict) -> bytes:
    """Canonical CPU reference encoder for a Draft 12 plan (tests only).

    Written directly from the Draft 12 "Encoder layout" contract and
    independent of the WGSL kernels.  Raises ``ValueError`` for plans the GPU
    encoder rejects (unknown opcode, bad local/call/label, invalid nesting).
    """
    functions = plan["functions"]
    F = len(functions)
    if F == 0:
        raise ValueError("plan has no functions")
    # ---- validate + encode instruction bytes per function --------------------
    encoded: list[bytes] = []
    for f, fn in enumerate(functions):
        pc = int(fn["param_count"])
        lc = int(fn["local_count"])
        if not 0 <= pc <= 32 or lc < pc:
            raise ValueError(f"function {f}: bad param/local counts {pc}/{lc}")
        depth = 0
        parts: list[bytes] = []
        instrs = fn["instructions"]
        for j, ins in enumerate(instrs):
            op = int(ins["op"])
            imm = int(ins.get("imm", 0))
            if op in REF_LOCAL_OPS:
                if imm >= lc:
                    raise ValueError(f"function {f} instruction {j}: local {imm} >= local_count {lc}")
            elif op == REF_CALL_OP:
                if imm >= F:
                    raise ValueError(f"function {f} instruction {j}: call target {imm} >= function count {F}")
            elif op in REF_LABEL_OPS:
                if imm > depth or imm > 31:
                    raise ValueError(f"function {f} instruction {j}: label depth {imm} > {depth}")
            elif op in (REF_I32_LOAD_OP, REF_I32_LOAD8_U_OP, REF_I32_STORE_OP, REF_I32_STORE8_OP, REF_MEMORY_GROW_OP):
                if isinstance(ins.get("imm", 0), bool) or not isinstance(ins.get("imm", 0), int) or imm != 0:
                    raise ValueError(f"function {f} instruction {j}: memory op 0x{op:02x} immediate must be 0")
            elif op in REF_BLOCK_OPS:
                depth += 1
            elif op == 0x0B:
                if depth == 0:
                    if j != len(instrs) - 1:
                        raise ValueError(f"function {f} instruction {j}: end closes the function body before the last instruction")
                else:
                    depth -= 1
            elif op == 0x05:
                if depth == 0:
                    raise ValueError(f"function {f} instruction {j}: else outside an if")
            parts.append(_ref_instr(op, imm))
        encoded.append(b"".join(parts))
    # ---- type section: one entry per function ---------------------------------
    type_entries = bytearray()
    for fn in functions:
        pc = int(fn["param_count"])
        type_entries += bytes([0x60]) + _ref_uleb(pc) + bytes([0x7F]) * pc + bytes([0x01, 0x7F])
    type_payload = _ref_uleb(F) + bytes(type_entries)
    # ---- function section: type index = function index -------------------------
    func_payload = _ref_uleb(F) + b"".join(_ref_uleb(f) for f in range(F))
    # ---- memory section ---------------------------------------------------------
    mem_payload = bytes([0x01, 0x00, 0x01])
    # ---- export section ---------------------------------------------------------
    exports = bytearray()
    for f, fn in enumerate(functions):
        raw = fn["name"].encode("utf-8")
        exports += _ref_uleb(len(raw)) + raw + bytes([0x00]) + _ref_uleb(f)
    exports += _ref_uleb(6) + b"memory" + bytes([0x02, 0x00])
    export_payload = _ref_uleb(F + 1) + bytes(exports)
    # ---- code section -------------------------------------------------------------
    bodies = bytearray()
    for f, fn in enumerate(functions):
        extra = int(fn["local_count"]) - int(fn["param_count"])
        locals_decl = bytes([0x00]) if extra == 0 else bytes([0x01]) + _ref_uleb(extra) + bytes([0x7F])
        body = locals_decl + encoded[f]
        bodies += _ref_uleb(len(body)) + body
    code_payload = _ref_uleb(F) + bytes(bodies)
    return (
        bytes([0x00, 0x61, 0x73, 0x6D, 0x01, 0x00, 0x00, 0x00])
        + _ref_section(1, type_payload)
        + _ref_section(3, func_payload)
        + _ref_section(5, mem_payload)
        + _ref_section(7, export_payload)
        + _ref_section(10, code_payload)
    )


# ===========================================================================
# Source-level wrappers (lazy import of the Draft 12 GPU frontend)
# ===========================================================================


def _engine_for(rules: dict, *, context: Any = None, require_hardware: bool = False) -> Any:
    from . import engine as engine_module

    return engine_module.get_engine(rules, context=context, require_hardware=require_hardware)


def _frontend(
    source: str,
    rules: dict,
    *,
    profile: bool = False,
    context: Any = None,
    require_hardware: bool = False,
) -> dict:
    from . import program_ir  # lazy: owned by the Draft 12 frontend

    return program_ir(
        source,
        rules,
        profile=profile,
        context=context,
        require_hardware=require_hardware,
    )


def program_compile(
    source: str,
    rules: dict,
    *,
    profile: bool = False,
    context: Any = None,
    require_hardware: bool = False,
) -> dict:
    """GPU program frontend + GPU encoder: raw source -> GpuCompilationResult (dict subclass)."""
    from .context import GpuCompilationResult

    eng = _engine_for(rules, context=context, require_hardware=require_hardware)
    eng.context.reset_counters()
    raw_src = source if isinstance(source, bytes) else source.encode("utf-8")

    t0 = time.perf_counter_ns()
    plan = _frontend(
        source,
        rules,
        profile=True,
        context=eng.context,
        require_hardware=require_hardware,
    )
    t1 = time.perf_counter_ns()
    if not isinstance(plan, dict) or plan.get("status", "ok") != "ok":
        raise ValueError(
            f"program frontend rejected the source: status={plan.get('status')!r} "
            f"diagnostics={plan.get('diagnostics')!r}"
        )
    result = encode_program_gpu(plan, engine=eng)
    t2 = time.perf_counter_ns()

    frontend_stages = plan.get("timings_ms", {})
    timings = {
        "frontend": round((t1 - t0) / 1e6, 3),
        "encoder": round((t2 - t1) / 1e6, 3),
        "total": round((t2 - t0) / 1e6, 3),
        "frontend_stages": frontend_stages,
    }
    result["timings_ms"] = timings
    result["adapter"] = dict(eng.adapter_info)
    result["capabilities"] = eng.capabilities.to_dict()

    n_funcs = len(plan.get("functions", []))
    n_instrs = sum(int(fn.get("instruction_count", len(fn.get("instructions", [])))) for fn in plan.get("functions", []))
    tok_count = plan.get("token_count")
    ev = eng.context.build_evidence(
        source_bytes=raw_src,
        artifact_bytes=result.get("module"),
        function_count=n_funcs,
        token_count=int(tok_count) if tok_count is not None else None,
        ir_count=n_instrs,
        timings=timings,
        status=str(result.get("status", "ok")),
        reason=None if result.get("status") == "ok" else str(result.get("status")),
    )
    result["evidence"] = ev.to_dict()
    result["counters"] = eng.context.snapshot_counters()

    entry = "program frontend: declaration table, name resolution, call graph, per-function parse/typecheck/lowering (gpu.compiler.program_ir)"
    if entry not in result["gpu_computed"]:
        result["gpu_computed"].append(entry)
    return GpuCompilationResult(result)


def program_wasm(
    source: str,
    rules: dict,
    *,
    context: Any = None,
    require_hardware: bool = False,
) -> bytes:
    """Return the GPU-generated Wasm module bytes for a Draft 12 source."""
    result = program_compile(source, rules, context=context, require_hardware=require_hardware)
    if result["status"] != "ok" or result["module"] is None:
        raise ValueError(f"no Wasm module for status {result['status']!r}")
    return result["module"]
