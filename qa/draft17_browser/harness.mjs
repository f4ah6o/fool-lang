/**
 * Draft 17/18 Browser WebGPU Verification Harness.
 *
 * Responsibilities:
 * - Exercises real browser WebGPU APIs (`navigator.gpu`, `requestAdapter`,
 *   `requestDevice`, `createShaderModule` + `getCompilationInfo()`,
 *   `createComputePipelineAsync`, `dispatchWorkgroups`, `mapAsync` readback)
 *   using the repository's real WGSL shaders served from `/api/wgsl`.
 * - Separates adapter classification into `physical_gpu`, `software_webgpu`,
 *   and `unknown` (insufficient/empty info or contradictory signals are
 *   `unknown`, never software and never physical_gpu; absent fallback flag is
 *   never treated as proof of `false`).
 * - When `requireHardware` is true, forbids `forceFallbackAdapter: true` retry
 *   and judges hardware status solely from the actually dispatched GPUDevice.
 * - Separates tokenize dispatch success (`dispatch_ok`) from tokenize
 *   correctness (`tokenize_correctness`: kind, span, and boundary comparison
 *   against an independent reference model, plus 3 negative mutation checks).
 * - Explicitly labels `/api/compile` and its input-mutation test as
 *   `server_reference`, and `/api/saved-g0` as `saved_replay`.
 */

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
 *
 * Rules (Draft 18 PR 1):
 * - Empty or insufficient info is `unknown` (NEVER coerced to `software_webgpu`
 *   and NEVER promoted to `physical_gpu`).
 * - A missing `isFallbackAdapter` flag is recorded as `null` (`fallback_flag_present: false`)
 *   and NEVER treated as proof that `isFallbackAdapter === false`.
 * - Contradictory signals (e.g., known hardware vendor/device paired with a
 *   software renderer keyword or `isFallbackAdapter === true`, or a software
 *   renderer keyword paired with `isFallbackAdapter === false`) are classified
 *   as `unknown` (`contradictory: true`).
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
 * Returns an array of `[kind, start, end]` tuples over UTF-8 byte offsets.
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

/**
 * Compare GPU-emitted `[kind, start, end]` tokens against the independent
 * reference tokenizer (kind, span, count, and boundary conditions).
 */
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

/**
 * Negative self-checks proving the tokenizer verifier detects:
 * 1. all-zero output
 * 2. trailing-missing token
 * 3. same-count shifted-span mutation
 */
export function runTokenizeMutationChecks(
  sourceText,
  ruleOps = DEFAULT_RULE_OPS
) {
  const baseline = referenceTokenize(sourceText, ruleOps);
  const checks = [];

  // 1. All-zero mutation
  const allZeroRes = verifyTokenizeOutput(sourceText, [], ruleOps);
  checks.push({
    mutation: 'all_zero',
    detected: allZeroRes.status === 'FAIL',
    verifier_status: allZeroRes.status,
    reason: allZeroRes.first_mismatch?.reason || null,
  });

  // 2. Trailing-missing mutation
  const trailingMissing = baseline.slice(0, Math.max(0, baseline.length - 1));
  const trailingRes = verifyTokenizeOutput(sourceText, trailingMissing, ruleOps);
  checks.push({
    mutation: 'trailing_missing',
    detected: trailingRes.status === 'FAIL',
    verifier_status: trailingRes.status,
    reason: trailingRes.first_mismatch?.reason || null,
  });

  // 3. Same-count shifted-span mutation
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

/**
 * Dispatch the real `tokenize_shader()` from `gpu/compiler/wgsl.py` on the
 * given ASCII source string and read back `scan_a`, `byte_kind`, and `byte_len`.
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
  // Packed readback buffer: [scan_a | byte_kind | byte_len]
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

  if (typeof navigator === 'undefined' || !navigator.gpu) {
    result.error = 'navigator.gpu is not exposed in this browser context';
    return result;
  }

  let adapter = await navigator.gpu.requestAdapter(
    requireHardware ? { powerPreference: 'high-performance' } : undefined
  );
  if (!adapter && !requireHardware) {
    result.fallback_retry_attempted = true;
    adapter = await navigator.gpu.requestAdapter({ forceFallbackAdapter: true });
  }
  if (!adapter) {
    result.error = requireHardware
      ? 'navigator.gpu.requestAdapter({powerPreference:"high-performance"}) returned null (fallback retry forbidden in requireHardware mode)'
      : 'navigator.gpu.requestAdapter() returned null (both default and fallback)';
    return result;
  }

  const cls = classifyAdapter(adapter);
  result.adapter_classification = cls;

  let device;
  try {
    device = await adapter.requestDevice({ label: 'fool-draft18-device' });
  } catch (err) {
    result.error = `adapter.requestDevice() failed: ${String(err)}`;
    return result;
  }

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
      const msg = ev && ev.error ? ev.error.message || String(ev.error) : String(ev);
      result.uncaptured_errors.push(msg);
    });
  }

  result.available = true;
  result.actual_limits = {
    maxStorageBufferBindingSize: device.limits.maxStorageBufferBindingSize,
    maxBufferSize: device.limits.maxBufferSize,
    maxComputeWorkgroupStorageSize: device.limits.maxComputeWorkgroupStorageSize,
    maxComputeWorkgroupsPerDimension:
      device.limits.maxComputeWorkgroupsPerDimension,
    maxBindGroups: device.limits.maxBindGroups,
    maxStorageBuffersPerShaderStage:
      device.limits.maxStorageBuffersPerShaderStage,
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

  // 4. Tokenize verifier negative mutation self-checks
  const sampleSrc =
    casesPayload.cases && casesPayload.cases[0]
      ? casesPayload.cases[0].source
      : 'fn add(a: u32, b: u32) -> u32 { return a + b }';
  result.tokenize_mutation_checks = runTokenizeMutationChecks(
    sampleSrc,
    DEFAULT_RULE_OPS
  );

  // 5. Cold vs Warm measurement on the smallest case (1 cold + 5 warm)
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

  // Settle submitted GPU work and microtasks before snapshotting device health.
  if (device.queue && typeof device.queue.onSubmittedWorkDone === 'function') {
    await device.queue.onSubmittedWorkDone();
  }
  await Promise.resolve();

  // Record evidence strictly from the device that actually executed dispatches.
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
    schemaVersion: 'fool-draft18-browser-harness/1',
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
        full_browser_compile_implemented: false,
        detail:
          'In-browser full WebGPU Wasm compilation is not yet implemented in PR 1 (scheduled for PR 2)',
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

if (typeof document !== 'undefined') {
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
  window.classifyAdapter = classifyAdapter;
  window.referenceTokenize = referenceTokenize;
  window.verifyTokenizeOutput = verifyTokenizeOutput;
  window.runTokenizeMutationChecks = runTokenizeMutationChecks;
}
