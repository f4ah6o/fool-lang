"""WGSL sources for the fool GPU compiler path.

Every source string in this module is executed as a real WebGPU compute
shader.  The operator table (``ops``) and type table (``types``) are never
baked into the shaders as hand written constants: the host uploads the rule
rows it received from ``rules`` and the shaders look symbols up in them.

Only the grammar keywords and punctuation of the tiny ASCII subset are fixed
here, because they are fixed by the language contract, not by the v1 operator
rules.
"""

WORKGROUP_SIZE = 64

# Struct strides (all members u32, so stride == size).
NODE_FIELDS = 12
NODE_SIZE = NODE_FIELDS * 4
DIAG_FIELDS = 4
DIAG_SIZE = DIAG_FIELDS * 4
IRNODE_FIELDS = 6
IRNODE_SIZE = IRNODE_FIELDS * 4
STATE_FIELDS = 8
FRESULT_FIELDS = 8

SENTINEL = 0xFFFFFFFF

NODE_STRUCT = """
struct Node {
  kind: u32, sem: u32, ty: u32, left: u32, right: u32, val: u32,
  start: u32, end: u32, origin_start: u32, origin_end: u32,
  parent: u32, tok: u32
};
struct Diag { code: u32, severity: u32, start: u32, end: u32 };
struct IrNode { kind: u32, sem: u32, ty: u32, val: u32, start: u32, end: u32 };
"""


def tokenize_shader() -> str:
    return """
@group(0) @binding(0) var<storage, read> src: array<u32>;
@group(0) @binding(1) var<storage, read> ops: array<u32>;
@group(0) @binding(2) var<storage, read_write> scan_a: array<u32>;
@group(0) @binding(3) var<storage, read_write> byte_kind: array<u32>;
@group(0) @binding(4) var<storage, read_write> byte_len: array<u32>;
@group(0) @binding(5) var<storage, read> gmeta: array<u32>;

fn is_alpha(c: u32) -> bool { return (c >= 65u && c <= 90u) || (c >= 97u && c <= 122u); }
fn is_digit(c: u32) -> bool { return c >= 48u && c <= 57u; }
fn is_word_char(c: u32) -> bool { return is_alpha(c) || is_digit(c) || c == 95u; }
fn is_space(c: u32) -> bool { return c == 32u || c == 9u || c == 10u || c == 13u; }
fn is_struct_symbol(c: u32) -> bool {
  return c == 40u || c == 41u || c == 123u || c == 125u || c == 58u || c == 44u;
}

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let i = gid.x;
  if (i >= arrayLength(&src)) { return; }
  let L = gmeta[2];
  if (i >= L) {
    byte_kind[i] = 0u; byte_len[i] = 0u; scan_a[i] = 0u;
    return;
  }
  let c = src[i];
  var own = 0u;
  var kind = 0u;
  var len = 0u;
  if (is_space(c)) {
    // whitespace owns no token
  } else if (is_alpha(c) || c == 95u) {
    // A letter after a *word* (u32x, a1b) is a continuation.  A letter after a
    // *number* (12abc) starts a new word token, as in the CPU lexer.
    var continuation = false;
    if (i > 0u) {
      let p = src[i - 1u];
      if (is_alpha(p) || p == 95u) {
        continuation = true;
      } else if (is_digit(p)) {
        var q = i - 1u;
        while (q > 0u && is_digit(src[q - 1u])) { q -= 1u; }
        if (q > 0u && (is_alpha(src[q - 1u]) || src[q - 1u] == 95u)) { continuation = true; }
      }
    }
    if (!continuation) {
      var j = i;
      while (j < L && is_word_char(src[j])) { j += 1u; }
      own = 1u; kind = 1u; len = j - i;
    }
  } else if (is_digit(c)) {
    var prev_word = false;
    if (i > 0u) { prev_word = is_word_char(src[i - 1u]); }
    if (!prev_word) {
      var d = i;
      while (d < L && is_digit(src[d])) { d += 1u; }
      own = 1u; kind = 2u; len = d - i;
    }
  } else if (c == 45u && i + 1u < L && src[i + 1u] == 62u) {
    own = 1u; kind = 3u; len = 2u;
  } else if (c == 62u && i > 0u && src[i - 1u] == 45u) {
    // The '>' of '->' is a continuation byte: it owns no token.
  } else {
    var sym = is_struct_symbol(c);
    if (!sym) {
      for (var k = 0u; k < arrayLength(&ops); k += 4u) {
        if (ops[k] == c) { sym = true; }
      }
    }
    if (sym) { own = 1u; kind = 3u; len = 1u; }
    else { own = 1u; kind = 4u; len = 1u; }
  }
  byte_kind[i] = kind;
  byte_len[i] = len;
  scan_a[i] = own;
}
"""


