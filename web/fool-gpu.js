// Browser WebGPU compiler for fool-lang (Draft 15 + Draft 11 fallback).
// Executes the exact WGSL compute shaders from gpu/compiler/ directly via navigator.gpu:
//   1. Draft 15 Multi-Function Program Pipeline (program_ir + program_wasm):
//      Per-function variable-capacity prefix-sum storage buffers (_WGSL_CAP),
//      bool / [u32] array ABI / len / bounds-checked s[i], 5 linear memory primitives
//      (mload8/mload32/mstore8/mstore32/memgrow), call graph + bitset closure,
//      all-paths return analysis -> compiles language/v1.fool (8 fns -> 681 B) AND
//      the full 203-function self-hosted compiler S (324 KB -> G0 56,423 B) on WebGPU!
//   2. Draft 11 Control-Flow Pipeline (fallback when maxStorageBuffersPerShaderStage < 22)

const STORAGE_USAGE =
  typeof GPUBufferUsage !== 'undefined'
    ? GPUBufferUsage.STORAGE | GPUBufferUsage.COPY_SRC | GPUBufferUsage.COPY_DST
    : 0;

const OPCODE_NAMES = Object.freeze({
  0x00: 'unreachable',
  0x02: 'block',
  0x03: 'loop',
  0x04: 'if',
  0x05: 'else',
  0x0b: 'end',
  0x0c: 'br',
  0x0d: 'br_if',
  0x0f: 'return',
  0x10: 'call',
  0x20: 'local.get',
  0x21: 'local.set',
  0x22: 'local.tee',
  0x28: 'i32.load',
  0x2d: 'i32.load8_u',
  0x36: 'i32.store',
  0x3a: 'i32.store8',
  0x40: 'memory.grow',
  0x41: 'i32.const',
  0x45: 'i32.eqz',
  0x46: 'i32.eq',
  0x47: 'i32.ne',
  0x49: 'i32.lt_u',
  0x4b: 'i32.gt_u',
  0x4d: 'i32.le_u',
  0x4f: 'i32.ge_u',
  0x6a: 'i32.add',
  0x6b: 'i32.sub',
  0x6c: 'i32.mul',
  0x71: 'i32.and',
  0x72: 'i32.or',
  0x74: 'i32.shl',
  0x76: 'i32.shr_u',
});

const CF_STATE_LABELS = Object.freeze({
  0: 'OK',
  1: 'SYNTAX_ERROR',
  2: 'UNSUPPORTED_OR_UNDEF',
  3: 'TYPE_ERROR',
});

const PIR_DIAG_CODES = Object.freeze({
  1: 'E0001 (Syntax Error)',
  2: 'E0002 (Type / Arity Error)',
  3: 'E0003 (Undefined Name / Callee)',
  4: 'E0004 (Integer Overflow)',
  5: 'E0005 (Duplicate / Reserved Name)',
  6: 'E0006 (Recursion / Missing Return / Unreachable / Read-Only Assign)',
  7: 'E0007 (Unsupported Feature)',
});

function nextPow2(n) {
  let p = 1;
  while (p < n) p <<= 1;
  return p;
}

function scanU32Wgsl(offset) {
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
}`;
}

function scanI32Wgsl(offset) {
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
}`;
}

function packRuleTables(rules, flipPrecedence = false) {
  const ops = [];
  for (const row of rules?.ops ?? []) {
    const ch = row[0] >>> 0;
    let prec = row[1] >>> 0;
    const assoc = row[2] >>> 0;
    const sem = row[3] >>> 0;
    if (flipPrecedence) {
      if (ch === 43) prec = 20; // '+'
      else if (ch === 42) prec = 10; // '*'
    }
    ops.push(ch, prec, assoc, sem);
  }
  const types = [];
  for (const row of rules?.types ?? []) {
    types.push(row[0] >>> 0, row[1] >>> 0, row[2] >>> 0, row[3] >>> 0);
  }
  return {
    opsU32: new Uint32Array(ops.length ? ops : [43, 10, 0, 1, 42, 20, 0, 2]),
    typesU32: new Uint32Array(types.length ? types : [1, 1, 1, 1, 2, 1, 1, 1]),
  };
}

function adaptControlFlowShaderForBrowser(wgslCode) {
  // Browser WebGPU (Dawn/Tint) enforces an 8,192-byte cap on combined
  // `var<private>` variables per shader module for Draft 11 control_flow.
  let adapted = wgslCode;
  adapted = adapted.replace(
    'var<private> out: array<Out, 16384>;',
    '// out writes directly into `plan` storage buffer for browser WebGPU compatibility'
  );
  adapted = adapted.replace(
    'var<private> locals: array<Local, 128>;',
    'var<private> locals: array<Local, 32>;'
  );
  adapted = adapted.replace(
    'var<private> temps: array<u32, 128>;',
    'var<private> temps: array<u32, 32>;'
  );
  adapted = adapted.replace(
    'var<private> pf: array<PFrame, 128>;',
    'var<private> pf: array<PFrame, 32>;'
  );
  adapted = adapted.replace(
    'var<private> ef: array<EF, 256>;',
    'var<private> ef: array<EF, 64>;'
  );
  adapted = adapted.replace(
    'var<private> nodes: array<Node, 512>;',
    'var<private> nodes: array<Node, 128>;'
  );
  adapted = adapted.replace(
    'var<private> val: array<u32, 512>;',
    'var<private> val: array<u32, 128>;'
  );
  adapted = adapted.replaceAll('nlocals >= 128u', 'nlocals >= 32u');
  adapted = adapted.replaceAll('nlocals + 1u >= 128u', 'nlocals + 1u >= 32u');
  adapted = adapted.replaceAll('ntemps >= 128u', 'ntemps >= 32u');
  adapted = adapted.replaceAll('ptop >= 128u', 'ptop >= 32u');
  adapted = adapted.replaceAll('eftop >= 256u', 'eftop >= 64u');
  adapted = adapted.replaceAll('nnodes >= 512u || vtop >= 512u', 'nnodes >= 128u || vtop >= 128u');
  adapted = adapted.replace(
    'fn emit(op: u32, imm: u32) {\n  if (out_n < 16384u) { out[out_n] = Out(op, imm); out_n += 1u; }\n}',
    'fn emit(op: u32, imm: u32) {\n  if (out_n < 16384u) {\n    let idx = gmeta[4] + out_n;\n    plan[idx * 2u] = op;\n    plan[idx * 2u + 1u] = imm;\n    out_n += 1u;\n  }\n}'
  );
  adapted = adapted.replace(
    '  if (ok) {\n    st = 0u;\n    n = out_n;\n    for (var k = 0u; k < out_n; k += 1u) {\n      plan[(ibase + k) * 2u] = out[k].op;\n      plan[(ibase + k) * 2u + 1u] = out[k].imm;\n    }\n  } else {',
    '  if (ok) {\n    st = 0u;\n    n = out_n;\n  } else {'
  );
  return adapted;
}

export class FoolGpuCompiler {
  constructor(bundle, device, adapterInfo) {
    this.bundle = bundle;
    this.device = device;
    this.adapterInfo = adapterInfo;
    this.wg = bundle.workgroup_size ?? 64;
    this.pipelines = new Map();
  }

