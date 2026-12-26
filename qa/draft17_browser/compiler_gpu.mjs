/**
 * Draft 18: Full In-Browser WebGPU Compiler for fool-lang.
 *
 * Runs the complete 3-phase GPU compiler pipeline directly in the browser via
 * `navigator.gpu` using the static SSOT WGSL bundle exported by
 * `gpu/compiler/browser_bundle.py`:
 *   - Phase 1 (wgsl.py)         : tokenize, prefix scans, scatter_tokens, brace depth, fn placement
 *   - Phase 2 (program_ir.py)   : capacity estimation, declarations, duplicate check, call scan,
 *                                 call graph, transitive closure, iterative frontend (parse,
 *                                 typecheck, local numbering, return analysis, IR emission),
 *                                 call-graph fixup + closure
 *   - Phase 3 (program_wasm.py) : opcode validation/lengths, prefix scan, offsets, totals,
 *                                 instruction bytes, body/export entry sizes & scans,
 *                                 module framing (layout, funcs, bodies)
 *
 * Host JavaScript responsibilities are strictly limited to WebGPU host duties:
 * UTF-8 byte upload, GPU buffer allocation/pooling, compute dispatch encoding,
 * host-driven `pir_front` convergence loop matching `gpu/compiler/program_ir.py`,
 * and GPU readback of the finished Wasm module bytes.
 *
 * No JavaScript tokenizer/parser/emitter, no saved G0, no server `/api/compile`,
 * and no precomputed IR/Wasm is ever used here.
 */

const WORKGROUP_SIZE = 64;
const SENTINEL = 0xffffffff;
const STATE_OK = 0;
const ST_OK = 1;

export const GPU_HOST_RESPONSIBILITIES = {
  phase1_tokenize_and_placement: {
    gpu: [
      'tokenize (incl. // line-comment skipping)',
      'scan_u32 / scan_i32 Hillis-Steele prefix scans',
      'scatter_tokens (packed 3-binding storage pool)',
      'init_brace, mark_fn, scatter_fn',
    ],
    host: [
      'UTF-8 encode source to u32-per-byte upload buffer',
      'allocate storage buffers and submit Phase 1 command encoder',
      'read back token count T, function count F_gpu, func_starts, tok_start, tok_end',
    ],
  },
  phase2_program_ir: {
    gpu: [
      'pir_cap per-function capacity estimation (packed)',
      'pir_ptok parameter-type token classification',
      'pir_decl header parsing & signatures (packed)',
      'pir_dup duplicate function detection',
      'pir_call_scan & pir_graph call resolution & call table (packed)',
      'pir_clo_init / pir_clo_step / pir_clo_finish recursion closure',
      'pir_front statement/expression parse, typecheck, local numbering, return analysis, IR emission (packed)',
      'pir_fixup & second closure pass',
    ],
    host: [
      'exclusive prefix sums of GPU-estimated per-function capacities',
      'drive pir_front convergence loop (update gmeta[3] & active mask, read res/fstate status)',
      'read back GPU diagnostics or GPU-emitted instruction plan arrays',
    ],
  },
  phase3_program_wasm: {
    gpu: [
      'program_ops opcode/local/call/depth/memarg validation & LEB lengths',
      'scan_u32 instruction length prefix scan',
      'program_offsets, program_totals, program_bytes (ULEB/SLEB instruction encoding)',
      'program_body_entries, program_body_lens, program_frame_sizes, program_export_entries',
      'program_frame_bodies, program_frame_funcs, program_frame_layout (full Wasm module bytes)',
    ],
    host: [
      'pack GPU-emitted plan integer rows and UTF-8 name bytes for upload',
      'dispatch Phase 3 kernels in one command encoder',
      'read back GPU-written module_buf[0..info[0]] and validate byte range <= 255',
    ],
  },
};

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

function wgCount(n) {
  return Math.ceil(n / WORKGROUP_SIZE);
}

function align4(byteSize) {
  const n = Math.max(4, Math.floor(byteSize));
  return (n + 3) & ~3;
}

function closureReaches(cloRows, F, nw, a, b) {
  if (a < 0 || a >= F || b < 0 || b >= F) return false;
  return ((cloRows[a * nw + (b >>> 5)] >>> (b & 31)) & 1) !== 0;
}

function sortDiags(diags) {
  diags.sort((a, b) => {
    if (a.start !== b.start) return a.start - b.start;
    if (a.end !== b.end) return a.end - b.end;
    if (a.code !== b.code) return a.code < b.code ? -1 : 1;
    const aa = (a.args || []).join(',');
    const bb = (b.args || []).join(',');
    return aa < bb ? -1 : aa > bb ? 1 : 0;
  });
  return diags;
}

export class BrowserWebGpuCompiler {
  constructor(device, bundle) {
    this.device = device;
    this.bundle = bundle;
    this.consts = bundle.constants;
    this.modules = new Map();
    this.pipelines = new Map();
    this.shaderCompilation = [];
    this.firstShaderError = null;

    // Upload static language/v1.fool rule tables once per compiler instance.
    const opsU32 = new Uint32Array(bundle.rules.ops);
    const typesU32 = new Uint32Array(bundle.rules.types);
    this.opsBuf = this._createPermanentU32(opsU32, 'rules.ops');
    this.opsWords = opsU32.length;
    this.typesBuf = this._createPermanentU32(typesU32, 'rules.types');
    this.typesWords = typesU32.length;

    // Per-compile counters (reset at start of compile())
    this._resetCounters();
    this._tempBuffers = [];
  }

  _resetCounters() {
    this.counters = {
      dispatches: 0,
      readbacks: 0,
      readback_bytes: 0,
      upload_bytes: 0,
      queue_submits: 0,
      pipeline_creations: 0,
      pipeline_cache_hits: 0,
      shader_compilations: 0,
    };
  }

  _submit(commandBuffers) {
    this.device.queue.submit(commandBuffers);
    this.counters.queue_submits += 1;
  }

  _createPermanentU32(arr, label) {
    const size = align4(arr.byteLength);
    const buf = this.device.createBuffer({
      label,
      size,
      usage: GPUBufferUsage.STORAGE | GPUBufferUsage.COPY_SRC | GPUBufferUsage.COPY_DST,
    });
    this.device.queue.writeBuffer(buf, 0, arr);
    return buf;
  }

  destroy() {
    this.opsBuf.destroy();
    this.typesBuf.destroy();
  }

  _allocStorage(byteSize, label = '') {
    const size = align4(byteSize);
    const buf = this.device.createBuffer({
      label,
      size,
      usage: GPUBufferUsage.STORAGE | GPUBufferUsage.COPY_SRC | GPUBufferUsage.COPY_DST,
    });
    this._tempBuffers.push(buf);
    return buf;
  }

  _uploadU32(arr, label = '') {
    const u32 = arr instanceof Uint32Array ? arr : new Uint32Array(arr);
    const buf = this._allocStorage(Math.max(4, u32.byteLength), label);
    if (u32.byteLength > 0) {
      this.device.queue.writeBuffer(buf, 0, u32);
      this.counters.upload_bytes += u32.byteLength;
    }
    return buf;
  }

