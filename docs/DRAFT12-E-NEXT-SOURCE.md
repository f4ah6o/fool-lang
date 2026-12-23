# Draft 12 task E — next real source (`bootstrap/lexer.fool`) and parallelism

Status: **inventory complete; Draft 11 control-path measurements and CPU Stage1 baseline done on the real GPU; Draft 12 program-path (`program_ir` + `program_wasm`) result for `lexer.fool` NOT yet measured** (the frontend kernel was still being fixed at 19:31 JST; see §3.1). This file is updated by rerunning [draft12-e-measure.py](../gpu/compiler/results/draft12-e-measure.py); raw data: [draft12-e-next-source.json](../gpu/compiler/results/draft12-e-next-source.json).

Environment: macOS, Python 3.13, wgpu 0.33, numpy, Node; adapter **Apple M4 / Metal / IntegratedGPU** (real integrated GPU, not a software adapter). Times are host wall clock (`time.perf_counter_ns`), no GPU hardware timestamps, no speedup claims. No file under `gpu/compiler/*.py`, `bootstrap/`, `spec/`, `README.md`, `STATUS.md` was edited by task E.

## 1. `bootstrap/lexer.fool` construct inventory

[lexer.fool](../bootstrap/lexer.fool): 124 lines, 3102 bytes, sha256 `da02e561872139444aa50b92490f254c1e49d65fae7ba0cddb9d1eab3f4a63e0`, 8 top-level functions, 2 comment lines (`//`, no block comments, ASCII only).

| fn | line | if | for | let | return | `len` | index | bool ret | `[u32]` param | calls |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `digit` | 2 | 1 | 0 | 0 | 2 | 0 | 0 | ✓ | – | `digit` (self name) |
| `letter` | 7 | 4 | 0 | 0 | 5 | 0 | 0 | ✓ | – | – |
| `word` | 15 | 1 | 0 | 0 | 2 | 0 | 0 | ✓ | – | `digit`, `letter` |
| `resume_at` | 21 | 5 | 1 | 0 | 6 | 3 | 4 | – | ✓ | `len` |
| `token_end` | 32 | 44 | 1 | 3 | 24 | 10 | 11 | – | ✓ | `word`, `len` |
| `op_index` | 82 | 1 | 1 | 0 | 2 | 0 | 0 | – | – | `op_rows`, `op_at` (v1 rules table) |
| `token_kind` | 89 | 18 | 1 | 1 | 19 | 0 | 2 | – | ✓ | `letter`, `digit`, `op_index` |
| `decimal` | 114 | 4 | 1 | 2 | 4 | 0 | 1 | – | ✓ (`check: bool`) | – |

Constructs used (line references):
- Functions `fn name(p: u32, ...) -> u32 | bool` (L2, L7, L15 return `bool`; L21, L32, L89, L114 take `s: [u32]`).
- `let x: u32 = expr` (L33, L38, L90, L115), assignment `n = expr` (L120), `return expr` (L4, L17, L29 …), `true`/`false` literals.
- `if cond { ... }` with no `else` anywhere (78 `if`); single-line nested `if word(prev) { if word(c) { return 0 } }` (L41).
- `for i in lo..hi { ... }` (L25, L74, L83, L93, L116) with bounds `(i + 2)..len(s)`, `next..len(s)`, `0..op_rows()`, `i..end`.
- Operators: `==` (52), `!=` (3), `<` (11), `<=` (3), `>` (11), `>=` (1) yielding `bool`; `+` (18), `<<` (2, L120); parentheses and precedence `((n << 3) + (n << 1)) + d` (L120); u32 wraparound literals `4294967295` (L40), `4294967248` (L117).
- `bool` parameter `check` (L114); bool-returning functions `digit`, `letter`, `word`; bool values compared `word(s[j]) == false` (L75).
- Arrays: `s[i]`, `s[next]`, `s[j]` indexing at L22, L24, L26, L27, L33, L40, L54, L57, L60, L63, L64, L67, L68, L71, L75, L90, L93, L117 (18 sites); `len(s)` 13 times (L23, L25, L29, L54, L57, L60, L63, L64, L67, L68, L71, L74, L77).
- Calls: `digit(c)` (L16, L92), `letter(c)` (L17, L91), `word(c)`/`word(prev)`/`word(s[j])` (L41, L73, L75), `digit(s[j])` (L93); forward references to the v1 rules table `op_rows()` (L83) and `op_at(row, 0)` (L84).
- Not used: `else`, `while`, `break`, `continue`, `match`, `struct`, `enum`, expression statements, non-ASCII, block comments.

