# Draft 12 GPU program IR v12 (shared contract, working draft)

Status: **Draft 12 implementation reached M3 on the real GPU (2026-12-23).**
This is an additive API. The Draft 11 expression API (`analyze`, `wasm_plan`,
`wasm_module`) and the Draft 11 control API (`gpu.compiler.control_ir`,
`gpu.compiler.control_wasm.*`) keep their names and result shapes. `control_ir`
gains the all-paths return analysis fix (Draft 12 task A).

**Implementation status:** `program_ir` (task B) accepts unmodified
`language/v1.fool` on the real Metal GPU as 8 functions in declaration order;
`program_wasm` (task C) emits one 681-byte Wasm module that is byte-identical
to the independent canonical reference, passes `wasm-validate`, and executes
all 8 public exports matching CPU Stage2/Stage3 and independent expectations
(including 1,250 `mul32` pairs). M2 forward-reference two-function compilation
passes. `else if` chains are **not supported yet** (rejected with E0001);
`else { if ... }` nesting works and `v1.fool` does not use `else if`.
`calls` is one callee ID per call occurrence in source/emission order.
Tests live in `gpu/compiler/tests/test_program_ir.py` and
`test_v1_end_to_end.py` (discovered by the normal GPU suite).

## Public API

```python
from gpu.compiler import program_ir, program_wasm, program_compile
plan = program_ir(source, rules)          # raw source -> typed multi-function plan
result = program_compile(source, rules)   # GPU frontend + GPU encoder, full result dict
binary = program_wasm(source, rules)      # module bytes, raises ValueError when rejected
```

* `gpu/compiler/program_ir.py` owns the GPU frontend (declaration table, name
  resolution, call graph, per-function parse/typecheck/lowering).
* `gpu/compiler/program_wasm.py` owns the GPU encoder and the canonical CPU
  reference encoder (`program_reference_module(plan)`), used only for byte
  comparison in tests.
* The existing `gpu/compiler/wgsl.py`, `engine.py`, `wasm_wgsl.py` and
  `control_wasm.py` are not rewritten by B/C. `gpu/compiler/__init__.py` only
  re-exports the new functions.

No CPU tokenizer, parser, type checker, name resolver, local allocator,
instruction encoder, section layout or LEB encoder may run in the GPU path.
CPU duties are: UTF-8 encode, buffer allocation/upload, dispatch submission,
readback and JSON shaping.

## Plan shape

```python
{
  "status": "ok" | "empty" | "rejected" | "unsupported",
  "diagnostics": [{"code": "E0006", "severity": "error", "start": int, "end": int, "args": []}],
  "functions": [
    {
      "name": str,
      "param_count": int,
      "param_names": [str, ...],
      "local_count": int,          # params + lets + for vars + hidden bound temps
      "instructions": [{"op": int, "imm": int}, ...],
      "instruction_count": int,
      "calls": [int, ...],         # direct callee IDs, one per call occurrence in source order
      "name_range": [start, end],  # UTF-8 bytes, half-open
      "param_ranges": [[start, end], ...],
    }, ...
  ],
  "tokens": [[kind, start_byte, end_byte], ...],
  "adapter": {...}, "dispatches": int,
  "gpu_computed": [...], "cpu_computed": [...],
}
```

* Function IDs are **declaration order** (0-based), independent of any GPU
  completion order or fixed bit width.
* `status == "rejected"` / `"unsupported"` returns `functions == []` and never a
  valid module. `empty` means no tokens.
* Diagnostics are sorted by `(start, end, code, args)`; offsets are UTF-8 byte
  offsets, half-open.

## Instruction set

The Draft 11 control instruction set is kept:

| Opcode | Wasm | imm |
|---:|---|---|
| `0x41` | `i32.const` | u32 literal (SLEB at encode time) |
| `0x20` | `local.get` | local index (params first, then lets/for vars, then hidden temps) |
| `0x21` | `local.set` | local index |
| `0x6a` | `i32.add` | 0 |
| `0x6c` | `i32.mul` | 0 |
| `0x74` | `i32.shl` | 0 |
| `0x76` | `i32.shr_u` | 0 |
| `0x71` | `i32.and` | 0 |
| `0x46` | `i32.eq` | 0 |
| `0x47` | `i32.ne` | 0 |
| `0x49` | `i32.lt_u` | 0 |
| `0x4b` | `i32.gt_u` | 0 |
| `0x4d` | `i32.le_u` | 0 |
| `0x4f` | `i32.ge_u` | 0 |
| `0x04` | `if` | `0x40` |
| `0x05` | `else` | 0 |
| `0x0b` | `end` | 0 |
| `0x02` | `block` | `0x40` |
| `0x03` | `loop` | `0x40` |
| `0x0d` | `br_if` | label depth |
| `0x0c` | `br` | label depth |
| `0x0f` | `return` | 0 |
| `0x00` | `unreachable` | 0 |
| **`0x10`** | **`call`** | **callee function ID (declaration order, ULEB at encode time)** |

