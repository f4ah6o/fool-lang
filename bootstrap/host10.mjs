#!/usr/bin/env node
// Minimal launcher: bytes in, bytes out, nothing else (Draft 11 ABI v2).
//
// This file is intentionally self-contained (Node built-ins only) so that it
// can be copied next to a compiler Wasm and an unmodified source into an
// otherwise empty directory.  It performs no tokenization, parsing, type
// checking, scoping, operator lookup, instruction selection, section assembly
// or linking.  Its whole job is:
//
//   1. ask the compiler for its workspace and scratch sizes and lay the input,
//      workspace and scratch out as three disjoint regions of linear memory,
//   2. grow linear memory BEFORE the call if the high-water mark is not yet
//      covered, and never while a compile call is running,
//   3. copy the UTF-8 source bytes into the input region at address 0,
//   4. call compile_v2(input_ptr, input_len, workspace_ptr, capacity,
//      scratch_ptr, scratch_len),
//   5. copy the status / result_len / result_error / result_position and the
//      output bytes out of memory (re-reading memory.buffer after the call),
//   6. print the result, or an error message.
//
// The compiler exports it knows are compile_v2, scratch_required,
// workspace_required, result_len, result_error, result_position and the
// exported `memory` (docs/DRAFT11-ABI.md).  The legacy `compile` export is
// neither required nor called.  A module without the v2 exports is rejected.
//
// Region layout (byte addresses in the compiler's linear memory):
//
//   input      [0, input_len)                         at INPUT_PTR = 0
//   workspace  [workspace_ptr, workspace_ptr + capacity)
//   scratch    [scratch_ptr, scratch_ptr + scratch_len)
//
//   workspace_ptr = align8(input_len)
//   scratch_ptr   = align8(workspace_ptr + capacity)
//
// All three are disjoint by construction (align8 never moves a base below the
// previous region's end).  Bases depend only on the current call's sizes, so a
// later, larger call simply moves the later regions further up; every address
// used by the current call is computed before any memory.grow.  The instance
// keeps its linear memory at the high-water mark of all calls made so far: a
// call that fits the pages already present does not call memory.grow at all.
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
// from a previous compile is read: each case lays out, calls, copies its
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

// Draft 11 ABI v2.  The legacy `compile` (v1) export is not used.
const REQUIRED_EXPORTS = Object.freeze([
  'compile_v2',
  'scratch_required',
  'workspace_required',
  'result_len',
  'result_error',
  'result_position',
]);

const PAGE_SIZE = 65536;
const ADDRESS_SPACE = 0x100000000; // 2^32 bytes; valid addresses are 0..2^32-1
const HEADER_BYTES = 32;
const INPUT_PTR = 0;
const ALIGN = 8;
const SENTINEL = 0xffffffff; // size query result for over-limit lengths
const MAX_SOURCE_BYTES = 4194304; // MAX_SOURCE_BYTES in bootstrap/driver.fool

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

function alignUp(value) {
  return Math.ceil(value / ALIGN) * ALIGN;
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
      throw new LauncherError(
        'missing_export',
        `compiler Wasm does not export function '${name}' (ABI v2: compile_v2/scratch_required/workspace_required)`,
      );
    }
  }
  if (!(exports.memory instanceof WebAssembly.Memory)) {
    throw new LauncherError('missing_memory', "compiler Wasm does not export a linear memory named 'memory'");
  }
  return { exports, memory: exports.memory };
}

// Grow linear memory before the call, never during it.  A total already
// covered by the current pages does not call memory.grow at all (the instance
// keeps its high-water mark across calls).  Returns nothing; the caller
// re-reads memory.buffer after every compiler call.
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