Dependency closure in source order: all 8 lexer declarations; `op_rows`/`op_at` are top-level declarations of [v1.fool](../language/v1.fool) (unmodified bytes 0..982 = header comment, `op_rows`, `op_at` including its trailing comment). So the "lexer.fool plus only the declarations it needs" source is `v1.fool[:982]` + `"\n"` + unmodified `lexer.fool` (4085 bytes, sha256 `ef03d83d96f7e536219c55a708670487386b290f6efd6f18f18b0a9a0986b18b`; `op_at` is complete and followed by its comment, which mentions `op_rows` — that is why Draft 11 reports a spurious `op_rows` E0004 at 3105 in that variant). Concatenated compiler source `S = bootstrap.compiler_source()`: 324257 bytes, 6827 lines, sha256 `c7486bfebcebc5dc0991d5ee094f7df97250da728ee416e177997b6cf9dbe446`; order = v1 rules (8 fns) + lexer (8) + parser (51) + wasm (5) + module (44) + driver (87) = 203 declarations.

CPU baseline (real Stage1 compiler wasm from Seed C0 on `S`: 56423 bytes, sha256 `5b8e231a24e0eb50e243db535b59a898d87a00a983364df4a2660c17aa4d468c`, run through `bootstrap.abi` / `host10.mjs`, ABI v2):
- `lexer.fool` alone → rejected: `status=2, error_name=name, position=2122` (line 83, byte 2122 = `op_rows` — the v1 rules table is not in the document).
- `v1.fool[:982] + "\n" + lexer.fool` → accepted, 2716-byte Wasm (sha256 `afe405eb…d2db7f88`), e.g. `digit(47)=0, digit(48)=1, digit(57)=1, digit(58)=0`, `letter(64)=0, letter(95)=1, letter(96)=0, letter(97)=1, letter(122)=1, letter(123)=0`, `token_kind('/','/')=4` (Node/V8 execution of the Stage1-built module).

## 2. Unmodified sources through the GPU paths

### 2.1 Draft 11 control path (`Engine.control_ir` + `control_wasm.encode_plan_gpu`) — real GPU

| source | bytes | Draft 11 frontend | first diagnostic (code, UTF-8 bytes, text, line) | encoder |
|---|---:|---|---|---|
| `language/v1.fool` (unmodified) | 2468 | `unsupported`, 58 dispatches | `E0004` [1131,1138) `op_rows` L40; also `type_rows` L75, `mul32` L104 (calls are unsupported; the parser treats the callee name as an undefined identifier) | not run (frontend not ok) |
| `bootstrap/lexer.fool` (unmodified) | 3102 | `unsupported`, 58 dispatches | `E0003` [90,94) `bool` L2 (`digit` return type); then `bool` L7, L15; `E0001` [474,474) at `resume_at` L21 (`[u32]` parameter); `E0001` [726,726) at `token_end` L32; `E0004` [2122,2129) `op_rows` L83; … | not run |
| `v1.fool[:982] + "\n" + lexer.fool` (unmodified decls) | 4085 | `unsupported`, 58 dispatches | `E0003` [1073,1077) `bool` L38 (first `-> bool` function); then `bool` L43, L51; `E0001` [1457,1457) `[u32]` param (L57, the `s` of `resume_at`); `E0001` [1709,1709) L74; `E0004` [3105,3112) `op_rows` (mentioned in the comment after `op_at`); … | not run |

