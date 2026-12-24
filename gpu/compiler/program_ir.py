"""Draft 12 GPU program IR frontend: raw source -> typed multi-function plan.

The public entry point is ``program_ir(source, rules)`` (or
``program_ir_engine(engine, source)`` with a pre-built ``Engine``).  The raw,
unmodified UTF-8 source text and the operator/type rule tables are uploaded to
the GPU; *every* language decision runs in WGSL compute shaders:

1. phase 1 of ``Engine.analyze_detailed`` (existing GPU tokenizer with ``//``
   line-comment skipping, token scatter, function placement);
2. the declaration kernel (``_WGSL_DECL``): per declaration in declaration
   order it validates the header, records the name token range, parameter
   names and parameter count (0..32), and reports syntax diagnostics;
3. the call-graph kernel (``_WGSL_GRAPH``): scans each function body for
   calls, resolves the callee name against the whole declaration table
   (forward references included), emits ``E0003`` (undefined callee),
   ``E0002`` (argument count) and builds the direct-call table plus the
   self-reachable bitset closure (direct, mutual and indirect recursion ->
   ``E0006`` at the call-site name token);
4. the per-function frontend kernel (``_WGSL_FRONT``): iterative statement
   parser, expression parser (precedence climbing, calls as primary
   expressions, arguments left-to-right before ``call``), type check, local
   numbering (parameters, then ``let``/``for`` variables, then hidden loop
   bound temps), all-paths return analysis, scope handling, ``else if``
   lowering to nested ``if``/``else`` and instruction emission;
5. the fix-up kernel (``_WGSL_FIXUP``): patches call-graph edges that the
   body parser could not reach (a call inside a function that already has a
   diagnostic) and re-runs the recursion closure, so the call graph never
   depends on which function failed first.

The host Python code only does what a WebGPU host must do: UTF-8 encoding,
buffer allocation/upload sized from the GPU token count ``T`` and function
count ``F`` (no fixed bit width), dispatch encoding, readback and JSON
shaping.  It never tokenizes, parses, resolves a name, checks a type, numbers
a local or encodes an instruction.

Limits (reported in the result under ``limits``): ``MAX_FUNCTIONS`` = 2048
declarations, 0..32 parameters per function, 255 bytes per function or
parameter name, up to 16384 emitted instructions per function (plan buffer
sized ``max(16384, 8*T)`` pairs and grown by re-dispatch when needed).
"""

from __future__ import annotations

import time
from typing import Any

import numpy as np

from . import wgsl

__all__ = [
    "program_ir",
    "program_ir_engine",
    "get_program_engine",
    "MAX_FUNCTIONS",
    "MAX_PARAMS",
    "MAX_NAME_BYTES",
    "INITIAL_INSTR_CAP",
]

U32 = np.uint32

# --------------------------------------------------------------------------- limits
MAX_FUNCTIONS = 2048          # declarations per document (over-limit -> E0005)
MAX_PARAMS = 32               # u32 parameters per function
MAX_NAME_BYTES = 255          # function / parameter name bytes
INITIAL_INSTR_CAP = 16384     # instruction pairs per function before re-dispatch
_MAX_INSTRUCTIONS = 4096      # per-function emission capacity (matches WGSL MAX_OUT)
_MAX_LOCALS = 128            # per-function private local table (kernel private array)
_MAX_FRAMES = 64             # block/frame stack depth (kernel private array)
_MAX_NODES = 256              # expression nodes per parsed expression (private array)
_MAX_EF = 128                 # operator stack depth (private array)
_MAX_OUT = 4096              # instruction capacity (private array)
_ROW_WORDS = (MAX_FUNCTIONS + 31) // 32

# Diagnostic codes as numbers on the GPU, strings in the JSON plan.
_DIAG_CODES = {1: "E0001", 2: "E0002", 3: "E0003", 4: "E0004", 5: "E0005",
               6: "E0006", 7: "E0007"}
_CAP_CAUSES = {1: "locals", 2: "instructions", 3: "frames", 4: "nodes", 5: "ef", 6: "cframes", 7: "calls"}
# Source type IDs (bool=1, u32=2; both are Wasm i32 physically).
_TYPE_NAMES = {1: "bool", 2: "u32", 3: "[u32]"}

# Declaration record: MAX_FUNCTIONS x 8 words.
#   0 name_tok  1 name_start  2 name_end  3 param_count
#   4 err_code  5 err_start   6 err_end    7 reserved
_DECL_FIELDS = 8
# Body bounds: F x 2 words (body '{' token, body '}' token).
_BOUND_FIELDS = 2
# Call table record (u32 words): call token, caller function, callee function.
_CALL_FIELDS = 3
# Per-function result record written by the frontend kernel.
#  0 name_tok   1 param_count  2 local_count  3 instr_count  4 instr_base
#  5 param_off  6 state        7 ret_seen     8 ntemps       9 call_off
# 10 call_count 11 body_start_tok 12 body_end_tok 13 err_code
# 14 err_start  15 err_end
_RES_FIELDS = 16
_STATE_OK = 0
_STATE_REJECT = 1

# --------------------------------------------------------------------------- WGSL
# Shared WGSL helper text: keyword recognition and token predicates.  The
# token stream itself comes from the existing GPU tokenizer in wgsl.py.
_WGSL_COMMON = r"""
@group(0) @binding(0) var<storage, read> src: array<u32>;
@group(0) @binding(1) var<storage, read> tok_kind: array<u32>;
@group(0) @binding(2) var<storage, read> tok_start: array<u32>;
@group(0) @binding(3) var<storage, read> tok_end: array<u32>;
@group(0) @binding(4) var<storage, read> ops: array<u32>;
@group(0) @binding(5) var<storage, read> types: array<u32>;
@group(0) @binding(6) var<storage, read> gmeta: array<u32>;

const MAX_FUNCTIONS: u32 = 2048u;

var<private> T: u32;
var<private> L: u32;

fn tok_is(i: u32, a: u32, b: u32, c: u32, d: u32, n: u32) -> bool {
  if (i >= T || tok_kind[i] != 1u) { return false; }
  let s = tok_start[i];
  if (tok_end[i] - s != n) { return false; }
  if (n >= 1u && src[s] != a) { return false; }
  if (n >= 2u && src[s + 1u] != b) { return false; }
  if (n >= 3u && src[s + 2u] != c) { return false; }
  if (n >= 4u && src[s + 3u] != d) { return false; }
  return true;
}
// k: 1 fn, 2 let, 3 if, 4 else, 5 for, 6 in, 7 return, 8 u32, 9 bool,
//    10 true, 11 false, 12 while, 13 break, 14 continue, 15 match, 16 struct,
//    17 enum, 18 requires, 19 ensures
fn kw(i: u32, k: u32) -> bool {
  if (k == 1u) { return tok_is(i, 102u, 110u, 0u, 0u, 2u); }
  if (k == 2u) { return tok_is(i, 108u, 101u, 116u, 0u, 3u); }
  if (k == 3u) { return tok_is(i, 105u, 102u, 0u, 0u, 2u); }
  if (k == 4u) { return tok_is(i, 101u, 108u, 115u, 101u, 4u); }
  if (k == 5u) { return tok_is(i, 102u, 111u, 114u, 0u, 3u); }
  if (k == 6u) { return tok_is(i, 105u, 110u, 0u, 0u, 2u); }
  if (k == 7u) { return tok_is(i, 114u, 101u, 116u, 117u, 6u) && src[tok_start[i] + 4u] == 114u && src[tok_start[i] + 5u] == 110u; }
  if (k == 8u) { return tok_is(i, 117u, 51u, 50u, 0u, 3u); }
  if (k == 9u) { return tok_is(i, 98u, 111u, 111u, 108u, 4u); }
  if (k == 10u) { return tok_is(i, 116u, 114u, 117u, 101u, 4u); }
  if (k == 11u) { return tok_is(i, 102u, 97u, 108u, 115u, 5u); }
  if (k == 12u) { return tok_is(i, 119u, 104u, 105u, 108u, 5u); }
  if (k == 13u) { return tok_is(i, 98u, 114u, 101u, 97u, 5u); }
  if (k == 14u) { return tok_is(i, 99u, 111u, 110u, 116u, 8u); }
  if (k == 15u) { return tok_is(i, 109u, 97u, 116u, 99u, 5u); }
  if (k == 16u) { return tok_is(i, 115u, 116u, 114u, 117u, 6u); }
  if (k == 17u) { return tok_is(i, 101u, 110u, 117u, 0u, 4u); }
  if (k == 18u) { return tok_is(i, 114u, 101u, 113u, 117u, 8u); }
  if (k == 19u) { return tok_is(i, 101u, 110u, 115u, 117u, 7u); }
  return false;
}
fn is_reserved(i: u32) -> bool {
  if (i >= T || tok_kind[i] != 1u) { return false; }
  return kw(i, 1u) || kw(i, 2u) || kw(i, 3u) || kw(i, 4u) || kw(i, 5u) || kw(i, 6u)
      || kw(i, 7u) || kw(i, 8u) || kw(i, 9u) || kw(i, 10u) || kw(i, 11u)
      || kw(i, 12u) || kw(i, 13u) || kw(i, 14u) || kw(i, 15u) || kw(i, 16u)
      || kw(i, 17u) || kw(i, 18u) || kw(i, 19u);
}
fn is_sym(i: u32, c: u32) -> bool {
  return i < T && tok_kind[i] == 3u && tok_end[i] - tok_start[i] == 1u && src[tok_start[i]] == c;
}
fn is_pair(i: u32, a: u32, b: u32) -> bool {
  if (i >= T || tok_kind[i] != 3u) { return false; }
  let s = tok_start[i];
  return tok_end[i] - s == 2u && src[s] == a && src[s + 1u] == b;
}
fn is_lbrace(i: u32) -> bool { return is_sym(i, 123u); }
fn is_rbrace(i: u32) -> bool { return is_sym(i, 125u); }
fn is_lparen(i: u32) -> bool { return is_sym(i, 40u); }
fn is_rparen(i: u32) -> bool { return is_sym(i, 41u); }
fn is_colon(i: u32) -> bool { return is_sym(i, 58u); }
fn is_comma(i: u32) -> bool { return is_sym(i, 44u); }
fn is_assign(i: u32) -> bool { return is_sym(i, 61u); }
fn is_dotdot(i: u32) -> bool { return is_pair(i, 46u, 46u); }
// '[' and ']' are tokenizer "unknown" bytes (kind 4), not kind 3 symbols.
fn is_lbrack(i: u32) -> bool { return i < T && (tok_kind[i] == 3u || tok_kind[i] == 4u) && tok_end[i] - tok_start[i] == 1u && src[tok_start[i]] == 91u; }
fn is_rbrack(i: u32) -> bool { return i < T && (tok_kind[i] == 3u || tok_kind[i] == 4u) && tok_end[i] - tok_start[i] == 1u && src[tok_start[i]] == 93u; }
fn is_arrow(i: u32) -> bool { return is_pair(i, 45u, 62u); }
fn is_stmt_start(i: u32) -> bool { return kw(i, 2u) || kw(i, 3u) || kw(i, 4u) || kw(i, 5u) || kw(i, 7u); }
fn tstart(i: u32) -> u32 { if (i < T) { return tok_start[i]; } return L; }
fn tend(i: u32) -> u32 { if (i < T) { return tok_end[i]; } return L; }
fn same_name(a: u32, b: u32) -> bool {
  if (a >= T || b >= T) { return false; }
  if (tok_end[a] - tok_start[a] != tok_end[b] - tok_start[b]) { return false; }
  for (var q = 0u; q < tok_end[a] - tok_start[a]; q += 1u) {
    if (src[tok_start[a] + q] != src[tok_start[b] + q]) { return false; }
  }
  return true;
}
fn is_ident(i: u32) -> bool {
  return i < T && tok_kind[i] == 1u && !is_reserved(i);
}
fn is_memory_name(i: u32) -> bool {
  if (i >= T || tok_kind[i] != 1u) { return false; }
  let s = tok_start[i];
  if (tok_end[i] - s != 6u) { return false; }
  return src[s] == 109u && src[s + 1u] == 101u && src[s + 2u] == 109u
      && src[s + 3u] == 111u && src[s + 4u] == 114u && src[s + 5u] == 121u;
}
// Rule-table lookup: operator row (1, precedence, direction, meaning) or none.
fn op_rule(c: u32) -> vec4<u32> {
  var r = vec4<u32>(0u, 0u, 0u, 0u);
  for (var k = 0u; k < arrayLength(&ops); k += 4u) {
    if (ops[k] == c) { r = vec4<u32>(1u, ops[k + 1u], ops[k + 2u], ops[k + 3u]); }
  }
  return r;
}
fn type_lookup(m: u32, lt: u32, rt: u32) -> u32 {
  for (var k = 0u; k + 3u < arrayLength(&types); k += 4u) {
    if (types[k] == m && types[k + 1u] == lt && types[k + 2u] == rt) { return types[k + 3u]; }
  }
  return 0u;
}
// Draft 15: linear memory primitives (ADR 13: primitive names resolve to
// primitives when called, even if a function of that name is declared).
// Returns: 1 mload8, 2 mload32, 3 mstore8, 4 mstore32, 5 memgrow, 0 none.
fn mem_prim_id(i: u32) -> u32 {
  if (i >= T || tok_kind[i] != 1u) { return 0u; }
  let s = tok_start[i];
  let n = tok_end[i] - s;
  if (n == 6u) {
    if (src[s] == 109u && src[s + 1u] == 108u && src[s + 2u] == 111u
        && src[s + 3u] == 97u && src[s + 4u] == 100u && src[s + 5u] == 56u) {
      return 1u;
    }
    return 0u;
  }
  if (n == 7u) {
    if (src[s] == 109u && src[s + 1u] == 108u && src[s + 2u] == 111u
        && src[s + 3u] == 97u && src[s + 4u] == 100u && src[s + 5u] == 51u && src[s + 6u] == 50u) {
      return 2u;
    }
    if (src[s] == 109u && src[s + 1u] == 115u && src[s + 2u] == 116u
        && src[s + 3u] == 111u && src[s + 4u] == 114u && src[s + 5u] == 101u && src[s + 6u] == 56u) {
      return 3u;
    }
    if (src[s] == 109u && src[s + 1u] == 101u && src[s + 2u] == 109u
        && src[s + 3u] == 103u && src[s + 4u] == 114u && src[s + 5u] == 111u && src[s + 6u] == 119u) {
      return 5u;
    }
    return 0u;
  }
  if (n == 8u) {
    if (src[s] == 109u && src[s + 1u] == 115u && src[s + 2u] == 116u
        && src[s + 3u] == 111u && src[s + 4u] == 114u && src[s + 5u] == 101u
        && src[s + 6u] == 51u && src[s + 7u] == 50u) {
      return 4u;
    }
  }
  return 0u;
}
fn mem_prim_arity(pid: u32) -> u32 {
  if (pid == 3u || pid == 4u) { return 2u; }
  return 1u;
}
"""

