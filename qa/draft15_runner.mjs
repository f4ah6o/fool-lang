#!/usr/bin/env node
/**
 * Draft 15 independent Wasm execution runner (Node.js).
 * Supports:
 *   --mode inspect --wasm <path>
 *   --mode wasm72  --wasm <path>
 *   --mode mem     --wasm <path>
 *   --mode shadow  --wasm <path>
 *   --mode call1   --wasm <path> --fn <name> --arg <u32>
 *   --mode unseen  --wasm <path> --case <arith_loop|mem_and_calls|bool_branch>
 */
import fs from 'node:fs';

function parseArgs(argv) {
  const out = {};
  for (let i = 2; i < argv.length; i++) {
    const k = argv[i];
    if (k.startsWith('--')) {
      out[k.slice(2)] = argv[++i];
    }
  }
  return out;
}

const args = parseArgs(process.argv);
const mode = args.mode;
const wasmPath = args.wasm;
if (!mode || !wasmPath) {
  console.error('usage: draft15_runner.mjs --mode <mode> --wasm <path>');
  process.exit(2);
}

const bytes = fs.readFileSync(wasmPath);
const { instance, module } = await WebAssembly.instantiate(bytes);
const ex = instance.exports;

let result;

if (mode === 'inspect') {
  const imports = WebAssembly.Module.imports(module).map((x) => ({
    module: x.module,
    name: x.name,
    kind: x.kind,
  }));
  const exports = WebAssembly.Module.exports(module).map((x) => ({
    name: x.name,
    kind: x.kind,
  }));
  result = {
    imports,
    exports,
    export_count: exports.length,
    func_export_count: exports.filter((e) => e.kind === 'function').length,
    has_memory: exports.some((e) => e.kind === 'memory' && e.name === 'memory'),
  };
} else if (mode === 'wasm72') {
  const dv = new DataView(ex.memory.buffer);
  dv.setUint32(1024, 102, true); // 'f'
  dv.setUint32(1100, 0x41, true); // i32.const
  dv.setUint32(1104, 42, true);
  const msz = ex.module_size(1024, 1, 1100, 2, 1);
  const mbytes = [];
  for (let i = 0; i < msz; i++) {
    mbytes.push(ex.module_byte(1024, 1, 1100, 2, 1, i));
  }
  const mini = await WebAssembly.instantiate(new Uint8Array(mbytes));
  result = {
    leb_u0: ex.leb_byte(300, 0, 0),
    leb_u1: ex.leb_byte(300, 1, 0),
    leb_s0: ex.leb_byte(42, 0, 1),
    ins1_sz: ex.ins_size(1),
    ins2_sz: ex.ins_size(2),
    ins3_sz: ex.ins_size(3),
    ins1_b0: ex.ins_byte(1, 42, 0),
    ins2_b0: ex.ins_byte(2, 0, 0),
    ins3_b0: ex.ins_byte(3, 0, 0),
    msz,
    mbytes,
    mini_f: mini.instance.exports.f(),
  };
} else if (mode === 'mem') {
  const wr32 = ex.write_read_32(64, 0xdeadbeef) >>> 0;
  const wr8_trunc = ex.write_read_8(128, 0x1ab) >>> 0;
  const le = ex.test_le(256) >>> 0;
  const grow_prev = ex.grow_mem(1) >>> 0;
  const grow_after = ex.memory.buffer.byteLength;
  let oob_trapped = false;
  try {
    ex.write_read_32(grow_after + 1024, 1);
  } catch {
    oob_trapped = true;
  }
  result = { wr32, wr8_trunc, le, grow_prev, grow_after, oob_trapped };
} else if (mode === 'shadow') {
  result = {
    caller: ex.caller(64) >>> 0,
    direct: ex.mload8(6) >>> 0,
  };
} else if (mode === 'call1') {
  const fn = args.fn;
  const arg = Number(args.arg ?? 0);
  if (typeof ex[fn] !== 'function') {
    console.error(`missing export function: ${fn}`);
    process.exit(3);
  }
  result = { fn, arg, value: ex[fn](arg) >>> 0 };
} else if (mode === 'unseen') {
  const which = args.case;
  if (which === 'arith_loop') {
    result = { r: ex.sum_to(100) >>> 0 };
  } else if (which === 'mem_and_calls') {
    result = { r: ex.main(10) >>> 0 };
  } else if (which === 'bool_branch') {
    result = {
      a: ex.clamp(2, 5, 10) >>> 0,
      b: ex.clamp(7, 5, 10) >>> 0,
      c: ex.clamp(20, 5, 10) >>> 0,
    };
  } else {
    console.error(`unknown unseen case: ${which}`);
    process.exit(2);
  }
} else {
  console.error(`unknown mode: ${mode}`);
  process.exit(2);
}

console.log(JSON.stringify(result));
