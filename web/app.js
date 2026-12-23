import {
  compileSource,
  loadCompilerModule,
  parseFunctionSignatures,
  runCompiledWasm,
  sha256Hex,
} from './fool-wasm.js';
import { formatHexDump, inspectWasm } from './wasm-disasm.js';
import { BrowserGpuCompiler } from './fool-gpu.js';
import { GPU_SAMPLES, PLAYGROUND_SAMPLES, SELF_HOST_CONFORMANCE } from './samples.js';

const state = {
  stage2Bytes: null,
  stage2Sha: null,
  stage2Module: null,
  compilerSourceText: null,
  compilerSourceSha: null,
  manifest: null,
  gpuCompiler: null,
  lastCompiledWasm: null,
  lastCompiledInfo: null,
  lastSignatures: new Map(),
};

const $ = (id) => document.getElementById(id);

function setPill(el, text, cls) {
  el.textContent = text;
  el.className = `pill ${cls}`;
}

function formatBytes(n) {
  if (n == null) return '—';
  return `${n.toLocaleString()} bytes`;
}

// ============================================================================
// Tabs
// ============================================================================

function initTabs() {
  document.querySelectorAll('.tab').forEach((btn) => {
    btn.addEventListener('click', () => {
      const target = btn.dataset.tab;
      document.querySelectorAll('.tab').forEach((b) => {
        b.classList.toggle('active', b === btn);
        b.setAttribute('aria-selected', String(b === btn));
      });
      document.querySelectorAll('.panel').forEach((p) => {
        p.classList.toggle('active', p.id === `panel-${target}`);
      });
    });
  });

  document.querySelectorAll('[data-subtab]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const target = btn.dataset.subtab;
      document.querySelectorAll('[data-subtab]').forEach((b) => b.classList.toggle('active', b === btn));
      ['wat', 'sections', 'abi'].forEach((k) => {
        $(`pg-inspect-${k}`).classList.toggle('hidden', k !== target);
      });
    });
  });

  document.querySelectorAll('[data-gpu-tab]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const target = btn.dataset.gpuTab;
      document.querySelectorAll('[data-gpu-tab]').forEach((b) => b.classList.toggle('active', b === btn));
      ['wat', 'ir', 'hex'].forEach((k) => {
        $(`gpu-view-${k}`).classList.toggle('hidden', k !== target);
      });
    });
  });
}

// ============================================================================
// Tab 1: Playground
// ============================================================================

