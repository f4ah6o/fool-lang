// Independent Wasm host for fool targets: Node's V8 WebAssembly engine.
// usage: node wasm_driver.mjs <module.wasm> <json xs> <export name>
import { readFileSync } from "node:fs";

const [wasmPath, xsJson, exportName] = process.argv.slice(2);
try {
  const bytes = readFileSync(wasmPath);
  if (!WebAssembly.validate(bytes)) {
    throw new Error("WebAssembly.validate rejected the module");
  }
  const module = new WebAssembly.Module(bytes);
  const instance = new WebAssembly.Instance(module, {});
  const fn = instance.exports[exportName];
  if (typeof fn !== "function") {
    throw new Error(`export ${JSON.stringify(exportName)} is not a function`);
  }
  const xs = JSON.parse(xsJson);
  const results = xs.map((x) => fn(x) >>> 0);
  process.stdout.write(JSON.stringify({ ok: true, results }));
} catch (err) {
  process.stdout.write(JSON.stringify({ ok: false, error: String(err && err.message ? err.message : err) }));
  process.exitCode = 1;
}