# --------------------------------------------------------------------------- per-function capacity estimator kernel (Draft 15 M3)
_WGSL_CAP = _WGSL_COMMON + r"""
@group(0) @binding(7) var<storage, read> f_start: array<u32>;
@group(0) @binding(8) var<storage, read> f_end: array<u32>;
@group(0) @binding(9) var<storage, read_write> cap_counts: array<u32>; // F x 4: local_need, out_need, call_need, tok_count

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let f = gid.x;
  let F = gmeta[1];
  if (f >= F) { return; }
  T = gmeta[0];
  L = gmeta[2];
  let fs = f_start[f];
  let fe = f_end[f];
  var n_let = 0u;
  var n_for = 0u;
  var n_lbrack = 0u;
  var n_lparen = 0u;
  var n_colon = 0u;
  var bdepth = 0u;
  var max_bdepth = 0u;
  for (var i = fs; i < fe; i += 1u) {
    if (kw(i, 2u)) { n_let += 1u; }
    if (kw(i, 5u)) { n_for += 1u; }
    if (is_lbrack(i)) { n_lbrack += 1u; }
    if (is_lparen(i)) { n_lparen += 1u; }
    if (is_colon(i)) { n_colon += 1u; }
    if (is_lbrace(i)) { bdepth += 1u; if (bdepth > max_bdepth) { max_bdepth = bdepth; } }
    if (is_rbrace(i)) { if (bdepth > 0u) { bdepth -= 1u; } }
  }
  let ntok = select(0u, fe - fs, fe >= fs);
  // Exact upper bound on physical locals: up to 64 for params (32 x [u32]) +
  // 1 per let + 2 per for (ivar + upper temp) + 1 per '[' (index temp) + slack.
  let param_bound = min(64u, n_colon * 2u + 4u);
  let local_need = max(16u, param_bound + n_let + n_for * 2u + n_lbrack + 8u);
  let out_need = max(64u, ntok * 4u + n_lbrack * 16u + n_for * 16u + 32u);
  let call_need = max(4u, n_lparen);
  let frame_need = max(32u, max_bdepth * 2u + 8u);
  let b = f * 4u;
  cap_counts[b + 0u] = local_need;
  cap_counts[b + 1u] = out_need;
  cap_counts[b + 2u] = call_need;
  cap_counts[b + 3u] = frame_need;
}
"""

# --------------------------------------------------------------------------- declaration kernel
_WGSL_DECL = _WGSL_COMMON + r"""
@group(0) @binding(7) var<storage, read> f_start: array<u32>;
@group(0) @binding(8) var<storage, read> f_end: array<u32>;
@group(0) @binding(9) var<storage, read_write> decl: array<u32>;       // MAX_FUNCTIONS x 8
@group(0) @binding(10) var<storage, read_write> params: array<u32>;   // MAX_FUNCTIONS x 32 logical parameter name tokens
@group(0) @binding(11) var<storage, read_write> body_bounds: array<u32>; // F x 2 token ids
@group(0) @binding(12) var<storage, read_write> dsig: array<u32>;     // MAX_FUNCTIONS x 8: 0..31 phys/array bits, 32..63 logical types, 64 return type

// Header type of a logical parameter starting at token p (after its name):
// u32 | bool | [u32].  Returns 1 u32, 2 bool, 3 array, 0 syntax error;
// *end receives the next token after the type.
fn parse_ptype(p: u32, re: u32, endp: ptr<function, u32>) -> u32 {
  if (p >= re) { return 0u; }
  // Type IDs match the frontend TY_* constants: 1 bool, 2 u32, 3 array.
  if (kw(p, 8u)) { *endp = p + 1u; return 2u; }
  if (kw(p, 9u)) { *endp = p + 1u; return 1u; }
  if (is_lbrack(p) && p + 3u < re && kw(p + 1u, 8u) && is_rbrack(p + 2u)) {
    *endp = p + 3u;
    return 3u;
  }
  return 0u;
}
fn parse_rtype(p: u32, re: u32, endp: ptr<function, u32>) -> u32 {
  if (p >= re) { return 0u; }
  if (kw(p, 8u)) { *endp = p + 1u; return 2u; }
  if (kw(p, 9u)) { *endp = p + 1u; return 1u; }
  return 0u;
}

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let f = gid.x;
  if (f >= arrayLength(&f_start)) { return; }
  T = gmeta[0];
  L = gmeta[2];
  let rs = f_start[f];
  let re = f_end[f];
  let d = f * 8u;
  let sb = f * 8u;
  var name_tok = 0xffffffffu;
  var nparams = 0u;
  var body_l = 0xffffffffu;
  var body_r = 0xffffffffu;
  var err = 0u;
  var es = tstart(rs);
  var ee = es;
  var phys = 0u;
  var arrbits = 0u;
  var logty = 0u;
  var logty_hi = 0u;
  var retty = 0u;
  // fn NAME ( params ) -> type {
  var p = rs;
  if (p >= re || !kw(p, 1u)) {
    err = 1u; es = tstart(p); ee = es;
  } else { p += 1u; }
  if (err == 0u) {
    if (p < re && is_ident(p)) {
      name_tok = p;
      if (tok_end[p] - tok_start[p] > 255u) { err = 1u; es = tok_start[p]; ee = tok_end[p]; }
      else if (is_memory_name(p)) { err = 5u; es = tok_start[p]; ee = tok_end[p]; }
      p += 1u;
    } else { err = 1u; es = tstart(p); ee = es; }
  }
  if (err == 0u) {
    if (p < re && is_lparen(p)) { p += 1u; }
    else { err = 1u; es = tstart(p); ee = es; }
  }
  if (err == 0u) {
    if (p < re && is_rparen(p)) {
      p += 1u;
    } else {
      loop {
        if (!(p < re && is_ident(p))) { err = 1u; es = tstart(p); ee = es; break; }
        if (tok_end[p] - tok_start[p] > 255u) { err = 1u; es = tok_start[p]; ee = tok_end[p]; break; }
        if (p + 1u >= re || !is_colon(p + 1u)) { err = 1u; es = tstart(p + 1u); ee = es; break; }
        var tend = p;
        let pty = parse_ptype(p + 2u, re, &tend);
        if (pty == 0u) { err = 1u; es = tstart(p + 2u); ee = es; break; }
        if (nparams >= 32u) { err = 1u; es = tok_start[p]; ee = tok_end[p]; break; }
        params[f * 32u + nparams] = p;
        if (pty == 3u) {
          arrbits |= (1u << nparams);
          if (nparams < 16u) { logty |= (3u << (nparams * 2u)); }
          else { logty_hi |= (3u << ((nparams - 16u) * 2u)); }
          phys += 2u;
        } else {
          if (nparams < 16u) { logty |= (pty << (nparams * 2u)); }
          else { logty_hi |= (pty << ((nparams - 16u) * 2u)); }
          phys += 1u;
        }
        nparams += 1u;
        p = tend;
        if (p < re && is_comma(p)) { p += 1u; continue; }
        if (p < re && is_rparen(p)) { p += 1u; break; }
        err = 1u; es = tstart(p); ee = es; break;
      }
    }
  }
  if (err == 0u) {
    if (p < re && is_arrow(p)) { p += 1u; }
    else { err = 1u; es = tstart(p); ee = es; }
  }
  if (err == 0u) {
    var tend = p;
    retty = parse_rtype(p, re, &tend);
    if (retty == 0u) { err = 1u; es = tstart(p); ee = es; }
    else { p = tend; }
  }
  if (err == 0u) {
    if (p < re && is_lbrace(p)) { body_l = p; p += 1u; }
    else { err = 1u; es = tstart(p); ee = es; }
  }
  // The declaration must end with '}' at the last token of the region.
  if (err == 0u) {
    if (re == 0u || !is_rbrace(re - 1u)) { err = 1u; es = tstart(re); ee = es; }
    else { body_r = re - 1u; }
  }
  if (err != 0u) {
    name_tok = 0xffffffffu;
  }
  decl[d + 0u] = name_tok;
  if (name_tok < T) {
    decl[d + 1u] = tok_start[name_tok];
    decl[d + 2u] = tok_end[name_tok];
  } else {
    decl[d + 1u] = 0u;
    decl[d + 2u] = 0u;
  }
  decl[d + 3u] = phys;      // physical Wasm i32 parameter count
  decl[d + 4u] = err;
  decl[d + 5u] = es;
  decl[d + 6u] = ee;
  decl[d + 7u] = nparams;   // logical parameter count
  dsig[sb + 0u] = arrbits;
  dsig[sb + 1u] = logty;
  dsig[sb + 2u] = retty;
  dsig[sb + 3u] = logty_hi;
  body_bounds[f * 2u] = body_l;
  body_bounds[f * 2u + 1u] = body_r;
}
"""

# --------------------------------------------------------------------------- call-graph kernels (parallel token scan + per-fn pack)
_WGSL_CALL_SCAN = _WGSL_COMMON + r"""
@group(0) @binding(7) var<storage, read> f_start: array<u32>;
@group(0) @binding(8) var<storage, read> decl: array<u32>;
@group(0) @binding(9) var<storage, read> body_bounds: array<u32>;
@group(0) @binding(10) var<storage, read_write> call_info: array<u32>; // T x 4: tag, g, err, owner_f

fn find_owner(i: u32, F: u32) -> u32 {
  var lo = 0u;
  var hi = F;
  while (lo + 1u < hi) {
    let mid = (lo + hi) >> 1u;
    if (f_start[mid] <= i) { lo = mid; } else { hi = mid; }
  }
  return lo;
}
fn find_decl(name_tok: u32, F: u32) -> u32 {
  let nlen = tok_end[name_tok] - tok_start[name_tok];
  for (var g = 0u; g < F; g += 1u) {
    let d = g * 8u;
    if (decl[d + 4u] == 0u && decl[d + 0u] < T && (decl[d + 2u] - decl[d + 1u]) == nlen) {
      if (same_name(decl[d + 0u], name_tok)) { return g; }
    }
  }
  return 0xffffffffu;
}
// Number of top-level arguments of the call whose '(' is at token lp.
fn call_arity(lp: u32, lim: u32) -> u32 {
  if (lp + 1u >= lim) { return 0u; }
  if (is_rparen(lp + 1u)) { return 0u; }
  var depth = 0u;
  var bdepth = 0u;
  var n = 1u;
  var j = lp + 1u;
  var done = false;
  while (!done && j < lim) {
    if (is_lparen(j)) { depth += 1u; }
    if (is_lbrack(j)) { bdepth += 1u; }
    if (is_rbrack(j)) { if (bdepth > 0u) { bdepth -= 1u; } }
    if (is_rparen(j)) {
      if (depth == 0u) { done = true; } else { depth -= 1u; }
    }
    if (!done && is_comma(j) && depth == 0u && bdepth == 0u) { n += 1u; }
    j += 1u;
  }
  return n;
}

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let i = gid.x;
  T = gmeta[0];
  let F = gmeta[1];
  L = gmeta[2];
  if (i >= T || F == 0u) { return; }
  let ci = i * 4u;
  call_info[ci + 0u] = 0u;
  call_info[ci + 1u] = 0xffffffffu;
  call_info[ci + 2u] = 0u;
  call_info[ci + 3u] = 0u;
  if (tok_kind[i] != 1u || is_reserved(i) || i + 1u >= T || !is_lparen(i + 1u)) { return; }
  if ((tok_end[i] - tok_start[i] == 3u) && src[tok_start[i]] == 108u && src[tok_start[i] + 1u] == 101u && src[tok_start[i] + 2u] == 110u) {
    return;
  }
  let f = find_owner(i, F);
  if (decl[f * 8u + 4u] != 0u) { return; }
  let bs = body_bounds[f * 2u];
  let be = body_bounds[f * 2u + 1u];
  if (bs == 0xffffffffu || be == 0xffffffffu || i <= bs || i >= be) { return; }
  let pid = mem_prim_id(i);
  if (pid != 0u) {
    let want = mem_prim_arity(pid);
    let have = call_arity(i + 1u, be);
    call_info[ci + 0u] = 2u;
    call_info[ci + 1u] = pid;
    call_info[ci + 2u] = select(0u, 2u, have != want);
    call_info[ci + 3u] = f;
    return;
  }
  let g = find_decl(i, F);
  call_info[ci + 0u] = 1u;
  call_info[ci + 1u] = g;
  call_info[ci + 3u] = f;
  if (g == 0xffffffffu) {
    call_info[ci + 2u] = 3u;
    return;
  }
  let want = decl[g * 8u + 7u];
  let have = call_arity(i + 1u, be);
  call_info[ci + 2u] = select(0u, 2u, have != want);
}
"""

_WGSL_GRAPH = _WGSL_COMMON + r"""
@group(0) @binding(7) var<storage, read> decl: array<u32>;
@group(0) @binding(8) var<storage, read> body_bounds: array<u32>;
@group(0) @binding(9) var<storage, read_write> edges: array<u32>;  // MAX_FUNCTIONS x MAX_FUNCTIONS
@group(0) @binding(10) var<storage, read_write> calls: array<u32>; // sum(call_cap) x 3
@group(0) @binding(11) var<storage, read_write> gresult: array<u32>; // F x 8
@group(0) @binding(12) var<storage, read> call_meta: array<u32>; // F x 2 (call_base, call_cap)
@group(0) @binding(13) var<storage, read> call_info: array<u32>; // T x 4 (tag, g, err, owner_f)

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let f = gid.x;
  let F = gmeta[1];
  if (f >= F) { return; }
  T = gmeta[0];
  L = gmeta[2];
  let r = f * 8u;
  gresult[r + 0u] = 0u;  // error code
  gresult[r + 1u] = 0u;  // error start
  gresult[r + 2u] = 0u;  // error end
  gresult[r + 3u] = 0u;  // call count
  let d = f * 8u;
  if (decl[d + 4u] != 0u) { return; }
  let bs = body_bounds[f * 2u];
  let be = body_bounds[f * 2u + 1u];
  if (bs == 0xffffffffu || be == 0xffffffffu || bs >= be) { return; }
  let base = call_meta[f * 2u + 0u];
  let ccap = call_meta[f * 2u + 1u];
  var cc = 0u;
  for (var i = bs + 1u; i < be; i += 1u) {
    let ci = i * 4u;
    let tag = call_info[ci + 0u];
    if (tag == 0u) { continue; }
    let g = call_info[ci + 1u];
    let cerr = call_info[ci + 2u];
    if (tag == 2u) {
      if (cerr != 0u && gresult[r + 0u] == 0u) {
        gresult[r + 0u] = cerr; gresult[r + 1u] = tok_start[i]; gresult[r + 2u] = tok_end[i];
      }
      continue;
    }
    if (cc >= ccap) {
      if (gresult[r + 0u] == 0u) {
        gresult[r + 0u] = 7u; gresult[r + 1u] = tok_start[i]; gresult[r + 2u] = tok_end[i];
      }
      continue;
    }
    if (cerr != 0u && gresult[r + 0u] == 0u) {
      gresult[r + 0u] = cerr; gresult[r + 1u] = tok_start[i]; gresult[r + 2u] = tok_end[i];
    }
    calls[(base + cc) * 3u + 0u] = i;
    calls[(base + cc) * 3u + 1u] = f;
    calls[(base + cc) * 3u + 2u] = g;
    if (g != 0xffffffffu) {
      edges[f * MAX_FUNCTIONS + g] = 1u;
    }
    cc += 1u;
  }
  gresult[r + 3u] = cc;
}
"""

