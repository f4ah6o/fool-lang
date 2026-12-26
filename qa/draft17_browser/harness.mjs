/**
 * Draft 17/18 Browser WebGPU Verification Harness.
 *
 * Responsibilities:
 * - Exercises real browser WebGPU APIs (`navigator.gpu`, `requestAdapter`,
 *   `requestDevice`, `createShaderModule` + `getCompilationInfo()`,
 *   `createComputePipelineAsync`, `dispatchWorkgroups`, `mapAsync` readback).
 * - PR 1: Tokenize-only verification (`runFullBrowserVerification`) with
 *   3-way adapter classification (`physical_gpu`, `software_webgpu`, `unknown`),
 *   independent tokenize correctness + 3 mutation checks, and explicitly
 *   separated `server_reference` (`/api/compile`) and `saved_replay` (`/api/saved-g0`).
 * - PR 2: Full in-browser WebGPU compilation (`runOfflineFullCompileVerification`)
 *   running `BrowserWebGpuCompiler` from `/compiler_gpu.mjs` using the static
 *   SSOT WGSL bundle (`/wgsl_bundle.json`) completely offline (zero network
 *   requests), covering dynamic unseen inputs (constants, branches, loops,
 *   calls, arrays, syntax error), input-edit mutation, 2x determinism,
 *   GPU-output-corruption negative test, full scaling ladder
 *   `1 -> 8 -> 16 -> 67 -> 72 -> 116 -> 203` (`bootstrap.compiler_source()`),
 *   and cold vs warm metrics.
 */

import {
  BrowserWebGpuCompiler,
  GPU_HOST_RESPONSIBILITIES,
} from './compiler_gpu.mjs';
import {
  runInPageAbiChecks,
  runInPageDifferentialSuite,
  runInPageFixedPointChain,
} from './inpage_g0_runner.mjs';

const WORKGROUP_SIZE = 64;
const DEFAULT_RULE_OPS = [43, 45, 42, 47];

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

function uint8ArrayToBase64(bytes) {
  let bin = '';
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    bin += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(bin);
}

function median(values) {
  if (!values.length) return null;
  const sorted = [...values].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 === 1
    ? sorted[mid]
    : (sorted[mid - 1] + sorted[mid]) / 2;
}

const SOFTWARE_KEYWORDS = [
  'swiftshader',
  'llvmpipe',
  'lavapipe',
  'softpipe',
  'software',
  'basic render',
  'microsoft basic',
  'warp',
  'cpu',
];

const HARDWARE_KEYWORDS = [
  /\bnvidia\b/,
  /\bgeforce\b/,
  /\brtx\b/,
  /\bgtx\b/,
  /\bquadro\b/,
  /\bamd\b/,
  /\bradeon\b/,
  /\bintel\b/,
  /\biris\b/,
  /\barc\b/,
  /\bapple\b/,
  /\bm[1-9]\b/,
  /\bmetal\b/,
  /\bqualcomm\b/,
  /\badreno\b/,
  /\bmali\b/,
  /\bpowervr\b/,
];

/**
 * Classify a WebGPU adapter into `physical_gpu`, `software_webgpu`, or `unknown`.
 */
export function classifyAdapter(adapter) {
  const rawInfo = adapter && adapter.info ? adapter.info : {};
  let rawFallback = null;
  if (typeof rawInfo.isFallbackAdapter === 'boolean') {
    rawFallback = rawInfo.isFallbackAdapter;
  } else if (adapter && typeof adapter.isFallbackAdapter === 'boolean') {
    rawFallback = adapter.isFallbackAdapter;
  }

  const info = {
    vendor: typeof rawInfo.vendor === 'string' ? rawInfo.vendor.trim() : '',
    architecture:
      typeof rawInfo.architecture === 'string' ? rawInfo.architecture.trim() : '',
    device: typeof rawInfo.device === 'string' ? rawInfo.device.trim() : '',
    description:
      typeof rawInfo.description === 'string' ? rawInfo.description.trim() : '',
    isFallbackAdapter: rawFallback,
    fallback_flag_present: rawFallback !== null,
  };

  const combined = `${info.vendor} ${info.architecture} ${info.device} ${info.description}`
    .trim()
    .toLowerCase();

  const hasAnyInfo = combined.length > 0;
  const hasSoftwareKeyword = SOFTWARE_KEYWORDS.some((kw) =>
    combined.includes(kw)
  );
  const hasKnownHardwareKeyword = HARDWARE_KEYWORDS.some((re) =>
    re.test(combined)
  );
  const isGoogleOnly =
    info.vendor.toLowerCase() === 'google' &&
    !info.device &&
    !info.description &&
    !info.architecture;

  const hasHardwareIdentity = Boolean(
    !hasSoftwareKeyword &&
      !isGoogleOnly &&
      (hasKnownHardwareKeyword ||
        (info.vendor && info.device) ||
        (info.vendor && info.description) ||
        (info.device && info.architecture))
  );

  const contradictory = Boolean(
    (hasKnownHardwareKeyword && hasSoftwareKeyword) ||
      (hasHardwareIdentity && rawFallback === true) ||
      (hasSoftwareKeyword && rawFallback === false)
  );

  if (contradictory) {
    return {
      info,
      classification: 'unknown',
      isSoftware: false,
      isHardware: false,
      contradictory: true,
      mode: 'unknown',
      reason: 'contradictory_adapter_info',
    };
  }

  if (rawFallback === true || hasSoftwareKeyword) {
    return {
      info,
      classification: 'software',
      isSoftware: true,
      isHardware: false,
      contradictory: false,
      mode: 'software_webgpu',
      reason:
        rawFallback === true ? 'fallback_adapter' : 'software_renderer_detected',
    };
  }

  if (!hasAnyInfo || !hasHardwareIdentity) {
    return {
      info,
      classification: 'unknown',
      isSoftware: false,
      isHardware: false,
      contradictory: false,
      mode: 'unknown',
      reason: 'insufficient_adapter_info',
    };
  }

  return {
    info,
    classification: 'hardware',
    isSoftware: false,
    isHardware: true,
    contradictory: false,
    mode: 'physical_gpu',
    reason: 'hardware_identity_verified',
  };
}

