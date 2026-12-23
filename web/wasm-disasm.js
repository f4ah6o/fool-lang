// Lightweight zero-dependency WebAssembly 1.0 binary inspector & WAT-style disassembler.

const SECTION_NAMES = Object.freeze({
  0: 'custom',
  1: 'type',
  2: 'import',
  3: 'function',
  4: 'table',
  5: 'memory',
  6: 'global',
  7: 'export',
  8: 'start',
  9: 'element',
  10: 'code',
  11: 'data',
});

const VAL_TYPES = Object.freeze({
  0x7f: 'i32',
  0x7e: 'i64',
  0x7d: 'f32',
  0x7c: 'f64',
});

const EXPORT_KINDS = Object.freeze({
  0: 'func',
  1: 'table',
  2: 'memory',
  3: 'global',
});

const SIMPLE_OPS = Object.freeze({
  0x00: 'unreachable',
  0x01: 'nop',
  0x05: 'else',
  0x0b: 'end',
  0x0f: 'return',
  0x1a: 'drop',
  0x1b: 'select',
  0x45: 'i32.eqz',
  0x46: 'i32.eq',
  0x47: 'i32.ne',
  0x48: 'i32.lt_s',
  0x49: 'i32.lt_u',
  0x4a: 'i32.gt_s',
  0x4b: 'i32.gt_u',
  0x4c: 'i32.le_s',
  0x4d: 'i32.le_u',
  0x4e: 'i32.ge_s',
  0x4f: 'i32.ge_u',
  0x6a: 'i32.add',
  0x6b: 'i32.sub',
  0x6c: 'i32.mul',
  0x6d: 'i32.div_s',
  0x6e: 'i32.div_u',
  0x6f: 'i32.rem_s',
  0x70: 'i32.rem_u',
  0x71: 'i32.and',
  0x72: 'i32.or',
  0x73: 'i32.xor',
  0x74: 'i32.shl',
  0x75: 'i32.shr_s',
  0x76: 'i32.shr_u',
});

const MEM_OPS = Object.freeze({
  0x28: 'i32.load',
  0x2c: 'i32.load8_s',
  0x2d: 'i32.load8_u',
  0x2e: 'i32.load16_s',
  0x2f: 'i32.load16_u',
  0x36: 'i32.store',
  0x3a: 'i32.store8',
  0x3b: 'i32.store16',
});

class Reader {
  constructor(bytes, start = 0, end = bytes.length) {
    this.bytes = bytes;
    this.pos = start;
    this.end = end;
  }
  get remaining() {
    return this.end - this.pos;
  }
  u8() {
    if (this.pos >= this.end) throw new Error('Unexpected EOF in Wasm binary');
    return this.bytes[this.pos++];
  }
  slice(n) {
    const out = this.bytes.subarray(this.pos, this.pos + n);
    this.pos += n;
    return out;
  }
  uleb32() {
    let result = 0;
    let shift = 0;
    while (true) {
      const byte = this.u8();
      result |= (byte & 0x7f) << shift;
      if ((byte & 0x80) === 0) return result >>> 0;
      shift += 7;
    }
  }
  sleb32() {
    let result = 0;
    let shift = 0;
    let byte;
    while (true) {
      byte = this.u8();
      result |= (byte & 0x7f) << shift;
      shift += 7;
      if ((byte & 0x80) === 0) break;
    }
    if (shift < 32 && (byte & 0x40) !== 0) {
      result |= ~0 << shift;
    }
    return result | 0;
  }
  name() {
    const len = this.uleb32();
    return new TextDecoder('utf-8').decode(this.slice(len));
  }
}