The Draft 11 frontend therefore handles none of the real lexer; its subset has no `bool` return/param, no `[u32]` parameter, no indexing, no `len`, no calls, and no module-level rules-table access. **Largest real source accepted end-to-end by the Draft 11 GPU path is still the single extracted unmodified `mul32` (153 bytes; Draft 11 evidence), not a whole file.** Draft 12's `program_ir` addresses calls/bool-return/else-if; arrays/len/indexing are not in its v12 contract either (see §2.3).

### 2.2 First unsupported construct — what the v12 contract expects and what to check

- `program_ir` declaration kernel ([program_ir.py](../gpu/compiler/program_ir.py) `_WGSL_DECL`): parameters must be `name: u32`; `bool` → `E0007` at the type token; any other type (`[u32]`) → `E0001` at the `[` token; return type `bool` → `E0007`, otherwise only `u32`. So the expected first diagnostic for unmodified `lexer.fool` is **`E0003`/`E0007` on the return type `bool` at bytes [90,94) (line 2)** (the `digit` header), and for the rules-prefixed closure it is `bool` at the `letter`/`word` return or the first `[u32]` parameter at byte ~1457. These offsets were computed from the checked-in shader text, not yet observed from a completed GPU run (see §3.1).
- Minimal counterexamples to use once the path is callable (all are rejected, no module bytes):
  - `fn f(s: [u32], i: u32) -> u32 { return s[i] }` — `[u32]` parameter (E0001 at `[`) and indexing.
  - `fn f(s: [u32]) -> u32 { return len(s) }` — `len` builtin not defined (E0003 on `len` after the parameter error).
  - `fn f(x: u32) -> bool { return x == 1 }` — `bool` return (E0007).
  - `fn f(x: bool) -> u32 { return 1 }` — `bool` parameter (E0007).
  - `fn g(x: u32) -> u32 { return x + 1 } fn f(x: u32) -> u32 { return g(x) }` — should be **accepted** by v12 (call support, forward/backward).
- Next extension points (not modified here):
  - `program_ir.py`: `_WGSL_DECL` parameter loop (accept `[u32]` as a reference type with a declared length source) and return-type branch (`bool`); `_WGSL_FRONT` `parse_expr` operand branch (postfix `[index]` with bounds check → `i32.load` on a linear-memory parameter; `len(s)` intrinsic → the slice length, or a `(ptr, len)` ABI); call argument ABI for reference parameters; type table `bin_ty`/`local` types for bool equality; private `locals`/`nodes`/`out` arrays (`MAX_LOCALS=128`, `MAX_FRAMES=64`, `nodes/val 256`, `out 16384`) and the `MAX_INSTRUCTIONS=16384` cap for larger real functions; the `pir_front` kernel currently needs splitting for naga/Metal compile time.
  - `program_wasm.py`: `program_ops_shader` opcode table (new load/len opcodes and their lengths), `program_bytes_shader` (SLEB/ULEB for load offset/align), type section emission in `program_frame_shader` (mixed signatures: `(i32,i32)->i32` for `(ptr,len)` slices, one type entry per distinct signature instead of per function), and call target encoding (`call` already in the table).
  - The 128-local private table and 16384-instruction kernel cap are the first resource limits likely hit by `module.fool`/`driver.fool` (largest functions), not by `lexer.fool` (largest is `token_end`: ~44 `if`s, 24 returns).

### 2.3 Draft 12 program path (`program_ir` + `program_wasm.encode_program_gpu`) — NOT YET MEASURED

