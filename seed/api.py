"""Public Seed API (shared contract 1.0, part B).

``compile_v0`` compiles the v0 subset with the MoonBit Seed C0.
``load_rules`` compiles a v0 rules source with the same C0 and reads its tables
by executing the generated Wasm.
``evaluate`` reference-evaluates one normalized function IR through the rules'
Wasm ``eval_ref`` export.  The host walks the tree and allocates buffers; it
keeps no operator table and performs no arithmetic on rule operands.
"""
from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path
import shutil
import subprocess
import threading
from typing import Any

from .wasm import WasmRuntimeError, WasmTrap, run_calls, run_eval

__all__ = [
    "compile_v0",
    "load_rules",
    "evaluate",
    "rules_source",
    "WasmTrap",
    "WasmRuntimeError",
    "DEFAULT_RULES",
    "C0_EXECUTABLE",
]

_SEED_DIR = Path(__file__).resolve().parent
_FOOL_DIR = _SEED_DIR.parent
DEFAULT_RULES = _FOOL_DIR / "language" / "v1.fool"
_C0_DIR = _SEED_DIR / "c0"
_EXPLICIT_C0 = os.environ.get("FOOL_C0_EXE")
C0_EXECUTABLE = Path(
    _EXPLICIT_C0
    if _EXPLICIT_C0
    else _C0_DIR / "_build" / "native" / "debug" / "build" / "cmd" / "main" / "main.exe"
)
_build_lock = threading.Lock()
_c0_ready = False