export function inspectWasm(wasmBytes) {
  const bytes = wasmBytes instanceof Uint8Array ? wasmBytes : new Uint8Array(wasmBytes);
  const r = new Reader(bytes);
  if (
    bytes.length < 8 ||
    bytes[0] !== 0x00 ||
    bytes[1] !== 0x61 ||
    bytes[2] !== 0x73 ||
    bytes[3] !== 0x6d
  ) {
    throw new Error('Invalid Wasm magic header');
  }
  r.pos = 8;

  const sections = [];
  const types = [];
  const funcTypeIndices = [];
  const exports = [];
  const memories = [];
  const bodies = [];

  while (r.remaining > 0) {
    const secStart = r.pos;
    const id = r.u8();
    const size = r.uleb32();
    const payloadStart = r.pos;
    const payloadEnd = payloadStart + size;
    sections.push({
      id,
      name: SECTION_NAMES[id] ?? `section_${id}`,
      offset: secStart,
      size: payloadEnd - secStart,
      payloadSize: size,
    });

    const sr = new Reader(bytes, payloadStart, payloadEnd);
    if (id === 1) {
      const count = sr.uleb32();
      for (let i = 0; i < count; i += 1) {
        const form = sr.u8();
        if (form !== 0x60) break;
        const pCount = sr.uleb32();
        const params = [];
        for (let p = 0; p < pCount; p += 1) params.push(VAL_TYPES[sr.u8()] ?? '?');
        const rCount = sr.uleb32();
        const results = [];
        for (let k = 0; k < rCount; k += 1) results.push(VAL_TYPES[sr.u8()] ?? '?');
        types.push({ params, results });
      }
    } else if (id === 3) {
      const count = sr.uleb32();
      for (let i = 0; i < count; i += 1) funcTypeIndices.push(sr.uleb32());
    } else if (id === 5) {
      const count = sr.uleb32();
      for (let i = 0; i < count; i += 1) {
        const flags = sr.u8();
        const min = sr.uleb32();
        const max = (flags & 1) ? sr.uleb32() : null;
        memories.push({ min, max });
      }
    } else if (id === 7) {
      const count = sr.uleb32();
      for (let i = 0; i < count; i += 1) {
        const name = sr.name();
        const kind = EXPORT_KINDS[sr.u8()] ?? 'unknown';
        const index = sr.uleb32();
        exports.push({ name, kind, index });
      }
    } else if (id === 10) {
      const count = sr.uleb32();
      for (let i = 0; i < count; i += 1) {
        const bodyLen = sr.uleb32();
        const bodyStart = sr.pos;
        const bodyEnd = bodyStart + bodyLen;
        bodies.push({ offset: bodyStart, size: bodyLen, end: bodyEnd });
        sr.pos = bodyEnd;
      }
    }
    r.pos = payloadEnd;
  }

  const funcNames = new Map();
  for (const exp of exports) {
    if (exp.kind === 'func') funcNames.set(exp.index, exp.name);
  }

  const exportedFunctions = exports
    .filter((e) => e.kind === 'func')
    .map((e) => {
      const typeIdx = funcTypeIndices[e.index];
      const sig = types[typeIdx] ?? { params: [], results: [] };
      return {
        name: e.name,
        index: e.index,
        params: sig.params,
        results: sig.results,
      };
    });

  return {
    byteLength: bytes.length,
    sections,
    types,
    funcTypeIndices,
    memories,
    exports,
    exportedFunctions,
    bodies,
    wat: formatWat(bytes, types, funcTypeIndices, memories, exports, bodies, funcNames),
  };
}

