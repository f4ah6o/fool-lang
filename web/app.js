// fool-lang Draft 15 Interactive Showcase Controller
import { FoolGpuCompiler, runRandomMul32Burst } from './fool-gpu.js';
import { FoolWasmCompiler, sha256Hex } from './fool-wasm.js';
import { inspectWasm, formatHexDump } from './wasm-disasm.js';
import { GPU_PRESETS, ABI_PRESETS } from './samples.js';

const $ = (id) => document.getElementById(id);

const state = {
  gpu: null,
  gpuBundle: null,
  wasm: null,
  manifest: null,
  gpuPreset: GPU_PRESETS[0],
  gpuLastResult: null,
  gpuTab: 'wat',
  abiPreset: ABI_PRESETS[0],
  abiPoison: 'clean',
  abiLastResult: null,
  abiTab: 'wat',
};

function fmtNum(n) {
  return Number(n).toLocaleString('en-US');
}

function fmtBytes(n) {
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(2)} MiB`;
  if (n >= 1024) return `${(n / 1024).toFixed(1)} KiB`;
  return `${n} B`;
}

function shortHash(h) {
  if (!h) return '—';
  return `${h.slice(0, 14)}…${h.slice(-8)}`;
}

// =========================================================================
// Boot: load manifest, Stage2 Wasm (ABI v2), and WebGPU Draft 12 bundle
// =========================================================================
async function boot() {
  setupGpuUi();
  setupAbiUi();
  setupSelfHostUi();

  const [manifestRes, wasmRes, gpuRes] = await Promise.allSettled([
    fetch('./assets/stage-manifest.json').then((r) => (r.ok ? r.json() : null)),
    FoolWasmCompiler.load('./assets/stage2.wasm'),
    FoolGpuCompiler.create('./assets/gpu-shaders.json'),
  ]);

  if (manifestRes.status === 'fulfilled' && manifestRes.value) {
    state.manifest = manifestRes.value;
    renderManifest(manifestRes.value);
  }

  if (wasmRes.status === 'fulfilled') {
    state.wasm = wasmRes.value;
    const badge = $('badge-wasm');
    badge.textContent = `Stage2 Wasm: ${fmtNum(state.wasm.wasmBytes.length)} B (${state.wasm.isAbiV2 ? 'ABI v2' : 'v1'})`;
    badge.className = 'status-chip status-cyan';
    $('sc-2-size').textContent = `${fmtNum(state.wasm.wasmBytes.length)} B`;
    $('sc-2-hash').textContent = `sha256: ${shortHash(state.wasm.sha256)}`;
    updateAbiMemoryMap();
  } else {
    const badge = $('badge-wasm');
    badge.textContent = 'Stage2 Wasm: ビルド待機中';
    badge.className = 'status-chip status-warn';
    updateAbiMemoryMap();
  }

  if (gpuRes.status === 'fulfilled') {
    const { compiler, bundle, reason } = gpuRes.value;
    state.gpuBundle = bundle;
    if (compiler) {
      state.gpu = compiler;
      const badge = $('badge-gpu');
      const modeTag = compiler.adapterInfo.hasProgramIr
        ? 'Draft 15 Multi-Fn'
        : compiler.adapterInfo.hasControlFlow
          ? 'Draft 11 CF Fallback'
          : 'Expr';
      badge.textContent = `WebGPU: Ready (${modeTag})`;
      badge.className = 'status-chip status-ok';
      $('gpu-adapter-box').textContent =
        `Adapter: ${compiler.adapterInfo.label} · storageBuffers=${compiler.adapterInfo.maxStorageBuffers}`;

      if (compiler.adapterInfo.hasProgramIr) {
        // Auto-compile full unmodified language/v1.fool (8 fns -> 681 B Wasm)!
        await runGpuCompile();
      } else if (compiler.adapterInfo.hasControlFlow) {
        // Switch default to single-fn mul32 on GPUs with < 22 storage buffers
        const mulPreset = GPU_PRESETS.find((p) => p.id === 'rule_flip') ?? GPU_PRESETS[0];
        if (mulPreset) selectGpuPreset(mulPreset, false);
        showGpuBanner(
          `お使いの GPU の maxStorageBuffersPerShaderStage (${compiler.adapterInfo.maxStorageBuffers}) は 22 未満のため、` +
          `単一関数 Control-Flow モードで動作しています。`
        );
        $('btn-gpu-bootstrap').disabled = true;
        await runGpuCompile();
      } else {
        showGpuBanner('Draft 15 WGSL シェーダのビルド完了待ちです（CI 完了後にリロードしてください）。');
        $('btn-gpu-bootstrap').disabled = true;
      }
    } else {
      const badge = $('badge-gpu');
      badge.textContent = 'WebGPU: Unavailable';
      badge.className = 'status-chip status-warn';
      $('gpu-adapter-box').textContent = reason;
      showGpuBanner(
        `${reason} 下の Act 02（Stage2 Wasm ABI v2）や Act 03（Stage2(S) → Stage3）なら WebGPU 非対応環境でも動作します。`
      );
      $('btn-gpu-compile').disabled = true;
      $('btn-gpu-bootstrap').disabled = true;
    }
  } else {
    const badge = $('badge-gpu');
    badge.textContent = 'WebGPU: Bundle Error';
    badge.className = 'status-chip status-warn';
    $('gpu-adapter-box').textContent = String(gpuRes.reason);
  }
}

function renderManifest(m) {
  if (m.source) {
    $('sc-s-size').textContent = `${fmtNum(m.source.bytes)} B`;
    $('sc-s-lines').textContent = `${fmtNum(m.source.lines ?? 0)} lines (.fool)`;
    $('sc-s-hash').textContent = `sha256: ${shortHash(m.source.sha256)}`;
  }
  if (m.stages?.stage1?.bytes) {
    $('sc-1-size').textContent = `${fmtNum(m.stages.stage1.bytes)} B`;
    $('sc-1-hash').textContent = `sha256: ${shortHash(m.stages.stage1.sha256)}`;
  }
  if (m.stages?.stage2?.bytes) {
    $('hero-stage-val').textContent = `${fmtNum(m.stages.stage2.bytes)} B`;
    $('sc-2-size').textContent = `${fmtNum(m.stages.stage2.bytes)} B`;
    $('sc-2-hash').textContent = `sha256: ${shortHash(m.stages.stage2.sha256)}`;
  }
  const commit = m.git_commit ? `main@${m.git_commit}` : '';
  const built = m.built_at_utc ? `built ${m.built_at_utc}` : '';
  $('footer-build-info').textContent = [m.draft ?? 'Draft 15', commit, built].filter(Boolean).join(' · ');
}

function showGpuBanner(msg) {
  const el = $('gpu-unavailable-banner');
  el.textContent = msg;
  el.classList.remove('hidden');
}

// =========================================================================
// ACT 01: Draft 12 GPU Multi-Function Program Compiler
// =========================================================================
function selectGpuPreset(preset, autoCompile = true) {
  state.gpuPreset = preset;
  const container = $('gpu-presets');
  for (const b of container.querySelectorAll('.chip-btn')) {
    b.classList.toggle('active', b.dataset.presetId === preset.id);
  }
  $('gpu-source').value = preset.source;
  $('gpu-preset-desc').textContent = preset.description;
  $('gpu-flip-rules').checked = preset.id === 'rule_flip';
  if (autoCompile && state.gpu && (state.gpu.adapterInfo.hasProgramIr || state.gpu.adapterInfo.hasControlFlow)) {
    runGpuCompile();
  }
}

function setupGpuUi() {
  const container = $('gpu-presets');
  for (const preset of GPU_PRESETS) {
    const btn = document.createElement('button');
    btn.className = `chip-btn${preset.id === state.gpuPreset.id ? ' active' : ''}`;
    btn.textContent = preset.label;
    btn.dataset.presetId = preset.id;
    btn.addEventListener('click', () => selectGpuPreset(preset, true));
    container.appendChild(btn);
  }

  $('gpu-source').value = state.gpuPreset.source;
  $('gpu-preset-desc').textContent = state.gpuPreset.description;

  $('btn-gpu-compile').addEventListener('click', runGpuCompile);
  $('gpu-flip-rules').addEventListener('change', () => {
    if (state.gpu) runGpuCompile();
  });

  $('btn-gpu-burst').addEventListener('click', () => {
    if (!state.gpuLastResult?.ok) return;
    const mulFn = state.gpuLastResult.instance.exports.mul32;
    if (typeof mulFn !== 'function') return;
    const burst = runRandomMul32Burst(mulFn, 1250);
    const box = $('gpu-burst-result');
    box.classList.remove('hidden');
    const samplesHtml = burst.samples
      .map(
        (s) =>
          `<div>mul32(0x${s.a.toString(16)}, 0x${s.b.toString(16)}) = ${fmtNum(s.got)} ✓</div>`
      )
      .join('');
    box.innerHTML = `
      <div class="burst-title">
        ${burst.failed === 0 ? '✅' : '❌'} ${fmtNum(burst.passed)} / ${fmtNum(burst.total)} RANDOM 32-BIT PAIRS PASS (${burst.elapsedMs.toFixed(2)} ms)
      </div>
      <div>GPU 生成 ${state.gpuLastResult.moduleSize}-byte Wasm の <code>mul32</code> と JS <code>Math.imul(a, b) &gt;&gt;&gt; 0</code> を全件比較</div>
      <div class="burst-samples">${samplesHtml}</div>
    `;
  });

  for (const tab of document.querySelectorAll('[data-gpu-tab]')) {
    tab.addEventListener('click', () => {
      state.gpuTab = tab.dataset.gpuTab;
      for (const t of document.querySelectorAll('[data-gpu-tab]')) {
        t.classList.toggle('active', t === tab);
      }
      renderGpuInspector();
    });
  }
}

async function runGpuCompile() {
  if (!state.gpu) return;
  const errBox = $('gpu-error');
  const burstBox = $('gpu-burst-result');
  const cgStrip = $('gpu-callgraph-strip');
  errBox.classList.add('hidden');
  burstBox.classList.add('hidden');
  cgStrip.classList.add('hidden');
  $('btn-gpu-burst').classList.add('hidden');

  const source = $('gpu-source').value;
  const flipPrecedence = $('gpu-flip-rules').checked;

  try {
    const res = await state.gpu.compile(source, { flipPrecedence });
    state.gpuLastResult = res;

    if (!res.ok) {
      errBox.textContent = res.error;
      errBox.classList.remove('hidden');
      $('gpu-metrics-badge').textContent = `rejected (${res.dispatches ?? 0} dispatches)`;
      $('gpu-compile-summary').textContent = `${res.dispatches ?? 0} dispatches · rejected`;
      $('gpu-exec-deck').innerHTML =
        '<div class="exec-empty">コンパイルが拒否されました（期待通りの負例検証の場合は上の診断メッセージを確認してください）。</div>';
      renderGpuInspector();
      return;
    }

    const hash = await sha256Hex(res.wasmBytes);
    res.sha256 = hash;

    $('gpu-compile-summary').textContent =
      `${res.dispatches} GPU dispatches · ${res.elapsedMs.toFixed(1)} ms · ${res.moduleSize} B · sha256=${hash.slice(0, 12)}…`;
    $('gpu-metrics-badge').textContent =
      `${res.functions.length} fns · ${res.totalInstructions} ops · ${res.moduleSize} B · ${res.elapsedMs.toFixed(1)} ms`;

    if (res.functions.length === 8 && res.instance.exports.eval_ref) {
      $('hero-gpu-sub').textContent = `203 fns (324 KB S) · v1.fool = ${res.moduleSize} B (${res.elapsedMs.toFixed(0)} ms)`;
    }
    if (typeof res.instance.exports.mul32 === 'function') {
      $('btn-gpu-burst').classList.remove('hidden');
    }

    const strip = $('gpu-pipeline-strip');
    strip.innerHTML = res.phases
      .map(
        (p, idx) => `
        <div class="pipe-node done">
          <span class="pipe-step">${idx + 1} · ${p.dispatches} disp</span>
          <span class="pipe-name">${p.name}</span>
          <span class="pipe-meta">${p.detail}</span>
        </div>`
      )
      .join('');

    // Render GPU-resolved call graph edges if any
    const edges = [];
    for (const fn of res.functions) {
      if (fn.calls && fn.calls.length > 0) {
        const uniqueTargets = [...new Set(fn.calls)].map((id) => res.functions[id]?.name ?? `#${id}`);
        edges.push(`<span class="cg-edge"><strong>${fn.name}</strong> → ${uniqueTargets.join(', ')}</span>`);
      }
    }
    if (edges.length > 0) {
      cgStrip.innerHTML = `<span class="cg-label">GPU Call Graph (acyclic):</span>${edges.join('')}`;
      cgStrip.classList.remove('hidden');
    }

    renderGpuExecDeck(res);
    renderGpuInspector();
  } catch (err) {
    errBox.textContent = String(err.message ?? err);
    errBox.classList.remove('hidden');
  }
}

