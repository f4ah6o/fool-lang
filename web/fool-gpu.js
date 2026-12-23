// Browser WebGPU compiler engine for fool-lang.
// Executes the exact WGSL compute shaders exported from gpu/compiler/wgsl.py and
// gpu/compiler/wasm_wgsl.py directly on navigator.gpu, including full GPU-side
// Wasm module framing (magic/version, sections, exports, bodies, end).

const ERROR_CODES = Object.freeze({
  1: 'E0001 (syntax)',
  2: 'E0002 (type)',
  3: 'E0003 (name)',
  4: 'E0004 (u32 overflow)',
  5: 'E0005 (duplicate function)',
});

function nextPow2(n) {
  let p = 1;
  while (p < n) p <<= 1;
  return p;
}

function scanSteps(n) {
  const steps = [];
  let off = 1;
  while (off < n) {
    steps.push(off);
    off <<= 1;
  }
  return steps;
}

function scanU32Shader(offset) {
  return `
@group(0) @binding(0) var<storage, read> inp: array<u32>;
@group(0) @binding(1) var<storage, read_write> outp: array<u32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let i = gid.x;
  if (i >= arrayLength(&inp)) { return; }
  var v = inp[i];
  if (i >= ${offset}u) { v = v + inp[i - ${offset}u]; }
  outp[i] = v;
}
`;
}

function scanI32Shader(offset) {
  return `
@group(0) @binding(0) var<storage, read> inp: array<i32>;
@group(0) @binding(1) var<storage, read_write> outp: array<i32>;

@compute @workgroup_size(64)
fn main(@builtin(global_invocation_id) gid: vec3<u32>) {
  let i = gid.x;
  if (i >= arrayLength(&inp)) { return; }
  var v = inp[i];
  if (i >= ${offset}u) { v = v + inp[i - ${offset}u]; }
  outp[i] = v;
}
`;
}

function decodePrefixIR(rows) {
  const frames = [];
  let root = null;
  let i = 0;
  while (i < rows.length) {
    const [kind, sem, ty, val] = rows[i];
    i += 1;
    let obj;
    let arity = 0;
    if (kind === 0) {
      obj = ['lit', ty, val];
    } else if (kind === 1) {
      obj = ['arg', ty, val];
    } else if (kind === 2) {
      obj = [sem === 1 ? '+' : sem === 2 ? '*' : `op_${sem}`, ty];
      arity = 2;
    } else {
      throw new Error(`Unknown GPU IR node kind: ${kind}`);
    }
    if (frames.length > 0) {
      frames[frames.length - 1].obj.push(obj);
      frames[frames.length - 1].rem -= 1;
    } else {
      root = obj;
    }
    if (arity > 0) {
      frames.push({ obj, rem: arity });
    } else {
      while (frames.length > 0 && frames[frames.length - 1].rem === 0) {
        frames.pop();
      }
    }
  }
  return root;
}

export class BrowserGpuCompiler {
  constructor(device, adapterInfo, bundle) {
    this.device = device;
    this.adapterInfo = adapterInfo;
    this.bundle = bundle;
    this.wg = bundle.workgroup_size || 64;
    this.c = bundle.constants;
    this.shaders = bundle.shaders;
    this.pipelines = new Map();
    this.opcodeTableBuf = this._uploadU32(new Uint32Array(bundle.opcode_table));
  }

