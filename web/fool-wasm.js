// Browser minimal host for the Draft 10 fool compiler Wasm ABI.
// Direct browser port of bootstrap/host10.mjs (zero Node dependencies, zero language logic).

export const ERROR_NAMES = Object.freeze({
  1: 'syntax',
  2: 'type',
  3: 'name',
  4: 'integer_range',
  5: 'duplicate',
  6: 'control_flow',
  7: 'read_only_assignment',
});

export const ERROR_DESCRIPTIONS = Object.freeze({
  1: '構文エラー (syntax)',
  2: '型エラー (type)',
  3: '未定義の名前 (name)',
  4: 'u32 整数リテラル範囲外 (integer_range)',
  5: '重複宣言 (duplicate)',
  6: '制御フロー / 戻り値不足・再帰 (control_flow)',
  7: '読み取り専用変数への代入 (read_only_assignment)',
});

const REQUIRED_EXPORTS = Object.freeze([
  'compile',
  'result_len',
  'result_error',
  'result_position',
  'workspace_required',
]);

const PAGE_SIZE = 65536;
const ADDRESS_SPACE = 0x100000000;
const HEADER_BYTES = 32;
const INPUT_PTR = 0;
const ALIGN = 8;

const encoder = new TextEncoder();
const decoder = new TextDecoder('utf-8', { fatal: false });

export async function loadCompilerModule(wasmBytes) {
  const bytes = wasmBytes instanceof Uint8Array ? wasmBytes : new Uint8Array(wasmBytes);
  const module = await WebAssembly.compile(bytes);
  // Smoke-instantiate once to verify Draft 10 ABI exports.
  const instance = new WebAssembly.Instance(module, {});
  const exports = instance.exports;
  for (const name of REQUIRED_EXPORTS) {
    if (typeof exports[name] !== 'function') {
      throw new Error(`Compiler Wasm does not export function '${name}'`);
    }
  }
  if (!(exports.memory instanceof WebAssembly.Memory)) {
    throw new Error("Compiler Wasm does not export linear memory 'memory'");
  }
  return module;
}

function ensureMemory(memory, totalBytes) {
  const neededPages = Math.ceil(totalBytes / PAGE_SIZE);
  const currentPages = memory.buffer.byteLength / PAGE_SIZE;
  if (neededPages > currentPages) {
    const delta = neededPages - currentPages;
    const prev = memory.grow(delta);
    if (prev === -1) {
      throw new Error(`memory.grow(${delta}) failed while reserving ${totalBytes} bytes`);
    }
  }
  if (memory.buffer.byteLength < totalBytes) {
    throw new Error(`linear memory is ${memory.buffer.byteLength} bytes, ${totalBytes} needed`);
  }
}

export function byteOffsetToLineCol(sourceBytes, byteOffset) {
  const pos = Math.max(0, Math.min(byteOffset, sourceBytes.length));
  let line = 1;
  let lineStart = 0;
  for (let i = 0; i < pos; i += 1) {
    if (sourceBytes[i] === 10) {
      line += 1;
      lineStart = i + 1;
    }
  }
  let lineEnd = sourceBytes.length;
  for (let i = lineStart; i < sourceBytes.length; i += 1) {
    if (sourceBytes[i] === 10) {
      lineEnd = i;
      break;
    }
  }
  const snippet = decoder.decode(sourceBytes.subarray(lineStart, lineEnd));
  const column = pos - lineStart + 1;
  return { line, column, lineStart, lineEnd, snippet };
}

/**
 * Compile one UTF-8 fool source string using a fresh instance of the Draft 10 compiler module.
 * Using a fresh instance per compile keeps linear memory footprint bounded (see docs/DRAFT10-ABI.md).
 */