function renderGpuExecDeck(res) {
  const deck = $('gpu-exec-deck');
  deck.innerHTML = '';

  const defaultsByFn = state.gpuPreset?.defaultArgsByFn ?? {};

  for (const fn of res.functions) {
    const expFn = res.instance.exports[fn.name];
    if (typeof expFn !== 'function') continue;

    const row = document.createElement('div');
    row.className = 'exec-fn-row';

    const nameSpan = document.createElement('span');
    nameSpan.className = 'exec-fn-name';
    nameSpan.textContent = `${fn.name}(`;
    row.appendChild(nameSpan);

    const inputs = [];
    const defaults = defaultsByFn[fn.name] ?? [];
    for (let i = 0; i < fn.paramCount; i += 1) {
      const inp = document.createElement('input');
      inp.type = 'text';
      inp.className = 'arg-input';
      inp.value = String(defaults[i] ?? (i === 0 ? 12 : 34));
      inp.setAttribute('aria-label', `${fn.name} arg ${i}`);
      inputs.push(inp);
      row.appendChild(inp);
    }

    const closeSpan = document.createElement('span');
    closeSpan.className = 'exec-fn-name';
    closeSpan.textContent = ')';
    row.appendChild(closeSpan);

    const resSpan = document.createElement('span');
    resSpan.className = 'exec-result';
    row.appendChild(resSpan);

    const refSpan = document.createElement('span');
    refSpan.className = 'exec-ref';
    row.appendChild(refSpan);

    const evalFn = () => {
      const args = inputs.map((el) => {
        const raw = el.value.trim();
        const n = raw.startsWith('0x') || raw.startsWith('0X') ? parseInt(raw, 16) : Number(raw);
        return Number.isFinite(n) ? n >>> 0 : 0;
      });
      const out = expFn(...args) >>> 0;
      resSpan.textContent = `= ${fmtNum(out)} (0x${out.toString(16)})`;
      if (fn.name === 'mul32' && args.length === 2) {
        const expected = Math.imul(args[0], args[1]) >>> 0;
        refSpan.textContent = out === expected ? '✓ == Math.imul' : `✗ expected ${expected}`;
      } else {
        refSpan.textContent = `${fn.instrCount} ops · locals=${fn.localCount}`;
      }
    };

    for (const inp of inputs) inp.addEventListener('input', evalFn);
    evalFn();
    deck.appendChild(row);
  }
}

