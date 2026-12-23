# Draft 13 M4 — parser.fool dependency inventory and first failures

Owner: `d13-parser` (M4 analysis). Tree `tree-25e60247d5013420`. Read-only for
`gpu/compiler/program_ir.py`, `gpu/compiler/program_wasm.py`, `bootstrap/*`,
`qa/*`, `spec`, README, STATUS; lead integrates. No `git commit`/`git push`.

## 1. Question and method

Draft 13 completion condition 5 (instruction section 1.5, M4): after the
unmodified `language/v1.fool` + LF + `bootstrap/lexer.fool` compiles to a single
16-function Wasm from the real GPU, try adding the unmodified
`bootstrap/parser.fool` and its needed dependencies; reduce the first failing
construct and separate a parser failure from a lexer failure.

Input bytes under test (exact, no preprocessing):

    language/v1.fool  + "\n" + bootstrap/lexer.fool  + "\n" + bootstrap/parser.fool
    = 33,422 UTF-8 bytes, 67 declarations (8 + 8 + 51), no duplicate top-level names.

Source file SHA-256 prefixes: `language/v1.fool` `8ca850f002a3f210d825ba1c`,
`bootstrap/lexer.fool` `da02e561872139444aa50b92`, `bootstrap/parser.fool`
`6ab67aad52029d3f5a74555b` (all three are read-only inputs; unmodified).

The concatenation is exactly what `bootstrap.compiler_source()` prefixes
(`bootstrap/__init__.py:52-56`: rules, `lexer`, `parser`, `wasm`, `module`,
`driver`, joined by LF).

Two oracles were used:

* **CPU baseline**: `/tmp/fool-d12-baseline/stage2/stage2.wasm`
  (sha256 `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72`,
  85,233 bytes, manifest `overall_status: success`, generated
  2026-12-23T14:26:46Z) driven through `bootstrap.abi.compile` (ABI v2,
  `bootstrap/host10.mjs` + Node). Stage3 is byte-identical.
* **GPU frontend**: `gpu.compiler.program_ir.program_ir(source, rules)` with
  the rule tables loaded from `language/v1.fool`. Adapter: Apple M4, Metal,
  `IntegratedGPU`. The GPU frontend result is a plan; it is **not** the full
  generated module (see section 5 for what was and was not executed).

Reproduction (from the repository root, real GPU):

    export PATH="$PWD/.cache/lean/bin:$PWD/.venv/bin:$PATH"
    PYTHONPATH="$PWD" .venv/bin/python gpu/compiler/results/draft13-m4-try.py \
        --json gpu/compiler/results/draft13-m4-probe-v1-lexer-parser.json \
        language/v1.fool bootstrap/lexer.fool bootstrap/parser.fool
    PYTHONPATH="$PWD" .venv/bin/python gpu/compiler/results/draft13-m4-probe.py \
        --baseline /tmp/fool-d12-baseline \
        --json gpu/compiler/results/draft13-m4-probe-cases.json

CPU baseline on the same raw concatenation (`bootstrap.abi.compile`):

| stage | status | input bytes | output Wasm bytes | workspace_required | scratch_required |
|---|---:|---:|---:|---:|---:|
| stage2 | 0 (ok) | 33,422 | 18,765 | 802,224 | 12,901,564 |
| stage3 | 0 (ok) | 33,422 | 18,765 | 802,224 | 12,901,564 |

So the unmodified 67-function parser source is a valid Stage2/Stage3 program;
the compiler baseline already accepts it as one module. No parser failure on
CPU.

## 2. Inventory

### 2.1 Files, sizes, comments, syntax

| file | lines | fn decls | full-line `//` | inline `//` | non-ASCII | strings | globals | max brace depth |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `language/v1.fool` | 107 | 8 | 17 | 2 | 0 | none | none | 5 |
| `bootstrap/lexer.fool` | 124 | 8 | 2 | 0 | 0 | none | none | 4 |
| `bootstrap/parser.fool` | 923 | 51 | 43 | 0 | 0 | none | none | 13 |

All three files contain only `fn` declarations and comments: no `struct`,
`enum`, `match`, `while`, `break`, `continue`, `requires`, `ensures`, string
literals, character literals, or top-level constants. Every statement is one
of `let x: T = e`, `x = e`, `if c { .. } [else { .. } | else if c { .. }]`,
`for x in a..b { .. }`, `return e`, or a call used inside an expression or
condition (`digit(c)`). There are no expression statements, no recursion
(each function only calls earlier-declared functions or later functions via
the table below; the parser call graph is a DAG), no `else if` token sequence,
and no unary operators. Parameter bindings are never reassigned.

Operators used (outside comments), per file:

| operator | v1.fool | lexer.fool | parser.fool | notes |
|---|---:|---:|---:|---|
| `+` | 2 | 18 | 212 | u32 add; no `+` on `[u32]` |
| `-` | 0 | 0 | 0 | the `-` in `->` only; no subtraction, no unary minus |
| `*` | 0 | 0 | 0 | none in code (only inside `//` comments) |
| `/`, `%` | 0 | 0 | 0 | none (only inside `//` comments) |
| `<<`, `>>` | 1, 1 | 2, 0 | 3, 0 | shift by u32; right shift in v1 only |
| `&` | 1 | 0 | 1 | bitwise and: v1 `((b >> i) & 1)`, parser `(shift & 31)` |
| `\|`, `^`, `!` | 0 | 0 | 0 | `!` only as `!=` in lexer/parser |
| `==`, `!=` | 31, 0 | 52, 3 | 191, 90 | u32 (and bool in extended parser? see 2.3) |
| `<`, `>`, `<=`, `>=` | 31, 0, 0, 0 | 0, 0, 3, 1 | 0, 14, 0, 0 | `<`/`>` counts include shifts; parser compares `>` only |

`=` (assignment) is used 2 times in v1 (`acc = acc + ...` in `mul32`), 7 times
in lexer and 205 times in parser; every target is a `let` local. Literals
`true`/`false` appear 8 times in lexer and 33 times in parser. `len(x)` is
used 13 times in lexer and 13 times in parser, always `len(t)`/`len(s)` on a
`[u32]` parameter. Indexing is `s[i]`, `t[j]`, `d[i + mul32(lo, 4294967295)]`,
`a[p]`, `b[p]`, `a[i]`, `b[i]`, `t[pos]`, `s[a + 1]`, `s[j]`, `s[k]`,
`s[next]` — index expressions are u32 expressions over parameters/locals and
one call (`mul32`) in parser, none in lexer. Call arities in parser: 1 (52),
2 (85), 3 (131), 4 (6), 5 (20), 6 (1), 7 (12), 8 (5); the maximum logical
arity is 8 (`check_expr`), with up to 4 `[u32]` parameters in one signature
(`lookup`, `check_expr`, `check_block`, `ext_validate`, `ext_check_expr`).

Signatures with `bool`: lexer `digit`, `letter`, `word` return `bool`;
`decimal(s: [u32], i: u32, end: u32, check: bool) -> u32` takes a `bool`;
parser `same_name(s: [u32], a: u32, b: u32, c: u32, d: u32) -> bool`,
`is_operator(c: u32) -> bool`, `is_leaf_sym(c: u32) -> bool`,
`before(t: [u32], d: [u32], lo: u32, i: u32, j: u32) -> bool`. No parser
function takes a `bool` parameter.

### 2.2 Dependency closure of `bootstrap/parser.fool`

Closure of the 51 parser functions (callees resolved by name in the
concatenated source, `len` as a builtin):

