// Browser runtime for fool-lang Draft 12 Stage2 self-hosted compiler (ABI v2)
// + Experimental Capability Purity Inspector (ADR §13: program vs compiler profile).
// Speaks compile_v2(input_ptr, input_len, workspace_ptr, capacity, scratch_ptr, scratch_len)
// with zero imports, caller-owned disjoint 8-byte aligned regions, zero memory.grow
// inside the compiler, and optional dirty-scratch poisoning (0xA5 / 0xFF / random).

const PAGE_SIZE = 65536;
const HEADER_BYTES = 32;
const SENTINEL = 0xffffffff;

function align8(n) {
  return (n + 7) & ~7;
}

export async function sha256Hex(bytes) {
  const buf = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  const hash = await crypto.subtle.digest('SHA-256', buf);
  return Array.from(new Uint8Array(hash))
    .map((b) => b.toString(16).padStart(2, '0'))
    .join('');
}

// =========================================================================
// Draft 12 Experimental Capability Purity Inspector (Wasm opcode + call graph)
// Decodes emitted Wasm bodies, flags memory opcodes 0x28..0x40 (mload/mstore/
// memory.size/memory.grow), and propagates taint along `0x10 call` edges.
// Immune to function-name shadowing (e.g. `fn mload8(...)`).
// =========================================================================
const MEM_OPCODE_NAMES = Object.freeze({
  0x28: 'i32.load',
  0x2c: 'i32.load8_s',
  0x2d: 'i32.load8_u',
  0x36: 'i32.store',
  0x3a: 'i32.store8',
  0x3f: 'memory.size',
  0x40: 'memory.grow',
});

export function checkWasmPurity(wasmBytes) {
  const b = wasmBytes instanceof Uint8Array ? wasmBytes : new Uint8Array(wasmBytes);
  let pos = 8; // skip magic + version
  const readUleb = () => {
    let res = 0;
    let shift = 0;
    while (pos < b.length) {
      const byte = b[pos++];
      res |= (byte & 0x7f) << shift;
      if ((byte & 0x80) === 0) break;
      shift += 7;
    }
    return res >>> 0;
  };
  const skipSleb = () => {
    while (pos < b.length) {
      const byte = b[pos++];
      if ((byte & 0x80) === 0) break;
    }
  };

  let importedFuncs = 0;
  const exportsByFunc = new Map();
  const bodies = [];

  while (pos < b.length) {
    const sid = b[pos++];
    const size = readUleb();
    const end = pos + size;
    if (sid === 2) {
      const count = readUleb();
      for (let i = 0; i < count; i += 1) {
        pos += readUleb(); // mod
        pos += readUleb(); // name
        const kind = b[pos++];
        if (kind === 0) {
          importedFuncs += 1;
          readUleb();
        } else {
          pos = end;
          break;
        }
      }
    } else if (sid === 7) {
      const count = readUleb();
      for (let i = 0; i < count; i += 1) {
        const nlen = readUleb();
        const name = new TextDecoder().decode(b.slice(pos, pos + nlen));
        pos += nlen;
        const kind = b[pos++];
        const idx = readUleb();
        if (kind === 0) {
          exportsByFunc.set(idx, name);
        }
      }
    } else if (sid === 10) {
      const count = readUleb();
      for (let i = 0; i < count; i += 1) {
        const bodyLen = readUleb();
        const bodyEnd = pos + bodyLen;
        const localGroups = readUleb();
        for (let g = 0; g < localGroups; g += 1) {
          readUleb();
          pos += 1; // valtype
        }
        const directMemOps = [];
        const callees = [];
        while (pos < bodyEnd) {
          const op = b[pos++];
          if (op === 0x02 || op === 0x03 || op === 0x04) {
            pos += 1; // blocktype
          } else if (op === 0x0c || op === 0x0d || op === 0x20 || op === 0x21 || op === 0x22 || op === 0x23 || op === 0x24) {
            readUleb();
          } else if (op === 0x0e) {
            const n = readUleb();
            for (let t = 0; t <= n; t += 1) readUleb();
          } else if (op === 0x10) {
            callees.push(readUleb());
          } else if (op === 0x11) {
            readUleb();
            readUleb();
          } else if (op >= 0x28 && op <= 0x3e) {
            directMemOps.push(MEM_OPCODE_NAMES[op] ?? `0x${op.toString(16)}`);
            readUleb(); // align
            readUleb(); // offset
          } else if (op === 0x3f || op === 0x40) {
            directMemOps.push(MEM_OPCODE_NAMES[op] ?? `0x${op.toString(16)}`);
            pos += 1; // memidx
          } else if (op === 0x41 || op === 0x42) {
            skipSleb();
          } else if (op === 0x43) {
            pos += 4;
          } else if (op === 0x44) {
            pos += 8;
          }
        }
        bodies.push({
          funcIndex: importedFuncs + i,
          name: exportsByFunc.get(importedFuncs + i) ?? `func_${importedFuncs + i}`,
          exported: exportsByFunc.has(importedFuncs + i),
          directMemOps: [...new Set(directMemOps)],
          callees: [...new Set(callees)],
        });
        pos = bodyEnd;
      }
    }
    pos = end;
  }

  // Fixed-point taint propagation across call graph
  const tainted = new Set();
  for (const fn of bodies) {
    if (fn.directMemOps.length > 0) tainted.add(fn.funcIndex);
  }
  let changed = true;
  while (changed) {
    changed = false;
    for (const fn of bodies) {
      if (tainted.has(fn.funcIndex)) continue;
      if (fn.callees.some((c) => tainted.has(c))) {
        tainted.add(fn.funcIndex);
        changed = true;
      }
    }
  }

  const annotated = bodies.map((fn) => ({
    ...fn,
    tainted: tainted.has(fn.funcIndex),
    reason:
      fn.directMemOps.length > 0
        ? `direct memory ops: ${fn.directMemOps.join(', ')}`
        : tainted.has(fn.funcIndex)
          ? `transitive call taint -> ${fn.callees.filter((c) => tainted.has(c)).map((c) => exportsByFunc.get(c) ?? `func_${c}`).join(', ')}`
          : 'pure',
  }));

  const taintedExports = annotated.filter((fn) => fn.exported && fn.tainted);
  return {
    pure: taintedExports.length === 0,
    errorCode: taintedExports.length === 0 ? 0 : 8,
    functions: annotated,
    taintedExports,
  };
}

