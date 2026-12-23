# Draft 10 compiler ABI (v1, draft)

This document is the shared contract between the fool-side compiler driver and
the minimal launchers.  All addresses and lengths are in **bytes** unless a
name says `word`.  Linear memory is little-endian and is the module's exported
`memory`.

## Exports

| Export | Signature | Meaning |
|---|---|---|
| `compile` | `(input_ptr: u32, input_len: u32, workspace_ptr: u32, capacity: u32) -> u32` | Compile one complete UTF-8 source in one call. |
| `result_len` | `(workspace_ptr: u32) -> u32` | Result length (success: output bytes; capacity failure: required output bytes; compile error: 0). |
| `result_error` | `(workspace_ptr: u32) -> u32` | 0 on success; 1 syntax, 2 type, 3 name, 4 integer range, 5 duplicate, 6 control flow, 7 read-only assignment; `0xffffffff` on a capacity/status failure. |
| `result_position` | `(workspace_ptr: u32) -> u32` | First error byte offset from the start of the input (0 when not applicable). |
| `workspace_required` | `(input_len: u32) -> u32` | Minimum workspace capacity that is guaranteed to be enough for an input of this byte length. |

`compile` returns a status:

* `0` — success.  The output is `result_len` bytes at `workspace_ptr + 32`.
* `1` — capacity too small.  If `capacity >= 32`, `result_len` is the required
  output length and `result_error` is `0xffffffff`; if `capacity < 32` the
  header is not written and the getters are unspecified.  No output byte is
  written past `workspace_ptr + capacity`.
* `2` — source rejected.  `result_error` and `result_position` are meaningful.
* `3` — invalid request or unavailable internal resources (for example
  `input_ptr + input_len` overflows, or the compiler's `memgrow` scratch
  allocation fails).  The header is not relied on in this case.

## Workspace header

The compiler writes a 32-byte header at `workspace_ptr` before the output.

| Offset | Word | Content |
|---:|---:|---|
| 0 | 0 | `result_len` |
| 4 | 1 | `result_error` |
| 8 | 2 | `result_position` |
| 12 | 3 | status of the last `compile` |
| 16–31 | 4–7 | reserved, zero |

The output starts at offset 32.  `capacity` includes the header.

## Caller obligations

* `input_ptr .. input_ptr + input_len` is readable and does not overlap the
  workspace.  The compiler never writes the input.
* The workspace is writable for `capacity` bytes.  The host may grow linear
  memory **before** calling `compile`.  The compiler may grow its own linear
  memory through `memgrow` for internal scratch; the host must not grow memory
  itself while a call is running and must re-read `memory.buffer` after the
  call before reading the workspace.  Addresses in linear memory stay valid
  across a compiler-initiated growth.
* `workspace_required(input_len)` is an upper bound for the output region
  (header plus emitted Wasm), so a host that allocates that many bytes is
  guaranteed to have enough output capacity.  Passing a smaller capacity is a
  supported test: `compile` must return `1` without out-of-bounds access and,
  when the 32-byte header fits, report the required output length.
* Internal token tables, syntax trees, code buffers and linker scratch are
  allocated by the compiler with `memgrow` and are not part of `capacity`.
  They are reset for each `compile`; the caller cannot observe or reuse them.
  The current implementation grows scratch per call and does not return pages;
  a long-lived instance compiling very many sources therefore keeps growing.
  Hosts that need a bounded footprint create a fresh instance per batch.
* One instance may be reused for several sources.  Every `compile` resets the
  driver's allocator and header.  Output and getters are valid only until the
  next `compile` or a memory growth.  Output is not required to survive.
* `input_len == 0` is rejected as syntax error 1 at position 0.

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
module's linear memory.  `memgrow` is the generic scratch allocator: the
compiler obtains its internal work area from linear memory and keeps the
caller's workspace for the header and output only.  The host never invokes
these primitives for language processing.

## Boundary

The host only (1) allocates input/workspace, (2) copies input bytes, (3)
instantiates the compiler Wasm, (4) calls `workspace_required` and `compile`,
(5) reads status/header/output, and (6) displays an error.  Tokenization,
declarations, types, scopes, syntax trees, operator tables, call graphs,
instruction selection, section assembly and linking stay in fool.