/**
 * Independent reference tokenizer matching `gpu/compiler/wgsl.py:tokenize_shader()`.
 */
export function referenceTokenize(sourceText, ruleOps = DEFAULT_RULE_OPS) {
  const bytes = new TextEncoder().encode(sourceText);
  const L = bytes.length;
  const opsSet = new Set(ruleOps);
  const isAlpha = (c) => (c >= 65 && c <= 90) || (c >= 97 && c <= 122);
  const isDigit = (c) => c >= 48 && c <= 57;
  const isWord = (c) => isAlpha(c) || isDigit(c) || c === 95;
  const isSpace = (c) => c === 32 || c === 9 || c === 10 || c === 13;
  const isStructSym = (c) =>
    c === 40 || c === 41 || c === 123 || c === 125 || c === 58 || c === 44;

  const tokens = [];
  let i = 0;
  while (i < L) {
    const c = bytes[i];
    if (isSpace(c)) {
      i += 1;
      continue;
    }
    if (c === 47 && i + 1 < L && bytes[i + 1] === 47) {
      i += 2;
      while (i < L && bytes[i] !== 10 && bytes[i] !== 13) {
        i += 1;
      }
      continue;
    }
    if (isAlpha(c) || c === 95) {
      let j = i + 1;
      while (j < L && isWord(bytes[j])) j += 1;
      tokens.push([1, i, j]);
      i = j;
      continue;
    }
    if (isDigit(c)) {
      let d = i + 1;
      while (d < L && isDigit(bytes[d])) d += 1;
      tokens.push([2, i, d]);
      i = d;
      continue;
    }
    if (c === 45 && i + 1 < L && bytes[i + 1] === 62) {
      tokens.push([3, i, i + 2]);
      i += 2;
      continue;
    }
    if (c === 46 && i + 1 < L && bytes[i + 1] === 46) {
      tokens.push([3, i, i + 2]);
      i += 2;
      continue;
    }
    if ((c === 60 || c === 62) && i + 1 < L && bytes[i + 1] === c) {
      tokens.push([3, i, i + 2]);
      i += 2;
      continue;
    }
    if (
      (c === 60 || c === 62 || c === 33 || c === 61) &&
      i + 1 < L &&
      bytes[i + 1] === 61
    ) {
      tokens.push([3, i, i + 2]);
      i += 2;
      continue;
    }
    if (
      isStructSym(c) ||
      c === 61 ||
      c === 60 ||
      c === 62 ||
      c === 38 ||
      c === 33 ||
      opsSet.has(c)
    ) {
      tokens.push([3, i, i + 1]);
      i += 1;
      continue;
    }
    tokens.push([4, i, i + 1]);
    i += 1;
  }
  return tokens;
}

export function verifyTokenizeOutput(
  sourceText,
  actualTokens,
  ruleOps = DEFAULT_RULE_OPS
) {
  const expected = referenceTokenize(sourceText, ruleOps);
  if (!Array.isArray(actualTokens)) {
    return {
      status: 'FAIL',
      expected_count: expected.length,
      actual_count: null,
      exact_match: false,
      first_mismatch: { reason: 'actual_tokens_not_array' },
    };
  }
  const minLen = Math.min(expected.length, actualTokens.length);
  let firstMismatch = null;
  for (let i = 0; i < minLen; i++) {
    const exp = expected[i];
    const act = actualTokens[i];
    if (
      !Array.isArray(act) ||
      act.length !== 3 ||
      act[0] !== exp[0] ||
      act[1] !== exp[1] ||
      act[2] !== exp[2]
    ) {
      firstMismatch = {
        index: i,
        expected: exp,
        actual: act,
        reason: 'token_kind_or_span_mismatch',
      };
      break;
    }
  }
  if (!firstMismatch && expected.length !== actualTokens.length) {
    firstMismatch = {
      index: minLen,
      expected_count: expected.length,
      actual_count: actualTokens.length,
      reason:
        actualTokens.length === 0
          ? 'all_zero_or_empty_output'
          : actualTokens.length < expected.length
            ? 'trailing_tokens_missing'
            : 'extra_tokens_emitted',
    };
  }
  const exactMatch = firstMismatch === null;
  return {
    status: exactMatch ? 'PASS' : 'FAIL',
    expected_count: expected.length,
    actual_count: actualTokens.length,
    exact_match: exactMatch,
    first_token: expected.length ? expected[0] : null,
    last_token: expected.length ? expected[expected.length - 1] : null,
    first_mismatch: firstMismatch,
  };
}

export function runTokenizeMutationChecks(
  sourceText,
  ruleOps = DEFAULT_RULE_OPS
) {
  const baseline = referenceTokenize(sourceText, ruleOps);
  const checks = [];

  const allZeroRes = verifyTokenizeOutput(sourceText, [], ruleOps);
  checks.push({
    mutation: 'all_zero',
    detected: allZeroRes.status === 'FAIL',
    verifier_status: allZeroRes.status,
    reason: allZeroRes.first_mismatch?.reason || null,
  });

  const trailingMissing = baseline.slice(0, Math.max(0, baseline.length - 1));
  const trailingRes = verifyTokenizeOutput(sourceText, trailingMissing, ruleOps);
  checks.push({
    mutation: 'trailing_missing',
    detected: trailingRes.status === 'FAIL',
    verifier_status: trailingRes.status,
    reason: trailingRes.first_mismatch?.reason || null,
  });

  const shifted = baseline.map((t) => [...t]);
  if (shifted.length > 0) {
    shifted[0][1] += 1;
    shifted[0][2] += 1;
  }
  const shiftedRes = verifyTokenizeOutput(sourceText, shifted, ruleOps);
  checks.push({
    mutation: 'same_count_shifted_span',
    detected: shiftedRes.status === 'FAIL',
    verifier_status: shiftedRes.status,
    reason: shiftedRes.first_mismatch?.reason || null,
  });

  const allDetected =
    baseline.length > 0 && checks.every((c) => c.detected === true);
  return {
    status: allDetected ? 'PASS' : 'FAIL',
    checks,
  };
}