# --------------------------------------------------------------------------- parameter type token kernel
# Per token: 1 bool, 2 u32, 3 [u32] (array base), 4 array length, 0 other
# (1/2 match the frontend TY_BOOL/TY_U32 constants).
_WGSL_PTOK = _WGSL_COMMON + r"""
@group(0) @binding(7) var<storage, read_write> ptok: array<u32>;  // T

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let i = gid.x;
  T = gmeta[0];
  L = gmeta[2];
  if (i >= T) { return; }
  var r = 0u;
  if (kw(i, 8u)) { r = 2u; }
  else if (kw(i, 9u)) { r = 1u; }
  else if (is_lbrack(i) && i + 2u < T && kw(i + 1u, 8u) && is_rbrack(i + 2u)) { r = 3u; }
  ptok[i] = r;
}
"""

# --------------------------------------------------------------------------- closure kernels
_WGSL_CLOSURE_INIT = r"""
@group(0) @binding(0) var<storage, read> edges: array<u32>;
@group(0) @binding(1) var<storage, read_write> clo_a: array<u32>;
@group(0) @binding(2) var<storage, read_write> clo_b: array<u32>;
@group(0) @binding(3) var<storage, read> gmeta: array<u32>;
const MAX_FUNCTIONS: u32 = 2048u;
@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let w = gid.x;
  let nw = gmeta[4];   // row words
  let F = gmeta[1];
  let total = F * nw;
  if (w >= total) { return; }
  let row = w / nw;
  let bit = w % nw;
  var v = 0u;
  let base = bit * 32u;
  for (var b = 0u; b < 32u; b += 1u) {
    let g = base + b;
    if (g < F && edges[row * MAX_FUNCTIONS + g] != 0u) { v |= (1u << b); }
  }
  clo_a[w] = v;
  clo_b[w] = v;
}
"""

_WGSL_CLOSURE_STEP = r"""
@group(0) @binding(0) var<storage, read> cur: array<u32>;
@group(0) @binding(1) var<storage, read> prev: array<u32>;
@group(0) @binding(2) var<storage, read_write> next: array<u32>;
@group(0) @binding(3) var<storage, read> gmeta: array<u32>;
@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let w = gid.x;
  let nw = gmeta[4];
  let total = gmeta[1] * nw;
  if (w >= total) { return; }
  let row = w / nw;
  let word = w % nw;
  let base = row * nw;
  var acc = cur[w];
  for (var j = 0u; j < nw; j += 1u) {
    let bits = prev[base + j];
    for (var b = 0u; b < 32u; b += 1u) {
      if (((bits >> b) & 1u) != 0u) {
        let k = j * 32u + b;
        acc |= cur[k * nw + word];
      }
    }
  }
  next[w] = acc;
}
"""

_WGSL_CLOSURE_FINISH = r"""
@group(0) @binding(0) var<storage, read> clo: array<u32>;
@group(0) @binding(1) var<storage, read_write> cyc: array<u32>;
@group(0) @binding(2) var<storage, read> gmeta: array<u32>;
@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let f = gid.x;
  if (f >= gmeta[1]) { return; }
  let nw = gmeta[4];
  cyc[f] = (clo[f * nw + f / 32u] >> (f % 32u)) & 1u;
}
"""