export function compileSource(compilerModule, sourceText, options = {}) {
  const t0 = performance.now();
  const instance = new WebAssembly.Instance(compilerModule, {});
  const v = instance.exports;
  const memory = v.memory;

  const inputData = typeof sourceText === 'string'
    ? encoder.encode(sourceText)
    : new Uint8Array(sourceText);
  const inputBytes = inputData.length;

  const requested = v.workspace_required(inputBytes) >>> 0;
  const capacity = options.capacity != null ? (options.capacity >>> 0) : requested;
  const workspacePtr = Math.ceil(inputBytes / ALIGN) * ALIGN;
  const total = workspacePtr + capacity;

  const base = {
    inputBytes,
    workspacePtr,
    workspaceRequired: requested,
    capacity,
  };

  if (total > ADDRESS_SPACE) {
    return {
      ...base,
      ok: false,
      status: null,
      errorName: 'workspace_too_large',
      message: `workspace (${total} bytes) exceeds 32-bit address space`,
      elapsedMs: performance.now() - t0,
    };
  }

  ensureMemory(memory, total);
  if (inputBytes > 0) {
    new Uint8Array(memory.buffer, INPUT_PTR, inputBytes).set(inputData);
  }

  const status = v.compile(INPUT_PTR, inputBytes, workspacePtr, capacity) >>> 0;
  const elapsedMs = performance.now() - t0;

  if (status === 0) {
    const length = v.result_len(workspacePtr) >>> 0;
    const start = workspacePtr + HEADER_BYTES;
    const binary = new Uint8Array(memory.buffer, start, length).slice();
    return {
      ...base,
      ok: true,
      status: 0,
      error: 0,
      errorName: null,
      position: 0,
      outputBytes: binary.length,
      binary,
      elapsedMs,
      memoryPages: memory.buffer.byteLength / PAGE_SIZE,
    };
  }

  if (status === 1) {
    const requiredBytes = capacity >= HEADER_BYTES ? (v.result_len(workspacePtr) >>> 0) : null;
    return {
      ...base,
      ok: false,
      status: 1,
      error: 0xffffffff,
      errorName: 'capacity',
      position: 0,
      requiredBytes,
      message: `workspace capacity ${capacity} too small (required: ${requiredBytes ?? 'unknown'})`,
      elapsedMs,
    };
  }

  if (status === 2) {
    const error = v.result_error(workspacePtr) >>> 0;
    const position = v.result_position(workspacePtr) >>> 0;
    const errorName = ERROR_NAMES[error] ?? 'unknown';
    const loc = byteOffsetToLineCol(inputData, position);
    return {
      ...base,
      ok: false,
      status: 2,
      error,
      errorName,
      errorDescription: ERROR_DESCRIPTIONS[error] ?? errorName,
      position,
      line: loc.line,
      column: loc.column,
      snippet: loc.snippet,
      message: `${errorName} error (code ${error}) at byte ${position} (line ${loc.line}, col ${loc.column})`,
      elapsedMs,
    };
  }

  return {
    ...base,
    ok: false,
    status,
    error: 0xffffffff,
    errorName: 'invalid_request',
    position: 0,
    message: `compiler returned status ${status}`,
    elapsedMs,
  };
}

/**
 * Instantiate and call an exported function on a compiled fool Wasm module.
 * Supports optional u32 array memory initialization for `[u32]` slice parameters.
 */
export async function runCompiledWasm(wasmBytes, funcName, rawArgs = [], memoryWrites = []) {
  const bytes = wasmBytes instanceof Uint8Array ? wasmBytes : new Uint8Array(wasmBytes);
  const t0 = performance.now();
  const { instance } = await WebAssembly.instantiate(bytes, {});
  const exports = instance.exports;
  const fn = exports[funcName];
  if (typeof fn !== 'function') {
    throw new Error(`Exported function '${funcName}' not found`);
  }

  if (memoryWrites.length > 0) {
    const memory = exports.memory || exports.$memory;
    if (!(memory instanceof WebAssembly.Memory)) {
      throw new Error('Wasm module does not export linear memory for [u32] arguments');
    }
    let maxEnd = 0;
    for (const w of memoryWrites) {
      maxEnd = Math.max(maxEnd, w.offset + w.values.length * 4);
    }
    ensureMemory(memory, maxEnd);
    const view = new DataView(memory.buffer);
    for (const w of memoryWrites) {
      for (let i = 0; i < w.values.length; i += 1) {
        view.setUint32(w.offset + i * 4, w.values[i] >>> 0, true);
      }
    }
  }

  const i32Args = rawArgs.map((v) => (v | 0));
  const rawResult = fn(...i32Args);
  const elapsedMs = performance.now() - t0;
  return {
    raw: rawResult,
    u32: rawResult >>> 0,
    elapsedMs,
  };
}

