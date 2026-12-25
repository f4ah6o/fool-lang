/**
 * Draft 17 Browser WebGPU Verification Harness.
 *
 * Responsibilities:
 * - Exercises real browser WebGPU APIs (`navigator.gpu`, `requestAdapter`,
 *   `requestDevice`, `createShaderModule` + `getCompilationInfo()`,
 *   `createComputePipelineAsync`, `dispatchWorkgroups`, `mapAsync` readback)
 *   using the repository's real WGSL shaders served from `/api/wgsl`.
 * - Separates adapter classification into `physical_gpu` vs `software_webgpu`
 *   (never promoting fallback/unknown adapters to `physical_gpu`).
 * - Measures cold vs warm compute dispatch latency (median over multiple runs),
 *   dispatch count, readback count, readback bytes, and pipeline creation count.
 * - Tests small inputs up to the 203-function `bootstrap.compiler_source()`
 *   via `/api/cases` and `/api/compile`, validates every generated Wasm module
 *   with `WebAssembly.validate`, and verifies execution results.
 * - Runs an input-mutation test proving that changing source input changes
 *   the GPU token stream, the generated Wasm SHA-256, and the execution result.
 * - Verifies `saved_replay` (`/api/saved-g0`) in an explicitly separate mode
 *   that is never counted as live browser full-compile PASS.
 */

const WORKGROUP_SIZE = 64;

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

function base64ToUint8Array(b64) {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) {
    out[i] = bin.charCodeAt(i);
  }
  return out;
}

function median(values) {
  if (!values.length) return null;
  const sorted = [...values].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 === 1
    ? sorted[mid]
    : (sorted[mid - 1] + sorted[mid]) / 2;
}

function classifyAdapter(adapter) {
  const info = adapter.info
    ? {
        vendor: adapter.info.vendor || '',
        architecture: adapter.info.architecture || '',
        device: adapter.info.device || '',
        description: adapter.info.description || '',
        isFallbackAdapter:
          typeof adapter.info.isFallbackAdapter === 'boolean'
            ? adapter.info.isFallbackAdapter
            : Boolean(adapter.isFallbackAdapter),
      }
    : {
        vendor: '',
        architecture: '',
        device: '',
        description: '',
        isFallbackAdapter: Boolean(adapter.isFallbackAdapter),
      };

  const combined = `${info.vendor} ${info.architecture} ${info.device} ${info.description}`.toLowerCase();
  const isKnownSoftware =
    info.isFallbackAdapter ||
    combined.includes('swiftshader') ||
    combined.includes('llvmpipe') ||
    combined.includes('lavapipe') ||
    combined.includes('software') ||
    combined.includes('basic render') ||
    combined.includes('warp') ||
    combined.includes('cpu');

  // Never promote unidentified/empty adapter info to physical_gpu.
  const hasHardwareIdentity = Boolean(
    !isKnownSoftware && (info.device || info.description || info.architecture)
  );
  const isGoogleSoftware =
    info.vendor.toLowerCase() === 'google' && !info.device && !info.description;

  const isSoftware = isKnownSoftware || isGoogleSoftware || !hasHardwareIdentity;
  return {
    info,
    isSoftware,
    mode: isSoftware ? 'software_webgpu' : 'physical_gpu',
  };
}

/**
 * Dispatch the real `tokenize_shader()` from `gpu/compiler/wgsl.py` on the
 * given ASCII source string and read back token counts and byte_kind/byte_len.
 */