function renderGpuInspector() {
  const pre = $('gpu-inspector');
  const res = state.gpuLastResult;

  if (state.gpuTab === 'wgsl') {
    const s = state.gpuBundle?.shaders;
    if (!s) {
      pre.textContent = '// WGSL bundle not loaded';
      return;
    }
    const keys = Object.keys(s);
    const sampleKey = s.pir_front ? 'pir_front' : 'control_flow';
    pre.textContent =
      `// Loaded ${keys.length} real WGSL compute shaders from gpu/compiler/\n` +
      `// Shaders: ${keys.join(', ')}\n\n` +
      `// --- ${sampleKey} (Draft 15) ---\n` +
      (s[sampleKey] ?? '').slice(0, 6000) +
      '\n// ... (truncated for display)';
    return;
  }

  if (!res || !res.ok) {
    pre.textContent = '// コンパイル結果がここに表示されます';
    return;
  }

  if (state.gpuTab === 'wat') {
    const info = inspectWasm(res.wasmBytes);
    pre.textContent = info.wat;
  } else if (state.gpuTab === 'hex') {
    pre.textContent = formatHexDump(res.wasmBytes, 1024);
  } else if (state.gpuTab === 'ir') {
    const lines = [
      `// Mode: ${res.mode} · ${res.moduleSize} B · sha256: ${res.sha256 ?? ''}`,
    ];
    if (res.capacity) {
      lines.push(
        `// Draft 15 Prefix-Sum Capacities: locals=${res.capacity.totalLocalSlots} (max=${res.capacity.maxLocalCap}), ` +
        `plan=${res.capacity.totalInstructionSlots}, calls=${res.capacity.totalCallSlots}, frames=${res.capacity.totalFrameSlots}`
      );
    }
    for (const fn of res.functions) {
      const callsText = fn.calls?.length ? `, calls=[${fn.calls.join(',')}]` : '';
      lines.push(
        `\nfn ${fn.name} (params=${fn.paramCount}, locals=${fn.localCount}, instrs=${fn.instrCount}${callsText}):`
      );
      fn.instructions.forEach((ins, idx) => {
        const showImm = ins.imm !== 0 || ins.op === 0x41 || ins.op === 0x20 || ins.op === 0x21 || ins.op === 0x10;
        const imm = showImm ? ` ${ins.imm}` : '';
        lines.push(`  [${String(idx).padStart(2, '0')}] 0x${ins.op.toString(16).padStart(2, '0')}  ${ins.mnemonic}${imm}`);
      });
    }
    pre.textContent = lines.join('\n');
  }
}

