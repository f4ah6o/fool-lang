#!/usr/bin/env node
// Draft 10 minimal launcher: bytes in, bytes out, nothing else.
//
// This file is intentionally self-contained (Node built-ins only) so that it
// can be copied next to a compiler Wasm and an unmodified source into an
// otherwise empty directory.  It performs no tokenization, parsing, type
// checking, scoping, operator lookup, instruction selection, section assembly
// or linking.  Its whole job is:
//
//   1. allocate an input buffer and a workspace in the module's linear memory,
//   2. copy the UTF-8 source bytes into the input buffer,
//   3. call workspace_required and compile,
//   4. copy the status / result_len / result_error / result_position and the
//      output bytes out of memory,
//   5. print the result, or an error message.
//
// The only compiler exports it knows are the five functions in
// docs/DRAFT10-ABI.md plus the exported `memory`.
//
// Protocols
// ---------
// stdin JSON (no arguments):
//     echo '{"wasm":"<base64>","cases":[{"source":"..."}]}' | node host10.mjs
//   prints a JSON array with one result object per case.  A case may instead
//   carry `source_base64` (raw bytes) and may carry an explicit `capacity`
//   override (used to exercise the capacity-too-small path).  Compiler
//   failures are data (status 0..3); launcher-level failures for one case are
//   reported as `{"status":null,"host_error":"...","message":"..."}`.  A
//   malformed request or an unusable compiler Wasm is written to stderr and
//   exits with code 2.
//
// single file (CLI):
//     node host10.mjs --wasm compiler.wasm --source S --out out.wasm
//     node host10.mjs --wasm compiler.wasm --source S --json
//     node host10.mjs --wasm compiler.wasm --source - > out.wasm
//   `--source FILE` is read as raw bytes (`-` means stdin); the source is never
//   decoded or rewritten.  With `--out FILE` the binary is written on success
//   and the JSON result is printed to stdout.  Without `--out` the raw binary
//   goes to stdout (or the JSON result with `--json`).  Exit codes: 0 success,
//   1 compiler reported a failure (status 1/2/3) or a per-case launcher error,
//   2 usage / environment / compiler-Wasm error.
//
// One instance is created per invocation and reused for every case.  Nothing
// from a previous compile is read: each case allocates, calls, copies its
// output out of memory immediately, and only then moves on.

import { readFileSync, writeFileSync } from 'node:fs';

const ERROR_NAMES = Object.freeze({
  1: 'syntax',
  2: 'type',
  3: 'name',
  4: 'integer_range',
  5: 'duplicate',
  6: 'control_flow',
  7: 'read_only_assignment',
});

const REQUIRED_EXPORTS = Object.freeze([
  'compile',
  'result_len',
  'result_error',
  'result_position',
  'workspace_required',
]);

const PAGE_SIZE = 65536;
const ADDRESS_SPACE = 0x100000000; // 2^32 bytes; valid addresses are 0..2^32-1
const HEADER_BYTES = 32;
const INPUT_PTR = 0;
const ALIGN = 8;

class LauncherError extends Error {
  constructor(code, message) {
    super(message);
    this.code = code;
  }
}

function messageOf(error) {
  return error && error.message ? error.message : String(error);
}

function hostFailure(code, message) {
  return { status: null, ok: false, host_error: code, message };
}

// ---------------------------------------------------------------------------
// Compiler Wasm loading
// ---------------------------------------------------------------------------

function loadCompiler(wasmBytes) {
  let instance;
  try {
    const module = new WebAssembly.Module(wasmBytes);
    instance = new WebAssembly.Instance(module, {});
  } catch (error) {
    throw new LauncherError('instantiate_failed', `cannot instantiate compiler Wasm: ${messageOf(error)}`);
  }
  const exports = instance.exports;
  for (const name of REQUIRED_EXPORTS) {
    if (typeof exports[name] !== 'function') {
      throw new LauncherError('missing_export', `compiler Wasm does not export function '${name}'`);
    }
  }
  if (!(exports.memory instanceof WebAssembly.Memory)) {
    throw new LauncherError('missing_memory', "compiler Wasm does not export a linear memory named 'memory'");
  }
  return { exports, memory: exports.memory };
}