function initPlayground() {
  const sampleSel = $('pg-sample');
  for (const s of PLAYGROUND_SAMPLES) {
    const opt = document.createElement('option');
    opt.value = s.id;
    opt.textContent = s.label;
    sampleSel.appendChild(opt);
  }

  const loadSample = (id) => {
    const s = PLAYGROUND_SAMPLES.find((x) => x.id === id) || PLAYGROUND_SAMPLES[0];
    $('pg-editor').value = s.source;
    compilePlayground({ preferredFn: s.defaultFn, defaultArgs: s.defaultArgs });
  };

  sampleSel.addEventListener('change', () => loadSample(sampleSel.value));

  let debounceTimer = null;
  $('pg-editor').addEventListener('input', () => {
    if (!$('pg-auto').checked) return;
    clearTimeout(debounceTimer);
    debounceTimer = setTimeout(() => compilePlayground(), 220);
  });

  $('pg-editor').addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
      e.preventDefault();
      compilePlayground({ autoRun: true });
    }
  });

  $('pg-compile-btn').addEventListener('click', () => compilePlayground({ autoRun: true }));
  $('pg-fn-select').addEventListener('change', () => renderArgInputs());
  $('pg-run-btn').addEventListener('click', () => runPlaygroundFunction());

  $('pg-download-btn').addEventListener('click', () => {
    if (!state.lastCompiledWasm) return;
    const blob = new Blob([state.lastCompiledWasm], { type: 'application/wasm' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'fool-output.wasm';
    a.click();
    URL.revokeObjectURL(url);
  });

  $('pg-editor').value = PLAYGROUND_SAMPLES[0].source;
}

async function compilePlayground({ preferredFn = null, defaultArgs = null, autoRun = true } = {}) {
  if (!state.stage2Module) return;
  const source = $('pg-editor').value;
  const errBox = $('pg-error-box');
  errBox.classList.add('hidden');

  let res;
  try {
    res = compileSource(state.stage2Module, source);
  } catch (err) {
    errBox.textContent = `Host error: ${err.message}`;
    errBox.classList.remove('hidden');
    return;
  }

  $('pg-inspect-abi').textContent = JSON.stringify(
    {
      status: res.status,
      ok: res.ok,
      input_bytes: res.inputBytes,
      workspace_ptr: res.workspacePtr,
      workspace_required: res.workspaceRequired,
      capacity: res.capacity,
      output_bytes: res.outputBytes ?? 0,
      error: res.error,
      error_name: res.errorName,
      position: res.position,
      elapsed_ms: Number(res.elapsedMs.toFixed(3)),
      memory_pages: res.memoryPages ?? null,
    },
    null,
    2,
  );

  if (!res.ok) {
    state.lastCompiledWasm = null;
    state.lastCompiledInfo = null;
    $('pg-download-btn').disabled = true;
    $('pg-run-btn').disabled = true;
    $('pg-compile-meta').textContent = `失敗 (${res.elapsedMs.toFixed(2)} ms)`;
    $('pg-wasm-hash').textContent = '—';
    $('pg-inspect-wat').textContent = '// コンパイルエラーのため Wasm は生成されませんでした';
    $('pg-inspect-sections').textContent = '';

    const caret = res.column ? `${' '.repeat(Math.max(0, res.column - 1))}^` : '';
    errBox.textContent = [
      `ABI status=${res.status} / error=${res.error} (${res.errorDescription || res.errorName})`,
      res.line ? `位置: line ${res.line}, col ${res.column} (byte ${res.position})` : res.message,
      res.snippet != null ? `\n  ${res.snippet}\n  ${caret}` : '',
    ].join('\n');
    errBox.classList.remove('hidden');
    const outBox = $('pg-run-output');
    outBox.className = 'output-box err';
    outBox.textContent = res.message;
    return;
  }

  state.lastCompiledWasm = res.binary;
  state.lastSignatures = parseFunctionSignatures(source);
  const info = inspectWasm(res.binary);
  state.lastCompiledInfo = info;

  const hash = await sha256Hex(res.binary);
  $('pg-compile-meta').textContent = `OK: ${res.outputBytes} bytes (${res.elapsedMs.toFixed(2)} ms)`;
  $('pg-wasm-hash').textContent = `sha256: ${hash.slice(0, 16)}…`;
  $('pg-download-btn').disabled = false;

  $('pg-inspect-wat').textContent = info.wat;
  const secLines = [
    `Total size: ${info.byteLength} bytes`,
    `SHA-256:    ${hash}`,
    '',
    'Sections:',
    ...info.sections.map(
      (s) => `  id=${String(s.id).padStart(2, ' ')} (${s.name.padEnd(8, ' ')}) offset=0x${s.offset.toString(16).padStart(4, '0')} size=${s.size} bytes (payload=${s.payloadSize})`,
    ),
    '',
    'Hex dump:',
    formatHexDump(res.binary, 1024),
  ];
  $('pg-inspect-sections').textContent = secLines.join('\n');

  const fnSel = $('pg-fn-select');
  const prevFn = preferredFn || fnSel.value;
  fnSel.innerHTML = '';
  for (const f of info.exportedFunctions) {
    const opt = document.createElement('option');
    opt.value = f.name;
    const sig = state.lastSignatures.get(f.name);
    opt.textContent = sig
      ? `${f.name}(${sig.params.map((p) => `${p.name}: ${p.type}`).join(', ')}) -> ${sig.returnType}`
      : `${f.name}(${f.params.join(', ')}) -> ${f.results.join(', ')}`;
    fnSel.appendChild(opt);
  }
  if (info.exportedFunctions.some((f) => f.name === prevFn)) {
    fnSel.value = prevFn;
  }
  $('pg-run-btn').disabled = info.exportedFunctions.length === 0;
  renderArgInputs(defaultArgs);
  if (autoRun && info.exportedFunctions.length > 0) {
    await runPlaygroundFunction();
  }
}

function renderArgInputs(defaultArgs = null) {
  const container = $('pg-args-container');
  const fnName = $('pg-fn-select').value;
  const existing = {};
  container.querySelectorAll('input').forEach((inp) => {
    existing[inp.dataset.param] = inp.value;
  });
  container.innerHTML = '';

  const sig = state.lastSignatures.get(fnName);
  const wasmFn = state.lastCompiledInfo?.exportedFunctions.find((f) => f.name === fnName);
  const params = sig
    ? sig.params
    : (wasmFn?.params || []).map((ty, idx) => ({ name: `arg${idx}`, type: ty }));

  if (params.length === 0) {
    const note = document.createElement('div');
    note.className = 'meta';
    note.textContent = '引数なし（0 引数関数）';
    container.appendChild(note);
    return;
  }

  for (const p of params) {
    const wrap = document.createElement('div');
    wrap.className = 'arg-field';
    const label = document.createElement('label');
    label.textContent = `${p.name}: ${p.type}`;
    const inp = document.createElement('input');
    inp.type = 'text';
    inp.dataset.param = p.name;
    inp.dataset.type = p.type;
    if (defaultArgs && defaultArgs[p.name] != null) {
      inp.value = defaultArgs[p.name];
    } else if (existing[p.name] != null) {
      inp.value = existing[p.name];
    } else {
      inp.value = p.type === '[u32]' ? '10, 20, 30' : p.type === 'bool' ? 'true' : '3';
    }
    inp.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') runPlaygroundFunction();
    });
    wrap.appendChild(label);
    wrap.appendChild(inp);
    container.appendChild(wrap);
  }
}