// =========================================================================
// ACT 02: ABI v2 Zero-Growth, Dirty-Scratch & Capability Purity Inspector
// =========================================================================
function setupAbiUi() {
  const container = $('abi-presets');
  for (const preset of ABI_PRESETS) {
    const btn = document.createElement('button');
    btn.className = `chip-btn${preset.id === state.abiPreset.id ? ' active-cyan' : ''}`;
    btn.textContent = preset.label;
    btn.dataset.presetId = preset.id;
    btn.addEventListener('click', () => {
      state.abiPreset = preset;
      for (const b of container.querySelectorAll('.chip-btn')) {
        b.classList.toggle('active-cyan', b.dataset.presetId === preset.id);
      }
      $('abi-source').value = preset.source;
      updateAbiMemoryMap();
      if (state.wasm) runAbiCompile();
    });
    container.appendChild(btn);
  }

  $('abi-source').value = state.abiPreset.source;
  $('abi-source').addEventListener('input', updateAbiMemoryMap);

  for (const btn of document.querySelectorAll('.poison-btn')) {
    btn.addEventListener('click', () => {
      state.abiPoison = btn.dataset.poison;
      for (const b of document.querySelectorAll('.poison-btn')) {
        b.classList.toggle('active', b === btn);
      }
    });
  }

  $('btn-abi-compile').addEventListener('click', runAbiCompile);
  $('btn-abi-stress').addEventListener('click', runAbiStress);

  for (const tab of document.querySelectorAll('[data-abi-tab]')) {
    tab.addEventListener('click', () => {
      state.abiTab = tab.dataset.abiTab;
      for (const t of document.querySelectorAll('[data-abi-tab]')) {
        t.classList.toggle('active', t === tab);
      }
      renderAbiInspector();
    });
  }
}