  static async create(bundleUrl = './assets/gpu-shaders.json') {
    const res = await fetch(bundleUrl);
    if (!res.ok) {
      throw new Error(`WGSL バンドルの読み込みに失敗 (${res.status})`);
    }
    const bundle = await res.json();
    if (!navigator.gpu) {
      return { compiler: null, bundle, reason: 'このブラウザは WebGPU (navigator.gpu) に対応していません。' };
    }
    const adapter = await navigator.gpu.requestAdapter();
    if (!adapter) {
      return { compiler: null, bundle, reason: 'WebGPU アダプタを取得できませんでした。' };
    }
    const maxSupported = adapter.limits?.maxStorageBuffersPerShaderStage ?? 8;
    const targetBuffers = Math.min(24, maxSupported);
    if (targetBuffers < 13) {
      return {
        compiler: null,
        bundle,
        reason: `WebGPU アダプタの maxStorageBuffersPerShaderStage (${maxSupported}) が GPU コンパイラの要件 (13 以上) を満たしていません。`,
      };
    }
    const device = await adapter.requestDevice({
      requiredLimits: {
        maxStorageBuffersPerShaderStage: targetBuffers,
      },
    });
    const info = adapter.info ?? { vendor: 'WebGPU', architecture: '', description: '' };
    const label = [info.vendor, info.architecture, info.description].filter(Boolean).join(' / ') || 'WebGPU Device';
    const hasControlFlow = Boolean(bundle.has_control_flow && bundle.shaders?.control_flow);
    const hasProgramIr = Boolean(
      bundle.has_program_ir &&
      bundle.shaders?.pir_front &&
      bundle.shaders?.program_ops &&
      bundle.shaders?.pir_cap &&
      bundle.shaders?.pir_call_scan &&
      targetBuffers >= 22
    );
    return {
      compiler: new FoolGpuCompiler(bundle, device, {
        label,
        maxStorageBuffers: targetBuffers,
        hasControlFlow,
        hasProgramIr,
      }),
      bundle,
      reason: null,
    };
  }

  async _pipeline(key, wgslCode) {
    let pipe = this.pipelines.get(key);
    if (!pipe) {
      const code = key === 'control_flow' ? adaptControlFlowShaderForBrowser(wgslCode) : wgslCode;
      const module = this.device.createShaderModule({ label: key, code });
      if (typeof module.getCompilationInfo === 'function') {
        const info = await module.getCompilationInfo();
        const errors = info.messages.filter((m) => m.type === 'error');
        if (errors.length > 0) {
          const detail = errors
            .map((m) => `line ${m.lineNum}:${m.linePos} ${m.message}`)
            .join('\n');
          throw new Error(`WGSL compile error in [${key}]:\n${detail}`);
        }
      }
      try {
        pipe = await this.device.createComputePipelineAsync({
          label: key,
          layout: 'auto',
          compute: { module, entryPoint: 'main' },
        });
      } catch (err) {
        throw new Error(`ComputePipeline creation failed in [${key}]: ${err.message ?? err}`);
      }
      this.pipelines.set(key, pipe);
    }
    return pipe;
  }

  _makeBuffer(typedArrayOrCount) {
    if (typeof typedArrayOrCount === 'number') {
      const len = Math.max(1, typedArrayOrCount);
      return this.device.createBuffer({
        size: len * 4,
        usage: STORAGE_USAGE,
      });
    }
    const arr = typedArrayOrCount;
    const byteLength = Math.max(4, arr.byteLength);
    const buf = this.device.createBuffer({
      size: byteLength,
      usage: STORAGE_USAGE,
      mappedAtCreation: true,
    });
    const view = new Uint32Array(buf.getMappedRange());
    if (arr.byteLength > 0) {
      view.set(new Uint32Array(arr.buffer, arr.byteOffset, arr.byteLength / 4));
    }
    buf.unmap();
    return buf;
  }

  _dispatch(encoder, pipeline, buffers, count) {
    const entries = [];
    for (let binding = 0; binding < buffers.length; binding += 1) {
      if (buffers[binding]) {
        entries.push({ binding, resource: { buffer: buffers[binding] } });
      }
    }
    const bindGroup = this.device.createBindGroup({
      layout: pipeline.getBindGroupLayout(0),
      entries,
    });
    const pass = encoder.beginComputePass();
    pass.setPipeline(pipeline);
    pass.setBindGroup(0, bindGroup);
    pass.dispatchWorkgroups(Math.max(1, Math.ceil(count / this.wg)));
    pass.end();
  }

  async _scanU32(encoder, bufA, bufB, count) {
    let curIn = bufA;
    let curOut = bufB;
    let dispatches = 0;
    for (let off = 1; off < count; off <<= 1) {
      const pipe = await this._pipeline(`scan_u32_${off}`, scanU32Wgsl(off));
      this._dispatch(encoder, pipe, [curIn, curOut], count);
      [curIn, curOut] = [curOut, curIn];
      dispatches += 1;
    }
    return { resultBuf: curIn, dispatches };
  }

  async _scanI32(encoder, bufA, bufB, count) {
    let curIn = bufA;
    let curOut = bufB;
    let dispatches = 0;
    for (let off = 1; off < count; off <<= 1) {
      const pipe = await this._pipeline(`scan_i32_${off}`, scanI32Wgsl(off));
      this._dispatch(encoder, pipe, [curIn, curOut], count);
      [curIn, curOut] = [curOut, curIn];
      dispatches += 1;
    }
    return { resultBuf: curIn, dispatches };
  }

  async _readU32(buffer, count) {
    const byteLength = Math.max(4, count * 4);
    const staging = this.device.createBuffer({
      size: byteLength,
      usage: GPUBufferUsage.MAP_READ | GPUBufferUsage.COPY_DST,
    });
    const enc = this.device.createCommandEncoder();
    enc.copyBufferToBuffer(buffer, 0, staging, 0, byteLength);
    this.device.queue.submit([enc.finish()]);
    await staging.mapAsync(GPUMapMode.READ);
    const out = new Uint32Array(staging.getMappedRange().slice(0));
    staging.unmap();
    staging.destroy();
    return out;
  }

  async compile(sourceText, options = {}) {
    if (this.adapterInfo.hasProgramIr) {
      return this.compileProgram(sourceText, options);
    }
    return this.compileControlFlow(sourceText, options);
  }