def scan_u32_shader(offset: int) -> str:
    return """
@group(0) @binding(0) var<storage, read> inp: array<u32>;
@group(0) @binding(1) var<storage, read_write> outp: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let i = gid.x;
  if (i >= arrayLength(&inp)) { return; }
  var v = inp[i];
  if (i >= %du) { v = v + inp[i - %du]; }
  outp[i] = v;
}
""" % (offset, offset)


def scan_i32_shader(offset: int) -> str:
    return """
@group(0) @binding(0) var<storage, read> inp: array<i32>;
@group(0) @binding(1) var<storage, read_write> outp: array<i32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let i = gid.x;
  if (i >= arrayLength(&inp)) { return; }
  var v = inp[i];
  if (i >= %du) { v = v + inp[i - %du]; }
  outp[i] = v;
}
""" % (offset, offset)


def scatter_tokens_shader() -> str:
    return """
@group(0) @binding(0) var<storage, read> src: array<u32>;
@group(0) @binding(1) var<storage, read> byte_kind: array<u32>;
@group(0) @binding(2) var<storage, read> byte_len: array<u32>;
@group(0) @binding(3) var<storage, read> scan: array<u32>;
@group(0) @binding(4) var<storage, read_write> tok_kind: array<u32>;
@group(0) @binding(5) var<storage, read_write> tok_start: array<u32>;
@group(0) @binding(6) var<storage, read_write> tok_end: array<u32>;
@group(0) @binding(7) var<storage, read_write> depth_a: array<i32>;
@group(0) @binding(8) var<storage, read_write> gmeta: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let i = gid.x;
  if (i >= arrayLength(&byte_kind)) { return; }
  if (i == 0u) { gmeta[0] = scan[arrayLength(&scan) - 1u]; }
  if (byte_kind[i] == 0u) { return; }
  let idx = scan[i] - 1u;
  let k = byte_kind[i];
  tok_kind[idx] = k;
  tok_start[idx] = i;
  tok_end[idx] = i + byte_len[i];
  var d: i32 = 0;
  if (k == 3u && byte_len[i] == 1u) {
    let c = src[i];
    if (c == 40u) { d = 1; } else if (c == 41u) { d = -1; }
  }
  depth_a[idx] = d;
}
"""


def depth_finalize_shader() -> str:
    return """
@group(0) @binding(0) var<storage, read> src: array<u32>;
@group(0) @binding(1) var<storage, read> tok_kind: array<u32>;
@group(0) @binding(2) var<storage, read> tok_start: array<u32>;
@group(0) @binding(3) var<storage, read> tok_end: array<u32>;
@group(0) @binding(4) var<storage, read> depth_scan: array<i32>;
@group(0) @binding(5) var<storage, read_write> depth_out: array<i32>;
@group(0) @binding(6) var<storage, read> gmeta: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let j = gid.x;
  if (j >= gmeta[0]) { return; }
  var d: i32 = 0;
  if (tok_kind[j] == 3u && tok_end[j] - tok_start[j] == 1u) {
    let c = src[tok_start[j]];
    if (c == 40u) { d = 1; } else if (c == 41u) { d = -1; }
  }
  depth_out[j] = depth_scan[j] - d;
}
"""


def mark_fn_shader() -> str:
    return """
@group(0) @binding(0) var<storage, read> src: array<u32>;
@group(0) @binding(1) var<storage, read> tok_kind: array<u32>;
@group(0) @binding(2) var<storage, read> tok_start: array<u32>;
@group(0) @binding(3) var<storage, read> tok_end: array<u32>;
@group(0) @binding(4) var<storage, read_write> fn_a: array<u32>;
@group(0) @binding(5) var<storage, read> gmeta: array<u32>;
@group(0) @binding(6) var<storage, read> brace_scan: array<i32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let j = gid.x;
  if (j >= arrayLength(&fn_a)) { return; }
  var v = 0u;
  // A declaration keyword starts a function only at brace depth zero.
  if (j < gmeta[0] && brace_scan[j] == 0) {
    if (tok_kind[j] == 1u && tok_end[j] - tok_start[j] == 2u) {
      let s = tok_start[j];
      if (src[s] == 102u && src[s + 1u] == 110u) { v = 1u; }
    }
  }
  fn_a[j] = v;
}
"""


