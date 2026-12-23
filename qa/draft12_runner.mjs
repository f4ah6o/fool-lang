// Node/V8 adapter for Draft 12 independent QA (qa/draft12_independent.py).
//
// Reads one JSON request from stdin and writes one JSON response to stdout.
// It only instantiates a Wasm module, calls its exports and returns results;
// it performs no compilation, parsing, arithmetic or expected-value logic.
//
// Request:  {"wasm": "<base64>", "calls": [{"export": "name", "args": [..]}, ...]}
// Response: {"ok": true, "results": [{"ok": true, "value": u32} |
//                                     {"ok": false, "error": "..."}, ...]}
import fs from "node:fs";

function reply(obj) {
  process.stdout.write(JSON.stringify(obj));
}

try {
  const input = JSON.parse(fs.readFileSync(0, "utf8"));
  const bytes = Buffer.from(input.wasm, "base64");
  const mod = new WebAssembly.Module(bytes);
  const inst = new WebAssembly.Instance(mod, {});
  const ex = inst.exports;
  const results = [];
  for (const call of input.calls || []) {
    const fn = ex[call.export];
    if (typeof fn !== "function") {
      results.push({ ok: false, error: "missing export " + call.export });
      continue;
    }
    try {
      const value = fn(...(call.args || []));
      results.push({ ok: true, value: Number(value) >>> 0 });
    } catch (e) {
      results.push({ ok: false, error: String((e && e.message) || e) });
    }
  }
  reply({ ok: true, results });
} catch (e) {
  reply({ ok: false, error: String((e && e.stack) || e) });
}