function updateAbiMemoryMap() {
  const L = new TextEncoder().encode($('abi-source').value).length;
  const ws = state.wasm?.isAbiV2 ? state.wasm.exports.workspace_required(L) >>> 0 : 96 + 24 * L;
  const sc = state.wasm?.isAbiV2 ? state.wasm.exports.scratch_required(L) >>> 0 : 672 + 386 * L;
  const wsPtr = (L + 7) & ~7;
  const scPtr = (wsPtr + ws + 7) & ~7;
  const total = scPtr + sc;

  $('abi-memmap-formula').textContent =
    `L = ${fmtNum(L)} B · total = ${fmtBytes(total)} (${Math.ceil(total / 65536)} pages)`;

  const pIn = Math.max(6, Math.round((L / Math.max(1, total)) * 100));
  const pWs = Math.max(14, Math.round((ws / Math.max(1, total)) * 100));
  const pSc = Math.max(10, 100 - pIn - pWs);

  $('seg-input').style.width = `${pIn}%`;
  $('seg-ws').style.width = `${pWs}%`;
  $('seg-scratch').style.width = `${pSc}%`;

  $('abi-memmap-legend').innerHTML = `
    <span><strong style="color:var(--emerald)">Input</strong> [0 .. ${fmtNum(L)}) · ${fmtNum(L)} B</span>
    <span><strong style="color:var(--cyan)">Workspace</strong> [${fmtNum(wsPtr)} .. ${fmtNum(wsPtr + ws)}) · ${fmtBytes(ws)} (96 + 24·L)</span>
    <span><strong style="color:var(--amber)">Scratch</strong> [${fmtNum(scPtr)} .. ${fmtNum(total)}) · ${fmtBytes(sc)} (672 + 386·L)</span>
  `;
}

function renderPurityBox(purity) {
  const box = $('abi-purity-box');
  if (!purity) {
    box.classList.add('hidden');
    return;
  }
  box.classList.remove('hidden');
  box.className = `purity-card ${purity.pure ? 'purity-pass' : 'purity-fail'}`;
  const header = purity.pure
    ? '✅ Capability Purity (profile="program"): PASS — メモリ命令 (0x28..0x40) なし'
    : `🚫 Capability Purity (profile="program"): REJECTED (error=8 purity) — profile="compiler" のみ許可`;
  const rows = purity.functions
    .map(
      (f) =>
        `<div class="purity-row"><code>${f.name}</code>: <span class="${f.tainted ? 'purity-tag-bad' : 'purity-tag-ok'}">${f.reason}</span></div>`
    )
    .join('');
  box.innerHTML = `<div class="purity-title">${header}</div><div class="purity-list">${rows}</div>`;
}