  async _readU32(buf, byteOffset = 0, byteLength = null) {
    const len = byteLength === null ? buf.size - byteOffset : byteLength;
    if (len <= 0) return new Uint32Array(0);
    const alignedLen = align4(len);
    const staging = this.device.createBuffer({
      label: 'readback.staging',
      size: alignedLen,
      usage: GPUBufferUsage.MAP_READ | GPUBufferUsage.COPY_DST,
    });
    try {
      const cmd = this.device.createCommandEncoder({ label: 'readback' });
      cmd.copyBufferToBuffer(buf, byteOffset, staging, 0, alignedLen);
      this._submit([cmd.finish()]);
      await staging.mapAsync(GPUMapMode.READ);
      const copy = new Uint32Array(staging.getMappedRange().slice(0, len));
      staging.unmap();
      this.counters.readbacks += 1;
      this.counters.readback_bytes += len;
      return copy;
    } finally {
      staging.destroy();
    }
  }

  async _getPipeline(shaderName) {
    const cached = this.pipelines.get(shaderName);
    if (cached) {
      this.counters.pipeline_cache_hits += 1;
      return cached;
    }
    const spec = this.bundle.shaders[shaderName];
    if (!spec) {
      throw new Error(`Missing shader ${shaderName} in WGSL bundle`);
    }
    let mod = this.modules.get(shaderName);
    if (!mod) {
      mod = this.device.createShaderModule({ label: shaderName, code: spec.code });
      const info = await mod.getCompilationInfo();
      const errors = info.messages.filter((m) => m.type === 'error');
      const warnings = info.messages.filter((m) => m.type === 'warning');
      this.shaderCompilation.push({
        name: shaderName,
        packed: Boolean(spec.packed),
        original_binding_count: spec.original_binding_count,
        binding_count: spec.binding_count,
        sha256: spec.sha256,
        bytes: spec.bytes,
        ok: errors.length === 0,
        error_count: errors.length,
        warning_count: warnings.length,
        errors: errors.map((e) => ({ line: e.lineNum, col: e.linePos, message: e.message })),
      });
      this.counters.shader_compilations += 1;
      if (errors.length > 0) {
        if (!this.firstShaderError) {
          this.firstShaderError = {
            shader: shaderName,
            line: errors[0].lineNum,
            col: errors[0].linePos,
            message: errors[0].message,
          };
        }
        throw new Error(
          `WGSL compilation failed for ${shaderName}: line ${errors[0].lineNum}:${errors[0].linePos} ${errors[0].message}`
        );
      }
      this.modules.set(shaderName, mod);
    }

    const bglEntries = [];
    if (spec.packed) {
      bglEntries.push(
        { binding: 0, visibility: GPUShaderStage.COMPUTE, buffer: { type: 'read-only-storage' } },
        { binding: 1, visibility: GPUShaderStage.COMPUTE, buffer: { type: 'storage' } },
        { binding: 2, visibility: GPUShaderStage.COMPUTE, buffer: { type: 'read-only-storage' } }
      );
    } else {
      for (const b of spec.bindings) {
        bglEntries.push({
          binding: b.slot,
          visibility: GPUShaderStage.COMPUTE,
          buffer: { type: b.access === 'ro' ? 'read-only-storage' : 'storage' },
        });
      }
    }

    const bgl = this.device.createBindGroupLayout({
      label: `${shaderName}.bgl`,
      entries: bglEntries,
    });
    const layout = this.device.createPipelineLayout({
      label: `${shaderName}.layout`,
      bindGroupLayouts: [bgl],
    });
    const pipeline = await this.device.createComputePipelineAsync({
      label: shaderName,
      layout,
      compute: { module: mod, entryPoint: 'main' },
    });
    const entry = { pipeline, bgl, spec };
    this.pipelines.set(shaderName, entry);
    this.counters.pipeline_creations += 1;
    return entry;
  }

  /**
   * Pre-compile all core non-scan shaders so cold shader errors are caught upfront.
   */
  async validateAllCoreShaders() {
    const coreNames = Object.keys(this.bundle.shaders).filter(
      (n) => !n.startsWith('scan_u32_') && !n.startsWith('scan_i32_')
    );
    // Also validate scan_u32_1 and scan_i32_1
    coreNames.push('scan_u32_1', 'scan_i32_1');
    for (const name of coreNames) {
      await this._getPipeline(name);
    }
    return {
      validated_count: coreNames.length,
      first_shader_error: this.firstShaderError,
      shader_compilation: [...this.shaderCompilation],
    };
  }

  async _encodeDirect(cp, shaderName, buffers, count) {
    if (count <= 0) return;
    const { pipeline, bgl } = await this._getPipeline(shaderName);
    const bg = this.device.createBindGroup({
      label: `${shaderName}.bg`,
      layout: bgl,
      entries: buffers.map((buf, idx) => ({
        binding: idx,
        resource: { buffer: buf },
      })),
    });
    cp.setPipeline(pipeline);
    cp.setBindGroup(0, bg);
    cp.dispatchWorkgroups(wgCount(count));
    this.counters.dispatches += 1;
  }

  /**
   * Build 3-binding storage pools for a packed shader.
   * `slotSpecs`: array of `{ buf, words, initCopy? }` matching `spec.bindings`.
   */
  _buildPoolLayout(spec, slotSpecs) {
    const M = spec.bindings.length;
    if (slotSpecs.length !== M) {
      throw new Error(`Packed shader slot count mismatch: got ${slotSpecs.length}, expected ${M}`);
    }
    const meta = new Uint32Array(M * 2);
    let roWords = 0;
    let rwWords = 0;
    const roCopies = [];
    const rwCopies = [];
    const slotOffsets = new Array(M);

    for (let i = 0; i < M; i++) {
      const b = spec.bindings[i];
      const s = slotSpecs[i];
      const words = Math.max(1, s.words);
      if (b.access === 'ro') {
        meta[i * 2] = roWords;
        meta[i * 2 + 1] = words;
        slotOffsets[i] = { pool: 'ro', wordOffset: roWords, words };
        roCopies.push({ buf: s.buf, dstWordOffset: roWords, words });
        roWords += words;
      } else {
        meta[i * 2] = rwWords;
        meta[i * 2 + 1] = words;
        slotOffsets[i] = { pool: 'rw', wordOffset: rwWords, words };
        rwCopies.push({ buf: s.buf, dstWordOffset: rwWords, words, initCopy: s.initCopy !== false });
        rwWords += words;
      }
    }

    const roPool = this._allocStorage(Math.max(1, roWords) * 4, 'pool.ro');
    const rwPool = this._allocStorage(Math.max(1, rwWords) * 4, 'pool.rw');
    const metaBuf = this._uploadU32(meta, 'pool.meta');

    return {
      roPool,
      rwPool,
      metaBuf,
      roCopies,
      rwCopies,
      slotOffsets,
      copyIn(cmd) {
        for (const c of roCopies) {
          cmd.copyBufferToBuffer(c.buf, 0, roPool, c.dstWordOffset * 4, c.words * 4);
        }
        for (const c of rwCopies) {
          if (c.initCopy) {
            cmd.copyBufferToBuffer(c.buf, 0, rwPool, c.dstWordOffset * 4, c.words * 4);
          }
        }
      },
      copyOut(cmd) {
        for (const c of rwCopies) {
          cmd.copyBufferToBuffer(rwPool, c.dstWordOffset * 4, c.buf, 0, c.words * 4);
        }
      },
    };
  }

