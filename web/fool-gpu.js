// Browser WebGPU compiler for fool-lang (Draft 11).
// Executes the exact WGSL compute shaders from gpu/compiler/wgsl.py and
// gpu/compiler/wasm_wgsl.py directly via navigator.gpu:
//   1. Draft 11 Control-Flow Pipeline (mul32, for, if/else, let, shifts, // comments -> Wasm 1.0)
//   2. Expression Pipeline (1-arg u32 expressions with rule-table precedence)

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
  0x20: 'local.get',
  0x21: 'local.set',
  0x22: 'local.tee',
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
  // `var<private>` variables per shader module.
  // 1) Write `emit()` directly to the `plan` storage buffer (removes 128 KiB `out`).
  // 2) Shrink per-thread parser stacks so total `var<private>` is 5,316 bytes (< 8,192 B):
  //    locals(32)=512B + temps(32)=128B + pf(32)=768B + ef(64)=1280B
  //    + nodes(128)=2048B + val(128)=512B + scalars=68B = 5,316 bytes.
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
    const targetBuffers = Math.min(15, maxSupported);
    if (targetBuffers < 13) {
      return {
        compiler: null,
        bundle,
        reason: `WebGPU アダプタの maxStorageBuffersPerShaderStage (${maxSupported}) が Draft 11 Control Flow シェーダの要件 (13) を満たしていません。`,
      };
    }
    const device = await adapter.requestDevice({
      requiredLimits: {
        maxStorageBuffersPerShaderStage: targetBuffers,
      },
    });
    const info = adapter.info ?? { vendor: 'WebGPU', architecture: '', description: '' };
    const label = [info.vendor, info.architecture, info.description].filter(Boolean).join(' / ') || 'WebGPU Device';
    return {
      compiler: new FoolGpuCompiler(bundle, device, {
        label,
        maxStorageBuffers: targetBuffers,
        hasControlFlow: Boolean(bundle.has_control_flow && bundle.shaders?.control_flow),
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

  _makeBuffer(typedArrayOrCount, isFloat = false) {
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

  async compileControlFlow(sourceText, { flipPrecedence = false } = {}) {
    const shaders = this.bundle.shaders;
    if (!shaders.control_flow || !shaders.control_ops) {
      throw new Error('Draft 11 Control-Flow WGSL シェーダがバンドルに含まれていません（CI ビルド待ち）。');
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
      // ---- Phase 1A: Tokenize + Prefix Scan + Scatter Tokens ----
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

      // ---- Phase 1B: Brace Depth + Function Discovery ----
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

      // ---- Phase 2: Draft 11 Control-Flow Frontend Kernel (per function) ----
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
            null, // binding 5 (types) is unused in control_flow_shader; omit for layout: 'auto'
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
          name,
          nameBytes,
          paramCount,
          localCount,
          ntemps,
          instrStart: totalInstrs,
          instrCount,
          instructions,
        });
        totalInstrs += instrCount;
      }

      phases.push({ name: 'Control Frontend', dispatches: cfDispatches, detail: `${totalInstrs} typed ops` });

      // Validate shared param_count constraint of control_frame_plan_shader.
      const sharedParams = compiledFuncs[0].paramCount;
      for (const fn of compiledFuncs) {
        if (fn.paramCount !== sharedParams) {
          return {
            ok: false,
            status: 'rejected',
            error: `GPU Control Wasm Encoder は同一モジュール内の全関数で同じ引数個数を要求します（${compiledFuncs[0].name}: ${sharedParams}, ${fn.name}: ${fn.paramCount}）。`,
            phases,
            dispatches: totalDispatches,
          };
        }
      }

      // ---- Phase 3: Draft 11 Control Wasm Encoder (all on GPU!) ----
      const I = Math.max(1, totalInstrs);
      const instrFlat = new Uint32Array(I * 4);
      let cursor = 0;
      for (const fn of compiledFuncs) {
        for (const ins of fn.instructions) {
          instrFlat[cursor * 4] = ins.op;
          instrFlat[cursor * 4 + 1] = ins.imm >>> 0;
          instrFlat[cursor * 4 + 2] = 0;
          instrFlat[cursor * 4 + 3] = 0;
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
        funcsFlat[fi * 8 + 6] = 0;
        funcsFlat[fi * 8 + 7] = 0;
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

      // 3.1 control_ops (binding 1 funcs is unused in shader; omit for layout: 'auto')
      this._dispatch(
        enc,
        await this._pipeline('control_ops', shaders.control_ops),
        [instrsBuf, null, opsOutBuf, lenA, lenSrc],
        I
      );
      encDispatches += 1;

      // 3.2 scan_u32(lengths)
      const lenScan = await this._scanU32(enc, lenA, lenB, I);
      encDispatches += lenScan.dispatches;

      // 3.3 control_offsets
      this._dispatch(
        enc,
        await this._pipeline('control_offsets', shaders.control_offsets),
        [lenSrc, lenScan.resultBuf, offsetsBuf],
        I
      );
      encDispatches += 1;

      // 3.4 control_totals
      this._dispatch(
        enc,
        await this._pipeline('control_totals', shaders.control_totals),
        [funcsBuf, lenScan.resultBuf, lenSrc, totalsBuf, basesBuf, bodyLensBuf, bodyEntriesA],
        F
      );
      encDispatches += 1;

      // 3.5 control_bytes
      this._dispatch(
        enc,
        await this._pipeline('control_bytes', shaders.control_bytes),
        [opsOutBuf, lenSrc, offsetsBuf, instrBytesBuf],
        I
      );
      encDispatches += 1;

      // 3.6 scan_u32(body_entries)
      const bodyScan = await this._scanU32(enc, bodyEntriesA, bodyEntriesB, F);
      encDispatches += bodyScan.dispatches;

      // 3.7 control_frame_plan
      this._dispatch(
        enc,
        await this._pipeline('control_frame_plan', shaders.control_frame_plan),
        [funcsBuf, namesBuf, bodyEntriesA, exportEntriesA, moduleBytesBuf, infoBuf],
        1
      );
      encDispatches += 1;

      // 3.8 scan_u32(export_entries)
      const exportScan = await this._scanU32(enc, exportEntriesA, exportEntriesB, F);
      encDispatches += exportScan.dispatches;

      // 3.9 control_frame_functions
      this._dispatch(
        enc,
        await this._pipeline('control_frame_functions', shaders.control_frame_functions),
        [funcsBuf, namesBuf, bodyLensBuf, bodyScan.resultBuf, exportScan.resultBuf, infoBuf, moduleBytesBuf],
        F
      );
      encDispatches += 1;

      // 3.10 control_frame_bodies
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

export function runRandomMul32Burst(mul32Fn, count = 1200) {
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
  let seed = 0x5eed11f0;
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