  // =========================================================================
  // Draft 15 Multi-Function GPU Program Compiler (program_ir + program_wasm)
  // =========================================================================
  async compileProgram(sourceText, { flipPrecedence = false, onProgress = null } = {}) {
    const shaders = this.bundle.shaders;
    if (!shaders.pir_front || !shaders.program_ops || !shaders.pir_cap || !shaders.pir_call_scan) {
      return this.compileControlFlow(sourceText, { flipPrecedence });
    }

    const bytes = new TextEncoder().encode(sourceText);
    for (let i = 0; i < bytes.length; i += 1) {
      if (bytes[i] >= 128) {
        return {
          ok: false,
          status: 'rejected',
          error: `非 ASCII バイト (0x${bytes[i].toString(16)}) が位置 ${i} に含まれています。GPU コンパイラは ASCII ソースのみ対応です。`,
        };
      }
    }

    const t0 = performance.now();
    const L = bytes.length;
    const N = Math.max(1, L);
    const srcArr = new Uint32Array(N);
    for (let i = 0; i < L; i += 1) srcArr[i] = bytes[i];

    const { opsU32, typesU32 } = packRuleTables(this.bundle.rules, flipPrecedence);
    const buffersToDestroy = [];
    const track = (b) => {
      buffersToDestroy.push(b);
      return b;
    };

    const MAX_FUNCTIONS = this.bundle.constants?.PIR_MAX_FUNCTIONS ?? 2048;
    const MAX_PARAMS = this.bundle.constants?.PIR_MAX_PARAMS ?? 32;
    const ROW_WORDS = this.bundle.constants?.PIR_ROW_WORDS ?? 64;

    const phases = [];
    let totalDispatches = 0;

    this.device.pushErrorScope('validation');

    try {
      // ---- Phase 1: Tokenize + Prefix Scan + Scatter + Fn Discovery ----
      if (onProgress) onProgress(`Phase 1: Tokenizing ${L.toLocaleString()} bytes on GPU…`);
      const srcBuf = track(this._makeBuffer(srcArr));
      const opsBuf = track(this._makeBuffer(opsU32));
      const typesBuf = track(this._makeBuffer(typesU32));
      const scanA = track(this._makeBuffer(N));
      const scanB = track(this._makeBuffer(N));
      const byteKind = track(this._makeBuffer(N));
      const byteLen = track(this._makeBuffer(N));
      const tokKind = track(this._makeBuffer(N));
      const tokStart = track(this._makeBuffer(N));
      const tokEnd = track(this._makeBuffer(N));
      const depthA = track(this._makeBuffer(N));
      const gmeta = track(this._makeBuffer(new Uint32Array([0, 0, L, 0, ROW_WORDS, 0, 0, 0])));

      let enc = this.device.createCommandEncoder();
      this._dispatch(
        enc,
        await this._pipeline('tokenize', shaders.tokenize),
        [srcBuf, opsBuf, scanA, byteKind, byteLen, gmeta],
        N
      );
      totalDispatches += 1;

      const tokScan = await this._scanU32(enc, scanA, scanB, N);
      totalDispatches += tokScan.dispatches;

      this._dispatch(
        enc,
        await this._pipeline('scatter_tokens', shaders.scatter_tokens),
        [srcBuf, byteKind, byteLen, tokScan.resultBuf, tokKind, tokStart, tokEnd, depthA, gmeta],
        N
      );
      totalDispatches += 1;
      this.device.queue.submit([enc.finish()]);

      const gmeta1 = await this._readU32(gmeta, 8);
      const T = gmeta1[0];
      if (T === 0) {
        return {
          ok: false,
          status: 'empty',
          error: 'トークンが 0 個です。関数定義を入力してください。',
          phases,
          dispatches: totalDispatches,
        };
      }

      const braceA = track(this._makeBuffer(T));
      const braceB = track(this._makeBuffer(T));
      const fnA = track(this._makeBuffer(T));
      const fnB = track(this._makeBuffer(T));
      const funcStartsBuf = track(this._makeBuffer(T));

      enc = this.device.createCommandEncoder();
      this._dispatch(
        enc,
        await this._pipeline('init_brace', shaders.init_brace),
        [srcBuf, tokKind, tokStart, tokEnd, braceA, gmeta],
        T
      );
      const braceScan = await this._scanI32(enc, braceA, braceB, T);
      this._dispatch(
        enc,
        await this._pipeline('mark_fn', shaders.mark_fn),
        [srcBuf, tokKind, tokStart, tokEnd, fnA, gmeta, braceScan.resultBuf],
        T
      );
      const fnScan = await this._scanU32(enc, fnA, fnB, T);
      this._dispatch(
        enc,
        await this._pipeline('scatter_fn', shaders.scatter_fn),
        [srcBuf, tokKind, tokStart, tokEnd, fnScan.resultBuf, funcStartsBuf, gmeta],
        T
      );
      const p1Dispatches = 5 + tokScan.dispatches + braceScan.dispatches + fnScan.dispatches;
      totalDispatches += 3 + braceScan.dispatches + fnScan.dispatches;
      this.device.queue.submit([enc.finish()]);

      const gmeta2 = await this._readU32(gmeta, 8);
      const F_gpu = gmeta2[1];
      const tokStartArr = await this._readU32(tokStart, T);
      const tokEndArr = await this._readU32(tokEnd, T);

      let F = F_gpu;
      let fStarts;
      let fEnds;
      if (F_gpu === 0) {
        F = 1;
        fStarts = new Uint32Array([0]);
        fEnds = new Uint32Array([T]);
      } else {
        const rawStarts = await this._readU32(funcStartsBuf, F_gpu);
        fStarts = new Uint32Array(F_gpu);
        fEnds = new Uint32Array(F_gpu);
        for (let i = 0; i < F_gpu; i += 1) {
          fStarts[i] = rawStarts[i];
          fEnds[i] = i + 1 < F_gpu ? rawStarts[i + 1] : T;
        }
      }

      phases.push({
        name: 'Tokenize & Fn Scan',
        dispatches: p1Dispatches,
        detail: `${T.toLocaleString()} toks · ${F} fn(s)`,
      });

      // ---- Phase 1.5 (Draft 15 M3): Per-Function Variable Capacity Estimation ----
      if (onProgress) onProgress(`Phase 2: Sizing per-function buffers (${F} fns) & Call Graph…`);
      const fStartBuf = track(this._makeBuffer(fStarts));
      const fEndBuf = track(this._makeBuffer(fEnds));
      const capCountsBuf = track(this._makeBuffer(F * 4));
      const pirMetaBuf = track(this._makeBuffer(new Uint32Array([T, F, L, 0, ROW_WORDS, 0, 0, 0])));

      enc = this.device.createCommandEncoder();
      // pir_cap: bindings 4 (ops) and 5 (types) unused -> pass null
      this._dispatch(
        enc,
        await this._pipeline('pir_cap', shaders.pir_cap),
        [srcBuf, tokKind, tokStart, tokEnd, null, null, pirMetaBuf, fStartBuf, fEndBuf, capCountsBuf],
        F
      );
      totalDispatches += 1;
      this.device.queue.submit([enc.finish()]);

      const capCounts = await this._readU32(capCountsBuf, F * 4);
      const localCaps = new Uint32Array(F);
      const outCaps = new Uint32Array(F);
      const callCaps = new Uint32Array(F);
      const frameCaps = new Uint32Array(F);
      const localBases = new Uint32Array(F);
      const outBases = new Uint32Array(F);
      const callBases = new Uint32Array(F);
      const frameBases = new Uint32Array(F);

      let lbAcc = 0;
      let obAcc = 0;
      let cbAcc = 0;
      let fbAcc = 0;
      let maxLocalCap = 0;
      let maxOutCap = 0;
      let maxCallCap = 0;
      let maxFrameCap = 0;
      for (let f = 0; f < F; f += 1) {
        const lc = capCounts[f * 4 + 0];
        const oc = capCounts[f * 4 + 1];
        const cc = capCounts[f * 4 + 2];
        const fc = capCounts[f * 4 + 3];
        localCaps[f] = lc;
        outCaps[f] = oc;
        callCaps[f] = cc;
        frameCaps[f] = fc;
        localBases[f] = lbAcc;
        outBases[f] = obAcc;
        callBases[f] = cbAcc;
        frameBases[f] = fbAcc;
        lbAcc += lc;
        obAcc += oc;
        cbAcc += cc;
        fbAcc += fc;
        if (lc > maxLocalCap) maxLocalCap = lc;
        if (oc > maxOutCap) maxOutCap = oc;
        if (cc > maxCallCap) maxCallCap = cc;
        if (fc > maxFrameCap) maxFrameCap = fc;
      }

      const totalLocalCap = Math.max(1, lbAcc);
      const totalOutCap = Math.max(1, obAcc);
      const totalCallCap = Math.max(1, cbAcc);
      const totalFrameCap = Math.max(1, fbAcc);

      // Update pirMetaBuf[5] = totalCallCap for pir_fixup
      this.device.queue.writeBuffer(
        pirMetaBuf,
        0,
        new Uint32Array([T, F, L, 0, ROW_WORDS, totalCallCap, 0, 0])
      );

      const callMetaArr = new Uint32Array(F * 2);
      for (let f = 0; f < F; f += 1) {
        callMetaArr[f * 2 + 0] = callBases[f];
        callMetaArr[f * 2 + 1] = callCaps[f];
      }
      const callMetaBuf = track(this._makeBuffer(callMetaArr));

      const capacityInfo = {
        totalLocalSlots: totalLocalCap,
        maxLocalCap,
        totalInstructionSlots: totalOutCap,
        maxInstructionCap: maxOutCap,
        totalCallSlots: totalCallCap,
        maxCallCap,
        totalFrameSlots: totalFrameCap,
        maxFrameCap,
        localsBytes: totalLocalCap * 5 * 4,
        planBytes: totalOutCap * 2 * 4,
        callsBytes: totalCallCap * 3 * 4,
        framesBytes: totalFrameCap * 9 * 4,
      };

      // ---- Phase 2: Decl Table, Duplicate Check, Call Scan, Call Graph & Closure ----
      const declBuf = track(this._makeBuffer(MAX_FUNCTIONS * 8));
      const paramsBuf = track(this._makeBuffer(MAX_FUNCTIONS * MAX_PARAMS));
      const dsigBuf = track(this._makeBuffer(MAX_FUNCTIONS * 8));
      const ptokBuf = track(this._makeBuffer(T));
      const boundsBuf = track(this._makeBuffer(F * 2));
      const callInfoBuf = track(this._makeBuffer(T * 4));
      const edgesBuf = track(this._makeBuffer(MAX_FUNCTIONS * MAX_FUNCTIONS));
      const callsBuf = track(this._makeBuffer(totalCallCap * 3));
      const gresultBuf = track(this._makeBuffer(F * 8));
      const cycBuf = track(this._makeBuffer(F));
      const cmBuf = track(this._makeBuffer(new Uint32Array([0, F, 0, 0, ROW_WORDS, 0, 0, 0])));

      const runClosure = async (commandEnc, nSteps = 12) => {
        const cloA = track(this._makeBuffer(F * ROW_WORDS));
        const cloB = track(this._makeBuffer(F * ROW_WORDS));
        const cloC = track(this._makeBuffer(F * ROW_WORDS));
        this._dispatch(
          commandEnc,
          await this._pipeline('pir_clo_init', shaders.pir_clo_init),
          [edgesBuf, cloA, cloB, cmBuf],
          F * ROW_WORDS
        );
        let cur = cloA;
        let prev = cloB;
        let nxt = cloC;
        const stepPipe = await this._pipeline('pir_clo_step', shaders.pir_clo_step);
        for (let s = 0; s < nSteps; s += 1) {
          this._dispatch(commandEnc, stepPipe, [cur, prev, nxt, cmBuf], F * ROW_WORDS);
          const oldPrev = prev;
          prev = cur;
          cur = nxt;
          nxt = oldPrev;
        }
        this._dispatch(
          commandEnc,
          await this._pipeline('pir_clo_finish', shaders.pir_clo_finish),
          [cur, cycBuf, cmBuf],
          F
        );
        return cur;
      };

      const closureSteps = Math.max(2, Math.min(12, Math.ceil(Math.log2(Math.max(2, F))) + 1));

      enc = this.device.createCommandEncoder();
      let p2Dispatches = 1; // pir_cap
      if (shaders.pir_ptok) {
        this._dispatch(
          enc,
          await this._pipeline('pir_ptok', shaders.pir_ptok),
          [srcBuf, tokKind, tokStart, tokEnd, null, null, pirMetaBuf, ptokBuf],
          T
        );
        p2Dispatches += 1;
      }
      // pir_decl: bindings 4 (ops), 5 (types) unused -> null
      this._dispatch(
        enc,
        await this._pipeline('pir_decl', shaders.pir_decl),
        [srcBuf, tokKind, tokStart, tokEnd, null, null, pirMetaBuf, fStartBuf, fEndBuf, declBuf, paramsBuf, boundsBuf, dsigBuf],
        F
      );
      // pir_dup: bindings 1 (tok_kind), 4 (ops), 5 (types) unused -> null
      this._dispatch(
        enc,
        await this._pipeline('pir_dup', shaders.pir_dup),
        [srcBuf, null, tokStart, tokEnd, null, null, pirMetaBuf, declBuf],
        F
      );
      // pir_call_scan: bindings 4 (ops), 5 (types) unused -> null
      this._dispatch(
        enc,
        await this._pipeline('pir_call_scan', shaders.pir_call_scan),
        [srcBuf, tokKind, tokStart, tokEnd, null, null, pirMetaBuf, fStartBuf, declBuf, boundsBuf, callInfoBuf],
        T
      );
      // pir_graph: bindings 0 (src), 1 (tok_kind), 4 (ops), 5 (types) unused -> null
      this._dispatch(
        enc,
        await this._pipeline('pir_graph', shaders.pir_graph),
        [null, null, tokStart, tokEnd, null, null, pirMetaBuf, declBuf, boundsBuf, edgesBuf, callsBuf, gresultBuf, callMetaBuf, callInfoBuf],
        F
      );
      await runClosure(enc, closureSteps);
      p2Dispatches += 4 + 2 + closureSteps;
      totalDispatches += p2Dispatches - 1; // pir_cap already counted
      this.device.queue.submit([enc.finish()]);

      phases.push({
        name: 'Cap & Call Graph',
        dispatches: p2Dispatches,
        detail: `${F} fns · maxLoc=${maxLocalCap} · ${closureSteps}-step`,
      });

      // ---- Phase 3: Multi-Function Frontend State Machine (pir_front) ----
      const planBuf = track(this._makeBuffer(totalOutCap * 2));
      const resBuf = track(this._makeBuffer(F * 16));
      const fstateBuf = track(this._makeBuffer(F * 24));
      const localsBuf = track(this._makeBuffer(totalLocalCap * 5));
      const framesBuf = track(this._makeBuffer(totalFrameCap * 9));
      const nodesBuf = track(this._makeBuffer(F * 256 * 5));
      const valBuf = track(this._makeBuffer(F * 256));
      const efBuf = track(this._makeBuffer(F * 128));
      const cframesBuf = track(this._makeBuffer(F * 32 * 6));
      const ebaseInit = new Uint32Array(F * 12);
      for (let f = 0; f < F; f += 1) {
        ebaseInit[f * 12 + 4] = localBases[f];
        ebaseInit[f * 12 + 5] = localCaps[f];
        ebaseInit[f * 12 + 6] = outBases[f];
        ebaseInit[f * 12 + 7] = outCaps[f];
        ebaseInit[f * 12 + 9] = frameBases[f];
        ebaseInit[f * 12 + 10] = frameCaps[f];
      }
      const ebaseBuf = track(this._makeBuffer(ebaseInit));
      const activeBuf = track(this._makeBuffer(new Uint32Array(F).fill(1)));

      const frontPipe = await this._pipeline('pir_front', shaders.pir_front);
      // CRITICAL: binding 21 (ptok) is declared in _WGSL_FRONT but never referenced -> pass null for layout: 'auto'
      const frontBuffers = [
        srcBuf,
        tokKind,
        tokStart,
        tokEnd,
        opsBuf,
        typesBuf,
        pirMetaBuf,
        declBuf,
        paramsBuf,
        boundsBuf,
        planBuf,
        resBuf,
        fstateBuf,
        localsBuf,
        framesBuf,
        nodesBuf,
        valBuf,
        efBuf,
        cframesBuf,
        ebaseBuf,
        activeBuf,
        null,
        dsigBuf,
      ];

      let frontDispatches = 0;
      const runFrontKind = (kind, maskArr) => {
        this.device.queue.writeBuffer(activeBuf, 0, maskArr);
        this.device.queue.writeBuffer(pirMetaBuf, 12, new Uint32Array([kind]));
        const ce = this.device.createCommandEncoder();
        this._dispatch(ce, frontPipe, frontBuffers, F);
        this.device.queue.submit([ce.finish()]);
        frontDispatches += 1;
        totalDispatches += 1;
      };

      // kind 0: init per-function state
      runFrontKind(0, new Uint32Array(F).fill(1));

      const stepLimit = 4 * T + 64;
      let steps = 0;
      while (steps <= stepLimit) {
        const resNow = await this._readU32(resBuf, F * 16);
        const fsNow = await this._readU32(fstateBuf, F * 24);
        let allDone = true;
        let doneCount = 0;
        const maskExpr = new Uint32Array(F);
        const maskStmt = new Uint32Array(F);
        let anyExpr = false;
        let anyStmt = false;

        for (let f = 0; f < F; f += 1) {
          const alive = resNow[f * 16 + 6] === 0;
          const fin = fsNow[f * 24 + 21] === 1;
          if (!alive || fin) {
            doneCount += 1;
            continue;
          }
          allDone = false;
          const pend = fsNow[f * 24 + 16];
          if (pend > 0 && pend < 16) {
            maskExpr[f] = 1;
            anyExpr = true;
          } else {
            maskStmt[f] = 1;
            anyStmt = true;
          }
        }
        if (onProgress && steps % 12 === 0) {
          onProgress(`Phase 3: GPU Program Frontend (${doneCount}/${F} fns · step ${steps})…`);
        }
        if (allDone) break;
        if (anyExpr) {
          runFrontKind(2, maskExpr);
          steps += 1;
        }
        if (anyStmt) {
          runFrontKind(1, maskStmt);
          steps += 1;
        }
        if (!anyExpr && !anyStmt) break;
      }

      // Fixup + second closure pass
      enc = this.device.createCommandEncoder();
      this._dispatch(
        enc,
        await this._pipeline('pir_fixup', shaders.pir_fixup),
        [callsBuf, edgesBuf, pirMetaBuf],
        totalCallCap
      );
      const cloFinalBuf = await runClosure(enc, closureSteps);
      const fixupDispatches = 1 + 2 + closureSteps;
      totalDispatches += fixupDispatches;
      this.device.queue.submit([enc.finish()]);

      // Readback frontend + call graph diagnostics
      const declArr = await this._readU32(declBuf, F * 8);
      const dsigArr = await this._readU32(dsigBuf, F * 8);
      const callsArr = await this._readU32(callsBuf, totalCallCap * 3);
      const gresArr = await this._readU32(gresultBuf, F * 8);
      const cycArr = await this._readU32(cycBuf, F);
      const cloRows = await this._readU32(cloFinalBuf, F * ROW_WORDS);
      const resArr = await this._readU32(resBuf, F * 16);

      const reaches = (a, b) => ((cloRows[a * ROW_WORDS + (b >>> 5)] >>> (b & 31)) & 1) !== 0;

      const diagnostics = [];
      for (let f = 0; f < F; f += 1) {
        const dErr = declArr[f * 8 + 4];
        if (dErr !== 0) {
          diagnostics.push({ code: dErr, start: declArr[f * 8 + 5], end: declArr[f * 8 + 6] });
        }
      }
      for (let f = 0; f < F; f += 1) {
        const gc = gresArr[f * 8 + 0];
        if (gc === 2 || gc === 3 || gc === 7) {
          diagnostics.push({ code: gc, start: gresArr[f * 8 + 1], end: gresArr[f * 8 + 2] });
        }
        if (cycArr[f] !== 0) {
          let firstTok = -1;
          const cbase = callBases[f];
          const ccap = callCaps[f];
          for (let k = 0; k < ccap; k += 1) {
            const base = (cbase + k) * 3;
            const tok = callsArr[base];
            const to = callsArr[base + 2];
            if (tok === 0 || to === 0xffffffff) continue;
            if (reaches(to, f) && reaches(f, to)) {
              firstTok = tok;
              break;
            }
          }
          if (firstTok >= 0) {
            diagnostics.push({ code: 6, start: tokStartArr[firstTok], end: tokEndArr[firstTok] });
          } else {
            diagnostics.push({ code: 6, start: declArr[f * 8 + 1], end: declArr[f * 8 + 2] });
          }
        }
      }
      for (let f = 0; f < F; f += 1) {
        if (resArr[f * 16 + 6] !== 0) {
          diagnostics.push({
            code: resArr[f * 16 + 13],
            start: resArr[f * 16 + 14],
            end: resArr[f * 16 + 15],
          });
        }
      }

      if (diagnostics.length > 0) {
        diagnostics.sort((a, b) => a.start - b.start || a.end - b.end || a.code - b.code);
        const first = diagnostics[0];
        const snippet = sourceText.slice(first.start, Math.max(first.start + 1, first.end));
        const label = PIR_DIAG_CODES[first.code] ?? `E000${first.code}`;
        const validationErr = await this.device.popErrorScope();
        if (validationErr) {
          throw new Error(`WebGPU validation error: ${validationErr.message}`);
        }
        return {
          ok: false,
          status: 'rejected',
          mode: 'program-ir-v15',
          diagnostics,
          capacity: capacityInfo,
          error: `GPU Draft 15 Frontend 拒否: ${label} at ${first.start}..${first.end}${snippet ? ` "${snippet}"` : ''} (${diagnostics.length}件の診断)`,
          phases,
          dispatches: totalDispatches,
        };
      }

      // Extract compiled functions + call graph
      const planArr = await this._readU32(planBuf, totalOutCap * 2);
      const compiledFuncs = [];
      let totalInstrs = 0;

      const TYPE_LABELS = { 1: 'bool', 2: 'u32', 3: '[u32]' };

      for (let f = 0; f < F; f += 1) {
        const ns = declArr[f * 8 + 1];
        const ne = declArr[f * 8 + 2];
        const nameBytes = bytes.slice(ns, ne);
        const name = new TextDecoder().decode(nameBytes);
        const paramCount = resArr[f * 16 + 1];
        const localCount = resArr[f * 16 + 2];
        const instrCount = resArr[f * 16 + 3];
        const ibase = resArr[f * 16 + 4];
        const lparamCount = declArr[f * 8 + 7];
        const arrbits = dsigArr[f * 8 + 0];
        const logtyLo = dsigArr[f * 8 + 1];
        const retty = dsigArr[f * 8 + 2];
        const logtyHi = dsigArr[f * 8 + 3];

        const paramTypes = [];
        for (let k = 0; k < lparamCount; k += 1) {
          const tid = k < 16 ? (logtyLo >>> (k * 2)) & 3 : (logtyHi >>> ((k - 16) * 2)) & 3;
          paramTypes.push(TYPE_LABELS[tid] ?? 'u32');
        }

        const instructions = [];
        for (let k = 0; k < instrCount; k += 1) {
          const op = planArr[(ibase + k) * 2];
          const imm = planArr[(ibase + k) * 2 + 1];
          instructions.push({
            op,
            imm,
            mnemonic: OPCODE_NAMES[op] ?? `0x${op.toString(16).padStart(2, '0')}`,
          });
        }
        const calls = [];
        const cbase = callBases[f];
        const ccap = callCaps[f];
        for (let k = 0; k < ccap; k += 1) {
          const base = (cbase + k) * 3;
          if (callsArr[base] === 0) break;
          const to = callsArr[base + 2];
          if (to !== 0xffffffff) calls.push(to);
        }

        compiledFuncs.push({
          id: f,
          name,
          nameBytes,
          paramCount,
          logicalParamCount: lparamCount,
          paramTypes,
          arrayMask: arrbits,
          returnType: TYPE_LABELS[retty] ?? 'u32',
          localCount,
          ntemps: Math.max(0, localCount - paramCount),
          instrStart: totalInstrs,
          instrCount,
          instructions,
          calls,
        });
        totalInstrs += instrCount;
      }

      phases.push({
        name: 'Program Frontend',
        dispatches: frontDispatches + fixupDispatches,
        detail: `${F} fns · ${totalInstrs.toLocaleString()} ops`,
      });

      // ---- Phase 4: Draft 15 Multi-Signature GPU Wasm Encoder (program_wasm) ----
      if (onProgress) onProgress(`Phase 4: Encoding ${totalInstrs.toLocaleString()} Wasm ops on GPU…`);
      const P = Math.max(1, nextPow2(totalInstrs));
      const instrFlat = new Uint32Array(P * 4);
      let cursor = 0;
      for (const fn of compiledFuncs) {
        for (const ins of fn.instructions) {
          instrFlat[cursor * 4] = ins.op;
          instrFlat[cursor * 4 + 1] = ins.imm >>> 0;
          cursor += 1;
        }
      }

      let totalNameBytes = 0;
      for (const fn of compiledFuncs) totalNameBytes += fn.nameBytes.length;
      const namesFlat = new Uint32Array(Math.max(1, totalNameBytes));
      const funcsFlat = new Uint32Array(F * 8);
      let nameOff = 0;
      for (let fi = 0; fi < F; fi += 1) {
        const fn = compiledFuncs[fi];
        for (let j = 0; j < fn.nameBytes.length; j += 1) {
          namesFlat[nameOff + j] = fn.nameBytes[j];
        }
        funcsFlat[fi * 8 + 0] = nameOff;
        funcsFlat[fi * 8 + 1] = fn.nameBytes.length;
        funcsFlat[fi * 8 + 2] = fn.paramCount;
        funcsFlat[fi * 8 + 3] = fn.localCount;
        funcsFlat[fi * 8 + 4] = fn.instrStart;
        funcsFlat[fi * 8 + 5] = fn.instrCount;
        nameOff += fn.nameBytes.length;
      }

      const instrsBuf = track(this._makeBuffer(instrFlat));
      const funcsBuf = track(this._makeBuffer(funcsFlat));
      const namesBuf = track(this._makeBuffer(namesFlat));
      const opsOutBuf = track(this._makeBuffer(P * 4));
      const lenA = track(this._makeBuffer(P));
      const lenB = track(this._makeBuffer(P));
      const lenSrc = track(this._makeBuffer(P));
      const offsetsBuf = track(this._makeBuffer(P));
      const totalsBuf = track(this._makeBuffer(F));
      const basesBuf = track(this._makeBuffer(F));
      const bodyLensBuf = track(this._makeBuffer(F));
      const bodyEntriesBuf = track(this._makeBuffer(F));
      const bodyPrefixA = track(this._makeBuffer(F));
      const exportEntriesBuf = track(this._makeBuffer(F));
      const exportPrefixA = track(this._makeBuffer(F));
      const infoBuf = track(this._makeBuffer(16));
      const bytesCap = 11 * totalInstrs + totalNameBytes + 40 * F + 512;
      const bytesBuf = track(this._makeBuffer(bytesCap));
      const moduleBuf = track(this._makeBuffer(bytesCap));

      enc = this.device.createCommandEncoder();
      let encDispatches = 0;

      // 4.1 program_ops
      this._dispatch(
        enc,
        await this._pipeline('program_ops', shaders.program_ops),
        [instrsBuf, funcsBuf, opsOutBuf, lenA, lenSrc],
        P
      );
      encDispatches += 1;

      // 4.2 scan_u32(lengths)
      const lenScan = await this._scanU32(enc, lenA, lenB, P);
      encDispatches += lenScan.dispatches;

      // 4.3 program_offsets
      this._dispatch(
        enc,
        await this._pipeline('program_offsets', shaders.program_offsets),
        [lenSrc, lenScan.resultBuf, offsetsBuf],
        P
      );
      encDispatches += 1;

      // 4.4 program_totals
      this._dispatch(
        enc,
        await this._pipeline('program_totals', shaders.program_totals),
        [funcsBuf, lenScan.resultBuf, lenSrc, totalsBuf, basesBuf],
        F
      );
      encDispatches += 1;

      // 4.5 program_bytes
      this._dispatch(
        enc,
        await this._pipeline('program_bytes', shaders.program_bytes),
        [opsOutBuf, lenSrc, offsetsBuf, bytesBuf],
        P
      );
      encDispatches += 1;

      // 4.6 program_body_entries + program_body_lens
      this._dispatch(
        enc,
        await this._pipeline('program_body_entries', shaders.program_body_entries),
        [funcsBuf, totalsBuf, bodyEntriesBuf],
        F
      );
      this._dispatch(
        enc,
        await this._pipeline('program_body_lens', shaders.program_body_lens),
        [funcsBuf, totalsBuf, bodyLensBuf],
        F
      );
      encDispatches += 2;

      // 4.7 program_frame_sizes (reads bodyEntriesBuf before scan)
      this._dispatch(
        enc,
        await this._pipeline('program_frame_sizes', shaders.program_frame_sizes),
        [funcsBuf, bodyEntriesBuf, infoBuf],
        1
      );
      encDispatches += 1;

      // 4.8 scan(body_entries), export_entries, scan(export_entries)
      const bodyScan = await this._scanU32(enc, bodyEntriesBuf, bodyPrefixA, F);
      encDispatches += bodyScan.dispatches;

      this._dispatch(
        enc,
        await this._pipeline('program_export_entries', shaders.program_export_entries),
        [funcsBuf, bodyScan.resultBuf, exportEntriesBuf],
        F
      );
      encDispatches += 1;

      const exportScan = await this._scanU32(enc, exportEntriesBuf, exportPrefixA, F);
      encDispatches += exportScan.dispatches;

      // 4.9 program_frame_bodies
      this._dispatch(
        enc,
        await this._pipeline('program_frame_bodies', shaders.program_frame_bodies),
        [totalsBuf, basesBuf, bodyScan.resultBuf, infoBuf, bytesBuf, bodyLensBuf, funcsBuf, moduleBuf],
        F
      );
      encDispatches += 1;

      // 4.10 program_frame_funcs
      this._dispatch(
        enc,
        await this._pipeline('program_frame_funcs', shaders.program_frame_funcs),
        [funcsBuf, namesBuf, bodyLensBuf, bodyScan.resultBuf, exportScan.resultBuf, infoBuf, moduleBuf],
        F
      );
      encDispatches += 1;

      // 4.11 program_frame_layout
      this._dispatch(
        enc,
        await this._pipeline('program_frame_layout', shaders.program_frame_layout),
        [funcsBuf, infoBuf, moduleBuf],
        1
      );
      encDispatches += 1;

      totalDispatches += encDispatches;
      this.device.queue.submit([enc.finish()]);

      const info = await this._readU32(infoBuf, 16);
      const moduleSize = info[0];
      if (moduleSize < 8 || moduleSize > bytesCap) {
        return {
          ok: false,
          status: 'rejected',
          error: `GPU Wasm モジュール長が異常です (${moduleSize} bytes)`,
          phases,
          dispatches: totalDispatches,
        };
      }

      const rawModU32 = await this._readU32(moduleBuf, moduleSize);
      const wasmBytes = new Uint8Array(moduleSize);
      for (let i = 0; i < moduleSize; i += 1) wasmBytes[i] = rawModU32[i] & 0xff;

      const validationErr = await this.device.popErrorScope();
      if (validationErr) {
        throw new Error(`WebGPU validation error: ${validationErr.message}`);
      }

      phases.push({
        name: 'Program Wasm Encode',
        dispatches: encDispatches,
        detail: `${moduleSize.toLocaleString()} B module`,
      });

      const elapsedMs = performance.now() - t0;
      const { instance } = await WebAssembly.instantiate(wasmBytes, {});

      return {
        ok: true,
        status: 'ok',
        mode: 'program-ir-v15',
        wasmBytes,
        instance,
        elapsedMs,
        dispatches: totalDispatches,
        encoderDispatches: encDispatches,
        phases,
        capacity: capacityInfo,
        functions: compiledFuncs,
        totalInstructions: totalInstrs,
        moduleSize,
        sectionOffsets: {
          type: info[1],
          func: info[2],
          memory: info[3],
          export: info[4],
          code: info[5],
        },
      };
    } catch (err) {
      try {
        await this.device.popErrorScope();
      } catch {
        // ignore secondary pop
      }
      throw err;
    } finally {
      for (const b of buffersToDestroy) {
        try {
          b.destroy();
        } catch {
          // ignore
        }
      }
    }
  }