* 51 parser functions: 36 are called from other parser functions; the other 15
  (`symbol`, `declaration_end`, `op_type`, `stmt_kind`, `else_end`,
  `stmt_returns`, `validate`, `param_type`, `meaning`, `immediate`, and the
  whole-tail wrappers `depth_at`, `parent_at`, `node_tag`, `first_leaf`,
  `next_post`) are public entry points for the document driver or test
  harness and are not called inside the closure.
* 8 lexer functions: `symbol` calls `token_kind`; `check_expr` and
  `ext_check_expr` call `decimal`; `is_operator`, `prec_of`, `dir_of`,
  `node_tag_r` call `op_index`; `token_kind` calls `digit`, `letter`,
  `op_index`; `op_index` calls `op_rows` and `op_at`. `resume_at`,
  `token_end`, `word` are in the lexer file but not called by parser.fool
  (they are needed by the lexer module and by v1+lexer's 16-function
  contract, so the file is included whole).
* 4 v1 functions: `op_rows`, `op_at`, `type_rows`, `type_at` (through
  `type_of` in `op_side`/`op_type`), and `mul32` (in `before`, `next_post_r`).
  `meaning_of` and `eval_ref` are not called by parser.fool.
* No function of `bootstrap/wasm.fool`, `bootstrap/module.fool` or
  `bootstrap/driver.fool` is referenced by the closure. Those files only
  matter for the full compiler source, not for M4's parser compile.

So the needed closure is exactly the three files: 51 + 8 + 8 = **67
functions**, and the `v1.fool + LF + lexer.fool + LF + parser.fool` input is
closed (no missing symbol, no duplicate name, CPU accepts it).

### 2.3 Functions and constructs (generated from the source)


### language/v1.fool (107 lines)

| line | fn | signature | constructs (u32 types omitted) |
|---:|---|---|---|
| 13 | `op_rows` | `fn op_rows() -> u32` | - |
| 17 | `op_at` | `fn op_at(row: u32, col: u32) -> u32` | if, == |
| 39 | `meaning_of` | `fn meaning_of(symbol: u32) -> u32` | for, if, == |
| 48 | `type_rows` | `fn type_rows() -> u32` | - |
| 52 | `type_at` | `fn type_at(row: u32, col: u32) -> u32` | if, == |
| 74 | `type_of` | `fn type_of(meaning: u32, left: u32, right: u32) -> u32` | for, if, == |
| 88 | `mul32` | `fn mul32(a: u32, b: u32) -> u32` | for, let, if, assign, shift, &, <, >, == |
| 99 | `eval_ref` | `fn eval_ref(meaning: u32, a: u32, b: u32) -> u32` | if, == |

### bootstrap/lexer.fool (124 lines)

| line | fn | signature | constructs (u32 types omitted) |
|---:|---|---|---|
| 2 | `digit` | `fn digit(c: u32) -> bool` | bool return, if, <= >=, < |
| 7 | `letter` | `fn letter(c: u32) -> bool` | bool return, if, <= >=, <, == |
| 15 | `word` | `fn word(c: u32) -> bool` | bool return, if |
| 21 | `resume_at` | `fn resume_at(s: [u32], i: u32) -> u32` | [u32] param, len, index, for, if, !=, <= >=, == |
| 32 | `token_end` | `fn token_end(s: [u32], i: u32) -> u32` | [u32] param, len, index, for, let, if, assign, <, >, == |
| 82 | `op_index` | `fn op_index(c: u32) -> u32` | for, if, == |
| 89 | `token_kind` | `fn token_kind(s: [u32], i: u32, end: u32) -> u32` | [u32] param, index, for, let, if, assign, !=, == |
| 114 | `decimal` | `fn decimal(s: [u32], i: u32, end: u32, check: bool) -> u32` | bool param, [u32] param, index, for, let, if, assign, shift, <, >, == |

### bootstrap/parser.fool (923 lines)