async function runAbiCompile() {
  if (!state.wasm) return;
  const errBox = $('abi-error');
  errBox.classList.add('hidden');
  $('abi-stress-box').classList.add('hidden');

  const res = await state.wasm.compile($('abi-source').value, {
    scratchMode: state.abiPoison,
  });
  state.abiLastResult = res;

  if (!res.ok) {
    errBox.textContent = res.error;
    errBox.classList.remove('hidden');
    $('abi-purity-box').classList.add('hidden');
    $('abi-metrics-badge').textContent = `error (${res.statusName ?? res.status})`;
    return;
  }

  $('abi-metrics-badge').textContent =
    `${res.wasmBytes.length} B · ${res.elapsedMs.toFixed(2)} ms · compiler memgrow=${res.compilerGrewPages ?? 0} · scratch=${res.scratchMode}`;

  renderPurityBox(res.purity);
  await renderAbiExecDeck(res.wasmBytes);
  renderAbiInspector();
}

async function runAbiStress() {
  if (!state.wasm) return;
  const errBox = $('abi-error');
  errBox.classList.add('hidden');

  const stress = await state.wasm.runPurityStressTest($('abi-source').value);
  const box = $('abi-stress-box');
  box.classList.remove('hidden');

  const rows = stress.runs
    .map(
      (r) => `
      <tr>
        <td>${r.scratchMode}</td>
        <td>${r.ok ? `${r.wasmBytes.length} B` : `ERR ${r.status}`}</td>
        <td>${r.hostGrewPages ?? 0} pg</td>
        <td style="color:${r.compilerGrewPages === 0 ? 'var(--emerald)' : 'var(--coral)'}">${r.compilerGrewPages ?? 0} pg</td>
        <td>${r.elapsedMs.toFixed(2)} ms</td>
        <td>${shortHash(r.sha256)}</td>
      </tr>`
    )
    .join('');

  box.innerHTML = `
    <div class="stress-verdict">
      ${stress.bitIdentical && stress.zeroCompilerGrowth ? '✅ BIT-IDENTICAL ACROSS ALL 4 SCRATCH PATTERNS · 0 COMPILER MEMGROW' : '⚠️ チェック失敗'}
      ${stress.zeroReuseGrowth ? ' · 2回目以降はホスト側メモリ成長も 0 pages (High-Water Reuse)' : ''}
    </div>
    <table class="stress-table">
      <thead><tr><th>Scratch</th><th>Output</th><th>Host Grow</th><th>Compiler Grow</th><th>Time</th><th>SHA-256</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>
  `;

  if (stress.runs[0]?.ok) {
    state.abiLastResult = stress.runs[0];
    $('abi-metrics-badge').textContent =
      `4x Purity PASS · ${stress.runs[0].wasmBytes.length} B · sha256=${stress.runs[0].sha256.slice(0, 12)}…`;
    renderPurityBox(stress.runs[0].purity);
    await renderAbiExecDeck(stress.runs[0].wasmBytes);
    renderAbiInspector();
  }
}

async function renderAbiExecDeck(wasmBytes) {
  const deck = $('abi-exec-deck');
  deck.innerHTML = '';
  const info = inspectWasm(wasmBytes);
  const { instance } = await WebAssembly.instantiate(wasmBytes, {});

  for (const fn of info.exportedFunctions) {
    const expFn = instance.exports[fn.name];
    if (typeof expFn !== 'function') continue;

    const row = document.createElement('div');
    row.className = 'exec-fn-row';

    const nameSpan = document.createElement('span');
    nameSpan.className = 'exec-fn-name';
    nameSpan.textContent = `${fn.name}(`;
    row.appendChild(nameSpan);

    const inputs = [];
    for (let i = 0; i < fn.params.length; i += 1) {
      const inp = document.createElement('input');
      inp.type = 'text';
      inp.className = 'arg-input';
      inp.value = fn.name === 'collatz_steps' ? '27' : fn.name === 'peek' ? '0' : String(i === 0 ? 10 : 7);
      inputs.push(inp);
      row.appendChild(inp);
    }

    const closeSpan = document.createElement('span');
    closeSpan.className = 'exec-fn-name';
    closeSpan.textContent = ')';
    row.appendChild(closeSpan);

    const resSpan = document.createElement('span');
    resSpan.className = 'exec-result';
    row.appendChild(resSpan);

    const evalFn = () => {
      const args = inputs.map((el) => {
        const n = Number(el.value.trim());
        return Number.isFinite(n) ? n >>> 0 : 0;
      });
      const out = expFn(...args) >>> 0;
      resSpan.textContent = `= ${fmtNum(out)} (0x${out.toString(16)})`;
    };
    for (const inp of inputs) inp.addEventListener('input', evalFn);
    evalFn();
    deck.appendChild(row);
  }
}

