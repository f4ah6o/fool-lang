"""Compile and run fool programs with the C0-built fool compiler (ABI v2).

Draft 12 (docs/DRAFT12-ABI.md) unifies the normal single-module path of this
module on compiler ABI v2:

* :func:`compiler` / :func:`compiler_source` build the Stage1 compiler S with
  Seed C0 (unchanged).
* :func:`run` compiles each source through ``bootstrap.abi`` (the minimal
  ``host10.mjs`` launcher) and, when the case asks for calls (``xs``),
  executes the returned Wasm with Node.  It never imports, reads or spawns the
  legacy ``bootstrap/host.mjs`` and never falls back to it.
* :func:`compile_source` / :func:`compile_many` are the compile-only forms.
* :func:`run_document` is the explicit compatibility path for the independent
  declaration contract (``document=True``): every top-level declaration is
  compiled as its own module.  It uses the legacy host as a declared tool and
  is never selected implicitly.
* :func:`run_legacy` is the explicit compatibility path for callers that need
  the old v0 token list, the expression-tree ``ir`` or the postorder ``post``.
  It is a comparison oracle only.
* :func:`compile_pure` / :func:`check_purity` implement the *experimental*,
  explicitly selected ``program`` capability profile of ADR section 13: the
  program is analysed at the resolved-call level of the emitted Wasm and is
  refused (status 2, ``error`` 8, ``error_name`` ``"purity"``) when a
  reachable function can reach a linear-memory primitive, directly or through
  user functions.  The default public ABI (``compile_v2``) is not changed.
"""
from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path
from typing import Any, Iterable, Mapping

from seed.api import compile_v0, load_rules, rules_source

HERE = Path(__file__).resolve().parent

# Error code added by the experimental purity profile only (docs/DRAFT12-ABI.md).
ERROR_PURITY = 8
ERROR_NAMES = {1: "syntax", 2: "type", 3: "name", 4: "integer_range", 5: "duplicate",
               6: "control_flow", 7: "read_only_assignment", ERROR_PURITY: "purity"}

# The five linear-memory primitives of C0 / S.  A call is classified by the
# resolved callee (the Wasm function the emitted `call` actually targets),
# never by the spelling of the name in the source.
PRIMITIVES = ("mload8", "mstore8", "mload32", "mstore32", "memgrow")

_CASE_KEYS = {"source", "source_base64", "xs", "capacity", "rules"}


def compiler_source(rules=None):
    parts = [rules_source(rules)]
    for name in ('lexer', 'parser', 'wasm', 'module', 'driver'):
        parts.append((HERE / f'{name}.fool').read_text(encoding='utf-8'))
    return '\n'.join(parts)


def compiler(rules=None):
    load_rules(rules)  # Reject ambiguous definitions before using v0 exports.
    return compile_v0(compiler_source(rules))


# ---------------------------------------------------------------------------
# ABI v2 (normal single-module path)
# ---------------------------------------------------------------------------


def _rule_key(rules) -> str:
    """Cache key of a rule argument (path, text or None)."""
    if rules is None:
        return ""
    if isinstance(rules, Path):
        return str(rules.resolve())
    text = str(rules)
    path = Path(text)
    return str(path.resolve()) if path.exists() else text