# --------------------------------------------------------------------------- frontend kernel
_WGSL_FRONT = _WGSL_COMMON + r"""
@group(0) @binding(7) var<storage, read> decl: array<u32>;        // MAX_FUNCTIONS x 8
@group(0) @binding(8) var<storage, read> params: array<u32>;      // MAX_FUNCTIONS x 32
@group(0) @binding(9) var<storage, read> body_bounds: array<u32>; // F x 2
@group(0) @binding(10) var<storage, read_write> plan: array<u32>;  // instruction pairs (op, imm)
@group(0) @binding(11) var<storage, read_write> res: array<u32>;  // F x 16
@group(0) @binding(12) var<storage, read_write> fstate: array<u32>; // F x 24
@group(0) @binding(13) var<storage, read_write> locals: array<u32>; // F x MAX_LOCALS x 5
@group(0) @binding(14) var<storage, read_write> frames: array<u32>; // F x MAX_FRAMES x 9
@group(0) @binding(15) var<storage, read_write> nodes: array<u32>;  // F x MAX_NODES x 5
@group(0) @binding(16) var<storage, read_write> val: array<u32>;    // F x MAX_VAL
@group(0) @binding(17) var<storage, read_write> ef: array<u32>;     // F x MAX_EF
@group(0) @binding(18) var<storage, read_write> cframes: array<u32>; // F x MAX_CF x 6
@group(0) @binding(19) var<storage, read_write> ebase: array<u32>;  // F x 12
@group(0) @binding(20) var<storage, read> fact: array<u32>;        // F: 1 = this kernel handles f
@group(0) @binding(21) var<storage, read> ptok: array<u32>;        // T: 1 u32, 2 bool, 3 array base, 4 array length
@group(0) @binding(22) var<storage, read> dsig: array<u32>;        // MAX_FUNCTIONS x 8: 0..31 phys/array bits, 32..63 logical types, 64 return

const MAX_LOCALS: u32 = 128u;
const MAX_FRAMES: u32 = 64u;
const MAX_OUT: u32 = 4096u;
const MAX_NODES: u32 = 256u;
const MAX_VAL: u32 = 256u;
const MAX_EF: u32 = 128u;
const MAX_CF: u32 = 32u;
const SENT: u32 = 0xffffffffu;
const FSTATE_FIELDS: u32 = 24u;
const EBASE_FIELDS: u32 = 12u;
const ERRC: u32 = 0u;
const ERRS: u32 = 1u;
const ERRE: u32 = 2u;
const TY: u32 = 3u;
const TY_BOOL: u32 = 1u;
const TY_U32: u32 = 2u;
const TY_ARRAY: u32 = 3u;

// fstate per function:
//  0 pos, 1 re, 2 err_code, 3 err_start, 4 err_end, 5 ret_seen, 6 hidden_max,
//  7 out_n, 8 nlocals, 9 scope_depth, 10 depth_now, 11 eftop, 12 cf_top,
// 13 nnodes, 14 vtop, 15 xstart, 16 pending, 17 tok, 18 ivar, 19 li,
// 20 ftok, 21 done, 22 iidx, 23 name_tok
// locals[k] (5 words): 0 name token, 1 kind (0 = named binding, 1 = hidden
// loop bound temp), 2 type (1 bool, 2 u32, 3 [u32] base, 4 [u32] length),
// 3 read-only flag, 4 scope depth.  Named bindings are active only while
// their scope depth is <= the current scope depth (scopes close by restoring
// the depth, so a closed binding is never found again); hidden temps are
// never returned by a name lookup.  Physical Wasm local index == k.
var<private> FS: u32;
var<private> EB: u32;
var<private> fid: u32;
var<private> F: u32;
var<private> expect_operand: bool;

fn fpos() -> u32 { return fstate[FS + 0u]; }
fn set_fpos(v: u32) { fstate[FS + 0u] = v; }
fn fre() -> u32 { return fstate[FS + 1u]; }
fn set_err(code: u32, s: u32, e: u32) {
  if (ebase[EB + ERRC] == 0u) {
    ebase[EB + ERRC] = code; ebase[EB + ERRS] = s; ebase[EB + ERRE] = e;
  }
}
fn fail(code: u32, s: u32, e: u32) -> bool { set_err(code, s, e); return false; }
fn fok() -> bool { return ebase[EB + ERRC] == 0u; }
fn emit(op: u32, imm: u32) {
  let n = fstate[FS + 7u];
  let cap_out = ebase[EB + 7u];
  if (n < cap_out) {
    let ib = res[fid * 16u + 4u];
    plan[(ib + n) * 2u] = op;
    plan[(ib + n) * 2u + 1u] = imm;
    fstate[FS + 7u] = n + 1u;
  } else if (ebase[EB + ERRC] == 0u) {
    ebase[EB + 8u] = 2u;
    set_err(7u, tstart(fpos()), tstart(fpos()));
  }
}

// ---- expression helpers ---------------------------------------------------
fn meaning_of(i: u32) -> u32 {
  if (tok_end[i] - tok_start[i] == 2u) {
    if (is_pair(i, 61u, 61u)) { return 3u; }
    if (is_pair(i, 33u, 61u)) { return 4u; }
    if (is_pair(i, 60u, 61u)) { return 6u; }
    if (is_pair(i, 62u, 61u)) { return 8u; }
    if (is_pair(i, 60u, 60u)) { return 11u; }
    if (is_pair(i, 62u, 62u)) { return 12u; }
    return 0u;
  }
  let c = src[tok_start[i]];
  if (c == 60u) { return 5u; }
  if (c == 62u) { return 7u; }
  if (c == 38u) { return 13u; }
  let r = op_rule(c);
  if (r.x == 1u) { return r.w; }
  return 0u;
}
fn bin_prec(i: u32) -> u32 {
  if (i >= T || tok_kind[i] != 3u) { return 0u; }
  let c = src[tok_start[i]];
  if (tok_end[i] - tok_start[i] == 2u) {
    if (is_pair(i, 60u, 60u) || is_pair(i, 62u, 62u)) { return 8u; }
    if (is_pair(i, 61u, 61u) || is_pair(i, 33u, 61u) || is_pair(i, 60u, 61u) || is_pair(i, 62u, 61u)) { return 5u; }
    return 0u;
  }
  if (c == 60u || c == 62u) { return 5u; }
  if (c == 38u) { return 6u; }
  let r = op_rule(c);
  if (r.x == 1u) { return r.y; }
  return 0u;
}
fn bin_dir(i: u32) -> u32 {
  if (i >= T || tok_kind[i] != 3u) { return 0u; }
  if (tok_end[i] - tok_start[i] == 2u) { return 0u; }
  let c = src[tok_start[i]];
  if (c == 60u || c == 62u || c == 38u) { return 0u; }
  let r = op_rule(c);
  if (r.x == 1u) { return r.z; }
  return 0u;
}
fn bin_op(i: u32) -> u32 {
  if (i >= T || tok_kind[i] != 3u) { return 0u; }
  let c = src[tok_start[i]];
  if (tok_end[i] - tok_start[i] == 2u) {
    if (is_pair(i, 60u, 60u)) { return 0x74u; }
    if (is_pair(i, 62u, 62u)) { return 0x76u; }
    if (is_pair(i, 61u, 61u)) { return 0x46u; }
    if (is_pair(i, 33u, 61u)) { return 0x47u; }
    if (is_pair(i, 60u, 61u)) { return 0x4du; }
    if (is_pair(i, 62u, 61u)) { return 0x4fu; }
    return 0u;
  }
  if (c == 60u) { return 0x49u; }
  if (c == 62u) { return 0x4bu; }
  if (c == 38u) { return 0x71u; }
  let r = op_rule(c);
  if (r.x == 1u) {
    if (r.w == 1u) { return 0x6au; }
    if (r.w == 2u) { return 0x6cu; }
  }
  return 0u;
}
fn bin_ty(i: u32, lt: u32, rt: u32) -> u32 {
  let op = bin_op(i);
  if (op == 0u) { return 0u; }
  let m = meaning_of(i);
  if (m == 3u || m == 4u) {
    // == / != : both operands same type (u32 or bool), result bool
    if ((lt == TY_U32 || lt == TY_BOOL) && lt == rt) { return TY_BOOL; }
    return 0u;
  }
  if (m >= 5u && m <= 8u) {
    // ordered comparisons (< <= > >=) take u32 and return bool
    if (lt == TY_U32 && rt == TY_U32) { return TY_BOOL; }
    return 0u;
  }
  if (m >= 11u && m <= 13u) {
    // bit ops (&, |, ^) take u32 and return u32
    if (lt == TY_U32 && rt == TY_U32) { return TY_U32; }
    return 0u;
  }
  if (lt != TY_U32 || rt != TY_U32) { return 0u; }
  // The uploaded rules type table uses legacy IDs 1=u32, 2=bool.
  let tr = type_lookup(m, 1u, 1u);
  if (tr == 1u) { return TY_U32; }
  if (tr == 2u) { return TY_BOOL; }
  return 0u;
}

// ---- storage accessors ------------------------------------------------------
fn local_base() -> u32 { return ebase[EB + 4u] * 5u; }
fn frame_base() -> u32 { return ebase[EB + 9u] * 9u; }
fn node_base() -> u32 { return fid * MAX_NODES * 5u; }
fn val_base() -> u32 { return fid * MAX_VAL; }
fn ef_base_arr() -> u32 { return fid * MAX_EF; }
fn cf_base() -> u32 { return fid * MAX_CF * 6u; }
fn add_local(s: u32, ty: u32, ro: u32, hidden: u32) -> u32 {
  let n = fstate[FS + 8u];
  if (n >= ebase[EB + 5u]) {
    if (ebase[EB + 8u] == 0u) { ebase[EB + 8u] = 1u; }
    return SENT;
  }
  let lb = local_base() + n * 5u;
  locals[lb + 0u] = s; locals[lb + 1u] = hidden; locals[lb + 2u] = ty;
  locals[lb + 3u] = ro; locals[lb + 4u] = fstate[FS + 9u];
  fstate[FS + 8u] = n + 1u;
  return n;
}
fn local_start(k: u32) -> u32 { return locals[local_base() + k * 5u]; }
fn local_hidden(k: u32) -> u32 { return locals[local_base() + k * 5u + 1u]; }
fn local_ty(k: u32) -> u32 { return locals[local_base() + k * 5u + 2u]; }
fn local_ro(k: u32) -> u32 { return locals[local_base() + k * 5u + 3u]; }
fn local_scope(k: u32) -> u32 { return locals[local_base() + k * 5u + 4u]; }
// Innermost active named binding (physical slot).  Parameters (depth 0) are
// active at every scope depth; an inner binding of the same name shadows an
// outer one.  Hidden temps are never name-addressable.
fn find_local(i: u32) -> u32 {
  let n = fstate[FS + 8u];
  let sd = fstate[FS + 9u];
  var k = n;
  var found = SENT;
  var done = false;
  while (!done && k > 0u) {
    k -= 1u;
    if (local_hidden(k) == 0u) {
      if (local_scope(k) <= sd) {
        if (same_name(i, local_start(k))) { found = k; done = true; }
      }
    }
  }
  return found;
}
// Duplicate binding in the current scope (params and the function body are
// both depth 0).
fn current_has(name_tok: u32) -> bool {
  let n = fstate[FS + 8u];
  let sd = fstate[FS + 9u];
  for (var k = 0u; k < n; k += 1u) {
    if (local_hidden(k) == 0u && local_scope(k) == sd && same_name(name_tok, local_start(k))) { return true; }
  }
  return false;
}
// Allocate a hidden, never name-addressable loop bound temp; returns SENT on
// overflow.  It stays out of the binding lookup but is counted in nlocals so
// every emitted local index stays below the final local_count.
fn alloc_temp() -> u32 {
  let t = add_local(0u, TY_U32, 1u, 1u);
  if (t == SENT) { return SENT; }
  if (t > fstate[FS + 6u]) { fstate[FS + 6u] = t; }
  return t;
}
fn push_frame(kind: u32, base: u32) -> bool {
  let d = fstate[FS + 10u];
  if (d >= ebase[EB + 10u]) { ebase[EB + 8u] = 3u; return fail(7u, tstart(base), tstart(base)); }
  let fb = frame_base() + d * 9u;
  for (var q = 0u; q < 9u; q += 1u) { frames[fb + q] = 0u; }
  frames[fb + 0u] = kind;
  frames[fb + 2u] = base;
  frames[fb + 3u] = fstate[FS + 9u];
  fstate[FS + 10u] = d + 1u;
  return true;
}
fn frame_at(d: u32) -> u32 { return frame_base() + d * 9u; }

fn find_decl(name_tok: u32) -> u32 {
  for (var g = 0u; g < F; g += 1u) {
    let d = g * 8u;
    if (decl[d + 4u] == 0u && decl[d + 0u] < T && same_name(decl[d + 0u], name_tok)) { return g; }
  }
  return SENT;
}

// ---- expression parser --------------------------------------------------------
// A small single-pass parser: operands are values on a stack, binary
// operators are applied with the rules-driven precedence via a compact
// operator stack.  Calls are primary expressions; arguments are parsed as
// full expressions on the same stacks, bounded by the call frame's bases.
// nodes[n] (5 words): 0 type (1 bool, 2 u32), 1 kind (0 local.get, 1 const,
// 2 binary op, 3 call, 4 len, 5 index), 2 value (slot / literal / imm),
// 3 op (binary opcode, or 0), 4 extra (base local slot for len/index).
fn push_node(ty: u32, kind: u32, v: u32, op: u32, imm: u32) -> bool {
  let nn = fstate[FS + 13u];
  let vt = fstate[FS + 14u];
  if (nn >= MAX_NODES || vt >= MAX_VAL) { ebase[EB + 8u] = 4u; return fail(7u, tstart(fpos()), tstart(fpos())); }
  let nb = node_base() + nn * 5u;
  nodes[nb + 0u] = ty; nodes[nb + 1u] = kind; nodes[nb + 2u] = v;
  nodes[nb + 3u] = op; nodes[nb + 4u] = imm;
  val[val_base() + vt] = nn;
  fstate[FS + 14u] = vt + 1u;
  fstate[FS + 13u] = nn + 1u;
  return true;
}
fn push_ef(entry: u32) -> bool {
  let t = fstate[FS + 11u];
  if (t >= MAX_EF) { ebase[EB + 8u] = 5u; return fail(7u, tstart(fpos()), tstart(fpos())); }
  ef[ef_base_arr() + t] = entry;
  fstate[FS + 11u] = t + 1u;
  return true;
}
fn ef_top() -> u32 { let t = fstate[FS + 11u]; if (t == 0u) { return 0u; } return ef[ef_base_arr() + t - 1u]; }
fn is_paren_entry(e: u32) -> bool { return e == 0xffffffffu; }
fn is_brack_entry(e: u32) -> bool { return e == 0xfffffffeu; }
fn is_group_entry(e: u32) -> bool { return e >= 0xfffffffeu; }
fn reduce_top() -> bool {
  let t = fstate[FS + 11u];
  let e = ef[ef_base_arr() + t - 1u];
  fstate[FS + 11u] = t - 1u;
  if (is_group_entry(e)) { return fail(1u, tstart(fstate[FS + 15u]), tstart(fstate[FS + 15u])); }
  let op_tok = e >> 8u;
  let vt = fstate[FS + 14u];
  if (vt < 2u) { return fail(1u, tstart(op_tok), tend(op_tok)); }
  let lty = nodes[node_base() + val[val_base() + vt - 2u] * 5u + 0u];
  let rty = nodes[node_base() + val[val_base() + vt - 1u] * 5u + 0u];
  let ty = bin_ty(op_tok, lty, rty);
  if (ty == 0u) { return fail(2u, tstart(op_tok), tend(op_tok)); }
  fstate[FS + 14u] = vt - 2u;
  return push_node(ty, 2u, 0u, bin_op(op_tok), 0u);
}
fn expr_start(i: u32) -> bool {
  let r = fre();
  if (i >= r) { return false; }
  if (tok_kind[i] == 2u || is_lparen(i)) { return true; }
  if (tok_kind[i] == 1u) {
    if (kw(i, 10u) || kw(i, 11u)) { return true; }   // true / false literals
    if (!is_reserved(i)) { return true; }
  }
  return false;
}

fn tk(i: u32) -> u32 { return tok_kind[i]; }
fn ts_(i: u32) -> u32 { return tok_start[i]; }
fn te_(i: u32) -> u32 { return tok_end[i]; }
fn is_len_call(i: u32) -> bool { return tok_is(i, 108u, 101u, 110u, 0u, 3u); }
// An array parameter occupies two consecutive physical locals: the base
// pointer at slot li (the named TY_ARRAY binding) and its element length in
// the immediately following hidden slot.
fn arr_base(li: u32) -> u32 { return li; }
fn arr_len(li: u32) -> u32 { return li + 1u; }
fn after_operand(i0: u32) -> u32 {
  let r = fre();
  var i = i0;
  if (i >= r) { return 0xffffffffu; }
  let k = tk(i);
  if (is_rbrace(i) || is_lbrace(i) || is_dotdot(i) || is_stmt_start(i)
      || (k == 1u && i + 1u < r && is_assign(i + 1u))) {
    return 0xffffffffu;
  }
  if (tok_kind[i] == 4u && src[tok_start[i]] == 93u) {
    // A ']' closes an index expression only when the innermost pending open
    // construct is a '[' entry; otherwise it is an unexpected token.
    var has_brack = false;
    for (var q = fstate[FS + 11u]; q > 0u; q -= 1u) {
      if (is_brack_entry(ef[ef_base_arr() + q - 1u])) { has_brack = true; break; }
    }
    if (!has_brack) { set_err(1u, tok_start[i], tok_end[i]); return 0xfffffffeu; }
    loop {
      if (fstate[FS + 11u] == 0u) { set_err(1u, tok_start[i], tok_end[i]); return 0xfffffffeu; }
      if (is_brack_entry(ef_top())) { fstate[FS + 11u] -= 1u; break; }
      if (!reduce_top()) { return 0xfffffffeu; }
    }
    // Build the index load node: base array local (kind 0) + u32 index expr.
    let vt = fstate[FS + 14u];
    if (vt < 2u) { set_err(1u, tok_start[i], tok_end[i]); return 0xfffffffeu; }
    let bn = val[val_base() + vt - 2u];
    let inode = val[val_base() + vt - 1u];
    let bnb = node_base() + bn * 5u;
    if (nodes[bnb + 1u] != 0u) { set_err(2u, tok_start[i], tok_end[i]); return 0xfffffffeu; }
    let bslot = nodes[bnb + 2u];
    if (local_ty(bslot) != TY_ARRAY) { set_err(2u, tok_start[i], tok_end[i]); return 0xfffffffeu; }
    if (nodes[node_base() + inode * 5u + 0u] != TY_U32) { set_err(2u, tok_start[i], tok_end[i]); return 0xfffffffeu; }
    let hidx = add_local(0u, TY_U32, 0u, 1u);
    if (hidx == SENT) { set_err(1u, tok_start[i], tok_end[i]); return 0xfffffffeu; }
    fstate[FS + 14u] = vt - 2u;
    if (!push_node(TY_U32, 5u, hidx, 0u, bslot)) { return 0xfffffffeu; }
    return i + 1u;
  }
  if (tok_kind[i] == 4u && src[tok_start[i]] == 91u) {
    // postfix index on the last operand: needs a u32 value (a u32 array
    // parameter or another u32 expression) on top of the value stack.
    let vt = fstate[FS + 14u];
    if (vt < 1u) { set_err(1u, tok_start[i], tok_end[i]); return 0xfffffffeu; }
    let top_node = val[val_base() + vt - 1u];
    let nb = node_base() + top_node * 5u;
    let nty = nodes[nb + 0u];
    let nkind = nodes[nb + 1u];
    if (nkind != 0u) { if (nty != TY_U32) { set_err(2u, tok_start[i], tok_end[i]); return 0xfffffffeu; } }
    else { if (local_ty(nodes[nb + 2u]) != TY_ARRAY) { if (nty != TY_U32) { set_err(2u, tok_start[i], tok_end[i]); return 0xfffffffeu; } } }
    // bracket sentinel: 0xfffffffeu (paren sentinel is 0xffffffffu).
    if (!push_ef(0xfffffffeu)) { return 0xfffffffeu; }
    expect_operand = true;
    return i + 1u;
  }
  if (k == 3u && is_rparen(i)) {
    // If an open call frame exists above the innermost paren entry, this ')'
    // closes the call argument list: let the call-close step handle it.
    let ct = fstate[FS + 12u];
    var stop_ef = 0u;
    if (ct > 0u) {
      let cb0 = cf_base() + (ct - 1u) * 6u;
      stop_ef = cframes[cb0 + 5u];
      if (fstate[FS + 11u] <= stop_ef) { return 0xffffffffu; }
    }
    var has_paren = false;
    for (var q = fstate[FS + 11u]; q > stop_ef; q -= 1u) {
      let ev = ef[ef_base_arr() + q - 1u];
      if (is_paren_entry(ev)) { has_paren = true; break; }
      if (is_brack_entry(ev)) { break; }
    }
    if (!has_paren) { return 0xffffffffu; }
    loop {
      if (fstate[FS + 11u] <= stop_ef) { set_err(1u, tok_start[i], tok_end[i]); return 0xfffffffeu; }
      if (is_paren_entry(ef_top())) { fstate[FS + 11u] -= 1u; break; }
      if (!reduce_top()) { return 0xfffffffeu; }
    }
    return i + 1u;
  }
  if (k == 3u && bin_prec(i) != 0u) {
    let prec = bin_prec(i);
    let dir = bin_dir(i);
    let ct = fstate[FS + 12u];
    var stop_ef = 0u;
    if (ct > 0u) {
      let cb0 = cf_base() + (ct - 1u) * 6u;
      stop_ef = cframes[cb0 + 5u];
    }
    loop {
      if (fstate[FS + 11u] <= stop_ef) { break; }
      let top = ef_top();
      if (top == 0u) { break; }
      if (is_group_entry(top)) { break; }
      let tp = top & 0xffu;
      if (tp > prec || (tp == prec && dir == 0u)) { if (!reduce_top()) { return 0xfffffffeu; } }
      else { break; }
    }
    if (!push_ef((i << 8u) | (prec & 0xffu))) { return 0xfffffffeu; }
    expect_operand = true;
    return i + 1u;
  }
  set_err(1u, tok_start[i], tok_end[i]);
  return 0xfffffffeu;
}

fn parse_expr() -> bool {
  let xstart = fpos();
  fstate[FS + 15u] = xstart;
  fstate[FS + 13u] = 0u; fstate[FS + 14u] = 0u; fstate[FS + 11u] = 0u; fstate[FS + 12u] = 0u;
  expect_operand = true;
  var i = xstart;
  let r = fre();
  loop {
    if (expect_operand) {
      if (i >= r) { return fail(1u, tstart(i), tstart(i)); }
      let k = tk(i);
      if (k == 2u) {
        var v = 0u; var ov = false;
        for (var q = tok_start[i]; q < tok_end[i]; q += 1u) {
          let d = src[q] - 48u;
          if (v > 429496729u || (v == 429496729u && d > 5u)) { ov = true; v = 4294967295u; }
          else { v = v * 10u + d; }
        }
        if (ov) { return fail(4u, tok_start[i], tok_end[i]); }
        if (!push_node(TY_U32, 1u, v, 0u, 0u)) { return false; }
        expect_operand = false;
        i += 1u;
      } else if (k == 1u && (kw(i, 10u) || kw(i, 11u))) {
        // true / false: bool literals
        if (!push_node(TY_BOOL, 1u, select(0u, 1u, kw(i, 10u)), 0u, 0u)) { return false; }
        expect_operand = false;
        i += 1u;
      } else if (k == 1u && tok_is(i, 108u, 101u, 110u, 0u, 3u)) {
        // len(s): logical array argument, result u32
        if (i + 2u >= r || !is_lparen(i + 1u)) { return fail(1u, tstart(i), tstart(i)); }
        let a = i + 2u;
        if (a >= r || tok_kind[a] != 1u || is_reserved(a)) { return fail(1u, tstart(a), tstart(a)); }
        let li = find_local(a);
        if (li == SENT) { return fail(3u, tok_start[a], tok_end[a]); }
        if (local_ty(li) != TY_ARRAY) { return fail(2u, tok_start[a], tok_end[a]); }
        if (a + 2u >= r || !is_rparen(a + 1u)) { return fail(1u, tstart(a + 1u), tstart(a + 1u)); }
        if (!push_node(TY_U32, 4u, arr_len(li), 0u, 0u)) { return false; }
        expect_operand = false;
        i = a + 2u;
      } else if (k == 1u && !is_reserved(i)) {
        if (i + 1u < r && is_lparen(i + 1u)) {
          let pid = mem_prim_id(i);
          var g = 0u;
          var want = 0u;
          if (pid != 0u) {
            g = 0x80000000u | pid;
            want = mem_prim_arity(pid);
          } else {
            g = find_decl(i);
            if (g == SENT) { return fail(3u, tok_start[i], tok_end[i]); }
            want = decl[g * 8u + 7u];   // logical arity
          }
          let ct = fstate[FS + 12u];
          if (ct >= MAX_CF) { ebase[EB + 8u] = 6u; return fail(7u, tok_start[i], tok_end[i]); }
          let cb = cf_base() + ct * 6u;
          cframes[cb + 0u] = i; cframes[cb + 1u] = g; cframes[cb + 2u] = want;
          cframes[cb + 3u] = 0u; cframes[cb + 4u] = fstate[FS + 14u];
          // Arguments may contain operators, but must not consume operators
          // that were already on the stack before the call started.
          cframes[cb + 5u] = fstate[FS + 11u];
          fstate[FS + 12u] = ct + 1u;
          i += 2u;
          if (i < r && is_rparen(i)) {
            if (want != 0u) { return fail(2u, tok_start[cframes[cb + 0u]], tok_end[cframes[cb + 0u]]); }
            fstate[FS + 12u] = ct;
            i += 1u;
            // zero-argument call: no argument value to pop
            if (!push_node(dsig[g * 8u + 2u], 3u, g, 0u, 0u)) { return false; }
            expect_operand = false;
          } else {
            if (!expr_start(i)) { return fail(1u, tstart(i), tstart(i)); }
            expect_operand = true;
          }
        } else {
          let li = find_local(i);
          if (li == SENT) { return fail(3u, tok_start[i], tok_end[i]); }
          if (!push_node(local_ty(li), 0u, li, 0u, 0u)) { return false; }
          expect_operand = false;
          i += 1u;
        }
      } else if (k == 3u && is_lparen(i)) {
        if (!push_ef(0xffffffffu)) { return false; }
        expect_operand = true;
        i += 1u;
      } else {
        return fail(1u, tok_start[i], tok_end[i]);
      }
    } else {
      let ni = after_operand(i);
      if (ni == 0xffffffffu) { break; }
      if (ni == 0xfffffffeu) { return false; }
      i = ni;
    }
    // Close completed call arguments at this position.
    var closing = !expect_operand && fstate[FS + 12u] > 0u;
    while (closing) {
      let ct = fstate[FS + 12u];
      let cb = cf_base() + (ct - 1u) * 6u;
      let fr_name = cframes[cb + 0u];
      let fr_g = cframes[cb + 1u];
      let fr_want = cframes[cb + 2u];
      let fr_argc = cframes[cb + 3u];
      let fr_base = cframes[cb + 4u];
      let fr_ef = cframes[cb + 5u];
      var has_inner_group = false;
      for (var q = fstate[FS + 11u]; q > fr_ef; q -= 1u) {
        if (is_group_entry(ef[ef_base_arr() + q - 1u])) { has_inner_group = true; break; }
      }
      if (has_inner_group) {
        closing = false;
      } else if (i < r && is_rparen(i)) {
        loop {
          if (fstate[FS + 11u] <= fr_ef) { break; }
          if (!reduce_top()) { return false; }
        }
        if (fr_argc + 1u != fr_want) {
          return fail(2u, tstart(fr_name), tend(fr_name));
        }
        if (!expand_arg(fr_g, fr_argc, fr_name)) { return false; }
        var phys = 0u;
        if ((fr_g & 0x80000000u) != 0u) {
          phys = fr_want;
        } else {
          for (var ak = 0u; ak < fr_want; ak += 1u) {
            if (logical_type(fr_g, ak) == TY_ARRAY) { phys += 2u; } else { phys += 1u; }
          }
        }
        if (fstate[FS + 14u] != fr_base + phys) {
          return fail(2u, tstart(fr_name), tend(fr_name));
        }
        fstate[FS + 12u] = ct - 1u;
        i += 1u;
        // Keep the last physical argument value on top for finish_call (which
        // pops it and pushes the call result at fr_base); earlier values are discarded.
        val[val_base() + fr_base] = val[val_base() + fr_base + phys - 1u];
        fstate[FS + 14u] = fr_base + 1u;
        if (!finish_call(fr_g, tstart(fr_name), tend(fr_name))) { return false; }
        expect_operand = false;
        closing = fstate[FS + 12u] > 0u;
      } else if (i < r && is_comma(i)) {
        loop {
          if (fstate[FS + 11u] <= fr_ef) { break; }
          if (!reduce_top()) { return false; }
        }
        if (fr_argc + 1u >= fr_want) {
          return fail(2u, tstart(fr_name), tend(fr_name));
        }
        if (!expand_arg(fr_g, fr_argc, fr_name)) { return false; }
        cframes[cb + 3u] = fr_argc + 1u;
        let ni = i + 1u;
        if (!expr_start(ni)) { return fail(1u, tstart(ni), tstart(ni)); }
        i = ni;
        expect_operand = true;
        closing = false;
      } else {
        closing = false;
      }
    }
  }
  if (fstate[FS + 12u] != 0u) { return fail(1u, tstart(xstart), tstart(xstart)); }
  while (fstate[FS + 11u] > 0u) {
    if (is_group_entry(ef_top())) {
      return fail(1u, tstart(xstart), tstart(xstart));
    }
    if (!reduce_top()) { return false; }
  }
  if (fstate[FS + 14u] != 1u) { return fail(1u, tstart(i), tstart(i)); }
  let nn = fstate[FS + 13u];
  for (var k2 = 0u; k2 < nn; k2 += 1u) {
    let nb = node_base() + k2 * 5u;
    let nkind = nodes[nb + 1u];
    let nv = nodes[nb + 2u];
    if (nkind == 2u) {
      emit(nodes[nb + 3u], 0u);
    } else if (nkind == 1u) {
      emit(0x41u, nv);
    } else if (nkind == 0u) {
      emit(0x20u, nv);
    } else if (nkind == 3u) {
      emit(0x10u, nv);
    } else if (nkind == 4u) {
      emit(0x20u, nv);
    } else if (nkind == 5u) {
      // s[i]: the base pointer was emitted just before the index expression;
      // the index value is on top of the Wasm stack.  Store it in the hidden
      // temp (nv), bounds-check it once against the logical length, trap with
      // unreachable when i >= len, then load the i32 word at base + i*4.
      let hidx = nv;
      let base = nodes[nb + 4u];
      emit(0x21u, hidx);
      emit(0x20u, hidx);
      emit(0x20u, arr_len(base));
      emit(0x4fu, 0u);
      emit(0x04u, 0x40u);
      emit(0x00u, 0u);
      emit(0x0bu, 0u);
      emit(0x20u, hidx);
      emit(0x41u, 2u);
      emit(0x74u, 0u);
      emit(0x6au, 0u);
      emit(0x28u, 0u);
    } else if (nkind == 6u) {
      if (nv == 1u) {
        emit(0x2du, 0u);
      } else if (nv == 2u) {
        emit(0x28u, 0u);
      } else if (nv == 3u) {
        emit(0x3au, 0u);
        emit(0x41u, 0u);
      } else if (nv == 4u) {
        emit(0x36u, 0u);
        emit(0x41u, 0u);
      } else if (nv == 5u) {
        emit(0x40u, 0u);
      }
    }
  }
  ebase[EB + TY] = nodes[node_base() + (nn - 1u) * 5u + 0u];
  set_fpos(i);
  return true;
}

// ---- statement step (kind 1) ------------------------------------------------
fn stmt_end(i: u32) -> bool {
  let r = fre();
  // the body's closing '}' is token be == re - 1 and ends the last statement
  return i >= r || is_rbrace(i) || is_stmt_start(i)
    || (i < r && tok_kind[i] == 1u && i + 1u < r && is_assign(i + 1u));
}
// Close the innermost frame and restore the scope depth saved at its entry.
// Closing a scope never removes physical slots: later lookups no longer see
// the bindings (their depth > current depth) while emitted local indices stay
// below the final local_count.
// Retire every named binding that belongs to scope id `sd`.  Sequential
// sibling scopes may reuse the same depth number, so closed bindings must be
// marked inactive explicitly; scope 0xffffffff never matches find_local or
// current_has.
fn deactivate_scope(sd: u32) {
  let n = fstate[FS + 8u];
  for (var k = 0u; k < n; k += 1u) {
    if (local_scope(k) == sd) { locals[local_base() + k * 5u + 4u] = 0xffffffffu; }
  }
}
fn close_frame() {
  let d = fstate[FS + 10u];
  let fb = frame_at(d - 1u);
  deactivate_scope(fstate[FS + 9u]);
  fstate[FS + 10u] = d - 1u;
  fstate[FS + 9u] = frames[fb + 3u];
}
// Finish a `for` loop: close the body frame (restoring the loop's enclosing
// scope), emit the increment and loop/block ends.
fn finish_for() {
  let d = fstate[FS + 10u];
  let fb = frame_at(d - 1u);
  let iv = frames[fb + 4u];
  let loop_saved = frames[fb + 3u];
  close_frame();
  // The induction variable lives in its own scope (one level deeper than the
  // enclosing block); retire it and restore the depth before it was added.
  deactivate_scope(loop_saved);
  fstate[FS + 9u] = loop_saved - 1u;
  emit(0x20u, iv);
  emit(0x41u, 1u);
  emit(0x6au, 0u);
  emit(0x21u, iv);
  emit(0x0cu, 0u);
  emit(0x0bu, 0u);
  emit(0x0bu, 0u);
}
fn enter_block_frame(kind: u32, base: u32, ph: u32, save: bool) -> bool {
  let sd = fstate[FS + 9u];
  if (!push_frame(kind, base)) { return false; }
  let d = fstate[FS + 10u];
  frames[frame_at(d - 1u) + 1u] = ph;
  frames[frame_at(d - 1u) + 3u] = sd;
  fstate[FS + 9u] = sd + 1u;
  return true;
}
// Validate the just-parsed logical argument against the callee signature.
// An array argument (identifier bound to [u32]) is expanded to its physical
// pair: the base pointer node is already on the stack; append the hidden
// length slot node so the call receives (base, length).
fn expand_arg(g: u32, argc: u32, name_tok: u32) -> bool {
  let vt = fstate[FS + 14u];
  if (vt < 1u) { return fail(1u, tstart(name_tok), tend(name_tok)); }
  let is_prim = (g & 0x80000000u) != 0u;
  let want = select(logical_type(g, argc), TY_U32, is_prim);
  let an = val[val_base() + vt - 1u];
  let nb = node_base() + an * 5u;
  let nty = nodes[nb + 0u];
  if (want == TY_ARRAY) {
    if (nty != TY_ARRAY || nodes[nb + 1u] != 0u) {
      return fail(2u, tstart(name_tok), tend(name_tok));
    }
    let bslot = nodes[nb + 2u];
    if (!push_node(TY_U32, 4u, arr_len(bslot), 0u, 0u)) { return false; }
    return true;
  }
  if (nty != want) { return fail(2u, tstart(name_tok), tend(name_tok)); }
  return true;
}
fn logical_type(g: u32, k: u32) -> u32 {
  if (k < 16u) { return (dsig[g * 8u + 1u] >> (k * 2u)) & 3u; }
  return (dsig[g * 8u + 3u] >> ((k - 16u) * 2u)) & 3u;
}
fn finish_call(g: u32, s: u32, e: u32) -> bool {
  let vt = fstate[FS + 14u];
  if (vt < 1u) { return fail(1u, s, e); }
  fstate[FS + 14u] = vt - 1u;
  if ((g & 0x80000000u) != 0u) {
    return push_node(TY_U32, 6u, g & 0x7fffffffu, 0u, 0u);
  }
  return push_node(dsig[g * 8u + 2u], 3u, g, 0u, 0u);
}

// Advance the explicit frame machine by ONE event (a complete statement, a
// block close, or an `else`), parsing at most one expression.
fn stmt_step() -> bool {
  let r = fre();
  let raw_pending = fstate[FS + 16u];
  if (raw_pending >= 16u) { return false; }
  if (raw_pending != 0u) {
    // pending 1..7 = waiting for the expression kernel
    return true;
  }
  return stmt_ready(r);
}

// Consume a completed expression (pending 16..23 = RESUME_STMT).
fn resume_stmt() -> bool {
  let r = fre();
  let raw_pending = fstate[FS + 16u];
  if (raw_pending < 16u) { return true; }
  let pending = raw_pending - 16u;
  if (pending >= 1u && pending <= 7u) {
    let ty = ebase[EB + TY];
    let pos = fpos();
    let itok = fstate[FS + 17u];
    let name_tok = fstate[FS + 23u];
    let li = fstate[FS + 19u];
    let ivar = fstate[FS + 18u];
    let ftok = fstate[FS + 20u];
    if (pending == 1u) {
      // let NAME: TYPE = expr
      let want_ty = fstate[FS + 22u];
      if (ty != want_ty) { return fail(2u, tstart(itok), tend(itok)); }
      let idx = add_local(name_tok, want_ty, 0u, 0u);
      if (idx == SENT) { return fail(7u, tstart(itok), tstart(itok)); }
      emit(0x21u, idx);
      if (!stmt_end(pos)) { return fail(1u, tstart(pos), tstart(pos)); }
    } else if (pending == 2u) {
      // return expr: must match the function's return type
      if (ty != dsig[fid * 8u + 2u]) { return fail(2u, tstart(itok), tend(itok)); }
      emit(0x0fu, 0u);
      fstate[FS + 5u] = 1u;
      let d = fstate[FS + 10u];
      let tf = frame_at(d - 1u);
      if (frames[tf + 0u] == 2u) {
        if (frames[tf + 1u] == 2u) { frames[tf + 7u] = 1u; }
        else { frames[tf + 6u] = 1u; }
      } else if (frames[tf + 0u] == 1u) {
        frames[tf + 1u] = 1u;
      } else {
        // return inside a for body: the body falls through at its end
        frames[tf + 6u] = 1u;
      }
      let se = stmt_end(pos);
      if (!se) {
        return fail(1u, tstart(pos), tstart(pos));
      }
    } else if (pending == 3u) {
      // if expr { : bool condition
      if (ty != TY_BOOL) { return fail(2u, tstart(itok), tend(itok)); }
      if (pos >= r || !is_lbrace(pos)) { return fail(1u, tstart(pos), tstart(pos)); }
      emit(0x04u, 0x40u);
      if (!enter_block_frame(2u, pos, 1u, true)) { return false; }
      set_fpos(pos + 1u);
    } else if (pending == 4u) {
      // for NAME in expr .. : the lower bound is evaluated in the enclosing
      // environment (the loop variable is not visible yet).
      if (ty != TY_U32) { return fail(2u, tstart(ftok), tend(ftok)); }
      emit(0x21u, li);
      if (pos >= r || !is_dotdot(pos)) { return fail(1u, tstart(pos), tstart(pos)); }
      set_fpos(pos + 1u);
      if (!expr_start(pos + 1u)) { return fail(1u, tstart(pos + 1u), tstart(pos + 1u)); }
      fstate[FS + 16u] = 5u;
      return true;
    } else if (pending == 5u) {
      // for NAME in lower .. upper { : the upper bound is also evaluated in
      // the enclosing environment, then stored in a hidden temp, then the
      // loop variable becomes visible for the loop body.
      if (ty != TY_U32) { return fail(2u, tstart(ftok), tend(ftok)); }
      if (pos >= r || !is_lbrace(pos)) { return fail(1u, tstart(pos), tstart(pos)); }
      // Reuse the induction local allocated at `for` entry; the lower bound
      // was stored into it by pending 4.  Do not allocate a second, unset local.
      let iidx = li;
      // Activate the loop variable now that both bounds have been evaluated.
      locals[local_base() + li * 5u + 1u] = 0u;
      let tidx = alloc_temp();
      if (tidx == SENT) { return fail(7u, tstart(ftok), tstart(ftok)); }
      emit(0x21u, tidx);
      emit(0x02u, 0x40u);
      emit(0x03u, 0x40u);
      emit(0x20u, iidx);
      emit(0x20u, tidx);
      emit(0x4fu, 0u);
      emit(0x0du, 1u);
      if (!enter_block_frame(3u, pos, 1u, true)) { return false; }
      let d = fstate[FS + 10u];
      let fb = frame_at(d - 1u);
      frames[fb + 4u] = iidx;
      frames[fb + 5u] = tidx;
      frames[fb + 7u] = 3u;
      set_fpos(pos + 1u);
    } else if (pending == 6u) {
      // assignment NAME = expr
      if (ty != local_ty(li)) { return fail(2u, tstart(name_tok), tend(name_tok)); }
      emit(0x21u, li);
      if (!stmt_end(pos)) { return fail(1u, tstart(pos), tstart(pos)); }
    } else {
      // else if expr { : nested if inside the else arm
      if (ty != TY_BOOL) { return fail(2u, tstart(itok), tend(itok)); }
      if (pos >= r || !is_lbrace(pos)) { return fail(1u, tstart(pos), tstart(pos)); }
      emit(0x04u, 0x40u);
      let outer = frame_at(fstate[FS + 10u] - 1u);
      if (!enter_block_frame(2u, pos, 1u, true)) { return false; }
      let d = fstate[FS + 10u];
      frames[frame_at(d - 1u) + 8u] = 1u;
      // else-if chain: the nested if is the else arm of the outer if
      frames[outer + 4u] = 1u;
      set_fpos(pos + 1u);
    }
    fstate[FS + 16u] = 0u;
    return true;
  }
  return true;
}

fn stmt_ready(r: u32) -> bool {
  let pos = fpos();
  if (pos >= r) { return fail(1u, tstart(pos), tstart(pos)); }
  if (is_rbrace(pos)) {
    let d = fstate[FS + 10u];
    let fb = frame_at(d - 1u);
    let kind = frames[fb + 0u];
    if (kind == 3u) {
      finish_for();
      set_fpos(pos + 1u);
      return true;
    }
    if (kind == 2u) {
      let ph = frames[fb + 1u];
      if (ph == 1u) {
        if (pos + 1u < r && kw(pos + 1u, 4u)) {
          // retire the then-arm bindings before parsing the else arm
          deactivate_scope(frames[fb + 3u] + 1u);
          fstate[FS + 9u] = frames[fb + 3u];
          set_fpos(pos + 1u);
          return true;
        }
        frames[fb + 1u] = 2u;
        close_frame();
        set_fpos(pos + 1u);
        // an `if` without `else` never definitely returns: no propagation
        emit(0x0bu, 0u);
        return true;
      }
      if (ph == 2u) {
        let ret = frames[fb + 6u] == 1u && frames[fb + 7u] == 1u;
        emit(0x0bu, 0u);
        close_frame();
        set_fpos(pos + 1u);
        if (d >= 2u) {
          let pb = frame_at(d - 2u);
          if (frames[pb + 0u] == 2u) {
            if (frames[pb + 1u] == 2u) { frames[pb + 7u] = select(0u, 1u, ret); }
            else if (frames[pb + 1u] == 1u) { frames[pb + 6u] = select(0u, 1u, ret); }
          } else if (frames[pb + 0u] == 1u) {
            if (ret) { frames[pb + 1u] = 1u; }
          }
        }
        return true;
      }
      return fail(1u, tstart(pos), tstart(pos));
    }
    if (kind == 1u) {
      let ret = frames[fb + 1u] == 1u;
      let is_loop_body = frames[fb + 4u] == 3u;
      close_frame();
      if (is_loop_body) {
        finish_for();
        set_fpos(pos + 1u);
        return true;
      }
      set_fpos(pos + 1u);
      if (d >= 2u) {
        let pb = frame_at(d - 2u);
        if (frames[pb + 0u] == 2u) {
          if (frames[pb + 1u] == 1u) { frames[pb + 6u] = select(0u, 1u, ret); }
          else if (frames[pb + 1u] == 2u) { frames[pb + 7u] = select(0u, 1u, ret); }
        }
      }
      return true;
    }
    return fail(1u, tstart(pos), tstart(pos));
  }
  if (kw(pos, 4u)) {
    let d = fstate[FS + 10u];
    let fb = frame_at(d - 1u);
    let fph = frames[fb + 1u];
    if (frames[fb + 0u] != 2u || fph != 1u) { return fail(1u, tstart(pos), tstart(pos)); }
    emit(0x05u, 0u);
    let after = pos + 1u;
    if (after < r && is_lbrace(after)) {
      frames[fb + 1u] = 2u;
      frames[fb + 8u] = 1u;
      // The else arm is a sibling scope of the then arm.  Use a distinct
      // depth so then-arm bindings cannot be seen or collide here.
      fstate[FS + 9u] = frames[fb + 3u] + 2u;
      set_fpos(after + 1u);
      return true;
    }
    if (after < r && kw(after, 3u)) {
      // else if: nested if frame inside the else arm
      frames[fb + 1u] = 3u;
      frames[fb + 8u] = 1u;
      set_fpos(after + 1u);
      if (!expr_start(after + 1u)) { return fail(1u, tstart(after + 1u), tstart(after + 1u)); }
      fstate[FS + 17u] = after;
      fstate[FS + 16u] = 7u;
      return true;
    }
    return fail(1u, tstart(after), tstart(after));
  }
  let d = fstate[FS + 10u];
  let fb = frame_at(d - 1u);
  let cur_kind = frames[fb + 0u];
  if (cur_kind == 1u && frames[fb + 1u] == 1u) { return fail(6u, tstart(pos), tstart(pos)); }
  // unreachable statements inside if/else arms: a return already made the
  // current arm definitely return.
  if (cur_kind == 2u) {
    if (frames[fb + 1u] == 1u && frames[fb + 6u] == 1u) { return fail(6u, tstart(pos), tstart(pos)); }
    if (frames[fb + 1u] == 2u && frames[fb + 6u] == 1u && frames[fb + 7u] == 1u) {
      return fail(6u, tstart(pos), tstart(pos));
    }
  }
  if (kw(pos, 2u)) {
    let itok = pos;
    if (!(pos + 1u < r && is_ident(pos + 1u))) { return fail(1u, tstart(pos + 1u), tstart(pos + 1u)); }
    let name_tok = pos + 1u;
    if (current_has(name_tok)) { return fail(5u, tok_start[name_tok], tok_end[name_tok]); }
    if (pos + 2u >= r || !is_colon(pos + 2u)) { return fail(1u, tstart(pos + 2u), tstart(pos + 2u)); }
    if (pos + 3u >= r || !(kw(pos + 3u, 8u) || kw(pos + 3u, 9u))) {
      return fail(1u, tstart(pos + 3u), tstart(pos + 3u));
    }
    let lty = select(TY_U32, TY_BOOL, kw(pos + 3u, 9u));
    if (pos + 4u >= r || !is_assign(pos + 4u)) { return fail(1u, tstart(pos + 4u), tstart(pos + 4u)); }
    set_fpos(pos + 5u);
    if (!expr_start(pos + 5u)) { return fail(1u, tstart(pos + 5u), tstart(pos + 5u)); }
    fstate[FS + 17u] = itok; fstate[FS + 23u] = name_tok; fstate[FS + 22u] = lty; fstate[FS + 16u] = 1u;
    return true;
  }
  if (kw(pos, 7u)) {
    set_fpos(pos + 1u);
    if (!expr_start(pos + 1u)) { return fail(1u, tstart(pos + 1u), tstart(pos + 1u)); }
    fstate[FS + 17u] = pos; fstate[FS + 16u] = 2u;
    return true;
  }
  if (kw(pos, 3u)) {
    set_fpos(pos + 1u);
    if (!expr_start(pos + 1u)) { return fail(1u, tstart(pos + 1u), tstart(pos + 1u)); }
    fstate[FS + 17u] = pos; fstate[FS + 16u] = 3u;
    return true;
  }
  if (kw(pos, 5u)) {
    if (!(pos + 1u < r && is_ident(pos + 1u))) { return fail(1u, tstart(pos + 1u), tstart(pos + 1u)); }
    let ivar = pos + 1u;
    if (pos + 2u >= r || !kw(pos + 2u, 6u)) { return fail(1u, tstart(pos + 2u), tstart(pos + 2u)); }
    // The induction variable lives in its own scope and may shadow an outer
    // binding.  It starts hidden so the lower/upper bounds are evaluated in
    // the enclosing environment; pending 5 activates it before the body.
    fstate[FS + 9u] += 1u;
    let li = add_local(ivar, TY_U32, 0u, 1u);
    if (li == SENT) { return fail(1u, tstart(pos), tstart(pos)); }
    set_fpos(pos + 3u);
    if (!expr_start(pos + 3u)) { return fail(1u, tstart(pos + 3u), tstart(pos + 3u)); }
    fstate[FS + 20u] = pos; fstate[FS + 18u] = ivar; fstate[FS + 19u] = li; fstate[FS + 16u] = 4u;
    return true;
  }
  if (tok_kind[pos] == 1u && !is_reserved(pos)) {
    let name_tok = pos;
    let li = find_local(name_tok);
    if (li == SENT) { return fail(3u, tok_start[name_tok], tok_end[name_tok]); }
    if (pos + 1u >= r || !is_assign(pos + 1u)) { return fail(1u, tstart(pos + 1u), tstart(pos + 1u)); }
    if (local_ro(li) != 0u) { return fail(6u, tok_start[name_tok], tok_end[name_tok]); }
    set_fpos(pos + 2u);
    if (!expr_start(pos + 2u)) { return fail(1u, tstart(pos + 2u), tstart(pos + 2u)); }
    fstate[FS + 23u] = name_tok; fstate[FS + 19u] = li; fstate[FS + 16u] = 6u;
    return true;
  }
  if (kw(pos, 12u) || kw(pos, 13u) || kw(pos, 14u) || kw(pos, 15u) || kw(pos, 16u) || kw(pos, 17u) || kw(pos, 18u) || kw(pos, 19u)) {
    return fail(7u, tok_start[pos], tok_end[pos]);
  }
  return fail(1u, tok_start[pos], tok_end[pos]);
}

// ---- main: dispatch by kernel kind (0 init, 1 stmt, 2 expr) ------------------
@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let f = gid.x;
  F = gmeta[1];
  if (f >= F) { return; }
  if (fact[f] == 0u && gmeta[3] != 3u) { return; }
  fid = f;
  T = gmeta[0];
  L = gmeta[2];
  let kind2 = gmeta[3];
  let d = f * 8u;
  let r = f * 16u;
  FS = f * 24u;
  EB = f * 12u;
  if (kind2 == 0u) {
    res[r + 0u] = decl[d + 0u];
    res[r + 1u] = decl[d + 3u];
    res[r + 2u] = 0u;
    res[r + 3u] = 0u;
    res[r + 4u] = ebase[EB + 6u];
    res[r + 5u] = ebase[EB + 4u];
    res[r + 6u] = 0u;
    res[r + 7u] = 0u;
    res[r + 13u] = 0u;
    res[r + 14u] = 0u;
    res[r + 15u] = 0u;
    for (var q = 0u; q < 24u; q += 1u) { fstate[FS + q] = 0u; }
    ebase[EB + 0u] = 0u; ebase[EB + 1u] = 0u; ebase[EB + 2u] = 0u;
    ebase[EB + 3u] = 0u; ebase[EB + 8u] = 0u;
    if (decl[d + 4u] != 0u) {
      res[r + 6u] = 1u;
      res[r + 13u] = decl[d + 4u];
      res[r + 14u] = decl[d + 5u];
      res[r + 15u] = decl[d + 6u];
      return;
    }
    let bs = body_bounds[f * 2u];
    let be = body_bounds[f * 2u + 1u];
    fstate[FS + 0u] = bs + 1u;
    fstate[FS + 1u] = be + 1u;
    fstate[FS + 2u] = dsig[f * 8u + 2u];   // function return type (1 bool, 2 u32)
    // Logical parameters are stored in params[]; dsig[1] packs each logical
    // parameter's type in two bits (1 bool, 2 u32, 3 [u32]).
    let pc = decl[d + 7u];
    var ok = true;
    for (var k = 0u; k < pc; k += 1u) {
      let pt = params[f * 32u + k];
      if (pt >= T) { ok = fail(1u, tstart(fstate[FS + 0u]), tstart(fstate[FS + 0u])); break; }
      for (var j = 0u; j < k; j += 1u) {
        if (same_name(pt, params[f * 32u + j])) { ok = fail(5u, tok_start[pt], tok_end[pt]); break; }
      }
      if (!ok) { break; }
      let pty = logical_type(f, k);
      if (pty == 3u) {
        let b = add_local(pt, TY_ARRAY, 1u, 0u);
        // The length slot is hidden: name lookup must resolve `s` to the
        // array base binding, while `len(s)` uses arr_len(base) = base + 2.
        let l = add_local(pt, TY_U32, 1u, 1u);
        if (b == SENT || l == SENT) { ok = fail(1u, tok_start[pt], tok_end[pt]); break; }
      } else {
        if (add_local(pt, pty, 1u, 0u) == SENT) { ok = fail(7u, tok_start[pt], tok_end[pt]); break; }
      }
    }
    if (ok) { ok = push_frame(1u, bs); }
    if (!ok) {
      res[r + 6u] = 1u;
      res[r + 13u] = ebase[EB + 0u];
      res[r + 14u] = ebase[EB + 1u];
      res[r + 15u] = ebase[EB + 2u];
    }
    return;
  }
  if (kind2 == 1u) {
    if (res[r + 6u] != 0u || fstate[FS + 21u] != 0u) { return; }
    var ok = true;
    if (fstate[FS + 16u] >= 16u) { ok = resume_stmt(); }
    else { ok = stmt_step(); }
    let be = body_bounds[f * 2u + 1u];
    if (ok && fstate[FS + 10u] == 0u && fstate[FS + 0u] == be + 1u) {
      // the root block closed: all paths must return and the body ends with
      // the trailing unreachable,end pair.
      let ret = frames[frame_at(0u) + 1u] == 1u;
      if (!ret) {
        ok = fail(6u, tok_start[be], tok_start[be]);
      } else {
        emit(0x00u, 0u);
        emit(0x0bu, 0u);
        res[r + 2u] = fstate[FS + 8u];
        res[r + 3u] = fstate[FS + 7u];
        res[r + 7u] = fstate[FS + 5u];
        fstate[FS + 21u] = 1u;
        fstate[FS + 16u] = 0u;
      }
    }
    if (!ok || !fok()) {
      res[r + 6u] = 1u;
      res[r + 13u] = ebase[EB + 0u];
      res[r + 14u] = ebase[EB + 1u];
      res[r + 15u] = ebase[EB + 2u];
    }
    return;
  }
  if (kind2 == 2u) {
    if (res[r + 6u] != 0u || fstate[FS + 21u] != 0u) { return; }
    let st = fstate[FS + 16u];
    if (st == 0u || st >= 16u) { return; }
    let ok = parse_expr();
    if (!ok || !fok()) {
      res[r + 6u] = 1u;
      res[r + 13u] = ebase[EB + 0u];
      res[r + 14u] = ebase[EB + 1u];
      res[r + 15u] = ebase[EB + 2u];
    } else {
      // expression produced: hand control back to the statement kernel.
      fstate[FS + 16u] = st + 16u;
    }
    return;
  }
  // kind 3 = idle: fact[] is zero for every function
  if (kind2 == 3u) { return; }
}
"""

