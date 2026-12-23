# Draft 11 GPU control IR (D/E shared contract)

Status: published by `gpu-front` (task-3, tree-0b2dde779145549a) before implementation, so the lowering side (`gpu-wasm`) can build against it. This is an additive API; the Draft 10 expression-only contract (`analyze`, `analyze_detailed`, `wasm_plan`, `wasm_module`) is unchanged.

## Public API

```python
from gpu.compiler import control_ir
result = control_ir(source, rules)   # rules = seed.api.load_rules()
```

`source` is the **unmodified** fool source text. `rules` is the same `{"ops": [[byte, prec, dir, sem], ...], "types": [[sem, left, right, result], ...]}` table used by `analyze`; it supplies the precedence/direction of the single-character rule operators (`+`, `*`) and their meaning IDs. The extended operators (`<<`, `>>`, `&`, `==`, `!=`, `<`, `<=`, `>`, `>=`) are fixed by the grammar with the bootstrap precedence (see below). No CPU preprocessing of the source: comments are skipped inside the GPU tokenizer, and the raw bytes are uploaded as-is.

### Result shape

```python
{
  "status": "ok" | "empty" | "rejected" | "unsupported",
  "diagnostics": [{"code": "E0001", "severity": "error", "start": int, "end": int, "args": []}, ...],
  "functions": [
    {
      "name": str,
      "param_count": int,
      "param_names": [str, ...],
      "local_count": int,                 # params + lets + for vars (u32 locals)
      "instructions": [{"op": int, "imm": int}, ...],
      "region": [start_tok, end_tok],     # optional diagnostic/audit fields
      "name_range": [start_byte, end_byte],
      "param_ranges": [[start_byte, end_byte], ...],
      "instruction_count": int,
    }, ...
  ],
  "tokens": [[kind, start_byte, end_byte], ...],   # GPU tokenizer output (comments skipped)
  "adapter": {...}, "dispatches": int,
  "gpu_computed": [...], "cpu_computed": [...],
}
```

- `status == "ok"`: diagnostic-free, `functions` in declaration order.
- `status == "empty"`: no tokens (empty/whitespace/comment-only document); `functions == []`.
- `status == "rejected"`: at least one error diagnostic; `functions == []`. `diagnostics` is sorted by `(start, end, code, args)` and uses UTF-8 byte offsets (half-open). `E0001` syntax, `E0002` type mismatch, `E0003` undefined identifier, `E0004` literal out of u32 range, `E0005` duplicate function name, `E0006` control-flow error (missing return / assignment to a read-only name / duplicate local / loop bound), `E0007` unsupported construct (see below). The numeric code of unsupported constructs may be refined; the `code` string is authoritative.
- `status == "unsupported"`: a construct outside the subset was recognized (same as rejected but flagged); `functions == []`.
- Instruction immediates are plain Python `int`s in `0..0xFFFFFFFF` (u32 bit patterns). `i32.const` carries the u32 literal value; a lowering stage applies its own SLEB encoding.

## Instruction plan (one per function, per-function `instructions`)

Typed Wasm-style opcodes with one u32 immediate each (0 when unused). No bytes, lengths, offsets or sections are produced here; that is the lowering stage's job.

| Opcode | Wasm name | imm | Notes |
|---:|---|---|---|
| `0x41` | `i32.const` | u32 literal | decimal u32, checked on the GPU |
| `0x20` | `local.get` | local index | params first in order, then `let`s and `for` vars in declaration order |
| `0x21` | `local.set` | local index | `let` initialisation and assignment |
| `0x6a` | `i32.add` | 0 | `+` |
| `0x6c` | `i32.mul` | 0 | `*` |
| `0x74` | `i32.shl` | 0 | `<<` |
| `0x76` | `i32.shr_u` | 0 | `>>` |
| `0x71` | `i32.and` | 0 | `&` |
| `0x46` | `i32.eq` | 0 | `==` |
| `0x47` | `i32.ne` | 0 | `!=` |
| `0x49` | `i32.lt_u` | 0 | `<` |
| `0x4b` | `i32.gt_u` | 0 | `>` |
| `0x4d` | `i32.le_u` | 0 | `<=` |
| `0x4f` | `i32.ge_u` | 0 | `>=` (unsigned; `0x4e` is signed `ge_s` and is not used) |
| `0x04` | `if` | `0x40` (empty block type) | condition is the preceding i32 (u32 0 = false) |
| `0x05` | `else` | 0 | only inside an `if` that has an `else` |
| `0x0b` | `end` | 0 | closes `if`, `else`, `block`, `loop`, and the function body |
| `0x02` | `block` | `0x40` | `for` loop exit block |
| `0x03` | `loop` | `0x40` | `for` loop header |
| `0x0d` | `br_if` | label depth | `for` exit: `br_if 1` |
| `0x0c` | `br` | label depth | `for` back-edge: `br 0` |
| `0x0f` | `return` | 0 | expression value is on the stack before it |
| `0x00` | `unreachable` | 0 | padding emitted once before the final function `0x0b`: it makes the implicit fall-through path polymorphic when every `return` sits inside an `if`/`else` arm (the arms have empty block type), and is harmless after a final `return` |

