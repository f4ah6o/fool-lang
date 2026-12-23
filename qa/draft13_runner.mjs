// Node/V8 driver for Draft 13 independent QA (qa/draft13_independent.py).
//
// Reads one JSON request from stdin and writes one JSON response to stdout.
// The driver performs NO lexical decisions.  It instantiates a Wasm module,
// writes [u32] inputs into the module's memory (byte address `base`, u32
// little-endian, length in ELEMENTS), calls exported functions with the CPU
// ABI (base byte address, element count, then the remaining arguments), and
// returns raw values.  The lexer loop below only calls GPU-generated exports:
//   resume_at(s, i) -> i'        skip whitespace / // comment, stop at LF/CR
//   token_end(s, i') -> 0 | e    exclusive end; 0 = whitespace or the second
//                                half of a two-byte operator
//   token_kind(s, i', e) -> k    with e = (i'+1 if token_end==0 else token_end)
//   decimal(s, i', e, false)     when k == 2 (number)
// A decimal error (value == 1) is recorded as such and is NOT interpreted here.
//
// Request:
//   {"wasm": "<base64>", "calls": [{"export": "name", "args": [..]}, ...]}
//   {"wasm": "<base64>", "memory": [{"base": <byte address>, "values": [u32..]}],
//    "buffer": {"base": <byte address>, "values": [u32..]},
//    "buffer_len": <u32 optional, defaults to values.length>,
//    "tokenize": {"i": <u32>}}
// Response: {"ok": true, "results": [...]} or {"ok": false, "error": "..."}
import fs from "node:fs";

const U32 = (v) => Number(v) >>> 0;
const PAGE = 65536;

function fail(message) {
  process.stdout.write(JSON.stringify({ ok: false, error: String(message) }));
}

function neededPages(bytes) {
  return Math.max(1, Math.ceil(bytes / PAGE));
}

try {
  const input = JSON.parse(fs.readFileSync(0, "utf8"));
  const bytes = Buffer.from(input.wasm, "base64");
  const mod = new WebAssembly.Module(bytes);
  const inst = new WebAssembly.Instance(mod, {});
  const ex = inst.exports;
  const mem = ex.memory;
  if (!(mem instanceof WebAssembly.Memory)) throw new Error("module exports no memory");

  // Optional raw memory initialisation (isolated / adjacent buffers, offset 0).
  let initialized = 0;
  for (const seg of input.memory || []) {
    const base = U32(seg.base);
    const values = seg.values || [];
    const end = base + values.length * 4;
    if (end > mem.buffer.byteLength) {
      const grow = neededPages(end) - mem.buffer.byteLength / PAGE;
      if (grow > 0) mem.grow(grow);
    }
    const dv = new DataView(mem.buffer);
    for (let k = 0; k < values.length; k++) dv.setUint32(base + k * 4, U32(values[k]), true);
    initialized = Math.max(initialized, end);
  }

  // Write the input buffer for [u32] parameters, at a byte address.
  let bufBase = 0;
  let bufLen = 0;
  if (input.buffer) {
    bufBase = U32(input.buffer.base);
    const values = input.buffer.values || [];
    bufLen = input.buffer_len === undefined ? values.length : U32(input.buffer_len);
    const end = bufBase + values.length * 4;
    if (end > mem.buffer.byteLength) {
      const grow = neededPages(end) - mem.buffer.byteLength / PAGE;
      if (grow > 0) mem.grow(grow);
    }
    const dv = new DataView(mem.buffer);
    for (let k = 0; k < values.length; k++) dv.setUint32(bufBase + k * 4, U32(values[k]), true);
  }

  const results = [];
  const call = (name, args) => {
    const fn = ex[name];
    if (typeof fn !== "function") return { ok: false, error: "missing export " + name };
    try {
      return { ok: true, value: U32(fn(...args.map(U32))) };
    } catch (e) {
      return { ok: false, error: String((e && e.message) || e) };
    }
  };

  for (const c of input.calls || []) results.push(call(c.export, c.args || []));

  // Token stream assembled strictly from exported functions.
  if (input.tokenize) {
    const start = U32(input.tokenize.i || 0);
    const stream = [];
    let progress = [];
    let i = start;
    let stopped = null;
    let error = null;
    const guard = Math.max(4, bufLen * 4 + 16);
    try {
      for (let steps = 0; ; steps++) {
        if (steps > guard) { error = "driver progress guard exceeded"; break; }
        // resume_at is defined for a valid index i < len(s); at i == len(s)
        // the stream is complete (both CPU baseline and GPU trap there).
        if (i >= bufLen) { stopped = { i, why: "end", steps }; break; }
        const r = call("resume_at", [bufBase, bufLen, i]);
        if (!r.ok) { error = "resume_at: " + r.error; break; }
        const i2 = r.value;
        progress.push({ i, after_resume: i2 });
        if (i2 < i) { error = "resume_at moved backwards"; break; }
        if (i2 >= bufLen) { stopped = { i: i2, why: "end", steps: progress.length }; break; }
        // Comment or whitespace skipped: the resume target must itself be a
        // token start or whitespace (re-checked through the exports).
        i = i2;
        const rEnd = call("token_end", [bufBase, bufLen, i]);
        if (!rEnd.ok) { error = "token_end: " + rEnd.error; break; }
        const te = rEnd.value;
        const e = te === 0 ? i + 1 : te;
        if (te !== 0 && te <= i) { error = "token_end did not advance"; break; }
        if (e > bufLen) { error = "token_end beyond length"; break; }
        const rKind = call("token_kind", [bufBase, bufLen, i, e]);
        if (!rKind.ok) { error = "token_kind: " + rKind.error; break; }
        const tok = { kind: rKind.value, start: i, end: e, token_end: te };
        if (tok.kind === 2) {
          const rDec = call("decimal", [bufBase, bufLen, i, e, 0]);
          if (!rDec.ok) { error = "decimal: " + rDec.error; break; }
          tok.value = rDec.value;
        }
        stream.push(tok);
        i = e;
      }
    } catch (e) {
      error = String((e && e.message) || e);
    }
    results.push({ stream, progress, stopped, error });
  }

  process.stdout.write(JSON.stringify({ ok: true, results, memory_bytes: mem.buffer.byteLength }));
} catch (e) {
  fail((e && e.stack) || e);
}
