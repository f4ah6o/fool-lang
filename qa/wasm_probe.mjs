// Independent QA Wasm executor: uses only Node's built-in WebAssembly engine.
// Usage: node wasm_probe.mjs <module.wasm> <exportName> '<json list of arg lists>'
import fs from "node:fs";

const [wasmPath, exportName, argsJson] = process.argv.slice(2);
if (!wasmPath || !exportName || argsJson === undefined) {
  console.error("usage: wasm_probe.mjs <module.wasm> <exportName> <json args>");
  process.exit(2);
}
const bytes = fs.readFileSync(wasmPath);
const { instance } = await WebAssembly.instantiate(bytes, {});
const fn = instance.exports[exportName];
if (typeof fn !== "function") {
  console.error("export not callable: " + exportName + "; exports=" + Object.keys(instance.exports).join(","));
  process.exit(3);
}
const calls = JSON.parse(argsJson);
const results = calls.map((args) => fn(...args) >>> 0);
console.log(JSON.stringify(results));