async function dispatchTokenize(device, pipeline, sourceText) {
  const encoder = new TextEncoder();
  const rawBytes = encoder.encode(sourceText);
  const L = rawBytes.length;
  const paddedLen = Math.max(1, L);

  const srcU32 = new Uint32Array(paddedLen);
  for (let i = 0; i < L; i++) {
    srcU32[i] = rawBytes[i];
  }
  const opsU32 = new Uint32Array([
    43, 0, 0, 0, 45, 0, 0, 0, 42, 0, 0, 0, 47, 0, 0, 0,
  ]);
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
  const readbackSize = byteSize * 3;
  const readbackBuf = device.createBuffer({
    size: readbackSize,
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
  cmd.copyBufferToBuffer(kindBuf, 0, readbackBuf, byteSize, byteSize);
  cmd.copyBufferToBuffer(lenBuf, 0, readbackBuf, byteSize * 2, byteSize);
  device.queue.submit([cmd.finish()]);

  await readbackBuf.mapAsync(GPUMapMode.READ);
  const mappedCopy = new Uint32Array(readbackBuf.getMappedRange().slice(0));
  readbackBuf.unmap();
  const elapsedMs = performance.now() - t0;

  const scanArr = mappedCopy.subarray(0, paddedLen);
  const kindArr = mappedCopy.subarray(paddedLen, paddedLen * 2);
  const lenArr = mappedCopy.subarray(paddedLen * 2, paddedLen * 3);

  const tokens = [];
  let scanSum = 0;
  for (let i = 0; i < L; i++) {
    const own = scanArr[i];
    scanSum += own;
    if (own === 1) {
      tokens.push([kindArr[i], i, i + lenArr[i]]);
    }
  }

  srcBuf.destroy();
  opsBuf.destroy();
  scanABuf.destroy();
  kindBuf.destroy();
  lenBuf.destroy();
  gmetaBuf.destroy();
  readbackBuf.destroy();

  const correctness = verifyTokenizeOutput(sourceText, tokens, DEFAULT_RULE_OPS);
  const tokenFlat = new Uint32Array(tokens.length * 3);
  for (let k = 0; k < tokens.length; k++) {
    tokenFlat[k * 3] = tokens[k][0];
    tokenFlat[k * 3 + 1] = tokens[k][1];
    tokenFlat[k * 3 + 2] = tokens[k][2];
  }
  const tokensSha256 = await sha256Hex(
    new Uint8Array(tokenFlat.buffer, tokenFlat.byteOffset, tokenFlat.byteLength)
  );

  return {
    source_bytes: L,
    workgroups,
    scan_sum: scanSum,
    token_count: tokens.length,
    tokens_sha256: tokensSha256,
    readback_bytes: readbackSize,
    elapsed_ms: Number(elapsedMs.toFixed(3)),
    dispatch_ok: true,
    tokenize_correctness: correctness,
  };
}

async function acquireWebGpuDevice(requireHardware, label = 'fool-draft18-device') {
  if (typeof navigator === 'undefined' || !navigator.gpu) {
    return {
      ok: false,
      fallbackRetryAttempted: false,
      error: 'navigator.gpu is not exposed in this browser context',
    };
  }

  let fallbackRetryAttempted = false;
  let adapter = await navigator.gpu.requestAdapter(
    requireHardware ? { powerPreference: 'high-performance' } : undefined
  );
  if (!adapter && !requireHardware) {
    fallbackRetryAttempted = true;
    adapter = await navigator.gpu.requestAdapter({ forceFallbackAdapter: true });
  }
  if (!adapter) {
    return {
      ok: false,
      fallbackRetryAttempted,
      error: requireHardware
        ? 'navigator.gpu.requestAdapter({powerPreference:"high-performance"}) returned null (fallback retry forbidden in requireHardware mode)'
        : 'navigator.gpu.requestAdapter() returned null (both default and fallback)',
    };
  }

  const classification = classifyAdapter(adapter);
  let device;
  try {
    device = await adapter.requestDevice({ label });
  } catch (err) {
    return {
      ok: false,
      fallbackRetryAttempted,
      classification,
      error: `adapter.requestDevice() failed: ${String(err)}`,
    };
  }

  const actualLimits = {
    maxStorageBufferBindingSize: device.limits.maxStorageBufferBindingSize,
    maxBufferSize: device.limits.maxBufferSize,
    maxComputeWorkgroupStorageSize: device.limits.maxComputeWorkgroupStorageSize,
    maxComputeWorkgroupsPerDimension: device.limits.maxComputeWorkgroupsPerDimension,
    maxBindGroups: device.limits.maxBindGroups,
    maxStorageBuffersPerShaderStage: device.limits.maxStorageBuffersPerShaderStage,
  };

  return {
    ok: true,
    fallbackRetryAttempted,
    adapter,
    device,
    classification,
    actualLimits,
  };
}

async function executeWasmInvokes(wasmBytes, invokes) {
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
        expected: inv.expected,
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
    const rawVal = fn(...inv.args);
    const actual = rawVal >>> 0;
    const expected = inv.expected >>> 0;
    const ok = actual === expected;
    if (!ok) allOk = false;
    results.push({
      fn: inv.fn,
      args: inv.args,
      expected,
      actual,
      ok,
    });
  }
  return { exec_ok: allOk, results };
}

/**
 * Draft 18 PR 2: Full in-browser WebGPU compilation verification.
 * Designed to execute completely OFFLINE (with all network routes aborted and
 * Service Workers disabled) using only the preloaded `/wgsl_bundle.json`.
 */
export async function runOfflineFullCompileVerification(payload = {}) {
  const requireHardware = Boolean(payload.requireHardware);
  const bundle =
    payload.bundle ||
    (typeof window !== 'undefined' ? window.__WGSL_BUNDLE__ : null);

  const report = {
    schemaVersion: 'fool-draft18-offline-full-compile/1',
    available: false,
    require_hardware: requireHardware,
    fallback_retry_attempted: false,
    adapter_classification: null,
    dispatched_device_evidence: null,
    actual_limits: null,
    bundle_info: bundle
      ? {
          schemaVersion: bundle.schemaVersion,
          shader_count: bundle.shader_count,
          packed_shader_count: bundle.packed_shader_count,
          packed_shaders: bundle.packed_shaders,
        }
      : null,
    gpu_host_responsibilities: GPU_HOST_RESPONSIBILITIES,
    shader_validation: null,
    dynamic_cases: [],
    input_mutation: null,
    determinism: null,
    gpu_corruption_negative: null,
    gpu_ir_corruption_negative: null,
    ladder_cases: [],
    cold_warm_metrics: null,
    compiler_203_g0: null,
    gpu_optimization_benchmark: null,
    inpage_g0_abi: null,
    inpage_g0_differential: null,
    inpage_g0_fixed_point: null,
    device_lost: null,
    uncaptured_errors: [],
    error: null,
  };

  if (!bundle || !bundle.shaders) {
    report.error = 'Preloaded /wgsl_bundle.json is missing';
    return report;
  }

  const acq = await acquireWebGpuDevice(
    requireHardware,
    'fool-draft18-full-compiler'
  );
  report.fallback_retry_attempted = acq.fallbackRetryAttempted;
  if (acq.classification) report.adapter_classification = acq.classification;
  if (!acq.ok) {
    report.error = acq.error;
    return report;
  }

  const { device, classification, actualLimits } = acq;
  report.available = true;
  report.actual_limits = actualLimits;

  let deviceLostObserved = null;
  if (device.lost && typeof device.lost.then === 'function') {
    device.lost.then((info) => {
      if (info && info.reason !== 'destroyed') {
        deviceLostObserved = {
          reason: info.reason || 'unknown',
          message: info.message || '',
        };
        report.device_lost = deviceLostObserved;
      }
    });
  }
  if (typeof device.addEventListener === 'function') {
    device.addEventListener('uncapturederror', (ev) => {
      const msg =
        ev && ev.error ? ev.error.message || String(ev.error) : String(ev);
      report.uncaptured_errors.push(msg);
    });
  }

  let totalDispatches = 0;
  let totalReadbacks = 0;
  const compiler = new BrowserWebGpuCompiler(device, bundle);

  const compileOne = async (tc, extraOpts = {}) => {
    const rawSrc = new TextEncoder().encode(tc.source);
    const inputSha = await sha256Hex(rawSrc);
    const res = await compiler.compile(tc.source, extraOpts);
    totalDispatches += res.counters.dispatches;
    totalReadbacks += res.counters.readbacks;

    if (tc.expect_rejected) {
      const rejectedOk =
        res.status === 'rejected' &&
        res.wasmBytes === null &&
        Array.isArray(res.diagnostics) &&
        res.diagnostics.length > 0;
      return {
        id: tc.id,
        category: tc.category || 'syntax_error',
        expect_rejected: true,
        input_bytes: rawSrc.length,
        input_sha256: inputSha,
        compile_status: res.status,
        diagnostics: res.diagnostics,
        wasm_bytes: 0,
        wasm_valid: false,
        timings_ms: res.timings_ms,
        counters: res.counters,
        status: rejectedOk ? 'PASS' : 'FAIL',
      };
    }

    if (res.status !== 'ok' || !res.wasmBytes) {
      return {
        id: tc.id,
        category: tc.category || 'compile',
        input_bytes: rawSrc.length,
        input_sha256: inputSha,
        compile_status: res.status,
        diagnostics: res.diagnostics,
        bad_ops: res.bad_ops || [],
        wasm_bytes: 0,
        wasm_valid: false,
        timings_ms: res.timings_ms,
        counters: res.counters,
        status: 'FAIL',
      };
    }

    const wasmBytes = res.wasmBytes;
    const wasmValid = WebAssembly.validate(wasmBytes);
    const wasmSha = await sha256Hex(wasmBytes);
    let exportNames = [];
    if (wasmValid) {
      const mod = new WebAssembly.Module(wasmBytes);
      exportNames = WebAssembly.Module.exports(mod).map((e) => e.name);
    }

    const invokes = tc.invokes || (tc.invoke ? [tc.invoke] : []);
    const execInfo = wasmValid
      ? await executeWasmInvokes(wasmBytes, invokes)
      : { exec_ok: false, results: [] };

    const ok = wasmValid && execInfo.exec_ok;
    return {
      id: tc.id,
      category: tc.category || 'compile',
      compile_status: res.status,
      function_count: res.function_count,
      token_count: res.token_count,
      instruction_count: res.instruction_count,
      front_steps: res.front_steps,
      input_bytes: rawSrc.length,
      input_sha256: inputSha,
      wasm_bytes: wasmBytes.length,
      wasm_sha256: wasmSha,
      wasm_valid: wasmValid,
      export_count: exportNames.length,
      exports_sample: exportNames.slice(0, 10),
      exec_ok: execInfo.exec_ok,
      exec_results: execInfo.results,
      timings_ms: res.timings_ms,
      counters: res.counters,
      status: ok ? 'PASS' : 'FAIL',
      _wasmBytes: wasmBytes,
    };
  };

  try {
    // 1. Validate all core shaders (Phase 1 + 2 + 3)
    report.shader_validation = await compiler.validateAllCoreShaders();

    // 2. Dynamic unseen cases (constants, branches, loops, calls, arrays, syntax error)
    for (const tc of payload.dynamicCases || []) {
      const entry = await compileOne(tc);
      delete entry._wasmBytes;
      report.dynamic_cases.push(entry);
    }

    // 3. Offline WebGPU input-edit mutation test
    if (payload.mutationPair) {
      const base = await compileOne(payload.mutationPair.base);
      const mutated = await compileOne(payload.mutationPair.mutated);
      delete base._wasmBytes;
      delete mutated._wasmBytes;
      const wasmChanged =
        Boolean(base.wasm_sha256) &&
        Boolean(mutated.wasm_sha256) &&
        base.wasm_sha256 !== mutated.wasm_sha256;
      const baseVal = base.exec_results?.[0]?.actual;
      const mutVal = mutated.exec_results?.[0]?.actual;
      const resultChanged =
        baseVal !== undefined && mutVal !== undefined && baseVal !== mutVal;
      const ok =
        base.status === 'PASS' &&
        mutated.status === 'PASS' &&
        wasmChanged &&
        resultChanged;
      report.input_mutation = {
        mode: 'browser_full_compile',
        status: ok ? 'PASS' : 'FAIL',
        base,
        mutated,
        wasm_changed: wasmChanged,
        result_changed: resultChanged,
      };
    }

    // 4. 2x identical input byte-for-byte determinism check
    if (payload.determinismCase) {
      const r1 = await compileOne(payload.determinismCase);
      const r2 = await compileOne(payload.determinismCase);
      delete r1._wasmBytes;
      delete r2._wasmBytes;
      const byteIdentical =
        r1.status === 'PASS' &&
        r2.status === 'PASS' &&
        r1.wasm_bytes === r2.wasm_bytes &&
        r1.wasm_sha256 === r2.wasm_sha256;
      report.determinism = {
        status: byteIdentical ? 'PASS' : 'FAIL',
        byte_identical: byteIdentical,
        wasm_bytes: r1.wasm_bytes,
        run1_sha256: r1.wasm_sha256,
        run2_sha256: r2.wasm_sha256,
      };
    }

    // 5. GPU-output-corruption negative test (mutates GPU moduleBuf[0] -> 0xFF before readback)
    if (payload.corruptionCase) {
      const corrupt = await compileOne(payload.corruptionCase, {
        corruptGpuOutput: true,
      });
      delete corrupt._wasmBytes;
      const detected = corrupt.wasm_valid === false && corrupt.status === 'FAIL';
      report.gpu_corruption_negative = {
        status: detected ? 'PASS' : 'FAIL',
        detected,
        wasm_valid_on_corrupted: corrupt.wasm_valid,
        wasm_bytes: corrupt.wasm_bytes,
        wasm_sha256: corrupt.wasm_sha256,
      };
    }

    // 5b. GPU-emitted IR corruption negative test (mutates GPU planBuf[0] -> 0xfe before Phase 3)
    const irCorruptCase = payload.irCorruptionCase || payload.corruptionCase;
    if (irCorruptCase) {
      const corruptIr = await compileOne(irCorruptCase, {
        corruptGpuIr: true,
      });
      delete corruptIr._wasmBytes;
      const detected =
        corruptIr.compile_status === 'unsupported' &&
        corruptIr.wasm_bytes === 0 &&
        corruptIr.wasm_valid === false &&
        corruptIr.status === 'FAIL' &&
        Array.isArray(corruptIr.bad_ops) &&
        corruptIr.bad_ops.length > 0;
      report.gpu_ir_corruption_negative = {
        status: detected ? 'PASS' : 'FAIL',
        detected,
        compile_status: corruptIr.compile_status,
        bad_ops_count: Array.isArray(corruptIr.bad_ops) ? corruptIr.bad_ops.length : 0,
        first_bad_op:
          Array.isArray(corruptIr.bad_ops) && corruptIr.bad_ops.length > 0
            ? corruptIr.bad_ops[0]
            : null,
      };
    }

    // 6. Scaling ladder: 1 -> 8 -> 16 -> 67 -> 72 -> 116 -> 203 (unmodified)
    let rawG0Bytes = null;
    let compilerSourceForInpage = null;
    for (const rung of payload.ladderCases || []) {
      const entry = await compileOne(rung);
      const rawWasm = entry._wasmBytes;
      delete entry._wasmBytes;
      entry.rung = rung.rung;
      report.ladder_cases.push(entry);

      if (rung.rung === 203 && entry.status === 'PASS' && rawWasm) {
        rawG0Bytes = rawWasm;
        compilerSourceForInpage = rung.source;
        report.compiler_203_g0 = {
          input_bytes: entry.input_bytes,
          input_sha256: entry.input_sha256,
          function_count: entry.function_count,
          wasm_bytes: entry.wasm_bytes,
          wasm_sha256: entry.wasm_sha256,
          wasm_valid: entry.wasm_valid,
          export_count: entry.export_count,
          timings_ms: entry.timings_ms,
          counters: entry.counters,
          wasm_base64: uint8ArrayToBase64(rawWasm),
        };
      }
      if (entry.status !== 'PASS') {
        break;
      }
    }

    // 7. Cold vs Warm benchmark on rung 1 (fresh compiler instance)
    const benchRung = (payload.ladderCases || [])[0];
    if (benchRung) {
      const coldCompiler = new BrowserWebGpuCompiler(device, bundle);
      try {
        const coldRes = await coldCompiler.compile(benchRung.source);
        totalDispatches += coldRes.counters.dispatches;
        totalReadbacks += coldRes.counters.readbacks;
        const warmSamples = [];
        let warmPipelineCreations = 0;
        let warmDispatches = 0;
        let warmReadbacks = 0;
        let warmReadbackBytes = 0;
        let warmUploadBytes = 0;
        let warmQueueSubmits = 0;
        for (let i = 0; i < 3; i++) {
          const w = await coldCompiler.compile(benchRung.source);
          warmSamples.push(w.timings_ms.total);
          warmPipelineCreations += w.counters.pipeline_creations;
          warmDispatches = w.counters.dispatches;
          warmReadbacks = w.counters.readbacks;
          warmReadbackBytes = w.counters.readback_bytes;
          warmUploadBytes = w.counters.upload_bytes;
          warmQueueSubmits = w.counters.queue_submits;
          totalDispatches += w.counters.dispatches;
          totalReadbacks += w.counters.readbacks;
        }
        report.cold_warm_metrics = {
          case_id: benchRung.id,
          source_bytes: new TextEncoder().encode(benchRung.source).length,
          cold_ms: coldRes.timings_ms.total,
          cold_pipeline_creations: coldRes.counters.pipeline_creations,
          cold_dispatches: coldRes.counters.dispatches,
          cold_readbacks: coldRes.counters.readbacks,
          cold_readback_bytes: coldRes.counters.readback_bytes,
          cold_upload_bytes: coldRes.counters.upload_bytes,
          cold_queue_submits: coldRes.counters.queue_submits,
          warm_samples_ms: warmSamples,
          warm_median_ms: Number(median(warmSamples).toFixed(3)),
          warm_pipeline_creations: warmPipelineCreations,
          warm_dispatches: warmDispatches,
          warm_readbacks: warmReadbacks,
          warm_readback_bytes: warmReadbackBytes,
          warm_upload_bytes: warmUploadBytes,
          warm_queue_submits: warmQueueSubmits,
        };
      } finally {
        coldCompiler.destroy();
      }
    }

    // 8. Draft 19 same-machine before/after GPU optimization benchmark
    // Compares unbatched pir_front (batchFrontSteps=1) vs batched pir_front ('auto')
    // on identical inputs and warm pipelines, asserting byte-for-byte SHA-256 identity.
    const optTargets = (payload.ladderCases || []).filter(
      (r) => r.rung === 16 || r.rung === 67
    );
    if (optTargets.length > 0) {
      const optCases = [];
      let allOptOk = true;
      for (const target of optTargets) {
        const baseRes = await compiler.compile(target.source, {
          batchFrontSteps: 1,
        });
        totalDispatches += baseRes.counters.dispatches;
        totalReadbacks += baseRes.counters.readbacks;
        const optRes = await compiler.compile(target.source, {
          batchFrontSteps: 'auto',
        });
        totalDispatches += optRes.counters.dispatches;
        totalReadbacks += optRes.counters.readbacks;

        const baseSha =
          baseRes.status === 'ok' && baseRes.wasmBytes
            ? await sha256Hex(baseRes.wasmBytes)
            : null;
        const optSha =
          optRes.status === 'ok' && optRes.wasmBytes
            ? await sha256Hex(optRes.wasmBytes)
            : null;
        const byteIdentical = Boolean(
          baseSha &&
            optSha &&
            baseSha === optSha &&
            baseRes.wasm_bytes === optRes.wasm_bytes
        );
        const readbacksReduced =
          optRes.counters.readbacks < baseRes.counters.readbacks;
        const submitsReduced =
          optRes.counters.queue_submits < baseRes.counters.queue_submits;
        const ok = byteIdentical && readbacksReduced && submitsReduced;
        if (!ok) allOptOk = false;

        optCases.push({
          id: target.id,
          rung: target.rung,
          source_bytes: new TextEncoder().encode(target.source).length,
          byte_identical: byteIdentical,
          wasm_bytes: optRes.wasm_bytes || 0,
          baseline_sha256: baseSha,
          optimized_sha256: optSha,
          baseline: {
            batch_front_steps: baseRes.batch_front_steps,
            timings_ms: baseRes.timings_ms,
            counters: baseRes.counters,
          },
          optimized: {
            batch_front_steps: optRes.batch_front_steps,
            timings_ms: optRes.timings_ms,
            counters: optRes.counters,
          },
          speedup_total:
            optRes.timings_ms.total > 0
              ? Number((baseRes.timings_ms.total / optRes.timings_ms.total).toFixed(3))
              : null,
          speedup_phase2:
            optRes.timings_ms.phase2 > 0
              ? Number((baseRes.timings_ms.phase2 / optRes.timings_ms.phase2).toFixed(3))
              : null,
          readback_reduction_ratio:
            optRes.counters.readbacks > 0
              ? Number((baseRes.counters.readbacks / optRes.counters.readbacks).toFixed(2))
              : null,
          queue_submit_reduction_ratio:
            optRes.counters.queue_submits > 0
              ? Number((baseRes.counters.queue_submits / optRes.counters.queue_submits).toFixed(2))
              : null,
          status: ok ? 'PASS' : 'FAIL',
        });
      }
      report.gpu_optimization_benchmark = {
        optimization: 'batched_pir_front_command_encoding',
        wgsl_modified: false,
        adapter_mode: classification.mode,
        status: allOptOk ? 'PASS' : 'FAIL',
        cases: optCases,
      };
    }

    // 9. Draft 19 in-page WebAssembly.instantiate execution of browser-generated G0
    if (rawG0Bytes) {
      const sampleSrc =
        payload.inpageSampleSource ||
        'fn id_sample(x: u32) -> u32 {\n  return x + 1\n}\n';
      report.inpage_g0_abi = await runInPageAbiChecks(rawG0Bytes, sampleSrc);
      if (Array.isArray(payload.inpageDiffCases) && payload.inpageDiffCases.length > 0) {
        report.inpage_g0_differential = await runInPageDifferentialSuite(
          rawG0Bytes,
          payload.inpageDiffCases
        );
      }
      if (compilerSourceForInpage) {
        report.inpage_g0_fixed_point = await runInPageFixedPointChain(
          rawG0Bytes,
          compilerSourceForInpage
        );
      }
    }

    if (device.queue && typeof device.queue.onSubmittedWorkDone === 'function') {
      await device.queue.onSubmittedWorkDone();
    }
    await Promise.resolve();

    report.dispatched_device_evidence = {
      device_label: device.label || 'fool-draft18-full-compiler',
      adapter_classification: classification,
      actual_limits: actualLimits,
      dispatches_executed: totalDispatches,
      readbacks_executed: totalReadbacks,
      device_lost: deviceLostObserved,
      uncaptured_error_count: report.uncaptured_errors.length,
    };
  } catch (err) {
    report.error = `${err && err.name ? err.name : 'Error'}: ${err && err.message ? err.message : String(err)}`;
  } finally {
    if (!report.dispatched_device_evidence) {
      report.dispatched_device_evidence = {
        device_label: device.label || 'fool-draft18-full-compiler',
        adapter_classification: classification,
        actual_limits: actualLimits,
        dispatches_executed: totalDispatches,
        readbacks_executed: totalReadbacks,
        device_lost: deviceLostObserved,
        uncaptured_error_count: report.uncaptured_errors.length,
      };
    }
    compiler.destroy();
    device.destroy();
  }

  return report;
}

export async function runWebGpuStage(wgslPayload, casesPayload, options = {}) {
  const requireHardware = Boolean(options.requireHardware);
  const result = {
    available: false,
    require_hardware: requireHardware,
    fallback_retry_attempted: false,
    secure_context:
      typeof window !== 'undefined' ? Boolean(window.isSecureContext) : false,
    adapter_classification: null,
    dispatched_device_evidence: null,
    requested_limits: {},
    actual_limits: null,
    shader_compilation: [],
    first_shader_error: null,
    pipeline_created: false,
    pipeline_creations: 0,
    dispatch_cases: [],
    tokenize_mutation_checks: null,
    last_success_input: null,
    cold_warm_metrics: null,
    device_lost: null,
    uncaptured_errors: [],
    error: null,
  };

  const acq = await acquireWebGpuDevice(requireHardware, 'fool-draft18-device');
  result.fallback_retry_attempted = acq.fallbackRetryAttempted;
  if (acq.classification) result.adapter_classification = acq.classification;
  if (!acq.ok) {
    result.error = acq.error;
    return result;
  }

  const { device, classification: cls, actualLimits } = acq;
  let deviceLostObserved = null;
  if (device.lost && typeof device.lost.then === 'function') {
    device.lost.then((info) => {
      if (info && info.reason !== 'destroyed') {
        deviceLostObserved = {
          reason: info.reason || 'unknown',
          message: info.message || '',
        };
        result.device_lost = deviceLostObserved;
      }
    });
  }
  if (typeof device.addEventListener === 'function') {
    device.addEventListener('uncapturederror', (ev) => {
      const msg =
        ev && ev.error ? ev.error.message || String(ev.error) : String(ev);
      result.uncaptured_errors.push(msg);
    });
  }

  result.available = true;
  result.actual_limits = actualLimits;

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
      errors: errors.map((e) => ({
        line: e.lineNum,
        col: e.linePos,
        message: e.message,
      })),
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
    device.destroy();
    return result;
  }

  const pipeline = await device.createComputePipelineAsync({
    label: 'fool-tokenize-pipeline',
    layout: 'auto',
    compute: { module: modules.tokenize, entryPoint: 'main' },
  });
  result.pipeline_created = true;
  result.pipeline_creations = 1;

  let totalDispatches = 0;
  let totalReadbacks = 0;
  let totalReadbackBytes = 0;

  for (const tc of casesPayload.cases) {
    try {
      const run = await dispatchTokenize(device, pipeline, tc.source);
      totalDispatches += 1;
      totalReadbacks += 1;
      totalReadbackBytes += run.readback_bytes;
      const ok =
        run.dispatch_ok && run.tokenize_correctness.status === 'PASS';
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
        dispatch_ok: false,
        tokenize_correctness: { status: 'FAIL', reason: String(err) },
        status: 'FAIL',
        error: String(err),
      });
      break;
    }
  }

  const sampleSrc =
    casesPayload.cases && casesPayload.cases[0]
      ? casesPayload.cases[0].source
      : 'fn add(a: u32, b: u32) -> u32 { return a + b }';
  result.tokenize_mutation_checks = runTokenizeMutationChecks(
    sampleSrc,
    DEFAULT_RULE_OPS
  );

  const benchCase = casesPayload.cases[0];
  if (benchCase) {
    const coldPipeline = await device.createComputePipelineAsync({
      label: 'fool-tokenize-cold-bench',
      layout: 'auto',
      compute: { module: modules.tokenize, entryPoint: 'main' },
    });
    result.pipeline_creations += 1;
    const coldRun = await dispatchTokenize(
      device,
      coldPipeline,
      benchCase.source
    );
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

  if (device.queue && typeof device.queue.onSubmittedWorkDone === 'function') {
    await device.queue.onSubmittedWorkDone();
  }
  await Promise.resolve();

  result.dispatched_device_evidence = {
    device_label: device.label || 'fool-draft18-device',
    adapter_classification: cls,
    actual_limits: result.actual_limits,
    dispatches_executed: totalDispatches,
    readbacks_executed: totalReadbacks,
    device_lost: deviceLostObserved,
    uncaptured_error_count: result.uncaptured_errors.length,
  };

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
    return {
      id: tc.id,
      fn_count: tc.fn_count,
      mode: 'server_reference',
      compilation_host: 'server_reference',
      status: 'FAIL',
      error: errText,
    };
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
    mode: 'server_reference',
    compilation_host: data.mode || 'server_reference',
    compiler_backend: data.compiler_backend || null,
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
    mode: 'server_reference',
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

export async function runFullBrowserVerification(options = {}) {
  const urlParams =
    typeof window !== 'undefined' && window.location
      ? new URLSearchParams(window.location.search)
      : new URLSearchParams();
  const requireHardware = Boolean(
    options.requireHardware || urlParams.get('requireHardware') === '1'
  );

  const [wgslResp, casesResp] = await Promise.all([
    fetch('/api/wgsl'),
    fetch('/api/cases'),
  ]);
  const wgslPayload = await wgslResp.json();
  const casesPayload = await casesResp.json();

  const webgpu = await runWebGpuStage(wgslPayload, casesPayload, {
    requireHardware,
  });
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
    webgpu.dispatch_cases.every((d) => d.dispatch_ok === true);
  const allTokenizeCorrect =
    webgpu.dispatch_cases.length > 0 &&
    webgpu.dispatch_cases.every(
      (d) => d.tokenize_correctness && d.tokenize_correctness.status === 'PASS'
    );
  const mutationsOk =
    webgpu.tokenize_mutation_checks &&
    webgpu.tokenize_mutation_checks.status === 'PASS';
  const noDeviceErrors =
    !webgpu.device_lost &&
    (!webgpu.uncaptured_errors || webgpu.uncaptured_errors.length === 0);

  const tokenizeOk =
    webgpu.available &&
    allShadersOk &&
    webgpu.pipeline_created &&
    allDispatchesOk &&
    allTokenizeCorrect &&
    mutationsOk &&
    noDeviceErrors;

  const evidence = webgpu.dispatched_device_evidence;
  const evidenceMode =
    evidence && evidence.dispatches_executed > 0
      ? evidence.adapter_classification?.mode
      : webgpu.adapter_classification?.mode || 'unknown';

  const isHardware = webgpu.available && evidenceMode === 'physical_gpu';
  const isSoftware = webgpu.available && evidenceMode === 'software_webgpu';

  const serverRefCasesOk =
    compileCases.length > 0 && compileCases.every((c) => c.status === 'PASS');
  const serverRefOk = serverRefCasesOk && inputMutation.status === 'PASS';

  const report = {
    schemaVersion: 'fool-draft18-browser-harness/2',
    origin: typeof window !== 'undefined' ? window.location.origin : '',
    userAgent: typeof navigator !== 'undefined' ? navigator.userAgent : '',
    require_hardware: requireHardware,
    webgpu,
    compile_cases: compileCases,
    input_mutation: inputMutation,
    saved_replay: savedReplay,
    modes: {
      browser_tokenize: {
        status: !webgpu.available
          ? 'UNAVAILABLE'
          : tokenizeOk
            ? 'PASS'
            : 'FAIL',
        scope: 'wgsl_compile_and_tokenize_dispatch_and_correctness',
        dispatch_ok: allDispatchesOk,
        correctness_ok: allTokenizeCorrect,
        mutation_checks_ok: Boolean(mutationsOk),
        detail: !webgpu.available
          ? webgpu.error
          : `Compiled ${webgpu.shader_compilation.length} real WGSL shaders, dispatched tokenize on ${webgpu.dispatch_cases.length} cases (dispatch_ok=${allDispatchesOk}, correctness_ok=${allTokenizeCorrect})`,
      },
      browser_full_compile: {
        status: 'UNAVAILABLE',
        full_browser_compile_implemented: true,
        detail:
          'Run runOfflineFullCompileVerification() after blocking network routes to verify full offline browser WebGPU compilation',
      },
      physical_gpu: {
        status: isHardware ? (tokenizeOk ? 'PASS' : 'FAIL') : 'UNAVAILABLE',
        adapter_mode: evidenceMode,
        detail: isHardware
          ? `Hardware WebGPU device verified: ${JSON.stringify(evidence.adapter_classification.info)}`
          : `No verified hardware WebGPU device (observed adapter mode: ${evidenceMode})`,
      },
      software_webgpu: {
        status: isSoftware ? (tokenizeOk ? 'PASS' : 'FAIL') : 'UNAVAILABLE',
        adapter_mode: evidenceMode,
        detail: isSoftware
          ? `Software WebGPU device verified: ${JSON.stringify(evidence.adapter_classification.info)}`
          : `Software WebGPU adapter was not used (observed adapter mode: ${evidenceMode})`,
      },
      saved_replay: {
        status: savedReplay.status,
        detail:
          savedReplay.status === 'PASS'
            ? `Validated saved G0 artifact (${savedReplay.wasm_bytes} bytes); not counted as live browser compile`
            : savedReplay.reason || 'Saved G0 replay failed',
      },
      server_reference: {
        status: serverRefOk ? 'PASS' : 'FAIL',
        detail: serverRefOk
          ? `Verified ${compileCases.length} /api/compile server reference cases and input mutation`
          : 'Server reference (/api/compile) compilation or input mutation failed',
      },
    },
  };

  if (typeof window !== 'undefined') {
    window.__DRAFT17_REPORT__ = report;
    window.__DRAFT18_REPORT__ = report;
  }
  renderReport(report);
  return report;
}

function renderReport(report) {
  if (typeof document === 'undefined') return;
  const tbody = document.getElementById('modes-table-body');
  if (tbody && report.modes) {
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

if (typeof window !== 'undefined' && typeof fetch === 'function') {
  window.__WGSL_BUNDLE__ = null;
  window.__WGSL_BUNDLE_READY__ = fetch('/wgsl_bundle.json')
    .then((r) => (r.ok ? r.json() : null))
    .then((b) => {
      window.__WGSL_BUNDLE__ = b;
      return b;
    })
    .catch(() => null);
}

if (typeof document !== 'undefined') {
  const btnRunAll = document.getElementById('btn-run-all');
  const btnCompileGpu = document.getElementById('btn-compile-gpu');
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

  if (btnCompileGpu && sourceInput) {
    btnCompileGpu.addEventListener('click', async () => {
      try {
        const bundle = await window.__WGSL_BUNDLE_READY__;
        const acq = await acquireWebGpuDevice(false, 'fool-interactive-gpu');
        if (!acq.ok) {
          if (interactiveStatus) {
            interactiveStatus.textContent = `[browser_full_compile] UNAVAILABLE: ${acq.error}`;
          }
          return;
        }
        const compiler = new BrowserWebGpuCompiler(acq.device, bundle);
        try {
          const res = await compiler.compile(sourceInput.value);
          if (res.status !== 'ok' || !res.wasmBytes) {
            if (interactiveStatus) {
              interactiveStatus.textContent = `[browser_full_compile] status=${res.status}, diagnostics=${JSON.stringify(res.diagnostics)}`;
            }
            return;
          }
          const valid = WebAssembly.validate(res.wasmBytes);
          const sha = await sha256Hex(res.wasmBytes);
          if (interactiveStatus) {
            interactiveStatus.textContent = `[browser_full_compile] (${acq.classification.mode}) Wasm valid=${valid}, bytes=${res.wasmBytes.length}, sha256=${sha}, dispatches=${res.counters.dispatches}, total_ms=${res.timings_ms.total}`;
          }
        } finally {
          compiler.destroy();
          acq.device.destroy();
        }
      } catch (e) {
        if (interactiveStatus) interactiveStatus.textContent = `Error: ${e}`;
      }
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
        interactiveStatus.textContent = `[server_reference] Wasm valid=${res.wasm_valid}, bytes=${res.wasm_bytes}, sha256=${res.wasm_sha256}`;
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
}

if (typeof window !== 'undefined') {
  window.runFullBrowserVerification = runFullBrowserVerification;
  window.runOfflineFullCompileVerification = runOfflineFullCompileVerification;
  window.classifyAdapter = classifyAdapter;
  window.referenceTokenize = referenceTokenize;
  window.verifyTokenizeOutput = verifyTokenizeOutput;
  window.runTokenizeMutationChecks = runTokenizeMutationChecks;
}
