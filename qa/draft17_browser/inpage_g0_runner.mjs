/**
 * Draft 19: In-Page Browser WebAssembly Execution Runner for Browser-Generated G0.
 *
 * Executes the browser-generated 203-function compiler Wasm (`G0`) directly
 * inside the offline browser page via `WebAssembly.instantiate` using ABI v2:
 *   - `compile_v2(inPtr, inLen, wsPtr, cap, scrPtr, scrLen) -> status`
 *   - `scratch_required(len) -> bytes | 0xffffffff`
 *   - `workspace_required(len) -> bytes | 0xffffffff`
 *   - `result_len(wsPtr) -> u32`
 *   - `result_error(wsPtr) -> u32`
 *   - `result_position(wsPtr) -> u32`
 *   - `memory`
 *
 * Explicitly separated from Node `bootstrap/host10.mjs` (`execution_host: "node_host10"`):
 * every report emitted here is tagged `execution_host: "browser_inpage_webassembly"`.
 */

export const MAX_SOURCE_BYTES = 4_194_304;
export const HEADER_BYTES = 32;
export const PAGE_SIZE = 65_536;
export const OVER_LIMIT_SENTINEL = 0xffffffff;

export const ERROR_NAMES = {
  1: 'syntax',
  2: 'type',
  3: 'name',
  4: 'integer_range',
  5: 'duplicate',
  6: 'control_flow',
  7: 'read_only_assignment',
};

const REQUIRED_ABI_V2_EXPORTS = [
  'compile_v2',
  'scratch_required',
  'workspace_required',
  'result_len',
  'result_error',
  'result_position',
  'memory',
];

function align8(n) {
  return (n + 7) & ~7;
}

function hexFromBuffer(buf) {
  const bytes = new Uint8Array(buf);
  let out = '';
  for (let i = 0; i < bytes.length; i++) {
    out += bytes[i].toString(16).padStart(2, '0');
  }
  return out;
}

async function sha256Hex(uint8Array) {
  const digest = await crypto.subtle.digest('SHA-256', uint8Array);
  return hexFromBuffer(digest);
}

function uint8ArrayToBase64(bytes) {
  let bin = '';
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    bin += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(bin);
}

async function executeChildInvokes(wasmBytes, invokes) {
  if (!Array.isArray(invokes) || invokes.length === 0) {
    return { exec_ok: true, results: [] };
  }
  const { instance } = await WebAssembly.instantiate(wasmBytes, {});
  const results = [];
  let allOk = true;
  for (const inv of invokes) {
    const fn = instance.exports[inv.fn];
    if (typeof fn !== 'function') {
      allOk = false;
      results.push({
        fn: inv.fn,
        args: inv.args,
        expected: inv.expected >>> 0,
        actual: null,
        ok: false,
        error: `missing export ${inv.fn}`,
      });
      continue;
    }
    if (inv.mem_u32 && instance.exports.memory) {
      const { offset = 0, values = [] } = inv.mem_u32;
      const view = new Uint32Array(
        instance.exports.memory.buffer,
        offset,
        values.length
      );
      for (let i = 0; i < values.length; i++) {
        view[i] = values[i] >>> 0;
      }
    }
    const actual = fn(...inv.args) >>> 0;
    const expected = inv.expected >>> 0;
    const ok = actual === expected;
    if (!ok) allOk = false;
    results.push({ fn: inv.fn, args: inv.args, expected, actual, ok });
  }
  return { exec_ok: allOk, results };
}

export class InPageCompilerInstance {
  constructor(instance, wasmBytesLen) {
    this.instance = instance;
    this.exports = instance.exports;
    this.wasmBytesLen = wasmBytesLen;
    this.compileCount = 0;
    this.memoryGrowCount = 0;
    this.initialMemoryBytes = this.exports.memory.buffer.byteLength;
    this.highWaterMemoryBytes = this.initialMemoryBytes;
  }

  static async create(wasmBytes) {
    const valid = WebAssembly.validate(wasmBytes);
    if (!valid) {
      throw new Error('InPageCompilerInstance: WebAssembly.validate rejected compiler bytes');
    }
    const { instance } = await WebAssembly.instantiate(wasmBytes, {});
    for (const name of REQUIRED_ABI_V2_EXPORTS) {
      if (!(name in instance.exports)) {
        throw new Error(`InPageCompilerInstance: missing required ABI v2 export '${name}'`);
      }
    }
    return new InPageCompilerInstance(instance, wasmBytes.length);
  }