  // =========================================================================
  // Draft 11 Control-Flow Pipeline (Fallback for < 21 storage buffers)
  // =========================================================================
  async compileControlFlow(sourceText, { flipPrecedence = false } = {}) {
    const shaders = this.bundle.shaders;
    if (!shaders.control_flow || !shaders.control_ops) {
      throw new Error('Control-Flow WGSL シェーダがバンドルに含まれていません（CI ビルド待ち）。');
    }

    const bytes = new TextEncoder().encode(sourceText);
    for (let i = 0; i < bytes.length; i += 1) {
      if (bytes[i] >= 128) {
        return {
          ok: false,
          status: 'rejected',
          error: `非 ASCII バイト (0x${bytes[i].toString(16)}) が位置 ${i} に含まれています。GPU コンパイラは ASCII ソースのみ対応です。`,
        };
      }
    }

    const t0 = performance.now();
    const L = bytes.length;
    const N = Math.max(1, L);
    const srcArr = new Uint32Array(N);
    for (let i = 0; i < L; i += 1) srcArr[i] = bytes[i];

    const { opsU32, typesU32 } = packRuleTables(this.bundle.rules, flipPrecedence);
    const buffersToDestroy = [];
    const track = (b) => {
      buffersToDestroy.push(b);
      return b;
    };

    const phases = [];
    let totalDispatches = 0;

    this.device.pushErrorScope('validation');

    try {
      const srcBuf = track(this._makeBuffer(srcArr));
      const opsBuf = track(this._makeBuffer(opsU32));
      const scanA = track(this._makeBuffer(N));
      const scanB = track(this._makeBuffer(N));
      const byteKind = track(this._makeBuffer(N));
      const byteLen = track(this._makeBuffer(N));
      const tokKind = track(this._makeBuffer(N));
      const tokStart = track(this._makeBuffer(N));
      const tokEnd = track(this._makeBuffer(N));
      const depthA = track(this._makeBuffer(N));
      const gmeta = track(this._makeBuffer(new Uint32Array([0, 0, L, 0, 0, 0, 0, 0])));

      let enc = this.device.createCommandEncoder();
      this._dispatch(
        enc,
        await this._pipeline('tokenize', shaders.tokenize),
        [srcBuf, opsBuf, scanA, byteKind, byteLen, gmeta],
        N
      );
      totalDispatches += 1;

      const tokScan = await this._scanU32(enc, scanA, scanB, N);
      totalDispatches += tokScan.dispatches;

      this._dispatch(
        enc,
        await this._pipeline('scatter_tokens', shaders.scatter_tokens),
        [srcBuf, byteKind, byteLen, tokScan.resultBuf, tokKind, tokStart, tokEnd, depthA, gmeta],
        N
      );
      totalDispatches += 1;
      this.device.queue.submit([enc.finish()]);

      const gmeta1 = await this._readU32(gmeta, 8);
      const T = gmeta1[0];
      phases.push({ name: 'Tokenize & Scan', dispatches: 2 + tokScan.dispatches, detail: `${L} B -> ${T} tokens` });

      if (T === 0) {
        return { ok: false, status: 'empty', error: 'トークンが 0 個です。関数定義を入力してください。', phases, dispatches: totalDispatches };
      }

      const braceA = track(this._makeBuffer(T));
      const braceB = track(this._makeBuffer(T));
      const fnA = track(this._makeBuffer(T));
      const fnB = track(this._makeBuffer(T));
      const funcStartsBuf = track(this._makeBuffer(T));

      enc = this.device.createCommandEncoder();
      this._dispatch(
        enc,
        await this._pipeline('init_brace', shaders.init_brace),
        [srcBuf, tokKind, tokStart, tokEnd, braceA, gmeta],
        T
      );
      const braceScan = await this._scanI32(enc, braceA, braceB, T);
      this._dispatch(
        enc,
        await this._pipeline('mark_fn', shaders.mark_fn),
        [srcBuf, tokKind, tokStart, tokEnd, fnA, gmeta, braceScan.resultBuf],
        T
      );
      const fnScan = await this._scanU32(enc, fnA, fnB, T);
      this._dispatch(
        enc,
        await this._pipeline('scatter_fn', shaders.scatter_fn),
        [srcBuf, tokKind, tokStart, tokEnd, fnScan.resultBuf, funcStartsBuf, gmeta],
        T
      );
      const p1bDispatches = 3 + braceScan.dispatches + fnScan.dispatches;
      totalDispatches += p1bDispatches;
      this.device.queue.submit([enc.finish()]);

      const gmeta2 = await this._readU32(gmeta, 8);
      const F = gmeta2[1];
      phases.push({ name: 'Fn Discovery', dispatches: p1bDispatches, detail: `${F} fn(s)` });

      if (F === 0) {
        return { ok: false, status: 'empty', error: 'トップレベル関数 (fn ...) が見つかりませんでした。', phases, dispatches: totalDispatches };
      }

      const funcStarts = await this._readU32(funcStartsBuf, F);
      const cfPipe = await this._pipeline('control_flow', shaders.control_flow);
      const cfPlanCap = 16384;
      const cfResBuf = track(this._makeBuffer(12));
      const paramNamesBuf = track(this._makeBuffer(128));
      const planBuf = track(this._makeBuffer(cfPlanCap * 2));
      const cfDiagsBuf = track(this._makeBuffer(3));

      const compiledFuncs = [];
      let totalInstrs = 0;
      let cfDispatches = 0;

      for (let fi = 0; fi < F; fi += 1) {
        const rs = funcStarts[fi];
        const re = fi + 1 < F ? funcStarts[fi + 1] : T;
        const fStartOne = track(this._makeBuffer(new Uint32Array([rs])));
        const fEndOne = track(this._makeBuffer(new Uint32Array([re])));
        const gmetaCf = track(this._makeBuffer(new Uint32Array([T, 1, L, 0, 0, 0, 0, 0])));

        enc = this.device.createCommandEncoder();
        this._dispatch(
          enc,
          cfPipe,
          [
            srcBuf,
            tokKind,
            tokStart,
            tokEnd,
            opsBuf,
            null,
            fStartOne,
            fEndOne,
            cfResBuf,
            paramNamesBuf,
            planBuf,
            cfDiagsBuf,
            gmetaCf,
          ],
          1
        );
        cfDispatches += 1;
        totalDispatches += 1;
        this.device.queue.submit([enc.finish()]);

        const cfRes = await this._readU32(cfResBuf, 12);
        const st = cfRes[7];
        if (st !== 0) {
          const diag = await this._readU32(cfDiagsBuf, 3);
          const snippet = sourceText.slice(diag[1], Math.max(diag[1] + 1, diag[2]));
          return {
            ok: false,
            status: 'rejected',
            error: `GPU Control-Flow Frontend 拒否 (${CF_STATE_LABELS[st] ?? `state=${st}`}, diag=${diag[0]}, pos=${diag[1]}..${diag[2]}${snippet ? ` "${snippet}"` : ''})`,
            phases,
            dispatches: totalDispatches,
          };
        }

        const nameStart = cfRes[0];
        const nameEnd = cfRes[1];
        const nameBytes = bytes.slice(nameStart, nameEnd);
        const name = new TextDecoder().decode(nameBytes);
        const paramCount = cfRes[2];
        const localCount = cfRes[3];
        const instrCount = cfRes[4];
        const ntemps = cfRes[9];

        const rawPlan = await this._readU32(planBuf, Math.max(1, instrCount * 2));
        const instructions = [];
        for (let k = 0; k < instrCount; k += 1) {
          const op = rawPlan[k * 2];
          const imm = rawPlan[k * 2 + 1];
          instructions.push({
            op,
            imm,
            mnemonic: OPCODE_NAMES[op] ?? `0x${op.toString(16).padStart(2, '0')}`,
          });
        }

        compiledFuncs.push({
          id: fi,
          name,
          nameBytes,
          paramCount,
          localCount,
          ntemps,
          instrStart: totalInstrs,
          instrCount,
          instructions,
          calls: [],
        });
        totalInstrs += instrCount;
      }

      phases.push({ name: 'Control Frontend', dispatches: cfDispatches, detail: `${totalInstrs} typed ops` });

      const sharedParams = compiledFuncs[0].paramCount;
      for (const fn of compiledFuncs) {
        if (fn.paramCount !== sharedParams) {
          return {
            ok: false,
            status: 'rejected',
            error: `Fallback Control Encoder は同一引数個数のみ対応（${compiledFuncs[0].name}: ${sharedParams}, ${fn.name}: ${fn.paramCount}）。複数関数・異シグネチャには maxStorageBuffers >= 21 が必要です。`,
            phases,
            dispatches: totalDispatches,
          };
        }
      }

      const I = Math.max(1, totalInstrs);
      const instrFlat = new Uint32Array(I * 4);
      let cursor = 0;
      for (const fn of compiledFuncs) {
        for (const ins of fn.instructions) {
          instrFlat[cursor * 4] = ins.op;
          instrFlat[cursor * 4 + 1] = ins.imm >>> 0;
          cursor += 1;
        }
      }

      let totalNameBytes = 0;
      for (const fn of compiledFuncs) totalNameBytes += fn.nameBytes.length;
      const namesFlat = new Uint32Array(Math.max(1, totalNameBytes));
      const funcsFlat = new Uint32Array(F * 8);
      let nameOff = 0;
      for (let fi = 0; fi < F; fi += 1) {
        const fn = compiledFuncs[fi];
        for (let j = 0; j < fn.nameBytes.length; j += 1) {
          namesFlat[nameOff + j] = fn.nameBytes[j];
        }
        funcsFlat[fi * 8 + 0] = nameOff;
        funcsFlat[fi * 8 + 1] = fn.nameBytes.length;
        funcsFlat[fi * 8 + 2] = fn.paramCount;
        funcsFlat[fi * 8 + 3] = fn.localCount;
        funcsFlat[fi * 8 + 4] = fn.instrStart;
        funcsFlat[fi * 8 + 5] = fn.instrCount;
        nameOff += fn.nameBytes.length;
      }

      const instrsBuf = track(this._makeBuffer(instrFlat));
      const funcsBuf = track(this._makeBuffer(funcsFlat));
      const namesBuf = track(this._makeBuffer(namesFlat));
      const opsOutBuf = track(this._makeBuffer(I * 4));
      const lenA = track(this._makeBuffer(I));
      const lenB = track(this._makeBuffer(I));
      const lenSrc = track(this._makeBuffer(I));
      const offsetsBuf = track(this._makeBuffer(I));
      const totalsBuf = track(this._makeBuffer(F));
      const basesBuf = track(this._makeBuffer(F));
      const bodyLensBuf = track(this._makeBuffer(F));
      const bodyEntriesA = track(this._makeBuffer(F));
      const bodyEntriesB = track(this._makeBuffer(F));
      const exportEntriesA = track(this._makeBuffer(F));
      const exportEntriesB = track(this._makeBuffer(F));
      const instrBytesCap = Math.max(64, I * 6);
      const instrBytesBuf = track(this._makeBuffer(instrBytesCap));
      const modCap = Math.max(512, 128 + totalNameBytes + F * 32 + instrBytesCap);
      const moduleBytesBuf = track(this._makeBuffer(modCap));
      const infoBuf = track(this._makeBuffer(16));

      enc = this.device.createCommandEncoder();
      let encDispatches = 0;

      this._dispatch(
        enc,
        await this._pipeline('control_ops', shaders.control_ops),
        [instrsBuf, null, opsOutBuf, lenA, lenSrc],
        I
      );
      encDispatches += 1;

      const lenScan = await this._scanU32(enc, lenA, lenB, I);
      encDispatches += lenScan.dispatches;

      this._dispatch(
        enc,
        await this._pipeline('control_offsets', shaders.control_offsets),
        [lenSrc, lenScan.resultBuf, offsetsBuf],
        I
      );
      encDispatches += 1;

      this._dispatch(
        enc,
        await this._pipeline('control_totals', shaders.control_totals),
        [funcsBuf, lenScan.resultBuf, lenSrc, totalsBuf, basesBuf, bodyLensBuf, bodyEntriesA],
        F
      );
      encDispatches += 1;

      this._dispatch(
        enc,
        await this._pipeline('control_bytes', shaders.control_bytes),
        [opsOutBuf, lenSrc, offsetsBuf, instrBytesBuf],
        I
      );
      encDispatches += 1;

      const bodyScan = await this._scanU32(enc, bodyEntriesA, bodyEntriesB, F);
      encDispatches += bodyScan.dispatches;

      this._dispatch(
        enc,
        await this._pipeline('control_frame_plan', shaders.control_frame_plan),
        [funcsBuf, namesBuf, bodyEntriesA, exportEntriesA, moduleBytesBuf, infoBuf],
        1
      );
      encDispatches += 1;

      const exportScan = await this._scanU32(enc, exportEntriesA, exportEntriesB, F);
      encDispatches += exportScan.dispatches;

      this._dispatch(
        enc,
        await this._pipeline('control_frame_functions', shaders.control_frame_functions),
        [funcsBuf, namesBuf, bodyLensBuf, bodyScan.resultBuf, exportScan.resultBuf, infoBuf, moduleBytesBuf],
        F
      );
      encDispatches += 1;

      this._dispatch(
        enc,
        await this._pipeline('control_frame_bodies', shaders.control_frame_bodies),
        [totalsBuf, basesBuf, bodyScan.resultBuf, infoBuf, instrBytesBuf, bodyLensBuf, funcsBuf, moduleBytesBuf],
        F
      );
      encDispatches += 1;

      totalDispatches += encDispatches;
      this.device.queue.submit([enc.finish()]);

      const info = await this._readU32(infoBuf, 16);
      const moduleSize = info[0];
      if (moduleSize < 8 || moduleSize > modCap) {
        return {
          ok: false,
          status: 'rejected',
          error: `GPU Wasm モジュール長が異常です (${moduleSize} bytes)`,
          phases,
          dispatches: totalDispatches,
        };
      }

      const rawModU32 = await this._readU32(moduleBytesBuf, moduleSize);
      const wasmBytes = new Uint8Array(moduleSize);
      for (let i = 0; i < moduleSize; i += 1) wasmBytes[i] = rawModU32[i] & 0xff;

      const validationErr = await this.device.popErrorScope();
      if (validationErr) {
        throw new Error(`WebGPU validation error: ${validationErr.message}`);
      }

      phases.push({ name: 'Wasm Encode & Frame', dispatches: encDispatches, detail: `${moduleSize} B module` });

      const elapsedMs = performance.now() - t0;
      const { instance } = await WebAssembly.instantiate(wasmBytes, {});

      return {
        ok: true,
        status: 'ok',
        mode: 'control-flow',
        wasmBytes,
        instance,
        elapsedMs,
        dispatches: totalDispatches,
        encoderDispatches: encDispatches,
        phases,
        functions: compiledFuncs,
        totalInstructions: totalInstrs,
        moduleSize,
        sectionOffsets: {
          type: info[1],
          func: info[2],
          memory: info[3],
          export: info[4],
          code: info[5],
        },
      };
    } catch (err) {
      try {
        await this.device.popErrorScope();
      } catch {
        // ignore secondary pop
      }
      throw err;
    } finally {
      for (const b of buffersToDestroy) {
        try {
          b.destroy();
        } catch {
          // ignore
        }
      }
    }
  }
}

