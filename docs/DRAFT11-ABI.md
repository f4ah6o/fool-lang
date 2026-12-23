# Draft 11 compiler ABI (v2, caller-provided scratch)

This document is the contract between the fool-side compiler driver
(`bootstrap/driver.fool`) and its hosts.  It extends the Draft 10 ABI
([DRAFT10-ABI.md](DRAFT10-ABI.md)) without changing the meaning of the legacy
v1 entry point for valid in-range inputs.  All addresses and lengths are in
**bytes** unless a name says otherwise.  Linear memory is little-endian and is
the module's exported `memory`.  Every `u32` arithmetic operation below is
modulo 2^32.

## Exports

| Export | Signature | Meaning |
|---|---|---|
| `compile_v2` | `(input_ptr: u32, input_len: u32, workspace_ptr: u32, capacity: u32, scratch_ptr: u32, scratch_len: u32) -> u32` | Compile one complete UTF-8 source. The caller owns both the workspace and the scratch region. |
| `compile` | `(input_ptr: u32, input_len: u32, workspace_ptr: u32, capacity: u32) -> u32` | Legacy v1 entry point (kept for existing hosts; see "Legacy v1" below). |
| `result_len` | `(workspace_ptr: u32) -> u32` | Result length (success: output bytes; capacity failure with `capacity >= 32`: required output bytes; compile error: 0). |
| `result_error` | `(workspace_ptr: u32) -> u32` | 0 on success; 1 syntax, 2 type, 3 name, 4 integer range, 5 duplicate, 6 control flow, 7 read-only assignment; `0xffffffff` on a capacity failure. |
| `result_position` | `(workspace_ptr: u32) -> u32` | First error byte offset from the start of the input (0 when not applicable). |
| `workspace_required` | `(input_len: u32) -> u32` | Upper bound for the workspace capacity needed for an input of this byte length; `0xffffffff` above the limit. |
| `scratch_required` | `(input_len: u32) -> u32` | Upper bound for the scratch length needed by `compile_v2`; `0xffffffff` above the limit. |

`MAX_SOURCE_BYTES = 4194304` (4 MiB).  The bounds are:

```
workspace_required(L) = 0xffffffff            if L > MAX_SOURCE_BYTES
                        96 + 24*L             otherwise
scratch_required(L)   = 0xffffffff            if L > MAX_SOURCE_BYTES
                        672 + 386*L           otherwise
```

The v1 `workspace_required` used to return `96 + 24*L` for every `u32` and
wrapped at `L = 178956967` (the result becomes 8).  v2 never wraps: lengths
above the limit are reported with the `0xffffffff` sentinel and accepted by
neither entry point.  For `L <= MAX_SOURCE_BYTES` both expressions fit in
`u32` (96 + 24*4194304 = 100663392; 672 + 386*4194304 = 1619002016).  Every
accepted `L <= MAX_SOURCE_BYTES` therefore has an exact, non-wrapping
`u32` value for both `workspace_required(L)` and `scratch_required(L)`; only
lengths above the limit return the sentinel.

### `compile_v2` request validation

Before touching any memory (no header write, no scratch read or write,
no `memgrow`) `compile_v2` rejects an invalid request with status `3`:

1. `input_len > MAX_SOURCE_BYTES`;
2. `input_ptr + input_len` wraps modulo 2^32 (or the range reaches the 2^32
   boundary, where the last byte is not addressable);
3. `workspace_ptr + capacity` wraps;
4. `scratch_ptr + scratch_len` wraps;
5. `scratch_len < scratch_required(input_len)`.

The header is not written for status `3`; callers must not rely on it.

### `compile_v2` statuses for valid requests

* `0` — success.  The output is `result_len` bytes at `workspace_ptr + 32`;
  the header records status 0, error 0, position 0.