| line | fn | signature | constructs (u32 types omitted) |
|---:|---|---|---|
| 5 | `symbol` | `fn symbol(s: [u32], a: u32, b: u32) -> u32` | [u32] param, index, for, let, if, else, assign, shift, &, <, >, == |
| 50 | `same_name` | `fn same_name(s: [u32], a: u32, b: u32, c: u32, d: u32) -> bool` | bool return, [u32] param, index, for, let, if, assign, !=, <= >=, == |
| 60 | `issue` | `fn issue(field: u32, code: u32, index: u32) -> u32` | if, == |
| 65 | `param_at` | `fn param_at(k: u32) -> u32 { return 3 + (k << 2) }` | shift, < |
| 68 | `declaration_end` | `fn declaration_end(t: [u32], start: u32) -> u32` | [u32] param, len, index, for, if, == |
| 75 | `lookup` | `fn lookup(s: [u32], a: [u32], b: [u32], i: u32, count: u32) -> u32` | [u32] param, index, for, let, if, assign |
| 83 | `at` | `fn at(t: [u32], i: u32) -> u32` | [u32] param, len, index, if, <= >= |
| 89 | `cmp_meaning` | `fn cmp_meaning(c: u32) -> u32` | if, == |
| 100 | `bit_meaning` | `fn bit_meaning(c: u32) -> u32` | if, == |
| 107 | `is_operator` | `fn is_operator(c: u32) -> bool` | bool return, if, != |
| 113 | `is_leaf_sym` | `fn is_leaf_sym(c: u32) -> bool` | bool return, if, == |
| 121 | `prec_of` | `fn prec_of(c: u32) -> u32` | let, if, assign, !=, == |
| 132 | `dir_of` | `fn dir_of(c: u32) -> u32` | let, if, assign, !=, == |
| 142 | `op_side` | `fn op_side(m: u32, left: u32, right: u32) -> u32` | if, !=, <, >, == |
| 189 | `op_type` | `fn op_type(m: u32, left: u32, right: u32) -> u32` | if, !=, > |
| 197 | `call_span_end` | `fn call_span_end(t: [u32], i: u32, limit: u32) -> u32` | [u32] param, index, for, let, if, assign, == |
| 213 | `check_expr` | `fn check_expr(s: [u32], a: [u32], b: [u32], t: [u32], lo: u32, hi: u32, count: u32, field: u32) -> u32` | [u32] param, index, for, let, if, else, assign, !=, <= >=, <, >, == |
| 261 | `match_bracket` | `fn match_bracket(t: [u32], open: u32, limit: u32) -> u32` | [u32] param, index, for, let, if, assign, == |
| 273 | `match_paren` | `fn match_paren(t: [u32], open: u32, limit: u32) -> u32` | [u32] param, index, for, let, if, assign, == |
| 286 | `expr_end` | `fn expr_end(t: [u32], i: u32, limit: u32) -> u32` | [u32] param, index, for, let, if, else, assign, <= >=, >, == |
| 351 | `match_brace` | `fn match_brace(t: [u32], open: u32, limit: u32) -> u32` | [u32] param, index, for, let, if, assign, == |
| 363 | `open_of` | `fn open_of(t: [u32], i: u32, floor: u32) -> u32` | [u32] param, index, for, let, if, assign, == |
| 377 | `stmt_kind` | `fn stmt_kind(t: [u32], i: u32) -> u32` | [u32] param, let, if, assign, == |
| 384 | `stmt_end` | `fn stmt_end(t: [u32], i: u32, limit: u32) -> u32` | [u32] param, for, let, if, else, assign, !=, == |
| 403 | `else_start` | `fn else_start(t: [u32], i: u32, limit: u32) -> u32` | [u32] param, let, if, assign, !=, == |
| 416 | `else_end` | `fn else_end(t: [u32], i: u32, limit: u32) -> u32` | [u32] param, let, if, assign, !=, == |
| 430 | `stmt_returns` | `fn stmt_returns(t: [u32], i: u32, limit: u32, then_ret: u32, else_ret: u32) -> u32` | [u32] param, let, if, assign, !=, == |
| 442 | `check_block` | `fn check_block(s: [u32], a: [u32], b: [u32], t: [u32], start: u32, end: u32, count: u32, field: u32) -> u32` | [u32] param, index, for, let, if, else, assign, !=, <= >=, <, == |
| 494 | `validate` | `fn validate(s: [u32], a: [u32], b: [u32], t: [u32], field: u32) -> u32` | [u32] param, for, let, if, assign, !=, == |
| 521 | `validate_body` | `fn validate_body(s: [u32], a: [u32], b: [u32], t: [u32], field: u32, count: u32, p: u32) -> u32` | [u32] param, len, let, if, assign, !=, == |
| 542 | `param_type` | `fn param_type(t: [u32], k: u32) -> u32` | [u32] param, let, if, assign, == |
| 549 | `depth_at_r` | `fn depth_at_r(t: [u32], lo: u32, hi: u32, i: u32) -> u32` | [u32] param, index, for, let, if, assign, == |
| 558 | `before` | `fn before(t: [u32], d: [u32], lo: u32, i: u32, j: u32) -> bool` | bool return, [u32] param, index, let, if, assign, !=, <, >, == |
| 571 | `left_candidate_r` | `fn left_candidate_r(t: [u32], d: [u32], lo: u32, hi: u32, i: u32) -> u32` | [u32] param, for, let, if, assign |
| 580 | `parent_at_r` | `fn parent_at_r(t: [u32], d: [u32], lo: u32, hi: u32, i: u32) -> u32` | [u32] param, for, let, if, assign, == |
| 594 | `node_tag_r` | `fn node_tag_r(t: [u32], lo: u32, hi: u32, i: u32) -> u32` | [u32] param, index, let, if, assign, !=, <= >=, <, == |
| 609 | `meaning` | `fn meaning(tag: u32) -> u32` | if, >, == |
| 616 | `immediate` | `fn immediate(s: [u32], a: [u32], b: [u32], t: [u32], i: u32, count: u32) -> u32` | [u32] param, index, if, == |
| 624 | `first_leaf_r` | `fn first_leaf_r(t: [u32], lo: u32, hi: u32) -> u32` | [u32] param, index, for, if |
| 631 | `next_post_r` | `fn next_post_r(t: [u32], parents: [u32], lo: u32, hi: u32, i: u32) -> u32` | [u32] param, index, let, if, assign, <, == |
| 639 | `depth_at` | `fn depth_at(t: [u32], start: u32, i: u32) -> u32` | [u32] param, len |
| 643 | `parent_at` | `fn parent_at(t: [u32], d: [u32], start: u32, i: u32) -> u32` | [u32] param, len |
| 647 | `node_tag` | `fn node_tag(t: [u32], start: u32, i: u32) -> u32` | [u32] param, len |
| 651 | `first_leaf` | `fn first_leaf(t: [u32], start: u32) -> u32` | [u32] param, len |
| 655 | `next_post` | `fn next_post(t: [u32], parents: [u32], i: u32) -> u32` | [u32] param, len |
| 664 | `is_extended` | `fn is_extended(t: [u32]) -> u32` | [u32] param, len, index, for, let, if, assign, == |
| 676 | `ext_param_pos` | `fn ext_param_pos(t: [u32], k: u32) -> u32` | [u32] param, index, for, let, if, else, assign, == |
| 685 | `ext_validate` | `fn ext_validate(s: [u32], a: [u32], b: [u32], t: [u32], field: u32) -> u32` | [u32] param, len, index, for, let, if, else, assign, !=, == |
| 741 | `block_kind` | `fn block_kind(t: [u32], open: u32, floor: u32) -> u32` | [u32] param, index, for, let, if, assign, == |
| 753 | `ext_check_expr` | `fn ext_check_expr(s: [u32], a: [u32], b: [u32], t: [u32], lo: u32, hi: u32, field: u32) -> u32` | [u32] param, index, for, let, if, else, assign, !=, <= >=, <, == |
| 830 | `ext_check_block` | `fn ext_check_block(s: [u32], a: [u32], b: [u32], t: [u32], start: u32, end: u32, field: u32) -> u32` | [u32] param, index, for, let, if, else, assign, !=, <= >=, <, == |
### 2.4 Usage notes on the constructs

* `[u32]` arrays are **parameters only** in all three files. There is no array
  literal, no local array, no array return, no array assignment; arrays are
  passed to other functions (`lookup(s, a, b, i, count)`, `check_expr(s, a, b,
  t, ...)`, `same_name(s, a[i], b[i], a[p], b[p])`) and read with `s[i]` and
  `len(s)`. `ext_validate` and `ext_check_block` take 4 arrays each
  (`s`, `a`, `b`, `t`).
* `bool` values are returned (`digit`, `letter`, `word`, `same_name`,
  `is_operator`, `is_leaf_sym`, `before`) and passed (`decimal(..., check)`),
  compared to `true`/`false` with `==`/`!=`, and used directly as `if`
  conditions. `word` calls `digit(c)` and `letter(c)` as conditions; `digit`
  and `letter` return `false` on the first failing test and a final
  comparison `c <= 57` / `c <= 122` as a `bool` value.
* `for` ranges are `a..b` with `a`, `b` any u32 expressions including `len(t)`,
  `(start + 1)..len(t)`, `(open + 1)..(limit + 1)`, `floor..i`. The parser
  never assigns the loop variable. `let` bindings are u32 or bool, one per
  declaration, and some blocks declare the same name in sibling blocks
  (`ext_check_expr` declares `c` inside two arms; `ext_validate` declares `ty`
  in three branches).
* `if`/`else` blocks are used as statements. `else if` is not present. The
  `else { ... }` arm is attached to the nearest `if` in the source; the parser
  relies on that C-style dangling-else binding (`check_block`, `ext_check_block`).
* There are no comments inside string literals (no strings); every `//` is a
  line comment to the end of the line (LF only; files end with LF).

## 3. Historical snapshots (superseded by section 7)

> **Historical note.** Sections 3-6 were written while the shared frontend
> was still being edited. The final, lead-confirmed GPU result and the
> actual first unsupported construct are in **section 7** and **section 8**.
> The snapshots here are kept only as a record of the iteration.

Target frontend snapshot inspected (shared tree, modified but not committed by
other agents): `gpu/compiler/program_ir.py` sha256 prefix `a15b39626bf91581`
(1,991 lines, diff +323/-133 at the time of reading) and
`gpu/compiler/program_wasm.py` sha256 prefix `5872ccfb81282c80` (diff +39/-6).
Both files were being edited by other owners during this analysis; the lead
asked for GPU probes to be re-run only after the frontend is declared stable
and the 16-function v1+lexer passes. The observations below are therefore
marked by snapshot.

### 3.1 Supported (already in the target frontend)

From reading the WGSL kernels (`_WGSL_DECL`, `_WGSL_FRONT`, `_WGSL_GRAPH`) and
running small sources through `program_ir` on the GPU:

* `u32` parameters/returns, `let` (u32/bool/array), assignment to locals,
  `if`/`else` (no dangling-else gap on the tested `if .. { return } return ..`
  case in the commit-state frontend), `for x in a..b`, `return`, `==`, `!=`,
  `<`, `>`, `<=`, `>=`, `+`, `<<`, `>>`, `&` (on u32), `true`/`false`,
  comparison results typed `bool`, `bool` used as an `if` condition,
  whole-program name resolution, duplicate/undefined/arity/recursion
  diagnostics, all-paths return analysis.