def _prepare_cases(cases, rules, *, allowed_keys=_CASE_KEYS):
    """Validate cases and split them into ABI v2 cases plus execution requests.

    A case is a source (``str``/``bytes``) or a mapping with ``source`` (or
    ``source_base64``), optional ``capacity``, optional ``rules`` and optional
    ``xs``.  ``xs`` uses the call descriptors of the old API: a bare value or
    a list of arguments calls the first declared function, a dict
    ``{"fn": name, "args": [...]}`` calls the named export.  A list of ``u32``
    values for a ``[u32]`` parameter is copied into the module's memory by the
    executor.  Returns ``(sources, abi_cases, calls, groups)`` where ``groups``
    maps a rule key to the indexes of the cases using it.
    """
    if isinstance(cases, (str, bytes, bytearray, memoryview)):
        raise TypeError("cases must be an iterable of cases, not one source")
    default_key = _rule_key(rules)
    abi_cases: list[dict[str, Any]] = []
    calls: list[list[Any]] = []
    groups: dict[str, list[int]] = {}
    for index, case in enumerate(cases):
        if isinstance(case, (str, bytes, bytearray, memoryview)):
            case = {"source": case}
        if not isinstance(case, Mapping):
            raise TypeError("case %d must be a source or a mapping with 'source'" % index)
        unknown = set(case) - set(allowed_keys)
        if unknown:
            raise ValueError(
                "case %d: unknown option(s) %s; token/IR/post fields need "
                "bootstrap.run_legacy, document=True needs bootstrap.run_document"
                % (index, ", ".join(sorted(unknown))))
        abi_case: dict[str, Any] = {}
        if "source" in case:
            source = case["source"]
            if isinstance(source, str):
                abi_case["source"] = source
            elif isinstance(source, (bytes, bytearray, memoryview)):
                abi_case["source_base64"] = base64.b64encode(bytes(source)).decode("ascii")
            else:
                raise TypeError("case %d: source must be str or bytes" % index)
        elif "source_base64" in case:
            if not isinstance(case["source_base64"], str):
                raise TypeError("case %d: source_base64 must be str" % index)
            abi_case["source_base64"] = case["source_base64"]
        else:
            raise ValueError("case %d needs a 'source' field" % index)
        if case.get("capacity") is not None:
            abi_case["capacity"] = case["capacity"]
        xs = case.get("xs")
        if xs is None:
            calls.append([])
        elif isinstance(xs, (list, tuple)):
            calls.append(list(xs))
        else:
            raise TypeError("case %d: xs must be a list of call descriptors" % index)
        key = _rule_key(case["rules"]) if case.get("rules") is not None else default_key
        abi_cases.append(abi_case)
        groups.setdefault(key, []).append(index)
    return abi_cases, calls, groups


def _normalize_result(answer: dict[str, Any]) -> dict[str, Any]:
    """Give every ABI v2 answer the same documented fields.

    Success: ``ok`` true, ``status`` 0, ``error`` 0, ``error_name`` None,
    ``position`` 0, ``binary`` bytes and the launcher's region fields.
    Capacity (status 1): ``error_name`` "capacity" (or "invalid_request"
    when capacity < 32 left the header undefined), ``required_bytes``.
    Source rejected (status 2): ``error`` 1..7 and ``position`` (UTF-8 byte).
    Invalid request (status 3): ``error`` 0xffffffff, ``position`` 0.
    """
    result = dict(answer)
    status = result.get("status")
    result.setdefault("ok", status == 0)
    result.setdefault("position", 0)
    if status == 0:
        result.setdefault("error", 0)
        result.setdefault("error_name", None)
    elif status == 1:
        error = result.get("error", 0xFFFFFFFF)
        if result.get("error_name") in (None, "capacity") and error == 0xFFFFFFFF:
            # capacity < 32: the header was not written, so the launcher could
            # not tell "capacity" from an invalid request.
            result["error_name"] = "capacity" if result.get("required_bytes") is not None else "invalid_request"
    elif status == 2:
        result.setdefault("error", 0xFFFFFFFF)
        result["error_name"] = ERROR_NAMES.get(result.get("error"), result.get("error_name", "unknown"))
    elif status == 3:
        result.setdefault("error", 0xFFFFFFFF)
        result.setdefault("error_name", "invalid_request")
    return result


def _compile_groups(abi_cases: list[dict[str, Any]], groups: dict[str, list[int]], rules,
                    compiler_wasm=None) -> list[dict[str, Any]]:
    from bootstrap import abi

    if compiler_wasm is not None and rules is not None:
        raise ValueError("give either compiler_wasm or rules, not both")
    answers: list[dict[str, Any] | None] = [None] * len(abi_cases)
    built: dict[str, bytes] = {}
    for key, indexes in groups.items():
        if key == "":
            wasm = compiler_wasm if compiler_wasm is not None else compiler(None)
        else:
            if key not in built:
                built[key] = compiler(Path(key) if Path(key).exists() else key)
            wasm = built[key]
        group_answers = abi.run(wasm, [abi_cases[i] for i in indexes])
        for i, answer in zip(indexes, group_answers, strict=True):
            answers[i] = _normalize_result(answer)
    return answers  # type: ignore[return-value]