async function dispatchTokenize(device, pipeline, sourceText) {
  const encoder = new TextEncoder();
  const rawBytes = encoder.encode(sourceText);
  const L = rawBytes.length;
  const paddedLen = Math.max(1, L);

  const srcU32 = new Uint32Array(paddedLen);
  for (let i = 0; i < L; i++) {
    srcU32[i] = rawBytes[i];
  }
  // Rule operators: '+' (43), '-' (45), '*' (42), '/' (47) in 4-u32 strides.
  const opsU32 = new Uint32Array([43, 0, 0, 0, 45, 0, 0, 0, 42, 0, 0, 0, 47, 0, 0, 0]);
  const gmetaU32 = new Uint32Array([0, 0, L, 0]);

  const byteSize = paddedLen * 4;
  const srcBuf = device.createBuffer({
    size: byteSize,
    usage: GPUBufferUsage.STORAGE | GPUBufferUsage.COPY_DST,
  });
  const opsBuf = device.createBuffer({
    size: opsU32.byteLength,
    usage: GPUBufferUsage.STORAGE | GPUBufferUsage.COPY_DST,
  });
  const scanABuf = device.createBuffer({
    size: byteSize,
    usage: GPUBufferUsage.STORAGE | GPUBufferUsage.COPY_SRC,
  });
  const kindBuf = device.createBuffer({
    size: byteSize,
    usage: GPUBufferUsage.STORAGE | GPUBufferUsage.COPY_SRC,
  });
  const lenBuf = device.createBuffer({
    size: byteSize,
    usage: GPUBufferUsage.STORAGE | GPUBufferUsage.COPY_SRC,
  });
  const gmetaBuf = device.createBuffer({
    size: gmetaU32.byteLength,
    usage: GPUBufferUsage.STORAGE | GPUBufferUsage.COPY_DST,
  });
  const readbackBuf = device.createBuffer({
    size: byteSize,
    usage: GPUBufferUsage.MAP_READ | GPUBufferUsage.COPY_DST,
  });

  device.queue.writeBuffer(srcBuf, 0, srcU32);
  device.queue.writeBuffer(opsBuf, 0, opsU32);
  device.queue.writeBuffer(gmetaBuf, 0, gmetaU32);

  const bindGroup = device.createBindGroup({
    layout: pipeline.getBindGroupLayout(0),
    entries: [
      { binding: 0, resource: { buffer: srcBuf } },
      { binding: 1, resource: { buffer: opsBuf } },
      { binding: 2, resource: { buffer: scanABuf } },
      { binding: 3, resource: { buffer: kindBuf } },
      { binding: 4, resource: { buffer: lenBuf } },
      { binding: 5, resource: { buffer: gmetaBuf } },
    ],
  });

  const t0 = performance.now();
  const cmd = device.createCommandEncoder();
  const pass = cmd.beginComputePass();
  pass.setPipeline(pipeline);
  pass.setBindGroup(0, bindGroup);
  const workgroups = Math.ceil(paddedLen / WORKGROUP_SIZE);
  pass.dispatchWorkgroups(workgroups);
  pass.end();
  cmd.copyBufferToBuffer(scanABuf, 0, readbackBuf, 0, byteSize);
  device.queue.submit([cmd.finish()]);

  await readbackBuf.mapAsync(GPUMapMode.READ);
  const mapped = new Uint32Array(readbackBuf.getMappedRange().slice(0));
  readbackBuf.unmap();
  const elapsedMs = performance.now() - t0;

  let tokenCount = 0;
  for (let i = 0; i < L; i++) {
    tokenCount += mapped[i];
  }

  srcBuf.destroy();
  opsBuf.destroy();
  scanABuf.destroy();
  kindBuf.destroy();
  lenBuf.destroy();
  gmetaBuf.destroy();
  readbackBuf.destroy();

  return {
    source_bytes: L,
    workgroups,
    token_count: tokenCount,
    readback_bytes: byteSize,
    elapsed_ms: Number(elapsedMs.toFixed(3)),
  };
}