  /**
   * Dispatch a packed shader inside `cmd` (must NOT have an active compute pass).
   */
  async _dispatchPackedInCmd(cmd, shaderName, slotSpecs, count) {
    if (count <= 0) return;
    const { pipeline, bgl, spec } = await this._getPipeline(shaderName);
    if (!spec.packed) {
      const cp = cmd.beginComputePass({ label: shaderName });
      await this._encodeDirect(cp, shaderName, slotSpecs.map((s) => s.buf), count);
      cp.end();
      return;
    }
    const pool = this._buildPoolLayout(spec, slotSpecs);
    pool.copyIn(cmd);
    const bg = this.device.createBindGroup({
      label: `${shaderName}.packed.bg`,
      layout: bgl,
      entries: [
        { binding: 0, resource: { buffer: pool.roPool } },
        { binding: 1, resource: { buffer: pool.rwPool } },
        { binding: 2, resource: { buffer: pool.metaBuf } },
      ],
    });
    const cp = cmd.beginComputePass({ label: shaderName });
    cp.setPipeline(pipeline);
    cp.setBindGroup(0, bg);
    cp.dispatchWorkgroups(wgCount(count));
    cp.end();
    this.counters.dispatches += 1;
    pool.copyOut(cmd);
  }

  async _encodeScan(cp, kind, srcBuf, dstBuf, n) {
    const steps = scanSteps(n);
    let cur = srcBuf;
    let other = dstBuf;
    for (const off of steps) {
      await this._encodeDirect(cp, `scan_${kind}_${off}`, [cur, other], n);
      const tmp = cur;
      cur = other;
      other = tmp;
    }
    return cur;
  }

  // ---------------------------------------------------------------------------
  // Phase 1: Tokenizer + Token Scatter + Brace Depth + Function Placement
  // ---------------------------------------------------------------------------
  async _runPhase1(rawBytes) {
    const L = rawBytes.length;
    const N = nextPow2(Math.max(1, L));
    const Tmax = Math.max(1, L);

    const srcWords = new Uint32Array(N);
    for (let i = 0; i < L; i++) srcWords[i] = rawBytes[i];
    const srcBuf = this._uploadU32(srcWords, 'p1.src');
    const metaBuf = this._uploadU32([0, 0, L, 0, 0, 0, 0, 0], 'p1.meta');

    const scanA = this._allocStorage(N * 4, 'p1.scan_a');
    const scanB = this._allocStorage(N * 4, 'p1.scan_b');
    const byteKind = this._allocStorage(N * 4, 'p1.byte_kind');
    const byteLen = this._allocStorage(N * 4, 'p1.byte_len');
    const tokKind = this._allocStorage(Tmax * 4, 'p1.tok_kind');
    const tokStart = this._allocStorage(Tmax * 4, 'p1.tok_start');
    const tokEnd = this._allocStorage(Tmax * 4, 'p1.tok_end');
    const depthA = this._allocStorage(Tmax * 4, 'p1.depth_a');
    const braceA = this._allocStorage(Tmax * 4, 'p1.brace_a');
    const braceB = this._allocStorage(Tmax * 4, 'p1.brace_b');
    const fnA = this._allocStorage(Tmax * 4, 'p1.fn_a');
    const fnB = this._allocStorage(Tmax * 4, 'p1.fn_b');
    const funcStarts = this._allocStorage(Tmax * 4, 'p1.func_starts');

    const cmd = this.device.createCommandEncoder({ label: 'phase1' });

    // 1a. tokenize + owner prefix scan
    let cp = cmd.beginComputePass({ label: 'p1.tok' });
    await this._encodeDirect(
      cp,
      'tokenize',
      [srcBuf, this.opsBuf, scanA, byteKind, byteLen, metaBuf],
      N
    );
    const ownerScan = await this._encodeScan(cp, 'u32', scanA, scanB, N);
    cp.end();

    // 1b. scatter_tokens (packed, 9 bindings -> 3 pool bindings)
    await this._dispatchPackedInCmd(
      cmd,
      'scatter_tokens',
      [
        { buf: srcBuf, words: N },
        { buf: byteKind, words: N },
        { buf: byteLen, words: N },
        { buf: ownerScan, words: N },
        { buf: tokKind, words: Tmax, initCopy: false },
        { buf: tokStart, words: Tmax, initCopy: false },
        { buf: tokEnd, words: Tmax, initCopy: false },
        { buf: depthA, words: Tmax, initCopy: false },
        { buf: metaBuf, words: 8, initCopy: true },
      ],
      N
    );

    // 1c. brace depth + fn keyword mark + scan + scatter_fn
    cp = cmd.beginComputePass({ label: 'p1.fn' });
    await this._encodeDirect(
      cp,
      'init_brace',
      [srcBuf, tokKind, tokStart, tokEnd, braceA, metaBuf],
      Tmax
    );
    const braceScan = await this._encodeScan(cp, 'i32', braceA, braceB, Tmax);
    await this._encodeDirect(
      cp,
      'mark_fn',
      [srcBuf, tokKind, tokStart, tokEnd, fnA, metaBuf, braceScan],
      Tmax
    );
    const fnScan = await this._encodeScan(cp, 'u32', fnA, fnB, Tmax);
    await this._encodeDirect(
      cp,
      'scatter_fn',
      [srcBuf, tokKind, tokStart, tokEnd, fnScan, funcStarts, metaBuf],
      Tmax
    );
    cp.end();

    this._submit([cmd.finish()]);

    const metaVals = await this._readU32(metaBuf, 0, 32);
    const T = metaVals[0];
    const F_gpu = metaVals[1];
    const starts =
      F_gpu > 0 ? Array.from(await this._readU32(funcStarts, 0, F_gpu * 4)) : [];
    const tokStartArr = T > 0 ? await this._readU32(tokStart, 0, T * 4) : new Uint32Array(0);
    const tokEndArr = T > 0 ? await this._readU32(tokEnd, 0, T * 4) : new Uint32Array(0);

    return {
      L,
      N,
      Tmax,
      T,
      F_gpu,
      starts,
      srcBuf,
      tokKind,
      tokStart,
      tokEnd,
      tokStartArr,
      tokEndArr,
    };
  }

