// Pre-deploy smoke test for the fool-lang GitHub Pages showcase.
// Runs in Node.js (zero external deps) against the built assets/ and the exact
// browser ES modules (web/fool-wasm.js, web/samples.js, web/wasm-disasm.js) to
// catch broken presets, purity mismatches, missing DOM IDs, missing WGSL keys,
// or self-hosting regressions BEFORE committing/deploying to gh-pages.

import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import { FoolWasmCompiler, sha256Hex } from './fool-wasm.js';
import { inspectWasm } from './wasm-disasm.js';
import { ABI_PRESETS, GPU_PRESETS, UNMODIFIED_V1_FOOL } from './samples.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(__dirname, '..');
const ASSETS = path.join(ROOT, 'assets');

function readText(rel) {
  return fs.readFileSync(path.join(ROOT, rel), 'utf8');
}

function readBytes(rel) {
  return new Uint8Array(fs.readFileSync(path.join(ROOT, rel)));
}

let passed = 0;
async function check(name, fn) {
  const t0 = performance.now();
  await fn();
  const dt = (performance.now() - t0).toFixed(1);
  console.log(`  [PASS] ${name} (${dt} ms)`);
  passed += 1;
}

async function main() {
  console.log('=== fool-lang GitHub Pages Pre-Deploy Smoke Test ===');

  // 1. Required built assets exist
  await check('Built assets present & valid', async () => {
    for (const f of [
      'stage2.wasm',
      'compiler-source.fool',
      'v1.fool',
      'launcher.mjs',
      'gpu-shaders.json',
      'stage-manifest.json',
    ]) {
      const p = path.join(ASSETS, f);
      assert.ok(fs.existsSync(p), `Missing asset: assets/${f}`);
      assert.ok(fs.statSync(p).size > 0, `Empty asset: assets/${f}`);
    }
    const manifest = JSON.parse(readText('assets/stage-manifest.json'));
    assert.equal(manifest.self_hosted, true, 'stage-manifest.json must report self_hosted=true');
    assert.equal(manifest.overall_status, 'success', 'stage-manifest.json must report overall_status=success');
  });

  // 2. HTML / JS DOM ID & syntax integrity
  await check('index.html DOM IDs match every $("...") in web/app.js', async () => {
    const html = readText('index.html');
    const appJs = readText('web/app.js');
    assert.ok(!html.includes('class=\\"') && !html.includes('id=\\"'), 'Stray escaped quote in index.html');

    const htmlIds = new Set([...html.matchAll(/\bid="([^"]+)"/g)].map((m) => m[1]));
    const referencedIds = [...new Set([...appJs.matchAll(/\$\('([^']+)'\)/g)].map((m) => m[1]))];
    assert.ok(referencedIds.length > 0, 'Expected DOM ID references in web/app.js');
    const missing = referencedIds.filter((id) => !htmlIds.has(id));
    assert.deepEqual(missing, [], `web/app.js references missing HTML IDs: ${missing.join(', ')}`);
  });

  // 3. WGSL bundle completeness vs web/fool-gpu.js
  await check('assets/gpu-shaders.json contains every shader key referenced by web/fool-gpu.js', async () => {
    const bundle = JSON.parse(readText('assets/gpu-shaders.json'));
    assert.equal(bundle.has_program_ir, true, 'gpu-shaders.json missing has_program_ir=true');
    assert.equal(bundle.has_program_ir_v15, true, 'gpu-shaders.json missing has_program_ir_v15=true');
    const gpuJs = readText('web/fool-gpu.js');
    const shaderKeys = [...new Set([...gpuJs.matchAll(/\bshaders\.([a-z0-9_]+)\b/g)].map((m) => m[1]))];
    const missing = shaderKeys.filter((k) => typeof bundle.shaders?.[k] !== 'string' || bundle.shaders[k].length === 0);
    assert.deepEqual(missing, [], `gpu-shaders.json missing shaders referenced in fool-gpu.js: ${missing.join(', ')}`);
  });

  // 4. Load Stage2 Wasm via browser FoolWasmCompiler
  const stage2Bytes = readBytes('assets/stage2.wasm');
  const compiler = await FoolWasmCompiler.fromBytes(stage2Bytes);
  assert.equal(compiler.isAbiV2, true, 'stage2.wasm must expose ABI v2 (compile_v2)');

  // 5. Act 02: Every ABI_PRESETS item passes 4-pattern scratch stress, expected purity, WAT disasm, and sample calls
  for (const preset of ABI_PRESETS) {
    await check(`Act 02 ABI preset [${preset.id}] (expectedPure=${preset.expectedPure})`, async () => {
      assert.equal(typeof preset.expectedPure, 'boolean', `ABI preset ${preset.id} must declare expectedPure`);
      const stress = await compiler.runPurityStressTest(preset.source);
      assert.equal(stress.allOk, true, `ABI preset ${preset.id} failed to compile`);
      assert.equal(stress.bitIdentical, true, `ABI preset ${preset.id} not bit-identical across scratch modes`);
      assert.equal(stress.zeroCompilerGrowth, true, `ABI preset ${preset.id} triggered compiler memory.grow`);

      const run0 = stress.runs[0];
      assert.equal(
        run0.purity.pure,
        preset.expectedPure,
        `ABI preset ${preset.id} purity mismatch: got pure=${run0.purity.pure}, expected=${preset.expectedPure} (${JSON.stringify(run0.purity.functions.map((f) => `${f.name}:${f.reason}`))})`
      );

      // Verify WAT disassembler handles emitted Wasm cleanly
      const info = inspectWasm(run0.wasmBytes);
      assert.ok(info.wat.includes('(module'), `WAT output invalid for ${preset.id}`);

      // Instantiate & verify sampleCalls
      const { instance } = await WebAssembly.instantiate(run0.wasmBytes, {});
      for (const [fnName, args, expected] of preset.sampleCalls ?? []) {
        assert.equal(typeof instance.exports[fnName], 'function', `Missing export ${fnName} in ${preset.id}`);
        const got = instance.exports[fnName](...args) >>> 0;
        assert.equal(got, expected >>> 0, `${preset.id}:${fnName}(${args.join(', ')}) returned ${got}, expected ${expected}`);
      }
    });
  }

  // 6. Act 01: Validate GPU_PRESETS ASCII-only, v1.fool parity, and Stage2 execution for positive presets
  await check('Act 01 GPU_PRESETS ASCII-only & v1.fool exact parity', async () => {
    const v1Asset = readText('assets/v1.fool').trim();
    assert.equal(UNMODIFIED_V1_FOOL.trim(), v1Asset, 'UNMODIFIED_V1_FOOL in samples.js drifted from assets/v1.fool');
    for (const preset of GPU_PRESETS) {
      const bytes = new TextEncoder().encode(preset.source);
      for (let i = 0; i < bytes.length; i += 1) {
        assert.ok(bytes[i] < 128, `GPU preset ${preset.id} contains non-ASCII byte 0x${bytes[i].toString(16)} at ${i}`);
      }
    }
  });

  for (const preset of GPU_PRESETS.filter((p) => !p.id.startsWith('err_'))) {
    await check(`Act 01 positive GPU preset [${preset.id}] compiles & runs defaultArgs without trap`, async () => {
      const res = await compiler.compile(preset.source, { scratchMode: '0xa5' });
      assert.equal(res.ok, true, `GPU preset ${preset.id} failed Stage2 compile: ${res.error}`);
      const { instance } = await WebAssembly.instantiate(res.wasmBytes, {});
      for (const [fnName, args] of Object.entries(preset.defaultArgsByFn ?? {})) {
        assert.equal(typeof instance.exports[fnName], 'function', `Missing export ${fnName} in ${preset.id}`);
        const out = instance.exports[fnName](...args) >>> 0;
        assert.ok(Number.isInteger(out), `${preset.id}:${fnName} did not return integer`);
      }
    });
  }

  // 7. Act 03: In-browser Stage2(S) === Stage3 fixed point path via web/fool-wasm.js
  await check('Act 03 Stage2(S) === Stage3 raw-byte fixed point via web/fool-wasm.js', async () => {
    const sourceS = readText('assets/compiler-source.fool');
    const res = await compiler.compile(sourceS, { scratchMode: '0xa5' });
    assert.equal(res.ok, true, `Stage2(S) failed: ${res.error}`);
    assert.equal(res.compilerGrewPages, 0, `Stage2(S) grew memory by ${res.compilerGrewPages} pages`);
    assert.equal(res.wasmBytes.length, stage2Bytes.length, 'Stage3 byte length differs from Stage2');
    const s2Hash = await sha256Hex(stage2Bytes);
    assert.equal(res.sha256, s2Hash, `Stage3 SHA-256 (${res.sha256}) !== Stage2 SHA-256 (${s2Hash})`);
  });

  console.log(`\nALL ${passed} PRE-DEPLOY SMOKE CHECKS PASSED.`);
}

main().catch((err) => {
  console.error('\nSMOKE TEST FAILED:', err);
  process.exit(1);
});