New in v12: `0x10 call`. `else if` is lowered to a nested `if`/`else` chain.
Every function body ends with the frontend-emitted `0x00 0x0b`
(`unreachable`, `end`); the encoder does not append another `end`.

### All-paths return analysis (must match CPU driver)

The analysis is on the source structure, not on the trailing `unreachable`:

* A statement list has a *falls-through* state. `return` makes it false.
* Any statement that begins while the current block already definitely
  returned is unreachable: reject with `E0006` at the **start byte of that
  statement**.
* `if c { A }` without `else`: never definitely returns (the else path falls
  through). `if c { A } else { B }`: definitely returns iff both `A` and `B`
  definitely return. `else if` is the nested-if rule.
* `for ... { A }`: never definitely returns (zero-iteration path), even if the
  body always returns.
* Nested blocks compose by the same rules.
* A function whose body does not definitely return is rejected with `E0006` at
  the **start byte of the closing `}` of the function body**.
* Rejected sources produce no module bytes.

Reference CPU Stage2 results (position is the UTF-8 byte offset):
`if x == 1 { return 7 }` (no else) → E0006 at final `}`;
`for i in 0..x { return i }` → E0006 at final `}`;
`return x return 1` → E0006 at the second `return`;
`if ... { return 7 } else { return 8 }` → accepted;
`if ... { return 7 } return 8` → accepted.

## Name resolution and declarations (GPU)

A GPU declaration kernel builds, from the token stream and function regions
placed by the existing tokenizer/scatter, the declaration table: name token
range, parameter count, parameter names, reserved-name and duplicate checks.
The body parser resolves a call `name(args...)` against that table, so forward
references work and the emitted `call` immediate is the declaration-order ID.

* 0..32 parameters are supported (per-function type entries).
* Call argument count and types must match; calls return `u32`.
* Undefined callee → `E0003`; duplicate function name → `E0005`; reserved name
  `memory` → `E0005`; wrong argument count/type → `E0002`.
* Direct, mutual and indirect recursion are rejected with `E0006`. The check is
  a GPU kernel over the call graph (bitset transitive closure or equivalent);
  host code must not inspect the graph to decide.
* Function count limit: at least 2048 functions on the GPU path. Over the limit
  → explicit diagnostic (not a crash / silent truncation).

## Encoder layout (canonical, GPU)

The GPU encoder writes one Wasm 1.0 module with these sections in order:

1. magic + version `00 61 73 6d 01 00 00 00`.
2. Type section (id 1): count = F; entry f is
   `60 <param_count[f]> 7f*param_count[f] 01 7f` (one entry per function,
   type index = function index).
3. Function section (id 3): count = F; type index f for each function.
4. Memory section (id 5): `01 00 01`.
5. Export section (id 7): count = F + 1; for each function in declaration
   order `ULEB(len(name)) name 00 ULEB(f)`; then
   `ULEB(6) "memory" 02 00`.
6. Code section (id 10): count = F; per function:
   `ULEB(body_size) locals instruction_bytes 0b`, where
   `locals = 00` when `local_count == param_count`, otherwise
   `01 ULEB(local_count - param_count) 7f`; `body_size` includes the locals
   declaration and the final `0b`. `instruction_bytes` are the plan
   instructions, including the frontend-emitted trailing `0b`.

All multi-byte integers use **canonical minimal** unsigned/signed LEB128:
`i32.const` uses signed SLEB for the 32-bit value; locals, labels, call
targets, names, body sizes, section sizes, counts and indices use ULEB.
Section payload lengths include the count vector. No custom/data/start sections.
The CPU reference encoder in tests must be independent of the GPU shader code.

## Limits and resources

* Function count: up to 2048 on the GPU path; over-limit diagnostic.
* Parameters per function: 0..32.
* Local slots per function (params + lets + for vars + hidden temps): at least
  64 supported; report actual GPU buffer/private-array consumption for the
  7/8/9 boundary. The Draft 11 "8 local slots" limit must not be the reason to
  reject valid programs.
* Instruction count per function: at least 16384 (v1.fool is far below).
* Function name bytes: up to 255 per name (v1.fool is ASCII short names).