  _ensureMemory(totalBytes) {
    const mem = this.exports.memory;
    const curBytes = mem.buffer.byteLength;
    if (totalBytes > curBytes) {
      const neededPages = Math.ceil((totalBytes - curBytes) / PAGE_SIZE);
      mem.grow(neededPages);
      this.memoryGrowCount += 1;
      const afterBytes = mem.buffer.byteLength;
      if (afterBytes > this.highWaterMemoryBytes) {
        this.highWaterMemoryBytes = afterBytes;
      }
    }
  }

  compile(sourceText, options = {}) {
    const srcBytes = new TextEncoder().encode(sourceText);
    const L = srcBytes.length;
    const wsReq = this.exports.workspace_required(L) >>> 0;
    const scrReq = this.exports.scratch_required(L) >>> 0;
    if (wsReq === OVER_LIMIT_SENTINEL || scrReq === OVER_LIMIT_SENTINEL) {
      return {
        status: 3,
        over_limit: true,
        source_bytes: L,
        ws_req: wsReq,
        scr_req: scrReq,
        wasmBytes: null,
      };
    }

    const cap =
      options.capacityOverride !== undefined
        ? options.capacityOverride >>> 0
        : wsReq;
    const inPtr = 0;
    const wsPtr = align8(L);
    const scrPtr = align8(wsPtr + cap);
    const total = scrPtr + scrReq;

    this._ensureMemory(total);

    // Refresh TypedArray view after any memory.grow()
    const memBefore = this.exports.memory.buffer.byteLength;
    const viewBefore = new Uint8Array(this.exports.memory.buffer);
    viewBefore.set(srcBytes, inPtr);

    const t0 = performance.now();
    const status =
      this.exports.compile_v2(inPtr, L, wsPtr, cap, scrPtr, scrReq) >>> 0;
    const elapsedMs = performance.now() - t0;

    const memAfter = this.exports.memory.buffer.byteLength;
    const compilerGrewMemory = memAfter !== memBefore;
    if (memAfter > this.highWaterMemoryBytes) {
      this.highWaterMemoryBytes = memAfter;
    }

    const resultLen =
      cap >= HEADER_BYTES ? this.exports.result_len(wsPtr) >>> 0 : null;
    const resultError =
      cap >= HEADER_BYTES ? this.exports.result_error(wsPtr) >>> 0 : null;
    const resultPosition =
      cap >= HEADER_BYTES ? this.exports.result_position(wsPtr) >>> 0 : null;

    let wasmBytes = null;
    if (status === 0 && resultLen !== null) {
      const viewAfter = new Uint8Array(this.exports.memory.buffer);
      wasmBytes = viewAfter.slice(
        wsPtr + HEADER_BYTES,
        wsPtr + HEADER_BYTES + resultLen
      );
    }

    this.compileCount += 1;

    return {
      status,
      over_limit: false,
      source_bytes: L,
      ws_req: wsReq,
      scr_req: scrReq,
      capacity: cap,
      result_len: resultLen,
      result_error: resultError,
      error_name:
        resultError !== null ? ERROR_NAMES[resultError] || null : null,
      result_position: resultPosition,
      wasmBytes,
      compile_ms: Number(elapsedMs.toFixed(3)),
      memory_before_bytes: memBefore,
      memory_after_bytes: memAfter,
      compiler_grew_memory: compilerGrewMemory,
    };
  }
}

/**
 * Exercise ABI v2 contract, boundaries, memory.grow view refresh, and repeated
 * instance reuse directly inside the browser page using browser-generated G0.
 */