export class FoolWasmCompiler {
  constructor(wasmBytes, instance, sha256) {
    this.wasmBytes = wasmBytes;
    this.instance = instance;
    this.exports = instance.exports;
    this.memory = instance.exports.memory;
    this.sha256 = sha256;
    this.isAbiV2 = typeof this.exports.compile_v2 === 'function';
    this.highWaterBytes = this.memory.buffer.byteLength;
    this.compileCount = 0;
  }

  static async fromBytes(rawBytes) {
    const bytes = rawBytes instanceof Uint8Array ? rawBytes : new Uint8Array(rawBytes);
    if (bytes.length < 8 || bytes[0] !== 0x00 || bytes[1] !== 0x61 || bytes[2] !== 0x73 || bytes[3] !== 0x6d) {
      throw new Error('有効な WebAssembly モジュールではありません');
    }
    const [{ instance }, sha256] = await Promise.all([
      WebAssembly.instantiate(bytes, {}),
      sha256Hex(bytes),
    ]);
    return new FoolWasmCompiler(bytes, instance, sha256);
  }

  static async load(wasmUrl = './assets/stage2.wasm') {
    const res = await fetch(wasmUrl);
    if (!res.ok) {
      throw new Error(`stage2.wasm の取得に失敗 (${res.status})`);
    }
    const buf = await res.arrayBuffer();
    return FoolWasmCompiler.fromBytes(new Uint8Array(buf));
  }

  computeLayout(inputLen) {
    if (!this.isAbiV2) {
      return {
        inputPtr: 0,
        inputLen,
        workspacePtr: align8(inputLen),
        capacity: 0,
        scratchPtr: 0,
        scratchLen: 0,
        totalBytes: inputLen,
        overflow: false,
      };
    }
    const capacity = this.exports.workspace_required(inputLen) >>> 0;
    const scratchLen = this.exports.scratch_required(inputLen) >>> 0;
    if (capacity === SENTINEL || scratchLen === SENTINEL) {
      return { overflow: true, inputLen, capacity, scratchLen };
    }
    const inputPtr = 0;
    const workspacePtr = align8(inputLen);
    const scratchPtr = align8(workspacePtr + capacity);
    const totalBytes = scratchPtr + scratchLen;
    return {
      inputPtr,
      inputLen,
      workspacePtr,
      capacity,
      scratchPtr,
      scratchLen,
      totalBytes,
      overflow: false,
    };
  }

  _ensureMemory(neededBytes) {
    const curBytes = this.memory.buffer.byteLength;
    if (neededBytes <= curBytes) return 0;
    const deltaPages = Math.ceil((neededBytes - curBytes) / PAGE_SIZE);
    this.memory.grow(deltaPages);
    this.highWaterBytes = Math.max(this.highWaterBytes, this.memory.buffer.byteLength);
    return deltaPages;
  }

  _poisonScratch(scratchPtr, scratchLen, mode) {
    if (scratchLen === 0 || mode === 'clean') return;
    const mem = new Uint8Array(this.memory.buffer, scratchPtr, scratchLen);
    if (mode === '0xa5') {
      mem.fill(0xa5);
    } else if (mode === '0xff') {
      mem.fill(0xff);
    } else if (mode === 'random') {
      let s = 0x13579bdf;
      for (let i = 0; i < mem.length; i += 1) {
        s = (Math.imul(s, 1664525) + 1013904223) >>> 0;
        mem[i] = s >>> 24;
      }
    }
  }