function disassembleBody(bytes, start, end, funcNames) {
  const r = new Reader(bytes, start, end);
  const localGroups = r.uleb32();
  const locals = [];
  for (let i = 0; i < localGroups; i += 1) {
    const count = r.uleb32();
    const ty = VAL_TYPES[r.u8()] ?? '?';
    locals.push({ count, ty });
  }

  const lines = [];
  let indent = 2;
  const maxLines = 400;

  while (r.remaining > 0 && lines.length < maxLines) {
    const op = r.u8();
    if (op === 0x0b || op === 0x05) indent = Math.max(1, indent - 1);
    const pad = '  '.repeat(indent);

    if (op === 0x02 || op === 0x03 || op === 0x04) {
      const kw = op === 0x02 ? 'block' : op === 0x03 ? 'loop' : 'if';
      const bt = r.u8();
      const btStr = bt === 0x40 ? '' : ` (result ${VAL_TYPES[bt] ?? `0x${bt.toString(16)}`})`;
      lines.push(`${pad}${kw}${btStr}`);
      indent += 1;
    } else if (op === 0x05) {
      lines.push(`${pad}else`);
      indent += 1;
    } else if (op === 0x0b) {
      if (r.remaining > 0) lines.push(`${pad}end`);
    } else if (op === 0x0c || op === 0x0d) {
      const depth = r.uleb32();
      lines.push(`${pad}${op === 0x0c ? 'br' : 'br_if'} ${depth}`);
    } else if (op === 0x10) {
      const idx = r.uleb32();
      const target = funcNames.has(idx) ? `$${funcNames.get(idx)}` : `${idx}`;
      lines.push(`${pad}call ${target}`);
    } else if (op === 0x20 || op === 0x21 || op === 0x22) {
      const idx = r.uleb32();
      const kw = op === 0x20 ? 'local.get' : op === 0x21 ? 'local.set' : 'local.tee';
      lines.push(`${pad}${kw} ${idx}`);
    } else if (op === 0x3f || op === 0x40) {
      r.u8(); // memory index 0
      lines.push(`${pad}${op === 0x3f ? 'memory.size' : 'memory.grow'}`);
    } else if (op === 0x41) {
      const val = r.sleb32();
      const u32 = val >>> 0;
      const hint = val < 0 ? ` ;; u32=${u32}` : '';
      lines.push(`${pad}i32.const ${val}${hint}`);
    } else if (MEM_OPS[op]) {
      const align = r.uleb32();
      const offset = r.uleb32();
      const offStr = offset ? ` offset=${offset}` : '';
      const alignStr = align ? ` align=${1 << align}` : '';
      lines.push(`${pad}${MEM_OPS[op]}${offStr}${alignStr}`);
    } else if (SIMPLE_OPS[op]) {
      lines.push(`${pad}${SIMPLE_OPS[op]}`);
    } else {
      lines.push(`${pad};; opcode 0x${op.toString(16).padStart(2, '0')}`);
    }
  }
  if (r.remaining > 0) {
    lines.push(`    ;; ... (${r.remaining} more bytes truncated for display)`);
  }
  return { locals, lines };
}

function formatWat(bytes, types, funcTypeIndices, memories, exports, bodies, funcNames) {
  const out = ['(module'];
  for (let i = 0; i < memories.length; i += 1) {
    const m = memories[i];
    const exp = exports.find((e) => e.kind === 'memory' && e.index === i);
    const expStr = exp ? ` (export "${exp.name}")` : '';
    const maxStr = m.max != null ? ` ${m.max}` : '';
    out.push(`  (memory${expStr} ${m.min}${maxStr})`);
  }

  const maxFuncs = 32;
  const shown = Math.min(bodies.length, maxFuncs);
  for (let i = 0; i < shown; i += 1) {
    const sig = types[funcTypeIndices[i]] ?? { params: [], results: [] };
    const name = funcNames.get(i);
    const nameStr = name ? ` $${name}` : ` $func_${i}`;
    const expStr = name ? ` (export "${name}")` : '';
    const pStr = sig.params.map((p) => ` (param ${p})`).join('');
    const rStr = sig.results.map((r) => ` (result ${r})`).join('');
    out.push(`  (func${nameStr}${expStr}${pStr}${rStr}`);
    const { locals, lines } = disassembleBody(bytes, bodies[i].offset, bodies[i].end, funcNames);
    if (locals.length > 0) {
      const locStr = locals
        .map((g) => Array(g.count).fill(g.ty).join(' '))
        .join(' ');
      out.push(`    (local ${locStr})`);
    }
    for (const line of lines) out.push(line);
    out.push('  )');
  }
  if (bodies.length > maxFuncs) {
    out.push(`  ;; ... (${bodies.length - maxFuncs} more functions omitted)`);
  }
  out.push(')');
  return out.join('\n');
}

export function formatHexDump(bytes, maxBytes = 1024) {
  const data = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  const limit = Math.min(data.length, maxBytes);
  const lines = [];
  for (let off = 0; off < limit; off += 16) {
    const addr = off.toString(16).padStart(6, '0');
    const hexParts = [];
    let ascii = '';
    for (let i = 0; i < 16; i += 1) {
      if (off + i < limit) {
        const b = data[off + i];
        hexParts.push(b.toString(16).padStart(2, '0'));
        ascii += b >= 32 && b <= 126 ? String.fromCharCode(b) : '.';
      } else {
        hexParts.push('  ');
      }
      if (i === 7) hexParts.push('');
    }
    lines.push(`${addr}: ${hexParts.join(' ')}  |${ascii}|`);
  }
  if (data.length > maxBytes) {
    lines.push(`... (${data.length - maxBytes} more bytes; total ${data.length} bytes)`);
  }
  return lines.join('\n');
}