export async function runInPageAbiChecks(g0Bytes, sampleSource) {
  const inst = await InPageCompilerInstance.create(g0Bytes);
  const checks = {};

  // 1. MAX_SOURCE_BYTES boundary & 0xffffffff sentinel
  const wsAtMax = inst.exports.workspace_required(MAX_SOURCE_BYTES) >>> 0;
  const scrAtMax = inst.exports.scratch_required(MAX_SOURCE_BYTES) >>> 0;
  const wsOverMax = inst.exports.workspace_required(MAX_SOURCE_BYTES + 1) >>> 0;
  const scrOverMax = inst.exports.scratch_required(MAX_SOURCE_BYTES + 1) >>> 0;
  const overLimitOk =
    wsAtMax !== OVER_LIMIT_SENTINEL &&
    scrAtMax !== OVER_LIMIT_SENTINEL &&
    wsOverMax === OVER_LIMIT_SENTINEL &&
    scrOverMax === OVER_LIMIT_SENTINEL;
  checks.over_limit_sentinel = {
    status: overLimitOk ? 'PASS' : 'FAIL',
    max_source_bytes: MAX_SOURCE_BYTES,
    ws_at_max: wsAtMax,
    scr_at_max: scrAtMax,
    ws_over_max: wsOverMax,
    scr_over_max: scrOverMax,
  };

  // 2. Empty input (must return status=2 rejected)
  const emptyRes = inst.compile('');
  checks.empty_input = {
    status:
      emptyRes.status === 2 && !emptyRes.compiler_grew_memory ? 'PASS' : 'FAIL',
    compile_status: emptyRes.status,
    result_error: emptyRes.result_error,
    error_name: emptyRes.error_name,
    compiler_grew_memory: emptyRes.compiler_grew_memory,
  };

  // 3. Insufficient workspace (capacity < 32)
  const capLt32 = inst.compile(sampleSource, { capacityOverride: 16 });
  checks.capacity_lt_32 = {
    status:
      capLt32.status === 1 && !capLt32.compiler_grew_memory ? 'PASS' : 'FAIL',
    capacity: 16,
    compile_status: capLt32.status,
    compiler_grew_memory: capLt32.compiler_grew_memory,
  };

  // 4. Insufficient workspace (capacity >= 32 -> status=1, required_bytes in result_len, error=0xffffffff, pos=0)
  const capGe32 = inst.compile(sampleSource, { capacityOverride: 32 });
  const capGe32Ok =
    capGe32.status === 1 &&
    capGe32.result_len !== null &&
    capGe32.result_len > 32 &&
    capGe32.result_error === OVER_LIMIT_SENTINEL &&
    capGe32.result_position === 0 &&
    !capGe32.compiler_grew_memory;
  checks.capacity_ge_32_short = {
    status: capGe32Ok ? 'PASS' : 'FAIL',
    capacity: 32,
    compile_status: capGe32.status,
    reported_required_bytes: capGe32.result_len,
    result_error: capGe32.result_error,
    result_position: capGe32.result_position,
    compiler_grew_memory: capGe32.compiler_grew_memory,
  };

  // 5. Exact-capacity retry using HEADER_BYTES + reported required output bytes
  const exactCap =
    capGe32.result_len && capGe32.result_len > 0
      ? HEADER_BYTES + capGe32.result_len
      : 1024;
  const exactMinus1 = inst.compile(sampleSource, {
    capacityOverride: exactCap - 1,
  });
  const exactRes = inst.compile(sampleSource, { capacityOverride: exactCap });
  const exactValid = Boolean(
    exactMinus1.status === 1 &&
      exactRes.status === 0 &&
      exactRes.wasmBytes &&
      WebAssembly.validate(exactRes.wasmBytes)
  );
  const exactSha = exactValid ? await sha256Hex(exactRes.wasmBytes) : null;
  checks.exact_capacity_retry = {
    status:
      exactValid && !exactRes.compiler_grew_memory && !exactMinus1.compiler_grew_memory
        ? 'PASS'
        : 'FAIL',
    capacity_minus_1_status: exactMinus1.status,
    capacity: exactCap,
    compile_status: exactRes.status,
    wasm_bytes: exactRes.wasmBytes ? exactRes.wasmBytes.length : 0,
    wasm_sha256: exactSha,
    wasm_valid: exactValid,
    compiler_grew_memory: exactRes.compiler_grew_memory,
  };

  // 6. memory.grow + TypedArray view refresh on the same instance
  const growsBefore = inst.memoryGrowCount;
  const memBeforeGrow = inst.exports.memory.buffer.byteLength;
  // Pad with a comment large enough to force >16MB scratch+workspace -> guaranteed memory.grow()
  const padLine = '// ' + 'a'.repeat(120) + '\n';
  const paddedSource = padLine.repeat(400) + sampleSource;
  const growRes = inst.compile(paddedSource);
  const growValid = Boolean(
    growRes.status === 0 &&
      growRes.wasmBytes &&
      WebAssembly.validate(growRes.wasmBytes)
  );
  const growSha = growValid ? await sha256Hex(growRes.wasmBytes) : null;
  const growsAfter = inst.memoryGrowCount;
  const memAfterGrow = inst.exports.memory.buffer.byteLength;
  const growOk =
    growValid &&
    growsAfter > growsBefore &&
    memAfterGrow > memBeforeGrow &&
    growSha === exactSha &&
    !growRes.compiler_grew_memory;
  checks.memory_grow_view_refresh = {
    status: growOk ? 'PASS' : 'FAIL',
    padded_source_bytes: growRes.source_bytes,
    memory_before_bytes: memBeforeGrow,
    memory_after_bytes: memAfterGrow,
    memory_grows_triggered: growsAfter - growsBefore,
    wasm_valid: growValid,
    wasm_sha256: growSha,
    matches_unpadded_sha256: growSha === exactSha,
    compiler_grew_memory: growRes.compiler_grew_memory,
  };

  // 7. Repeated compiles on the same instance (5x reuse + high-water mark memory)
  const repeatShas = [];
  let repeatAllOk = true;
  let anyCompilerGrow = false;
  for (let i = 0; i < 5; i++) {
    const r = inst.compile(sampleSource);
    const ok = Boolean(
      r.status === 0 && r.wasmBytes && WebAssembly.validate(r.wasmBytes)
    );
    const sha = ok ? await sha256Hex(r.wasmBytes) : null;
    repeatShas.push(sha);
    if (!ok || sha !== exactSha) repeatAllOk = false;
    if (r.compiler_grew_memory) anyCompilerGrow = true;
  }
  checks.repeated_compile_reuse = {
    status: repeatAllOk && !anyCompilerGrow ? 'PASS' : 'FAIL',
    iterations: 5,
    all_sha256_identical: repeatShas.every((s) => s !== null && s === exactSha),
    wasm_sha256: exactSha,
    compiler_grew_memory: anyCompilerGrow,
  };

  const allPass = Object.values(checks).every((c) => c.status === 'PASS');
  return {
    execution_host: 'browser_inpage_webassembly',
    status: allPass ? 'PASS' : 'FAIL',
    compile_count: inst.compileCount,
    initial_memory_bytes: inst.initialMemoryBytes,
    high_water_memory_bytes: inst.highWaterMemoryBytes,
    memory_grow_count: inst.memoryGrowCount,
    checks,
  };
}