Function body: statements in order, then `0x00 0x0b` (`unreachable`, `end`). A function with a final `return` ends `... 0x0f 0x00 0x0b`. Multiple `return` statements are allowed (e.g. one per `if`/`else` arm); a function with no `return` at all is rejected (E0001). The block stack is checked on the GPU.

### `if`

```
<condition expression, i32 result>
0x04 0x40
  <then statements>
[0x05
  <else statements>]
0x0b
```

`else if` is **not part of the verified Draft 11 subset** (the current frontend
does not emit a valid nested module for it).  Use `if`/`else` with a single
statement block per arm; this does not affect the unmodified `mul32` target.

### Bounded `for i in lo..hi { body }`

`lo` and `hi` are u32 expressions evaluated once at loop entry (the upper bound is not re-evaluated). `i` is a read-only loop variable in its own scope; the body cannot assign to it or to a parameter.

To evaluate `hi` exactly once, the compiler allocates a **hidden u32 temporary local** for each `for` statement. Hidden temps are numbered **after all user locals** (params, then `let`s and `for` variables in declaration order, then one temp per `for` statement in source order); they are included in `local_count` and are never named in source. The loop header then compares `local.get i` with `local.get temp`.

```
<lo>
0x21 i              # i = lo   (emitted before hi is evaluated: the Wasm stack holds lo when local.set i runs)
<hi>
0x21 t              # t = hi   (t: hidden upper-bound temp, evaluated once)
0x02 0x40           # block (exit target: depth 1 from inside)
0x03 0x40           # loop  (back-edge target: depth 0 from inside)
  0x20 i
  0x20 t
  0x4f 0            # i >= t   (i32.ge_u, unsigned)
  0x0d 1            # br_if 1  -> exit the block when i >= t
  <body statements>
  <i>
  0x41 1
  0x6a 0            # i + 1
  0x21 i            # i = i + 1
  0x0c 0            # br 0     -> back to the loop header
0x0b                # end loop
0x0b                # end block
```

Zero iterations when `lo >= hi` (u32 compare). The exit test is `i32.ge_u` + `br_if 1`; no `i32.eqz` is used. `local_count = param_count + (#lets) + (#for variables) + (#for statements)`.

### Precedence (bootstrap-compatible)

Larger number binds tighter. Comparisons: 5. `&`: 6. `<<`, `>>`: 8. `+`: from `rules` (`10` in v1). `*`: from `rules` (`20` in v1). All binary operators are left-associative. Rule operators keep the direction column of `rules`. Parentheses override.

### Subset

ASCII only; `//` line comments (skipped by the GPU tokenizer, UTF-8 byte ranges preserved); `fn name(p: u32, ...) -> u32 { ... }` with zero or more u32 parameters; `let x: u32 = expr`; assignment `x = expr`; `if cond { ... } [else { ... }]` (no `else if`); `for i in lo..hi { ... }`; `return expr`; expression statements are not supported; binary operators listed above; parentheses; decimal u32 literals. Unsupported constructs (`while`, `break`, `continue`, `else if`, calls, `bool`/`[u32]` types, arrays, `|`, `^`, `/`, `%`, unary operators, `true`/`false`, `/* */`, hex) are rejected. Diagnostics for constructs outside the subset are coarse: type misuse and duplicate names may be reported as E0003/E0001 rather than the ideal E0002/E0005. A function may use at most 8 local slots (parameters, `let`/`for` variables and hidden bound temps included).

## Host split

GPU: tokenizer (comments included), token scatter, function placement, per-function control-flow parse, type check, local numbering and instruction emission into a u32 instruction buffer (`op`, `imm` pairs). CPU: UTF-8 encoding, buffer allocation/upload, dispatch encoding, readback and JSON shaping only. No CPU-side tokenizer, parser, type checker, local allocator or instruction encoder exists in this path.