* In the commit-state frontend (`bcccba4`): `u32` and `bool` in parameter
  and return position were **not** accepted by the declaration kernel (it
  accepted only `u32` parameters/returns: `if (p + 2u >= re || !kw(p + 2u,
  8u))`), `[u32]` parameters were rejected, `len(s)` and `s[i]` were rejected
  (E0001 at the expression start), `else if` was rejected (E0001 at the `{`),
  unary minus was rejected (E0001, same as CPU: CPU reports syntax error at
  byte 29 for `return -x`), and a call in operand position after `+` was
  rejected (`E0002` at the call name).
* In the in-progress Draft 13 frontend snapshot (`a15b39626bf91581`) the
  declaration kernel has been extended (`parse_ptype`/`parse_rtype`, lines
  224-246; `dsig`, `ptok`) for `bool`, `[u32]` parameters (base+length
  physical slots), `len(s)` (`is_len_call`, line 815; `arr_len`, 816) and
  `s[i]` (kind 5 node, bounds check + `i32.load` at lines 1053-1073), and
  `program_wasm.py` gained `i32.load` 0x28 with fixed memarg (`OP_I32_LOAD`,
  line 113; `p_classify`, 241; `program_ops_shader`, 260; `program_bytes_shader`,
  407). That snapshot did not compile even `language/v1.fool` alone cleanly
  at the moment it was read (section 3.3), so it is not a stable target for
  the "first unsupported construct" verdict.

### 3.2 First failure on the raw concatenation, per snapshot

**(a) Commit-state frontend (`bcccba4`, before other agents' edits).** The
raw 33,422-byte concatenation reaches the declaration kernel and is rejected
with diagnostics on the first non-`u32` signatures and on array parameters.
The first diagnostic in source order is in `bootstrap/lexer.fool` (`v1.fool`
is all `u32` and its eight declarations are accepted by the declaration
kernel):

* `fn digit(c: u32) -> bool` at raw byte 2559-2563, line 110 col 21:
  `E0007` (the old frontend's "type syntax" code; printed twice in the raw
  output because the declaration and frontend records both report it).
  CPU accepts `fn digit(c: u32) -> bool { ... }` (status 0, 115-byte module
  with i32 -> i32 ABI).
* `fn letter(c: u32) -> bool` (byte 2636-2640, line 115) and `fn word(c: u32)
  -> bool` (2799-2803, line 123): same `E0007` on `bool`.
* `fn resume_at(s: [u32], i: u32) -> u32` at byte 2943, line 129 col 17:
  `E0001` at the `[u32]` parameter. `token_end` (3195), `token_kind` (4683),
  `decimal` (5295, also `check: bool`) and the parser's 40 array-parameter
  functions follow; parser `same_name(...) -> bool` and `before(...) -> bool`
  also hit `E0007` (byte 8483, 8627, ...).

So with the commit-state frontend the **first unsupported construct in the raw
concatenation is a `bool` return type** (`digit`, lexer.fool:2), followed by
`[u32]` parameters (`resume_at`, lexer.fool:21) and `len(s)` / `s[i]`
(lexer.fool:23-29).

**(b) In-progress Draft 13 snapshot (`a15b39626bf91581`, 15:19 UTC).** On
the same raw concatenation `program_ir` returned `rejected`, 0 functions,
111 diagnostics over 67 declarations (each declaration got at least one
diagnostic), 118 dispatches, 37.7 s. The first diagnostic is `E0001` at byte
133 (line 3 col 67), inside the `v1.fool` header comment
`// Operator table rows are [ASCII byte, precedence, direction, meaning ID].`;
further diagnostics are `E0002` on `return`/`==` in `v1.fool` and `E0001` at
the `[u32]` parameter of `resume_at`. A minimal source without comments
(`fn f(x: u32) -> u32 { return x }` with a preceding `//` line) also failed
on `return` in that snapshot. The lead confirmed this snapshot was taken
mid-edit of `program_ir.py` by `d13-frontend`; it is not a final result and
must be re-run after stabilization. It is recorded only as a snapshot
(superseded by section 7).
A re-run at 15:23 UTC on the same snapshot (`a15b39626bf91581`) produced the
same 111 diagnostics (byte-for-byte equal list) in 21.6 s, 118 dispatches;
that re-run is saved as `gpu/compiler/results/draft13-m4-recheck.json`.

### 3.3 Minimal counterexamples (CPU baseline vs. GPU frontend)

Each source is compiled unmodified by the CPU baseline Stage2 and by the GPU
frontend; the JSON report (`gpu/compiler/results/draft13-m4-probe-cases.json`)
carries the full records. `E0001` = syntax, `E0002` = type, `E0007` = the
commit-state frontend's header-type syntax code (Draft 13 diagnostics use
E0001-E0006); byte offsets are UTF-8 bytes into the source.

| case | source | CPU baseline | GPU commit-state (`bcccba4`) | GPU snapshot `a15b3962` |
|---|---|---|---|---|
| bool return | `fn f(x: u32) -> bool { return true }` | ok, 115 B, `i32 -> i32` | E0007 at `bool` (16-20) | E0001 at 30 (end of body) |
| bool parameter | `fn f(b: bool) -> u32 { return 1 }` | ok, 115 B | E0007 at `bool` (8-12) | E0002 at `return` (23-29) |
| array parameter + index | `fn f(s: [u32], i: u32) -> u32 { return s[i] }` | ok, 137 B | E0001 at 8 (array type) | E0001 at 8 (twice) |
| array parameter, inert | `fn f(s: [u32], i: u32) -> u32 { return i }` | ok | E0001 at 8 | E0001 at 8 (twice) |
| `len` | `fn f(s: [u32]) -> u32 { return len(s) }` | ok, 112 B | E0001 at 8 | E0001 at 8 (twice) |
| bool comparison | `fn f(x: u32) -> bool { if x == 0 { return true } return x <= 5 }` | ok | E0002 at `==` (28) | E0002 at `==` |
| bit and | `fn f(x: u32) -> u32 { return x & 1 }` | ok | E0002 at `&` (31) | E0002 at `&` (31) |
| shift left | `fn f(x: u32) -> u32 { return x << 2 }` | ok | E0002 at `<<` (31) | E0002 at `<<` (31) |
| unary minus | `fn f(x: u32) -> u32 { return -x }` | **rejected** syntax at 29 | E0001 at 29 | E0001 at 29 |
| call after `+` | `fn a(x: u32) -> u32 { return x } fn f(x: u32) -> u32 { return 1 + a(x) }` | ok | E0002 at `a` (66) | E0002 at `a` (66) |
| two calls in one expression | `... return a(x) + b(x)` | ok | E0002 at `a` (95) | E0002 at `a` (95) |
| nested call `f(f(x))` | `fn f(x: u32) -> u32 { return x } fn g(x: u32) -> u32 { return f(f(x)) }` | ok | E0002 at inner `f` (64-65) | not re-run |
| nested call as argument | `fn b(x: u32, y: u32) -> u32 { return x + y } ... return b(a(x), 1)` | ok | E0002 at `a` (72-73, 109-110) | not re-run |
| `if` without `else`, return | `fn f(x: u32) -> u32 { if x == 0 { return 1 } return 2 }` | ok | E0002 at `==` (27) | E0002 at `==` |
| dangling else | `fn f(x: u32) -> u32 { if x == 0 { return 1 } else { return 2 } return 3 }` | **rejected** control_flow at 63 | E0002 at `==` (27) | E0002 at `==` |
| `else if` | `fn f(x: u32) -> u32 { if x == 0 { return 1 } else if x == 1 { return 2 } else { return 3 } }` | ok | E0002 at `==` (27) (syntax on a bool-free variant: E0001 at `{`) | E0002 at `==` (27) |
| `for` + `if`/`else` inside | `fn f(x: u32) -> u32 { for i in 0..x { if i == 1 { let t: u32 = 1 } else { let t: u32 = 2 } } return x }` | ok | E0002 at `for` (22) | E0002 at `for` (22) |

