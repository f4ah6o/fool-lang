"""WGSL kernels for the GPU Wasm instruction plan (minimal slice).

Scope of this module
--------------------
The kernels read the normalized **prefix-order** IR that the existing GPU
phase 2 emits into ``ir_nodes`` (one ``IrNode(kind, sem, ty, val, start, end)``
per node) together with the GPU-produced ``f_result`` / ``f_start`` arrays.
They compute, entirely on the GPU:

* ``wasm_lower``   -- per IR node: Wasm opcode, raw immediate value and the
                      encoded instruction length (opcode byte + ULEB/SLEB32).
* ``wasm_offsets`` -- per IR node: exclusive start offset inside its function,
                      using the inclusive u32 Hillis-Steele scan of lengths
                      (``wgsl.scan_u32_shader``) that phase 1 already uses.
* ``wasm_totals``  -- per function: total lowered expression bytes.

Deliberately **not** implemented in this slice
----------------------------------------------
* Postorder placement for a stack machine.  Wasm executes operands before the
  operator, while the GPU IR is prefix order.  The offsets here are offsets in
  the GPU IR prefix order (the exclusive prefix sum of the per-node lengths);
  the sum of lengths (``total_bytes`` / ``body_size``) is order independent and
  already equals the reference expression byte length.  A byte emitter must
  first place instructions in postfix order.
* Instruction byte emission, LEB continuation-byte packing, the function
  ``end`` opcode, the locals declaration, and every module/section header.
  Those remain in the CPU reference ``targets/wasm.py`` and are not claimed by
  this module.

Semantic IDs follow CONTRACT.md 1.0 (1 = add, 2 = mul).  They are not baked
into the shader: the host uploads ``OPCODE_TABLE`` as ``[sem, opcode]`` pairs
and the kernel looks the opcode up from that buffer.  A semantic ID outside
the table is reported as ``STATE_UNSUPPORTED`` instead of being lowered
silently.
"""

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


def lower_shader(reverse: bool = False) -> str:
    """Per IR slot: (opcode, imm, length, state) and the length array."""
    index = _slot_index("lengths_scan", reverse)
    return _HELPERS + """
@group(0) @binding(0) var<storage, read> ir_nodes: array<IrNode>;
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
  if (i >= arrayLength(&ir_nodes)) { return; }
  let f = find_owner(i);
  let base = f_start[f];
  let n = f_result[f * 8u + 5u];
  // Only the first n slots of a syntactically successful function hold IR.
  if (f_result[f * 8u + 7u] != 1u || i < base || i - base >= n) { return; }
  let nd = ir_nodes[i];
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
  // overwritten and is what the offsets/totals kernels subtract from.
  lengths_scan[i] = length;
  lengths_src[i] = length;
}
""".replace("__INDEX__", index)


def offsets_shader(reverse: bool = False) -> str:
    """Per IR slot: exclusive start offset inside its function.

    ``scan`` is the inclusive u32 Hillis-Steele prefix sum of ``lengths`` over
    all T slots (non-IR slots are zero).  The exclusive offset of slot i is
    ``scan[i] - lengths[i]``; subtracting the exclusive offset at the function
    base removes everything before the function.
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
    """Per function: total lowered expression bytes (sum of its lengths)."""
    index = _function_index("totals", reverse)
    return _HELPERS + """
@group(0) @binding(0) var<storage, read> lengths: array<u32>;
@group(0) @binding(1) var<storage, read> scan: array<u32>;
@group(0) @binding(2) var<storage, read> f_start: array<u32>;
@group(0) @binding(3) var<storage, read> f_result: array<u32>;
@group(0) @binding(4) var<storage, read_write> totals: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
__INDEX__
  var total = 0u;
  let n = f_result[f * 8u + 5u];
  if (f_result[f * 8u + 7u] == 1u && n > 0u) {
    let base = f_start[f];
    let last = base + n - 1u;
    let base_prefix = scan[base] - lengths[base];
    total = scan[last] - base_prefix;
  }
  totals[f] = total;
}
""".replace("__INDEX__", index)