  async compile(sourceText, { scratchMode = 'clean', capacityOverride = null } = {}) {
    const srcBytes = new TextEncoder().encode(sourceText);
    const L = srcBytes.length;

    if (!this.isAbiV2) {
      const t0 = performance.now();
      this._ensureMemory(L + 65536);
      new Uint8Array(this.memory.buffer, 0, L).set(srcBytes);
      const status = this.exports.compile(0, L) >>> 0;
      const elapsedMs = performance.now() - t0;
      if (status !== 0) {
        return {
          ok: false,
          status,
          abi: 'v1',
          elapsedMs,
          error: `コンパイル失敗 (legacy status=${status})`,
        };
      }
      const ptr = this.exports.result_ptr() >>> 0;
      const len = this.exports.result_len() >>> 0;
      const wasmBytes = new Uint8Array(this.memory.buffer.slice(ptr, ptr + len));
      const hash = await sha256Hex(wasmBytes);
      return { ok: true, status: 0, abi: 'v1', wasmBytes, sha256: hash, elapsedMs, purity: checkWasmPurity(wasmBytes) };
    }

    const layout = this.computeLayout(L);
    if (layout.overflow) {
      return {
        ok: false,
        status: 3,
        abi: 'v2',
        error: `ソース長 (${L} bytes) が MAX_SOURCE_BYTES (4 MiB) を超えています。`,
        layout,
      };
    }

    if (capacityOverride !== null && capacityOverride >= 0) {
      layout.capacity = capacityOverride;
      layout.scratchPtr = align8(layout.workspacePtr + layout.capacity);
      layout.totalBytes = layout.scratchPtr + layout.scratchLen;
    }

    const hostGrewPages = this._ensureMemory(layout.totalBytes);
    if (L > 0) {
      new Uint8Array(this.memory.buffer, layout.inputPtr, L).set(srcBytes);
    }
    this._poisonScratch(layout.scratchPtr, layout.scratchLen, scratchMode);

    const pagesBeforeCall = this.memory.buffer.byteLength / PAGE_SIZE;
    const t0 = performance.now();
    const status =
      this.exports.compile_v2(
        layout.inputPtr,
        L,
        layout.workspacePtr,
        layout.capacity,
        layout.scratchPtr,
        layout.scratchLen
      ) >>> 0;
    const elapsedMs = performance.now() - t0;
    const pagesAfterCall = this.memory.buffer.byteLength / PAGE_SIZE;
    const compilerGrewPages = pagesAfterCall - pagesBeforeCall;
    this.compileCount += 1;

    if (status !== 0) {
      const errCode = this.exports.result_error(layout.workspacePtr) >>> 0;
      const errPos = this.exports.result_position(layout.workspacePtr) >>> 0;
      const statusName =
        status === 1 ? 'CAPACITY_TOO_SMALL' : status === 2 ? 'SOURCE_REJECTED' : 'INVALID_REQUEST';
      return {
        ok: false,
        status,
        statusName,
        abi: 'v2',
        errCode,
        errPos,
        elapsedMs,
        layout,
        scratchMode,
        hostGrewPages,
        pagesBeforeCall,
        pagesAfterCall,
        compilerGrewPages,
        error: `${statusName} (status=${status}, err=${errCode}, pos=${errPos})`,
      };
    }

    const outLen = this.exports.result_len(layout.workspacePtr) >>> 0;
    const outStart = layout.workspacePtr + HEADER_BYTES;
    const wasmBytes = new Uint8Array(
      this.memory.buffer.slice(outStart, outStart + outLen)
    );
    const hash = await sha256Hex(wasmBytes);
    const purity = checkWasmPurity(wasmBytes);

    return {
      ok: true,
      status: 0,
      abi: 'v2',
      wasmBytes,
      sha256: hash,
      elapsedMs,
      layout,
      scratchMode,
      hostGrewPages,
      pagesBeforeCall,
      pagesAfterCall,
      compilerGrewPages,
      purity,
    };
  }

  async runPurityStressTest(sourceText) {
    const modes = ['clean', '0xa5', '0xff', 'random'];
    const runs = [];
    for (const mode of modes) {
      const r = await this.compile(sourceText, { scratchMode: mode });
      runs.push(r);
    }
    const allOk = runs.every((r) => r.ok);
    const firstHash = runs[0]?.sha256 ?? null;
    const bitIdentical = allOk && runs.every((r) => r.sha256 === firstHash);
    const zeroCompilerGrowth = runs.every((r) => r.compilerGrewPages === 0);
    const zeroReuseGrowth = runs.slice(1).every((r) => r.hostGrewPages === 0);
    return {
      allOk,
      bitIdentical,
      zeroCompilerGrowth,
      zeroReuseGrowth,
      runs,
    };
  }
}
