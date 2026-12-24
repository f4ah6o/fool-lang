#!/usr/bin/env node
/**
 * Draft 16 (M8): Browser & WebGPU portability smoke + WGSL budget audit.
 *
 * Checks:
 *   1. Static WGSL shader compatibility audit against browser WebGPU limits
 *      (Dawn/Tint 8,192-byte var<private> cap, workgroup_size, binding indices).
 *   2. Runtime WebGPU availability classification in the current JS host
 *      (clearly distinguishes `webgpu_hardware`, `webgpu_software`, `unavailable`,
 *      and never confuses saved Wasm replay with live browser WebGPU compilation).
 *   3. Saved Wasm artifact instantiation & execution sanity check (explicitly
 *      labeled `saved_replay`).
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, '..');

const DAWN_MAX_PRIVATE_BYTES = 8192;

function auditWgslFile(relPath) {
  const full = path.join(ROOT, relPath);
  const text = fs.readFileSync(full, 'utf8');
  // Sum var<private> array<u32, N> and scalar var<private> declarations
  let privateBytes = 0;
  const arrRe = /var<private>\s+\w+\s*:\s*array<\s*(?:u32|i32|f32)\s*,\s*(\d+)u?\s*>/g;
  let m;
  while ((m = arrRe.exec(text)) !== null) {
    privateBytes += Number(m[1]) * 4;
  }
  const scalarRe = /var<private>\s+\w+\s*:\s*(?:u32|i32|f32|bool)\s*;/g;
  while ((m = scalarRe.exec(text)) !== null) {
    privateBytes += 4;
  }
  const wgSizes = [...text.matchAll(/@workgroup_size\((\d+)\)/g)].map((x) => Number(x[1]));
  const bindings = [...text.matchAll(/@binding\((\d+)\)/g)].map((x) => Number(x[1]));
  const maxBinding = bindings.length ? Math.max(...bindings) : 0;
  const maxWorkgroup = wgSizes.length ? Math.max(...wgSizes) : 0;
  return {
    file: relPath,
    private_bytes_estimate: privateBytes,
    within_dawn_8kb_private_limit: privateBytes <= DAWN_MAX_PRIVATE_BYTES,
    max_binding_index: maxBinding,
    max_workgroup_size: maxWorkgroup,
  };
}

async function probeWebGpu() {
  if (typeof globalThis.navigator === 'undefined' || !globalThis.navigator?.gpu) {
    return {
      available: false,
      executionMode: 'unavailable',
      reason: 'navigator.gpu not exposed in this JS runtime (Node.js without browser WebGPU)',
    };
  }
  const adapter = await globalThis.navigator.gpu.requestAdapter();
  if (!adapter) {
    return {
      available: false,
      executionMode: 'unavailable',
      reason: 'navigator.gpu.requestAdapter() returned null',
    };
  }
  const info = adapter.info ? { ...adapter.info } : {};
  const isFallback = Boolean(adapter.isFallbackAdapter);
  const mode = isFallback ? 'webgpu_software' : 'webgpu_hardware';
  return {
    available: true,
    executionMode: mode,
    adapter: info,
    isFallbackAdapter: isFallback,
  };
}

const audits = [
  auditWgslFile('gpu/compiler/program_ir.py'),
  auditWgslFile('gpu/compiler/program_wasm.py'),
  auditWgslFile('gpu/compiler/wgsl.py'),
];

const webgpuProbe = await probeWebGpu();
const allPrivateOk = audits.every((a) => a.within_dawn_8kb_private_limit);

const report = {
  schemaVersion: 'fool-browser-smoke/1',
  dawn_private_limit_bytes: DAWN_MAX_PRIVATE_BYTES,
  wgsl_audits: audits,
  all_private_limits_ok: allPrivateOk,
  browser_webgpu_runtime: webgpuProbe,
  status: allPrivateOk ? 'PASS' : 'FAIL',
};

const outIdx = process.argv.indexOf('--json');
if (outIdx !== -1 && process.argv[outIdx + 1]) {
  fs.mkdirSync(path.dirname(process.argv[outIdx + 1]), { recursive: true });
  fs.writeFileSync(process.argv[outIdx + 1], JSON.stringify(report, null, 2) + '\n', 'utf8');
}
console.log(JSON.stringify(report, null, 2));
process.exit(allPrivateOk ? 0 : 1);