function parseU32(text, label) {
  const s = text.trim();
  if (/^0x[0-9a-fA-F]+$/.test(s)) {
    const n = Number(s);
    if (!Number.isSafeInteger(n) || n < 0 || n > 0xffffffff) throw new Error(`${label} が u32 範囲外です`);
    return n >>> 0;
  }
  if (!/^[0-9]+$/.test(s)) throw new Error(`${label} は 0..4294967295 の整数で入力してください`);
  const n = Number(s);
  if (!Number.isSafeInteger(n) || n < 0 || n > 0xffffffff) throw new Error(`${label} が u32 範囲外です`);
  return n >>> 0;
}

async function runPlaygroundFunction() {
  if (!state.lastCompiledWasm) return;
  const fnName = $('pg-fn-select').value;
  if (!fnName) return;
  const outBox = $('pg-run-output');

  try {
    const rawArgs = [];
    const memoryWrites = [];
    let nextMemOffset = 64;

    const inputs = Array.from($('pg-args-container').querySelectorAll('input'));
    for (const inp of inputs) {
      const ty = inp.dataset.type;
      const name = inp.dataset.param;
      if (ty === '[u32]') {
        const items = inp.value.trim() === ''
          ? []
          : inp.value.split(',').map((part, idx) => parseU32(part, `${name}[${idx}]`));
        memoryWrites.push({ offset: nextMemOffset, values: items });
        rawArgs.push(nextMemOffset, items.length);
        nextMemOffset += Math.max(4, items.length * 4);
        nextMemOffset = Math.ceil(nextMemOffset / 8) * 8;
      } else if (ty === 'bool') {
        const v = inp.value.trim().toLowerCase();
        if (v === 'true' || v === '1') rawArgs.push(1);
        else if (v === 'false' || v === '0') rawArgs.push(0);
        else throw new Error(`${name} は true / false で入力してください`);
      } else {
        rawArgs.push(parseU32(inp.value, name));
      }
    }

    const res = await runCompiledWasm(state.lastCompiledWasm, fnName, rawArgs, memoryWrites);
    const sig = state.lastSignatures.get(fnName);
    const isBool = sig?.returnType === 'bool';
    const hex = '0x' + res.u32.toString(16).padStart(8, '0');
    $('pg-run-meta').textContent = `${res.elapsedMs.toFixed(2)} ms`;
    outBox.className = 'output-box ok';
    outBox.textContent = isBool
      ? `${fnName}(...) => ${res.u32 !== 0 ? 'true' : 'false'}  (raw u32: ${res.u32})`
      : `${fnName}(...) => ${res.u32}  (${hex})`;
  } catch (err) {
    outBox.className = 'output-box err';
    outBox.textContent = `実行エラー: ${err.message}`;
  }
}