  static async create(shaderBundle) {
    if (!navigator.gpu) {
      throw new Error('このブラウザは WebGPU (navigator.gpu) に対応していません。');
    }
    let adapter = await navigator.gpu.requestAdapter({ powerPreference: 'high-performance' });
    if (!adapter) {
      adapter = await navigator.gpu.requestAdapter();
    }
    if (!adapter) {
      throw new Error('利用可能な WebGPU アダプタが見つかりませんでした。');
    }
    const REQUIRED_STORAGE_BUFFERS = 15;
    const supportedStorageBuffers = adapter.limits?.maxStorageBuffersPerShaderStage ?? 8;
    if (supportedStorageBuffers < REQUIRED_STORAGE_BUFFERS) {
      throw new Error(
        `この WebGPU アダプタの maxStorageBuffersPerShaderStage は ${supportedStorageBuffers} です`
        + `（parse / typecheck シェーダには ${REQUIRED_STORAGE_BUFFERS} 以上が必要です）。`,
      );
    }
    const device = await adapter.requestDevice({
      label: 'fool-gpu-compiler',
      requiredLimits: {
        maxStorageBuffersPerShaderStage: REQUIRED_STORAGE_BUFFERS,
      },
    });
    const rawInfo = adapter.info || (adapter.requestAdapterInfo ? await adapter.requestAdapterInfo() : {});
    const adapterInfo = {
      vendor: rawInfo.vendor || 'unknown',
      architecture: rawInfo.architecture || 'unknown',
      device: rawInfo.device || 'unknown',
      description: rawInfo.description || '',
      maxStorageBuffersPerShaderStage: device.limits?.maxStorageBuffersPerShaderStage ?? REQUIRED_STORAGE_BUFFERS,
    };
    return new BrowserGpuCompiler(device, adapterInfo, shaderBundle);
  }

  _storage(nbytes) {
    const size = Math.max(4, Math.ceil(nbytes / 4) * 4);
    return this.device.createBuffer({
      size,
      usage: GPUBufferUsage.STORAGE | GPUBufferUsage.COPY_SRC | GPUBufferUsage.COPY_DST,
    });
  }

  _uploadU32(arr) {
    const data = arr.length > 0 ? arr : new Uint32Array(1);
    const buf = this.device.createBuffer({
      size: Math.max(4, data.byteLength),
      usage: GPUBufferUsage.STORAGE | GPUBufferUsage.COPY_SRC | GPUBufferUsage.COPY_DST,
    });
    this.device.queue.writeBuffer(buf, 0, data);
    return buf;
  }

  _pipeline(key, code, bindings) {
    let cached = this.pipelines.get(key);
    if (cached) return cached;
    const module = this.device.createShaderModule({ code, label: key });
    const entries = bindings.map((access, i) => ({
      binding: i,
      visibility: GPUShaderStage.COMPUTE,
      buffer: { type: access === 'ro' ? 'read-only-storage' : 'storage' },
    }));
    const bgl = this.device.createBindGroupLayout({ entries, label: `${key}.bgl` });
    const layout = this.device.createPipelineLayout({ bindGroupLayouts: [bgl] });
    const pipeline = this.device.createComputePipeline({
      layout,
      compute: { module, entryPoint: 'main' },
      label: key,
    });
    cached = { pipeline, bgl };
    this.pipelines.set(key, cached);
    return cached;
  }

  _encode(cp, key, code, bindings, buffers, count) {
    if (count <= 0) return;
    const { pipeline, bgl } = this._pipeline(key, code, bindings);
    const bg = this.device.createBindGroup({
      layout: bgl,
      entries: buffers.map((buffer, i) => ({
        binding: i,
        resource: { buffer, offset: 0, size: buffer.size },
      })),
    });
    cp.setPipeline(pipeline);
    cp.setBindGroup(0, bg);
    cp.dispatchWorkgroups(Math.ceil(count / this.wg));
  }

  async _readU32(buf, offsetBytes, count) {
    if (count <= 0) return new Uint32Array(0);
    const byteLength = count * 4;
    const staging = this.device.createBuffer({
      size: byteLength,
      usage: GPUBufferUsage.COPY_DST | GPUBufferUsage.MAP_READ,
    });
    const enc = this.device.createCommandEncoder();
    enc.copyBufferToBuffer(buf, offsetBytes, staging, 0, byteLength);
    this.device.queue.submit([enc.finish()]);
    await staging.mapAsync(GPUMapMode.READ);
    const copy = new Uint32Array(staging.getMappedRange()).slice();
    staging.unmap();
    staging.destroy();
    return copy;
  }