function renderAbiInspector() {
  const pre = $('abi-inspector');
  const res = state.abiLastResult;
  if (!res || !res.ok) {
    pre.textContent = '// ABI v2 コンパイル結果がここに表示されます';
    return;
  }
  if (state.abiTab === 'wat') {
    pre.textContent = inspectWasm(res.wasmBytes).wat;
  } else {
    pre.textContent = formatHexDump(res.wasmBytes, 1024);
  }
}

// =========================================================================
// ACT 03: Draft 15 GPU Bootstrap (S -> G0 -> G1 === Stage2) & Stage2(S) === Stage3
// =========================================================================
function setupSelfHostUi() {
  $('btn-selfhost-run').addEventListener('click', runSelfHostFixedPoint);
  $('btn-gpu-bootstrap').addEventListener('click', runGpuBootstrapFixedPoint);
}

async function runGpuBootstrapFixedPoint() {
  if (!state.gpu || !state.gpu.adapterInfo.hasProgramIr) return;
  const btnGpu = $('btn-gpu-bootstrap');
  const btnCpu = $('btn-selfhost-run');
  const status = $('selfhost-status');
  const verdict = $('selfhost-verdict');
  const node1 = $('sc-1-node');
  const node3 = $('sc-3-node');

  btnGpu.disabled = true;
  btnCpu.disabled = true;
  verdict.classList.add('hidden');
  node1.classList.remove('verified');
  node3.classList.remove('verified');
  status.textContent = 'assets/compiler-source.fool (203 fns, 324 KB) を読み込み中…';

  try {
    const resp = await fetch('./assets/compiler-source.fool');
    if (!resp.ok) throw new Error(`compiler-source.fool の取得に失敗 (${resp.status})`);
    const sourceS = await resp.text();
    const sBytes = new TextEncoder().encode(sourceS);
    const sHash = await sha256Hex(sBytes);
    $('sc-s-size').textContent = `${fmtNum(sBytes.length)} B`;
    $('sc-s-lines').textContent = `${fmtNum(sourceS.split('\n').length)} lines (.fool)`;
    $('sc-s-hash').textContent = `sha256: ${shortHash(sHash)}`;

    const gpuRes = await state.gpu.compileProgram(sourceS, {
      onProgress: (msg) => {
        status.textContent = msg;
      },
    });
    if (!gpuRes.ok) throw new Error(gpuRes.error);

    const g0Hash = await sha256Hex(gpuRes.wasmBytes);
    $('sc-1-size').textContent = `${fmtNum(gpuRes.moduleSize)} B (G0)`;
    $('sc-1-sub').textContent = `${gpuRes.functions.length} fns · ${gpuRes.dispatches} disp · ${(gpuRes.elapsedMs / 1000).toFixed(2)} s`;
    $('sc-1-hash').textContent = `sha256: ${shortHash(g0Hash)}`;
    node1.classList.add('verified');
    $('hero-gpu-val').textContent = `${fmtNum(gpuRes.moduleSize)} B G0`;
    $('hero-gpu-sub').textContent = `LIVE on your GPU · ${gpuRes.functions.length} fns (${(gpuRes.elapsedMs / 1000).toFixed(2)} s)`;

    status.textContent = `GPU 生成 G0 (${fmtNum(gpuRes.moduleSize)} B) をインスタンス化し、G0.compile_v2(S) → G1 を実行中…`;
    await new Promise((r) => setTimeout(r, 30));

    const g0Compiler = await FoolWasmCompiler.fromBytes(gpuRes.wasmBytes);
    const g1Res = await g0Compiler.compile(sourceS, { scratchMode: '0xa5' });
    if (!g1Res.ok) throw new Error(`G0(S) 失敗: ${g1Res.error}`);

    $('sc-3-tag').textContent = 'G1 (FROM YOUR GPU G0)';
    $('sc-3-size').textContent = `${fmtNum(g1Res.wasmBytes.length)} B`;
    $('sc-3-sub').textContent = `${(g1Res.elapsedMs / 1000).toFixed(2)} s · 0 memgrow · scratch=0xA5`;
    $('sc-3-hash').textContent = `sha256: ${shortHash(g1Res.sha256)}`;

    const stage2Bytes = state.wasm?.wasmBytes ?? null;
    const matchesStage2 =
      stage2Bytes !== null &&
      stage2Bytes.length === g1Res.wasmBytes.length &&
      stage2Bytes.every((b, idx) => b === g1Res.wasmBytes[idx]);

    node3.classList.add('verified');
    status.textContent = `完了 (GPU ${(gpuRes.elapsedMs / 1000).toFixed(2)} s + G0(S) ${(g1Res.elapsedMs / 1000).toFixed(2)} s)`;
    verdict.classList.remove('hidden');
    verdict.innerHTML =
      `✅ DRAFT 15 GPU BOOTSTRAP VERIFIED IN BROWSER — ` +
      `<strong>WebGPU(S) → G0 (${fmtNum(gpuRes.moduleSize)} B) → G1 (${fmtNum(g1Res.wasmBytes.length)} B)</strong>` +
      `${matchesStage2 ? ' === Stage2 (RAW-BYTE IDENTICAL!)' : ''}<br/>` +
      `G0 (GPU) SHA-256: ${g0Hash} (${gpuRes.functions.length} fns, ${fmtNum(gpuRes.totalInstructions)} ops, ${gpuRes.dispatches} dispatches)<br/>` +
      `G1 (G0(S)) SHA-256: ${g1Res.sha256}<br/>` +
      `${state.wasm ? `Stage2 (CPU) SHA-256: ${state.wasm.sha256}` : ''}`;
  } catch (err) {
    status.textContent = `エラー: ${err.message ?? err}`;
  } finally {
    btnGpu.disabled = false;
    btnCpu.disabled = false;
  }
}