// ============================================================================
// Tab 2: Self-Hosting Stage2 -> Stage3 Verification
// ============================================================================

function initSelfHosting() {
  $('sh-run-btn').addEventListener('click', runSelfHostVerification);
}

async function runSelfHostVerification() {
  if (!state.stage2Module || !state.compilerSourceText) return;
  const btn = $('sh-run-btn');
  btn.disabled = true;
  btn.textContent = 'Stage2(S) をコンパイル中…';
  $('sh-s3-size').textContent = 'コンパイル中…';
  $('sh-verdict').textContent = '検証中…';
  $('sh-verdict').className = 'metric-value';

  // Let the browser paint the loading state before synchronous Wasm compilation.
  await new Promise((r) => setTimeout(r, 30));

  try {
    const res = compileSource(state.stage2Module, state.compilerSourceText);
    if (!res.ok) {
      $('sh-s3-size').textContent = '失敗';
      $('sh-verdict').textContent = `Error ${res.error} (${res.errorName})`;
      $('sh-verdict').className = 'metric-value err';
      $('sh-time').textContent = res.message;
      return;
    }

    const s3Bytes = res.binary;
    const s3Sha = await sha256Hex(s3Bytes);
    const exactMatch =
      s3Bytes.length === state.stage2Bytes.length &&
      s3Bytes.every((b, i) => b === state.stage2Bytes[i]);

    $('sh-s3-size').textContent = formatBytes(s3Bytes.length);
    $('sh-s3-sha').textContent = s3Sha;
    $('sh-verdict').textContent = exactMatch ? 'FIXED POINT OK' : 'MISMATCH';
    $('sh-verdict').className = `metric-value ${exactMatch ? 'ok' : 'err'}`;
    $('sh-time').textContent = `ブラウザ内コンパイル: ${res.elapsedMs.toFixed(1)} ms (${res.memoryPages} pages)`;

    // Instantiate browser-generated Stage3 and run conformance cases.
    const stage3Mod = await loadCompilerModule(s3Bytes);
    const listEl = $('sh-conformance-list');
    listEl.innerHTML = '';
    $('sh-conformance-wrap').classList.remove('hidden');

    for (const c of SELF_HOST_CONFORMANCE) {
      const item = document.createElement('div');
      let ok = false;
      let detail = '';
      try {
        const cres = compileSource(stage3Mod, c.source);
        if (c.kind === 'accept') {
          if (!cres.ok) {
            detail = `compile failed: ${cres.message}`;
          } else {
            const runRes = await runCompiledWasm(cres.binary, c.fn, c.args, c.memory || []);
            ok = runRes.u32 === c.expected;
            detail = `${c.fn}(...) = ${runRes.u32} (expected ${c.expected})`;
          }
        } else {
          ok = cres.status === 2 && cres.error === c.expectedError;
          detail = `status=${cres.status} error=${cres.error} (expected ${c.expectedError})`;
        }
      } catch (err) {
        detail = err.message;
      }
      item.className = `conf-item ${ok ? 'ok' : 'err'}`;
      item.textContent = `${ok ? '✓' : '✗'} ${c.name}\n  ${detail}`;
      listEl.appendChild(item);
    }
  } finally {
    btn.disabled = false;
    btn.textContent = 'もう一度 Stage2 → Stage3 を実行';
  }
}

// ============================================================================
// Tab 3: WebGPU Compiler
// ============================================================================