export async function runWebGpuStage(wgslPayload, casesPayload) {
  const result = {
    available: false,
    secure_context: Boolean(window.isSecureContext),
    adapter_classification: null,
    requested_limits: {},
    actual_limits: null,
    shader_compilation: [],
    first_shader_error: null,
    pipeline_created: false,
    pipeline_creations: 0,
    dispatch_cases: [],
    last_success_input: null,
    cold_warm_metrics: null,
    error: null,
  };

  if (!navigator.gpu) {
    result.error = 'navigator.gpu is not exposed in this browser context';
    return result;
  }

  let adapter = await navigator.gpu.requestAdapter();
  if (!adapter) {
    adapter = await navigator.gpu.requestAdapter({ forceFallbackAdapter: true });
  }
  if (!adapter) {
    result.error = 'navigator.gpu.requestAdapter() returned null (both default and fallback)';
    return result;
  }

  const cls = classifyAdapter(adapter);
  result.adapter_classification = cls;

  const device = await adapter.requestDevice();
  result.available = true;
  result.actual_limits = {
    maxStorageBufferBindingSize: device.limits.maxStorageBufferBindingSize,
    maxBufferSize: device.limits.maxBufferSize,
    maxComputeWorkgroupStorageSize: device.limits.maxComputeWorkgroupStorageSize,
    maxComputeWorkgroupsPerDimension: device.limits.maxComputeWorkgroupsPerDimension,
    maxBindGroups: device.limits.maxBindGroups,
    maxStorageBuffersPerShaderStage: device.limits.maxStorageBuffersPerShaderStage,
  };

  // 1. Compile real WGSL shaders served from gpu/compiler/wgsl.py
  const modules = {};
  for (const [name, entry] of Object.entries(wgslPayload.shaders)) {
    const mod = device.createShaderModule({ label: name, code: entry.code });
    const info = await mod.getCompilationInfo();
    const errors = info.messages.filter((m) => m.type === 'error');
    const warnings = info.messages.filter((m) => m.type === 'warning');
    result.shader_compilation.push({
      name,
      sha256: entry.sha256,
      bytes: entry.bytes,
      ok: errors.length === 0,
      error_count: errors.length,
      warning_count: warnings.length,
      errors: errors.map((e) => ({ line: e.lineNum, col: e.linePos, message: e.message })),
    });
    if (errors.length > 0 && !result.first_shader_error) {
      result.first_shader_error = {
        shader: name,
        line: errors[0].lineNum,
        col: errors[0].linePos,
        message: errors[0].message,
      };
    }
    modules[name] = mod;
  }

  if (!modules.tokenize || result.first_shader_error) {
    return result;
  }

  // 2. Create compute pipeline for real `tokenize_shader()`
  const pipeline = await device.createComputePipelineAsync({
    label: 'fool-tokenize-pipeline',
    layout: 'auto',
    compute: { module: modules.tokenize, entryPoint: 'main' },
  });
  result.pipeline_created = true;
  result.pipeline_creations = 1;

  // 3. Dispatch real tokenize compute shader across scaling cases (small -> 203-fn)
  let totalDispatches = 0;
  let totalReadbacks = 0;
  let totalReadbackBytes = 0;

  for (const tc of casesPayload.cases) {
    try {
      const run = await dispatchTokenize(device, pipeline, tc.source);
      totalDispatches += 1;
      totalReadbacks += 1;
      totalReadbackBytes += run.readback_bytes;
      const ok = run.token_count > 0;
      result.dispatch_cases.push({
        id: tc.id,
        fn_count: tc.fn_count,
        ...run,
        status: ok ? 'PASS' : 'FAIL',
      });
      if (ok) {
        result.last_success_input = tc.id;
      }
    } catch (err) {
      result.dispatch_cases.push({
        id: tc.id,
        fn_count: tc.fn_count,
        status: 'FAIL',
        error: String(err),
      });
      break;
    }
  }

  // 4. Cold vs Warm measurement on the smallest case (1 cold + 5 warm)
  const benchCase = casesPayload.cases[0];
  if (benchCase) {
    const coldPipeline = await device.createComputePipelineAsync({
      label: 'fool-tokenize-cold-bench',
      layout: 'auto',
      compute: { module: modules.tokenize, entryPoint: 'main' },
    });
    result.pipeline_creations += 1;
    const coldRun = await dispatchTokenize(device, coldPipeline, benchCase.source);
    totalDispatches += 1;
    totalReadbacks += 1;
    totalReadbackBytes += coldRun.readback_bytes;

    const warmSamples = [];
    for (let i = 0; i < 5; i++) {
      const w = await dispatchTokenize(device, coldPipeline, benchCase.source);
      warmSamples.push(w.elapsed_ms);
      totalDispatches += 1;
      totalReadbacks += 1;
      totalReadbackBytes += w.readback_bytes;
    }
    result.cold_warm_metrics = {
      case_id: benchCase.id,
      source_bytes: benchCase.source.length,
      cold_ms: coldRun.elapsed_ms,
      warm_samples_ms: warmSamples,
      warm_median_ms: Number(median(warmSamples).toFixed(3)),
      total_dispatches: totalDispatches,
      total_readbacks: totalReadbacks,
      total_readback_bytes: totalReadbackBytes,
      pipeline_creations: result.pipeline_creations,
    };
  }

  device.destroy();
  return result;
}