def init_brace_shader() -> str:
    return """
@group(0) @binding(0) var<storage, read> src: array<u32>;
@group(0) @binding(1) var<storage, read> tok_kind: array<u32>;
@group(0) @binding(2) var<storage, read> tok_start: array<u32>;
@group(0) @binding(3) var<storage, read> tok_end: array<u32>;
@group(0) @binding(4) var<storage, read_write> brace_a: array<i32>;
@group(0) @binding(5) var<storage, read> gmeta: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let j = gid.x;
  if (j >= arrayLength(&brace_a)) { return; }
  var d: i32 = 0;
  if (j < gmeta[0] && tok_kind[j] == 3u && tok_end[j] - tok_start[j] == 1u) {
    let c = src[tok_start[j]];
    if (c == 123u) { d = 1; } else if (c == 125u) { d = -1; }
  }
  brace_a[j] = d;
}
"""


def scatter_fn_shader() -> str:
    return """
@group(0) @binding(0) var<storage, read> src: array<u32>;
@group(0) @binding(1) var<storage, read> tok_kind: array<u32>;
@group(0) @binding(2) var<storage, read> tok_start: array<u32>;
@group(0) @binding(3) var<storage, read> tok_end: array<u32>;
@group(0) @binding(4) var<storage, read> fn_scan: array<u32>;
@group(0) @binding(5) var<storage, read_write> func_starts: array<u32>;
@group(0) @binding(6) var<storage, read_write> gmeta: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let j = gid.x;
  if (j >= arrayLength(&fn_scan)) { return; }
  let T = gmeta[0];
  if (j == 0u) {
    if (T > 0u) { gmeta[1] = fn_scan[T - 1u]; } else { gmeta[1] = 0u; }
  }
  if (j >= T) { return; }
  if (tok_kind[j] == 1u && tok_end[j] - tok_start[j] == 2u) {
    let s = tok_start[j];
    if (src[s] == 102u && src[s + 1u] == 110u) {
      let idx = fn_scan[j] - 1u;
      func_starts[idx] = j;
    }
  }
}
"""


def _parser_common() -> str:
    """Bindings and helper functions shared by the parser and type checker."""
    return NODE_STRUCT + """
@group(0) @binding(0) var<storage, read> src: array<u32>;
@group(0) @binding(1) var<storage, read> tok_kind: array<u32>;
@group(0) @binding(2) var<storage, read> tok_start: array<u32>;
@group(0) @binding(3) var<storage, read> tok_end: array<u32>;
@group(0) @binding(4) var<storage, read> ops: array<u32>;
@group(0) @binding(5) var<storage, read> types: array<u32>;
@group(0) @binding(6) var<storage, read> f_start: array<u32>;
@group(0) @binding(7) var<storage, read> f_end: array<u32>;
@group(0) @binding(8) var<storage, read_write> nodes: array<Node>;
@group(0) @binding(9) var<storage, read_write> valstack: array<u32>;
@group(0) @binding(10) var<storage, read_write> opstack: array<u32>;
@group(0) @binding(11) var<storage, read_write> state: array<u32>;
@group(0) @binding(12) var<storage, read_write> diags: array<Diag>;
@group(0) @binding(13) var<storage, read_write> f_result: array<u32>;
@group(0) @binding(14) var<storage, read> gmeta: array<u32>;

fn op_info(c: u32) -> vec4<u32> {
  var r = vec4<u32>(0u, 0u, 0u, 0u);
  for (var k = 0u; k < arrayLength(&ops); k += 4u) {
    if (ops[k] == c) { r = vec4<u32>(1u, ops[k + 1u], ops[k + 2u], ops[k + 3u]); }
  }
  return r;
}

fn type_info(sem: u32) -> vec4<u32> {
  var r = vec4<u32>(0u, 0u, 0u, 0u);
  for (var k = 0u; k < arrayLength(&types); k += 4u) {
    if (types[k] == sem) { r = vec4<u32>(1u, types[k + 1u], types[k + 2u], types[k + 3u]); }
  }
  return r;
}

fn emit_diag(fid: u32, code: u32, start: u32, end: u32) {
  let s = fid * 8u;
  let base = f_start[fid];
  let cap = f_end[fid] - base;
  let c = state[s + 3u];
  if (c < cap) {
    diags[base + c] = Diag(code, 1u, start, end);
    state[s + 3u] = c + 1u;
  }
}
"""


