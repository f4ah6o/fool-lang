"""Real Wasm execution for Seed, using Node's WebAssembly engine.

The host only allocates buffers in the exported ``memory`` and calls exported
functions. It does not interpret Wasm instructions itself.
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, Iterable, Sequence

_RUNTIME = Path(__file__).resolve().parent / "runtime.mjs"
_NODE = os.environ.get("FOOL_NODE") or shutil.which("node")


class WasmTrap(RuntimeError):
    """A trap raised by the executed Wasm module (for example unreachable)."""


class WasmRuntimeError(RuntimeError):
    """The Wasm module could not be instantiated or the runner failed."""


def node_executable() -> str:
    if not _NODE:
        raise WasmRuntimeError("node executable was not found (set FOOL_NODE)")
    return _NODE


def _request(request: dict[str, Any]) -> dict[str, Any]:
    node = node_executable()
    proc = subprocess.run(
        [node, str(_RUNTIME)],
        input=json.dumps(request, separators=(",", ":")),
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise WasmRuntimeError(
            "Wasm runner failed (exit %s): %s" % (proc.returncode, proc.stderr.strip()[:500])
        )
    try:
        response = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise WasmRuntimeError("invalid response from Wasm runner: %r" % proc.stdout[:200]) from exc
    if not response.get("ok"):
        raise WasmRuntimeError(str(response.get("error", "unknown Wasm error")))
    return response


def _b64(wasm: bytes) -> str:
    if not isinstance(wasm, (bytes, bytearray, memoryview)):
        raise TypeError("wasm must be bytes")
    return base64.b64encode(bytes(wasm)).decode("ascii")


def run_calls(
    wasm: bytes,
    calls: Sequence[dict[str, Any]],
    memory: dict[str, Any] | None = None,
) -> list[int]:
    """Run exported functions of ``wasm`` and return their results as u32 ints.

    ``calls`` is a sequence of ``{"export": name, "args": [i32, ...]}``.
    ``memory`` is ``{"offset": byte_offset, "u32": [values...]}`` and is written
    little-endian into the exported memory before the calls.
    A Wasm trap raises :class:`WasmTrap` for the first trapping call.
    """
    request: dict[str, Any] = {"wasm": _b64(wasm), "calls": list(calls)}
    if memory is not None:
        request["memory"] = memory
    response = _request(request)
    results: list[int] = []
    for item in response.get("results", []):
        if not item.get("ok"):
            raise WasmTrap(str(item.get("error", "Wasm trap")))
        value = item.get("value")
        if not isinstance(value, int):
            raise WasmRuntimeError("Wasm function did not return an integer")
        results.append(value & 0xFFFFFFFF)
    return results


def run_eval(wasm: bytes, body: Any, x: int) -> int:
    """Evaluate one normalized IR expression through the module's eval_ref."""
    response = _request(
        {"wasm": _b64(wasm), "mode": "eval", "body": body, "x": int(x)}
    )
    value = response.get("value")
    if not isinstance(value, int):
        raise WasmRuntimeError("Wasm evaluation did not return an integer")
    return value & 0xFFFFFFFF


def run_function(
    wasm: bytes,
    export: str,
    args: Iterable[int] = (),
    memory: dict[str, Any] | None = None,
) -> int:
    """Convenience wrapper for one exported function call."""
    return run_calls(wasm, [{"export": export, "args": list(args)}], memory)[0]
