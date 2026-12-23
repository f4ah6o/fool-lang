// Orchestration only: marshal immutable arrays, schedule v0, serialize results.
// Statements are walked here in source order; every syntactic, type and
// control-flow decision is made by an export of the compiler Wasm.
import { readFileSync } from 'node:fs';
const { wasm, cases } = JSON.parse(readFileSync(0, 'utf8'));
const { instance } = await WebAssembly.instantiate(Buffer.from(wasm, 'base64'));
const v = instance.exports;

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
  const args = [...src, ...put(starts), ...put(ends), ...t];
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
process.stdout.write(JSON.stringify(cases.map(run)));