Note on the last rows: the GPU commit-state frontend has no `bool` type at
all (comparison results are typed as `i32`/u32), so `x == 0` as an `if`
condition is an `E0002` type error before reaching `for`/`else if`; the
bool-free `else if` counterexample (`fn f(x: u32) -> u32 { if x > 0 { return 1 } else if x < 0 { return 2 } else { return 3 } }`
— the one that gave E0001 at `{` in the earlier probe) isolates the `else if`
gap. Unary minus and
dangling-else are **CPU baseline** rejections too, so they are not GPU-only
regressions and are not required by the parser source.

Minimal extension points for the first three gaps (line numbers refer to the
snapshots named above; other owners implement):

1. `bool` parameter/return and bool typing. Declaration kernel:
   `_WGSL_DECL` (program_ir.py:213-...) parameter type check `if (p + 2u >= re
   || !kw(p + 2u, 8u))` and return check `if (p < re && kw(p, 8u)) { p += 1u; }
   else if (p < re && kw(p, 9u)) { err = 7u; ... }`; in the snapshot these
   are replaced by `parse_ptype` (224) / `parse_rtype` (234) returning type
   IDs and `dsig` (547). Frontend: `TY_BOOL`/`TY_U32`/`TY_ARRAY` (563-565),
   `bin_ty` (670), `push_node(TY_BOOL, ...)` for `true`/`false` (915-919),
   `resume_stmt` pending 2 return-type check (`if (ty != 1u)`) and pending 3
   `if` condition check (`if (ty != 2u)`), `finish_call` argument/return
   typing (1121). Encoder: `program_wasm.py` already encodes i32 parameters
   and results for every signature (bool is i32 physically); only the type
   ID mapping in the plan/export needs to stay consistent.
2. `[u32]` parameter ABI (base, length physical slots). Declaration kernel:
   `parse_ptype` array case (`is_sym(p, 91u) && ... kw(p + 1u, 8u) &&
   is_sym(p + 2u, 93u)`, snapshot 224-233), `arrbits`/`logty`/`phys` counters
   and `decl[d + 3u] = phys`. Frontend: `locals` entries of type `TY_ARRAY`
   with base slot `arr_base(li) = li + 1` and length slot `arr_len(li) = li
   + 2` (815-817), `find_local`/`add_local` signature checks, call argument
   checks in `parse_expr` (989-1023) and `finish_call` (1121). Encoder: no
   change needed for parameter slots (they are ordinary i32 params), but the
   export/type section must count physical parameters (`program_frame_sizes`,
   `program_frame_funcs` in program_wasm.py) and the plan `param_count` must
   be the physical count.
3. `len(s)` and `s[i]`. Frontend: `is_len_call` (815), the `len` branch of
   `parse_expr` (920-931) emits `local.get` of the length slot; the `s[i]`
   branch parses `[`/`]` as a bracket entry (`is_brack_entry`, 789; stack
   entry bit 0x40000000) and the emission at 1053-1073 emits index < length
   check, `unreachable`, `base + (index << 2)`, `i32.load` 0x28 imm 0.
   Encoder: `program_wasm.py` `OP_I32_LOAD = 0x28` (113), `p_classify` (241)
   returns class 7, `program_ops_shader` (260) rejects imm != 0 as
   `ST_BAD_MEMARG` (8), `program_bytes_shader` (407) writes opcode + `02 00`.

### 3.4 Other parser-relevant gaps observed in the commit-state frontend

* Call in operand position after a binary operator (`1 + a(x)`, `a(x) +
  b(x)`): `E0002` at the call name; the frontend's `parse_expr` /
  `after_operand` path reduces the operator stack before a call primary is
  completed. parser.fool uses nested calls in return position
  (`return issue(field, 1, len(t))`, `return depth_at_r(t, start, len(t), i)`,
  `return next_post_r(t, parents, 0, len(t), i)` at lines 537, 640, 644,
  648, 652, 656, 736) and `len(t)` inside `issue(...)`; `check_expr` calls
  `issue(field, 1, hi)` inside `if ... { return ... }` and
  `decimal(s, a[j], b[j], true)` inside a comparison, so both call-in-call
  and call-in-operand forms are needed.
* `else if` is rejected by the statement kernel in the commit-state frontend
  (`stmt_ready`, `else` branch); parser.fool does not use `else if`, so this
  is not on M4's parser path (it is on the Draft 13 brief's list).
* `bool` literals and comparisons as conditions require the `bool` type work
  (item 1) before `for`/`if` bodies of lexer/parser can be type-checked.

## 4. What the parser actually needs from the GPU pipeline

The raw parser source uses only the subset listed in section 2: `u32`, `bool`
and `[u32]`-parameter signatures, `let`/assignment, `if`/`else`, `for a..b`,
`return`, `len`, indexing, calls (including calls as arguments and nested
calls), `+`, `<<`, `>>`, `&`, comparisons, `true`/`false`, and `//` comments.
It does not need `else if`, unary minus, `-`/`*`/`/`/`%`/`|`/`^`/`!`,
strings, structs, recursion or linear-memory primitives. There is no
parser-specific syntax to special-case in `program_ir.py`: the same general
frontend features serve lexer, parser and ordinary user programs.

## 5. Executed / not executed (at the time of sections 3-4)

Executed on this machine (Apple M4, Metal, real GPU):

* CPU baseline Stage2 and Stage3 compile of the raw 33,422-byte concatenation:
  both status 0, 18,765-byte Wasm.
* GPU `program_ir` on the raw concatenation at the commit-state frontend
  (`bcccba4`, before edits) and at the in-progress snapshot
  `a15b39626bf91581`; the latter is recorded as a transient mid-edit snapshot
  per the lead's message.
* GPU `program_ir` and CPU baseline on the 15 minimal sources of
  `gpu/compiler/results/draft13-m4-probe.py` (CPU and GPU commit-state
  columns; the `a15b3962` column was collected by an ad-hoc probe in the same
  session, see the JSON report for exact byte offsets).
* Ad-hoc GPU probes: nested calls `f(f(x))`, `b(a(x), 1)`, `len(s)` inside a
  call, and comment-containing minimal sources (used only to classify the
  transient snapshot; not a deliverable verdict).

Not executed / not claimed:

* No `program_wasm` encoding or Node execution of a GPU-compiled parser
  module: no GPU frontend snapshot accepted the 67-function source, so there
  is no parser Wasm to validate or run.
* No full `bootstrap.compiler_source()` (adds `wasm.fool`, `module.fool`,
  `driver.fool`) through the GPU pipeline; those files are not in the parser
  closure (section 2.2) and belong to the later whole-compiler milestone.
* No 16-function v1+lexer verification was performed by this task; that is
  the lead/d13-frontend milestone.
* No change was made to `program_ir.py`, `program_wasm.py`, `bootstrap/*`,
  `qa/*`, `spec`, README or STATUS. `docs/DRAFT13-M4-PARSER.md` is the only
  documentation added; scripts and JSON reports are under
  `gpu/compiler/results/draft13-m4-*`.

## 7. Historical GPU result at snapshot `406e37a49fb07bf2` (superseded by section 9)

> **Historical note.** This section records the state *before* the lead's
> array-argument/call-bracket fixes. Section 9 is the current, successful
> M4 result. The JSON artifacts `draft13-m4-probe-v1-lexer-parser.json`,
> `draft13-m4-probe-cases.json` and `draft13-m4-module.json` now hold the
> final snapshot's output.

After the lead confirmed that the shared GPU frontend accepts unmodified
`language/v1.fool` + LF + `bootstrap/lexer.fool` (16 functions), the raw M4
concatenation was re-run on the real GPU.