  // ---------------------------------------------------------------------------
  // Phase 2: Program IR Frontend (gpu/compiler/program_ir.py)
  // ---------------------------------------------------------------------------
  async _runPhase2(rawBytes, p1, options = {}) {
    const C = this.consts;
    const MAX_FUNCTIONS = C.MAX_FUNCTIONS;
    const MAX_PARAMS = C.MAX_PARAMS;
    const NW = C.ROW_WORDS;
    const DECL_FIELDS = C.DECL_FIELDS;
    const BOUND_FIELDS = C.BOUND_FIELDS;
    const CALL_FIELDS = C.CALL_FIELDS;
    const RES_FIELDS = C.RES_FIELDS;
    const DIAG_CODES = C.DIAG_CODES;
    const CAP_CAUSES = C.CAP_CAUSES;
    const TYPE_NAMES = C.TYPE_NAMES;

    const { L, N, Tmax, T, F_gpu, starts, srcBuf, tokKind, tokStart, tokEnd, tokStartArr, tokEndArr } = p1;

    const makeDiag = (codeNum, start, end, args = []) => ({
      code: DIAG_CODES[String(codeNum)] || `E${String(codeNum).padStart(4, '0')}`,
      severity: 'error',
      start: Number(start),
      end: Number(end),
      args: [...args],
    });

    if (T === 0) {
      return { status: 'empty', diagnostics: [], functions: [], token_count: 0 };
    }
    if (F_gpu > MAX_FUNCTIONS) {
      return {
        status: 'rejected',
        diagnostics: [makeDiag(5, starts[MAX_FUNCTIONS], starts[MAX_FUNCTIONS])],
        functions: [],
        token_count: T,
      };
    }

    let F;
    let fStarts;
    let fEnds;
    if (F_gpu === 0) {
      F = 1;
      fStarts = new Uint32Array([0]);
      fEnds = new Uint32Array([T]);
    } else {
      F = F_gpu;
      fStarts = new Uint32Array(starts);
      fEnds = new Uint32Array(F);
      for (let i = 0; i < F - 1; i++) fEnds[i] = starts[i + 1];
      fEnds[F - 1] = T;
    }

    const fStartBuf = this._uploadU32(fStarts, 'pir.f_start');
    const fEndBuf = this._uploadU32(fEnds, 'pir.f_end');
    const declBuf = this._allocStorage(MAX_FUNCTIONS * DECL_FIELDS * 4, 'pir.decl');
    const paramsBuf = this._allocStorage(MAX_FUNCTIONS * MAX_PARAMS * 4, 'pir.params');
    const dsigBuf = this._allocStorage(MAX_FUNCTIONS * 8 * 4, 'pir.dsig');
    const ptokBuf = this._allocStorage(T * 4, 'pir.ptok');
    const boundsBuf = this._allocStorage(F * BOUND_FIELDS * 4, 'pir.bounds');
    const gmetaBuf = this._uploadU32([T, F, L, 0, NW, 0, 0, 0], 'pir.gmeta');
    const cmBuf = this._uploadU32([0, F, 0, 0, NW, 0, 0, 0], 'pir.cm');
    const capCountsBuf = this._allocStorage(F * 4 * 4, 'pir.cap_counts');

    const commonSlots = [
      { buf: srcBuf, words: N },
      { buf: tokKind, words: Tmax },
      { buf: tokStart, words: Tmax },
      { buf: tokEnd, words: Tmax },
      { buf: this.opsBuf, words: this.opsWords },
      { buf: this.typesBuf, words: this.typesWords },
      { buf: gmetaBuf, words: 8 },
    ];
    const commonBufs = [srcBuf, tokKind, tokStart, tokEnd, this.opsBuf, this.typesBuf, gmetaBuf];

    // 2a. pir_cap (packed)
    {
      const cmd = this.device.createCommandEncoder({ label: 'pir_cap' });
      await this._dispatchPackedInCmd(
        cmd,
        'pir_cap',
        [
          ...commonSlots,
          { buf: fStartBuf, words: F },
          { buf: fEndBuf, words: F },
          { buf: capCountsBuf, words: F * 4, initCopy: false },
        ],
        F
      );
      this._submit([cmd.finish()]);
    }
    const capCounts = await this._readU32(capCountsBuf, 0, F * 4 * 4);

    const localCaps = new Array(F);
    const outCaps = new Array(F);
    const callCaps = new Array(F);
    const frameCaps = new Array(F);
    const localBases = new Array(F);
    const outBases = new Array(F);
    const callBases = new Array(F);
    const frameBases = new Array(F);
    let lbAcc = 0;
    let obAcc = 0;
    let cbAcc = 0;
    let fbAcc = 0;
    for (let f = 0; f < F; f++) {
      localCaps[f] = capCounts[f * 4 + 0];
      outCaps[f] = capCounts[f * 4 + 1];
      callCaps[f] = capCounts[f * 4 + 2];
      frameCaps[f] = capCounts[f * 4 + 3];
      localBases[f] = lbAcc;
      lbAcc += localCaps[f];
      outBases[f] = obAcc;
      obAcc += outCaps[f];
      callBases[f] = cbAcc;
      cbAcc += callCaps[f];
      frameBases[f] = fbAcc;
      fbAcc += frameCaps[f];
    }
    const totalLocalCap = Math.max(1, lbAcc);
    const totalOutCap = Math.max(1, obAcc);
    const totalCallCap = Math.max(1, cbAcc);
    const totalFrameCap = Math.max(1, fbAcc);

    this.device.queue.writeBuffer(
      gmetaBuf,
      0,
      new Uint32Array([T, F, L, 0, NW, totalCallCap, 0, 0])
    );

    const callMetaArr = new Uint32Array(F * 2);
    for (let f = 0; f < F; f++) {
      callMetaArr[f * 2] = callBases[f];
      callMetaArr[f * 2 + 1] = callCaps[f];
    }
    const callMetaBuf = this._uploadU32(callMetaArr, 'pir.call_meta');
    const callInfoBuf = this._allocStorage(T * 4 * 4, 'pir.call_info');
    const edgesBuf = this._allocStorage(MAX_FUNCTIONS * MAX_FUNCTIONS * 4, 'pir.edges');
    const callsBuf = this._allocStorage(totalCallCap * CALL_FIELDS * 4, 'pir.calls');
    const gresultBuf = this._allocStorage(F * 8 * 4, 'pir.gresult');
    const cycBuf = this._allocStorage(F * 4, 'pir.cyc');

    const runClosureInPass = async (cp, nSteps = 12) => {
      const cloA = this._allocStorage(F * NW * 4, 'pir.clo_a');
      const cloB = this._allocStorage(F * NW * 4, 'pir.clo_b');
      const cloC = this._allocStorage(F * NW * 4, 'pir.clo_c');
      await this._encodeDirect(cp, 'pir_clo_init', [edgesBuf, cloA, cloB, cmBuf], F * NW);
      let cur = cloA;
      let prev = cloB;
      let nxt = cloC;
      for (let s = 0; s < nSteps; s++) {
        await this._encodeDirect(cp, 'pir_clo_step', [cur, prev, nxt, cmBuf], F * NW);
        const oldPrev = prev;
        prev = cur;
        cur = nxt;
        nxt = oldPrev;
      }
      await this._encodeDirect(cp, 'pir_clo_finish', [cur, cycBuf, cmBuf], F);
      return cur;
    };

    // 2b. ptok -> decl -> dup -> call_scan -> graph -> closure(12)
    {
      const cmd = this.device.createCommandEncoder({ label: 'pir_decl_graph' });
      let cp = cmd.beginComputePass({ label: 'pir_ptok' });
      await this._encodeDirect(cp, 'pir_ptok', [...commonBufs, ptokBuf], T);
      cp.end();

      await this._dispatchPackedInCmd(
        cmd,
        'pir_decl',
        [
          ...commonSlots,
          { buf: fStartBuf, words: F },
          { buf: fEndBuf, words: F },
          { buf: declBuf, words: MAX_FUNCTIONS * DECL_FIELDS, initCopy: false },
          { buf: paramsBuf, words: MAX_FUNCTIONS * MAX_PARAMS, initCopy: false },
          { buf: boundsBuf, words: F * BOUND_FIELDS, initCopy: false },
          { buf: dsigBuf, words: MAX_FUNCTIONS * 8, initCopy: false },
        ],
        F
      );

      cp = cmd.beginComputePass({ label: 'pir_dup' });
      await this._encodeDirect(cp, 'pir_dup', [...commonBufs, declBuf], F);
      cp.end();

      await this._dispatchPackedInCmd(
        cmd,
        'pir_call_scan',
        [
          ...commonSlots,
          { buf: fStartBuf, words: F },
          { buf: declBuf, words: MAX_FUNCTIONS * DECL_FIELDS },
          { buf: boundsBuf, words: F * BOUND_FIELDS },
          { buf: callInfoBuf, words: T * 4, initCopy: false },
        ],
        T
      );

      await this._dispatchPackedInCmd(
        cmd,
        'pir_graph',
        [
          ...commonSlots,
          { buf: declBuf, words: MAX_FUNCTIONS * DECL_FIELDS },
          { buf: boundsBuf, words: F * BOUND_FIELDS },
          { buf: edgesBuf, words: MAX_FUNCTIONS * MAX_FUNCTIONS, initCopy: true },
          { buf: callsBuf, words: totalCallCap * CALL_FIELDS, initCopy: false },
          { buf: gresultBuf, words: F * 8, initCopy: false },
          { buf: callMetaBuf, words: F * 2 },
          { buf: callInfoBuf, words: T * 4 },
        ],
        F
      );

      cp = cmd.beginComputePass({ label: 'pir_closure_1' });
      await runClosureInPass(cp, 12);
      cp.end();

      this._submit([cmd.finish()]);
    }

    // 2c. Persistent storage pools for iterative pir_front loop
    const planBuf = this._allocStorage(totalOutCap * 2 * 4, 'pir.plan');
    const resBuf = this._allocStorage(F * RES_FIELDS * 4, 'pir.res');
    const fstateBuf = this._allocStorage(F * 24 * 4, 'pir.fstate');
    const localsBuf = this._allocStorage(totalLocalCap * 5 * 4, 'pir.locals');
    const framesBuf = this._allocStorage(totalFrameCap * 9 * 4, 'pir.frames');
    const nodesBuf = this._allocStorage(F * 256 * 5 * 4, 'pir.nodes');
    const valBuf = this._allocStorage(F * 256 * 4, 'pir.val');
    const efBuf = this._allocStorage(F * 128 * 4, 'pir.ef');
    const cframesBuf = this._allocStorage(F * 32 * 6 * 4, 'pir.cframes');

    const ebaseInit = new Uint32Array(F * 12);
    for (let f = 0; f < F; f++) {
      ebaseInit[f * 12 + 4] = localBases[f];
      ebaseInit[f * 12 + 5] = localCaps[f];
      ebaseInit[f * 12 + 6] = outBases[f];
      ebaseInit[f * 12 + 7] = outCaps[f];
      ebaseInit[f * 12 + 9] = frameBases[f];
      ebaseInit[f * 12 + 10] = frameCaps[f];
    }
    const ebaseBuf = this._uploadU32(ebaseInit, 'pir.ebase');
    const factInit = new Uint32Array(F);
    factInit.fill(1);
    const factBuf = this._uploadU32(factInit, 'pir.fact');

    const frontPipe = await this._getPipeline('pir_front');
    const frontPool = this._buildPoolLayout(frontPipe.spec, [
      ...commonSlots, // 0..6 (6 = gmeta)
      { buf: declBuf, words: MAX_FUNCTIONS * DECL_FIELDS }, // 7
      { buf: paramsBuf, words: MAX_FUNCTIONS * MAX_PARAMS }, // 8
      { buf: boundsBuf, words: F * BOUND_FIELDS }, // 9
      { buf: planBuf, words: totalOutCap * 2, initCopy: false }, // 10
      { buf: resBuf, words: F * RES_FIELDS, initCopy: false }, // 11
      { buf: fstateBuf, words: F * 24, initCopy: false }, // 12
      { buf: localsBuf, words: totalLocalCap * 5, initCopy: false }, // 13
      { buf: framesBuf, words: totalFrameCap * 9, initCopy: false }, // 14
      { buf: nodesBuf, words: F * 256 * 5, initCopy: false }, // 15
      { buf: valBuf, words: F * 256, initCopy: false }, // 16
      { buf: efBuf, words: F * 128, initCopy: false }, // 17
      { buf: cframesBuf, words: F * 32 * 6, initCopy: false }, // 18
      { buf: ebaseBuf, words: F * 12, initCopy: true }, // 19
      { buf: factBuf, words: F }, // 20
      { buf: ptokBuf, words: T }, // 21
      { buf: dsigBuf, words: MAX_FUNCTIONS * 8 }, // 22
    ]);

    const frontBg = this.device.createBindGroup({
      label: 'pir_front.persistent.bg',
      layout: frontPipe.bgl,
      entries: [
        { binding: 0, resource: { buffer: frontPool.roPool } },
        { binding: 1, resource: { buffer: frontPool.rwPool } },
        { binding: 2, resource: { buffer: frontPool.metaBuf } },
      ],
    });

    const gmetaKindByteOff = frontPool.slotOffsets[6].wordOffset * 4 + 3 * 4;
    const factByteOff = frontPool.slotOffsets[20].wordOffset * 4;
    const resByteOff = frontPool.slotOffsets[11].wordOffset * 4;
    const fstateByteOff = frontPool.slotOffsets[12].wordOffset * 4;
    const resBytes = F * RES_FIELDS * 4;
    const fstateBytes = F * 24 * 4;

    const statusStaging = this.device.createBuffer({
      label: 'pir_front.status.staging',
      size: resBytes + fstateBytes,
      usage: GPUBufferUsage.MAP_READ | GPUBufferUsage.COPY_DST,
    });
    this._tempBuffers.push(statusStaging);

    const readFrontStatus = async () => {
      const cmd = this.device.createCommandEncoder({ label: 'pir_front.read_status' });
      cmd.copyBufferToBuffer(frontPool.rwPool, resByteOff, statusStaging, 0, resBytes);
      cmd.copyBufferToBuffer(frontPool.rwPool, fstateByteOff, statusStaging, resBytes, fstateBytes);
      this._submit([cmd.finish()]);
      await statusStaging.mapAsync(GPUMapMode.READ);
      const raw = new Uint32Array(statusStaging.getMappedRange().slice(0));
      statusStaging.unmap();
      this.counters.readbacks += 1;
      this.counters.readback_bytes += resBytes + fstateBytes;
      return {
        resNow: raw.subarray(0, F * RES_FIELDS),
        fsNow: raw.subarray(F * RES_FIELDS, F * RES_FIELDS + F * 24),
      };
    };

    const dispatchFrontKind = (kind, maskArr) => {
      this.device.queue.writeBuffer(frontPool.roPool, gmetaKindByteOff, new Uint32Array([kind]));
      this.device.queue.writeBuffer(frontPool.roPool, factByteOff, maskArr);
      this.counters.upload_bytes += 4 + maskArr.byteLength;
      const cmd = this.device.createCommandEncoder({ label: `pir_front.k${kind}` });
      const cp = cmd.beginComputePass({ label: `pir_front.k${kind}` });
      cp.setPipeline(frontPipe.pipeline);
      cp.setBindGroup(0, frontBg);
      cp.dispatchWorkgroups(wgCount(F));
      cp.end();
      this._submit([cmd.finish()]);
      this.counters.dispatches += 1;
    };

    // Draft 19 optimization: batch multiple (kind=2, kind=1) pir_front steps
    // into a single GPUCommandEncoder + single status readback.
    // Verified bit-identical to unbatched execution because pir_front guards
    // finished/errored functions and no-ops mismatched pending states on GPU.
    const batchOpt =
      options.batchFrontSteps !== undefined ? options.batchFrontSteps : 'auto';
    const batchSize =
      batchOpt === 'auto'
        ? T <= 128
          ? 4
          : T <= 2048
            ? 16
            : 64
        : Math.max(1, Math.floor(Number(batchOpt) || 1));

    // Populate pools once and dispatch kind 0 (init)
    {
      const cmd = this.device.createCommandEncoder({ label: 'pir_front.init' });
      frontPool.copyIn(cmd);
      const cp = cmd.beginComputePass({ label: 'pir_front.k0' });
      cp.setPipeline(frontPipe.pipeline);
      cp.setBindGroup(0, frontBg);
      cp.dispatchWorkgroups(wgCount(F));
      cp.end();
      this._submit([cmd.finish()]);
      this.counters.dispatches += 1;
    }

    const stepLimit = 4 * T + 64;
    let steps = 0;
    const mask2 = new Uint32Array(F);
    const mask1 = new Uint32Array(F);
    let lastStatus = null;

    if (batchSize <= 1) {
      while (true) {
        const { resNow, fsNow } = await readFrontStatus();
        lastStatus = { resNow, fsNow };

        let allDone = true;
        let any2 = false;
        let any1 = false;
        for (let f = 0; f < F; f++) {
          const alive = resNow[f * RES_FIELDS + 6] === STATE_OK;
          const fin = fsNow[f * 24 + 21] === 1;
          if (alive && !fin) {
            allDone = false;
            const pend = fsNow[f * 24 + 16];
            if (pend > 0 && pend < 16) {
              mask2[f] = 1;
              mask1[f] = 0;
              any2 = true;
            } else {
              mask2[f] = 0;
              mask1[f] = 1;
              any1 = true;
            }
          } else {
            mask2[f] = 0;
            mask1[f] = 0;
          }
        }

        if (allDone) break;
        if (steps > stepLimit) {
          throw new Error('program_ir: frontend did not converge within dispatch limit');
        }
        if (!any2 && !any1) {
          throw new Error('program_ir: frontend stalled (no runnable function state)');
        }
        if (any2) {
          dispatchFrontKind(2, mask2);
          steps += 1;
        }
        if (any1) {
          dispatchFrontKind(1, mask1);
          steps += 1;
        }
        if (steps > stepLimit) {
          throw new Error('program_ir: frontend did not converge within dispatch limit');
        }
      }
    } else {
      const kindConstsBuf = this._uploadU32([1, 2], 'pir.kind_consts');
      const batchedStepLimit = stepLimit + 2 * batchSize;
      while (true) {
        const cmd = this.device.createCommandEncoder({
          label: `pir_front.batch_${batchSize}`,
        });
        for (let b = 0; b < batchSize; b++) {
          // kind = 2 (parse_expr for functions with raw_pending in 1..15)
          cmd.copyBufferToBuffer(kindConstsBuf, 4, frontPool.roPool, gmetaKindByteOff, 4);
          let cp = cmd.beginComputePass({ label: 'pir_front.k2' });
          cp.setPipeline(frontPipe.pipeline);
          cp.setBindGroup(0, frontBg);
          cp.dispatchWorkgroups(wgCount(F));
          cp.end();
          // kind = 1 (stmt_step / resume_stmt for functions with raw_pending == 0 or >= 16)
          cmd.copyBufferToBuffer(kindConstsBuf, 0, frontPool.roPool, gmetaKindByteOff, 4);
          cp = cmd.beginComputePass({ label: 'pir_front.k1' });
          cp.setPipeline(frontPipe.pipeline);
          cp.setBindGroup(0, frontBg);
          cp.dispatchWorkgroups(wgCount(F));
          cp.end();
        }
        cmd.copyBufferToBuffer(frontPool.rwPool, resByteOff, statusStaging, 0, resBytes);
        cmd.copyBufferToBuffer(frontPool.rwPool, fstateByteOff, statusStaging, resBytes, fstateBytes);
        this._submit([cmd.finish()]);
        this.counters.dispatches += 2 * batchSize;
        steps += 2 * batchSize;

        await statusStaging.mapAsync(GPUMapMode.READ);
        const raw = new Uint32Array(statusStaging.getMappedRange().slice(0));
        statusStaging.unmap();
        this.counters.readbacks += 1;
        this.counters.readback_bytes += resBytes + fstateBytes;

        const resNow = raw.subarray(0, F * RES_FIELDS);
        const fsNow = raw.subarray(F * RES_FIELDS, F * RES_FIELDS + F * 24);
        lastStatus = { resNow, fsNow };

        let allDone = true;
        for (let f = 0; f < F; f++) {
          const alive = resNow[f * RES_FIELDS + 6] === STATE_OK;
          const fin = fsNow[f * 24 + 21] === 1;
          if (alive && !fin) {
            allDone = false;
            break;
          }
        }
        if (allDone) break;
        if (steps > batchedStepLimit) {
          throw new Error('program_ir: frontend did not converge within batched dispatch limit');
        }
      }
    }

    // 2d. Copy plan, res, ebase out of frontPool, then run pir_fixup + second closure(12)
    let cloFinalBuf;
    {
      const cmd = this.device.createCommandEncoder({ label: 'pir_fixup_closure' });
      const planOff = frontPool.slotOffsets[10].wordOffset * 4;
      const ebaseOff = frontPool.slotOffsets[19].wordOffset * 4;
      cmd.copyBufferToBuffer(frontPool.rwPool, planOff, planBuf, 0, totalOutCap * 2 * 4);
      cmd.copyBufferToBuffer(frontPool.rwPool, resByteOff, resBuf, 0, resBytes);
      cmd.copyBufferToBuffer(frontPool.rwPool, ebaseOff, ebaseBuf, 0, F * 12 * 4);

      const cp = cmd.beginComputePass({ label: 'pir_fixup' });
      await this._encodeDirect(cp, 'pir_fixup', [callsBuf, edgesBuf, gmetaBuf], totalCallCap);
      cloFinalBuf = await runClosureInPass(cp, 12);
      cp.end();
      this._submit([cmd.finish()]);
    }

    // Optional negative test hook: corrupt first GPU-emitted IR opcode in planBuf
    // on GPU before readback so Phase 3 program_ops must reject it.
    if (options.corruptGpuIr === true && totalOutCap > 0) {
      this.device.queue.writeBuffer(planBuf, 0, new Uint32Array([0xfe]));
    }

    // Validate completion & readback
    const resArr = lastStatus.resNow;
    const fsFinal = lastStatus.fsNow;
    for (let f = 0; f < F; f++) {
      if (resArr[f * RES_FIELDS + 6] === STATE_OK && fsFinal[f * 24 + 21] !== 1) {
        throw new Error(`program_ir: function ${f} incomplete after dispatch loop`);
      }
      if (resArr[f * RES_FIELDS + 3] > outCaps[f]) {
        throw new Error(
          `program_ir: function ${f} instruction count exceeds allocated region (${resArr[f * RES_FIELDS + 3]} > ${outCaps[f]})`
        );
      }
    }

    const [declArr, paramsArr, callsArr, ebaseArr, dsigArr, gresArr, cycArr, cloRows, planArr] =
      await Promise.all([
        this._readU32(declBuf, 0, F * DECL_FIELDS * 4),
        this._readU32(paramsBuf, 0, F * MAX_PARAMS * 4),
        this._readU32(callsBuf, 0, totalCallCap * CALL_FIELDS * 4),
        this._readU32(ebaseBuf, 0, F * 12 * 4),
        this._readU32(dsigBuf, 0, F * 8 * 4),
        this._readU32(gresultBuf, 0, F * 8 * 4),
        this._readU32(cycBuf, 0, F * 4),
        this._readU32(cloFinalBuf, 0, F * NW * 4),
        this._readU32(planBuf, 0, totalOutCap * 2 * 4),
      ]);

    const diagnostics = [];
    for (let f = 0; f < F; f++) {
      const errCode = declArr[f * DECL_FIELDS + 4];
      if (errCode !== 0) {
        diagnostics.push(makeDiag(errCode, declArr[f * DECL_FIELDS + 5], declArr[f * DECL_FIELDS + 6]));
      }
    }
    for (let f = 0; f < F; f++) {
      const gcode = gresArr[f * 8 + 0];
      const gs = gresArr[f * 8 + 1];
      const ge = gresArr[f * 8 + 2];
      if (gcode === 3 || gcode === 2) {
        diagnostics.push(makeDiag(gcode, gs, ge));
      } else if (gcode === 7) {
        diagnostics.push(makeDiag(gcode, gs, ge, ['calls']));
      }
      if (cycArr[f] !== 0) {
        let firstTok = -1;
        const cbase = callBases[f];
        const ccap = callCaps[f];
        for (let k = 0; k < ccap; k++) {
          const tok = callsArr[(cbase + k) * CALL_FIELDS + 0];
          const to = callsArr[(cbase + k) * CALL_FIELDS + 2];
          if (tok === 0 || to === SENTINEL) continue;
          if (closureReaches(cloRows, F, NW, to, f) && closureReaches(cloRows, F, NW, f, to)) {
            firstTok = tok;
            break;
          }
        }
        if (firstTok >= 0) {
          diagnostics.push(makeDiag(6, tokStartArr[firstTok], tokEndArr[firstTok]));
        } else {
          diagnostics.push(makeDiag(6, declArr[f * DECL_FIELDS + 1], declArr[f * DECL_FIELDS + 2]));
        }
      }
    }
    for (let f = 0; f < F; f++) {
      if (resArr[f * RES_FIELDS + 6] !== STATE_OK) {
        const codeNum = resArr[f * RES_FIELDS + 13];
        const causeId = ebaseArr[f * 12 + 8];
        const cargs = codeNum === 7 && CAP_CAUSES[String(causeId)] ? [CAP_CAUSES[String(causeId)]] : [];
        diagnostics.push(makeDiag(codeNum, resArr[f * RES_FIELDS + 14], resArr[f * RES_FIELDS + 15], cargs));
      }
    }

    sortDiags(diagnostics);
    if (diagnostics.length > 0) {
      return {
        status: 'rejected',
        diagnostics,
        functions: [],
        token_count: T,
        front_steps: steps,
      };
    }

    const decoder = new TextDecoder();
    const functions = [];
    for (let f = 0; f < F; f++) {
      const ns = declArr[f * DECL_FIELDS + 1];
      const ne = declArr[f * DECL_FIELDS + 2];
      const name = decoder.decode(rawBytes.subarray(ns, ne));
      const pcount = resArr[f * RES_FIELDS + 1];
      const lcount = resArr[f * RES_FIELDS + 2];
      const icount = resArr[f * RES_FIELDS + 3];
      const ibase = resArr[f * RES_FIELDS + 4];
      const retty = dsigArr[f * 8 + 2];
      const lparamCount = declArr[f * DECL_FIELDS + 7];
      const instructions = new Array(icount);
      for (let k = 0; k < icount; k++) {
        instructions[k] = {
          op: planArr[(ibase + k) * 2],
          imm: planArr[(ibase + k) * 2 + 1],
        };
      }
      functions.push({
        name,
        param_count: pcount,
        logical_param_count: lparamCount,
        return_type: TYPE_NAMES[String(retty)] || 'u32',
        local_count: lcount,
        instructions,
        instruction_count: icount,
      });
    }

    return {
      status: 'ok',
      diagnostics: [],
      functions,
      token_count: T,
      front_steps: steps,
      batch_front_steps: batchSize,
    };
  }