* `1` — capacity too small.  If `capacity >= 32`, the header is written and
  `result_len` is the required output length, `result_error` is
  `0xffffffff`, `result_position` is 0 and the header status word is 1.  If
  `capacity < 32` the header is not written at all and the getters are
  unspecified.  No byte is written at or past `workspace_ptr + capacity`.
* `2` — source rejected.  The header records status 2, `result_len` 0 and
  `result_error` / `result_position` as in v1.  `input_len == 0` is syntax
  error 1 at position 0.
* `3` — invalid request or internal failure: a wrapping range, an over-limit
  length, insufficient scratch, or (defensively) a computed scratch layout that
  would not fit in `scratch_len`.  `compile_v2` never calls `memgrow`; memory
  growth is entirely the caller's responsibility.

## Workspace header

The compiler writes a 32-byte header at `workspace_ptr` before the output.

| Offset | Word | Content |
|---:|---:|---|
| 0 | 0 | `result_len` |
| 4 | 1 | `result_error` |
| 8 | 2 | `result_position` |
| 12 | 3 | status of the last call (0 success, 1 capacity, 2 rejected) |
| 16–31 | 4–7 | reserved, zero |

The output starts at offset 32.  `capacity` includes the header.

## Caller obligations (v2)

* `[input_ptr, input_ptr + input_len)` is readable and must not overlap the
  workspace or the scratch region.  The compiler never writes the input.
* `[workspace_ptr, workspace_ptr + capacity)` is writable and must not overlap
  the input or the scratch region.
* `[scratch_ptr, scratch_ptr + scratch_len)` is writable, may contain arbitrary
  previous bytes (they are never assumed to be zero) and must not overlap the
  input or the workspace.  The compiler writes only inside this region; the
  caller may reuse the same region for every call on the same instance.  The
  scratch is private to one call: its contents after a call are unspecified
  and the next call resets every word it reads.
* `scratch_len >= scratch_required(input_len)` (for accepted lengths this is
  `672 + 386*input_len`, computed without wrap).
* The host grows linear memory **before** calling `compile_v2`; the compiler
  never grows it.  All three regions must be inside linear memory.  The host
  must re-read `memory.buffer` after the call before reading the workspace.
* `workspace_required(input_len)` is an upper bound for the output region
  (header plus emitted Wasm).  A host that allocates that many bytes is
  guaranteed to have enough capacity.  Passing a smaller capacity is supported:
  `compile_v2` returns `1` without out-of-bounds access and, when the 32-byte
  header fits, reports the required output length.  For example the probe
  `fn f(x:u32)->u32{return 1+x*2}` has an upper bound of 816 bytes for its
  30-byte source, while the actual output is 125 bytes (157 bytes including the
  header): capacity 156 returns 1 and capacity 157 succeeds.
* Output and getters are valid only until the next call or a memory growth.
  One instance may be reused for several sources; with caller-provided scratch
  a repeated call does not grow memory.
* `input_len == 0` is rejected as syntax error 1 at position 0 (with status 2
  when `capacity >= 32`, and status 1 without header writes when `capacity < 32`).

### Why scratch is not optional for v2

The legacy v1 driver allocated its own scratch with `memgrow` on every call and
never reclaimed it, so a long-lived instance grew without bound.  v2 makes the
scratch an explicit caller-owned region.  The driver still zeroes its per-call
context words and writes every frame, node and table entry before reading it;
the dirty-scratch tests fill the region with `0xa5`, `0xff` and `0x00` between
calls and require the same output bytes as fresh instances.

## Scratch layout and proof of the `672 + 386*L` bound

Let `L = input_len`, `T` the number of tokens and `N` the number of
declarations found by the lexer (`T <= L`, `N <= T`).  With `w = scratch_ptr`,
`d_prepare` lays the scratch out as:

| Region | Start (relative to `w`) | Size (bytes) | Bound |
|---|---:|---:|---:|
| context words (40 × u32) | 0 | 160 | — |
| token symbols, starts, ends | 544 | `3 * 4*L = 12L` | `12L` |
| declaration table | `544 + 10L` | `40N` | `40T` |
| call table (calls, targets) | | `2 * 4T = 8T` | `8T` |
| bindings | | `24T` | `24T` |
| expression nodes | | `32T` | `32T` |
| node argument list | | `4T` | `4T` |
| parse frames (48 bytes each) | | `96T` | `96T` |
| compile frames (16 bytes each) | | `16T` | `16T` |
| statement frames (40 bytes each) | | `40T` | `40T` |
| code buffer | | `16T` | `16T` |
| bodies buffer | | `16T` | `16T` |
| names buffer | | `T` | `T` |
| metadata (24 bytes per declaration) | | `24N` | `24T` |
| visited array | | `4N` | `4T` |
| stack array | | `4T` | `4T` |
| linked module (`outMax`) | `p` | `128 + L + 48T` | `128 + 49L` |

`p = 544 + 10L + 301T + 40N <= 544 + 351L`, and
`needEnd = p + outMax <= 544 + 351L + 128 + 49L = 672 + 400L`.

For every `L <= MAX_SOURCE_BYTES = 4194304`:
`672 + 400L <= 1677722272 < 2^31`, so no size arithmetic wraps in `u32`.
Because `672 + 400L <= 672 + 386L + 14L <= 672 + 386L = scratch_required(L)`,
an accepted scratch region always contains the whole layout and the largest
possible output.  `d_prepare` computes `needEnd` as an absolute address and
compares its distance from `w`, `needEnd - w`, against `scratch_len` before it
writes anything past the token arrays; if the distance exceeds `scratch_len`
it returns `0xffffffff` (mapped to status 3 by `compile_v2`) without writing
out of bounds.  The token arrays themselves are bounded by `12L`, far below the
smallest accepted scratch (672 bytes), so they are filled before the layout
check.

## Legacy v1

`compile(input_ptr, input_len, workspace_ptr, capacity)` keeps the Draft 10
behaviour for valid in-range inputs (`input_len <= MAX_SOURCE_BYTES`): the same
header and output at `workspace_ptr + 32`, statuses `0/1/2/3`, syntax errors,
capacity reporting and getters.  It allocates its internal scratch with
`memgrow` on every call and does not reclaim it; hosts that compile many
sources in one instance should use `compile_v2`.  Lengths above
`MAX_SOURCE_BYTES` are invalid requests (status 3) because
`workspace_required` reports them with the sentinel.  `compile` does not take a
scratch argument; its scratch is the compiler's own memory and is not shared
with caller-provided scratch.

## Minimal primitives

The driver is written in fool and compiled by Seed C0.  C0 exposes four
generic linear-memory primitives (also emitted by the fool-side compiler when
it compiles the driver itself):

| Primitive | Meaning |
|---|---|
| `mload8(addr) -> u32` | zero-extended byte load |
| `mstore8(addr, value) -> u32` | store low byte, returns 0 |
| `mload32(addr) -> u32` | little-endian 32-bit load, `addr` should be 4-byte aligned |
| `mstore32(addr, value) -> u32` | little-endian 32-bit store, returns 0 |
| `memgrow(pages) -> u32` | `memory.grow` by `pages` 64 KiB pages; returns previous page count or `0xffffffff` on failure |

They add no language-specific state; the only shared mutable state is the
module's linear memory.  `compile_v2` never calls `memgrow`; only the legacy
`compile` does.

## Boundary

The host only (1) allocates input, workspace and scratch, (2) copies input
bytes, (3) instantiates the compiler Wasm, (4) calls `workspace_required` /
`scratch_required` and `compile_v2`, (5) reads status/header/output, and
(6) displays an error.  Tokenization, declarations, types, scopes, syntax
trees, operator tables, call graphs, instruction selection, section assembly
and linking stay in fool.