function initWebGpuTab() {
  const sel = $('gpu-sample');
  for (const s of GPU_SAMPLES) {
    const opt = document.createElement('option');
    opt.value = s.id;
    opt.textContent = s.label;
    sel.appendChild(opt);
  }
  const loadGpuSample = (id) => {
    const s = GPU_SAMPLES.find((x) => x.id === id) || GPU_SAMPLES[0];
    $('gpu-editor').value = s.source;
    $('gpu-arg-x').value = s.defaultX;
  };
  sel.addEventListener('change', () => loadGpuSample(sel.value));
  loadGpuSample(GPU_SAMPLES[0].id);

  $('gpu-run-btn').addEventListener('click', runWebGpuCompile);
  $('gpu-flip-rules').addEventListener('change', () => {
    if (state.gpuCompiler) runWebGpuCompile();
  });
}

async function runWebGpuCompile() {
  if (!state.gpuCompiler) return;
  const source = $('gpu-editor').value;
  const flipped = $('gpu-flip-rules').checked;
  const diagBox = $('gpu-diag-box');
  const execBox = $('gpu-exec-box');
  diagBox.classList.add('hidden');

  try {
    const res = await state.gpuCompiler.compile(source, { flippedPrecedence: flipped });
    $('gpu-timing').textContent = `${res.dispatches} dispatches / ${res.elapsedMs.toFixed(2)} ms`;

    if (!res.ok) {
      $('gpu-sha').textContent = '—';
      $('gpu-view-wat').textContent = '';
      $('gpu-view-ir').textContent = JSON.stringify(res, null, 2);
      $('gpu-view-hex').textContent = '';
      diagBox.textContent = res.diagnostics.length > 0
        ? res.diagnostics.map((d) => `${d.code} [${d.start}..${d.end}] (${d.severity})`).join('\n')
        : `status: ${res.status}`;
      diagBox.classList.remove('hidden');
      execBox.className = 'output-box err';
      execBox.textContent = 'GPU コンパイラがソースを拒否しました（ASCII・コメントなし・1引数 u32 式関数のみ対応）。';
      return;
    }

    const gpuSha = await sha256Hex(res.module);
    const info = inspectWasm(res.module);
    $('gpu-sha').textContent = `${res.moduleSize} bytes / sha256: ${gpuSha.slice(0, 16)}…`;
    $('gpu-view-wat').textContent = info.wat;
    $('gpu-view-hex').textContent = formatHexDump(res.module, 1024);
    $('gpu-view-ir').textContent = JSON.stringify(
      {
        status: res.status,
        rules: flipped ? 'flipped (+ prec 20 > * prec 10)' : 'standard (+ prec 10 < * prec 20)',
        adapter: res.adapter,
        tokens: res.tokenCount,
        functions: res.functionCount,
        dispatches: {
          frontend: res.frontendDispatches,
          wasm_lower_and_frame: res.wasmDispatches,
          total: res.dispatches,
        },
        module_size: res.moduleSize,
        module_sha256: gpuSha,
        ir: res.ir,
      },
      null,
      2,
    );

    const xVal = parseU32($('gpu-arg-x').value, 'x');
    const lines = [];
    for (const fn of info.exportedFunctions) {
      const gpuRun = await runCompiledWasm(res.module, fn.name, [xVal]);
      let line = `[GPU Wasm] ${fn.name}(${xVal}) => ${gpuRun.u32} (0x${gpuRun.u32.toString(16).padStart(8, '0')})`;
      // Cross-check against Stage2 Wasm compiler under standard precedence rules.
      if (!flipped && state.stage2Module) {
        const cpuComp = compileSource(state.stage2Module, source);
        if (cpuComp.ok) {
          const cpuRun = await runCompiledWasm(cpuComp.binary, fn.name, [xVal]);
          const match = cpuRun.u32 === gpuRun.u32 ? '一致 ✓' : `不一致 ✗ (CPU=${cpuRun.u32})`;
          line += `  |  Stage2 CPU 比較: ${match}`;
        }
      }
      lines.push(line);
    }
    execBox.className = 'output-box ok';
    execBox.textContent = lines.join('\n');
  } catch (err) {
    diagBox.textContent = `WebGPU エラー: ${err.message}`;
    diagBox.classList.remove('hidden');
    execBox.className = 'output-box err';
    execBox.textContent = err.message;
  }
}

