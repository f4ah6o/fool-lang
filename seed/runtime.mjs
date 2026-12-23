// Real WebAssembly execution helper for the Seed API.
// Reads one JSON request from stdin and writes one JSON response to stdout.
// Uses Node's V8 WebAssembly engine; no Wasm is interpreted by Python here.
import fs from "node:fs";

function fail(message) {
  process.stdout.write(JSON.stringify({ ok: false, error: String(message) }));
  process.exit(0);
}

function instantiate(b64) {
  const bytes = Buffer.from(b64, "base64");
  const mod = new WebAssembly.Module(bytes);
  const inst = new WebAssembly.Instance(mod, {});
  return inst;
}

function writeMemory(inst, spec) {
  if (!spec) return;
  const mem = inst.exports.memory;
  if (!(mem instanceof WebAssembly.Memory)) {
    throw new Error("module does not export memory");
  }
  const offset = spec.offset === undefined ? 0 : spec.offset;
  const values = spec.u32 || spec.values || [];
  if (!Number.isInteger(offset) || offset < 0) {
    throw new Error("memory offset must be a non-negative integer");
  }
  const need = offset + values.length * 4;
  if (mem.buffer.byteLength < need) {
    const pages = Math.ceil((need - mem.buffer.byteLength) / 65536);
    mem.grow(pages);
  }
  const view = new DataView(mem.buffer);
  for (let i = 0; i < values.length; i++) {
    const v = values[i];
    if (!Number.isInteger(v) || v < 0 || v > 0xffffffff) {
      throw new Error("memory u32 value out of range at index " + i);
    }
    view.setUint32(offset + i * 4, v, true);
  }
}

// Evaluate the normalized expression tree. The host only walks the tree; every
// binary operator is computed by the rule's exported Wasm eval_ref function.
function evalTree(ex, root, x) {
  if (typeof ex.eval_ref !== "function") {
    throw new Error("module does not export eval_ref");
  }
  const values = [];
  const stack = [{ e: root, state: 0 }];
  while (stack.length > 0) {
    const frame = stack[stack.length - 1];
    const e = frame.e;
    if (!Array.isArray(e)) {
      throw new Error("malformed IR expression: expected array");
    }
    if (e[0] === "lit") {
      if (e.length !== 3 || typeof e[1] !== "number" || !Number.isInteger(e[2]) || e[2] < 0 || e[2] > 0xffffffff) {
        throw new Error("malformed IR literal");
      }
      values.push(e[2] >>> 0);
      stack.pop();
    } else if (e[0] === "arg") {
      if (e.length !== 3 || typeof e[1] !== "number" || e[2] !== 0) {
        throw new Error("malformed IR argument (only argument index 0 is supported)");
      }
      values.push(x >>> 0);
      stack.pop();
    } else {
      if (e.length !== 4 || typeof e[0] !== "number" || !Number.isInteger(e[0]) || typeof e[1] !== "number") {
        throw new Error("malformed IR binary node");
      }
      if (frame.state === 0) {
        frame.state = 1;
        stack.push({ e: e[2], state: 0 });
      } else if (frame.state === 1) {
        frame.state = 2;
        stack.push({ e: e[3], state: 0 });
      } else {
        const b = values.pop();
        const a = values.pop();
        if (a === undefined || b === undefined) {
          throw new Error("malformed IR expression");
        }
        const r = ex.eval_ref(e[0], a, b);
        if (typeof r !== "number") {
          throw new Error("eval_ref did not return a number");
        }
        values.push(r >>> 0);
        stack.pop();
      }
    }
  }
  if (values.length !== 1) {
    throw new Error("malformed IR expression");
  }
  return values[0];
}

function main() {
  let req;
  try {
    req = JSON.parse(fs.readFileSync(0, "utf8"));
  } catch (e) {
    fail("invalid runtime request: " + e);
  }
  try {
    const inst = instantiate(req.wasm);
    writeMemory(inst, req.memory);
    if (req.mode === "eval") {
      const x = req.x;
      if (!Number.isInteger(x) || x < 0 || x > 0xffffffff) {
        throw new Error("x must be a u32 integer");
      }
      const value = evalTree(inst.exports, req.body, x);
      process.stdout.write(JSON.stringify({ ok: true, value: value >>> 0 }));
      return;
    }
    const results = [];
    for (const call of req.calls || []) {
      try {
        const fn = inst.exports[call.export];
        if (typeof fn !== "function") {
          throw new Error("export '" + call.export + "' is not a function");
        }
        const args = call.args || [];
        for (const a of args) {
          if (!Number.isInteger(a)) throw new Error("call argument must be an integer");
        }
        results.push({ ok: true, value: fn(...args) });
      } catch (e) {
        results.push({ ok: false, error: String(e) });
      }
    }
    process.stdout.write(JSON.stringify({ ok: true, results: results }));
  } catch (e) {
    fail(e && e.stack ? e.message : String(e));
  }
}

main();