PARSER_BODY = """
fn is_reserved(j: u32) -> bool {
  if (tok_kind[j] != 1u) { return false; }
  return tok_eq2(j, 102u, 110u) || tok_eq3(j, 117u, 51u, 50u) || tok_eq6(j, 114u, 101u, 116u, 117u, 114u, 110u)
      || tok_eq4(j, 116u, 114u, 117u, 101u) || tok_eq5(j, 102u, 97u, 108u, 115u, 101u)
      || tok_eq4(j, 98u, 111u, 111u, 108u);
}

fn tok_eq2(j: u32, a: u32, b: u32) -> bool {
  let s = tok_start[j];
  return tok_end[j] - s == 2u && src[s] == a && src[s + 1u] == b;
}
fn tok_eq3(j: u32, a: u32, b: u32, c: u32) -> bool {
  let s = tok_start[j];
  return tok_end[j] - s == 3u && src[s] == a && src[s + 1u] == b && src[s + 2u] == c;
}
fn tok_eq4(j: u32, a: u32, b: u32, c: u32, d: u32) -> bool {
  let s = tok_start[j];
  return tok_end[j] - s == 4u && src[s] == a && src[s + 1u] == b && src[s + 2u] == c && src[s + 3u] == d;
}
fn tok_eq5(j: u32, a: u32, b: u32, c: u32, d: u32, e: u32) -> bool {
  let s = tok_start[j];
  return tok_end[j] - s == 5u && src[s] == a && src[s + 1u] == b && src[s + 2u] == c
      && src[s + 3u] == d && src[s + 4u] == e;
}
fn tok_eq6(j: u32, a: u32, b: u32, c: u32, d: u32, e: u32, f: u32) -> bool {
  let s = tok_start[j];
  return tok_end[j] - s == 6u && src[s] == a && src[s + 1u] == b && src[s + 2u] == c
      && src[s + 3u] == d && src[s + 4u] == e && src[s + 5u] == f;
}
fn tokens_equal(j: u32, k: u32) -> bool {
  let a = tok_start[j]; let b = tok_start[k];
  let la = tok_end[j] - a; let lb = tok_end[k] - b;
  if (la != lb) { return false; }
  var same = true;
  for (var q = 0u; q < la; q += 1u) { if (src[a + q] != src[b + q]) { same = false; } }
  return same;
}
fn is_sym(j: u32, c: u32) -> bool {
  return tok_kind[j] == 3u && tok_end[j] - tok_start[j] == 1u && src[tok_start[j]] == c;
}
fn is_lparen(j: u32) -> bool { return is_sym(j, 40u); }

fn boundary_pos(p: u32, re: u32, T: u32, L: u32) -> u32 {
  if (p < re) { return tok_start[p]; }
  if (re < T) { return tok_start[re]; }
  return L;
}

fn create_node(fid: u32, kind: u32, sem: u32, ty: u32, left: u32, right: u32, val: u32,
               start: u32, end: u32, os: u32, oe: u32, tok: u32) -> u32 {
  let s = fid * 8u;
  let base = f_start[fid];
  let n = state[s + 2u];
  nodes[base + n] = Node(kind, sem, ty, left, right, val, start, end, os, oe, 4294967295u, tok);
  state[s + 2u] = n + 1u;
  return n;
}

fn push_val(fid: u32, n: u32) {
  let s = fid * 8u;
  let base = f_start[fid];
  let v = state[s];
  valstack[base + v] = n;
  state[s] = v + 1u;
}

fn reduce_once(fid: u32) -> bool {
  let s = fid * 8u;
  let base = f_start[fid];
  let otop = state[s + 1u];
  if (otop == 0u) { return false; }
  let vtop = state[s];
  if (vtop < 2u) { return false; }
  let op_tok = opstack[base + otop - 1u];
  let c = src[tok_start[op_tok]];
  let oi = op_info(c);
  state[s + 1u] = otop - 1u;
  let r = valstack[base + vtop - 1u];
  let l = valstack[base + vtop - 2u];
  let ln = nodes[base + l];
  let rn = nodes[base + r];
  let ti = type_info(oi.w);
  var ty = 0u;
  if (ti.x == 1u) {
    ty = ti.w;
  } else {
    emit_diag(fid, 1u, tok_start[op_tok], tok_end[op_tok]);
    state[s + 6u] = 1u;
  }
  let n = create_node(fid, 2u, oi.w, ty, l, r, 0u, ln.start, rn.end, 4294967295u, 4294967295u, op_tok);
  var lm = nodes[base + l];
  lm.parent = n;
  nodes[base + l] = lm;
  var rm = nodes[base + r];
  rm.parent = n;
  nodes[base + r] = rm;
  valstack[base + vtop - 2u] = n;
  state[s] = vtop - 1u;
  return true;
}

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let fid = gid.x;
  if (fid >= arrayLength(&f_start)) { return; }
  let s = fid * 8u;
  let base = f_start[fid];
  let re = f_end[fid];
  let T = gmeta[0];
  let L = gmeta[2];
  state[s] = 0u; state[s + 1u] = 0u; state[s + 2u] = 0u; state[s + 3u] = 0u;
  state[s + 4u] = 0u; state[s + 5u] = 0u; state[s + 6u] = 0u; state[s + 7u] = 0u;
  for (var q = 0u; q < 8u; q += 1u) { f_result[fid * 8u + q] = 0u; }
  var p = base;
  var ok = true;
  var name_tok = 0u;
  var param_tok = 0u;

  // ---- header: fn IDENT ( IDENT : u32 ) -> u32 { return ----
  if (ok) {
    if (p >= re) { let bp = boundary_pos(p, re, T, L); emit_diag(fid, 1u, bp, bp); ok = false; }
    else if (tok_kind[p] == 1u && tok_eq2(p, 102u, 110u)) { p += 1u; }
    else { emit_diag(fid, 1u, tok_start[p], tok_end[p]); ok = false; }
  }
  if (ok) {
    if (p >= re) { let bp = boundary_pos(p, re, T, L); emit_diag(fid, 1u, bp, bp); ok = false; }
    else if (tok_kind[p] == 1u && !is_reserved(p)) {
      name_tok = p;
      // E0005: later duplicate function name.
      for (var g = 0u; g < fid; g += 1u) {
        let cand = f_start[g] + 1u;
        if (cand < f_end[g] && tok_kind[cand] == 1u && tokens_equal(cand, name_tok)) {
          emit_diag(fid, 5u, tok_start[name_tok], tok_end[name_tok]);
          break;
        }
      }
      p += 1u;
    } else { emit_diag(fid, 1u, tok_start[p], tok_start[p]); ok = false; }
  }
  if (ok) {
    if (p >= re) { let bp = boundary_pos(p, re, T, L); emit_diag(fid, 1u, bp, bp); ok = false; }
    else if (is_sym(p, 40u)) { p += 1u; }
    else { emit_diag(fid, 1u, tok_start[p], tok_start[p]); ok = false; }
  }
  if (ok) {
    if (p >= re) { let bp = boundary_pos(p, re, T, L); emit_diag(fid, 1u, bp, bp); ok = false; }
    else if (tok_kind[p] == 1u && !is_reserved(p)) { param_tok = p; p += 1u; }
    else { emit_diag(fid, 1u, tok_start[p], tok_start[p]); ok = false; }
  }
  if (ok) {
    if (p >= re) { let bp = boundary_pos(p, re, T, L); emit_diag(fid, 1u, bp, bp); ok = false; }
    else if (is_sym(p, 58u)) { p += 1u; }
    else { emit_diag(fid, 1u, tok_start[p], tok_start[p]); ok = false; }
  }
  if (ok) {
    if (p >= re) { let bp = boundary_pos(p, re, T, L); emit_diag(fid, 1u, bp, bp); ok = false; }
    else if (tok_kind[p] == 1u && tok_eq3(p, 117u, 51u, 50u)) { p += 1u; }
    else { emit_diag(fid, 1u, tok_start[p], tok_start[p]); ok = false; }
  }
  if (ok) {
    if (p >= re) { let bp = boundary_pos(p, re, T, L); emit_diag(fid, 1u, bp, bp); ok = false; }
    else if (is_sym(p, 41u)) { p += 1u; }
    else { emit_diag(fid, 1u, tok_start[p], tok_start[p]); ok = false; }
  }
  if (ok) {
    if (p >= re) { let bp = boundary_pos(p, re, T, L); emit_diag(fid, 1u, bp, bp); ok = false; }
    else if (tok_kind[p] == 3u && tok_end[p] - tok_start[p] == 2u
             && src[tok_start[p]] == 45u && src[tok_start[p] + 1u] == 62u) { p += 1u; }
    else { emit_diag(fid, 1u, tok_start[p], tok_start[p]); ok = false; }
  }
  if (ok) {
    if (p >= re) { let bp = boundary_pos(p, re, T, L); emit_diag(fid, 1u, bp, bp); ok = false; }
    else if (tok_kind[p] == 1u && tok_eq3(p, 117u, 51u, 50u)) { p += 1u; }
    else { emit_diag(fid, 1u, tok_start[p], tok_start[p]); ok = false; }
  }
  if (ok) {
    if (p >= re) { let bp = boundary_pos(p, re, T, L); emit_diag(fid, 1u, bp, bp); ok = false; }
    else if (is_sym(p, 123u)) { p += 1u; }
    else { emit_diag(fid, 1u, tok_start[p], tok_start[p]); ok = false; }
  }
  if (ok) {
    if (p >= re) { let bp = boundary_pos(p, re, T, L); emit_diag(fid, 1u, bp, bp); ok = false; }
    else if (tok_kind[p] == 1u && tok_eq6(p, 114u, 101u, 116u, 117u, 114u, 110u)) { p += 1u; }
    else { emit_diag(fid, 1u, tok_start[p], tok_start[p]); ok = false; }
  }

  // ---- expression: shunting-yard with rules-driven precedence ----
  var expect_operand = true;
  var stop = false;
  while (ok && p < re && !stop) {
    let kind = tok_kind[p];
    let ts = tok_start[p];
    let te = tok_end[p];
    if (kind == 4u) {
      if (expect_operand) { emit_diag(fid, 1u, ts, te); } else { emit_diag(fid, 1u, ts, ts); }
      ok = false;
    } else if (kind == 2u) {
      if (!expect_operand) {
        emit_diag(fid, 1u, ts, ts); ok = false;
      } else {
        var val = 0u;
        var ov = false;
        for (var q = ts; q < te; q += 1u) {
          let d = src[q] - 48u;
          if (val > 429496729u || (val == 429496729u && d > 5u)) { ov = true; val = 4294967295u; }
          else { val = val * 10u + d; }
        }
        if (ov) { emit_diag(fid, 4u, ts, te); }
        let n = create_node(fid, 0u, 0u, 1u, 0u, 0u, val, ts, te, ts, te, p);
        push_val(fid, n);
        expect_operand = false;
      }
    } else if (kind == 1u) {
      if (!expect_operand) {
        emit_diag(fid, 1u, ts, ts); ok = false;
      } else if (tok_eq4(p, 116u, 114u, 117u, 101u)) {
        let n = create_node(fid, 0u, 0u, 2u, 0u, 0u, 1u, ts, te, ts, te, p);
        push_val(fid, n);
        expect_operand = false;
      } else if (tok_eq5(p, 102u, 97u, 108u, 115u, 101u)) {
        let n = create_node(fid, 0u, 0u, 2u, 0u, 0u, 0u, ts, te, ts, te, p);
        push_val(fid, n);
        expect_operand = false;
      } else if (is_reserved(p)) {
        emit_diag(fid, 1u, ts, te); ok = false;
      } else {
        var ty = 1u;
        if (!tokens_equal(p, param_tok)) { emit_diag(fid, 3u, ts, te); ty = 0u; }
        let n = create_node(fid, 1u, 0u, ty, 0u, 0u, 0u, ts, te, ts, te, p);
        push_val(fid, n);
        expect_operand = false;
      }
    } else if (kind == 3u) {
      let c = src[ts];
      if (te - ts != 1u) {
        emit_diag(fid, 1u, ts, te); ok = false;  // '->' is never an expression token
      } else if (c == 40u) {
        if (!expect_operand) {
          emit_diag(fid, 1u, ts, ts); ok = false;
        } else {
          let ot = state[s + 1u];
          opstack[base + ot] = p;
          state[s + 1u] = ot + 1u;
        }
      } else if (c == 41u) {
        if (expect_operand) {
          emit_diag(fid, 1u, ts, ts); ok = false;  // missing operand before ')'
        } else {
          var found = false;
          loop {
            let otop = state[s + 1u];
            if (otop == 0u) { break; }
            let top = opstack[base + otop - 1u];
            if (is_lparen(top)) { found = true; state[s + 1u] = otop - 1u; break; }
            let did = reduce_once(fid);
            if (!did) { break; }
          }
          if (!found) { emit_diag(fid, 1u, ts, ts); ok = false; }
        }
      } else if (c == 125u) {
        if (expect_operand) {
          emit_diag(fid, 1u, ts, ts); ok = false;  // E0001: right operand missing, empty range at '}'
        } else {
          stop = true;
        }
      } else {
        let oi = op_info(c);
        if (oi.x == 0u) {
          if (expect_operand && c != 44u) { emit_diag(fid, 1u, ts, te); } else { emit_diag(fid, 1u, ts, ts); }
          ok = false;
        } else if (expect_operand) {
          // Operator where an operand is required.  Match the CPU frontend's
          // recovery: consume the unexpected operator as a whole-token E0001,
          // then report the missing '}' at the following token unless it is '}'.
          emit_diag(fid, 1u, ts, te);
          if (p + 1u < re) {
            let nk = tok_kind[p + 1u];
            let ns = tok_start[p + 1u];
            let ne = tok_end[p + 1u];
            var next_is_op = false;
            if (nk == 3u && ne - ns == 1u) {
              if (op_info(src[ns]).x == 1u) { next_is_op = true; }
            }
            let next_is_rbrace = nk == 3u && ne - ns == 1u && src[ns] == 125u;
            if (!next_is_op && !next_is_rbrace) { emit_diag(fid, 1u, ns, ns); }
          } else {
            let bp = boundary_pos(p + 1u, re, T, L);
            emit_diag(fid, 1u, bp, bp);
          }
          ok = false;
        } else {
          let inprec = oi.y;
          let indir = oi.z;
          loop {
            let otop = state[s + 1u];
            if (otop == 0u) { break; }
            let top = opstack[base + otop - 1u];
            if (is_lparen(top)) { break; }
            let ti = op_info(src[tok_start[top]]);
            if (ti.y > inprec || (ti.y == inprec && indir == 0u)) {
              let did = reduce_once(fid);
              if (!did) { break; }
            } else { break; }
          }
          let ot = state[s + 1u];
          opstack[base + ot] = p;
          state[s + 1u] = ot + 1u;
          expect_operand = true;
        }
      }
    } else {
      if (expect_operand && ts + 1u == te && src[ts] == 44u) { emit_diag(fid, 1u, ts, ts); }
      else if (expect_operand) { emit_diag(fid, 1u, ts, te); }
      else { emit_diag(fid, 1u, ts, ts); }
      ok = false;
    }
    if (ok && !stop) { p += 1u; }
  }

  // ---- closing and trailing tokens ----
  if (ok) {
    if (!stop) {
      // Reached the end of the function region without a top-level '}'.
      if (expect_operand) {
        let bp = boundary_pos(p, re, T, L);
        emit_diag(fid, 1u, bp, bp); ok = false;
      } else {
        var unmatched = false;
        loop {
          let otop = state[s + 1u];
          if (otop == 0u) { break; }
          let top = opstack[base + otop - 1u];
          if (is_lparen(top)) {
            let bp = boundary_pos(p, re, T, L);
            emit_diag(fid, 1u, bp, bp); unmatched = true; break;
          }
          let did = reduce_once(fid);
          if (!did) { break; }
        }
        if (unmatched) { ok = false; }
        else {
          let bp = boundary_pos(p, re, T, L);
          emit_diag(fid, 1u, bp, bp); ok = false;
        }
      }
    } else {
      var unmatched = false;
      loop {
        let otop = state[s + 1u];
        if (otop == 0u) { break; }
        let top = opstack[base + otop - 1u];
        if (is_lparen(top)) {
          emit_diag(fid, 1u, tok_start[p], tok_start[p]); unmatched = true; break;
        }
        let did = reduce_once(fid);
        if (!did) { break; }
      }
      if (unmatched) {
        ok = false;
      } else if (state[s] != 1u) {
        emit_diag(fid, 1u, tok_start[p], tok_start[p]); ok = false;
      } else {
        let root = valstack[base];
        p += 1u;  // consume '}'
        if (p < re) {
          emit_diag(fid, 1u, tok_start[p], tok_end[p]); ok = false;
        } else if (state[s + 6u] != 0u) {
          ok = false;
        } else {
          f_result[fid * 8u + 0u] = tok_start[name_tok];
          f_result[fid * 8u + 1u] = tok_end[name_tok];
          f_result[fid * 8u + 2u] = tok_start[param_tok];
          f_result[fid * 8u + 3u] = tok_end[param_tok];
          f_result[fid * 8u + 4u] = root;
          f_result[fid * 8u + 5u] = state[s + 2u];
          f_result[fid * 8u + 6u] = state[s + 3u];
          f_result[fid * 8u + 7u] = 1u;
        }
      }
    }
  }
  if (ok) { state[s + 5u] = 0u; } else { state[s + 5u] = 1u; f_result[fid * 8u + 7u] = 0u; }
}
"""


