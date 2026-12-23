// Browser runtime for fool-lang Draft 11 Stage2 self-hosted compiler (ABI v2).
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

  static async load(wasmUrl = './assets/stage2.wasm') {
    const res = await fetch(wasmUrl);
    if (!res.ok) {
      throw new Error(`stage2.wasm の取得に失敗 (${res.status})`);
    }
    const buf = await res.arrayBuffer();
    const bytes = new Uint8Array(buf);
    if (bytes.length < 8 || bytes[0] !== 0x00 || bytes[1] !== 0x61 || bytes[2] !== 0x73 || bytes[3] !== 0x6d) {
      throw new Error('stage2.wasm が有効な WebAssembly モジュールではありません');
    }
    const [{ instance }, sha256] = await Promise.all([
      WebAssembly.instantiate(bytes, {}),
      sha256Hex(bytes),
    ]);
    return new FoolWasmCompiler(bytes, instance, sha256);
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
      // Legacy Draft 10 fallback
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
      return { ok: true, status: 0, abi: 'v1', wasmBytes, sha256: hash, elapsedMs };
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