# --------------------------------------------------------------------------- fix-up kernel
# Patches call-graph edges the body parser could not reach (a call inside a
# function that already has a diagnostic) so the recursion closure is complete
# even when a function fails to parse.
# --------------------------------------------------------------------------- duplicate declaration kernel
_WGSL_DUP = _WGSL_COMMON + r"""
@group(0) @binding(7) var<storage, read_write> decl: array<u32>; // MAX_FUNCTIONS x 8

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let f = gid.x;
  let F = gmeta[1];
  if (f >= F) { return; }
  T = gmeta[0];
  L = gmeta[2];
  let d = f * 8u;
  if (decl[d + 4u] != 0u) { return; }
  let nt = decl[d + 0u];
  if (nt >= T) { return; }
  for (var g = 0u; g < f; g += 1u) {
    let gd = g * 8u;
    if (decl[gd + 4u] == 0u && decl[gd + 0u] < T && same_name(decl[gd + 0u], nt)) {
      decl[d + 4u] = 5u;
      decl[d + 5u] = tok_start[nt];
      decl[d + 6u] = tok_end[nt];
      break;
    }
  }
}
"""

_WGSL_FIXUP = r"""
const MAX_FUNCTIONS: u32 = 2048u;
@group(0) @binding(0) var<storage, read> calls: array<u32>;        // F x 32 x 3
@group(0) @binding(1) var<storage, read_write> edges: array<u32>;  // MAX_FUNCTIONS x MAX_FUNCTIONS
@group(0) @binding(2) var<storage, read> gmeta: array<u32>;
@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let w = gid.x;
  let total = gmeta[5];
  if (w >= total) { return; }
  let tok = calls[w * 3u + 0u];
  if (tok == 0u) { return; }
  let src_f = calls[w * 3u + 1u];
  let dst_f = calls[w * 3u + 2u];
  if (dst_f == 0xffffffffu) { return; }
  edges[src_f * MAX_FUNCTIONS + dst_f] = 1u;
}
"""