def _ensure_c0() -> Path:
    """Return the MoonBit C0 executable.

    * ``FOOL_C0_EXE`` explicitly selects a binary; it is used unchanged and is
      never rebuilt by this API.
    * Otherwise the default binary is rebuilt with ``moon build`` once per
      Python process, before the first compile, so edits to the MoonBit C0
      sources are picked up instead of silently using a stale executable.
      If ``moon`` is unavailable but a previously built binary exists, that
      binary is used.
    """
    global _c0_ready
    if _EXPLICIT_C0:
        if not C0_EXECUTABLE.is_file():
            raise RuntimeError("FOOL_C0_EXE does not name an existing file: %s" % C0_EXECUTABLE)
        return C0_EXECUTABLE
    if _c0_ready and C0_EXECUTABLE.is_file():
        return C0_EXECUTABLE
    with _build_lock:
        if _c0_ready and C0_EXECUTABLE.is_file():
            return C0_EXECUTABLE
        moon = shutil.which("moon")
        if moon:
            proc = subprocess.run(
                [moon, "build", "cmd/main", "--target", "native"],
                cwd=str(_C0_DIR),
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0 or not C0_EXECUTABLE.is_file():
                raise RuntimeError(
                    "failed to build MoonBit Seed C0: %s" % (proc.stderr or proc.stdout)[-800:]
                )
        elif not C0_EXECUTABLE.is_file():
            raise RuntimeError(
                "MoonBit 'moon' was not found and no built Seed C0 executable exists at %s"
                % C0_EXECUTABLE
            )
        _c0_ready = True
    return C0_EXECUTABLE


@lru_cache(maxsize=128)
def _compile_cached(source: str) -> bytes:
    exe = _ensure_c0()
    if "\x00" in source:
        byte_pos = len(source[: source.index("\x00")].encode("utf-8"))
        raise ValueError("byte %d: NUL byte is not allowed in v0 source" % byte_pos)
    # Linux caps a single argv string at 128 KiB.  Pass the source in
    # UTF-8-safe chunks (at most 16,000 characters, hence at most 64,000
    # bytes) after --join; C0 concatenates them before compiling.  The total
    # source is still bounded by the OS argv limit, which is far above S.
    chunks = [source[i:i + 16000] for i in range(0, len(source), 16000)]
    argv = [str(exe), "--join", *chunks] if chunks else [str(exe), "--join", ""]
    try:
        proc = subprocess.run(
            argv, capture_output=True, check=False
        )
    except OSError as exc:
        raise ValueError("byte 0: v0 source could not be passed to C0: %s" % exc) from exc
    out = proc.stdout.decode("utf-8", "replace").strip()
    if proc.returncode != 0:
        msg = out[4:] if out.startswith("ERR:") else out
        if not msg:
            msg = proc.stderr.decode("utf-8", "replace").strip()
        if not msg:
            msg = "C0 failed with exit code %d" % proc.returncode
        raise ValueError(msg)
    try:
        return bytes.fromhex(out)
    except ValueError as exc:
        raise RuntimeError("C0 returned malformed output: %r" % out[:120]) from exc


def compile_v0(source: str) -> bytes:
    """Compile v0 source to a Wasm binary.

    On failure raises ``ValueError`` whose message starts with the UTF-8 byte
    position of the first error and states the reason.  Successful results are
    deterministic and cached; the returned value is immutable ``bytes``.
    """
    if not isinstance(source, str):
        raise TypeError("source must be str")
    return _compile_cached(source)


def rules_source(source: Any = None) -> str:
    """Resolve a rules source argument to v0 source text.

    ``None`` selects ``language/v1.fool``.  An existing file path (``str`` or
    ``os.PathLike``) is read as UTF-8; any other string is treated as v0
    source text.
    """
    if source is None:
        return DEFAULT_RULES.read_text(encoding="utf-8")
    if isinstance(source, os.PathLike):
        return Path(source).read_text(encoding="utf-8")
    if isinstance(source, str):
        if "\x00" not in source and "\n" not in source and len(source) < 4096:
            try:
                path = Path(source)
                if path.is_file():
                    return path.read_text(encoding="utf-8")
            except OSError:
                pass
        return source
    raise TypeError("source must be None, a path, or v0 source text")


@lru_cache(maxsize=32)
def _rules_bundle(text: str) -> tuple[bytes, tuple[tuple[int, ...], ...], tuple[tuple[int, ...], ...]]:
    try:
        wasm = compile_v0(text)
        counts = run_calls(
            wasm,
            [
                {"export": "op_rows", "args": []},
                {"export": "type_rows", "args": []},
            ],
        )
        op_rows, type_rows = counts
        if op_rows > 4096 or type_rows > 4096:
            raise ValueError("rules table is unreasonably large (%d operator rows, %d type rows)" % (op_rows, type_rows))
        calls: list[dict[str, Any]] = []
        for row in range(op_rows):
            for col in range(4):
                calls.append({"export": "op_at", "args": [row, col]})
        for row in range(type_rows):
            for col in range(4):
                calls.append({"export": "type_at", "args": [row, col]})
        values = run_calls(wasm, calls)
    except WasmTrap as exc:
        raise ValueError("rules source failed while reading its tables: %s" % exc) from exc
    except WasmRuntimeError as exc:
        raise ValueError(
            "rules source must export v0 functions op_rows, op_at, type_rows, type_at: %s" % exc
        ) from exc
    idx = 0
    ops: list[tuple[int, ...]] = []
    for _ in range(op_rows):
        ops.append(tuple(values[idx : idx + 4]))
        idx += 4
    types: list[tuple[int, ...]] = []
    for _ in range(type_rows):
        types.append(tuple(values[idx : idx + 4]))
        idx += 4
    seen: dict[int, int] = {}
    for row, entry in enumerate(ops):
        symbol = entry[0]
        if symbol in seen:
            raise ValueError(
                "duplicate operator symbol ASCII %d (%r): ops rows %d and %d in rules source"
                % (symbol, chr(symbol) if 32 <= symbol < 127 else "?", seen[symbol], row)
            )
        seen[symbol] = row
    return wasm, tuple(ops), tuple(types)


def load_rules(source: Any = None) -> dict[str, list[list[int]]]:
    """Compile a v0 rules source with C0 and return its tables as fresh lists.

    The result has exactly the contract keys ``ops`` and ``types``::

        {"ops": [[ASCII, precedence, direction, meaning_id], ...],
         "types": [[meaning_id, left_type, right_type, result_type], ...]}

    Duplicate operator symbols are rejected with ``ValueError``.
    """
    text = rules_source(source)
    _, ops, types = _rules_bundle(text)
    return {"ops": [list(row) for row in ops], "types": [list(row) for row in types]}


def _single_function(ir: Any) -> dict[str, Any]:
    fn = ir
    if isinstance(ir, (list, tuple)):
        if len(ir) != 1:
            raise ValueError("evaluate expects exactly one function IR, got %d" % len(ir))
        fn = ir[0]
    if not isinstance(fn, dict):
        raise ValueError("evaluate expects one function IR object with a 'body' expression")
    if "body" not in fn:
        raise ValueError("function IR has no 'body' expression")
    return fn


def _validate_expr(body: Any, meanings: set[int]) -> None:
    stack = [body]
    while stack:
        e = stack.pop()
        if not isinstance(e, (list, tuple)) or len(e) == 0:
            raise ValueError("malformed IR expression: expected a non-empty array")
        head = e[0]
        if head == "lit":
            if len(e) != 3 or type(e[1]) is not int or type(e[2]) is not int or not (0 <= e[2] <= 0xFFFFFFFF):
                raise ValueError("malformed IR literal: expected ['lit', 1, u32]")
            if e[1] != 1:
                raise ValueError("unsupported literal type ID %r in evaluate (only u32=1)" % (e[1],))
        elif head == "arg":
            if len(e) != 3 or type(e[1]) is not int or type(e[2]) is not int:
                raise ValueError("malformed IR argument: expected ['arg', 1, 0]")
            if e[1] != 1 or e[2] != 0:
                raise ValueError("unsupported IR argument: evaluate accepts one u32 argument at index 0")
        else:
            if len(e) != 4 or type(head) is not int or type(e[1]) is not int:
                raise ValueError("malformed IR binary node: expected [meaning_id, type_id, left, right]")
            if head not in meanings:
                raise ValueError("unknown meaning ID %d: not present in the rules type table" % head)
            if e[1] != 1:
                raise ValueError("unsupported binary result type ID %r in evaluate (only u32=1)" % e[1])
            stack.append(e[2])
            stack.append(e[3])


def evaluate(ir: Any, x: int, source: Any = None) -> int:
    """Reference-evaluate one normalized function IR at argument ``x`` (u32).

    Every binary node is computed by the exported Wasm ``eval_ref(meaning, a,
    b)`` of the rules compiled from ``source``.  Returns a value modulo 2^32.
    """
    if type(x) is not int:
        raise TypeError("x must be an int")
    if not (0 <= x <= 0xFFFFFFFF):
        raise ValueError("x must be a u32 value in 0..4294967295, got %d" % x)
    fn = _single_function(ir)
    body = fn["body"]
    text = rules_source(source)
    wasm, _ops, types = _rules_bundle(text)
    meanings = {row[0] for row in types if row[1:] == (1, 1, 1)}
    _validate_expr(body, meanings)
    return run_eval(wasm, body, x)