Attempt log (fresh processes, real GPU):
- 18:46 — any `program_ir` call failed GPU validation of the `pir_decl` shader: `Function [1] 'kw' is invalid … tok_is(i, 101u, 110u, 117u, 4u) … Requires 6 arguments, but 5 are provided` (a WGSL source bug; reported to b-program-ir).
- 19:05–19:29 — after the fix, `program_ir('fn f(x:u32)->u32{return x+1}', rules)` stalled inside `device.create_compute_pipeline` for the `pir_front` kernel (>100 s; faulthandler: `wgpu_native/_api.py create_compute_pipeline ← engine.py _pipeline ← program_ir.py program_ir_engine`). Earlier kernels compiled in 0.01–0.38 s (`pir_decl` 0.38 s, `pir_graph` 0.07 s). No result was returned.
- 19:31 — lead asked all teammates to stop GPU probes while b-program-ir splits the frontend kernel; this report therefore marks the program-path result as pending. Rerun command: `.venv/bin/python gpu/compiler/results/draft12-e-measure.py` (it fills `program_path_results` and `timings_program_path` in the JSON and the tables below). No Draft 12 GPU-compiled `lexer.fool` module exists yet; **no unmodified `lexer.fool` has passed the GPU program path as of this report**.

## 3. Wall-clock measurements (Draft 11 control path, real GPU, Apple M4/Metal)

Engine init 302.8 ms; rules load 0.002 ms; each case ran cold then 3 warm repeats (`--quick`). `frontend` = `Engine.control_ir` wall (includes tokenize/scatter/depth/fn placement phase 1, the per-function control_flow kernel and readback); `encoder` = `control_wasm.encode_plan_gpu` wall (includes its `stage_ms` per-stage dispatch encode and module readback). `stage_ms` are host-observed dispatch-encode times inside the encoder (not GPU kernel durations); `submit` is `queue.submit` only. Warm numbers are noisy because the machine was also running other agents' GPU jobs.

| workload | bytes / functions | cold frontend ms (dispatches) | cold encoder ms (dispatches) | module bytes | warm total ms (median of 3; min–max) |
|---|---|---:|---:|---:|---|
| one large function, 64 sequential `let`s | ~2.4 KB / 1 | 208.1 (54) | 151.5 (16) | 505 | 1096.0 (276.7–1148.3) |
| 8 synthetic functions (v1 style, `let` + `*` + return) | 8 | 422.3 (46) | 304.7 (20) | 240 | 713.3 (259.5–871.1) |
| 64 independent functions | 64 | 214.9 (58) | 203.4 (29) | 1497 | 252.4 (250.4–1165.8) |
| 128 independent functions | 128 | 873.0 (62) | 694.9 (32) | 3385 | 1123.9 (467.8–25818.5) |

Encoder `stage_ms` (cold, ms): one large function — `control_ops` 0.05, `scan_u32` 0.11, `control_offsets` 0.02, `control_totals` 0.03, `control_bytes` 0.02, `scan_body_entries` 0.0007, `control_frame_plan` 0.02, `scan_export_entries` 0.0002, `control_frame_functions` 0.02, `control_frame_bodies` 0.03, `submit` 0.10, `total_encode` 0.41; 128 functions — `control_ops` 0.09, `scan_u32` 0.32, `control_offsets` 0.03, `control_totals` 0.06, `control_bytes` 0.04, `scan_body_entries` 0.18, `control_frame_plan` 0.05, `scan_export_entries` 0.17, `control_frame_functions` 0.05, `control_frame_bodies` 0.06, `submit` 0.22, `total_encode` 1.30. Full per-stage numbers for all cases and the exact generated sources are in the JSON.

What the numbers say: the encoder itself is cheap (≈0.4–1.3 ms encode/submit for these plans, 16–32 dispatches); the cold wall time is dominated by first-time WGSL/naga/Metal pipeline compilation (`create_compute_pipeline`), which is why cold ≫ warm and why warm samples swing when other GPU jobs compete. Per-case warm frontend/encoder split was not captured in this run (the Draft 11 `control_ir` does not return its internal `timings_ms` in the plan dict); it will be captured by the program-path section when that path is callable. No speedup is claimed; this is not a CPU-vs-GPU comparison (the CPU Stage1 compile of the 4085-byte closure took 70 ms wall including Node startup, the GPU cold total for a comparable 128-function synthetic was 1.6 s — different implementations and different outputs, so no conclusion about relative speed).

## 4. What `gid.x` handles — intra-function sequential work vs inter-function parallelism