_FORWARD_HEADER = "  let fid = gid.x;\n  if (fid >= arrayLength(&f_start)) { return; }"
_REVERSE_HEADER = (
    "  let inv = gid.x;\n"
    "  let nfunc = arrayLength(&f_start);\n"
    "  if (inv >= nfunc) { return; }\n"
    "  let fid = nfunc - 1u - inv;"
)


def _maybe_reverse(code: str, reverse: bool) -> str:
    """Map invocation -> function number in reverse order for the audit mode.

    Each invocation still writes only the slots belonging to the function it
    was mapped to, so results must be identical to the forward mapping.
    """
    if not reverse:
        return code
    if _FORWARD_HEADER not in code:
        raise RuntimeError("parser/IR/typecheck main header not found for reverse mode")
    return code.replace(_FORWARD_HEADER, _REVERSE_HEADER, 1)


def parser_shader(reverse: bool = False) -> str:
    return _maybe_reverse(_parser_common() + PARSER_BODY, reverse)


def emit_ir_shader(reverse: bool = False) -> str:
    return _maybe_reverse(NODE_STRUCT + """
@group(0) @binding(0) var<storage, read> f_start: array<u32>;
@group(0) @binding(1) var<storage, read> f_end: array<u32>;
@group(0) @binding(2) var<storage, read> nodes: array<Node>;
@group(0) @binding(3) var<storage, read_write> stack: array<u32>;
@group(0) @binding(4) var<storage, read_write> ir_nodes: array<IrNode>;
@group(0) @binding(5) var<storage, read> f_result: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let fid = gid.x;
  if (fid >= arrayLength(&f_start)) { return; }
  if (f_result[fid * 8u + 7u] != 1u) { return; }
  let base = f_start[fid];
  let root = f_result[fid * 8u + 4u];
  var sp = 0u;
  stack[base + sp] = root; sp += 1u;
  var out = 0u;
  while (sp > 0u) {
    sp -= 1u;
    let ni = stack[base + sp];
    let nd = nodes[base + ni];
    ir_nodes[base + out] = IrNode(nd.kind, nd.sem, nd.ty, nd.val, nd.start, nd.end);
    out += 1u;
    if (nd.kind == 2u) {
      stack[base + sp] = nd.right; sp += 1u;
      stack[base + sp] = nd.left; sp += 1u;
    }
  }
}
""", reverse)