// Query an exported size function.  The sentinel 0xffffffff is not a size:
// it is the compiler's way of reporting that the length is over the limit.
function querySize(v, name, inputBytes) {
  let value;
  try {
    value = v[name](inputBytes) >>> 0;
  } catch (error) {
    throw new LauncherError(`${name}_trapped`, `${name} trapped: ${messageOf(error)}`);
  }
  if (value === SENTINEL) {
    throw new LauncherError(
      'size_over_limit',
      `${name}(${inputBytes}) returned the sentinel 0xffffffff: input length ${inputBytes} is over the compiler limit of ${MAX_SOURCE_BYTES} bytes`,
    );
  }
  return value;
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

  const base = {
    abi_version: 2,
    input_ptr: INPUT_PTR,
    input_bytes: inputBytes,
    capacity: null,
    workspace_required: null,
    workspace_ptr: null,
    scratch_required: null,
    scratch_ptr: null,
    scratch_len: null,
    memory_before: memory.buffer.byteLength,
    memory_after: memory.buffer.byteLength,
  };

  const call = (name, ...args) => {
    try {
      return v[name](...args) >>> 0;
    } catch (error) {
      throw new LauncherError(`${name}_trapped`, `${name} trapped: ${messageOf(error)}`);
    }
  };

  try {
    // Ask the compiler for both sizes before touching memory or calling it.
    const requested = querySize(v, 'workspace_required', inputBytes);
    const scratchRequired = querySize(v, 'scratch_required', inputBytes);
    const capacity = capacityOverride === null ? requested : capacityOverride;
    base.capacity = capacity;
    base.workspace_required = requested;
    base.scratch_required = scratchRequired;
    base.scratch_len = scratchRequired;

    // Disjoint regions in ascending address order: input at 0, then the
    // workspace, then scratch.  Every base is an 8-byte multiple.
    const workspacePtr = alignUp(inputBytes);
    const scratchPtr = alignUp(workspacePtr + capacity);
    const total = scratchPtr + scratchRequired;
    base.workspace_ptr = workspacePtr;
    base.scratch_ptr = scratchPtr;
    if (total > ADDRESS_SPACE || total >= SENTINEL) {
      // 0xffffffff is reserved as the "over limit" sentinel in the ABI, so a
      // layout ending exactly at it is refused as well.
      throw new LauncherError(
        'layout_too_large',
        `input ${inputBytes} + workspace ${capacity} + scratch ${scratchRequired} bytes do not fit the 32-bit address space`,
      );
    }
    // Grow BEFORE the call if (and only if) the high-water mark is not yet
    // covered; never while compile_v2 is running.
    ensureMemory(memory, total);
    base.memory_before = memory.buffer.byteLength;
    // Re-read memory.buffer after any growth before writing the input.
    if (inputBytes > 0) {
      new Uint8Array(memory.buffer, INPUT_PTR, inputBytes).set(bytes);
    }
    let status;
    try {
      status = v.compile_v2(INPUT_PTR, inputBytes, workspacePtr, capacity, scratchPtr, scratchRequired) >>> 0;
    } catch (error) {
      throw new LauncherError('compile_v2_trapped', `compile_v2 trapped: ${messageOf(error)}`);
    }
    // The compiler must not grow memory during a call: its scratch region is
    // the caller-provided one and the host only grows before the call.
    base.memory_after = memory.buffer.byteLength;
    if (base.memory_after !== base.memory_before) {
      throw new LauncherError(
        'unexpected_memory_growth',
        `compile_v2 changed linear memory from ${base.memory_before} to ${base.memory_after} bytes; the host owns memory growth`,
      );
    }

    switch (status) {
      case 0: {
        if (capacity < HEADER_BYTES) {
          throw new LauncherError(
            'result_exceeds_capacity',
            `compile_v2 returned 0 but capacity ${capacity} cannot even hold the ${HEADER_BYTES}-byte header`,
          );
        }
        const length = call('result_len', workspacePtr);
        if (length > capacity - HEADER_BYTES) {
          throw new LauncherError(
            'result_exceeds_capacity',
            `result_len ${length} exceeds the workspace payload capacity ${capacity - HEADER_BYTES}`,
          );
        }
        // Re-read memory.buffer after the call before reading the workspace.
        const buffer = memory.buffer;
        const start = workspacePtr + HEADER_BYTES;
        if (start + length > buffer.byteLength || start + length > scratchPtr) {
          throw new LauncherError(
            'result_out_of_memory',
            `result [${start}, ${start + length}) lies outside the workspace region (${buffer.byteLength} bytes of memory)`,
          );
        }
        // Copy immediately: the output is only valid until the next compile,
        // and this copy is what the next case cannot disturb.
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
          `compile_v2 returned status ${status}; expected one of 0 (success), 1 (capacity), 2 (rejected), 3 (invalid request)`,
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
  'options: --wasm FILE  compiler Wasm (Draft 11 ABI v2: compile_v2, scratch_required)',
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
