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
fn is_rule_op(c: u32) -> bool {
  for (var k = 0u; k < arrayLength(&ops); k += 4u) {
    if (ops[k] == c) { return true; }
  }
  return false;
}
// // line comments: true when byte i lies inside a comment.  The scan is a
// single backward walk to the start of the line (no CPU preprocessing).
fn in_line_comment(i: u32) -> bool {
  var p = i;
  loop {
    if (src[p] == 10u || src[p] == 13u) { return false; }
    if (src[p] == 47u) {
      if (p + 1u < arrayLength(&src) && src[p + 1u] == 47u) { return true; }
    }
    if (p == 0u) { return false; }
    p -= 1u;
  }
  return false;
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
  } else if (in_line_comment(i)) {
    // // comment byte: owns no token (comments are skipped on the GPU)
  } else if (c == 47u && i + 1u < L && src[i + 1u] == 47u) {
    // opening '//' of a line comment: owns no token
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
  } else if (c == 46u && i + 1u < L && src[i + 1u] == 46u) {
    own = 1u; kind = 3u; len = 2u;  // '..' range token
  } else if (c == 46u && i > 0u && src[i - 1u] == 46u) {
    // second '.' of '..': continuation byte, owns no token
  } else if ((c == 60u || c == 62u) && i + 1u < L && src[i + 1u] == c) {
    own = 1u; kind = 3u; len = 2u;  // '<<' and '>>'
  } else if ((c == 60u || c == 62u) && i > 0u && src[i - 1u] == c) {
    // second byte of '<<' / '>>': continuation byte
  } else if ((c == 60u || c == 62u || c == 33u) && i + 1u < L && src[i + 1u] == 61u) {
    own = 1u; kind = 3u; len = 2u;  // '<=', '>=', '!='
  } else if (c == 61u && i + 1u < L && src[i + 1u] == 61u) {
    own = 1u; kind = 3u; len = 2u;  // '=='
  } else if (c == 61u && i > 0u && (src[i - 1u] == 60u || src[i - 1u] == 62u || src[i - 1u] == 33u || src[i - 1u] == 61u)) {
    // second byte of a two-byte comparison token: continuation byte
  } else if (is_struct_symbol(c) || c == 61u || c == 60u || c == 62u || c == 38u || c == 33u) {
    own = 1u; kind = 3u; len = 1u;
  } else if (is_rule_op(c)) {
    own = 1u; kind = 3u; len = 1u;
  } else {
    own = 1u; kind = 4u; len = 1u;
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


# ===========================================================================
# Draft 11: control-flow frontend kernel (statements, locals, typed plan)
# ===========================================================================
#
# One invocation per function.  The kernel reads the GPU token stream
# (tok_kind / tok_start / tok_end / src), the uploaded rule tables and the
# function regions, parses statements (let / assignment / if / for / return),
# types expressions (u32 / bool), assigns local indices (params, lets, for
# vars, then hidden for-bound temporaries) and writes a typed Wasm-style
# instruction plan (op, imm pairs) into ``plan``.  No bytes, lengths or
# section framing are produced here.

# Instruction record: op, imm.
PLAN_FIELDS = 2
# Per-function record: name_start, name_end, name_end_byte, param_count,
# local_count, instr_count, instr_base, param_off (into param_names), state,
# return_seen, diag_count, hidden_temps.
CF_RESULT_FIELDS = 12
# Diagnostic record: code, start, end.
CF_DIAG_FIELDS = 3

# State values written into cf_result[f * 12 + 8].
CF_STATE_OK = 0
CF_STATE_SYNTAX = 1
CF_STATE_UNSUPPORTED = 2
CF_STATE_TYPE = 3

# Error classes of the parser error path (WGSL literals 1u..5u inline).
ERR_SYNTAX = 1
ERR_TYPE = 2
ERR_UNSUPPORTED = 3
ERR_UNDEF = 4
ERR_RANGE = 5

CF_DIAG_CODES = {1: "E0001", 2: "E0002", 3: "E0003", 4: "E0004", 5: "E0005",
                 6: "E0006", 7: "E0007", 8: "E0008", 9: "E0009"}

_CF_HELPERS = """
struct Node { ty: u32, is_lit: u32, val: u32, op: u32 };
struct Local { start: u32, end: u32, ty: u32, ro: u32 };
struct PFrame { kind: u32, phase: u32, base: u32, else_end: u32, saved_count: u32, iter: u32 };
struct EF { op: u32, kind: u32, b: u32, c: u32, base: u32 };
struct Out { op: u32, imm: u32 };
struct Save { op: u32, a: u32, b: u32, c: u32 };

@group(0) @binding(0) var<storage, read> src: array<u32>;
@group(0) @binding(1) var<storage, read> tok_kind: array<u32>;
@group(0) @binding(2) var<storage, read> tok_start: array<u32>;
@group(0) @binding(3) var<storage, read> tok_end: array<u32>;
@group(0) @binding(4) var<storage, read> ops: array<u32>;
@group(0) @binding(5) var<storage, read> types: array<u32>;
@group(0) @binding(6) var<storage, read> f_start: array<u32>;
@group(0) @binding(7) var<storage, read> f_end: array<u32>;
@group(0) @binding(8) var<storage, read_write> cf_result: array<u32>;
@group(0) @binding(9) var<storage, read_write> param_names: array<u32>;
@group(0) @binding(10) var<storage, read_write> plan: array<u32>;
@group(0) @binding(11) var<storage, read_write> cf_diags: array<u32>;
@group(0) @binding(12) var<storage, read> gmeta: array<u32>;

// ---- per-invocation state (module-scope private variables) ----------------
var<private> fid: u32;
var<private> T: u32;
var<private> L: u32;
var<private> re: u32;
var<private> err_code: u32;
var<private> err_start: u32;
var<private> err_end: u32;
var<private> pos: u32;
// Draft 12: definite-return analysis over the source structure (matches the
// CPU driver's blockReturn).  ``ret_seen`` is only the audit bit "some return
// statement was parsed" reported in cf_result; it is NOT the all-paths test.
var<private> ret_seen: u32;
// Whether the statement list currently being parsed has definitely returned
// (a `return` was parsed in it, or a closed `if/else` whose both arms did).
// A new block (function body, then arm, else arm, else-if arm, for body)
// starts with blk_ret = 0.
var<private> blk_ret: u32;

var<private> locals: array<Local, 128>;
var<private> nlocals: u32;
var<private> temps: array<u32, 128>;
var<private> ntemps: u32;
var<private> pf: array<PFrame, 128>;
var<private> ptop: u32;
var<private> ef: array<EF, 256>;
var<private> eftop: u32;
var<private> out: array<Out, 16384>;
var<private> out_n: u32;
var<private> nodes: array<Node, 512>;
var<private> nnodes: u32;
var<private> val: array<u32, 512>;
var<private> vtop: u32;
var<private> xstart: u32;

fn set_err(code: u32, s: u32, e: u32) {
  if (err_code == 0u) { err_code = code; err_start = s; err_end = e; }
}
fn fail(code: u32, s: u32, e: u32) -> bool { set_err(code, s, e); return false; }

fn tstart(i: u32) -> u32 { if (i < T) { return tok_start[i]; } return L; }
fn tend(i: u32) -> u32 { if (i < T) { return tok_end[i]; } return L; }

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
fn kw(i: u32, k: u32) -> bool {
  // k: 1 fn, 2 let, 3 if, 4 else, 5 for, 6 in, 7 return, 8 u32, 9 bool,
  //    10 true, 11 false, 12 while, 13 break, 14 continue, 15 match, 16 struct,
  //    17 enum, 18 requires, 19 ensures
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
  if (k == 17u) { return tok_is(i, 101u, 110u, 117u, 109u, 4u); }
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
fn is_arrow(i: u32) -> bool { return is_pair(i, 45u, 62u); }
fn is_stmt_start(i: u32) -> bool { return kw(i, 2u) || kw(i, 3u) || kw(i, 4u) || kw(i, 5u) || kw(i, 7u); }

fn op_rule(c: u32) -> vec4<u32> {
  var r = vec4<u32>(0u, 0u, 0u, 0u);
  for (var k = 0u; k < arrayLength(&ops); k += 4u) {
    if (ops[k] == c) { r = vec4<u32>(1u, ops[k + 1u], ops[k + 2u], ops[k + 3u]); }
  }
  return r;
}

// Binary operator precedence (larger binds tighter; all left-associative).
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

// Opcode for an operator token (0 = not an operator).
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

// Result type of a binary operator (1 u32, 2 bool, 0 ill-typed).
fn bin_ty(i: u32, lt: u32, rt: u32) -> u32 {
  let op = bin_op(i);
  if (op == 0u) { return 0u; }
  if (op >= 0x46u && op <= 0x4fu) {
    if (lt == 1u && rt == 1u) { return 2u; }
    return 0u;
  }
  if (lt == 1u && rt == 1u) { return 1u; }
  return 0u;
}

fn locals_reset() {
  nlocals = 0u; ntemps = 0u;
}
fn add_local(s: u32, e: u32, ty: u32, ro: u32) -> u32 {
  if (nlocals >= 128u) { return 4294967295u; }
  let k = nlocals;
  locals[k] = Local(s, e, ty, ro);
  nlocals += 1u;
  return k;
}
fn same_name(a: u32, b: u32) -> bool {
  if (tok_end[a] - tok_start[a] != tok_end[b] - tok_start[b]) { return false; }
  for (var q = 0u; q < tok_end[a] - tok_start[a]; q += 1u) {
    if (src[tok_start[a] + q] != src[tok_start[b] + q]) { return false; }
  }
  return true;
}
fn find_local(i: u32) -> u32 {
  var k = nlocals;
  loop {
    if (k == 0u) { return 4294967295u; }
    k -= 1u;
    let l = locals[k];
    if (same_name(i, l.start)) { return k; }
  }
  return 4294967295u;
}
fn local_declared_in(s: u32, e: u32, name_tok: u32) -> bool {
  for (var k = 0u; k < nlocals; k += 1u) {
    let l = locals[k];
    if (l.start >= s && l.end < e) {
      if (same_name(name_tok, l.start)) { return true; }
    }
  }
  return false;
}
fn emit(op: u32, imm: u32) {
  if (out_n < 16384u) { out[out_n] = Out(op, imm); out_n += 1u; }
}

// ---- expression parser (shunting-yard, precedence climbing) ----------------
fn push_node(ty: u32, is_lit: u32, v: u32, op: u32) -> bool {
  if (nnodes >= 512u || vtop >= 512u) { return fail(1u, tstart(pos), tstart(pos)); }
  nodes[nnodes] = Node(ty, is_lit, v, op);
  val[vtop] = nnodes; vtop += 1u; nnodes += 1u;
  return true;
}
fn push_ef(op: u32, kind: u32, b: u32, c: u32) {
  if (eftop >= 256u) { return; }
  ef[eftop] = EF(op, kind, b, c, xstart);
  eftop += 1u;
}
fn reduce_top() -> bool {
  let e = ef[eftop - 1u];
  eftop -= 1u;
  if (e.kind == 0u) {  // '('
    return fail(1u, tstart(e.c), tstart(e.c));
  }
  if (vtop < 2u) { return fail(1u, tstart(e.c), tend(e.c)); }
  let r = nodes[val[vtop - 1u]];
  let l = nodes[val[vtop - 2u]];
  let ty = bin_ty(e.c, l.ty, r.ty);
  if (ty == 0u) { return fail(2u, tstart(e.c), tend(e.c)); }
  vtop -= 2u;
  nodes[nnodes] = Node(ty, 0u, 0u, e.op);
  val[vtop] = nnodes; vtop += 1u; nnodes += 1u;
  return true;
}

fn parse_expr() -> bool {
  xstart = pos;
  nnodes = 0u; vtop = 0u; eftop = 0u;
  var expect_operand = true;
  var running = true;
  var i = pos;
  while (running) {
    var stop = false;
    if (i >= re) {
      if (expect_operand) { return fail(1u, tstart(i), tstart(i)); }
      stop = true;
    } else if (is_rbrace(i) || is_lbrace(i) || is_dotdot(i)) {
      if (expect_operand) { return fail(1u, tstart(i), tstart(i)); }
      stop = true;
    } else if (!expect_operand && tok_kind[i] == 1u && i + 1u < re && is_assign(i + 1u)) {
      // A complete expression is followed by the next assignment statement:
      // `acc = acc + 1 s = s + 2`.  The identifier and '=' are not an
      // expression continuation.
      stop = true;
    } else if (is_stmt_start(i)) {
      if (expect_operand) { return fail(1u, tstart(i), tstart(i)); }
      stop = true;
    } else {
      let kind = tok_kind[i];
      let ts = tok_start[i]; let te = tok_end[i];
      if (kind == 4u) {
        return fail(1u, ts, te);
      } else if (kind == 2u) {
        if (!expect_operand) { return fail(1u, ts, ts); }
        var v = 0u; var ov = false;
        for (var q = ts; q < te; q += 1u) {
          let d = src[q] - 48u;
          if (v > 429496729u || (v == 429496729u && d > 5u)) { ov = true; v = 4294967295u; }
          else { v = v * 10u + d; }
        }
        if (ov) { return fail(5u, ts, te); }
        if (!push_node(1u, 1u, v, 0u)) { return false; }
        expect_operand = false;
        i += 1u;
      } else if (kind == 1u) {
        if (!expect_operand) { return fail(1u, ts, ts); }
        let li = find_local(i);
        if (li == 4294967295u) { return fail(4u, ts, te); }
        if (!push_node(locals[li].ty, 0u, li, 0u)) { return false; }
        expect_operand = false;
        i += 1u;
      } else if (kind == 3u) {
        let c = src[ts];
        if (is_lparen(i)) {
          if (!expect_operand) { return fail(1u, ts, ts); }
          push_ef(0u, 0u, 0u, i);
          expect_operand = true;
          i += 1u;
        } else if (is_rparen(i)) {
          if (expect_operand) { return fail(1u, ts, ts); }
          var found = false;
          var drain = true;
          while (drain && eftop > 0u) {
            if (ef[eftop - 1u].kind == 0u) { found = true; eftop -= 1u; drain = false; }
            else if (!reduce_top()) { return false; }
          }
          if (!found) { return fail(1u, ts, ts); }
          expect_operand = false;
          i += 1u;
        } else {
          let prec = bin_prec(i);
          if (prec == 0u) { return fail(3u, ts, te); }
          if (expect_operand) { return fail(1u, ts, te); }
          var reduce = true;
          while (reduce && eftop > 0u) {
            let top = ef[eftop - 1u];
            if (top.kind == 0u) { reduce = false; }
            else {
              let tp = bin_prec(top.c);
              if (tp >= prec) { if (!reduce_top()) { return false; } }
              else { reduce = false; }
            }
          }
          let op = bin_op(i);
          if (op == 0u) { return fail(3u, ts, te); }
          push_ef(op, 1u, 0u, i);
          expect_operand = true;
          i += 1u;
        }
      } else {
        return fail(1u, ts, ts);
      }
    }
    if (stop) { running = false; }
  }
  pos = i;
  var drain2 = true;
  while (drain2 && eftop > 0u) {
    if (ef[eftop - 1u].kind == 0u) { return fail(1u, tstart(ef[eftop - 1u].c), tstart(ef[eftop - 1u].c)); }
    if (!reduce_top()) { return false; }
  }
  if (vtop != 1u) { return fail(1u, tstart(pos), tstart(pos)); }
  return true;
}

// Postfix emission for the expression whose node records are nodes[base_n..nnodes).
// Node creation order is postfix: leaves first, each operator after both operands.
fn emit_expr_nodes(base_n: u32) {
  for (var k = base_n; k < nnodes; k += 1u) {
    let nd = nodes[k];
    if (nd.op != 0u) {
      emit(nd.op, 0u);
    } else if (nd.is_lit == 1u) {
      emit(0x41u, nd.val);
    } else {
      emit(0x20u, nd.val);
    }
  }
}

// Parse one expression, emit it postfix; returns its type (1 u32, 2 bool) or 0.
fn parse_and_emit() -> u32 {
  if (!parse_expr()) { return 0u; }
  emit_expr_nodes(0u);
  return nodes[nnodes - 1u].ty;
}

// ---- statement parser (explicit frame stack, no recursion) ----------------
fn stmt_end(i: u32) -> bool {
  return i >= re || is_rbrace(i) || is_stmt_start(i)
    || (i < re && tok_kind[i] == 1u && i + 1u < re && is_assign(i + 1u));
}

fn finish_for() {
  // body done: increment the loop variable, jump back, close loop and block
  let fr = pf[ptop - 1u];
  let iidx = fr.saved_count;   // saved for-var index
  emit(0x20u, iidx);
  emit(0x41u, 1u);
  emit(0x6au, 0u);
  emit(0x21u, iidx);
  emit(0x0cu, 0u);
  emit(0x0bu, 0u);
  emit(0x0bu, 0u);
  ptop -= 1u;
  // Draft 12: a `for` never definitely returns (its body may run zero times),
  // whatever the body did, so the enclosing block keeps falling through.
  blk_ret = 0u;
}

fn parse_stmts() -> bool {
  loop {
    if (pos >= re) { return fail(1u, tstart(pos), tstart(pos)); }
    if (is_rbrace(pos)) { return true; }
    if (kw(pos, 4u)) { return true; }
    // Draft 12 all-paths return analysis: a statement that starts while the
    // current block has already definitely returned is unreachable.  The
    // closing brace / else that ends the block was handled above and is fine.
    // The diagnostic position is the first byte of the unreachable statement's
    // first token (matching CPU driver d_compile_body: errPos = statement i).
    if (blk_ret != 0u) {
      return fail(6u, tstart(pos), tstart(pos));
    }
    if (kw(pos, 2u)) {
      // let name: u32 = expr
      let let_tok = pos;
      if (pos + 1u >= re || tok_kind[pos + 1u] != 1u || is_reserved(pos + 1u)) {
        return fail(1u, tstart(pos + 1u), tstart(pos + 1u));
      }
      let name_tok = pos + 1u;
      if (local_declared_in(pf[ptop - 1u].base, re, name_tok)) {
        return fail(3u, tok_start[name_tok], tok_end[name_tok]);
      }
      if (pos + 2u >= re || !is_colon(pos + 2u)) { return fail(1u, tstart(pos + 2u), tstart(pos + 2u)); }
      if (pos + 3u >= re || !kw(pos + 3u, 8u)) {
        if (pos + 3u < re && kw(pos + 3u, 9u)) { return fail(3u, tok_start[pos + 3u], tok_end[pos + 3u]); }
        return fail(1u, tstart(pos + 3u), tstart(pos + 3u));
      }
      if (pos + 4u >= re || !is_assign(pos + 4u)) { return fail(1u, tstart(pos + 4u), tstart(pos + 4u)); }
      pos += 5u;
      let ty = parse_and_emit();
      if (ty == 0u) { return false; }
      if (ty != 1u) { return fail(2u, tstart(let_tok), tstart(let_tok)); }
      if (nlocals >= 128u) { return fail(1u, tstart(let_tok), tstart(let_tok)); }
      let idx = add_local(name_tok, name_tok, 1u, 0u);
      emit(0x21u, idx);
      if (!stmt_end(pos)) { return fail(1u, tstart(pos), tstart(pos)); }
      // let does not return; blk_ret stays 0.
    } else if (kw(pos, 7u)) {
      // return expr
      let rtok = pos;
      pos += 1u;
      let ty = parse_and_emit();
      if (ty == 0u) { return false; }
      if (ty != 1u) { return fail(2u, tstart(rtok), tstart(rtok)); }
      emit(0x0fu, 0u);
      ret_seen = 1u;
      if (!stmt_end(pos)) { return fail(1u, tstart(pos), tstart(pos)); }
      // A return statement makes the rest of its block unreachable.
      blk_ret = 1u;
    } else if (kw(pos, 3u)) {
      // if cond { ... } [else ...]
      let itok = pos;
      pos += 1u;
      let ty = parse_and_emit();
      if (ty == 0u) { return false; }
      if (ty != 2u) { return fail(2u, tstart(itok), tend(itok)); }
      if (pos >= re || !is_lbrace(pos)) { return fail(1u, tstart(pos), tstart(pos)); }
      emit(0x04u, 0x40u);
      let base = pos;
      pos += 1u;
      if (ptop >= 128u) { return fail(1u, tstart(pos), tstart(pos)); }
      pf[ptop] = PFrame(2u, 0u, base, 0u, 0u, 0u);
      ptop += 1u;
      // The then arm is a fresh block: its own blk_ret starts at 0.  When
      // the if closes, run_blocks computes blk_ret for the enclosing block
      // from the arm results: `if` without else never definitely returns;
      // `if/else` definitely returns iff both arms do.
      blk_ret = 0u;
    } else if (kw(pos, 5u)) {
      // for i in lo..hi { ... }
      let ftok = pos;
      if (pos + 1u >= re || tok_kind[pos + 1u] != 1u || is_reserved(pos + 1u)) {
        return fail(1u, tstart(pos + 1u), tstart(pos + 1u));
      }
      let ivar = pos + 1u;
      if (pos + 2u >= re || !kw(pos + 2u, 6u)) { return fail(1u, tstart(pos + 2u), tstart(pos + 2u)); }
      if (local_declared_in(pf[ptop - 1u].base, re, ivar)) {
        return fail(3u, tok_start[ivar], tok_end[ivar]);
      }
      if (nlocals + 1u >= 128u) { return fail(1u, tstart(ftok), tstart(ftok)); }
      pos += 3u;
      let lo_ty = parse_and_emit();
      if (lo_ty == 0u) { return false; }
      if (lo_ty != 1u) { return fail(2u, tstart(ftok), tstart(ftok)); }
      // The loop variable is initialised from lo before hi is evaluated, so
      // the Wasm operand stack has lo on top when local.set i executes.
      let iidx = add_local(ivar, ivar, 1u, 1u);
      if (iidx == 4294967295u) { return fail(1u, tstart(ftok), tstart(ftok)); }
      emit(0x21u, iidx);
      if (pos >= re || !is_dotdot(pos)) { return fail(1u, tstart(pos), tstart(pos)); }
      pos += 1u;
      let hi_ty = parse_and_emit();
      if (hi_ty == 0u) { return false; }
      if (hi_ty != 1u) { return fail(2u, tstart(ftok), tstart(ftok)); }
      if (pos >= re || !is_lbrace(pos)) { return fail(1u, tstart(pos), tstart(pos)); }
      // A hidden upper-bound temp receives hi once; its index follows all
      // user locals (including the loop variable allocated just above).
      let tidx = nlocals;
      nlocals += 1u;
      if (ntemps >= 128u) { return fail(1u, tstart(ftok), tstart(ftok)); }
      temps[ntemps] = tidx;
      ntemps += 1u;
      emit(0x21u, tidx);
      emit(0x02u, 0x40u);
      emit(0x03u, 0x40u);
      emit(0x20u, iidx);
      emit(0x20u, tidx);
      emit(0x4fu, 0u);
      emit(0x0du, 1u);
      let base = pos;
      pos += 1u;
      if (ptop >= 128u) { return fail(1u, tstart(pos), tstart(pos)); }
      pf[ptop] = PFrame(3u, 0u, base, 0u, iidx, 0u);
      ptop += 1u;
      // The loop body is a fresh block.  A `for` never definitely returns
      // (zero-iteration path): finish_for resets blk_ret to 0 for the
      // enclosing block regardless of the body's result.
      blk_ret = 0u;
    } else if (tok_kind[pos] == 1u && !is_reserved(pos)) {
      // assignment name = expr
      let name_tok = pos;
      let li = find_local(name_tok);
      if (li == 4294967295u) { return fail(4u, tok_start[name_tok], tok_end[name_tok]); }
      if (pos + 1u >= re || !is_assign(pos + 1u)) { return fail(1u, tstart(pos + 1u), tstart(pos + 1u)); }
      if (locals[li].ro != 0u) { return fail(3u, tok_start[name_tok], tok_end[name_tok]); }
      pos += 2u;
      let ty = parse_and_emit();
      if (ty == 0u) { return false; }
      if (ty != 1u) { return fail(2u, tstart(name_tok), tend(name_tok)); }
      emit(0x21u, li);
      if (!stmt_end(pos)) { return fail(1u, tstart(pos), tstart(pos)); }
    } else {
      return fail(3u, tok_start[pos], tok_end[pos]);
    }
  }
  return true;
}

// Execute statement blocks until the function body is finished.
// One flat loop: each pass parses one statement list, then resolves the
// closing brace / else of the innermost frame.
//
// Frame kinds: 1 = function body (root frame, pushed here and never popped
// before the end), 2 = if/else itself, 3 = for, 4 = the nested if of an
// `else if`.  `ptop == 1` therefore means "in the function body"; an `if`
// without else or a `for` closing just pops back to 1 and parsing continues
// with the next statement of the same block.
//
// Draft 12 all-paths return analysis (mirrors the CPU driver's blockReturn):
// * `blk_ret` is the definite-return result of the statement list that was
//   just parsed (it ended at `}`, `else` or the function end).
// * A `return` sets blk_ret = 1; parse_stmts rejects any statement that starts
//   while blk_ret is already 1 (E0006 at that statement's first byte).
// * `if c {A}` without else never definitely returns; `if c {A} else {B}`
//   returns iff both A and B do; `for` never returns; `else if` is the nested
//   if rule (a chain is pending only while an `else` follows the arm).
// * The function body (root frame) must have blk_ret == 1 at its closing `}`,
//   otherwise E0006 at the start byte of that `}`.
//
// If-frame fields (PFrame of kind 2, the if/else itself):
//   phase 0: parsing the then arm.
//   phase 1: parsing the else arm; else_end = the result of the arm that was
//            saved when the else opened (the then arm, or the nested if's
//            then arm when this else belongs to an `else if` chain).  The
//            if's definite-return result is else_end AND the else arm's.
fn run_blocks() -> bool {
  pf[0] = PFrame(1u, 0u, 0u, 0u, 0u, 0u);
  ptop = 1u;
  blk_ret = 0u;
  var running = true;
  var okb = true;
  while (running && okb) {
    okb = parse_stmts();
    if (!okb) { running = false; }
    else {
      let fr = pf[ptop - 1u];
      let kind = fr.kind;
      if (pos < re && is_rbrace(pos)) {
        if (kind == 1u) {
          // Function body closing brace (the root frame's statement list
          // only stops at its own `}`).  The body must definitely return.
          if (ptop != 1u) { okb = fail(1u, tstart(pos), tstart(pos)); }
          else if (blk_ret == 0u) { okb = fail(6u, tstart(pos), tstart(pos)); }
          else { pos += 1u; }
          running = false;
        } else if (kind == 3u) {
          // End of a `for` body: finish_for emits the back-edge and clears
          // blk_ret (a loop may run zero times, so it never definitely returns).
          finish_for();
          pos += 1u;
        } else if (kind == 2u && fr.phase == 0u) {
          // End of the then arm.  `blk_ret` is the arm's own result.
          let arm_ret = blk_ret;
          let after = pos + 1u;
          if (after < re && kw(after, 4u)) {
            emit(0x05u, 0u);
            let nxt = after + 1u;
            if (nxt < re && is_lbrace(nxt)) {
              // else { ... }: fresh block; the then arm's result is saved in
              // the frame (else_end field) and combined at the else's `}`.
              pf[ptop - 1u].phase = 1u;
              pf[ptop - 1u].base = nxt;
              pf[ptop - 1u].else_end = arm_ret;
              pf[ptop - 1u].saved_count = 0u;
              pos = nxt + 1u;
              blk_ret = 0u;
            } else {
              okb = else_if_tail(nxt, arm_ret);
            }
          } else {
            // if without else: the implicit else falls through, so the `if`
            // statement never definitely returns.
            emit(0x0bu, 0u);
            ptop -= 1u;
            pos += 1u;
            blk_ret = 0u;
          }
        } else if (kind == 4u) {
          // End of an `else if` arm.  This frame is the nested `if` that is
          // the else of the enclosing `if` (whose frame is just below it).
          // blk_ret is the nested if's own result (both of its arms returned).
          // If no `else` follows, the nested if does not definitely return,
          // so neither does the enclosing else: close the enclosing frame too.
          let nested_ret = blk_ret;
          let after = pos + 1u;
          // Close the `else if` arm's block.  If an `else` follows it belongs
          // to the nested if (the `else` of the outer if): emit `else` before
          // closing the nested if with its second `end`.
          emit(0x0bu, 0u);
          ptop -= 1u;
          pos += 1u;
          if (after < re && kw(after, 4u)) {
            emit(0x05u, 0u);
            let nxt = after + 1u;
            if (nxt < re && is_lbrace(nxt)) {
              // `else if c {A} else {B}`: the nested if returns iff the
              // `else if` arm (nested_ret) and this else arm both return.
              pf[ptop - 1u].phase = 1u;
              pf[ptop - 1u].base = nxt;
              pf[ptop - 1u].else_end = nested_ret;
              pf[ptop - 1u].saved_count = 1u;
              pos = nxt + 1u;
              blk_ret = 0u;
            } else {
              okb = else_if_tail(nxt, nested_ret);
            }
          } else {
            // Nested if without else: the enclosing else falls through.
            emit(0x0bu, 0u);
            emit(0x0bu, 0u);
            ptop -= 1u;
            blk_ret = 0u;
          }
        } else if (kind == 2u) {
          // End of an `else { ... }` arm (phase 1).  The if definitely
          // returns iff the saved arm result and this else arm both do.
          let else_ret = blk_ret;
          emit(0x0bu, 0u);
          ptop -= 1u;
          pos += 1u;
          if (fr.else_end != 0u && else_ret != 0u) { blk_ret = 1u; } else { blk_ret = 0u; }
        } else {
          okb = fail(1u, tstart(pos), tstart(pos));
        }
      } else if (kw(pos, 4u)) {
        // 'else' reached with the then-branch ending in a statement: the
        // else must belong to this if frame.
        if (kind == 2u && fr.phase == 0u) {
          let arm_ret = blk_ret;
          let after = pos + 1u;
          if (after < re && is_lbrace(after)) {
            emit(0x05u, 0u);
            pf[ptop - 1u].phase = 1u;
            pf[ptop - 1u].base = after;
            pf[ptop - 1u].else_end = arm_ret;
            pf[ptop - 1u].saved_count = 0u;
            pos = after + 1u;
            blk_ret = 0u;
          } else {
            emit(0x05u, 0u);
            okb = else_if_tail(after, arm_ret);
          }
        } else {
          okb = fail(1u, tstart(pos), tstart(pos));
        }
      } else {
        okb = fail(1u, tstart(pos), tstart(pos));
      }
    }
  }
  return okb;
}

// Handle 'else if cond { ... }' after an 'else': emits the nested if opcode,
// parses the condition expression and opens a frame for the nested branch.
// `arm_ret` is the result of the arm that just closed (the outer then arm for
// the first `else if`, or the previous `else if` arm's result); it is saved
// in the enclosing if frame's else_end field and combined when the nested if
// closes.
fn else_if_tail(nxt: u32, arm_ret: u32) -> bool {
  if (!(nxt < re && kw(nxt, 3u))) { return fail(1u, tstart(nxt), tstart(nxt)); }
  emit(0x04u, 0x40u);
  pos = nxt + 1u;
  let ty = parse_and_emit();
  if (ty == 0u) { return false; }
  if (ty != 2u) { return fail(2u, tstart(nxt), tend(nxt)); }
  if (pos >= re || !is_lbrace(pos)) { return fail(1u, tstart(pos), tstart(pos)); }
  if (ptop >= 128u) { return fail(1u, tstart(pos), tstart(pos)); }
  pf[ptop] = PFrame(4u, 1u, pos, arm_ret, 0u, 0u);
  ptop += 1u;
  pos += 1u;
  // The `else if` arm is a fresh block.
  blk_ret = 0u;
  return true;
}

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let f = gid.x;
  if (f >= arrayLength(&f_start)) { return; }
  fid = f;
  let s = f * 12u;
  let rs = f_start[f];
  re = f_end[f];
  pos = rs;
  T = gmeta[0];
  L = gmeta[2];
  err_code = 0u; err_start = 0u; err_end = 0u;
  ret_seen = 0u;
  blk_ret = 0u;
  out_n = 0u; ptop = 0u; nnodes = 0u; vtop = 0u; eftop = 0u;
  locals_reset();
  var name_tok = 0u;
  var param_off = 0u;
  var param_count = 0u;
  var ok = true;

  // ---- header: fn NAME ( NAME : u32 { ... } ) -> u32 { ----
  if (ok) {
    if (pos >= re) { ok = fail(1u, tstart(pos), tstart(pos)); }
    else if (kw(pos, 1u)) { pos += 1u; }
    else { ok = fail(1u, tok_start[pos], tok_end[pos]); }
  }
  if (ok) {
    if (pos >= re) { ok = fail(1u, tstart(pos), tstart(pos)); }
    else if (tok_kind[pos] == 1u && !is_reserved(pos)) {
      name_tok = pos;
      // E0005: later duplicate function name (compared against earlier functions).
      for (var g = 0u; g < f; g += 1u) {
        let cand = f_start[g] + 1u;
        if (cand < f_end[g] && tok_kind[cand] == 1u && same_name(cand, name_tok)) {
          ok = fail(5u, tok_start[name_tok], tok_end[name_tok]);
          break;
        }
      }
      if (ok) { pos += 1u; }
    } else { ok = fail(1u, tstart(pos), tstart(pos)); }
  }
  if (ok) {
    if (pos >= re || !is_lparen(pos)) { ok = fail(1u, tstart(pos), tstart(pos)); }
    else { pos += 1u; }
  }
  if (ok) {
    if (pos < re && is_rparen(pos)) {
      pos += 1u;   // zero parameters
    } else {
      loop {
        if (pos >= re || tok_kind[pos] != 1u || is_reserved(pos)) {
          ok = fail(1u, tstart(pos), tstart(pos)); break;
        }
        let ptok = pos;
        if (pos + 1u >= re || !is_colon(pos + 1u)) { ok = fail(1u, tstart(pos + 1u), tstart(pos + 1u)); break; }
        if (pos + 2u >= re || !kw(pos + 2u, 8u)) {
          if (pos + 2u < re && kw(pos + 2u, 9u)) { ok = fail(3u, tok_start[pos + 2u], tok_end[pos + 2u]); }
          else { ok = fail(1u, tstart(pos + 2u), tstart(pos + 2u)); }
          break;
        }
        if (nlocals >= 128u) { ok = fail(1u, tok_start[ptok], tok_end[ptok]); break; }
        let pidx = add_local(ptok, ptok, 1u, 1u);
        param_names[gmeta[3] + param_off + param_count] = ptok;
        param_count += 1u;
        pos += 3u;
        if (pos < re && is_comma(pos)) { pos += 1u; continue; }
        if (pos < re && is_rparen(pos)) { pos += 1u; break; }
        ok = fail(1u, tstart(pos), tstart(pos)); break;
      }
    }
  }
  if (ok) {
    if (pos >= re || !is_arrow(pos)) { ok = fail(1u, tstart(pos), tstart(pos)); }
    else { pos += 1u; }
  }
  if (ok) {
    if (pos >= re || !kw(pos, 8u)) {
      if (pos < re && kw(pos, 9u)) { ok = fail(3u, tok_start[pos], tok_end[pos]); }
      else { ok = fail(1u, tstart(pos), tstart(pos)); }
    } else { pos += 1u; }
  }
  if (ok) {
    if (pos >= re || !is_lbrace(pos)) { ok = fail(1u, tstart(pos), tstart(pos)); }
    else { pos += 1u; }
  }
  // ---- body ----
  if (ok) {
    ok = run_blocks();
    if (ok) {
      // run_blocks consumed the function body's closing brace (the root
      // frame's `}`); nothing may follow it in the function region.
      if (pos < re) { ok = fail(1u, tok_start[pos], tok_end[pos]); }
    }
  }
  if (ok) {
    // A function whose return statements are all inside if/else arms still
    // needs a well-typed fall-through path at its final `end` (the arms have
    // empty block type).  `unreachable` makes that path polymorphic and is
    // harmless after an ordinary final return.
    emit(0x00u, 0u);
    emit(0x0bu, 0u);
  }

  // ---- write results ----
  let ibase = gmeta[4];
  var st = 0u;
  var n = 0u;
  if (ok) {
    st = 0u;
    n = out_n;
    for (var k = 0u; k < out_n; k += 1u) {
      plan[(ibase + k) * 2u] = out[k].op;
      plan[(ibase + k) * 2u + 1u] = out[k].imm;
    }
  } else {
    st = 1u;
    if (err_code == 2u) { st = 3u; }
    else if (err_code == 3u || err_code == 4u) { st = 2u; }
    // err_code keeps the parser error class (1..7) for the diagnostic table
    // CF_DIAG_CODES (1 E0001 ... 6 E0006 ...); it must NOT be overwritten by
    // the coarse state `st`.  `st` is only the ok/unsupported/rejected flag.
    if (err_code == 0u) { err_code = st; }
    cf_diags[(gmeta[5] + f) * 3u] = err_code;
    cf_diags[(gmeta[5] + f) * 3u + 1u] = err_start;
    cf_diags[(gmeta[5] + f) * 3u + 2u] = err_end;
  }
  cf_result[s + 0u] = tok_start[name_tok];
  cf_result[s + 1u] = tok_end[name_tok];
  cf_result[s + 2u] = param_count;
  cf_result[s + 3u] = nlocals;
  cf_result[s + 4u] = n;
  cf_result[s + 5u] = ibase;
  cf_result[s + 6u] = param_off;
  cf_result[s + 7u] = st;
  cf_result[s + 8u] = ret_seen;
  cf_result[s + 9u] = ntemps;
  cf_result[s + 10u] = rs;
  cf_result[s + 11u] = re;
}
"""


def control_flow_shader() -> str:
    return _CF_HELPERS