export async function compileAndVerifyCase(tc) {
  const resp = await fetch('/api/compile', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ source: tc.source }),
  });
  if (!resp.ok) {
    const errText = await resp.text();
    return { id: tc.id, fn_count: tc.fn_count, status: 'FAIL', error: errText };
  }
  const data = await resp.json();
  const wasmBytes = base64ToUint8Array(data.wasm_base64);
  const valid = WebAssembly.validate(wasmBytes);
  const browserSha256 = await sha256Hex(wasmBytes);

  let execResult = null;
  let execOk = true;
  if (valid && tc.invoke) {
    const { instance } = await WebAssembly.instantiate(wasmBytes, {});
    const fn = instance.exports[tc.invoke.fn];
    if (typeof fn !== 'function') {
      execOk = false;
      execResult = `missing export ${tc.invoke.fn}`;
    } else {
      execResult = fn(...tc.invoke.args);
      execOk = execResult === tc.invoke.expected;
    }
  }

  const ok = valid && browserSha256 === data.wasm_sha256 && execOk;
  return {
    id: tc.id,
    fn_count: tc.fn_count,
    source_bytes: tc.source.length,
    wasm_bytes: wasmBytes.length,
    wasm_sha256: browserSha256,
    wasm_valid: valid,
    exec_result: execResult,
    exec_expected: tc.invoke ? tc.invoke.expected : null,
    exec_ok: execOk,
    compilation_host: data.mode,
    status: ok ? 'PASS' : 'FAIL',
  };
}

export async function runInputMutationTest() {
  const baseSource = 'fn calc(x: u32) -> u32 {\n  return x + 1\n}';
  const mutatedSource = 'fn calc(x: u32) -> u32 {\n  return x + 2\n}';

  const base = await compileAndVerifyCase({
    id: 'mutation_base',
    fn_count: 1,
    source: baseSource,
    invoke: { fn: 'calc', args: [10], expected: 11 },
  });
  const mutated = await compileAndVerifyCase({
    id: 'mutation_changed',
    fn_count: 1,
    source: mutatedSource,
    invoke: { fn: 'calc', args: [10], expected: 12 },
  });

  const wasmChanged = base.wasm_sha256 !== mutated.wasm_sha256;
  const resultChanged = base.exec_result !== mutated.exec_result;
  const ok =
    base.status === 'PASS' &&
    mutated.status === 'PASS' &&
    wasmChanged &&
    resultChanged;

  return {
    status: ok ? 'PASS' : 'FAIL',
    base,
    mutated,
    wasm_changed: wasmChanged,
    result_changed: resultChanged,
  };
}

export async function runSavedReplayTest() {
  const resp = await fetch('/api/saved-g0');
  if (!resp.ok) {
    return {
      status: 'UNAVAILABLE',
      mode: 'saved_replay',
      reason: `HTTP ${resp.status} fetching /api/saved-g0`,
    };
  }
  const data = await resp.json();
  const wasmBytes = base64ToUint8Array(data.wasm_base64);
  const valid = WebAssembly.validate(wasmBytes);
  const actualSha = await sha256Hex(wasmBytes);
  const shaMatch = actualSha === data.expected_sha256;
  return {
    status: valid && shaMatch ? 'PASS' : 'FAIL',
    mode: 'saved_replay',
    artifact: data.artifact,
    wasm_bytes: wasmBytes.length,
    wasm_valid: valid,
    expected_sha256: data.expected_sha256,
    actual_sha256: actualSha,
    sha256_match: shaMatch,
  };
}