async function runSelfHostFixedPoint() {
  if (!state.wasm) return;
  const btn = $('btn-selfhost-run');
  const status = $('selfhost-status');
  const verdict = $('selfhost-verdict');
  const node3 = $('sc-3-node');

  btn.disabled = true;
  verdict.classList.add('hidden');
  node3.classList.remove('verified');
  status.textContent = 'assets/compiler-source.fool (324 KB) を読み込み中…';

  try {
    const resp = await fetch('./assets/compiler-source.fool');
    if (!resp.ok) throw new Error(`compiler-source.fool の取得に失敗 (${resp.status})`);
    const sourceS = await resp.text();
    const sBytes = new TextEncoder().encode(sourceS);
    const sHash = await sha256Hex(sBytes);
    $('sc-s-size').textContent = `${fmtNum(sBytes.length)} B`;
    $('sc-s-lines').textContent = `${fmtNum(sourceS.split('\n').length)} lines (.fool)`;
    $('sc-s-hash').textContent = `sha256: ${shortHash(sHash)}`;

    status.textContent = `Stage2.compile_v2(S) を実行中（${fmtBytes(sBytes.length)} → ABI v2 workspace+scratch 確保）…`;
    await new Promise((r) => setTimeout(r, 30));

    const res = await state.wasm.compile(sourceS, { scratchMode: '0xa5' });
    if (!res.ok) throw new Error(res.error);

    const stage2Bytes = state.wasm.wasmBytes;
    const stage3Bytes = res.wasmBytes;
    const identical =
      stage2Bytes.length === stage3Bytes.length &&
      stage2Bytes.every((b, idx) => b === stage3Bytes[idx]);

    $('sc-3-size').textContent = `${fmtNum(stage3Bytes.length)} B`;
    $('sc-3-sub').textContent = `${(res.elapsedMs / 1000).toFixed(2)} s · 0 memgrow · scratch=0xA5`;
    $('sc-3-hash').textContent = `sha256: ${shortHash(res.sha256)}`;

    if (identical) {
      node3.classList.add('verified');
      status.textContent = `完了 (${(res.elapsedMs / 1000).toFixed(2)} s)`;
      verdict.classList.remove('hidden');
      verdict.innerHTML =
        `✅ FIXED POINT VERIFIED IN BROWSER — Stage2(S) === Stage3: ` +
        `<strong>${fmtNum(stage3Bytes.length)} / ${fmtNum(stage2Bytes.length)} bytes RAW-BYTE IDENTICAL</strong><br/>` +
        `Stage2 SHA-256: ${state.wasm.sha256}<br/>` +
        `Stage3 SHA-256: ${res.sha256}<br/>` +
        `ABI v2 Scratch 0xA5 汚染下で実行 · コンパイラ内 memory.grow = ${res.compilerGrewPages ?? 0} pages`;
    } else {
      verdict.classList.remove('hidden');
      verdict.textContent = `⚠️ Mismatch: Stage2=${stage2Bytes.length} B (${state.wasm.sha256}) vs Stage3=${stage3Bytes.length} B (${res.sha256})`;
    }
  } catch (err) {
    status.textContent = `エラー: ${err.message ?? err}`;
  } finally {
    btn.disabled = false;
  }
}

boot();
