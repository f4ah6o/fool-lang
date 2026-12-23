"""Thin Python binding for the minimal launcher ``bootstrap/host10.mjs``.

The launcher speaks compiler ABI v2 (``compile_v2`` with caller-provided
scratch; see ``docs/DRAFT11-ABI.md`` and ``docs/DRAFT10-ABI.md``).  The Python
side only base64-encodes the compiler Wasm and the source bytes and decodes the
launcher's JSON answer.  It does not inspect the source, the workspace header
or the output Wasm; the only fields it knows are the status codes and error
names from the ABI document.

Typical use::

    from bootstrap import abi
    result = abi.compile(compiler_wasm_bytes, "fn f(x: u32) -> u32 { return x + 1 }")
    if result["status"] == 0:
        wasm_bytes = result["binary"]          # decoded to bytes
    elif result["status"] == 2:
        print(result["error_name"], result["position"])
    else:
        print(result["status"], result["message"])

``source`` may be ``str`` (sent as JSON text and encoded to UTF-8 by the
launcher) or ``bytes`` (sent unchanged as base64, so even invalid UTF-8 reaches
the compiler byte-for-byte).  Compiler results are returned as dictionaries,
including failures (status 1/2/3).  Success answers also carry the region
layout (``input_ptr``, ``workspace_ptr``, ``capacity``, ``scratch_ptr``,
``scratch_len``) and the memory sizes before and after the call
(``memory_before`` / ``memory_after``).  A launcher-level failure raises
:class:`HostError`; it is never confused with a source being rejected.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "HOST",
    "ERROR_NAMES",
    "STATUS_SUCCESS",
    "STATUS_CAPACITY",
    "STATUS_REJECTED",
    "STATUS_INVALID_REQUEST",
    "ABI_VERSION",
    "MAX_SOURCE_BYTES",
    "SIZE_SENTINEL",
    "HostError",
    "run",
    "compile",
    "compile_source",
    "compile_many",
]

HOST = Path(__file__).resolve().with_name("host10.mjs")

STATUS_SUCCESS = 0
STATUS_CAPACITY = 1
STATUS_REJECTED = 2
STATUS_INVALID_REQUEST = 3

# Draft 11 compiler ABI version implemented by host10.mjs.
ABI_VERSION = 2
# MAX_SOURCE_BYTES in bootstrap/driver.fool; longer inputs are over the limit.
MAX_SOURCE_BYTES = 4194304
# workspace_required / scratch_required answer for a length over the limit.
SIZE_SENTINEL = 0xFFFFFFFF

# ABI result_error values 1..7.
ERROR_NAMES = {
    1: "syntax",
    2: "type",
    3: "name",
    4: "integer_range",
    5: "duplicate",
    6: "control_flow",
    7: "read_only_assignment",
}


class HostError(RuntimeError):
    """The launcher itself failed (bad request, bad Wasm, trap, ABI violation)."""


def _node_executable() -> str:
    return os.environ.get("FOOL_NODE", "node")


def _normalize_case(case: Any) -> dict[str, Any]:
    if isinstance(case, (str, bytes, bytearray, memoryview)):
        case = {"source": case}
    if not isinstance(case, Mapping):
        raise TypeError("each case must be a str, bytes or mapping with 'source'")
    if "source" not in case:
        if "source_base64" in case:
            raw = case["source_base64"]
            if not isinstance(raw, str):
                raise TypeError("source_base64 must be str")
            out: dict[str, Any] = {"source_base64": raw}
        else:
            raise ValueError("each case needs a 'source' field")
    else:
        source = case["source"]
        if isinstance(source, str):
            out = {"source": source}
        elif isinstance(source, (bytes, bytearray, memoryview)):
            out = {"source_base64": base64.b64encode(bytes(source)).decode("ascii")}
        else:
            raise TypeError("source must be str or bytes")
    capacity = case.get("capacity")
    if capacity is not None:
        if not isinstance(capacity, int) or isinstance(capacity, bool):
            raise TypeError("capacity must be an integer")
        out["capacity"] = capacity
    return out


def _decode_answer(index: int, answer: Any) -> dict[str, Any]:
    if not isinstance(answer, dict):
        raise HostError("case %d: launcher answer is not an object" % index)
    result = dict(answer)
    status = result.get("status")
    if status is None:
        raise HostError(
            "case %d: %s: %s" % (index, result.get("host_error", "host_error"), result.get("message", ""))
        )
    if status == STATUS_SUCCESS:
        encoded = result.get("binary")
        if not isinstance(encoded, str):
            raise HostError("case %d: success answer has no base64 binary" % index)
        try:
            result["binary"] = base64.b64decode(encoded, validate=True)
        except ValueError as exc:
            raise HostError("case %d: success answer has malformed binary: %s" % (index, exc)) from exc
    return result


def run(
    wasm: bytes,
    cases: Iterable[Any],
    *,
    node: str | None = None,
    timeout: float | None = None,
    host: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    """Run ``cases`` through one compiler instance via ``host10.mjs``.

    Each case is a source (``str``/``bytes``) or a mapping ``{"source": ...}``
    with an optional ``capacity`` override.  Returns one result dict per case
    in order; success results carry ``binary`` as ``bytes``.  Raises
    :class:`HostError` if the launcher exits non-zero, emits malformed JSON, or
    reports a per-case host error.
    """
    if not isinstance(wasm, (bytes, bytearray, memoryview)):
        raise TypeError("wasm must be bytes")
    prepared = [_normalize_case(case) for case in cases]
    request = {
        "wasm": base64.b64encode(bytes(wasm)).decode("ascii"),
        "cases": prepared,
    }
    argv = [node or _node_executable(), str(host or HOST)]
    try:
        proc = subprocess.run(
            argv,
            input=json.dumps(request),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except OSError as exc:
        raise HostError("could not start launcher %r: %s" % (argv[0], exc)) from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or "no diagnostic"
        raise HostError("host10 exited with code %d: %s" % (proc.returncode, detail))
    try:
        answers = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise HostError("host10 returned malformed JSON: %r" % proc.stdout[:200]) from exc
    if not isinstance(answers, list) or len(answers) != len(prepared):
        raise HostError(
            "host10 returned %s results for %d cases"
            % (len(answers) if isinstance(answers, list) else type(answers).__name__, len(prepared))
        )
    return [_decode_answer(index, answer) for index, answer in enumerate(answers)]


def compile(
    wasm: bytes,
    source: str | bytes,
    *,
    capacity: int | None = None,
    **options: Any,
) -> dict[str, Any]:
    """Compile one source with one fresh compiler instance and return its result."""
    case: dict[str, Any] = {"source": source}
    if capacity is not None:
        case["capacity"] = capacity
    return run(wasm, [case], **options)[0]


# Readable alias; ``compile`` is kept because it mirrors the ABI export name.
compile_source = compile


def compile_many(
    wasm: bytes,
    sources: Sequence[str | bytes],
    *,
    capacities: Sequence[int | None] | None = None,
    **options: Any,
) -> list[dict[str, Any]]:
    """Compile several sources with one shared compiler instance."""
    if capacities is None:
        capacities = [None] * len(sources)
    if len(capacities) != len(sources):
        raise ValueError("capacities must have the same length as sources")
    cases = []
    for source, capacity in zip(sources, capacities, strict=True):
        case: dict[str, Any] = {"source": source}
        if capacity is not None:
            case["capacity"] = capacity
        cases.append(case)
    return run(wasm, cases, **options)