Snapshot of the shared frontend used for the verdict:

* `gpu/compiler/program_ir.py` sha256 `406e37a49fb07bf2...` (mtime 00:54:35
  UTC, ~1,991 lines; the earlier `a15b3962`, `582de6a0`, `e56f6769`,
  `91c7176e` snapshots in section 3 were mid-edit and are superseded).
* `gpu/compiler/program_wasm.py` sha256 `5872ccfb81282c80...`.
* Adapter: Apple M4, Metal, `IntegratedGPU`.

Re-run commands (repository root, real GPU):

    export PATH="$PWD/.cache/lean/bin:$PWD/.venv/bin:$PATH"
    PYTHONPATH="$PWD" .venv/bin/python gpu/compiler/results/draft13-m4-try.py \
        --json gpu/compiler/results/draft13-m4-probe-v1-lexer-parser.json \
        language/v1.fool bootstrap/lexer.fool bootstrap/parser.fool
    PYTHONPATH="$PWD" .venv/bin/python gpu/compiler/results/draft13-m4-probe.py \
        --baseline /tmp/fool-d12-baseline \
        --json gpu/compiler/results/draft13-m4-probe-cases.json

Results on this snapshot:

| input | GPU `program_ir` | functions | dispatches | time |
|---|---|---:|---:|---:|
| `v1.fool + LF + lexer.fool` | **ok** | 16 | — | — |
| `v1.fool + LF + lexer.fool + LF + parser.fool` (33,422 B, 67 decls) | **rejected** | 0 | 486 | 10.3 s |

The raw concatenation now passes the declaration kernel and the first 16
functions (v1 + lexer) type-check. It is rejected in the **parser** with 29
diagnostics over 27 parser functions (all 16 v1+lexer functions are clean;
there are 0 diagnostics inside `language/v1.fool` and `bootstrap/lexer.fool`):
25 `E0002` (type), 2 `E0001` (syntax, at the `[` / `[i` index expressions in
`before` byte 21910 and `next_post_r` byte 23824), 2 `E0007` (header-type
syntax, at the call names `ext_check_block` (byte 26925-26940, line 970)
and `ext_check_expr` (byte 31577-31591, line 1107); the JSON report
`draft13-m4-probe-v1-lexer-parser.json` is authoritative).

### 7.1 First unsupported construct