def typecheck_shader(reverse: bool = False) -> str:
    return _maybe_reverse(_parser_common() + """
@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let fid = gid.x;
  if (fid >= arrayLength(&f_start)) { return; }
  let s = fid * 8u;
  if (state[s + 5u] != 0u) { return; }  // syntax error: no type checking
  let base = f_start[fid];
  let n = state[s + 2u];
  // Node indices are in postorder: every child index is smaller than its parent.
  for (var i = 0u; i < n; i += 1u) {
    let idx = base + i;
    var nd = nodes[idx];
    if (nd.kind == 2u) {
      let ti = type_info(nd.sem);
      if (ti.x == 1u) {
        let ln = nodes[base + nd.left];
        let rn = nodes[base + nd.right];
        if (ln.ty != 0u && ln.ty != ti.y) {
          var los = ln.origin_start; var loe = ln.origin_end;
          if (loe <= los) { los = ln.start; loe = ln.end; }
          emit_diag(fid, 2u, los, loe);
        }
        if (rn.ty != 0u && rn.ty != ti.z) {
          var ros = rn.origin_start; var roe = rn.origin_end;
          if (roe <= ros) { ros = rn.start; roe = rn.end; }
          emit_diag(fid, 2u, ros, roe);
        }
        nd.ty = ti.w;
        nodes[idx] = nd;
      }
    }
  }
  let root_idx = f_result[fid * 8u + 4u];
  let rn = nodes[base + root_idx];
  if (rn.ty != 0u && rn.ty != 1u) {
    var os = rn.origin_start;
    var oe = rn.origin_end;
    if (oe <= os) { os = rn.start; oe = rn.end; }
    emit_diag(fid, 2u, os, oe);
  }
}
""", reverse)