def compile_many(cases: Iterable[Any], rules=None, *, compiler_wasm=None):
    """Compile single-module sources through ABI v2 (no execution).

    ``rules`` is the rule source (path or text; default ``language/v1.fool``)
    used to build S with C0 unless ``compiler_wasm`` is given.  A case may
    override it with ``"rules"``.  Returns one result dict per case; see
    :func:`run` for the shape.
    """
    abi_cases, _, groups = _prepare_cases(cases, rules)
    return _compile_groups(abi_cases, groups, rules, compiler_wasm)


def compile_source(source: str | bytes, rules=None, *, compiler_wasm=None, capacity=None):
    """Compile one source through ABI v2 and return its result dict."""
    case: dict[str, Any] = {"source": source}
    if capacity is not None:
        case["capacity"] = capacity
    return compile_many([case], rules, compiler_wasm=compiler_wasm)[0]


def _execute(binary: bytes, calls: list[Any]) -> list[int]:
    """Execute ``calls`` on one fresh instance of ``binary`` in Node.

    The executor only allocates ``[u32]`` arguments in the module's exported
    memory and calls the named export; every instruction runs in V8.  A trap
    raises ``seed.wasm.WasmTrap``.
    """
    from seed.wasm import WasmRuntimeError, WasmTrap, node_executable, run_calls

    wasm_calls: list[dict[str, Any]] = []
    first_name: str | None = None
    for call in calls:
        if isinstance(call, Mapping) and "fn" in call:
            name = call["fn"]
            args = list(call.get("args", []))
        elif isinstance(call, (list, tuple)):
            args = list(call)
            name = None
        else:
            args = [call]
            name = None
        if name is None:
            if first_name is None:
                first_name = _first_function_name(binary)
            name = first_name
        wasm_calls.append({"export": name, "args": args})
    if not any(isinstance(a, (list, tuple)) for c in wasm_calls for a in c["args"]):
        return run_calls(binary, wasm_calls, memory=None)
    proc = subprocess.run(
        [node_executable(), "--input-type=module", "-e", _EXEC_NODE],
        input=json.dumps({"wasm": base64.b64encode(binary).decode("ascii"), "calls": wasm_calls}),
        text=True, capture_output=True, check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise WasmRuntimeError("Wasm runner failed (exit %s): %s" % (proc.returncode, proc.stderr.strip()[:500]))
    values: list[int] = []
    for item in json.loads(proc.stdout).get("results", []):
        if not item.get("ok"):
            raise WasmTrap(str(item.get("error", "Wasm trap")))
        values.append(int(item["value"]) & 0xFFFFFFFF)
    return values


def _read_uleb(data: bytes, i: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        byte = data[i]
        i += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, i
        shift += 7


def _first_function_name(binary: bytes) -> str:
    """Return the first exported function name (declaration order)."""
    i = 8
    while i < len(binary):
        section = binary[i]
        i += 1
        size, i = _read_uleb(binary, i)
        end = i + size
        if section == 7:  # export section
            p = i
            count, p = _read_uleb(binary, p)
            for _ in range(count):
                n, p = _read_uleb(binary, p)
                name = binary[p:p + n].decode("utf-8")
                p += n
                kind = binary[p]
                p += 1
                p, _ = _read_uleb(binary, p)
                if kind == 0:
                    return name
        i = end
    raise ValueError("generated module exports no function")


# Executor for calls with [u32] buffer arguments (the seed runner has no
# buffer support).  The host only copies [u32] arguments into the exported
# memory and calls exports; no language processing happens here.
_EXEC_NODE = r"""
import { readFileSync } from 'node:fs';
const req = JSON.parse(readFileSync(0, 'utf8'));
const inst = new WebAssembly.Instance(new WebAssembly.Module(Buffer.from(req.wasm, 'base64')), {});
const ex = inst.exports, mem = ex.memory;
let free = 0;
function put(values) {
  if (!Array.isArray(values)) throw new Error('buffer argument must be an array of u32');
  for (const v of values) {
    if (!Number.isInteger(v) || v < 0 || v > 0xffffffff) throw new Error('buffer element out of u32 range');
  }
  const ptr = free;
  free += 4 * values.length;
  const need = Math.ceil(free / 65536);
  if (need > mem.buffer.byteLength / 65536) mem.grow(need - mem.buffer.byteLength / 65536);
  const view = new DataView(mem.buffer);
  for (let i = 0; i < values.length; i++) view.setUint32(ptr + 4 * i, values[i], true);
  return [ptr, values.length];
}
const results = [];
for (const call of req.calls) {
  try {
    const fn = ex[call.export];
    if (typeof fn !== 'function') throw new Error("export '" + call.export + "' is not a function");
    const args = [];
    for (const a of call.args) {
      if (Array.isArray(a)) args.push(...put(a));
      else if (Number.isInteger(a)) args.push(a);
      else throw new Error('call argument must be an integer');
    }
    results.push({ ok: true, value: fn(...args) >>> 0 });
  } catch (e) {
    results.push({ ok: false, error: String(e && e.message ? e.message : e) });
  }
}
process.stdout.write(JSON.stringify({ ok: true, results }));
"""


def run(cases: Iterable[Any], rules=None, *, compiler_wasm=None):
    """Compile (and optionally execute) cases through ABI v2.

    Each case is a mapping ``{"source": str|bytes, "xs": [...]?,
    "capacity": int?, "rules": path|text?}`` or just a source.  Returns one
    result dict per case in order:

    * success: ``ok`` True, ``status`` 0, ``error`` 0, ``error_name`` None,
      ``position`` 0, ``binary`` (bytes), ``values`` (list of u32, only when
      ``xs`` was given), ``bytes`` (output length), plus the launcher's
      ``abi_version``, ``input_ptr``, ``input_bytes``, ``capacity``,
      ``workspace_required``, ``workspace_ptr``, ``scratch_required``,
      ``scratch_ptr``, ``scratch_len``, ``memory_before``, ``memory_after``.
    * capacity too small: ``ok`` False, ``status`` 1, ``error`` 0xffffffff,
      ``error_name`` "capacity" (or "invalid_request" when capacity < 32 made
      the header undefined), ``required_bytes``.
    * source rejected: ``ok`` False, ``status`` 2, ``error`` 1..7,
      ``error_name`` (see ERROR_NAMES), ``position`` (UTF-8 byte offset).
    * invalid request / internal failure: ``ok`` False, ``status`` 3,
      ``error`` 0xffffffff, ``error_name`` "invalid_request".

    There are no ``ir``, ``post``, ``tokens`` or ``functions`` fields: those
    belong to the legacy oracle (:func:`run_legacy`).  ``document=True`` is
    refused here; use :func:`run_document`.
    """
    abi_cases, calls, groups = _prepare_cases(cases, rules)
    answers = _compile_groups(abi_cases, groups, rules, compiler_wasm)
    for result, requested in zip(answers, calls, strict=True):
        if result["status"] == 0 and requested:
            result["values"] = _execute(result["binary"], requested)
    return answers


# ---------------------------------------------------------------------------
# Explicit compatibility paths (legacy host, never implicit)
# ---------------------------------------------------------------------------

LEGACY_HOST = HERE / "host.mjs"


def _legacy_run(cases: list[dict[str, Any]], rules=None) -> list[dict[str, Any]]:
    request = {'wasm': base64.b64encode(compiler(rules)).decode(), 'cases': cases}
    output = subprocess.check_output(['node', LEGACY_HOST],
                                     input=json.dumps(request), text=True)
    answers = json.loads(output)
    for result in answers:
        if 'modules' in result:
            result['modules'] = {k: base64.b64decode(v) for k, v in result['modules'].items()}
            continue
        if 'error' in result:
            continue
        if 'functions' in result:
            # Multi-declaration single-module result: per-function `post` is
            # kept under `functions`; the legacy `ir` shape is single-function.
            result['binary'] = base64.b64decode(result['binary'])
            continue
        # `post` is present only for a body that is a single return expression.
        # Control-flow bodies have no expression tree; callers check `values`.
        post = result.pop('post', None)
        params = result.pop('params')
        name = result.pop('name')
        if post is not None:
            stack = []
            for op, value in post:
                if op == 0:
                    stack.append(['lit', 1, value])
                elif op == 9:
                    stack.append(['lit', 2, 1])
                elif op == 10:
                    stack.append(['lit', 2, 0])
                elif op == 0xffffffff:
                    stack.append(['arg', 1, value])
                else:
                    right = stack.pop()
                    type_id = 2 if 3 <= op <= 8 else 1
                    stack.append([op, type_id, stack.pop(), right])
            body, = stack
            signature = {'param': params[0]} if len(params) == 1 else {'params': params}
            result['ir'] = [{'name': name, **signature, 'body': body}]
        result['binary'] = base64.b64decode(result['binary'])
    return answers


def run_legacy(cases, rules=None):
    """Explicit compatibility path: the Draft 09 host and its extra fields.

    This is the old ``bootstrap.run`` contract, kept unchanged for comparison
    and regression tests: each result carries the v0 ``tokens`` list, the
    single-function ``ir`` expression tree (when the body is one return
    expression), per-function ``post`` (under ``functions``), ``exports``,
    ``values`` and ``binary``.  A case with ``document=True`` selects the
    independent-declaration contract (see :func:`run_document`).  It runs the
    legacy ``bootstrap/host.mjs``; the normal :func:`run` never calls it.
    """
    return _legacy_run(cases, rules)


def run_document(cases, rules=None):
    """Explicit compatibility path: independent declarations (``document``).

    Every top-level declaration of a source is compiled as its own module;
    a declaration that calls another one therefore fails with error 3 at the
    call site (for S: ``meaning_of`` calling ``op_rows`` at byte 1131).  Each
    case is ``{"source": ...}``; a ``document`` key is accepted and must be
    true.  Returns ``{"modules": {name: bytes}}`` plus ``error``/``position``
    on the first failing declaration, as before.  This is a different
    contract from the single-module ABI v2 path, not a fallback of it.
    """
    prepared = []
    for index, case in enumerate(cases):
        if isinstance(case, (str, bytes)):
            case = {"source": case}
        if not isinstance(case, Mapping) or "source" not in case:
            raise ValueError("case %d: document cases need a 'source'" % index)
        unknown = set(case) - {"source", "document", "xs"}
        if unknown:
            raise ValueError("case %d: unknown option(s) %s" % (index, ", ".join(sorted(unknown))))
        if case.get("document") is not True:
            raise ValueError("case %d: run_document needs document=True" % index)
        prepared.append(dict(case, document=True))
    return _legacy_run(prepared, rules)


# ---------------------------------------------------------------------------
# Experimental capability profile (ADR section 13, docs/DRAFT12-ABI.md)
# ---------------------------------------------------------------------------

# Wasm opcodes that access linear memory (loads, stores, memory.size,
# memory.grow).  A generated primitive wrapper is the function whose body
# consists only of these plus argument/locals/end instructions.
_MEMORY_OPS = {
    0x28, 0x29, 0x2A, 0x2B, 0x2C, 0x2D, 0x2E, 0x2F, 0x30, 0x31, 0x32, 0x33,
    0x34, 0x35, 0x36, 0x37, 0x38, 0x39, 0x3A, 0x3B, 0x3C, 0x3D, 0x3E, 0x3F, 0x40,
}
_PRIMITIVE_OP = {0x2D: "mload8", 0x3A: "mstore8", 0x28: "mload32", 0x36: "mstore32", 0x40: "memgrow"}


def _read_sleb(data: bytes, i: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        byte = data[i]
        i += 1
        result |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            if byte & 0x40:
                result -= 1 << shift
            return result, i


class _Module:
    """Minimal decoder of the sections of a generated fool module.

    The decoder is used only by the experimental purity check; it does not
    validate Wasm (WABT / V8 do) and rejects modules with imports.
    """

    def __init__(self, binary: bytes):
        if binary[:4] != b"\x00asm":
            raise ValueError("not a Wasm binary")
        self.func_types: list[int] = []
        self.exports: dict[str, tuple[str, int]] = {}
        self.bodies: list[bytes] = []
        i = 8
        while i < len(binary):
            section = binary[i]
            i += 1
            size, i = _read_uleb(binary, i)
            end = i + size
            if section == 2:
                raise ValueError("generated module has imports")
            if section == 3:
                count, p = _read_uleb(binary, i)
                for _ in range(count):
                    idx, p = _read_uleb(binary, p)
                    self.func_types.append(idx)
            elif section == 7:
                count, p = _read_uleb(binary, i)
                for _ in range(count):
                    n, p = _read_uleb(binary, p)
                    name = binary[p:p + n].decode("utf-8")
                    p += n
                    kind = binary[p]
                    p += 1
                    idx, p = _read_uleb(binary, p)
                    self.exports[name] = ("func" if kind == 0 else "mem" if kind == 2 else "other", idx)
            elif section == 10:
                count, p = _read_uleb(binary, i)
                for _ in range(count):
                    n, p = _read_uleb(binary, p)
                    self.bodies.append(binary[p:p + n])
                    p += n
            i = end


def _decode_body(body: bytes) -> list[tuple[int, int, int]]:
    """Decode one function body into ``(opcode, immediate, offset)`` triples.

    ``offset`` is the byte position of the instruction inside the body (for
    ``call`` it locates the callee).  Control opcodes are kept as delimiters
    (0x02/0x03/0x04 block, 0x05 else, 0x0B end); the fool subset has no
    other opcodes with immediates than those handled below.
    """
    p = 0
    groups, p = _read_uleb(body, p)
    for _ in range(groups):
        n, p = _read_uleb(body, p)
        p += 1  # value type
    instrs: list[tuple[int, int, int]] = []
    while p < len(body):
        at = p
        op = body[p]
        p += 1
        if op in (0x02, 0x03, 0x04):
            instrs.append((op, body[p], at))
            p += 1
        elif op in (0x05, 0x0B, 0x0F, 0x00, 0x01, 0x1A):
            instrs.append((op, 0, at))
        elif op in (0x41, 0x42):
            value, p = _read_sleb(body, p)
            instrs.append((op, value, at))
        elif op in (0x20, 0x21, 0x22, 0x0C, 0x0D, 0x10):
            idx, p = _read_uleb(body, p)
            instrs.append((op, idx, at))
        elif op in _MEMORY_OPS_ALIGN:
            _, p = _read_uleb(body, p)  # alignment
            offset, p = _read_uleb(body, p)
            instrs.append((op, offset, at))
        else:
            instrs.append((op, 0, at))
    return instrs


# Memory-access opcodes carry an alignment immediate and an offset immediate.
_MEMORY_OPS_ALIGN = _MEMORY_OPS - {0x3F, 0x40}


_KEEP_OPS = {0x0B, 0x20, 0x21, 0x0F, 0x41}


def _taint_label(instrs: list[tuple[int, int, int]]) -> str | None:
    """Classify one decoded function body by what it can do to linear memory.

    ``None``: no memory opcode (a pure function in this model).  Otherwise a
    label: the single memory opcode itself (``mload8``, ``mstore8``,
    ``mload32``, ``mstore32``, ``memgrow``) or ``memory_op`` when the body
    mixes memory opcodes with computation.
    """
    ops = [op for op, _, _ in instrs if op not in _KEEP_OPS]
    memory = [op for op in ops if op in _MEMORY_OPS]
    if not memory:
        return None
    if len(ops) == 1:
        return _PRIMITIVE_OP[ops[0]]
    return "memory_op"


def check_purity(binary: bytes, roots: Iterable[str] | None = None, *, profile: str = "program") -> dict[str, Any]:
    """Experimental ADR 13 capability analysis of one generated module.

    The check inspects the *emitted Wasm*, not source names: every function
    body is decoded and a ``call`` is classified by its function index, i.e.
    the target the compiler actually resolved the call to.  A function is
    tainted when its own body contains a linear-memory opcode (for the five
    primitives the generated module may inline the opcode directly) or when
    it calls a tainted function; the taint propagates along the call graph to
    a fixed point, so a helper that calls a function that calls ``mstore8``
    is tainted as well.  Name shadowing cannot hide anything: a user
    function called ``mload8`` that only adds 1 is pure, while the call that
    really targets the primitive is caught.

    * ``roots=None`` checks every function reachable from an export.  The
      generator exports every user function, so this is every declared
      function; a function that no export can reach (dead declaration) is
      listed in ``unreachable`` and is not required to be pure.
    * ``roots=[names]`` restricts the check to what the named exports can
      reach; a tainted helper reachable only from an unchecked export is not
      a violation then.
    * ``profile="compiler"`` is the construction profile: primitives are
      accepted and the report only describes them.

    Returns ``{"profile", "violations", "tainted", "primitives", "reachable",
    "unreachable", "checked"}``.  A violation is ``{"function", "primitive",
    "target", "path"}``: the checked function that can reach a memory
    operation, the label of the operation, the tainted callee index and the
    function-index path from the violating function to it.
    """
    if profile not in ("program", "compiler"):
        raise ValueError("profile must be 'program' or 'compiler'")
    module = _Module(binary)
    decoded = [_decode_body(body) for body in module.bodies]
    func_names = {idx: name for name, (kind, idx) in module.exports.items() if kind == "func"}
    edges: dict[int, list[int]] = {}
    direct: dict[int, str] = {}
    for idx, instrs in enumerate(decoded):
        edges[idx] = [value for op, value, _ in instrs if op == 0x10]
        label = _taint_label(instrs)
        if label is not None:
            direct[idx] = label
    if roots is None:
        start = set(func_names)
    else:
        start = set()
        for name in roots:
            entry = module.exports.get(name)
            if entry is None or entry[0] != "func":
                raise ValueError("module exports no function %r" % (name,))
            start.add(entry[1])
    reachable = set(start)
    work = list(start)
    while work:
        src = work.pop()
        for dst in edges.get(src, []):
            if dst not in reachable:
                reachable.add(dst)
                work.append(dst)
    unreachable = sorted(idx for idx in range(len(decoded)) if idx not in reachable)
    # Taint propagation: tainted[f] = (label, path from f to the opcode).
    tainted: dict[int, tuple[str, list[int]]] = {idx: (name, [idx]) for idx, name in direct.items()}
    changed = True
    while changed:
        changed = False
        for src, targets in edges.items():
            if src in tainted:
                continue
            for dst in targets:
                if dst in tainted:
                    tainted[src] = (tainted[dst][0], [src] + tainted[dst][1])
                    changed = True
                    break
    violations = []
    if profile == "program":
        for idx in sorted(reachable):
            if idx in tainted and idx in func_names:
                primitive, path = tainted[idx]
                violations.append({"function": func_names[idx], "primitive": primitive,
                                   "target": path[1] if len(path) > 1 else idx, "path": path})
    return {
        "profile": profile,
        "violations": violations,
        "tainted": [func_names[idx] for idx in sorted(tainted) if idx in func_names],
        "primitives": {func_names[idx]: direct[idx] for idx in sorted(direct)},
        "reachable": [func_names[idx] for idx in sorted(reachable) if idx in func_names],
        "unreachable": [func_names[idx] for idx in unreachable if idx in func_names],
        "checked": [func_names[idx] for idx in sorted(reachable) if idx in func_names],
    }


def compile_pure(source: str | bytes, rules=None, *, compiler_wasm=None, profile: str = "program",
                 roots: Iterable[str] | None = None):
    """Experimental capability profile: compile, then refuse tainted programs.

    ``profile="program"`` (default here) refuses a module that can reach a
    linear-memory operation from an export with status 2, ``error`` 8
    (``error_name`` "purity"), ``position`` 0 and no ``binary``.
    ``profile="compiler"`` is the construction profile and accepts them.
    The default ``run`` / ``compile_v2`` are unaffected and never apply this
    check.  ``roots`` restricts the check to the given export names.
    """
    result = compile_source(source, rules, compiler_wasm=compiler_wasm)
    if result["status"] != 0:
        return result
    report = check_purity(result["binary"], roots, profile=profile)
    if profile == "program" and report["violations"]:
        result = {k: v for k, v in result.items() if k != "binary"}
        result.update(ok=False, status=2, error=ERROR_PURITY, error_name=ERROR_NAMES[ERROR_PURITY],
                      position=0, purity=report,
                      message="program profile: linear-memory operation reachable from "
                              + ", ".join(sorted({v["function"] for v in report["violations"]})))
        return result
    result["purity"] = report
    return result