  // ---------------------------------------------------------------------------
  // Phase 3: Program Wasm Encoder (gpu/compiler/program_wasm.py)
  // ---------------------------------------------------------------------------
  async _runPhase3(plan, options = {}) {
    const C = this.consts;
    const INSTR_FIELDS = C.INSTR_FIELDS;
    const FUNC_FIELDS = C.FUNC_FIELDS;
    const INSTR_BYTES_MAX = C.INSTR_BYTES_MAX;
    const FRAME_SLACK = C.FRAME_SLACK;
    const FI_COUNT = C.FI_COUNT;

    const encoder = new TextEncoder();
    const functions = plan.functions;
    const F = functions.length;
    if (F === 0) throw new Error('program_wasm: plan has no functions');

    let totalInstrs = 0;
    let totalNameBytes = 0;
    const encodedNames = new Array(F);
    for (let f = 0; f < F; f++) {
      const nb = encoder.encode(functions[f].name);
      encodedNames[f] = nb;
      totalNameBytes += nb.length;
      totalInstrs += functions[f].instructions.length;
    }

    const N = totalInstrs;
    const P = Math.max(1, nextPow2(N));
    const instrsArr = new Uint32Array(P * INSTR_FIELDS);
    const funcsArr = new Uint32Array(F * FUNC_FIELDS);
    const namesArr = new Uint32Array(Math.max(1, totalNameBytes));

    let nameOff = 0;
    let instrCursor = 0;
    for (let f = 0; f < F; f++) {
      const fn = functions[f];
      const nb = encodedNames[f];
      for (let j = 0; j < nb.length; j++) namesArr[nameOff + j] = nb[j];
      const ic = fn.instructions.length;
      for (let j = 0; j < ic; j++) {
        const idx = (instrCursor + j) * INSTR_FIELDS;
        instrsArr[idx] = fn.instructions[j].op >>> 0;
        instrsArr[idx + 1] = fn.instructions[j].imm >>> 0;
      }
      const fb = f * FUNC_FIELDS;
      funcsArr[fb + 0] = nameOff;
      funcsArr[fb + 1] = nb.length;
      funcsArr[fb + 2] = fn.param_count >>> 0;
      funcsArr[fb + 3] = fn.local_count >>> 0;
      funcsArr[fb + 4] = instrCursor;
      funcsArr[fb + 5] = ic;
      nameOff += nb.length;
      instrCursor += ic;
    }

    const instrsBuf = this._uploadU32(instrsArr, 'pw.instrs');
    const funcsBuf = this._uploadU32(funcsArr, 'pw.funcs');
    const namesBuf = this._uploadU32(namesArr, 'pw.names');
    const opsBuf = this._allocStorage(P * INSTR_FIELDS * 4, 'pw.ops');
    const lenA = this._allocStorage(P * 4, 'pw.len_a');
    const lenB = this._allocStorage(P * 4, 'pw.len_b');
    const lenSrc = this._allocStorage(P * 4, 'pw.len_src');
    const offsetsBuf = this._allocStorage(P * 4, 'pw.offsets');
    const totalsBuf = this._allocStorage(F * 4, 'pw.totals');
    const basesBuf = this._allocStorage(F * 4, 'pw.bases');
    const bodyLensBuf = this._allocStorage(F * 4, 'pw.body_lens');
    const bodyEntriesBuf = this._allocStorage(F * 4, 'pw.body_entries');
    const bodyPrefixA = this._allocStorage(F * 4, 'pw.body_prefix_a');
    const exportEntriesBuf = this._allocStorage(F * 4, 'pw.export_entries');
    const exportPrefixA = this._allocStorage(F * 4, 'pw.export_prefix_a');
    const infoBuf = this._allocStorage(FI_COUNT * 4, 'pw.info');

    const bytesCap = INSTR_BYTES_MAX * N + Math.max(1, totalNameBytes) + 40 * F + FRAME_SLACK;
    const bytesBuf = this._allocStorage(bytesCap * 4, 'pw.bytes');
    const moduleBuf = this._allocStorage(bytesCap * 4, 'pw.module');

    const cmd = this.device.createCommandEncoder({ label: 'program_wasm' });
    const cp = cmd.beginComputePass({ label: 'program_wasm' });

    await this._encodeDirect(cp, 'program_ops', [instrsBuf, funcsBuf, opsBuf, lenA, lenSrc], P);
    const scanBuf = await this._encodeScan(cp, 'u32', lenA, lenB, P);
    await this._encodeDirect(cp, 'program_offsets', [lenSrc, scanBuf, offsetsBuf], P);
    await this._encodeDirect(cp, 'program_totals', [funcsBuf, scanBuf, lenSrc, totalsBuf, basesBuf], F);
    await this._encodeDirect(cp, 'program_bytes', [opsBuf, lenSrc, offsetsBuf, bytesBuf], P);
    await this._encodeDirect(cp, 'program_body_entries', [funcsBuf, totalsBuf, bodyEntriesBuf], F);
    await this._encodeDirect(cp, 'program_body_lens', [funcsBuf, totalsBuf, bodyLensBuf], F);
    await this._encodeDirect(cp, 'program_frame_sizes', [funcsBuf, bodyEntriesBuf, infoBuf], 1);
    const bodyPrefix = await this._encodeScan(cp, 'u32', bodyEntriesBuf, bodyPrefixA, F);
    await this._encodeDirect(cp, 'program_export_entries', [funcsBuf, bodyPrefix, exportEntriesBuf], F);
    const exportPrefix = await this._encodeScan(cp, 'u32', exportEntriesBuf, exportPrefixA, F);
    await this._encodeDirect(
      cp,
      'program_frame_bodies',
      [totalsBuf, basesBuf, bodyPrefix, infoBuf, bytesBuf, bodyLensBuf, funcsBuf, moduleBuf],
      F
    );
    await this._encodeDirect(
      cp,
      'program_frame_funcs',
      [funcsBuf, namesBuf, bodyLensBuf, bodyPrefix, exportPrefix, infoBuf, moduleBuf],
      F
    );
    await this._encodeDirect(cp, 'program_frame_layout', [funcsBuf, infoBuf, moduleBuf], 1);
    cp.end();
    this._submit([cmd.finish()]);

    // Optional negative test hook: corrupt GPU module_buf magic byte on GPU before readback
    if (options.corruptGpuOutput === true) {
      this.device.queue.writeBuffer(moduleBuf, 0, new Uint32Array([0xff]));
    }

    const [info, opsWords] = await Promise.all([
      this._readU32(infoBuf, 0, FI_COUNT * 4),
      this._readU32(opsBuf, 0, N * INSTR_FIELDS * 4),
    ]);

    const badOps = [];
    for (let i = 0; i < N; i++) {
      const state = opsWords[i * INSTR_FIELDS + 2];
      if (state !== ST_OK) {
        badOps.push({
          index: i,
          op: opsWords[i * INSTR_FIELDS],
          imm: opsWords[i * INSTR_FIELDS + 1],
          state,
        });
      }
    }
    if (badOps.length > 0) {
      return {
        status: 'unsupported',
        wasmBytes: null,
        badOps,
        n_instrs: N,
      };
    }

    const moduleSize = info[0];
    if (moduleSize <= 0 || moduleSize > bytesCap) {
      throw new Error(`GPU module size ${moduleSize} outside buffer capacity ${bytesCap}`);
    }
    const modWords = await this._readU32(moduleBuf, 0, moduleSize * 4);
    const wasmBytes = new Uint8Array(moduleSize);
    for (let i = 0; i < moduleSize; i++) {
      const v = modWords[i];
      if (v > 255) {
        throw new Error(`GPU module buffer byte ${i} out of u8 range: ${v}`);
      }
      wasmBytes[i] = v;
    }

    return {
      status: 'ok',
      wasmBytes,
      moduleSize,
      n_instrs: N,
      frameInfo: Array.from(info),
    };
  }