// Grow linear memory before the call, never during it.  Returns nothing; the
// caller re-reads memory.buffer after every compiler call.
function ensureMemory(memory, totalBytes) {
  const neededPages = Math.ceil(totalBytes / PAGE_SIZE);
  const currentPages = memory.buffer.byteLength / PAGE_SIZE;
  if (neededPages > currentPages) {
    const delta = neededPages - currentPages;
    let previous;
    try {
      previous = memory.grow(delta);
    } catch (error) {
      throw new LauncherError(
        'memory_grow_failed',
        `memory.grow(${delta}) failed while reserving ${totalBytes} bytes: ${messageOf(error)}`,
      );
    }
    if (previous === -1) {
      throw new LauncherError(
        'memory_grow_failed',
        `memory.grow(${delta}) could not reserve ${totalBytes} bytes (current ${memory.buffer.byteLength} bytes)`,
      );
    }
  }
  if (memory.buffer.byteLength < totalBytes) {
    throw new LauncherError(
      'memory_grow_failed',
      `linear memory is ${memory.buffer.byteLength} bytes, ${totalBytes} bytes are needed`,
    );
  }
}

// ---------------------------------------------------------------------------
// One compile
// ---------------------------------------------------------------------------

function prepareCase(rawCase) {
  if (rawCase === null || typeof rawCase !== 'object' || Array.isArray(rawCase)) {
    throw new LauncherError('invalid_case', 'case must be an object with a source or source_base64 field');
  }
  const hasSource = Object.hasOwn(rawCase, 'source');
  const hasBase64 = Object.hasOwn(rawCase, 'source_base64');
  if (hasSource === hasBase64) {
    throw new LauncherError('invalid_case', 'case must carry exactly one of source or source_base64');
  }
  let bytes;
  if (hasSource) {
    if (typeof rawCase.source !== 'string') {
      throw new LauncherError('invalid_case', 'source must be a string');
    }
    bytes = Buffer.from(rawCase.source, 'utf8');
  } else {
    const text = rawCase.source_base64;
    if (typeof text !== 'string' || text.length % 4 !== 0 || !/^[A-Za-z0-9+/]*={0,2}$/.test(text)) {
      throw new LauncherError('invalid_case', 'source_base64 must be valid base64');
    }
    bytes = Buffer.from(text, 'base64');
  }
  let capacity = null;
  if (rawCase.capacity !== undefined && rawCase.capacity !== null) {
    if (!Number.isInteger(rawCase.capacity) || rawCase.capacity < 0 || rawCase.capacity > 0xffffffff) {
      throw new LauncherError('invalid_case', 'capacity must be an integer in 0..4294967295');
    }
    capacity = rawCase.capacity;
  }
  return { bytes, capacity };
}

function runCase(environment, rawCase) {
  const { exports: v, memory } = environment;
  let prepared;
  try {
    prepared = prepareCase(rawCase);
  } catch (error) {
    if (error instanceof LauncherError) return hostFailure(error.code, error.message);
    return hostFailure('invalid_case', messageOf(error));
  }
  const { bytes, capacity: capacityOverride } = prepared;
  const inputBytes = bytes.length;

  let requested;
  try {
    requested = v.workspace_required(inputBytes) >>> 0;
  } catch (error) {
    return {
      capacity: null,
      input_bytes: inputBytes,
      ...hostFailure('workspace_required_trapped', `workspace_required trapped: ${messageOf(error)}`),
    };
  }
  const capacity = capacityOverride === null ? requested : capacityOverride;
  // The input occupies [0, inputBytes); the workspace starts at the next
  // 8-byte boundary so that it is 4-byte aligned and never overlaps the input.
  const workspacePtr = Math.ceil(inputBytes / ALIGN) * ALIGN;
  const total = workspacePtr + capacity;
  const base = {
    capacity,
    workspace_required: requested,
    workspace_ptr: workspacePtr,
    input_bytes: inputBytes,
  };

  const call = (name, ...args) => {
    try {
      return v[name](...args) >>> 0;
    } catch (error) {
      throw new LauncherError(`${name}_trapped`, `${name} trapped: ${messageOf(error)}`);
    }
  };

  try {
    if (total > ADDRESS_SPACE) {
      throw new LauncherError(
        'workspace_too_large',
        `workspace at ${workspacePtr} with capacity ${capacity} does not fit the 32-bit address space`,
      );
    }
    ensureMemory(memory, total);
    // Re-read memory.buffer after any growth.
    if (inputBytes > 0) {
      new Uint8Array(memory.buffer, INPUT_PTR, inputBytes).set(bytes);
    }
    let status;
    try {
      status = v.compile(INPUT_PTR, inputBytes, workspacePtr, capacity) >>> 0;
    } catch (error) {
      throw new LauncherError('compile_trapped', `compile trapped: ${messageOf(error)}`);
    }

    switch (status) {
      case 0: {
        if (capacity < HEADER_BYTES) {
          throw new LauncherError(
            'result_exceeds_capacity',
            `compile returned 0 but capacity ${capacity} cannot even hold the ${HEADER_BYTES}-byte header`,
          );
        }
        const length = call('result_len', workspacePtr);
        if (length > capacity - HEADER_BYTES) {
          throw new LauncherError(
            'result_exceeds_capacity',
            `result_len ${length} exceeds the workspace payload capacity ${capacity - HEADER_BYTES}`,
          );
        }
        const buffer = memory.buffer;
        const start = workspacePtr + HEADER_BYTES;
        if (start + length > buffer.byteLength) {
          throw new LauncherError(
            'result_out_of_memory',
            `result [${start}, ${start + length}) lies outside linear memory (${buffer.byteLength} bytes)`,
          );
        }
        // Copy immediately: the output is only valid until the next compile or
        // memory growth, and this copy is what the next case cannot disturb.
        const output = Buffer.from(new Uint8Array(buffer, start, length));
        return {
          ...base,
          status: 0,
          ok: true,
          error: 0,
          error_name: null,
          position: 0,
          bytes: output.length,
          binary: output.toString('base64'),
        };
      }
      case 1: {
        // The header is only defined when capacity >= 32.
        let requiredBytes = null;
        let error = 0xffffffff;
        let position = 0;
        if (capacity >= HEADER_BYTES) {
          requiredBytes = call('result_len', workspacePtr);
          error = call('result_error', workspacePtr);
          position = call('result_position', workspacePtr);
        }
        return {
          ...base,
          status: 1,
          ok: false,
          error,
          error_name: 'capacity',
          position,
          required_bytes: requiredBytes,
          message:
            `workspace capacity ${capacity} is too small; ` +
            (requiredBytes === null
              ? 'the required output length is unknown because capacity < 32'
              : `required output length is ${requiredBytes} bytes`),
        };
      }
      case 2: {
        const error = call('result_error', workspacePtr);
        const position = call('result_position', workspacePtr);
        const errorName = ERROR_NAMES[error] ?? 'unknown';
        return {
          ...base,
          status: 2,
          ok: false,
          error,
          error_name: errorName,
          position,
          message: `${errorName} error (code ${error}) at byte ${position}`,
        };
      }
      case 3:
        return {
          ...base,
          status: 3,
          ok: false,
          error: 0xffffffff,
          error_name: 'invalid_request',
          position: 0,
          message: 'compiler rejected the request as invalid',
        };
      default:
        throw new LauncherError(
          'unexpected_status',
          `compile returned status ${status}; expected one of 0 (success), 1 (capacity), 2 (rejected), 3 (invalid request)`,
        );
    }
  } catch (error) {
    if (error instanceof LauncherError) return { ...base, ...hostFailure(error.code, error.message) };
    return { ...base, ...hostFailure('launcher_error', messageOf(error)) };
  }
}