  async compile(sourceText, { flippedPrecedence = false } = {}) {
    const t0 = performance.now();
    const raw = new TextEncoder().encode(sourceText);
    const L = raw.length;
    const N = nextPow2(Math.max(1, L));
    const Tmax = Math.max(1, L);
    const C = this.c;

    // Rules table: standard (+ prec 10, * prec 20) vs flipped (+ prec 20, * prec 10).
    const opsRows = flippedPrecedence
      ? [43, 20, 0, 1, 42, 10, 0, 2]
      : this.bundle.rules.ops.flat();
    const typesRows = this.bundle.rules.types.flat();

    const opsBuf = this._uploadU32(new Uint32Array(opsRows));
    const typesBuf = this._uploadU32(new Uint32Array(typesRows));

    const srcWords = new Uint32Array(N);
    for (let i = 0; i < L; i += 1) srcWords[i] = raw[i];
    const srcBuf = this._uploadU32(srcWords);
    const metaBuf = this._uploadU32(new Uint32Array([0, 0, L, 0, 0, 0, 0, 0]));

    const scanA = this._storage(N * 4);
    const scanB = this._storage(N * 4);
    const byteKind = this._storage(N * 4);
    const byteLen = this._storage(N * 4);
    const tokKind = this._storage(Tmax * 4);
    const tokStart = this._storage(Tmax * 4);
    const tokEnd = this._storage(Tmax * 4);
    const depthA = this._storage(Tmax * 4);
    const depthB = this._storage(Tmax * 4);
    const depthBefore = this._storage(Tmax * 4);
    const braceA = this._storage(Tmax * 4);
    const braceB = this._storage(Tmax * 4);
    const fnA = this._storage(Tmax * 4);
    const fnB = this._storage(Tmax * 4);
    const funcStarts = this._storage(Tmax * 4);

    let dispatches = 0;
    const toDestroy = [
      opsBuf, typesBuf, srcBuf, metaBuf,
      scanA, scanB, byteKind, byteLen,
      tokKind, tokStart, tokEnd, depthA, depthB, depthBefore,
      braceA, braceB, fnA, fnB, funcStarts,
    ];

    try {
      // ---- Phase 1: tokenize, scans, function boundary discovery ----
      this.device.pushErrorScope('validation');
      let enc = this.device.createCommandEncoder({ label: 'phase1' });
      let cp = enc.beginComputePass();
      this._encode(
        cp, 'tokenize', this.shaders.tokenize,
        ['ro', 'ro', 'rw', 'rw', 'rw', 'ro'],
        [srcBuf, opsBuf, scanA, byteKind, byteLen, metaBuf], N,
      );
      dispatches += 1;

      let cur = scanA;
      let other = scanB;
      for (const off of scanSteps(N)) {
        this._encode(cp, `scan_u32_${off}`, scanU32Shader(off), ['ro', 'rw'], [cur, other], N);
        [cur, other] = [other, cur];
        dispatches += 1;
      }

      this._encode(
        cp, 'scatter_tokens', this.shaders.scatter_tokens,
        ['ro', 'ro', 'ro', 'ro', 'rw', 'rw', 'rw', 'rw', 'rw'],
        [srcBuf, byteKind, byteLen, cur, tokKind, tokStart, tokEnd, depthA, metaBuf], N,
      );
      dispatches += 1;

      let dcur = depthA;
      let dother = depthB;
      for (const off of scanSteps(Tmax)) {
        this._encode(cp, `scan_i32_${off}`, scanI32Shader(off), ['ro', 'rw'], [dcur, dother], Tmax);
        [dcur, dother] = [dother, dcur];
        dispatches += 1;
      }

      this._encode(
        cp, 'depth_finalize', this.shaders.depth_finalize,
        ['ro', 'ro', 'ro', 'ro', 'ro', 'rw', 'ro'],
        [srcBuf, tokKind, tokStart, tokEnd, dcur, depthBefore, metaBuf], Tmax,
      );
      dispatches += 1;

      this._encode(
        cp, 'init_brace', this.shaders.init_brace,
        ['ro', 'ro', 'ro', 'ro', 'rw', 'ro'],
        [srcBuf, tokKind, tokStart, tokEnd, braceA, metaBuf], Tmax,
      );
      dispatches += 1;

      let bcur = braceA;
      let bother = braceB;
      for (const off of scanSteps(Tmax)) {
        this._encode(cp, `scan_i32_${off}`, scanI32Shader(off), ['ro', 'rw'], [bcur, bother], Tmax);
        [bcur, bother] = [bother, bcur];
        dispatches += 1;
      }

      this._encode(
        cp, 'mark_fn', this.shaders.mark_fn,
        ['ro', 'ro', 'ro', 'ro', 'rw', 'ro', 'ro'],
        [srcBuf, tokKind, tokStart, tokEnd, fnA, metaBuf, bcur], Tmax,
      );
      dispatches += 1;

      let fcur = fnA;
      let fother = fnB;
      for (const off of scanSteps(Tmax)) {
        this._encode(cp, `scan_u32_${off}`, scanU32Shader(off), ['ro', 'rw'], [fcur, fother], Tmax);
        [fcur, fother] = [fother, fcur];
        dispatches += 1;
      }

      this._encode(
        cp, 'scatter_fn', this.shaders.scatter_fn,
        ['ro', 'ro', 'ro', 'ro', 'ro', 'rw', 'rw'],
        [srcBuf, tokKind, tokStart, tokEnd, fcur, funcStarts, metaBuf], Tmax,
      );
      dispatches += 1;
      cp.end();
      this.device.queue.submit([enc.finish()]);
      const phase1Err = await this.device.popErrorScope();
      if (phase1Err) {
        throw new Error(`WebGPU Phase 1 validation error: ${phase1Err.message}`);
      }

      const metaVals = await this._readU32(metaBuf, 0, 8);
      const T = metaVals[0];
      const Fgpu = metaVals[1];
      if (T === 0) {
        return {
          status: 'empty',
          ok: false,
          tokenCount: 0,
          functionCount: 0,
          dispatches,
          diagnostics: [],
          ir: [],
          module: null,
          adapter: this.adapterInfo,
          elapsedMs: performance.now() - t0,
        };
      }

      const starts = Fgpu > 0 ? Array.from(await this._readU32(funcStarts, 0, Fgpu)) : [];
      const Feff = Fgpu === 0 ? 1 : Fgpu;
      const regions = [];
      if (Fgpu === 0) {
        regions.push([0, T]);
      } else {
        for (let f = 0; f < Feff; f += 1) {
          regions.push([f === 0 ? 0 : starts[f], f + 1 < Feff ? starts[f + 1] : T]);
        }
      }

      const fStartBuf = this._uploadU32(new Uint32Array(regions.map((r) => r[0])));
      const fEndBuf = this._uploadU32(new Uint32Array(regions.map((r) => r[1])));
      const nodesBuf = this._storage(T * C.NODE_SIZE);
      const valstackBuf = this._storage(T * 4);
      const opstackBuf = this._storage(T * 4);
      const stateBuf = this._storage(Feff * C.STATE_FIELDS * 4);
      const diagsBuf = this._storage(T * C.DIAG_SIZE);
      const fResultBuf = this._storage(Feff * C.FRESULT_FIELDS * 4);
      const irNodesBuf = this._storage(T * C.IRNODE_SIZE);
      toDestroy.push(
        fStartBuf, fEndBuf, nodesBuf, valstackBuf, opstackBuf,
        stateBuf, diagsBuf, fResultBuf, irNodesBuf,
      );

      // ---- Phase 2: parse, emit prefix IR, typecheck ----
      this.device.pushErrorScope('validation');
      enc = this.device.createCommandEncoder({ label: 'phase2' });
      cp = enc.beginComputePass();
      this._encode(
        cp, 'parse', this.shaders.parse,
        ['ro', 'ro', 'ro', 'ro', 'ro', 'ro', 'ro', 'ro', 'rw', 'rw', 'rw', 'rw', 'rw', 'rw', 'ro'],
        [srcBuf, tokKind, tokStart, tokEnd, opsBuf, typesBuf, fStartBuf, fEndBuf,
          nodesBuf, valstackBuf, opstackBuf, stateBuf, diagsBuf, fResultBuf, metaBuf],
        Feff,
      );
      dispatches += 1;

      this._encode(
        cp, 'emit_ir', this.shaders.emit_ir,
        ['ro', 'ro', 'ro', 'rw', 'rw', 'ro'],
        [fStartBuf, fEndBuf, nodesBuf, opstackBuf, irNodesBuf, fResultBuf],
        Feff,
      );
      dispatches += 1;

      this._encode(
        cp, 'typecheck', this.shaders.typecheck,
        ['ro', 'ro', 'ro', 'ro', 'ro', 'ro', 'ro', 'ro', 'rw', 'rw', 'rw', 'rw', 'rw', 'rw', 'ro'],
        [srcBuf, tokKind, tokStart, tokEnd, opsBuf, typesBuf, fStartBuf, fEndBuf,
          nodesBuf, valstackBuf, opstackBuf, stateBuf, diagsBuf, fResultBuf, metaBuf],
        Feff,
      );
      dispatches += 1;
      cp.end();
      this.device.queue.submit([enc.finish()]);
      const phase2Err = await this.device.popErrorScope();
      if (phase2Err) {
        throw new Error(`WebGPU Phase 2 validation error: ${phase2Err.message}`);
      }

      const stateVals = await this._readU32(stateBuf, 0, Feff * C.STATE_FIELDS);
      const fResultVals = await this._readU32(fResultBuf, 0, Feff * C.FRESULT_FIELDS);
      const diagVals = await this._readU32(diagsBuf, 0, T * C.DIAG_FIELDS);

      const diagnostics = [];
      for (let f = 0; f < Feff; f += 1) {
        const base = regions[f][0];
        const count = stateVals[f * C.STATE_FIELDS + 3];
        for (let k = 0; k < count; k += 1) {
          const idx = (base + k) * C.DIAG_FIELDS;
          diagnostics.push({
            code: ERROR_CODES[diagVals[idx]] ?? `E${String(diagVals[idx]).padStart(4, '0')}`,
            severity: diagVals[idx + 1] === 1 ? 'error' : 'warning',
            start: diagVals[idx + 2],
            end: diagVals[idx + 3],
          });
        }
      }
      diagnostics.sort((a, b) => a.start - b.start || a.end - b.end);

      if (diagnostics.length > 0) {
        return {
          status: 'rejected',
          ok: false,
          tokenCount: T,
          functionCount: Fgpu,
          dispatches,
          diagnostics,
          ir: [],
          module: null,
          adapter: this.adapterInfo,
          elapsedMs: performance.now() - t0,
        };
      }

      // Read GPU prefix IR for display.
      const irVals = await this._readU32(irNodesBuf, 0, T * C.IRNODE_FIELDS);
      const decoder = new TextDecoder('utf-8');
      const ir = [];
      for (let f = 0; f < Feff; f += 1) {
        const base = regions[f][0];
        const n = fResultVals[f * C.FRESULT_FIELDS + 5];
        const rows = [];
        for (let j = 0; j < n; j += 1) {
          const o = (base + j) * C.IRNODE_FIELDS;
          rows.push([irVals[o], irVals[o + 1], irVals[o + 2], irVals[o + 3]]);
        }
        const name = decoder.decode(raw.subarray(fResultVals[f * 8], fResultVals[f * 8 + 1]));
        const param = decoder.decode(raw.subarray(fResultVals[f * 8 + 2], fResultVals[f * 8 + 3]));
        ir.push({ name, param, body: decodePrefixIR(rows), nodeCount: n });
      }

      // ---- Phase 3: GPU Wasm lowering + full GPU module framing ----
      const postNodesBuf = this._storage(T * C.IRNODE_SIZE);
      const slotRankBuf = this._storage(T * 4);
      const postSlotBuf = this._storage(T * 4);
      const subtreeBuf = this._storage(T * 4);
      const placeStackBuf = this._storage(2 * T * 4);
      const wasmOpsBuf = this._storage(T * C.WASM_OP_SIZE);
      const lenSrc = this._storage(T * 4);
      const lenA = this._storage(T * 4);
      const lenB = this._storage(T * 4);
      const offsetBuf = this._storage(T * 4);
      const totalsBuf = this._storage(Feff * 4);
      const basesBuf = this._storage(Feff * 4);
      const byteCapacity = 8 * T;
      const bytesBuf = this._storage(byteCapacity * 4);

      const frameSrcWords = new Uint32Array(Math.max(4, Math.ceil(L / 4) * 4));
      for (let i = 0; i < L; i += 1) frameSrcWords[i] = raw[i];
      const frameSrcBuf = this._uploadU32(frameSrcWords);
      const bodyEntryLenBuf = this._storage(Feff * 4);
      const bodyScanBuf = this._storage(Feff * 4);
      const exportEntryLenBuf = this._storage(Feff * 4);
      const exportScanBuf = this._storage(Feff * 4);
      const frameInfoBuf = this._storage(C.FRAME_INFO_FIELDS * 4);
      const moduleCapacity = L + 32 * T + 128;
      const moduleBuf = this._storage(moduleCapacity * 4);

      toDestroy.push(
        postNodesBuf, slotRankBuf, postSlotBuf, subtreeBuf, placeStackBuf,
        wasmOpsBuf, lenSrc, lenA, lenB, offsetBuf, totalsBuf, basesBuf, bytesBuf,
        frameSrcBuf, bodyEntryLenBuf, bodyScanBuf, exportEntryLenBuf, exportScanBuf,
        frameInfoBuf, moduleBuf,
      );

      this.device.pushErrorScope('validation');
      enc = this.device.createCommandEncoder({ label: 'wasm_plan' });
      cp = enc.beginComputePass();
      let wasmDispatches = 0;

      // 1. Postorder placement
      this._encode(
        cp, 'wasm_place', this.shaders.wasm_place,
        ['ro', 'ro', 'ro', 'rw', 'rw', 'rw', 'rw', 'rw'],
        [irNodesBuf, fStartBuf, fResultBuf, postNodesBuf, slotRankBuf, postSlotBuf, subtreeBuf, placeStackBuf],
        Feff,
      );
      wasmDispatches += 1;

      // 2. Lower postorder slots
      this._encode(
        cp, 'wasm_lower', this.shaders.wasm_lower,
        ['ro', 'ro', 'ro', 'ro', 'rw', 'rw', 'rw'],
        [postNodesBuf, fStartBuf, fResultBuf, this.opcodeTableBuf, wasmOpsBuf, lenA, lenSrc],
        T,
      );
      wasmDispatches += 1;

      // 3. Inclusive prefix sum of instruction lengths
      let lcur = lenA;
      let lother = lenB;
      for (const off of scanSteps(T)) {
        this._encode(cp, `scan_u32_${off}`, scanU32Shader(off), ['ro', 'rw'], [lcur, lother], T);
        [lcur, lother] = [lother, lcur];
        wasmDispatches += 1;
      }

      // 4. Function-relative exclusive offsets
      this._encode(
        cp, 'wasm_offsets', this.shaders.wasm_offsets,
        ['ro', 'ro', 'ro', 'ro', 'rw'],
        [lenSrc, lcur, fStartBuf, fResultBuf, offsetBuf],
        T,
      );
      wasmDispatches += 1;

      // 5. Per-function totals and global bases
      this._encode(
        cp, 'wasm_totals', this.shaders.wasm_totals,
        ['ro', 'ro', 'ro', 'ro', 'rw', 'rw'],
        [lenSrc, lcur, fStartBuf, fResultBuf, totalsBuf, basesBuf],
        Feff,
      );
      wasmDispatches += 1;

      // 6. Emit instruction bytes
      this._encode(
        cp, 'wasm_bytes', this.shaders.wasm_bytes,
        ['ro', 'ro', 'ro', 'ro', 'ro', 'rw'],
        [wasmOpsBuf, lenSrc, lcur, fStartBuf, fResultBuf, bytesBuf],
        T,
      );
      wasmDispatches += 1;

      // 7. Frame sizes
      this._encode(
        cp, 'wasm_frame_sizes', this.shaders.wasm_frame_sizes,
        ['ro', 'ro', 'rw', 'rw'],
        [totalsBuf, fResultBuf, bodyEntryLenBuf, exportEntryLenBuf],
        Feff,
      );
      wasmDispatches += 1;

      // 8. Frame prefix sums over functions
      let fbcur = bodyEntryLenBuf;
      let fbother = bodyScanBuf;
      for (const off of scanSteps(Feff)) {
        this._encode(cp, `scan_u32_${off}`, scanU32Shader(off), ['ro', 'rw'], [fbcur, fbother], Feff);
        [fbcur, fbother] = [fbother, fbcur];
        wasmDispatches += 1;
      }
      let fecur = exportEntryLenBuf;
      let feother = exportScanBuf;
      for (const off of scanSteps(Feff)) {
        this._encode(cp, `scan_u32_${off}`, scanU32Shader(off), ['ro', 'rw'], [fecur, feother], Feff);
        [fecur, feother] = [feother, fecur];
        wasmDispatches += 1;
      }

      // 9. Frame plan (magic/version, sections, memory export)
      this._encode(
        cp, 'wasm_frame_plan', this.shaders.wasm_frame_plan,
        ['ro', 'ro', 'ro', 'ro', 'rw', 'rw'],
        [fbcur, fecur, fResultBuf, frameSrcBuf, moduleBuf, frameInfoBuf],
        1,
      );
      wasmDispatches += 1;

      // 10. Function section entries
      this._encode(
        cp, 'wasm_frame_function_section', this.shaders.wasm_frame_function_section,
        ['ro', 'ro', 'rw'],
        [totalsBuf, frameInfoBuf, moduleBuf],
        Feff,
      );
      wasmDispatches += 1;

      // 11. Export entries
      this._encode(
        cp, 'wasm_frame_exports', this.shaders.wasm_frame_exports,
        ['ro', 'ro', 'ro', 'ro', 'ro', 'rw'],
        [totalsBuf, fResultBuf, frameSrcBuf, fecur, frameInfoBuf, moduleBuf],
        Feff,
      );
      wasmDispatches += 1;

      // 12. Code bodies
      this._encode(
        cp, 'wasm_frame_bodies', this.shaders.wasm_frame_bodies,
        ['ro', 'ro', 'ro', 'ro', 'ro', 'rw'],
        [totalsBuf, basesBuf, fbcur, frameInfoBuf, bytesBuf, moduleBuf],
        Feff,
      );
      wasmDispatches += 1;

      cp.end();
      this.device.queue.submit([enc.finish()]);
      const phase3Err = await this.device.popErrorScope();
      if (phase3Err) {
        throw new Error(`WebGPU Phase 3 validation error: ${phase3Err.message}`);
      }

      const frameInfo = await this._readU32(frameInfoBuf, 0, C.FRAME_INFO_FIELDS);
      const moduleSize = frameInfo[C.FRAME_MODULE_SIZE];
      if (moduleSize <= 0 || moduleSize > moduleCapacity) {
        throw new Error(`Unexpected GPU module size: ${moduleSize}`);
      }
      const moduleWords = await this._readU32(moduleBuf, 0, moduleSize);
      const moduleBytes = new Uint8Array(moduleSize);
      for (let i = 0; i < moduleSize; i += 1) {
        moduleBytes[i] = moduleWords[i] & 0xff;
      }

      return {
        status: 'ok',
        ok: true,
        tokenCount: T,
        functionCount: Feff,
        dispatches: dispatches + wasmDispatches,
        frontendDispatches: dispatches,
        wasmDispatches,
        diagnostics: [],
        ir,
        module: moduleBytes,
        moduleSize,
        flippedPrecedence,
        adapter: this.adapterInfo,
        elapsedMs: performance.now() - t0,
      };
    } finally {
      for (const buf of toDestroy) buf.destroy();
    }
  }
}