  // ---------------------------------------------------------------------------
  // Public Entrypoint: source -> Wasm Uint8Array (all 3 phases on Browser WebGPU)
  // ---------------------------------------------------------------------------
  async compile(sourceText, options = {}) {
    this._resetCounters();
    this._tempBuffers = [];
    const t0 = performance.now();
    const rawBytes = new TextEncoder().encode(sourceText);

    try {
      if (rawBytes.length === 0) {
        return {
          status: 'empty',
          wasmBytes: null,
          diagnostics: [],
          function_count: 0,
          token_count: 0,
          instruction_count: 0,
          timings_ms: { total: Number((performance.now() - t0).toFixed(3)) },
          counters: { ...this.counters },
        };
      }

      const tP1 = performance.now();
      const p1 = await this._runPhase1(rawBytes);
      const p1Ms = performance.now() - tP1;

      const tP2 = performance.now();
      const plan = await this._runPhase2(rawBytes, p1, options);
      const p2Ms = performance.now() - tP2;

      if (plan.status !== 'ok') {
        return {
          status: plan.status,
          wasmBytes: null,
          diagnostics: plan.diagnostics,
          function_count: 0,
          token_count: plan.token_count,
          instruction_count: 0,
          timings_ms: {
            phase1: Number(p1Ms.toFixed(3)),
            phase2: Number(p2Ms.toFixed(3)),
            phase3: 0,
            total: Number((performance.now() - t0).toFixed(3)),
          },
          counters: { ...this.counters },
        };
      }

      const tP3 = performance.now();
      const enc = await this._runPhase3(plan, options);
      const p3Ms = performance.now() - tP3;

      return {
        status: enc.status,
        wasmBytes: enc.wasmBytes,
        wasm_bytes: enc.wasmBytes ? enc.wasmBytes.length : 0,
        diagnostics: [],
        bad_ops: enc.badOps || [],
        function_count: plan.functions.length,
        token_count: plan.token_count,
        instruction_count: enc.n_instrs,
        front_steps: plan.front_steps,
        batch_front_steps: plan.batch_front_steps,
        timings_ms: {
          phase1: Number(p1Ms.toFixed(3)),
          phase2: Number(p2Ms.toFixed(3)),
          phase3: Number(p3Ms.toFixed(3)),
          total: Number((performance.now() - t0).toFixed(3)),
        },
        counters: { ...this.counters },
      };
    } finally {
      for (const buf of this._tempBuffers) {
        try {
          buf.destroy();
        } catch (_e) {
          // ignore already-destroyed buffer
        }
      }
      this._tempBuffers = [];
    }
  }
}
