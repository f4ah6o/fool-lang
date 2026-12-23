// Orchestration only: marshal immutable arrays, schedule v0, serialize results.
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
  const depth = put(symbols.map((_, i) => v.depth_at(...t, start, i)));
  const tags = symbols.map((_, i) => v.node_tag(...t, start, i));
  const parents = put(tags.map((tag, i) => tag ? v.parent_at(...t, ...depth, start, i) : 0));
  const code = [], post = [];
  let pos = v.first_leaf(...t, start);
  for (let step = 0; pos < tags.length; step++) {
    if (step >= tags.length || !tags[pos]) throw Error('invalid traversal');
    const id = v.meaning(tags[pos]) >>> 0;
    const n = v.immediate(...args, pos, count) >>> 0;
    post.push([id, n]);
    for (let i = 0; i < v.ins_size(id); i++) {
      const b = v.ins_byte(id, n, i);
      if (b >>> 8) throw Error('unsupported instruction');
      code.push(b);
    }
    pos = v.next_post(...t, ...parents, pos);
  }
  if (post.length !== tags.filter(Boolean).length) throw Error('lost node');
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
  return {tokens, name, params, post, binary: binary.toString('base64'), values};
}
process.stdout.write(JSON.stringify(cases.map(run)));