/**
 * Lightweight signature extractor for UI parameter controls.
 * Parses `fn name(a: u32, t: [u32], b: bool) -> u32|bool` from source comments-stripped text.
 */
export function parseFunctionSignatures(sourceText) {
  const stripped = sourceText.replace(/\/\/[^\n]*/g, '');
  const regex = /\bfn\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]*)\)\s*->\s*(u32|bool)/g;
  const map = new Map();
  let match;
  while ((match = regex.exec(stripped)) !== null) {
    const name = match[1];
    const paramsText = match[2].trim();
    const returnType = match[3];
    const params = [];
    if (paramsText.length > 0) {
      for (const part of paramsText.split(',')) {
        const trimmed = part.trim();
        if (!trimmed) continue;
        const m = /^([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(\[\s*u32\s*\]|u32|bool)$/.exec(trimmed);
        if (m) {
          params.push({
            name: m[1],
            type: m[2].replace(/\s+/g, ''),
          });
        }
      }
    }
    map.set(name, { name, params, returnType });
  }
  return map;
}

export async function sha256Hex(data) {
  const bytes = data instanceof Uint8Array ? data : new Uint8Array(data);
  if (globalThis.crypto && globalThis.crypto.subtle) {
    const digest = await globalThis.crypto.subtle.digest('SHA-256', bytes);
    return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('');
  }
  return sha256FallbackHex(bytes);
}

// Pure JS SHA-256 fallback for non-HTTPS local preview origins where crypto.subtle is unavailable.
function sha256FallbackHex(bytes) {
  const K = new Uint32Array([
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ]);
  const H = new Uint32Array([
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
    0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
  ]);
  const bitLen = bytes.length * 8;
  const padLen = ((bytes.length + 9 + 63) & ~63);
  const buf = new Uint8Array(padLen);
  buf.set(bytes);
  buf[bytes.length] = 0x80;
  const dv = new DataView(buf.buffer);
  dv.setUint32(padLen - 8, Math.floor(bitLen / 0x100000000), false);
  dv.setUint32(padLen - 4, bitLen >>> 0, false);

  const W = new Uint32Array(64);
  const rotr = (x, n) => (x >>> n) | (x << (32 - n));
  for (let off = 0; off < padLen; off += 64) {
    for (let i = 0; i < 16; i += 1) W[i] = dv.getUint32(off + i * 4, false);
    for (let i = 16; i < 64; i += 1) {
      const s0 = rotr(W[i - 15], 7) ^ rotr(W[i - 15], 18) ^ (W[i - 15] >>> 3);
      const s1 = rotr(W[i - 2], 17) ^ rotr(W[i - 2], 19) ^ (W[i - 2] >>> 10);
      W[i] = (W[i - 16] + s0 + W[i - 7] + s1) >>> 0;
    }
    let [a, b, c, d, e, f, g, h] = H;
    for (let i = 0; i < 64; i += 1) {
      const S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
      const ch = (e & f) ^ (~e & g);
      const t1 = (h + S1 + ch + K[i] + W[i]) >>> 0;
      const S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
      const maj = (a & b) ^ (a & c) ^ (b & c);
      const t2 = (S0 + maj) >>> 0;
      h = g; g = f; f = e; e = (d + t1) >>> 0;
      d = c; c = b; b = a; a = (t1 + t2) >>> 0;
    }
    H[0] = (H[0] + a) >>> 0; H[1] = (H[1] + b) >>> 0;
    H[2] = (H[2] + c) >>> 0; H[3] = (H[3] + d) >>> 0;
    H[4] = (H[4] + e) >>> 0; H[5] = (H[5] + f) >>> 0;
    H[6] = (H[6] + g) >>> 0; H[7] = (H[7] + h) >>> 0;
  }
  return Array.from(H, (w) => w.toString(16).padStart(8, '0')).join('');
}