- **Draft 11/12 frontend**: every kernel that parses/lowers functions dispatches **one invocation per function**; `gid.x` is the function ID in declaration order (the `reverse_functions` audit maps `gid.x → F-1-gid.x`). Inside one function, **all statements, expressions, `if`/`else`/`for`/`return`, local numbering and instruction emission are executed sequentially by that single invocation**. There is no parallel statement evaluation and no intra-function parallelism. Parallelism is **inter-function** (independent functions proceed concurrently across invocations; 64 invocations per workgroup, so 8 functions occupy one workgroup, 64 functions one workgroup, 128 functions two) and data-parallel over tokens/bytes/instructions in the scan, scatter, placement, length, offset, byte and frame kernels (`gid.x` = token, byte, instruction slot or function slot as labelled per kernel).
- Consequence for one huge function: it gets **exactly one invocation** in `parse`/`control_flow`/`pir_front`; its wall time is that invocation's sequential work plus the O(log N) Hillis–Steele scan dispatches over its tokens/instructions. Many functions fan out across invocations/workgroups, but each still runs sequentially inside. For `lexer.fool`, 8 functions = 8 invocations of the per-function kernel (one workgroup), the largest being `token_end` with 44 `if`s and 24 returns; `digit`/`letter`/`word` are tiny and finish first but cannot start before the shared tokenizer/placement phase completes.
- **Encoder**: `program_ops`/`program_offsets`/`program_bytes` use `gid.x` per instruction slot (P = next power of two of N instructions; padding slots inert); `program_totals`/`program_body_entries`/`program_body_lens`/`program_export_entries`/`program_frame_funcs`/`program_frame_bodies` use one invocation per function (F); `program_frame` uses a single invocation (scans all names/entries sequentially). Prefix scans over P and F are separate dispatches per step. Draft 11 `control_wasm` uses the same shape (per-instruction slots, per-function slots, one frame-plan invocation).

## 5. Unexecuted / limits / how to reproduce

- Draft 12 program path on `v1.fool`, `lexer.fool`, and the rules closure: **not measured** (frontend pipeline compilation hang at 19:31, see §2.3). No GPU-compiled lexer module exists yet. The minimal counterexamples of §2.2 have not been run through `program_ir` either; their expected diagnostics are derived from the shader text.
- Arrays/`len`/indexing/bool parameters/`[u32]` are outside the Draft 12 v12 subset (same as Draft 11); no implementation was changed by task E.
- No GPU hardware timestamps: per-kernel GPU durations are not separated from queue wait/readback; only host wall clock, `queue.submit` and `engine._read` durations are reported.
- No software-adapter run, no CPU-vs-GPU speedup claim; warm samples were taken while other agents were running GPU jobs (variance is real, not smoothed).

Reproduce:
```bash
export PATH="$PWD/.cache/lean/bin:$PWD/.venv/bin:$PATH"
.venv/bin/python gpu/compiler/results/draft12-e-measure.py            # full: inventory + Draft 12 program path + Draft 11 + CPU Stage1
.venv/bin/python gpu/compiler/results/draft12-e-measure.py --no-program --quick   # Draft 11 + CPU baseline only (used for this revision)
```
Outputs: [draft12-e-next-source.json](../gpu/compiler/results/draft12-e-next-source.json) (all numbers, sources, diagnostics, commands) and the script-generated markdown companion `gpu/compiler/results/draft12-e-next-source.md` (written by the full run).

## 追記（2026-12-23 23:34 JST）

M3 は到達した。未加工 `language/v1.fool` 全文が実 GPU の `program_ir`→`program_wasm` で 8 関数・681 bytes の単一 Wasm になり、`wasm-validate`、CPU Stage2/Stage3、独立期待値と全公開関数で一致した（[docs/STATUS.md](STATUS.md)）。上記の「Draft 12 プログラム経路は未測定」は 20:25 時点の記録である。次目標は `bootstrap/lexer.fool`（M4）で、最初の未対応操作は配列 `[u32]` 仮引数・`len`・境界検査付き添字・`bool` 戻り値の順に確認する。実装は未着手。