export function runRandomMul32Burst(mul32Fn, count = 1250) {
  const edgeCases = [
    [0, 0],
    [0, 1],
    [1, 0],
    [1, 1],
    [0xffffffff, 1],
    [0xffffffff, 0xffffffff],
    [0x80000000, 2],
    [0x12345678, 0x9abcdef1],
    [12345, 6789],
    [65535, 65537],
  ];
  let seed = 0x5eed12f0;
  const nextU32 = () => {
    seed ^= seed << 13;
    seed ^= seed >>> 17;
    seed ^= seed << 5;
    return seed >>> 0;
  };

  const t0 = performance.now();
  let passed = 0;
  let firstFailure = null;
  const samples = [];

  for (let i = 0; i < count; i += 1) {
    const [a, b] = i < edgeCases.length ? edgeCases[i] : [nextU32(), nextU32()];
    const got = mul32Fn(a, b) >>> 0;
    const expected = Math.imul(a, b) >>> 0;
    if (got === expected) {
      passed += 1;
      if (samples.length < 6) samples.push({ a, b, got, expected });
    } else if (!firstFailure) {
      firstFailure = { index: i, a, b, got, expected };
    }
  }

  return {
    total: count,
    passed,
    failed: count - passed,
    elapsedMs: performance.now() - t0,
    firstFailure,
    samples,
  };
}
