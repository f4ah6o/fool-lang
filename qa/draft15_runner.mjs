#!/usr/bin/env node
/**
 * Draft 15 / 16 independent Wasm execution runner (Node.js).
 * Supports:
 *   --mode inspect   --wasm <path>
 *   --mode wasm72    --wasm <path>
 *   --mode module116 --wasm <path>
 *   --mode mem       --wasm <path>
 *   --mode shadow    --wasm <path>
 *   --mode call1     --wasm <path> --fn <name> --arg <u32>
 *   --mode calln     --wasm <path> --fn <name> --args <a,b,...>
 *   --mode unseen    --wasm <path> --case <arith_loop|mem_and_calls|bool_branch>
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

function runModule116Cases(exportsObj) {
  // Ensure enough memory for source + token arrays (at least 4 pages = 256 KiB).
  const curPages = exportsObj.memory.buffer.byteLength / 65536;
  if (curPages < 4) {
    exportsObj.memory.grow(4 - curPages);
  }
  const cases = [
    ['single_valid', 'fn f(x: u32) -> u32 { return x + 1 }'],
    ['multi_u32_valid', 'fn a(x: u32) -> u32 { return b(x) }\nfn b(y: u32) -> u32 { return y + 1 }'],
    ['multi_forward_ref', 'fn a(x: u32) -> u32 { return b(x) }\nfn b(y: u32) -> bool { return y == 0 }'],
    ['duplicate_name', 'fn f(x: u32) -> u32 { return x }\nfn f(y: u32) -> u32 { return y }'],
    ['reserved_memory', 'fn memory(x: u32) -> u32 { return x }'],
    ['undefined_call', 'fn f(x: u32) -> u32 { return nope(x) }'],
    ['direct_recursion', 'fn f(x: u32) -> u32 { return f(x) }'],
    ['bad_header', 'fn (x: u32) -> u32 { return x }'],
    ['empty_input', ''],
  ];

  const out = {};
  for (const [name, src] of cases) {
    const dv = new DataView(exportsObj.memory.buffer);
    const enc = Buffer.from(src, 'utf8');
    const sBase = 4096;
    const sLen = enc.length;
    for (let i = 0; i < sLen; i++) {
      dv.setUint32(sBase + i * 4, enc[i], true);
    }

    // Tokenize using the same instance's lexer exports (resume_at, token_end, token_kind)
    const aArr = [];
    const bArr = [];
    const tArr = [];
    let pos = 0;
    while (pos < sLen) {
      const start = exportsObj.resume_at(sBase, sLen, pos) >>> 0;
      if (start >= sLen) break;
      const end = exportsObj.token_end(sBase, sLen, start) >>> 0;
      if (end === 0) {
        pos = start + 1;
        continue;
      }
      const sym = exportsObj.symbol(sBase, sLen, start, end) >>> 0;
      aArr.push(start);
      bArr.push(end);
      tArr.push(sym);
      pos = end > start ? end : start + 1;
    }

    const nTok = tArr.length;
    const aBase = 32768;
    const bBase = 65536;
    const tBase = 98304;
    const namesBase = 131072;
    for (let i = 0; i < nTok; i++) {
      dv.setUint32(aBase + i * 4, aArr[i], true);
      dv.setUint32(bBase + i * 4, bArr[i], true);
      dv.setUint32(tBase + i * 4, tArr[i], true);
    }

    const dcount = exportsObj.decl_count(tBase, nTok) >>> 0;
    const nameToks = [];
    const paramCounts = [];
    const retTypes = [];
    const param0Types = [];
    for (let d = 0; d < dcount; d++) {
      const nt = exportsObj.decl_name(tBase, nTok, d) >>> 0;
      nameToks.push(nt);
      dv.setUint32(namesBase + d * 4, nt, true);
      const pc = exportsObj.decl_param_count(tBase, nTok, d) >>> 0;
      paramCounts.push(pc);
      retTypes.push(exportsObj.decl_ret_type(tBase, nTok, d) >>> 0);
      if (pc > 0) {
        param0Types.push(exportsObj.decl_param_type(tBase, nTok, d, 0) >>> 0);
      }
    }

    const hdrErr = exportsObj.header_error(sBase, sLen, aBase, nTok, bBase, nTok, tBase, nTok, 0) >>> 0;
    const namErr = hdrErr === 0
      ? (exportsObj.names_error(sBase, sLen, aBase, nTok, bBase, nTok, tBase, nTok, 0) >>> 0)
      : 0;
    const calErr = (hdrErr === 0 && namErr === 0)
      ? (exportsObj.calls_error(sBase, sLen, aBase, nTok, bBase, nTok, tBase, nTok, namesBase, dcount, 0) >>> 0)
      : 0;
    const hasCall = exportsObj.has_call(tBase, nTok) >>> 0;
    const isMem0 = dcount > 0 && nameToks[0] < nTok
      ? (exportsObj.name_is_memory(sBase, sLen, aBase, nTok, bBase, nTok, nameToks[0]) >>> 0)
      : 0;
    const reaches01 = dcount >= 2
      ? (exportsObj.reaches(sBase, sLen, aBase, nTok, bBase, nTok, tBase, nTok, namesBase, dcount, 0, 1) >>> 0)
      : 0;
    const reaches10 = dcount >= 2
      ? (exportsObj.reaches(sBase, sLen, aBase, nTok, bBase, nTok, tBase, nTok, namesBase, dcount, 1, 0) >>> 0)
      : 0;
    const reaches00 = dcount >= 1 && hdrErr === 0 && namErr === 0
      ? (exportsObj.reaches(sBase, sLen, aBase, nTok, bBase, nTok, tBase, nTok, namesBase, dcount, 0, 0) >>> 0)
      : 0;

    out[name] = {
      tokens: nTok,
      decl_count: dcount,
      param_counts: paramCounts,
      ret_types: retTypes,
      param0_types: param0Types,
      header_error: hdrErr,
      names_error: namErr,
      calls_error: calErr,
      has_call: hasCall,
      is_memory_0: isMem0,
      reaches_0_1: reaches01,
      reaches_1_0: reaches10,
      reaches_0_0: reaches00,
    };
  }
  return out;
}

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
} else if (mode === 'module116') {
  result = runModule116Cases(ex);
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
} else if (mode === 'calln') {
  const fn = args.fn;
  const rawArgs = (args.args ?? '').trim();
  const callArgs = rawArgs === '' ? [] : rawArgs.split(',').map((v) => Number(v));
  if (typeof ex[fn] !== 'function') {
    console.error(`missing export function: ${fn}`);
    process.exit(3);
  }
  try {
    result = { fn, args: callArgs, trapped: false, value: ex[fn](...callArgs) >>> 0 };
  } catch (err) {
    result = { fn, args: callArgs, trapped: true, error: String(err) };
  }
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