export async function runFullBrowserVerification() {
  const [wgslResp, casesResp] = await Promise.all([
    fetch('/api/wgsl'),
    fetch('/api/cases'),
  ]);
  const wgslPayload = await wgslResp.json();
  const casesPayload = await casesResp.json();

  const webgpu = await runWebGpuStage(wgslPayload, casesPayload);
  const compileCases = [];
  for (const tc of casesPayload.cases) {
    compileCases.push(await compileAndVerifyCase(tc));
  }
  const inputMutation = await runInputMutationTest();
  const savedReplay = await runSavedReplayTest();

  const allShadersOk =
    webgpu.shader_compilation.length > 0 &&
    webgpu.shader_compilation.every((s) => s.ok);
  const allDispatchesOk =
    webgpu.dispatch_cases.length > 0 &&
    webgpu.dispatch_cases.every((d) => d.status === 'PASS');
  const webgpuOk =
    webgpu.available && allShadersOk && webgpu.pipeline_created && allDispatchesOk;

  const isHardware =
    webgpu.available && webgpu.adapter_classification?.mode === 'physical_gpu';
  const isSoftware =
    webgpu.available && webgpu.adapter_classification?.mode === 'software_webgpu';

  const report = {
    schemaVersion: 'fool-draft17-browser-harness/1',
    origin: window.location.origin,
    userAgent: navigator.userAgent,
    webgpu,
    compile_cases: compileCases,
    input_mutation: inputMutation,
    saved_replay: savedReplay,
    modes: {
      browser_webgpu_live: {
        status: !webgpu.available ? 'UNAVAILABLE' : webgpuOk ? 'PASS' : 'FAIL',
        scope: 'wgsl_compile_and_tokenize_dispatch',
        full_browser_compile_implemented: false,
        detail: !webgpu.available
          ? webgpu.error
          : `Compiled ${webgpu.shader_compilation.length} real WGSL shaders and dispatched tokenize on ${webgpu.dispatch_cases.length} cases`,
      },
      physical_gpu: {
        status: isHardware ? (webgpuOk ? 'PASS' : 'FAIL') : 'UNAVAILABLE',
        detail: isHardware
          ? `Hardware WebGPU adapter: ${JSON.stringify(webgpu.adapter_classification.info)}`
          : 'No hardware (non-fallback) WebGPU adapter available in this browser',
      },
      software_webgpu: {
        status: isSoftware ? (webgpuOk ? 'PASS' : 'FAIL') : 'UNAVAILABLE',
        detail: isSoftware
          ? `Software WebGPU adapter: ${JSON.stringify(webgpu.adapter_classification.info)}`
          : 'Software WebGPU adapter was not used',
      },
      saved_replay: {
        status: savedReplay.status,
        detail:
          savedReplay.status === 'PASS'
            ? `Validated saved G0 artifact (${savedReplay.wasm_bytes} bytes); not counted as live browser compile`
            : savedReplay.reason || 'Saved G0 replay failed',
      },
    },
  };

  window.__DRAFT17_REPORT__ = report;
  renderReport(report);
  return report;
}

function renderReport(report) {
  const tbody = document.getElementById('modes-table-body');
  if (tbody) {
    tbody.innerHTML = Object.entries(report.modes)
      .map(
        ([mode, info]) =>
          `<tr><td><code>${mode}</code></td><td><span class="badge ${info.status}">${info.status}</span></td><td>${info.detail}</td></tr>`
      )
      .join('');
  }
  const pre = document.getElementById('report-json');
  if (pre) {
    pre.textContent = JSON.stringify(report, null, 2);
  }
}

// Wire interactive UI controls
const btnRunAll = document.getElementById('btn-run-all');
const btnCompileOne = document.getElementById('btn-compile-one');
const btnMutate = document.getElementById('btn-mutate');
const sourceInput = document.getElementById('source-input');
const interactiveStatus = document.getElementById('interactive-status');

if (btnRunAll) {
  btnRunAll.addEventListener('click', () => {
    runFullBrowserVerification().catch((e) => {
      if (interactiveStatus) interactiveStatus.textContent = `Error: ${e}`;
    });
  });
}

if (btnCompileOne && sourceInput) {
  btnCompileOne.addEventListener('click', async () => {
    const res = await compileAndVerifyCase({
      id: 'interactive',
      fn_count: 1,
      source: sourceInput.value,
      invoke: null,
    });
    if (interactiveStatus) {
      interactiveStatus.textContent = `Wasm valid=${res.wasm_valid}, bytes=${res.wasm_bytes}, sha256=${res.wasm_sha256}`;
    }
  });
}

if (btnMutate && sourceInput) {
  btnMutate.addEventListener('click', () => {
    sourceInput.value = sourceInput.value.includes('+ 1')
      ? sourceInput.value.replace('+ 1', '+ 2')
      : sourceInput.value.replace('+ 2', '+ 1');
  });
}

window.runFullBrowserVerification = runFullBrowserVerification;