/**
 * Run differential test suite directly inside the offline browser page using
 * browser-generated G0 via `WebAssembly.instantiate`.
 */
export async function runInPageDifferentialSuite(g0Bytes, diffCases) {
  const inst = await InPageCompilerInstance.create(g0Bytes);
  const results = [];
  let passed = 0;
  let failed = 0;

  for (const tc of diffCases) {
    const res = inst.compile(tc.source);
    const expectStatus = tc.expect_status !== undefined ? tc.expect_status : 0;

    if (expectStatus === 2) {
      const statusOk = res.status === 2 && !res.compiler_grew_memory;
      const errMatch =
        tc.expected_error !== undefined
          ? res.result_error === tc.expected_error
          : res.result_error !== null && res.result_error >= 1 && res.result_error <= 7;
      const ok = statusOk && errMatch;
      if (ok) passed += 1;
      else failed += 1;
      results.push({
        id: tc.id,
        category: tc.category || 'diagnostic',
        expect_status: 2,
        compile_status: res.status,
        result_error: res.result_error,
        error_name: res.error_name,
        result_position: res.result_position,
        compile_ms: res.compile_ms,
        compiler_grew_memory: res.compiler_grew_memory,
        status: ok ? 'PASS' : 'FAIL',
      });
      continue;
    }

    if (res.status !== 0 || !res.wasmBytes) {
      failed += 1;
      results.push({
        id: tc.id,
        category: tc.category || 'valid',
        expect_status: 0,
        compile_status: res.status,
        result_error: res.result_error,
        error_name: res.error_name,
        result_position: res.result_position,
        wasm_bytes: 0,
        wasm_sha256: null,
        wasm_valid: false,
        exec_ok: false,
        exec_results: [],
        compile_ms: res.compile_ms,
        compiler_grew_memory: res.compiler_grew_memory,
        status: 'FAIL',
      });
      continue;
    }

    const wasmValid = WebAssembly.validate(res.wasmBytes);
    const wasmSha = await sha256Hex(res.wasmBytes);
    const execInfo = wasmValid
      ? await executeChildInvokes(res.wasmBytes, tc.invokes || [])
      : { exec_ok: false, results: [] };
    const ok = wasmValid && execInfo.exec_ok && !res.compiler_grew_memory;
    if (ok) passed += 1;
    else failed += 1;

    results.push({
      id: tc.id,
      category: tc.category || 'valid',
      expect_status: 0,
      compile_status: res.status,
      wasm_bytes: res.wasmBytes.length,
      wasm_sha256: wasmSha,
      wasm_valid: wasmValid,
      exec_ok: execInfo.exec_ok,
      exec_results: execInfo.results,
      compile_ms: res.compile_ms,
      compiler_grew_memory: res.compiler_grew_memory,
      status: ok ? 'PASS' : 'FAIL',
    });
  }

  return {
    execution_host: 'browser_inpage_webassembly',
    status: failed === 0 && results.length > 0 ? 'PASS' : 'FAIL',
    total_cases: results.length,
    passed_cases: passed,
    failed_cases: failed,
    compile_count: inst.compileCount,
    initial_memory_bytes: inst.initialMemoryBytes,
    high_water_memory_bytes: inst.highWaterMemoryBytes,
    memory_grow_count: inst.memoryGrowCount,
    cases: results,
  };
}