The first diagnostic in source order is:

    E0002  bytes 5906-5916  line 239 col 16  bootstrap/parser.fool
    fn symbol(s: [u32], a: u32, b: u32) -> u32 {
      let k: u32 = token_kind(s, a, b)      <-- diagnostic on `token_kind`

i.e. **passing an array parameter (`[u32]`, `s`) as an argument to a
function**. `token_kind(s, a, b)` is the first such call in the concatenated
source. The GPU frontend resolves the name and the argument count (3), then
rejects the argument list at the call name: the `[u32]` argument is not
accepted as a call argument. The same pattern is rejected for every call
that passes an array parameter: `lookup` line 311 (`same_name(s, a[i], b[i],
a[p], b[p])`), `check_expr` line 459 (`call_span_end(t, j, hi)`),
`expr_end` line 532 (`at(t, j + 1)`), `stmt_kind`/`stmt_end`/`else_start`/
`else_end`/`stmt_returns` line 611-664 (`at(t, i)`), `check_block` line 681
(`expr_end(t, i + 1, end)`), `validate` line 728 (`is_extended(t)`),
`validate_body` line 755 (`at(t, p + 1)`), `param_type` line 777
(`param_at(k)`), `left_candidate_r` line 808 (`before(t, d, lo, pos, i)`),
`parent_at_r` line 814 (`left_candidate_r(...)`), `immediate` line 850
(`decimal(s, a[i], b[i], false)`), `depth_at`/`parent_at`/`node_tag`/
`first_leaf`/`next_post` lines 873-889, `is_extended` line 904 (`at(t, i+1)`),
`ext_validate` line 919 (`at(t, 0)`), `ext_check_expr` line 999
(`decimal(s, a[j], b[j], true)`), `ext_check_block` line 1069 (`at(t, i)`).

Minimal counterexample (CPU accepts, GPU rejects):

    fn g(s: [u32]) -> u32 { return 1 }
    fn f(s: [u32]) -> u32 { return g(s) }

* CPU baseline Stage2: status 0, 162-byte Wasm; Stage3 identical.
* GPU `program_ir`: `rejected`, `E0002` at bytes 66-67 (the `g` of `g(s)`),
  line 2 col 32.
* `fn f(s: [u32]) -> u32 { return len(s) }` is **accepted** (1 function), and
  `fn f(s: [u32], i: u32) -> u32 { return s[i + 1] }` is **accepted** (1
  function); `let j: u32 = i + 1 return s[j]` and `for i in 0..len(s) { if
  s[i] == 47 { return i } } return len(s)` are accepted too. So `[u32]`
  parameters, `len(s)`, `s[i]` with arbitrary u32 index expressions, `bool`
  parameters/returns/literals/comparisons, nested calls, calls in operand
  position, `for`, `if`/`else`, `let`/assignment are all supported on this
  snapshot; the first gap is specifically the **array-typed call argument**.

Related accepted/rejected boundary cases (same snapshot; full table in the
JSON):

| case | source | CPU Stage2 | GPU `406e37a4` |
|---|---|---|---|
| array argument (first failure) | `fn g(s: [u32]) -> u32 { return 1 } fn f(s: [u32]) -> u32 { return g(s) }` | ok, 162 B | E0002 at `g` (66-67) |
| array argument + arithmetic | `... return g(s) + 1` (with `g` returning `len(s)`) | ok, 165 B | E0002 at `g` (71-72) |
| `len(s)` passed to call | `fn f(s: [u32]) -> u32 { return len(s) } fn g(s: [u32]) -> u32 { return f(s) + 1 }` | ok, 165 B | E0002 at `f` (71-72) |
| two arrays passed | `fn g(s: [u32], t: [u32]) -> u32 { return len(s) } fn f(s: [u32], t: [u32]) -> u32 { return g(s, t) }` | ok | E0002 at `g` (91-92) |
| call with array arg in `let` | `fn token_kind(s: [u32], i: u32, end: u32) -> u32 { return 1 } fn symbol(s: [u32], a: u32, b: u32) -> u32 { let k: u32 = token_kind(s, a, b) return 0 }` | ok | E0002 at `token_kind` (120-130) |
| call inside index brackets | `fn a(x: u32) -> u32 { return x } fn f(s: [u32], i: u32) -> u32 { return s[i + a(i)] }` | ok | E0001 at 72 (the `[` of `s[...]`) |
| `for` with same `let t` in both `if`/`else` arms | `fn f(x: u32) -> u32 { for i in 0..x { if i == 1 { let t: u32 = 1 } else { let t: u32 = 2 } } return x }` | ok, 176 B | E0005 at `t` (78-79) |
| `else if` | `fn f(x: u32) -> u32 { if x == 0 { return 1 } else if x == 1 { return 2 } else { return 3 } }` | ok, 155 B | E0001 at 91 (the `{` after `else if x == 1`) |
| unary minus | `fn f(x: u32) -> u32 { return -x }` | **rejected** syntax at 29 | E0001 at 29 (matches CPU) |
| dangling else | `fn f(x: u32) -> u32 { if x == 0 { return 1 } else { return 2 } return 3 }` | **rejected** control_flow at 63 | E0006 at 63 (matches CPU) |

The other 26 parser diagnostics on the raw source are the same array-argument
gap (25 `E0002` at the call names listed above), plus two `E0001` at the `[`
bracket in `before` (byte 21910, line 796 col 6: `d[i + mul32(lo,
4294967295)]` and `next_post_r` byte 23824, line 865 col 16: `parents[i +
mul32(lo, 4294967295)]`, i.e. a call inside an index expression), and two
`E0007` syntax diagnostics at the call names `ext_check_block` (line 970) and
`ext_check_expr` (line 1107), which are secondary to the first failure and
are not needed to reproduce it.

### 7.2 Concrete extension points (current snapshot line numbers)

1. **Array argument in calls** (first failure). The argument loop in
   `parse_expr` (`_WGSL_FRONT`, program_ir.py:1045-1054 in snapshot
   `406e37a4`) checks each logical argument node's type against the packed
   `dsig[fr_g*8+1]` (`want_ty = (arg_logty >> (ak*2u)) & 3u`; `TY_ARRAY` is
   `3u`, line 572). For a `TY_ARRAY` argument the value in the stack is a
   single node of type `TY_ARRAY` (the array base local, kind 0), while the
   callee's physical ABI expects two slots (base, length): the fix is to
   accept `TY_ARRAY` here and expand it in `finish_call` (program_ir.py:1173)
   into a call node carrying the base and the hidden length slot
   (`arr_len(base)` = `base + 2`, program_ir.py:846-847; the callee's
   parameters are allocated base+hidden length at program_ir.py:1515-1522),
   then emit `local.get base; local.get len` before `0x10` (`emit(0x10u, nv)`
   at line 1103). The declaration kernel already counts physical slots
   (`phys`, `dsig` at lines 292-300, 347-349) and the argument count in
   `_WGSL_GRAPH` uses `call_arity` (line 371); the callee arity check should
   compare logical count against the packed `dsig` rather than physical
   `decl[d+3]`, and the two-slot expansion must respect the current
   one-value-per-argument stack convention (lines 1055-1060 keep only the last
   argument; multi-argument calls with mixed scalars/arrays need all
   argument nodes kept, which is also what parser.fool's `token_kind(s, a,
   b)`, `same_name(s, a[i], b[i], a[p], b[p])`, `check_expr(s, a, b, t, ...)`
   require).
2. **Call inside index brackets** (`s[i + mul32(lo, 4294967295)]`, two
   `E0001`). `parse_expr` opens a bracket entry for `[` (bit 0x40000000,
   `is_brack_entry`, line 815) and `after_operand` (lines 848-885) reduces to
   the matching `]`; the call frame opened inside the bracket
   (`cframes`, lines 989-1005) closes on `)`, but the bracket close expects
   the index value on top of the value stack while the call's `finish_call`
   has already popped/overwritten it (lines 1055-1060). Extension: keep the
   index result separate from the call result when a call is the last
   operand of a bracket (or push the call result back above the bracket
   entry) in `finish_call` / the `]` branch.
3. **`for` body `let t` in both arms** (`E0005` duplicate at `t`, line 78-79
   of the `for_else` case): scope of the `if`/`else` arms inside a `for`
   body; check `enter_block_frame` (line 1164) / `stmt_ready` scope-depth
   save for the `for` frame.
4. **`else if`** (E0001 at the `{` after the condition, line 91 of the
   `else if` case): the statement kernel's `else` branch accepts `else {`
   but not `else if cond {`; parser.fool does not use `else if`, so this is
   not on the M4 parser path (it is in the Draft 13 brief's list).

## 8. Honest status summary at snapshot `406e37a49fb07bf2` (historical)

* CPU baseline Stage2/Stage3 compile the raw 67-function parser source:
  **PASS** (status 0, 18,765-byte Wasm, 33,422-byte input).
* GPU frontend compiles raw `v1.fool + LF + lexer.fool` (16 functions) on the
  stable snapshot: **PASS** (lead-confirmed, re-verified here).
* GPU frontend compiles raw `v1.fool + LF + lexer.fool + LF + parser.fool`:
  **FAIL** — rejected with 0 functions, 29 diagnostics in 27 parser functions
  (v1 and lexer functions are clean). First unsupported construct:
  `[u32]` array parameter passed as a function-call argument
  (`token_kind(s, a, b)` at `bootstrap/parser.fool` line 239, raw bytes
  5906-5916, `E0002`); minimal case `fn g(s: [u32]) -> u32 { return 1 }
  fn f(s: [u32]) -> u32 { return g(s) }` (`E0002` at `g`, bytes 66-67).
* Not executed: GPU Wasm encoding / Node execution of a parser module (no
  plan was produced); full `compiler_source()` (adds `wasm.fool`,
  `module.fool`, `driver.fool`); no changes to implementation files were
  made by this task.

## 9. FINAL UPDATE: M4 compile attempt SUCCEEDED (67 functions, single GPU-generated Wasm)

This section supersedes sections 7-8. After the snapshot `406e37a49fb07bf2`
reported in section 7, the lead fixed the frontend gaps it exposed (array
argument expansion, call `base_ef`, paren/bracket classification, call
capacity 32 -> 128, index-with-call). On the updated shared tree the raw M4
input compiles end to end through the GPU frontend + GPU encoder.

Frontend snapshot used for this result (shared tree, uncommitted edits by the
lead/other owners):

* `gpu/compiler/program_ir.py` sha256 prefix `f93f1b7aa2de5109` (mtime
  00:59:35 UTC).
* `gpu/compiler/program_wasm.py` sha256 prefix `5872ccfb81282c80` (mtime
  00:10:10 UTC).
* Adapter: Apple M4, Metal, `IntegratedGPU`. Real GPU; no CPU fallback.

Input bytes (exact, unmodified, joined by one LF):

    language/v1.fool + "\n" + bootstrap/lexer.fool + "\n" + bootstrap/parser.fool
    33,422 UTF-8 bytes, sha256 9fd167291c2991e147ceaccfecb031a36a8fa2e0388b7c6f027244ef0c0d0faf
    67 declarations (8 v1 + 8 lexer + 51 parser)

### 9.1 Results

| check | result |
|---|---|
| GPU `program_ir` on the raw concatenation | **ok**, 67 functions, 0 diagnostics, 719 dispatches, 11.3 s |
| GPU `program_compile` (frontend + encoder) | **ok**, 1 Wasm module, **12,660 bytes**, sha256 `86f750295cdf620943b026debc0909102e694e200dbdb4e536270d9dd7f0a2a0`, 6,485 instructions, encoder 213 ms, total 11.5 s |
| `wasm-validate` on the GPU module | **ok** (exit 0, no stderr) |
| module sections (independent reader) | type 548 B, function 68 B, memory 3 B, export 822 B, code 11,198 B; one `memory` export (1 page); 67 function exports + memory |
| export order / signatures vs CPU Stage2 module | export order equal; **0 signature mismatches**; max physical params 12 (logical 8 with arrays expanded) |
| CPU Stage2 baseline on the same source | status 0, 67-function module, **18,765 bytes**, sha256 `4d1bbab7daed74569c53e4ec4df295b43b32f4a8e2c790db356c7503effa4059` (different module, expected: different encoder) |
| lead's Node/V8 smoke (GPU module vs CPU Stage2, pure-u32 exports) | **169 cases, 0 traps, 0 mismatches** (lead-run; report not in this tree) |
| my additional Node/V8 smoke (this task) | **969 cases** over 16 pure-u32 exports (`cmp_meaning`, `bit_meaning`, `op_rows`, `op_at`, `op_index`, `is_operator`, `is_leaf_sym`, `prec_of`, `dir_of`, `type_rows`, `type_at`, `type_of`, `op_side`, `op_type`, `param_at`, `meaning`): GPU module == CPU Stage2 module == hand-written Python expectation, **0 traps, 0 mismatches** |

The GPU frontend now accepts every previously reported blocker: the raw
source's first `E0002` on `token_kind(s, a, b)` is gone, the 29 diagnostics of
section 7 are gone, and the former minimal counterexamples are accepted:
`fn g(s: [u32]) -> u32 { return 1 } fn f(s: [u32]) -> u32 { return g(s) }`,
`g(s) + 1`, `f(s) + 1` with `f` taking `[u32]`, `s[i + a(i)]` (call inside
index), `for` body with `let t` in both `if`/`else` arms, nested calls, calls
in operand position. See `gpu/compiler/results/draft13-m4-probe-cases.json`
(final snapshot) for all 28 cases: all 24 CPU-accepted cases are now GPU `ok`;
the 4 GPU rejections are `else if` (E0001 at `{`, CPU accepts, not used by
the parser source), unary minus (E0001 at 29, CPU rejects too) and dangling
else (E0006 at 63, CPU rejects too), plus the self-recursive
`fn f(s: [u32]) -> u32 { return f(s) }` which both CPU (control_flow at 31)
and GPU (E0006 at 31) reject.

### 9.2 Reproduction commands

    export PATH="$PWD/.cache/lean/bin:$PWD/.venv/bin:$PATH"
    # 1. GPU frontend on raw concatenation (67 functions, 0 diagnostics)
    PYTHONPATH="$PWD" .venv/bin/python gpu/compiler/results/draft13-m4-try.py \
        --json gpu/compiler/results/draft13-m4-probe-v1-lexer-parser.json \
        language/v1.fool bootstrap/lexer.fool bootstrap/parser.fool
    # 2. GPU frontend + GPU encoder, validation, export/signature comparison
    PYTHONPATH="$PWD" .venv/bin/python gpu/compiler/results/draft13-m4-module.py \
        --baseline /tmp/fool-d12-baseline \
        --json gpu/compiler/results/draft13-m4-module.json \
        --wasm gpu/compiler/results/draft13-m4-gpu-parser.wasm
    wasm-validate gpu/compiler/results/draft13-m4-gpu-parser.wasm
    # 3. Pure-u32 export smoke in Node/V8 (GPU module vs CPU Stage2 vs Python)
    PYTHONPATH="$PWD" .venv/bin/python gpu/compiler/results/draft13-m4-smoke.py \
        --gpu gpu/compiler/results/draft13-m4-gpu-parser.wasm \
        --baseline /tmp/fool-d12-baseline \
        --json gpu/compiler/results/draft13-m4-smoke.json
    # 4. Minimal cases CPU baseline vs GPU frontend
    PYTHONPATH="$PWD" .venv/bin/python gpu/compiler/results/draft13-m4-probe.py \
        --baseline /tmp/fool-d12-baseline \
        --json gpu/compiler/results/draft13-m4-probe-cases.json

### 9.3 Honest limits (what is NOT yet shown)

* **No full parser end-to-end execution on real parser inputs yet.** The
  generated 67-function module was validated and its *pure-u32* exports were
  executed in Node/V8 (169 cases by the lead, 969 additional cases here,
  0 traps, 0 mismatches). No `[u32]` token-array buffer was allocated and no
  `check_expr`, `check_block`, `validate`, `ext_validate`, `symbol`,
  `expr_end`, `same_name`, `lookup`, `before`, `node_tag_r`, `next_post_r`,
  `first_leaf_r`, `stmt_kind`, `is_extended` etc. call with an array argument
  was run. Those functions are compiled and validated but their runtime
  behavior (bounds checks, `i32.load`, array base/length slots, 12-parameter
  calls) has not been exercised by this task.
* The parser functions that need a token array (`param_type`, `node_tag`,
  `stmt_kind`, `is_extended`, `first_leaf`, `symbol`, `validate`, ...) were
  not called at all; only the 16 scalar-only exports listed in the JSON
  `exports_tested` were executed.
* No parser token stream / AST / diagnostic production was compared against
  CPU Stage2 on real fool source; that is the next M4 step after the pure
  smoke.
* No GPU-side execution of the lexer/parser (the module runs in Node/V8 on the
  CPU runtime); no GPU self-hosting.
* No full `bootstrap.compiler_source()` (adds `wasm.fool`, `module.fool`,
  `driver.fool`, 5 files, 134+ functions) was compiled through the GPU
  pipeline.
* This task edited only `docs/DRAFT13-M4-PARSER.md` and
  `gpu/compiler/results/draft13-m4-*`; no implementation files, no
  commit/push.

### 9.4 Status summary

* M4 compile attempt: **SUCCESS** on the real GPU — unmodified
  `v1.fool + LF + lexer.fool + LF + parser.fool` compiles to one 12,660-byte
  Wasm module (sha256 `86f75029...a2a0`), `wasm-validate` OK, 67 exports with
  signatures matching the CPU Stage2 module's export list.
* Prior first-blocker findings (array parameter as call argument, call inside
  index brackets, `for`-body duplicate `let`, `else if`) are **historical and
  fixed** (except `else if`, which remains rejected but is not used by the
  parser source).
* Remaining M4 work: run the generated module's array-taking functions on
  real token arrays (symbol/check_expr/validate/...) and compare against CPU
  Stage2; then attempt the full compiler source.

## 6. Artifacts

* `gpu/compiler/results/draft13-m4-try.py` — runs `program_ir` on files joined
  by LF (or `--source-string`) and prints diagnostics in source coordinates.
* `gpu/compiler/results/draft13-m4-probe.py` — CPU baseline vs GPU frontend
  on the minimal counterexamples, with CPU export signatures.
* `gpu/compiler/results/draft13-m4-probe-v1-lexer-parser.json` — raw
  concatenation probe on the final snapshot `f93f1b7aa2de5109` (status ok, 67
  functions, 0 diagnostics); earlier snapshot output was overwritten.
* `gpu/compiler/results/draft13-m4-probe-cases.json` — 27 minimal cases on the
  final snapshot `f93f1b7aa2de5109` (CPU baseline + GPU frontend).
* `gpu/compiler/results/draft13-m4-module.py` — GPU `program_compile` +
  `wasm-validate` + export/signature comparison against CPU Stage2.
* `gpu/compiler/results/draft13-m4-module.json` — module report (12,660 B,
  sha256 `86f75029...`, sections, 67 exports, 0 signature mismatches).
* `gpu/compiler/results/draft13-m4-gpu-parser.wasm` — the GPU-generated
  67-function parser module bytes (validated).
* `gpu/compiler/results/draft13-m4-smoke.py` / `draft13-m4-smoke.json` —
  Node/V8 pure-u32 export smoke (969 cases, GPU == CPU Stage2 == Python).
* `gpu/compiler/results/draft13-m4-recheck.json` — second run of the
  mid-edit snapshot `a15b39626bf91581` (historical; identical 111
  diagnostics).

### 9.5 Lead re-verification on the final integrated code (2026-12-24 01:09 JST)

After the snapshot in §9.1, the lead additionally fixed scope deactivation for sequential sibling scopes, for-loop variable shadowing/activation, and >16-logical-parameter high-word typing. Recompiling the same unmodified raw input on the final shared code produced the **same** parser module: 12,660 bytes, SHA-256 `86f750295cdf620943b026debc0909102e694e200dbdb4e536270d9dd7f0a2a0`; `v1+LF+lexer` remained 2,345 bytes, SHA-256 `bc28e6df0af049a24996b92d59d24bbdbbfa73c0e2f4a85c1f3e48f5afdffccb`. Final targeted tests: `test_program_ir` + `test_v1_end_to_end` + `test_program_wasm` = 42 tests OK (27 + 15). The M4 limitations in §9.3 remain: no complete parser execution on real token arrays and no `compiler_source()` run.