// ============================================================================
// Bootstrap Assets
// ============================================================================

async function boot() {
  initTabs();
  initPlayground();
  initSelfHosting();
  initWebGpuTab();

  // Load manifest, stage2.wasm, compiler-source.fool, and gpu-shaders.json in parallel.
  const [manifestRes, wasmRes, srcRes, shaderRes] = await Promise.allSettled([
    fetch('./assets/stage-manifest.json').then((r) => (r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`)))),
    fetch('./assets/stage2.wasm').then((r) => (r.ok ? r.arrayBuffer() : Promise.reject(new Error(`HTTP ${r.status}`)))),
    fetch('./assets/compiler-source.fool').then((r) => (r.ok ? r.text() : Promise.reject(new Error(`HTTP ${r.status}`)))),
    fetch('./assets/gpu-shaders.json').then((r) => (r.ok ? r.json() : Promise.reject(new Error(`HTTP ${r.status}`)))),
  ]);

  if (manifestRes.status === 'fulfilled') {
    state.manifest = manifestRes.value;
    $('sh-manifest-view').textContent = JSON.stringify(state.manifest, null, 2);
  } else {
    $('sh-manifest-view').textContent = `manifest 読込エラー: ${manifestRes.reason}`;
  }

  if (srcRes.status === 'fulfilled') {
    state.compilerSourceText = srcRes.value;
    const raw = new TextEncoder().encode(srcRes.value);
    state.compilerSourceSha = await sha256Hex(raw);
    $('sh-src-size').textContent = `${formatBytes(raw.length)} (${srcRes.value.split('\n').length} lines)`;
    $('sh-src-sha').textContent = state.compilerSourceSha;
  }

  if (wasmRes.status === 'fulfilled') {
    try {
      state.stage2Bytes = new Uint8Array(wasmRes.value);
      state.stage2Sha = await sha256Hex(state.stage2Bytes);
      state.stage2Module = await loadCompilerModule(state.stage2Bytes);
      setPill(
        $('pill-stage2'),
        `Stage2 Wasm: ${(state.stage2Bytes.length / 1024).toFixed(1)} KB ✓`,
        'pill-ok',
      );
      $('sh-s2-size').textContent = formatBytes(state.stage2Bytes.length);
      $('sh-s2-sha').textContent = state.stage2Sha;
      $('sh-run-btn').disabled = !state.compilerSourceText;
      await compilePlayground({
        preferredFn: PLAYGROUND_SAMPLES[0].defaultFn,
        defaultArgs: PLAYGROUND_SAMPLES[0].defaultArgs,
        autoRun: true,
      });
    } catch (err) {
      setPill($('pill-stage2'), `Stage2 エラー: ${err.message}`, 'pill-err');
    }
  } else {
    setPill($('pill-stage2'), 'Stage2 Wasm: 未ビルド', 'pill-err');
  }

  if (shaderRes.status === 'fulfilled') {
    try {
      state.gpuCompiler = await BrowserGpuCompiler.create(shaderRes.value);
      const a = state.gpuCompiler.adapterInfo;
      const label = [a.vendor, a.architecture, a.device].filter((x) => x && x !== 'unknown').join(' / ') || 'WebGPU ready';
      setPill($('pill-webgpu'), `WebGPU: ${label}`, 'pill-ok');
      $('gpu-adapter-info').textContent = `Adapter: ${label}`;
      $('gpu-run-btn').disabled = false;
    } catch (err) {
      setPill($('pill-webgpu'), 'WebGPU: 非対応/無効', 'pill-warn');
      $('gpu-adapter-info').textContent = 'WebGPU 利用不可';
      $('gpu-unavailable').textContent = `${err.message}\n（Chrome / Edge / Safari Technology Preview などの WebGPU 対応ブラウザで開くと動作します。Playground と Self-Hosting タブは全ブラウザで利用可能です）`;
      $('gpu-unavailable').classList.remove('hidden');
    }
  }
}

boot();