/**
 * Attempt in-page self-compilation chain G0(S) -> G1, G1(S) -> G2, G2(S) -> G3
 * directly via browser WebAssembly.instantiate without Node host10.mjs.
 */
export async function runInPageFixedPointChain(g0Bytes, compilerSource) {
  const srcBytes = new TextEncoder().encode(compilerSource);
  const srcSha = await sha256Hex(srcBytes);
  const g0Sha = await sha256Hex(g0Bytes);

  const report = {
    execution_host: 'browser_inpage_webassembly',
    status: 'FAIL',
    input_bytes: srcBytes.length,
    input_sha256: srcSha,
    g0_bytes: g0Bytes.length,
    g0_sha256: g0Sha,
    last_completed_generation: 'G0',
    halted_at: null,
    error: null,
    generations: {},
    g1_eq_g2: false,
    g2_eq_g3: false,
    g1_eq_g2_eq_g3: false,
    g1_base64: null,
    g2_base64: null,
    g3_base64: null,
  };

  const steps = [
    { key: 'g1', label: 'G1' },
    { key: 'g2', label: 'G2' },
    { key: 'g3', label: 'G3' },
  ];

  let currentCompilerBytes = g0Bytes;
  const outputs = {};

  for (const step of steps) {
    try {
      const inst = await InPageCompilerInstance.create(currentCompilerBytes);
      const res = inst.compile(compilerSource);
      if (res.status !== 0 || !res.wasmBytes) {
        report.halted_at = step.label;
        report.error = `${step.label} compile_v2 returned status=${res.status}, error=${res.result_error} (${res.error_name}), pos=${res.result_position}`;
        report.generations[step.key] = {
          status: 'FAIL',
          compile_status: res.status,
          result_error: res.result_error,
          error_name: res.error_name,
          result_position: res.result_position,
          compile_ms: res.compile_ms,
          memory_before_bytes: res.memory_before_bytes,
          memory_after_bytes: res.memory_after_bytes,
          high_water_memory_bytes: inst.highWaterMemoryBytes,
          memory_grow_count: inst.memoryGrowCount,
          compiler_grew_memory: res.compiler_grew_memory,
        };
        return report;
      }
      const valid = WebAssembly.validate(res.wasmBytes);
      const sha = await sha256Hex(res.wasmBytes);
      report.generations[step.key] = {
        status: valid && !res.compiler_grew_memory ? 'PASS' : 'FAIL',
        compile_status: res.status,
        wasm_bytes: res.wasmBytes.length,
        wasm_sha256: sha,
        wasm_valid: valid,
        compile_ms: res.compile_ms,
        memory_before_bytes: res.memory_before_bytes,
        memory_after_bytes: res.memory_after_bytes,
        high_water_memory_bytes: inst.highWaterMemoryBytes,
        memory_grow_count: inst.memoryGrowCount,
        compiler_grew_memory: res.compiler_grew_memory,
      };
      if (!valid || res.compiler_grew_memory) {
        report.halted_at = step.label;
        report.error = !valid
          ? `${step.label} failed WebAssembly.validate`
          : `${step.label} compiler unexpectedly grew memory`;
        return report;
      }
      outputs[step.key] = { bytes: res.wasmBytes, sha };
      report[`${step.key}_base64`] = uint8ArrayToBase64(res.wasmBytes);
      report.last_completed_generation = step.label;
      currentCompilerBytes = res.wasmBytes;
    } catch (err) {
      report.halted_at = step.label;
      report.error = `${step.label} exception: ${err && err.message ? err.message : String(err)}`;
      return report;
    }
  }

  report.g1_eq_g2 =
    outputs.g1.bytes.length === outputs.g2.bytes.length &&
    outputs.g1.sha === outputs.g2.sha;
  report.g2_eq_g3 =
    outputs.g2.bytes.length === outputs.g3.bytes.length &&
    outputs.g2.sha === outputs.g3.sha;
  report.g1_eq_g2_eq_g3 = report.g1_eq_g2 && report.g2_eq_g3;
  report.status = report.g1_eq_g2_eq_g3 ? 'PASS' : 'FAIL';
  return report;
}