# Closure buffers: init writes a and b; each 12-step pass does 12 swaps.
# After two passes (24 swaps) the final rows are in clo_b.
_CLO_LAST_IS_B = True

# --------------------------------------------------------------------------- host
_GPU_COMPUTED = [
    "GPU tokenizer incl. // line-comment skipping (wgsl.tokenize_shader), token scatter and function placement (Engine.analyze_detailed phase 1)",
    "GPU declaration table: header syntax, name token ranges, parameter names and counts (program_ir declaration kernel)",
    "GPU call graph: call scan, name resolution against the whole declaration table, undefined callee / arity diagnostics, direct-call table, bitset transitive closure for direct/mutual/indirect recursion (program_ir graph + closure kernels)",
    "GPU per-function frontend: statement and expression parsing, calls as primary expressions (arguments left-to-right), type check, local numbering, all-paths return analysis, scope handling, else-if lowering, instruction emission (program_ir frontend kernel)",
]
_CPU_COMPUTED = [
    "WebGPU host duties only: UTF-8 encode, buffer allocation/upload, dispatch encoding, readback, JSON shaping",
]


def _engine_for(rules: dict, *, context: Any = None, require_hardware: bool = False):
    from . import engine as engine_module

    return engine_module.get_engine(rules, context=context, require_hardware=require_hardware)