function runCases(environment, cases) {
  // One instance, one pass; a failure in one case does not hide the others.
  return cases.map((rawCase) => runCase(environment, rawCase));
}

// ---------------------------------------------------------------------------
// CLI / protocol plumbing (no language processing)
// ---------------------------------------------------------------------------

class UsageError extends Error {}

function parseCapacity(text) {
  if (!/^(?:0|[1-9][0-9]*|0x[0-9a-fA-F]+)$/.test(text)) {
    throw new UsageError(`--capacity expects a non-negative integer, got ${JSON.stringify(text)}`);
  }
  const value = Number(text);
  if (!Number.isSafeInteger(value) || value > 0xffffffff) {
    throw new UsageError(`--capacity must be in 0..4294967295, got ${text}`);
  }
  return value;
}

function parseArguments(argv) {
  const options = { wasm: null, source: null, out: null, capacity: null, json: false, help: false };
  let sawCliFlag = false;
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    const value = () => {
      if (i + 1 >= argv.length) throw new UsageError(`${arg} requires a value`);
      i += 1;
      return argv[i];
    };
    switch (arg) {
      case '--wasm':
        options.wasm = value();
        sawCliFlag = true;
        break;
      case '--source':
        options.source = value();
        sawCliFlag = true;
        break;
      case '--out':
        options.out = value();
        sawCliFlag = true;
        break;
      case '--capacity':
        options.capacity = parseCapacity(value());
        sawCliFlag = true;
        break;
      case '--json':
        options.json = true;
        sawCliFlag = true;
        break;
      case '--help':
      case '-h':
        options.help = true;
        break;
      default:
        throw new UsageError(`unknown argument ${JSON.stringify(arg)}`);
    }
  }
  if (options.help) return { mode: 'help' };
  if (!sawCliFlag) return { mode: 'protocol' };
  if (options.wasm === null || options.source === null) {
    throw new UsageError('--wasm FILE and --source FILE are required together (or pass no arguments to use stdin JSON)');
  }
  return { mode: 'cli', ...options };
}

