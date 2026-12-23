// Orchestration only: marshal immutable arrays, schedule v0, serialize results.
// Draft 09: A's single-function statement/type/emission rules are reused per
// declaration slice; C adds declaration tables, calls and single-module linking.
import { readFileSync } from 'node:fs';
const { wasm, cases } = JSON.parse(readFileSync(0, 'utf8'));
const { instance } = await WebAssembly.instantiate(Buffer.from(wasm, 'base64'));
const v = instance.exports;

const CALL_MARK = 0xfffffffe;

function run({source, xs, document = false}) {
  let free = 0;
  function put(data) {
    const ptr = free;
    free += 4 * data.length;
    if (free > 0xffffffff) throw new RangeError('Wasm address space');
    const extra = free - v.memory.buffer.byteLength;
    if (extra > 0) v.memory.grow(Math.ceil(extra / 65536));
    new Uint32Array(v.memory.buffer, ptr, data.length).set(data);
    return [ptr, data.length];
  }
  const bytes = Buffer.from(source, 'utf8'), src = put(bytes);
  const tokens = [], starts = [], ends = [], symbols = [];
  for (let i = 0; i < bytes.length; i++) {
    i = v.resume_at(...src, i);
    if (i === bytes.length) break;
    const end = v.token_end(...src, i);
    if (!end) continue;
    starts.push(i); ends.push(end);
    symbols.push(v.symbol(...src, i, end));
    tokens.push([v.token_kind(...src, i, end), i, end]);
  }
  const t = put(symbols);
  const aG = put(starts), bG = put(ends);
  if (document) {
    const modules = Object.create(null);
    for (let i = 0; i < symbols.length;) {
      const end = v.declaration_end(...t, i);
      const offset = starts[i];
      const part = bytes.subarray(offset, starts[end]).toString();
      // A child run reuses memory from address zero. Restore the index afterwards.
      const result = run({source: part, xs: []});
      new Uint32Array(v.memory.buffer, t[0], t[1]).set(symbols);
      if (result.error) return {error:result.error, position:offset+result.position, modules};
      if (Object.hasOwn(modules, result.name)) return {error:5, position:starts[i+1], modules};
      modules[result.name] = result.binary;
      i = end;
    }
    return {modules};
  }
  const decls = v.decl_count(t[0], t[1]) >>> 0;
  // Draft 09 (D): let/for/len/index/[u32] need scope-aware lowering.  Such
  // sources use one unified path for both single and multi-declaration input;
  // the historical paths below stay byte-compatible for the rest.
  if (v.is_extended(t[0], t[1]) !== 0) return runD(decls);
  // Historical single-function expression path (A's code, byte-compatible).
  if (decls <= 1 && !v.has_call(t[0], t[1])) return runSingle();
  return runMulti(decls);

  function runSingle() {
    const args = [...src, ...aG, ...bG, ...t];
    const error = v.validate(...args, 0);
  if (error) {
    const i = v.validate(...args, 1);
    return {tokens, error, position: starts[i] ?? bytes.length};
  }
  const start = v.validate(...args, 2), count = v.validate(...args, 3);
  const retType = v.validate(...args, 4);
  const bodyEnd = symbols.length - 1;
  const ptypes = Array.from({length: count}, (_, k) => v.param_type(...t, k));
  const fail = bad => ({tokens, error: bad.error, position: starts[bad.position] ?? bytes.length});

  // --- control flow: all paths return, and no statement after a definite return.
  function stmtReturns(i, e) {
    if (v.stmt_kind(...t, i) !== 2) return v.stmt_returns(...t, i, e, 0, 0) === 1;
    const condEnd = v.expr_end(...t, i + 1, e);
    const thenEnd = v.match_brace(...t, condEnd, e);
    const thenRet = blockReturns(condEnd + 1, thenEnd) ? 1 : 0;
    let elseRet = 0;
    const es = v.else_start(...t, i, e);
    if (es) elseRet = blockReturns(es, v.else_end(...t, i, e)) ? 1 : 0;
    return v.stmt_returns(...t, i, e, thenRet, elseRet) === 1;
  }
  function blockReturns(s, e) {
    for (let i = s; i < e;) {
      if (stmtReturns(i, e)) return true;
      i = v.stmt_end(...t, i, e);
    }
    return false;
  }
  function flowBlock(s, e) {
    let returned = false;
    for (let i = s; i < e;) {
      if (returned) return {error: 6, position: i};
      if (v.stmt_kind(...t, i) === 2) {
        const condEnd = v.expr_end(...t, i + 1, e);
        const thenEnd = v.match_brace(...t, condEnd, e);
        let bad = flowBlock(condEnd + 1, thenEnd);
        if (bad) return bad;
        const es = v.else_start(...t, i, e);
        if (es) { bad = flowBlock(es, v.else_end(...t, i, e)); if (bad) return bad; }
      }
      returned = stmtReturns(i, e);
      i = v.stmt_end(...t, i, e);
    }
    return null;
  }
  let bad = flowBlock(start, bodyEnd);
  if (bad) return fail(bad);
  if (!blockReturns(start, bodyEnd)) return fail({error: 6, position: bodyEnd});

  // --- types: fold the postorder of every expression with the Wasm type rules.
  const nodeTypes = new Map();
  function exprType(lo, hi) {
    const n = hi - lo;
    if (n <= 0) throw Error('empty expression');
    const slice = symbols.slice(lo, hi);
    const depth = put(slice.map((_, k) => v.depth_at_r(...t, lo, hi, lo + k)));
    const tags = slice.map((_, k) => v.node_tag_r(...t, lo, hi, lo + k));
    const parents = put(tags.map((tag, k) => tag ? v.parent_at_r(...t, ...depth, lo, hi, lo + k) : 0));
    const stack = [];
    let pos = v.first_leaf_r(...t, lo, hi), step = 0;
    while (pos < hi) {
      const tag = tags[pos - lo];
      if (!tag || step >= n) throw Error('invalid traversal');
      let type, at = pos;
      if (tag === 1) {
        type = symbols[pos] === 1 ? 1 : 2;
      } else if (tag === 2) {
        type = ptypes[v.immediate(...args, pos, count)];
      } else {
        const right = stack.pop(), left = stack.pop();
        const m = v.meaning(tag);
        const side = v.op_side(m, left.type, right.type);
        if (side !== 0) {
          const token = side === 1 ? left.at : side === 2 ? right.at : pos;
          return {error: 2, position: token};
        }
        type = v.op_type(m, left.type, right.type);
        at = left.at;
      }
      nodeTypes.set(pos, type);
      stack.push({type, at});
      pos = v.next_post_r(...t, ...parents, lo, hi, pos);
      step++;
    }
    if (step !== tags.filter(Boolean).length || stack.length !== 1) throw Error('invalid traversal');
    return {type: stack[0].type};
  }
  function walkTypes(s, e, want) {
    for (let i = s; i < e;) {
      const kind = v.stmt_kind(...t, i);
      if (kind === 1) {
        const hi = v.expr_end(...t, i + 1, e);
        const got = exprType(i + 1, hi);
        if (got.error) return got;
        if (got.type !== want) return {error: 2, position: i + 1};
        i = hi;
      } else if (kind === 2) {
        const condEnd = v.expr_end(...t, i + 1, e);
        const got = exprType(i + 1, condEnd);
        if (got.error) return got;
        if (got.type !== 2) return {error: 2, position: i + 1};
        const thenEnd = v.match_brace(...t, condEnd, e);
        let bad = walkTypes(condEnd + 1, thenEnd, want);
        if (bad) return bad;
        const es = v.else_start(...t, i, e);
        if (es) { bad = walkTypes(es, v.else_end(...t, i, e), want); if (bad) return bad; }
        i = v.stmt_end(...t, i, e);
      } else throw Error('unexpected statement');
    }
    return null;
  }
  bad = walkTypes(start, bodyEnd, retType);
  if (bad) return fail(bad);

  // --- emission: expression nodes become instruction bytes; statements add
  // fixed control bytes (if 0x04 0x40, else 0x05, end 0x0b, return 0x0f).
  const simple = v.stmt_kind(...t, start) === 1 && v.stmt_end(...t, start, bodyEnd) === bodyEnd;
  const code = [], post = [];
  function emitExpr(lo, hi, collect) {
    const n = hi - lo;
    if (n <= 0) throw Error('empty expression');
    const slice = symbols.slice(lo, hi);
    const depth = put(slice.map((_, k) => v.depth_at_r(...t, lo, hi, lo + k)));
    const tags = slice.map((_, k) => v.node_tag_r(...t, lo, hi, lo + k));
    const parents = put(tags.map((tag, k) => tag ? v.parent_at_r(...t, ...depth, lo, hi, lo + k) : 0));
    let pos = v.first_leaf_r(...t, lo, hi), step = 0;
    while (pos < hi) {
      const tag = tags[pos - lo];
      if (!tag || step >= n) throw Error('invalid traversal');
      const id = v.meaning(tag) >>> 0;
      const n0 = v.immediate(...args, pos, count) >>> 0;
      if (collect) {
        // Postorder entries stay [id, immediate]. Bool literals use ids 9/10
        // so that the IR builder can tell them from the u32 literals 1/0.
        if (tag === 1 && symbols[pos] === 6) post.push([9, 1]);
        else if (tag === 1 && symbols[pos] === 13) post.push([10, 0]);
        else post.push([id, n0]);
      }
      for (let i = 0; i < v.ins_size(id); i++) {
        const b = v.ins_byte(id, n0, i);
        if (b >>> 8) throw Error('unsupported instruction');
        code.push(b);
      }
      pos = v.next_post_r(...t, ...parents, lo, hi, pos);
      step++;
    }
    if (step !== tags.filter(Boolean).length) throw Error('lost node');
  }
  function emitBlock(s, e) {
    for (let i = s; i < e;) {
      if (v.stmt_kind(...t, i) === 1) {
        const hi = v.expr_end(...t, i + 1, e);
        emitExpr(i + 1, hi, false);
        code.push(0x0f);
        i = hi;
      } else {
        const condEnd = v.expr_end(...t, i + 1, e);
        emitExpr(i + 1, condEnd, false);
        code.push(0x04, 0x40);
        const thenEnd = v.match_brace(...t, condEnd, e);
        emitBlock(condEnd + 1, thenEnd);
        const es = v.else_start(...t, i, e);
        if (es) { code.push(0x05); emitBlock(es, v.else_end(...t, i, e)); }
        code.push(0x0b);
        i = v.stmt_end(...t, i, e);
      }
    }
  }
  if (simple) emitExpr(start + 1, bodyEnd, true);
  else { emitBlock(start, bodyEnd); code.push(0x00); }

  const text = i => bytes.subarray(starts[i], ends[i]);
  const name = text(1).toString();
  const params = Array.from({length: count}, (_, k) => text(v.param_at(k)).toString());
  const buffers = [...put(text(1)), ...put(code), count];
  const binary = Buffer.alloc(v.module_size(...buffers));
  for (let i = 0; i < binary.length; i++) binary[i] = v.module_byte(...buffers, i);
  const mod = new WebAssembly.Instance(new WebAssembly.Module(binary));
  const values = xs.map(x => {
    const argv = Array.isArray(x) ? x : [x];
    if (argv.length !== count) throw Error('wrong arity');
    return mod.exports[name](...argv) >>> 0;
  });
  const result = {tokens, name, params, binary: binary.toString('base64'), values};
  if (simple) result.post = post;
  return result;
  }

  function runMulti(decls) {
    const sPtr = src[0], sLen = src[1], tG = t[0], tGLen = t[1];
    const aGp = aG[0], aGLen = aG[1], bGp = bG[0], bGLen = bG[1];
    const nameToks = [];
    for (let d = 0; d < decls; d++) nameToks.push(v.decl_name(tG, tGLen, d) >>> 0);
    const namesP = put(nameToks);
    const fail = (err, globalTok) => ({tokens, error: err >>> 0, position: starts[globalTok] ?? bytes.length});
    const isCall = g => v.is_call(tG, tGLen, g) ? true : false;
    const callTarget = g => v.call_target(sPtr, sLen, aGp, aGLen, bGp, bGLen, tG, tGLen, namesP[0], namesP[1], g) >>> 0;
    function visibleList(glo, ghi) {
      const n = v.visible_count(tG, tGLen, glo, ghi) >>> 0;
      const out = [];
      for (let k = 0; k < n; k++) out.push(v.visible_at(tG, tGLen, glo, ghi, k) >>> 0);
      return out;
    }

    // Declaration slices: the single-function rules run on each declaration's
    // token slice [fn .. before the next fn).
    const declInfo = [];
    for (let d = 0; d < decls; d++) {
      const ds = v.decl_start(tG, tGLen, d) >>> 0;
      const de = v.decl_end(tG, tGLen, d) >>> 0;
      const ts = symbols.slice(ds, de), as = starts.slice(ds, de), bs = ends.slice(ds, de);
      const tp = put(ts), ap = put(as), bp = put(bs);
      declInfo.push({d, ds, de, ts, as, bs, tp, ap, bp, args: [...src, ...ap, ...bp, ...tp]});
    }

    // 1. Per-declaration syntax, header, parameters and flat expression checks.
    //    A's validate skips call argument lists; those are checked as levels.
    for (const c of declInfo) {
      const e = v.validate(...c.args, 0) >>> 0;
      if (e) {
        const i = v.validate(...c.args, 1) >>> 0;
        return fail(e, (i < c.ts.length) ? c.ds + i : c.de);
      }
    }
    // 2. Duplicate/reserved function names, then call graph checks.
    let err = v.names_error(sPtr, sLen, aGp, aGLen, bGp, bGLen, tG, tGLen, 0) >>> 0;
    if (err) return fail(err, v.names_error(sPtr, sLen, aGp, aGLen, bGp, bGLen, tG, tGLen, 1) >>> 0);
    err = v.calls_error(sPtr, sLen, aGp, aGLen, bGp, bGLen, tG, tGLen, namesP[0], namesP[1], 0) >>> 0;
    if (err) return fail(err, v.calls_error(sPtr, sLen, aGp, aGLen, bGp, bGLen, tG, tGLen, namesP[0], namesP[1], 1) >>> 0);

    for (const c of declInfo) {
      c.start = v.validate(...c.args, 2) >>> 0;
      c.count = v.validate(...c.args, 3) >>> 0;
      c.retType = v.validate(...c.args, 4) >>> 0;
      c.bodyEnd = c.ts.length - 1;
      c.ptypes = Array.from({length: c.count}, (_, k) => v.param_type(...c.tp, k) >>> 0);
    }
    const retTypes = declInfo.map(c => c.retType);

    // --- control flow on a declaration slice (same rules as the single path).
    function stmtReturns(c, i, e) {
      if ((v.stmt_kind(...c.tp, i) >>> 0) !== 2) return v.stmt_returns(...c.tp, i, e, 0, 0) === 1;
      const condEnd = v.expr_end(...c.tp, i + 1, e) >>> 0;
      const thenEnd = v.match_brace(...c.tp, condEnd, e) >>> 0;
      const thenRet = blockReturns(c, condEnd + 1, thenEnd) ? 1 : 0;
      let elseRet = 0;
      const es = v.else_start(...c.tp, i, e) >>> 0;
      if (es) elseRet = blockReturns(c, es, v.else_end(...c.tp, i, e) >>> 0) ? 1 : 0;
      return v.stmt_returns(...c.tp, i, e, thenRet, elseRet) === 1;
    }
    function blockReturns(c, s, e) {
      for (let i = s; i < e;) {
        if (stmtReturns(c, i, e)) return true;
        i = v.stmt_end(...c.tp, i, e) >>> 0;
      }
      return false;
    }
    function flowBlock(c, s, e) {
      let returned = false;
      for (let i = s; i < e;) {
        if (returned) return {error: 6, position: i};
        if ((v.stmt_kind(...c.tp, i) >>> 0) === 2) {
          const condEnd = v.expr_end(...c.tp, i + 1, e) >>> 0;
          const thenEnd = v.match_brace(...c.tp, condEnd, e) >>> 0;
          let bad = flowBlock(c, condEnd + 1, thenEnd);
          if (bad) return bad;
          const es = v.else_start(...c.tp, i, e) >>> 0;
          if (es) { bad = flowBlock(c, es, v.else_end(...c.tp, i, e) >>> 0); if (bad) return bad; }
        }
        returned = stmtReturns(c, i, e);
        i = v.stmt_end(...c.tp, i, e) >>> 0;
      }
      return null;
    }

    // --- types: fold one projected expression level (global token range).
    function exprType(c, glo, ghi) {
      const vis = visibleList(glo, ghi);
      if (vis.length === 0) return {error: 1, position: glo};
      const h = c.start;
      const T = c.ts.slice(0, h).concat(vis.map(g => symbols[g]));
      const A = c.as.slice(0, h).concat(vis.map(g => starts[g]));
      const B = c.bs.slice(0, h).concat(vis.map(g => ends[g]));
      const tp = put(T), ap = put(A), bp = put(B);
      const largs = [...src, ...ap, ...bp, ...tp];
      const tags = T.map((_, i) => i >= h ? (v.node_tag(...tp, h, i) >>> 0) : 0);
      const dp = put(T.map((_, i) => v.depth_at(...tp, h, i) >>> 0));
      const pp = put(tags.map((tag, i) => tag ? (v.parent_at(...tp, ...dp, h, i) >>> 0) : 0));
      const stack = [];
      let pos = v.first_leaf(...tp, h) >>> 0, step = 0;
      while (pos < T.length) {
        const tag = tags[pos];
        if (!tag || step >= vis.length) throw Error('invalid traversal');
        const g = vis[pos - h];
        let type, at = g;
        if (tag === 1) {
          type = symbols[g] === 1 ? 1 : 2;
        } else if (tag === 2) {
          if (isCall(g)) {
            const target = callTarget(g);
            const arity = v.call_arity(tG, tGLen, g) >>> 0;
            for (let k = 0; k < arity; k++) {
              const alo = v.call_arg_start(tG, tGLen, g, k) >>> 0;
              const ahi = v.call_arg_end(tG, tGLen, g, k) >>> 0;
              const argRes = exprType(c, alo, ahi);
              if (argRes.error) return argRes;
              const want = v.decl_param_type(tG, tGLen, target, k) >>> 0;
              if (argRes.type !== want) return {error: 2, position: alo};
            }
            type = retTypes[target];
          } else {
            const idx = v.immediate(...largs, pos, c.count) >>> 0;
            type = c.ptypes[idx];
          }
        } else {
          const right = stack.pop(), left = stack.pop();
          const m = v.meaning(tag) >>> 0;
          const side = v.op_side(m, left.type, right.type) >>> 0;
          if (side !== 0) {
            const token = side === 1 ? left.at : side === 2 ? right.at : g;
            return {error: 2, position: token};
          }
          type = v.op_type(m, left.type, right.type) >>> 0;
          at = left.at;
        }
        stack.push({type, at});
        pos = v.next_post(...tp, ...pp, pos) >>> 0;
        step++;
      }
      if (step !== vis.length || stack.length !== 1) throw Error('invalid traversal');
      return {type: stack[0].type};
    }
    function walkTypes(c, s, e, want) {
      for (let i = s; i < e;) {
        const kind = v.stmt_kind(...c.tp, i) >>> 0;
        if (kind === 1) {
          const hi = v.expr_end(...c.tp, i + 1, e) >>> 0;
          const got = exprType(c, c.ds + i + 1, c.ds + hi);
          if (got.error) return got;
          if (got.type !== want) return {error: 2, position: c.ds + i + 1};
          i = hi;
        } else if (kind === 2) {
          const condEnd = v.expr_end(...c.tp, i + 1, e) >>> 0;
          const got = exprType(c, c.ds + i + 1, c.ds + condEnd);
          if (got.error) return got;
          if (got.type !== 2) return {error: 2, position: c.ds + i + 1};
          const thenEnd = v.match_brace(...c.tp, condEnd, e) >>> 0;
          let bad = walkTypes(c, condEnd + 1, thenEnd, want);
          if (bad) return bad;
          const es = v.else_start(...c.tp, i, e) >>> 0;
          if (es) { bad = walkTypes(c, es, v.else_end(...c.tp, i, e) >>> 0, want); if (bad) return bad; }
          i = v.stmt_end(...c.tp, i, e) >>> 0;
        } else throw Error('unexpected statement');
      }
      return null;
    }

    // --- emission: expression levels plus A's fixed control bytes.
    function emitExpr(c, glo, ghi, collect, code, post) {
      const vis = visibleList(glo, ghi);
      if (vis.length === 0) throw Error('empty expression');
      const h = c.start;
      const T = c.ts.slice(0, h).concat(vis.map(g => symbols[g]));
      const A = c.as.slice(0, h).concat(vis.map(g => starts[g]));
      const B = c.bs.slice(0, h).concat(vis.map(g => ends[g]));
      const tp = put(T), ap = put(A), bp = put(B);
      const largs = [...src, ...ap, ...bp, ...tp];
      const tags = T.map((_, i) => i >= h ? (v.node_tag(...tp, h, i) >>> 0) : 0);
      const dp = put(T.map((_, i) => v.depth_at(...tp, h, i) >>> 0));
      const pp = put(tags.map((tag, i) => tag ? (v.parent_at(...tp, ...dp, h, i) >>> 0) : 0));
      let pos = v.first_leaf(...tp, h) >>> 0, step = 0;
      while (pos < T.length) {
        const tag = tags[pos];
        if (!tag || step >= vis.length) throw Error('invalid traversal');
        const g = vis[pos - h];
        if (isCall(g)) {
          const target = callTarget(g);
          const arity = v.call_arity(tG, tGLen, g) >>> 0;
          for (let k = 0; k < arity; k++) {
            emitExpr(c, v.call_arg_start(tG, tGLen, g, k) >>> 0, v.call_arg_end(tG, tGLen, g, k) >>> 0, collect, code, post);
          }
          const size = v.call_size(target) >>> 0;
          for (let i = 0; i < size; i++) code.push(v.call_byte(target, i) & 255);
          if (collect) post.push([CALL_MARK, target]);
        } else {
          const id = v.meaning(tag) >>> 0;
          const n0 = v.immediate(...largs, pos, c.count) >>> 0;
          if (collect) {
            if (tag === 1 && symbols[g] === 6) post.push([9, 1]);
            else if (tag === 1 && symbols[g] === 13) post.push([10, 0]);
            else post.push([id, n0]);
          }
          for (let i = 0; i < v.ins_size(id); i++) {
            const b = v.ins_byte(id, n0, i) >>> 0;
            if (b >>> 8) throw Error('unsupported instruction');
            code.push(b);
          }
        }
        pos = v.next_post(...tp, ...pp, pos) >>> 0;
        step++;
      }
      if (step !== vis.length) throw Error('lost node');
    }
    function emitBlock(c, s, e, code, post) {
      for (let i = s; i < e;) {
        const kind = v.stmt_kind(...c.tp, i) >>> 0;
        if (kind === 1) {
          const hi = v.expr_end(...c.tp, i + 1, e) >>> 0;
          emitExpr(c, c.ds + i + 1, c.ds + hi, false, code, post);
          code.push(0x0f);
          i = hi;
        } else {
          const condEnd = v.expr_end(...c.tp, i + 1, e) >>> 0;
          emitExpr(c, c.ds + i + 1, c.ds + condEnd, false, code, post);
          code.push(0x04, 0x40);
          const thenEnd = v.match_brace(...c.tp, condEnd, e) >>> 0;
          emitBlock(c, condEnd + 1, thenEnd, code, post);
          const es = v.else_start(...c.tp, i, e) >>> 0;
          if (es) { code.push(0x05); emitBlock(c, es, v.else_end(...c.tp, i, e) >>> 0, code, post); }
          code.push(0x0b);
          i = v.stmt_end(...c.tp, i, e) >>> 0;
        }
      }
    }

    // 3. Flow, types and emission for every declaration in source order.
    const compiled = [];
    for (const c of declInfo) {
      let bad = flowBlock(c, c.start, c.bodyEnd);
      if (bad) return fail(bad.error, c.ds + bad.position);
      if (!blockReturns(c, c.start, c.bodyEnd)) return fail(6, c.ds + c.bodyEnd);
      bad = walkTypes(c, c.start, c.bodyEnd, c.retType);
      if (bad) return fail(bad.error, bad.position);
      const code = [], post = [];
      const simple = (v.stmt_kind(...c.tp, c.start) >>> 0) === 1 && (v.stmt_end(...c.tp, c.start, c.bodyEnd) >>> 0) === c.bodyEnd;
      if (simple) emitExpr(c, c.ds + c.start + 1, c.ds + c.bodyEnd, true, code, post);
      else { emitBlock(c, c.start, c.bodyEnd, code, post); code.push(0x00); }
      const nameTok = c.ds + 1;
      const nameBytes = Buffer.from(bytes.subarray(starts[nameTok], ends[nameTok]));
      const params = [];
      for (let k = 0; k < c.count; k++) {
        const pt = c.ds + 3 + (k << 2);
        params.push(bytes.subarray(starts[pt], ends[pt]).toString('utf8'));
      }
      const slots = v.decl_slots(tG, tGLen, c.d) >>> 0;
      const body = [0x00, ...code, 0x0b];
      compiled.push({name: nameBytes.toString('utf8'), nameBytes, params, arity: c.count, slots, body, post});
    }
    // 4. Link type/function/memory/export/code into one module (fixed LEBs).
    const namesBytes = [], bodyBytes = [], meta = [];
    for (const f of compiled) {
      const no = namesBytes.length;
      for (const b of f.nameBytes) namesBytes.push(b);
      const bo = bodyBytes.length;
      for (const b of f.body) bodyBytes.push(b);
      meta.push(no, f.nameBytes.length, f.arity, f.slots, bo, f.body.length);
    }
    const np = put(namesBytes), bp2 = put(bodyBytes), mp2 = put(meta);
    const size = v.link_size(np[0], np[1], bp2[0], bp2[1], mp2[0], mp2[1], decls) >>> 0;
    const binary = Buffer.alloc(size);
    for (let i = 0; i < size; i++) {
      binary[i] = v.link_byte(np[0], np[1], bp2[0], bp2[1], mp2[0], mp2[1], decls, i) & 255;
    }
    const mod = new WebAssembly.Instance(new WebAssembly.Module(binary));
    const functions = compiled.map(f => ({name: f.name, params: f.params, post: f.post}));
    const exports = [...compiled.map(f => f.name), 'memory'];
    const values = xs.map(x => {
      if (x && typeof x === 'object' && !Array.isArray(x) && typeof x.fn === 'string') {
        return mod.exports[x.fn](...(x.args || [])) >>> 0;
      }
      const argv = Array.isArray(x) ? x : [x];
      if (argv.length !== compiled[0].arity) throw Error('wrong arity');
      return mod.exports[compiled[0].name](...argv) >>> 0;
    });
    return {tokens, functions, exports, binary: binary.toString('base64'), values};
  }

  // ---- Draft 09 (D): scopes, locals, bounded for, buffers, calls -----------
  function runD(decls) {
    const tG = t[0], tGLen = t[1];
    const gargs = [...src, ...aG, ...bG, ...t];
    const fail = (err, globalTok) => ({tokens, error: err >>> 0, position: starts[globalTok] ?? bytes.length});
    const text = i => bytes.subarray(starts[i], ends[i]).toString('utf8');

    // 1. Headers and syntax.  ext_validate is iterative (no recursion in v0).
    const declInfo = [];
    for (let d = 0; d < decls; d++) {
      const ds = v.decl_start(tG, tGLen, d) >>> 0;
      const de = v.decl_end(tG, tGLen, d) >>> 0;
      const ts = symbols.slice(ds, de), as = starts.slice(ds, de), bs = ends.slice(ds, de);
      const tp = put(ts), ap = put(as), bp = put(bs);
      const dargs = [...src, ...ap, ...bp, ...tp];
      const e = v.ext_validate(...dargs, 0) >>> 0;
      if (e) {
        const i = v.ext_validate(...dargs, 1) >>> 0;
        return fail(e, i < ts.length ? ds + i : de);
      }
      let p = ds + 3;
      const params = [];
      let slots = 0;
      if (symbols[p] !== 41) {
        for (;;) {
          const nameTok = p;
          const name = text(nameTok);
          let type, slot, lenSlot = -1;
          if (symbols[p + 2] === 91) {
            type = 3; slot = slots; lenSlot = slots + 1; slots += 2; p += 5;
          } else {
            type = symbols[p + 2] === 4 ? 1 : 2; slot = slots; slots += 1; p += 3;
          }
          params.push({name, type, slot, lenSlot, nameTok});
          if (symbols[p] === 41) break;
          p += 1;
        }
      }
      const close = p;
      const retType = symbols[close + 2] === 4 ? 1 : 2;
      declInfo.push({d, ds, de, params, slots, retType, start: close + 4, bodyEnd: de - 1});
    }

    // 2. Function names (duplicates and the reserved linear-memory name).
    const nameToIndex = new Map();
    for (const c of declInfo) {
      c.name = text(c.ds + 1);
      if (c.name === 'memory' || nameToIndex.has(c.name)) return fail(5, c.ds + 1);
      nameToIndex.set(c.name, c.d);
    }

    // 3. Call graph: undefined callee (3), arity (2), direct/indirect recursion (6).
    const isCallTok = g => symbols[g] === 2 && symbols[g + 1] === 40;
    for (const c of declInfo) {
      c.calls = [];
      for (let g = c.start; g < c.bodyEnd; g++) if (isCallTok(g)) c.calls.push(g);
    }
    const edges = declInfo.map(c => c.calls.map(g => nameToIndex.get(text(g))));
    const reach = declInfo.map(() => new Set());
    for (let d = 0; d < decls; d++) {
      const stack = edges[d].filter(x => x !== undefined);
      while (stack.length) {
        const x = stack.pop();
        if (reach[d].has(x)) continue;
        reach[d].add(x);
        for (const y of edges[x]) if (y !== undefined) stack.push(y);
      }
    }
    for (const c of declInfo) {
      for (let k = 0; k < c.calls.length; k++) {
        const g = c.calls[k];
        const target = edges[c.d][k];
        if (target === undefined) return fail(3, g);
        if ((v.call_arity(tG, tGLen, g) >>> 0) !== declInfo[target].params.length) return fail(2, g);
        if (target === c.d || reach[target].has(c.d)) return fail(6, g);
      }
    }

    // 4. Per-declaration flow, types and emission.
    const compiled = [];
    for (const c of declInfo) {
      const code = [];
      let nextSlot = c.slots;
      const scopes = [new Map()];
      for (const prm of c.params) scopes[0].set(prm.name, {type: prm.type, slot: prm.slot, lenSlot: prm.lenSlot, ro: true});
      const lookup = name => {
        for (let k = scopes.length - 1; k >= 0; k--) { const x = scopes[k].get(name); if (x) return x; }
        return null;
      };
      const currentHas = name => scopes[scopes.length - 1].has(name);
      const uleb = n => {
        const out = [];
        do { let b = n & 0x7f; n >>>= 7; if (n) b |= 0x80; out.push(b); } while (n);
        return out;
      };
      const emitGet = slot => { code.push(0x20, ...uleb(slot)); };
      const emitSet = slot => { code.push(0x21, ...uleb(slot)); };
      let pos = 0;

      function parseAtom(lo, hi) {
        if (pos >= hi) throw {syntax: pos};
        const k = symbols[pos];
        if (k === 40) {
          pos++;
          const n = parseBin(lo, hi, 0);
          if (symbols[pos] !== 41) throw {syntax: pos};
          pos++;
          return n;
        }
        if (k === 1 || k === 6 || k === 13) {
          const at = pos;
          pos++;
          const value = k === 1 ? (v.immediate(...gargs, at, 0) >>> 0) : (k === 6 ? 1 : 0);
          return {kind: 'lit', type: k === 1 ? 1 : 2, value, at};
        }
        if (k === 2) {
          const at = pos;
          const name = text(at);
          if (symbols[pos + 1] === 91) {
            pos += 2;
            const inner = parseBin(lo, hi, 0);
            if (symbols[pos] !== 93) throw {syntax: pos};
            pos++;
            return {kind: 'index', name, at, inner};
          }
          if (symbols[pos + 1] === 40) {
            const g = pos;
            const target = nameToIndex.get(name);
            const arity = v.call_arity(tG, tGLen, g) >>> 0;
            const argNodes = [];
            for (let a = 0; a < arity; a++) {
              const alo = v.call_arg_start(tG, tGLen, g, a) >>> 0;
              const ahi = v.call_arg_end(tG, tGLen, g, a) >>> 0;
              pos = alo;
              const node = parseBin(alo, ahi, 0);
              if (pos !== ahi) throw {syntax: pos};
              argNodes.push(node);
            }
            pos = v.skip_call(tG, tGLen, g, tGLen) >>> 0;
            return {kind: 'call', name, target, args: argNodes, at};
          }
          pos++;
          return {kind: 'var', name, at};
        }
        if (k === 21) {
          const at = pos;
          pos += 2;
          if (symbols[pos] !== 2) throw {syntax: pos};
          const nameTok = pos;
          const name = text(nameTok);
          pos++;
          if (symbols[pos] !== 41) throw {syntax: pos};
          pos++;
          return {kind: 'len', name, at, nameTok};
        }
        throw {syntax: pos};
      }
      function parseBin(lo, hi, minPrec) {
        let left = parseAtom(lo, hi);
        for (;;) {
          if (pos >= hi) break;
          const prec = v.prec_of(symbols[pos]) >>> 0;
          if (prec === 0 || prec < minPrec) break;
          const opPos = pos;
          const dir = v.dir_of(symbols[pos]) >>> 0;
          pos++;
          const right = parseBin(lo, hi, dir === 0 ? prec + 1 : prec);
          const tag = v.node_tag_r(tG, tGLen, lo, hi, opPos) >>> 0;
          const meaning = v.meaning(tag) >>> 0;
          left = {kind: 'bin', meaning, opPos, left, right, at: left.at};
        }
        return left;
      }
      function compileNode(n) {
        if (n.kind === 'lit') {
          for (let i = 0; i < 6; i++) code.push(v.ins_byte(0, n.value, i) & 255);
          return {type: n.type, at: n.at};
        }
        if (n.kind === 'var') {
          const x = lookup(n.name);
          if (!x) return {error: 3, position: n.at};
          if (x.type === 3) return {error: 2, position: n.at};
          emitGet(x.slot);
          return {type: x.type, at: n.at};
        }
        if (n.kind === 'len') {
          const x = lookup(n.name);
          if (!x) return {error: 3, position: n.nameTok};
          if (x.type !== 3) return {error: 2, position: n.nameTok};
          emitGet(x.lenSlot);
          return {type: 1, at: n.at};
        }
        if (n.kind === 'index') {
          const x = lookup(n.name);
          if (!x) return {error: 3, position: n.at};
          if (x.type !== 3) return {error: 2, position: n.at};
          const inner = compileNode(n.inner);
          if (inner.error) return inner;
          if (inner.type !== 1) return {error: 2, position: n.inner.at};
          const tmp = nextSlot++;
          emitSet(tmp);
          emitGet(tmp);
          emitGet(x.lenSlot);
          code.push(0x4f, 0x04, 0x40, 0x00, 0x0b);
          emitGet(x.slot);
          emitGet(tmp);
          code.push(0x41, 0x02, 0x74, 0x6a, 0x28, 0x02, 0x00);
          return {type: 1, at: n.at};
        }
        if (n.kind === 'call') {
          const target = declInfo[n.target];
          for (let a = 0; a < n.args.length; a++) {
            const want = target.params[a].type;
            const arg = n.args[a];
            if (want === 3) {
              if (arg.kind !== 'var') return {error: 2, position: arg.at};
              const x = lookup(arg.name);
              if (!x) return {error: 3, position: arg.at};
              if (x.type !== 3) return {error: 2, position: arg.at};
              emitGet(x.slot);
              emitGet(x.lenSlot);
            } else {
              const r = compileNode(arg);
              if (r.error) return r;
              if (r.type !== want) return {error: 2, position: arg.at};
            }
          }
          const size = v.call_size(n.target) >>> 0;
          for (let k = 0; k < size; k++) code.push(v.call_byte(n.target, k) & 255);
          return {type: target.retType, at: n.at};
        }
        if (n.kind === 'bin') {
          const l = compileNode(n.left);
          if (l.error) return l;
          const r = compileNode(n.right);
          if (r.error) return r;
          const m = n.meaning;
          const side = v.op_side(m, l.type, r.type) >>> 0;
          if (side !== 0) {
            const token = side === 1 ? l.at : side === 2 ? r.at : n.opPos;
            return {error: 2, position: token};
          }
          const ty = v.op_type(m, l.type, r.type) >>> 0;
          if (!ty) return {error: 2, position: n.opPos};
          const size = v.ins_size(m) >>> 0;
          for (let k = 0; k < size; k++) code.push(v.ins_byte(m, 0, k) & 255);
          return {type: ty, at: l.at};
        }
        return {error: 1, position: n.at};
      }
      function parseAndCompile(lo, hi) {
        if (lo >= hi) return {error: 1, position: lo};
        pos = lo;
        let node;
        try {
          node = parseBin(lo, hi, 0);
        } catch (e) {
          return {error: 1, position: (e && typeof e.syntax === 'number') ? e.syntax : pos};
        }
        if (pos !== hi) return {error: 1, position: pos};
        return compileNode(node);
      }
      function compileStmt(i, e) {
        const k = symbols[i];
        if (k === 5) { // return
          const ce = v.expr_end(tG, tGLen, i + 1, e) >>> 0;
          const r = parseAndCompile(i + 1, ce);
          if (r.error) return r;
          if (r.type !== c.retType) return {error: 2, position: i + 1};
          code.push(0x0f);
          return {next: ce, returns: true};
        }
        if (k === 18) { // let name : type = expr
          const name = text(i + 1);
          const ty = symbols[i + 3] === 4 ? 1 : 2;
          if (currentHas(name)) return {error: 5, position: i + 1};
          const ce = v.expr_end(tG, tGLen, i + 5, e) >>> 0;
          const r = parseAndCompile(i + 5, ce);
          if (r.error) return r;
          if (r.type !== ty) return {error: 2, position: i + 5};
          const slot = nextSlot++;
          scopes[scopes.length - 1].set(name, {type: ty, slot, lenSlot: -1, ro: false});
          emitSet(slot);
          return {next: ce, returns: false};
        }
        if (k === 2 && symbols[i + 1] === 61) { // assignment
          const name = text(i);
          const x = lookup(name);
          if (!x) return {error: 3, position: i};
          if (x.ro) return {error: 7, position: i};
          if (x.type === 3) return {error: 2, position: i};
          const ce = v.expr_end(tG, tGLen, i + 2, e) >>> 0;
          const r = parseAndCompile(i + 2, ce);
          if (r.error) return r;
          if (r.type !== x.type) return {error: 2, position: i + 2};
          emitSet(x.slot);
          return {next: ce, returns: false};
        }
        if (k === 14) { // if
          const ce = v.expr_end(tG, tGLen, i + 1, e) >>> 0;
          const r = parseAndCompile(i + 1, ce);
          if (r.error) return r;
          if (r.type !== 2) return {error: 2, position: i + 1};
          const thenClose = v.match_brace(tG, tGLen, ce, e) >>> 0;
          code.push(0x04, 0x40);
          scopes.push(new Map());
          const thenRes = compileBlock(ce + 1, thenClose);
          scopes.pop();
          if (thenRes.error) return thenRes;
          let hasElse = false, elseReturns = false, next = thenClose + 1;
          if (symbols[thenClose + 1] === 15) {
            hasElse = true;
            const n = symbols[thenClose + 2];
            if (n === 123) {
              const elseClose = v.match_brace(tG, tGLen, thenClose + 2, e) >>> 0;
              code.push(0x05);
              scopes.push(new Map());
              const elseRes = compileBlock(thenClose + 3, elseClose);
              scopes.pop();
              if (elseRes.error) return elseRes;
              elseReturns = elseRes.returns;
              next = elseClose + 1;
            } else if (n === 14) {
              code.push(0x05);
              const nested = compileStmt(thenClose + 2, e);
              if (nested.error) return nested;
              elseReturns = nested.returns;
              next = nested.next;
            } else return {error: 1, position: thenClose + 2};
          }
          code.push(0x0b);
          return {next, returns: hasElse && thenRes.returns && elseReturns};
        }
        if (k === 16) { // for name in start..stop { body }
          const name = text(i + 1);
          const se = v.expr_end(tG, tGLen, i + 3, e) >>> 0;
          const ee = v.expr_end(tG, tGLen, se + 1, e) >>> 0;
          const r1 = parseAndCompile(i + 3, se);
          if (r1.error) return r1;
          if (r1.type !== 1) return {error: 2, position: i + 3};
          const r2 = parseAndCompile(se + 1, ee);
          if (r2.error) return r2;
          if (r2.type !== 1) return {error: 2, position: se + 1};
          const iv = nextSlot++;
          const endSlot = nextSlot++;
          emitSet(endSlot);
          emitSet(iv);
          code.push(0x02, 0x40, 0x03, 0x40);
          emitGet(iv);
          emitGet(endSlot);
          code.push(0x4f, 0x0d, 0x01);
          const bodyClose = v.match_brace(tG, tGLen, ee, e) >>> 0;
          scopes.push(new Map());
          scopes[scopes.length - 1].set(name, {type: 1, slot: iv, lenSlot: -1, ro: true});
          const br = compileBlock(ee + 1, bodyClose);
          scopes.pop();
          if (br.error) return br;
          emitGet(iv);
          code.push(0x41, 0x01, 0x6a);
          emitSet(iv);
          code.push(0x0c, 0x00, 0x0b, 0x0b);
          return {next: bodyClose + 1, returns: false};
        }
        return {error: 1, position: i};
      }
      function compileBlock(s, e) {
        let i = s, returned = false;
        while (i < e) {
          if (returned) return {error: 6, position: i};
          const res = compileStmt(i, e);
          if (res.error) return res;
          if (res.returns) returned = true;
          i = res.next;
        }
        return {returns: returned};
      }

      scopes.push(new Map());
      const res = compileBlock(c.start, c.bodyEnd);
      scopes.pop();
      if (res.error) return fail(res.error, res.position);
      if (!res.returns) return fail(6, c.bodyEnd);
      code.push(0x00);
      const extra = nextSlot - c.slots;
      const prefix = extra === 0 ? [0x00] : [0x01, ...uleb(extra), 0x7f];
      const body = [...prefix, ...code, 0x0b];
      const nameBytes = Buffer.from(bytes.subarray(starts[c.ds + 1], ends[c.ds + 1]));
      compiled.push({name: c.name, nameBytes, params: c.params.map(p => p.name),
        paramTypes: c.params.map(p => p.type), arity: c.params.length, slots: c.slots, body});
    }

    // 5. Link type/function/memory/export/code into one module (C's linker).
    const namesBytes = [], bodyBytes = [], meta = [];
    for (const f of compiled) {
      const no = namesBytes.length;
      for (const b of f.nameBytes) namesBytes.push(b);
      const bo = bodyBytes.length;
      for (const b of f.body) bodyBytes.push(b);
      meta.push(no, f.nameBytes.length, f.arity, f.slots, bo, f.body.length);
    }
    const np = put(namesBytes), bp2 = put(bodyBytes), mp2 = put(meta);
    const size = v.link_size(np[0], np[1], bp2[0], bp2[1], mp2[0], mp2[1], decls) >>> 0;
    const binary = Buffer.alloc(size);
    for (let i = 0; i < size; i++) {
      binary[i] = v.link_byte(np[0], np[1], bp2[0], bp2[1], mp2[0], mp2[1], decls, i) & 255;
    }
    const mod = new WebAssembly.Instance(new WebAssembly.Module(binary));
    const gm = mod.exports.memory;
    let gfree = 0;
    function gput(data) {
      const ptr = gfree;
      gfree += 4 * data.length;
      const grow = gfree - gm.buffer.byteLength;
      if (grow > 0) gm.grow(Math.ceil(grow / 65536));
      new Uint32Array(gm.buffer, ptr, data.length).set(data);
      return [ptr, data.length];
    }
    function wasmArgs(f, argv) {
      if (argv.length !== f.arity) throw Error('wrong arity');
      const out = [];
      for (let k = 0; k < f.arity; k++) {
        if (f.paramTypes[k] === 3) {
          const data = argv[k];
          if (!Array.isArray(data)) throw Error('buffer argument must be an array of u32');
          for (const value of data) {
            if (!Number.isInteger(value) || value < 0 || value > 0xffffffff) throw Error('buffer element out of u32 range');
          }
          const b = gput(data.map(value => value >>> 0));
          out.push(b[0], b[1]);
        } else out.push(argv[k]);
      }
      return out;
    }
    const values = xs.map(x => {
      let f = compiled[0], argv;
      if (x && typeof x === 'object' && !Array.isArray(x) && typeof x.fn === 'string') {
        f = compiled.find(g => g.name === x.fn);
        if (!f) throw Error('unknown function ' + x.fn);
        argv = x.args || [];
      } else argv = Array.isArray(x) ? x : [x];
      return mod.exports[f.name](...wasmArgs(f, argv)) >>> 0;
    });
    const functions = compiled.map(f => ({name: f.name, params: f.params, post: []}));
    return {tokens, name: compiled[0].name, functions,
      exports: [...compiled.map(f => f.name), 'memory'], binary: binary.toString('base64'), values};
  }
}
process.stdout.write(JSON.stringify(cases.map(run)));