def get_program_engine(rules: dict, *, context: Any = None, require_hardware: bool = False):
    """Return the shared Engine for ``rules`` (re-exported convenience)."""
    return _engine_for(rules, context=context, require_hardware=require_hardware)


def _null_buf(engine, nbytes: int, label: str):
    """Zero-initialised storage buffer (WGSL storage arrays cannot be empty)."""
    n = max(4, int(nbytes))
    n = (n + 3) & ~3
    return engine._upload(bytes(n), label)


def _diag(code_num: int, start: int, end: int, args: list[str] | None = None) -> dict:
    return {"code": _DIAG_CODES.get(int(code_num), f"E{int(code_num):04d}"),
            "severity": "error", "start": int(start), "end": int(end), "args": list(args) if args else []}


def _sort_diags(diags: list[dict]) -> list[dict]:
    diags.sort(key=lambda d: (d["start"], d["end"], d["code"], d["args"]))
    return diags


def program_ir_engine(
    engine,
    source: str,
    *,
    profile: bool = False,
    trace: list | None = None,
    max_locals_override: int | None = None,
    max_out_override: int | None = None,
    max_calls_override: int | None = None,
) -> dict:
    """GPU program IR frontend on an existing Engine (see ``program_ir``)."""
    t_start = time.perf_counter_ns() if profile else 0
    timings: dict[str, float] = {}
    t_mark = [t_start]

    def mark(name: str) -> None:
        if profile:
            now = time.perf_counter_ns()
            timings[name] = (now - t_mark[0]) / 1e6
            t_mark[0] = now

    raw = source.encode("utf-8") if isinstance(source, str) else bytes(source)
    if not isinstance(source, str):
        source = raw.decode("utf-8")
    L = len(raw)
    adapter = engine.adapter_info
    base: dict[str, Any] = {
        "diagnostics": [], "functions": [], "tokens": [],
        "adapter": adapter, "dispatches": 0,
        "gpu_computed": list(_GPU_COMPUTED), "cpu_computed": list(_CPU_COMPUTED),
        "limits": {"max_functions": MAX_FUNCTIONS, "max_params": MAX_PARAMS,
                   "max_name_bytes": MAX_NAME_BYTES, "max_instructions_per_function": _MAX_INSTRUCTIONS,
                   "initial_instruction_capacity_per_function": INITIAL_INSTR_CAP},
        "function_count_limit": MAX_FUNCTIONS,
        "instruction_capacity": 0,
    }
    if L == 0:
        base["status"] = "empty"
        if profile:
            timings["total"] = (time.perf_counter_ns() - t_start) / 1e6
            base["timings_ms"] = timings
        return base

    # ---- GPU phase 1: tokenizer, scatter, function placement ---------------
    detailed = engine.analyze_detailed(source, include_details=False)
    p1 = detailed.pop("_phase1", None)
    base["tokens"] = detailed["tokens"]
    base["dispatches"] = int(detailed["details"]["dispatches"])
    mark("phase1")
    if p1 is None or p1["T"] == 0:
        base["status"] = "empty"
        if profile:
            timings["total"] = (time.perf_counter_ns() - t_start) / 1e6
            base["timings_ms"] = timings
        return base
    T = int(p1["T"])
    F_gpu = int(p1["F_gpu"])
    starts = list(p1["starts"])
    tok_start_arr = np.asarray(p1["tok_start_arr"], dtype=U32)
    tok_end_arr = np.asarray(p1["tok_end_arr"], dtype=U32)
    src_buf = p1["src"]

    # ---- declaration table on the GPU -------------------------------------
    if F_gpu > MAX_FUNCTIONS:
        base["status"] = "rejected"
        base["diagnostics"] = [_diag(5, starts[MAX_FUNCTIONS], starts[MAX_FUNCTIONS])]
        if profile:
            timings["total"] = (time.perf_counter_ns() - t_start) / 1e6
            base["timings_ms"] = timings
        return base

    if F_gpu == 0:
        # No declaration keyword was found: the whole token stream is parsed
        # as one function region so the missing header is reported.
        F = 1
        f_starts = np.array([0], dtype=U32)
        f_ends = np.array([T], dtype=U32)
    else:
        F = F_gpu
        f_starts = np.array(starts, dtype=U32)
        f_ends = np.array(starts[1:] + [T], dtype=U32)
    f_start_buf = engine._upload(f_starts.tobytes(), "pir_f_start")
    f_end_buf = engine._upload(f_ends.tobytes(), "pir_f_end")
    decl_buf = _null_buf(engine, MAX_FUNCTIONS * _DECL_FIELDS * 4, "pir_decl")
    params_buf = _null_buf(engine, MAX_FUNCTIONS * MAX_PARAMS * 4, "pir_params")
    dsig_buf = _null_buf(engine, MAX_FUNCTIONS * 8 * 4, "pir_dsig")
    ptok_buf = _null_buf(engine, T * 4, "pir_ptok")
    bounds_buf = _null_buf(engine, F * _BOUND_FIELDS * 4, "pir_bounds")
    nw = _ROW_WORDS
    gmeta_buf = engine._upload(np.array([T, F, L, 0, nw, 0, 0, 0], dtype=U32).tobytes(), "pir_meta")
    cm_buf = engine._upload(np.array([0, F, 0, 0, nw, 0, 0, 0], dtype=U32).tobytes(), "pir_cm")
    common = [src_buf, p1["tok_kind"], p1["tok_start"], p1["tok_end"], engine._ops_buf, engine._types_buf, gmeta_buf]

    # Draft 15 M3: GPU per-function capacity estimation -> exclusive prefix sums
    # so storage buffers scale with each function's actual requirement rather
    # than allocating a flat giant region per function.
    cap_counts_buf = _null_buf(engine, F * 4 * 4, "pir_cap_counts")
    enc_cap = engine.device.create_command_encoder(label="program_ir_cap")
    cp_cap = enc_cap.begin_compute_pass(label="program_ir_cap")
    engine._encode(cp_cap, "pir_cap", _WGSL_CAP, ["ro"] * 9 + ["rw"],
                   common + [f_start_buf, f_end_buf, cap_counts_buf], F)
    cp_cap.end()
    engine.device.queue.submit([enc_cap.finish()])
    base["dispatches"] += 1
    cap_counts = np.frombuffer(engine._read(cap_counts_buf, 0, F * 4 * 4), dtype=U32).reshape(F, 4)

    local_caps = [int(cap_counts[f, 0]) for f in range(F)]
    out_caps = [int(cap_counts[f, 1]) for f in range(F)]
    call_caps = [int(cap_counts[f, 2]) for f in range(F)]
    frame_caps = [int(cap_counts[f, 3]) for f in range(F)]
    if max_locals_override is not None:
        local_caps = [max(1, int(max_locals_override)) for _ in range(F)]
    if max_out_override is not None:
        out_caps = [max(1, int(max_out_override)) for _ in range(F)]
    if max_calls_override is not None:
        call_caps = [max(1, int(max_calls_override)) for _ in range(F)]

    local_bases: list[int] = []
    out_bases: list[int] = []
    call_bases: list[int] = []
    frame_bases: list[int] = []
    lb_acc = ob_acc = cb_acc = fb_acc = 0
    for f in range(F):
        local_bases.append(lb_acc)
        lb_acc += local_caps[f]
        out_bases.append(ob_acc)
        ob_acc += out_caps[f]
        call_bases.append(cb_acc)
        cb_acc += call_caps[f]
        frame_bases.append(fb_acc)
        fb_acc += frame_caps[f]
    total_local_cap = max(1, lb_acc)
    cap = max(1, ob_acc)
    total_call_cap = max(1, cb_acc)
    total_frame_cap = max(1, fb_acc)

    # Update gmeta[5] = total_call_cap for _WGSL_FIXUP
    engine.device.queue.write_buffer(
        gmeta_buf, 0, np.array([T, F, L, 0, nw, total_call_cap, 0, 0], dtype=U32).tobytes()
    )
    call_meta_arr = np.zeros((F, 2), dtype=U32)
    for f in range(F):
        call_meta_arr[f, 0] = call_bases[f]
        call_meta_arr[f, 1] = call_caps[f]
    call_meta_buf = engine._upload(call_meta_arr.tobytes(), "pir_call_meta")

    edges_buf = _null_buf(engine, MAX_FUNCTIONS * MAX_FUNCTIONS * 4, "pir_edges")
    calls_buf = _null_buf(engine, total_call_cap * _CALL_FIELDS * 4, "pir_calls")
    gresult_buf = _null_buf(engine, F * 8 * 4, "pir_gresult")
    cyc_buf = _null_buf(engine, F * 4, "pir_cyc")
    clo_a = clo_b = None
    _CLOSURE_FINAL = [None]

    plan_buf = _null_buf(engine, cap * 2 * 4, "pir_plan")
    res_buf = _null_buf(engine, F * _RES_FIELDS * 4, "pir_res")
    fdiags_buf = _null_buf(engine, F * 4 * 4, "pir_fdiags")

    def run_closure(cp, n_steps: int = 12) -> None:
        # fresh ping-pong buffers per closure pass (no aliasing inside a dispatch)
        nonlocal clo_a, clo_b
        clo_a = _null_buf(engine, F * nw * 4, "pir_clo_a")
        clo_b = _null_buf(engine, F * nw * 4, "pir_clo_b")
        engine._encode(cp, "pir_clo_init", _WGSL_CLOSURE_INIT, ["ro", "rw", "rw", "ro"],
                       [edges_buf, clo_a, clo_b, cm_buf], F * nw)
        cur = clo_a
        prev = clo_b
        nxt = _null_buf(engine, F * nw * 4, "pir_clo_c")
        for _ in range(n_steps):
            engine._encode(cp, "pir_clo_step", _WGSL_CLOSURE_STEP, ["ro", "ro", "rw", "ro"],
                           [cur, prev, nxt, cm_buf], F * nw)
            old_prev = prev
            prev = cur
            cur = nxt
            nxt = old_prev
        engine._encode(cp, "pir_clo_finish", _WGSL_CLOSURE_FINISH, ["ro", "rw", "ro"],
                       [cur, cyc_buf, cm_buf], F)
        _CLOSURE_FINAL[0] = cur

    # ---- split frontend state buffers --------------------------------------
    fstate_buf = _null_buf(engine, F * 24 * 4, "pir_fstate")
    locals_buf = _null_buf(engine, total_local_cap * 5 * 4, "pir_locals")
    frames_buf = _null_buf(engine, total_frame_cap * 9 * 4, "pir_frames")
    nodes_buf = _null_buf(engine, F * 256 * 5 * 4, "pir_nodes")
    val_buf = _null_buf(engine, F * 256 * 4, "pir_val")
    ef_buf = _null_buf(engine, F * 128 * 4, "pir_ef")
    cframes_buf = _null_buf(engine, F * 32 * 6 * 4, "pir_cframes")
    ebase_init = np.zeros((F, 12), dtype=U32)
    for f in range(F):
        ebase_init[f, 4] = local_bases[f]
        ebase_init[f, 5] = local_caps[f]
        ebase_init[f, 6] = out_bases[f]
        ebase_init[f, 7] = out_caps[f]
        ebase_init[f, 9] = frame_bases[f]
        ebase_init[f, 10] = frame_caps[f]
    ebase_buf = engine._upload(ebase_init.tobytes(), "pir_ebase")
    base["capacity"] = {
        "total_local_slots": total_local_cap,
        "max_local_cap": max(local_caps) if local_caps else 0,
        "total_instruction_slots": cap,
        "max_instruction_cap": max(out_caps) if out_caps else 0,
        "total_call_slots": total_call_cap,
        "max_call_cap": max(call_caps) if call_caps else 0,
        "locals_bytes": total_local_cap * 5 * 4,
        "plan_bytes": cap * 2 * 4,
        "calls_bytes": total_call_cap * _CALL_FIELDS * 4,
        "total_frame_slots": total_frame_cap,
        "max_frame_cap": max(frame_caps) if frame_caps else 0,
        "frames_bytes": total_frame_cap * 9 * 4,
    }
    active_buf = engine._upload(np.zeros(F, dtype=U32).tobytes(), "pir_active")
    active_now = [active_buf]
    front_acc = ["ro"] * 10 + ["rw"] * 10 + ["ro", "ro", "ro"]
    front_tail = [decl_buf, params_buf, bounds_buf, plan_buf, res_buf,
                  fstate_buf, locals_buf, frames_buf, nodes_buf, val_buf,
                  ef_buf, cframes_buf, ebase_buf, active_buf, ptok_buf, dsig_buf]
    front_bufs = lambda: common + front_tail

    def run_meta(kind: int) -> None:
        gmeta = np.frombuffer(engine._read(gmeta_buf, 0, 32), dtype=U32).copy()
        gmeta[3] = kind
        engine.device.queue.write_buffer(gmeta_buf, 0, gmeta.tobytes())

    def run_front(kind: int, cp) -> None:
        engine._encode(cp, "pir_front", _WGSL_FRONT, front_acc, front_bufs(), F)

    def run_front_kind(kind: int, mask) -> None:
        mbuf = engine._upload(np.asarray(mask, dtype=U32).tobytes(), "pir_active")
        run_meta(kind)
        enc = engine.device.create_command_encoder(label="program_ir_k")
        cp = enc.begin_compute_pass(label="program_ir_k")
        front_tail[-3] = mbuf
        engine._encode(cp, "pir_front", _WGSL_FRONT, front_acc, front_bufs(), F)
        cp.end()
        engine.device.queue.submit([enc.finish()])
        base["dispatches"] += 1
        active_now[0] = mbuf

    # ---- dispatch: declarations, call graph, closure, init, host-driven loop
    enc = engine.device.create_command_encoder(label="program_ir")
    cp = enc.begin_compute_pass(label="program_ir")
    engine._encode(cp, "pir_ptok", _WGSL_PTOK, ["ro"] * 7 + ["rw"], common + [ptok_buf], T)
    engine._encode(cp, "pir_decl", _WGSL_DECL, ["ro"] * 9 + ["rw"] * 4,
                   common + [f_start_buf, f_end_buf, decl_buf, params_buf, bounds_buf, dsig_buf], F)
    call_info_buf = _null_buf(engine, T * 4 * 4, "pir_call_info")
    engine._encode(cp, "pir_dup", _WGSL_DUP, ["ro"] * 7 + ["rw"], common + [decl_buf], F)
    engine._encode(cp, "pir_call_scan", _WGSL_CALL_SCAN, ["ro"] * 10 + ["rw"],
                   common + [f_start_buf, decl_buf, bounds_buf, call_info_buf], T)
    engine._encode(cp, "pir_graph", _WGSL_GRAPH, ["ro"] * 9 + ["rw"] * 3 + ["ro", "ro"],
                   common + [decl_buf, bounds_buf, edges_buf, calls_buf, gresult_buf, call_meta_buf, call_info_buf], F)
    run_closure(cp, 12)
    cp.end()
    engine.device.queue.submit([enc.finish()])
    base["dispatches"] += 1 + 1 + 1 + 1 + 1 + 14

    # frontend kernel kind 0: initialise per-function state (frames, params)
    run_front_kind(0, [1] * F)
    def read_res():
        return np.frombuffer(engine._read(res_buf, 0, F * _RES_FIELDS * 4), dtype=U32).reshape(F, _RES_FIELDS)

    # host-driven statement loop: alternate stmt-step and expr kernels until
    # every function is done or rejected (all decisions are made by the GPU).
    step_limit = 4 * T + 64
    steps = 0
    while True:
        res_now = read_res()
        live = [int(res_now[f, 6]) == _STATE_OK for f in range(F)]
        fs = np.frombuffer(engine._read(fstate_buf, 0, F * 24 * 4), dtype=U32).reshape(F, 24)
        eb = np.frombuffer(engine._read(ebase_buf, 0, F * 12 * 4), dtype=U32).reshape(F, 12)
        # 0 = READY_STMT, 1..7 = NEED_EXPR, 16..23 = RESUME_STMT, done/error in res.
        pending = [live[f] and 0 < int(fs[f, 16]) < 16 for f in range(F)]
        done = [not live[f] or (int(fs[f, 21]) == 1) for f in range(F)]
        if steps > step_limit:
            raise RuntimeError("program_ir: frontend did not converge within the dispatch limit")
        if all(done) or steps > step_limit:
            break
        # per-function dispatch: expressions for NEED_EXPR functions, the
        # statement kernel for READY_STMT / RESUME_STMT, idle for done/error.
        snapshot = [(bool(live[f]), int(fs[f, 16]), int(fs[f, 21])) for f in range(F)]
        progress = False
        for kind in (2, 1):
            mask = []
            for (alive, pend, fin) in snapshot:
                if not alive or fin == 1:
                    mask.append(0)
                elif kind == 2:
                    mask.append(1 if 0 < pend < 16 else 0)
                else:
                    mask.append(1 if (pend == 0 or pend >= 16) else 0)
            if any(mask):
                run_front_kind(kind, mask)
                steps += 1
                progress = True
                if trace is not None:
                    _t = np.frombuffer(engine._read(fstate_buf, 0, F * 24 * 4), dtype=U32).reshape(F, 24)
                    _r = read_res()
                    trace.append({"step": steps, "kind": kind, "mask": list(mask),
                                  "pos": _t[:, 0].tolist(), "depth": _t[:, 10].tolist(),
                                  "pending": _t[:, 16].tolist(), "done": _t[:, 21].tolist(),
                                  "state": _r[:, 6].tolist(), "err_code": _r[:, 13].tolist(),
                                  "err_start": _r[:, 14].tolist()})
        if not progress:
            raise RuntimeError("program_ir: frontend stalled (no runnable function state)")
        if steps > step_limit:
            raise RuntimeError("program_ir: frontend did not converge within the dispatch limit")
    # instruction buffer check / capacity re-dispatch
    res_arr = read_res()
    res_now = read_res()
    fs_now = np.frombuffer(engine._read(fstate_buf, 0, F * 24 * 4), dtype=U32).reshape(F, 24)
    for f in range(F):
        if int(res_now[f, 6]) == _STATE_OK and int(fs_now[f, 21]) != 1:
            raise RuntimeError(f"program_ir: function {f} incomplete after dispatch loop")
    for f in range(F):
        if int(res_arr[f, 3]) > out_caps[f]:
            raise RuntimeError(f"program_ir: function {f} instruction count exceeds allocated region ({res_arr[f, 3]} > {out_caps[f]})")
    counts = [int(res_arr[f, 3]) for f in range(F) if int(res_arr[f, 6]) == _STATE_OK]
    need = sum(counts)
    base["instruction_capacity"] = cap
    mark("dispatch")

    # finalise frontend functions: trailing unreachable,end + missing return
    # diagnostics are computed on the host from the GPU status (below).

    # call-graph fixup over the completed call table, then a second closure pass
    enc = engine.device.create_command_encoder(label="program_ir_fixup")
    cp = enc.begin_compute_pass(label="program_ir_fixup")
    engine._encode(cp, "pir_fixup", _WGSL_FIXUP, ["ro", "rw", "ro"],
                   [calls_buf, edges_buf, gmeta_buf], total_call_cap)
    run_closure(cp, 12)
    cp.end()
    engine.device.queue.submit([enc.finish()])
    base["dispatches"] += 1 + 14

    # ---- readback and JSON shaping -----------------------------------------
    decl_arr = np.frombuffer(engine._read(decl_buf, 0, F * _DECL_FIELDS * 4), dtype=U32).reshape(F, _DECL_FIELDS)
    params_arr = np.frombuffer(engine._read(params_buf, 0, MAX_FUNCTIONS * MAX_PARAMS * 4), dtype=U32).reshape(MAX_FUNCTIONS, MAX_PARAMS)
    calls_arr = np.frombuffer(engine._read(calls_buf, 0, total_call_cap * _CALL_FIELDS * 4), dtype=U32).reshape(total_call_cap, _CALL_FIELDS)
    ebase_arr = np.frombuffer(engine._read(ebase_buf, 0, F * 12 * 4), dtype=U32).reshape(F, 12)
    dsig_arr = np.frombuffer(engine._read(dsig_buf, 0, F * 8 * 4), dtype=U32).reshape(F, 8)
    gres_arr = np.frombuffer(engine._read(gresult_buf, 0, F * 8 * 4), dtype=U32).reshape(F, 8)
    cyc_arr = np.frombuffer(engine._read(cyc_buf, 0, F * 4), dtype=U32)
    # final closure rows (after the second closure pass) for cycle reporting
    clo_rows = np.frombuffer(engine._read(_CLOSURE_FINAL[0], 0, F * nw * 4), dtype=U32).reshape(F, nw)
    plan_arr = np.frombuffer(engine._read(plan_buf, 0, cap * 2 * 4), dtype=U32).reshape(-1, 2)
    diagnostics: list[dict] = []
    # 1. declaration diagnostics (syntax, reserved name, name length)
    for f in range(F):
        row = decl_arr[f]
        if int(row[4]) != 0:
            diagnostics.append(_diag(int(row[4]), int(row[5]), int(row[6])))
    # 2. duplicate function names are detected on the GPU by `_WGSL_DUP`
    #    (same_name on token bytes) and arrive as declaration errors.
    # 3. call-graph diagnostics: undefined callee, arity, recursion
    for f in range(F):
        gcode, gs, ge = int(gres_arr[f, 0]), int(gres_arr[f, 1]), int(gres_arr[f, 2])
        if gcode == 3 or gcode == 2:
            diagnostics.append(_diag(gcode, gs, ge))
        elif gcode == 7:
            diagnostics.append(_diag(gcode, gs, ge, ["calls"]))
        if int(cyc_arr[f]) != 0:
            first_tok = -1
            cbase, ccap = call_bases[f], call_caps[f]
            for k in range(ccap):
                tok = int(calls_arr[cbase + k, 0])
                to = int(calls_arr[cbase + k, 2])
                if tok == 0 or to == 0xFFFFFFFF:
                    continue
                if _closure_reaches(clo_rows, F, nw, to, f) and _closure_reaches(clo_rows, F, nw, f, to):
                    first_tok = tok
                    break
            if first_tok >= 0:
                diagnostics.append(_diag(6, int(tok_start_arr[first_tok]), int(tok_end_arr[first_tok])))
            else:
                diagnostics.append(_diag(6, int(decl_arr[f, 1]), int(decl_arr[f, 2])))
    # 4. frontend diagnostics
    for f in range(F):
        row = res_arr[f]
        if int(row[6]) != _STATE_OK:
            code_num = int(row[13])
            cause_id = int(ebase_arr[f, 8])
            cargs = [_CAP_CAUSES[cause_id]] if (code_num == 7 and cause_id in _CAP_CAUSES) else None
            diagnostics.append(_diag(code_num, int(row[14]), int(row[15]), cargs))

    _sort_diags(diagnostics)
    base["diagnostics"] = diagnostics
    if diagnostics:
        base["status"] = "rejected"
        base["functions"] = []
        mark("readback")
        if profile:
            timings["total"] = (time.perf_counter_ns() - t_start) / 1e6
            base["timings_ms"] = timings
        return base

    functions: list[dict] = []
    for f in range(F):
        row = res_arr[f]
        ns, ne = int(decl_arr[f, 1]), int(decl_arr[f, 2])
        name = raw[ns:ne].decode("utf-8")
        pcount = int(row[1])
        lcount = int(row[2])
        icount = int(row[3])
        ibase = int(row[4])
        poff = int(row[5])
        arrbits = int(dsig_arr[f, 0])
        logty = int(dsig_arr[f, 1])
        retty = int(dsig_arr[f, 2])
        lparam_count = int(decl_arr[f, 7])
        pranges = [[int(tok_start_arr[int(params_arr[f, k])]), int(tok_end_arr[int(params_arr[f, k])])]
                   for k in range(lparam_count)]
        pnames = [raw[s:e].decode("utf-8") for s, e in pranges]
        # logical source types, expanded physical types (array -> base + len)
        logty_full = logty | (int(dsig_arr[f, 3]) << 32)
        ptypes = [_TYPE_NAMES[(logty_full >> (2 * k)) & 3] for k in range(lparam_count)]
        phys_types: list[str] = []
        for k in range(lparam_count):
            if (arrbits >> k) & 1:
                phys_types.extend(["u32", "u32"])
            else:
                phys_types.append(ptypes[k])
        assert len(phys_types) == pcount, (f, phys_types, pcount)
        instrs = [{"op": int(plan_arr[ibase + k, 0]), "imm": int(plan_arr[ibase + k, 1])} for k in range(icount)]
        calls = []
        cbase, ccap = call_bases[f], call_caps[f]
        for k in range(ccap):
            to = int(calls_arr[cbase + k, 2])
            if int(calls_arr[cbase + k, 0]) == 0:
                break
            if to != 0xFFFFFFFF:
                calls.append(to)
        functions.append({
            "name": name, "param_count": pcount, "param_names": pnames,
            "logical_param_count": lparam_count, "param_types": ptypes,
            "physical_param_types": phys_types,
            "return_type": _TYPE_NAMES[retty],
            "local_count": lcount, "instructions": instrs, "instruction_count": icount,
            "calls": calls, "name_range": [ns, ne], "param_ranges": pranges,
            "region": [int(f_starts[f]), int(f_ends[f])],
        })
    base["status"] = "ok"
    base["functions"] = functions
    mark("readback")
    if profile:
        timings["total"] = (time.perf_counter_ns() - t_start) / 1e6
        base["timings_ms"] = timings
    return base


def _closure_reaches(clo_rows, F: int, nw: int, a: int, b: int) -> bool:
    """Read a reachability bit produced by the GPU closure."""
    if a < 0 or a >= F or b < 0 or b >= F:
        return False
    return bool((int(clo_rows[a, b // 32]) >> (b % 32)) & 1)


def program_ir(
    source: str,
    rules: dict,
    *,
    profile: bool = False,
    context: Any = None,
    require_hardware: bool = False,
) -> dict:
    """Compile raw fool source to the Draft 12 typed multi-function plan."""
    eng = _engine_for(rules, context=context, require_hardware=require_hardware)
    return program_ir_engine(eng, source, profile=profile)