const USAGE = [
  'usage:',
  '  node host10.mjs < request.json          # {"wasm": base64, "cases": [{"source": ...}]}',
  '  node host10.mjs --wasm compiler.wasm --source S --out out.wasm',
  '  node host10.mjs --wasm compiler.wasm --source S --json',
  '  node host10.mjs --wasm compiler.wasm --source - > out.wasm',
  '',
  'options: --wasm FILE  compiler Wasm (Draft 10 ABI)',
  '         --source FILE  raw source bytes; "-" reads stdin',
  '         --out FILE     write the compiled binary on success',
  '         --capacity N   override workspace_required(input_len) for this call',
  '         --json         print the JSON result instead of raw binary (without --out)',
  'exit codes: 0 success, 1 compile failure / per-case launcher error, 2 usage or Wasm error',
].join('\n');

function readStdinText() {
  return readFileSync(0, 'utf8');
}

function readStdinBytes() {
  return readFileSync(0);
}

function runProtocol() {
  let request;
  try {
    request = JSON.parse(readStdinText());
  } catch (error) {
    process.stderr.write(`host10: invalid JSON request on stdin: ${messageOf(error)}\n`);
    return 2;
  }
  if (request === null || typeof request !== 'object' || Array.isArray(request)) {
    process.stderr.write('host10: request must be a JSON object {wasm, cases}\n');
    return 2;
  }
  if (typeof request.wasm !== 'string') {
    process.stderr.write("host10: request.wasm must be a base64 string\n");
    return 2;
  }
  if (!Array.isArray(request.cases)) {
    process.stderr.write('host10: request.cases must be an array\n');
    return 2;
  }
  if (request.wasm.length % 4 !== 0 || !/^[A-Za-z0-9+/]*={0,2}$/.test(request.wasm)) {
    process.stderr.write('host10: request.wasm is not valid base64\n');
    return 2;
  }
  let environment;
  try {
    environment = loadCompiler(Buffer.from(request.wasm, 'base64'));
  } catch (error) {
    process.stderr.write(`host10: ${messageOf(error)}\n`);
    return 2;
  }
  const results = runCases(environment, request.cases);
  process.stdout.write(`${JSON.stringify(results)}\n`);
  return 0;
}

function describeFailure(result) {
  if (result.status === null) return `host error ${result.host_error}: ${result.message}`;
  return result.message ?? `compile failed with status ${result.status}`;
}

function runCli(options) {
  let wasmBytes;
  let sourceBytes;
  try {
    wasmBytes = readFileSync(options.wasm);
  } catch (error) {
    process.stderr.write(`host10: cannot read compiler Wasm ${JSON.stringify(options.wasm)}: ${messageOf(error)}\n`);
    return 2;
  }
  try {
    sourceBytes = options.source === '-' ? readStdinBytes() : readFileSync(options.source);
  } catch (error) {
    process.stderr.write(`host10: cannot read source ${JSON.stringify(options.source)}: ${messageOf(error)}\n`);
    return 2;
  }
  let environment;
  try {
    environment = loadCompiler(wasmBytes);
  } catch (error) {
    process.stderr.write(`host10: ${messageOf(error)}\n`);
    return 2;
  }
  const rawCase = { source_base64: sourceBytes.toString('base64') };
  if (options.capacity !== null) rawCase.capacity = options.capacity;
  const result = runCase(environment, rawCase);
  if (result.status !== 0) {
    // With --json (and no --out) the machine-readable result still goes to
    // stdout; the human-readable diagnostic goes to stderr.
    if (options.json && options.out === null) {
      process.stdout.write(`${JSON.stringify(result)}\n`);
    }
    process.stderr.write(`host10: ${describeFailure(result)}\n`);
    return result.status === null ? 2 : 1;
  }
  const binary = Buffer.from(result.binary, 'base64');
  if (options.out !== null) {
    try {
      writeFileSync(options.out, binary);
    } catch (error) {
      process.stderr.write(`host10: cannot write output ${JSON.stringify(options.out)}: ${messageOf(error)}\n`);
      return 2;
    }
    process.stdout.write(`${JSON.stringify(result)}\n`);
    return 0;
  }
  if (options.json) {
    process.stdout.write(`${JSON.stringify(result)}\n`);
    return 0;
  }
  process.stdout.write(binary);
  return 0;
}

async function main(argv) {
  let options;
  try {
    options = parseArguments(argv);
  } catch (error) {
    if (error instanceof UsageError) {
      process.stderr.write(`host10: ${error.message}\n${USAGE}\n`);
      return 2;
    }
    throw error;
  }
  if (options.mode === 'help') {
    process.stdout.write(`${USAGE}\n`);
    return 0;
  }
  if (options.mode === 'protocol') return runProtocol();
  return runCli(options);
}

main(process.argv.slice(2)).then(
  (code) => {
    process.exitCode = code;
  },
  (error) => {
    process.stderr.write(`host10: ${messageOf(error)}\n`);
    process.exitCode = 2;
  },
);
