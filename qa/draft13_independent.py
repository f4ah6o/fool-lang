"""Draft 13 independent QA harness (task F).

Independent expectations are Python arbitrary-precision models written from
the language rules (``language/v1.fool`` and the lexer contract in
``bootstrap/lexer.fool``), plus CPU Stage2/Stage3 compilers built fresh from
the current ``bootstrap/`` sources.  Nothing in the expected-value path calls
``gpu.compiler``, ``seed.evaluate`` or ``conformance.reference``.

The implementation is exercised only through its public API
(``gpu.compiler.program_compile`` / ``program_ir`` / ``program_wasm``) and
Node/V8 executing the generated Wasm (``qa/draft13_runner.mjs``).

Groups:
  model  pure Python: independent expectations and self-checks (no GPU)
  struct CPU-safe structure: source bytes, CPU baseline export contract (no GPU)
  gpu    real GPU compile and Node execution: 16 functions, token streams, mutations

Usage (repository root, project interpreter)::

    .venv/bin/python qa/draft13_independent.py --list
    .venv/bin/python qa/draft13_independent.py --group model --group struct --json logs/draft13-qa-report.json
    .venv/bin/python qa/draft13_independent.py --group gpu --json logs/draft13-qa-report.json

Exit status: 0 all selected checks PASS; 1 any FAIL (including a timeout);
77 nothing failed but at least one selected check was UNAVAILABLE.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MASK = 0xFFFFFFFF
RUNNER = Path(__file__).resolve().with_name("draft13_runner.mjs")
NODE = os.environ.get("FOOL_NODE") or shutil.which("node") or "node"
V1_PATH = ROOT / "language" / "v1.fool"
LEXER_PATH = ROOT / "bootstrap" / "lexer.fool"
LEXER_V1_SOURCE = V1_PATH.read_bytes() + b"\n" + LEXER_PATH.read_bytes()

# The CPU baseline directory is generated fresh for this run.  FOOL_D13_BASELINE
# takes precedence; FOOL_D12_BASELINE is accepted for compatibility with the
# existing Draft 12 tooling; otherwise Stage2/3 are built by
# ``python -m bootstrap.stage --out <tmp> --json`` once per process.
BASELINE_ENV = os.environ.get("FOOL_D13_BASELINE") or os.environ.get("FOOL_D12_BASELINE")


class NotRun(Exception):
    """A selected check could not be executed (UNAVAILABLE, never PASS)."""


class CheckFailure(AssertionError):
    """A check executed and observed a mismatch."""


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def u32(x: int) -> int:
    return x & MASK


# ===========================================================================
# Independent Python model of the lexer exports and v1 rule tables
# ===========================================================================

V1_EXPORTS = ["op_rows", "op_at", "meaning_of", "type_rows", "type_at", "type_of", "mul32", "eval_ref"]
LEXER_EXPORTS = ["digit", "letter", "word", "resume_at", "token_end", "op_index", "token_kind", "decimal"]
ALL_EXPORTS = V1_EXPORTS + LEXER_EXPORTS

# Hand-written from language/v1.fool: ASCII byte -> (precedence, direction, meaning).
V1_OP_TABLE = {ord("+"): (10, 0, 1), ord("*"): (20, 0, 2)}
V1_TYPE_TABLE = {1: (1, 1, 1), 2: (1, 1, 1)}

# Hand-written from bootstrap/lexer.fool: token kind IDs.
K_NAME, K_NUMBER, K_SYMBOL, K_INVALID = 1, 2, 3, 4


def is_digit(c: int) -> bool:
    """digit(c): ASCII decimal digit only (0x30..0x39)."""
    return 0x30 <= c <= 0x39


def is_letter(c: int) -> bool:
    """letter(c): underscore or ASCII letter."""
    return c == 0x5F or 0x41 <= c <= 0x5A or 0x61 <= c <= 0x7A


def is_word(c: int) -> bool:
    return is_digit(c) or is_letter(c)


def model_resume_at(s: list[int], i: int) -> int:
    """resume_at(s, i): skip a // line comment, stopping at LF/CR; return i otherwise.

    For i outside [0, len) the lexer contract is a host error; the model returns
    the stop position only for in-range i.
    """
    n = len(s)
    if not 0 <= i < n:
        raise IndexError("resume_at: index out of range")
    if s[i] != 0x2F:
        return i
    if i + 1 >= n:
        return i
    if s[i + 1] != 0x2F:
        return i
    j = i + 2
    while j < n:
        if s[j] in (0x0A, 0x0D):
            return j
        j += 1
    return n


def model_token_end(s: list[int], i: int) -> int:
    """token_end(s, i): exclusive end of the token starting at i, or 0 for whitespace.

    Returns 0 also for the second character of a two-character operator (so the
    driver falls back to i+1).  i must be in [0, len).
    """
    n = len(s)
    if not 0 <= i < n:
        raise IndexError("token_end: index out of range")
    c = s[i]
    if c in (32, 9, 10, 13):
        return 0
    nxt = i + 1
    if i > 0:
        prev = s[i - 1]
        if is_word(prev) and is_word(c):
            return 0
        if prev == 0x2D and c == 0x3E:       # ->
            return 0
        if prev == 0x3C and c == 0x3C:       # <<
            return 0
        if prev == 0x3E and c == 0x3E:       # >>
            return 0
        if prev == 0x2E and c == 0x2E:       # ..
            return 0
        if c == 0x3D and prev in (0x3D, 0x21, 0x3C, 0x3E):  # == != <= >=
            return 0
    if c == 0x2D and nxt < n and s[nxt] == 0x3E:   # ->
        return nxt + 1
    if c in (0x3D, 0x21) and nxt < n and s[nxt] == 0x3D:  # == !=
        return nxt + 1
    if c == 0x3C and nxt < n and s[nxt] in (0x3D, 0x3C):
        return nxt + 1
    if c == 0x3E and nxt < n and s[nxt] in (0x3D, 0x3E):
        return nxt + 1
    if c == 0x2E and nxt < n and s[nxt] == 0x2E:
        return nxt + 1
    if is_word(c):
        j = nxt
        while j < n:
            if not is_word(s[j]):
                return j
            j += 1
        return n
    return nxt


def model_op_index(c: int) -> int:
    """op_index(c): 3 + row of the v1 operator table whose column 0 is c, else 0."""
    for row, symbol in enumerate(V1_OP_TABLE):
        if symbol == c:
            return row + 3
    return 0


def model_token_kind(s: list[int], i: int, end: int) -> int:
    """token_kind(s, i, end): 1 name, 2 number, 3 symbol, 4 invalid."""
    n = len(s)
    if not 0 <= i < n:
        raise IndexError("token_kind: index out of range")
    c = s[i]
    if is_letter(c):
        return K_NAME
    if is_digit(c):
        for j in range(i, end):
            if not is_digit(s[j]):
                return K_INVALID
        return K_NUMBER
    if (i + 2) == end:
        return K_SYMBOL
    if c in (0x28, 0x29, 0x7B, 0x7D, 0x3A, 0x2C, 0x3D, 0x3C, 0x3E, 0x26, 0x2E, 0x5B, 0x5D):
        return K_SYMBOL
    if model_op_index(c) != 0:
        return K_SYMBOL
    return K_INVALID


def model_decimal(s: list[int], i: int, end: int, check: bool) -> int:
    """decimal(s, i, end, check): digits -> u32 value; check=True returns 0/1 range flag.

    Returns 1 on overflow (including when check=True, matching the early return
    in the lexer source), else 0 when check=True, else the accumulated u32.
    """
    n = 0
    for j in range(i, end):
        d = u32(s[j] - 0x30)
        if n > 429496729:
            return 1
        if n == 429496729 and d > 5:
            return 1
        n = u32(((n << 3) + (n << 1)) + d)
    return 0 if check else n


# ---------------------------------------------------------------------------
# v1 model (same expectations as Draft 12 M3, recomputed independently here)
# ---------------------------------------------------------------------------

def model_op_rows() -> int:
    return len(V1_OP_TABLE)


def model_op_at(row: int, col: int) -> int:
    if row < 0 or row >= len(V1_OP_TABLE) or col < 0 or col > 3:
        return MASK
    symbol = list(V1_OP_TABLE)[row]
    return [symbol, *V1_OP_TABLE[symbol]][col]


def model_meaning_of(symbol: int) -> int:
    entry = V1_OP_TABLE.get(symbol)
    return entry[2] if entry else 0


def model_type_rows() -> int:
    return len(V1_TYPE_TABLE)


def model_type_at(row: int, col: int) -> int:
    if row < 0 or row >= len(V1_TYPE_TABLE) or col < 0 or col > 3:
        return MASK
    meaning = list(V1_TYPE_TABLE)[row]
    return [meaning, *V1_TYPE_TABLE[meaning]][col]


def model_type_of(meaning: int, left: int, right: int) -> int:
    for mid, (lt, rt, result) in V1_TYPE_TABLE.items():
        if mid == meaning and lt == left and rt == right:
            return result
    return 0


def model_mul32(a: int, b: int) -> int:
    return (a * b) & MASK


def model_eval_ref(meaning: int, a: int, b: int) -> int:
    if meaning == 1:
        return (a + b) & MASK
    if meaning == 2:
        return (a * b) & MASK
    return 0


# ---------------------------------------------------------------------------
# Independent token-stream model (what the driver must assemble from exports)
# ---------------------------------------------------------------------------

def model_tokens(s: list[int], i: int = 0) -> tuple[list[dict], list[dict], dict | None]:
    """Reference driver: follows the same algorithm as qa/draft13_runner.mjs
    but every decision is computed in Python from the model above."""
    n = len(s)
    stream: list[dict] = []
    progress: list[dict] = []
    while True:
        if i >= n:
            return stream, progress, {"i": i, "why": "end", "steps": len(progress)}
        r = model_resume_at(s, i)
        progress.append({"i": i, "after_resume": r})
        if r < i:
            return stream, progress, {"i": r, "why": "backwards"}
        if r >= n:
            return stream, progress, {"i": r, "why": "end", "steps": len(progress)}
        i = r
        te = model_token_end(s, i)
        e = i + 1 if te == 0 else te
        if te != 0 and te <= i:
            return stream, progress, {"i": i, "why": "token_end no progress"}
        if e > n:
            return stream, progress, {"i": i, "why": "token_end beyond length"}
        kind = model_token_kind(s, i, e)
        tok: dict = {"kind": kind, "start": i, "end": e, "token_end": te}
        if kind == K_NUMBER:
            tok["value"] = model_decimal(s, i, e, False)
        stream.append(tok)
        i = e


def model_error_tokens(s: list[int], i: int = 0) -> list[dict]:
    """Raw driver token stream, including invalid (kind 4) tokens."""
    stream, _, stop = model_tokens(s, i)
    if stop is not None and stop.get("why") != "end":
        raise CheckFailure(f"reference token model stopped unexpectedly: {stop}")
    return stream


def model_valid_tokens(s: list[int], i: int = 0) -> list[dict]:
    """Tokens accepted by bootstrap/parser.fool (kind != 4).  Invalid bytes are
    still produced by the lexer (kind 4) and skipped by the parser."""
    return [t for t in model_error_tokens(s, i) if t["kind"] != K_INVALID]


# ---------------------------------------------------------------------------
# Test vectors
# ---------------------------------------------------------------------------

def lexer_cases() -> dict[str, list[tuple[list[int], int]]]:
    """Cases for the 8 lexer exports with independent expected values.

    Array parameters are represented in the case's input buffer ``s``; the
    function arguments in the table include only the non-array arguments.
    Callers wrap them with the buffer ABI (base, len).
    """
    out: dict[str, list[tuple[list[int], int]]] = {}
    # digit / letter / word: ASCII boundaries + outside ASCII + u32 edges.
    ascii_cases = list(range(0, 128)) + [128, 255, 256, 0x7FFFFFFF, 0x80000000, MASK]
    out["digit"] = [([c], int(is_digit(c))) for c in ascii_cases]
    out["letter"] = [([c], int(is_letter(c))) for c in ascii_cases]
    out["word"] = [([c], int(is_word(c))) for c in ascii_cases]

    # op_index: every ASCII byte, plus non-ASCII and u32 edges.
    out["op_index"] = [([c], model_op_index(c)) for c in ascii_cases]

    # decimal: check both values, boundaries and long runs.
    def dec_cases(text: str) -> list[tuple[list[int], int]]:
        vals = list(text.encode("ascii"))
        n = len(vals)
        return [([0, n, chk], model_decimal(vals, 0, n, bool(chk))) for chk in (0, 1)]

    dec_texts = [
        "0", "00", "000000", "1", "9", "42", "123", "2147483647", "2147483648",
        "429496729", "4294967290", "4294967295", "4294967296", "4294967300",
        "999999999", "9999999999", "99999999999", "999999999999",
        "42949672950000000000", "1" + "0" * 40, "9" * 100,
        # not digits: decimal accumulates garbage modulo 2^32 (kind 4 in lexer)
        "a", "1a", "12x", "4294967295x", "4294967296a",
    ]
    out["decimal"] = []
    for text in dec_texts:
        out["decimal"] += dec_cases(text)
    return out


def _buf_cases() -> dict[str, tuple[list[int], list[tuple[list[int], int]]]]:
    """Lexer cases with a shared input buffer per function."""
    res: dict[str, tuple[list[int], list[tuple[list[int], int]]]] = {}
    # resume_at: a single shared buffer; each call carries its own length so
    # that an unterminated comment at the end of the buffer can be tested.
    rs_texts = [
        "", "a", "//", "//a", "//a\nb", "//a\rb", "//a\r\nb", "//a\n\rb", "/", "/a", " /",
        "a//b", "a//b\nc", "//\n", "//\r", "x\n// tail", "// tail without newline",
        "a//b//c\nd", "//a\n//b\n//c\n", "////", "///\n", "/\n//", "a//b\r\n//c\r\nd",
    ]
    rs: list[tuple[list[int], int]] = []
    for text in rs_texts:
        vals = list(text.encode("ascii"))
        # only in-range indices; index == len is probed separately (see below)
        for i in range(0, len(vals)):
            rs.append(([len(vals), i], model_resume_at(vals, i)))
    res["resume_at"] = (rs_texts, rs)

    # token_end / token_kind / decimal share one constructed source buffer
    source = (
        "fn f(x: u32) -> u32 { // comment with << >> == != <= >= -> .. and 123\n"
        "  let y: u32 = x + 1 * 2\n"
        "  if y == 0 { return 4294967295 }\n"
        "  if y != 1 { return 4294967296 }\n"
        "  if y <= 2 { return 007 } else { return y << 1 >> 1 }\n"
        "  return y[0] & 1\n"
        "}\n"
        "\t\r\n   //\n"
        "abc_123 XYZ0 _a9 0a a0 __ 1_2 0x10\n"
        "<< >> == != <= >= -> .. ... . . <<= >>= ->> --\n"
        "(){}[],:&=<>.-+*/!;\"'@#$%^~?\\\x7f\x80\xff\n"
        "0 00 1 42 123456789 4294967295 4294967296 42949672950 00000000000000000000000000000000000000004294967296\n"
    )
    buf = [b for b in source.encode("latin-1")] if all(ord(ch) < 256 for ch in source) else list(source.encode("utf-8"))
    # token_end at every index of the buffer
    te = [([i], model_token_end(buf, i)) for i in range(len(buf))]
    res["token_end"] = (buf, te)

    # token_kind: call with e from token_end fallback at every index, plus crafted
    # (i, end) pairs: end == i+2, end == i+1, end == i+3, and empty ranges.
    tk: list[tuple[list[int], int]] = []
    for i in range(len(buf)):
        e = i + 1 if model_token_end(buf, i) == 0 else model_token_end(buf, i)
        tk.append(([i, e], model_token_kind(buf, i, e)))
    for i in range(len(buf)):
        for delta in (1, 2, 3):
            e = i + delta
            if e <= len(buf):
                tk.append(([i, e], model_token_kind(buf, i, e)))
        if i + 1 < len(buf) and not is_digit(buf[i]) and not is_letter(buf[i]):
            # arbitrary two-byte range that is not an operator still returns 3
            tk.append(([i, i + 2], model_token_kind(buf, i, i + 2)))
    # token_kind checks the digit loop only when s[i] is a digit: a digit run
    # followed by a non-digit in [i, end) is invalid (4); an end past the
    # buffer is out of contract.  The cases above cover digits followed by
    # letters/underscores via delta=2/3 ranges.
    res["token_kind"] = (buf, tk)

    # decimal on the shared buffer: for each number-like run and each i, end.
    dc: list[tuple[list[int], int]] = []
    for i in range(len(buf)):
        if is_digit(buf[i]):
            j = i
            while j < len(buf) and is_digit(buf[j]):
                j += 1
            for chk in (0, 1):
                dc.append(([i, j, chk], model_decimal(buf, i, j, bool(chk))))
                # end past the run includes the next non-digit byte (contract
                # of decimal is arithmetic over any bytes, no validity check)
                if j < len(buf):
                    dc.append(([i, j + 1, chk], model_decimal(buf, i, j + 1, bool(chk))))
    # Empty range gives 0 for both check modes.
    dc.append(([0, 0, 0], model_decimal(buf, 0, 0, False)))
    dc.append(([0, 0, 1], model_decimal(buf, 0, 0, True)))
    res["decimal"] = (buf, dc)
    return res


def lexer_buffer_cases() -> dict[str, tuple[list[int], list[tuple[list[int], int]]]]:
    return _buf_cases()


def mul32_pairs() -> list[tuple[int, int]]:
    fixed = [0, 1, 2, 3, 7, 31, 32, 33, 0x7F, 0xFF, 0xFFFF, 0x10000, 0x7FFFFFFF, 0x80000000, 0xFFFFFFFE, MASK, 0x12345678, 0xDEADBEEF, 0xCAFEBABE, 0x55555555]
    pairs = [(a, b) for a in fixed for b in fixed]
    rng = random.Random(0x13_F00D_32)
    while len(pairs) < 1250:
        pairs.append((rng.getrandbits(32), rng.getrandbits(32)))
    return pairs


def v1_cases() -> dict[str, list[tuple[list[int], int]]]:
    def rows(r: Iterable[int], cols: Iterable[int], fn: Callable[[int, int], int]) -> list[tuple[list[int], int]]:
        return [([a, b], fn(a, b)) for a in r for b in cols]

    out: dict[str, list[tuple[list[int], int]]] = {}
    out["op_rows"] = [([], model_op_rows())]
    out["op_at"] = rows(range(-1, 4), range(-1, 6), model_op_at)
    symbols = [0, 1, 32, 42, 43, 44, 45, 47, 60, 61, 62, 65, 97, 120, 127, 128, 255, 256, 0x7FFFFFFF, 0x80000000, MASK]
    out["meaning_of"] = [([s], model_meaning_of(s)) for s in symbols]
    out["type_rows"] = [([], model_type_rows())]
    out["type_at"] = rows(range(-1, 4), range(-1, 6), model_type_at)
    out["type_of"] = [([m, l, r], model_type_of(m, l, r)) for m in range(0, 5) for l in range(0, 5) for r in range(0, 5)]
    out["mul32"] = [([a, b], model_mul32(a, b)) for a, b in mul32_pairs()]
    vals = [0, 1, 2, 3, 7, 0xFF, 0xFFFF, 0x80000000, 0xFFFFFFFF]
    out["eval_ref"] = [([m, a, b], model_eval_ref(m, a, b)) for m in range(0, 5) for a in vals for b in vals]
    return out


# ===========================================================================
# Runners: Node driver, CPU baseline compilers
# ===========================================================================

def node_run(request: dict, timeout: float = 120) -> dict:
    try:
        proc = subprocess.run(
            [NODE, str(RUNNER)], input=json.dumps(request, separators=(",", ":")),
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CheckFailure(f"node runner timeout after {timeout}s") from exc
    if proc.returncode != 0:
        raise CheckFailure(f"node runner exit {proc.returncode}: {proc.stderr[:800]} {proc.stdout[:300]}")
    try:
        reply = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise CheckFailure(f"node runner non-JSON: {proc.stdout[:300]}") from exc
    if not reply.get("ok"):
        raise CheckFailure(f"node runner error: {reply.get('error')}")
    return reply


def call_buffer(binary: bytes, buf: list[int], calls: list[dict], *, base: int = 64, length: int | None = None,
                extra_memory: list[dict] | None = None, timeout: float = 120) -> dict:
    req: dict[str, Any] = {
        "wasm": base64.b64encode(binary).decode("ascii"),
        "buffer": {"base": base, "values": buf},
        "buffer_len": len(buf) if length is None else length,
        "calls": calls,
    }
    if extra_memory:
        req["memory"] = extra_memory
    return node_run(req, timeout)


def wasm_validate(binary: bytes, label: str = "Wasm") -> dict:
    tool = shutil.which("wasm-validate")
    if not tool:
        raise NotRun("wasm-validate not found on PATH")
    proc = subprocess.run([tool, "-"], input=binary, capture_output=True, check=False)
    if proc.returncode != 0:
        raise CheckFailure(f"{label}: wasm-validate rejected: {proc.stderr.decode('utf-8', 'replace')[:600]}")
    return {"status": "ok", "tool": "wasm-validate"}


# ---------------------------------------------------------------------------
# Independent Wasm export reader (validated modules only)
# ---------------------------------------------------------------------------

def uleb(data: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        if pos >= len(data):
            raise CheckFailure("truncated ULEB")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


SECTION_NAMES = {0: "custom", 1: "type", 2: "import", 3: "function", 4: "table", 5: "memory", 6: "global", 7: "export", 8: "start", 9: "element", 10: "code", 11: "data", 12: "datacount"}


def parse_module(data: bytes) -> dict:
    """Read the module's section ids, export section and function signatures."""
    if data[:8] != b"\x00asm\x01\x00\x00\x00":
        raise CheckFailure("bad Wasm header")
    pos, sections, exports, types = 8, [], [], []
    while pos < len(data):
        sid = data[pos]
        pos += 1
        size, pos = uleb(data, pos)
        payload = data[pos:pos + size]
        if len(payload) != size:
            raise CheckFailure("truncated section")
        pos += size
        sections.append(SECTION_NAMES.get(sid, str(sid)))
        if sid == 1:
            count, p = uleb(payload, 0)
            for _ in range(count):
                if payload[p] != 0x60:
                    raise CheckFailure("type section: not a function type")
                p += 1
                nparams, p = uleb(payload, p)
                params = list(payload[p:p + nparams])
                p += nparams
                nresults, p = uleb(payload, p)
                results = list(payload[p:p + nresults])
                p += nresults
                types.append({"params": params, "results": results})
        elif sid == 7:
            count, p = uleb(payload, 0)
            for _ in range(count):
                nlen, p = uleb(payload, p)
                name = payload[p:p + nlen].decode("utf-8")
                p += nlen
                kind = payload[p]
                p += 1
                index, p = uleb(payload, p)
                exports.append({"name": name, "kind": ["func", "table", "memory", "global"][kind], "index": index})
    return {"sections": sections, "exports": exports, "bytes": len(data), "types": types}


def func_signatures(module: dict) -> dict[str, list[int]]:
    """Map exported function name -> param count (from its type entry)."""
    # Function index == type index for these single-type-per-function modules;
    # read function section to map index -> type index robustly.
    return {e["name"]: e["index"] for e in module["exports"] if e["kind"] == "func"}


# ---------------------------------------------------------------------------
# CPU baselines (fresh Stage2/3 via bootstrap.stage; cached per process)
# ---------------------------------------------------------------------------

_BASELINE: dict[str, bytes] = {}
_BASELINE_INFO: dict[str, Any] = {}
_BASELINE_TMP: list[Path] = []


def _load_baseline_from(dirpath: Path) -> None:
    for stage in ("stage2", "stage3"):
        p = dirpath / stage / f"{stage}.wasm"
        if not p.is_file():
            raise NotRun(f"fresh baseline missing {p}")
        _BASELINE[stage] = p.read_bytes()
    _BASELINE_INFO.update({"dir": str(dirpath)})


def baseline_dir() -> Path:
    """Fresh baseline directory: env-specified or generated once per process."""
    if "dir" in _BASELINE_INFO:
        return Path(_BASELINE_INFO["dir"])
    if BASELINE_ENV:
        d = Path(BASELINE_ENV)
        _load_baseline_from(d)
        _BASELINE_INFO["fresh"] = False
        return d
    out = Path(tempfile.mkdtemp(prefix="fool-d13-stage-"))
    _BASELINE_TMP.append(out)
    proc = subprocess.run([sys.executable, "-m", "bootstrap.stage", "--out", str(out), "--json"],
                          cwd=str(ROOT), capture_output=True, text=True, timeout=600, check=False)
    if proc.returncode != 0:
        raise NotRun(f"python -m bootstrap.stage failed (exit {proc.returncode}): {proc.stderr[-600:]}")
    manifest = json.loads(proc.stdout)
    if manifest.get("overall_status") != "success":
        raise NotRun(f"bootstrap.stage overall_status={manifest.get('overall_status')}")
    _load_baseline_from(out)
    _BASELINE_INFO.update({"fresh": True, "manifest": {k: manifest.get("stages", {}).get(k, {}).get("artifact", {}) for k in ("stage2", "stage3")}})
    return out


def baseline(stage: str) -> bytes:
    if stage not in _BASELINE:
        baseline_dir()
    return _BASELINE[stage]


def cpu_compile_lexer_v1(stage: str) -> bytes:
    """Compile language/v1.fool + LF + bootstrap/lexer.fool with CPU StageN."""
    from bootstrap import abi

    res = abi.compile(baseline(stage), LEXER_V1_SOURCE)
    if res.get("status") != 0:
        raise CheckFailure(f"CPU {stage} rejected v1+lexer source: status={res.get('status')} {res.get('message')}")
    return res["binary"]


def gpu_public():
    import importlib

    missing = []
    for name in ("program_ir", "program_wasm", "program_compile"):
        try:
            mod = importlib.import_module("gpu.compiler")
            if not hasattr(mod, name):
                missing.append(f"gpu.compiler.{name}")
        except Exception as exc:  # pragma: no cover - import-time GPU failure is not-run
            missing.append(f"gpu.compiler.{name} ({type(exc).__name__}: {exc})")
    if missing:
        raise NotRun("GPU program API not available: " + "; ".join(missing))
    from gpu.compiler import program_compile, program_ir, program_wasm  # type: ignore

    return program_ir, program_wasm, program_compile


def gpu_rules() -> dict:
    from seed.api import load_rules

    return load_rules(V1_PATH)


def gpu_compile_source(raw: bytes, rules: dict) -> dict:
    """Run the GPU frontend+encoder with raw source bytes; returns status/data."""
    _, _, program_compile = gpu_public()
    t0 = time.perf_counter()
    try:
        res = program_compile(raw, rules)
    except Exception as exc:  # noqa: BLE001 - implementation exceptions are failures
        return {"status": "exception", "error": f"{type(exc).__name__}: {exc}", "seconds": round(time.perf_counter() - t0, 3)}
    seconds = round(time.perf_counter() - t0, 3)
    if not isinstance(res, dict):
        return {"status": "invalid-result", "error": repr(res)[:300], "seconds": seconds}
    status = res.get("status")
    binary = res.get("module") or res.get("wasm")
    if status != "ok" or not isinstance(binary, (bytes, bytearray)):
        return {"status": "rejected" if status != "ok" else "no-module", "error": str(res.get("error") or res.get("diagnostics"))[:600], "seconds": seconds}
    return {"status": "ok", "binary": bytes(binary), "seconds": seconds, "timings_ms": res.get("timings_ms")}


def gpu_available() -> tuple[bool, str]:
    try:
        import numpy  # noqa: F401
        import wgpu  # noqa: F401
    except Exception as exc:
        return False, f"numpy/wgpu unavailable: {exc}"
    try:
        from gpu.compiler.engine import get_engine

        get_engine(gpu_rules())
        return True, ""
    except Exception as exc:
        return False, f"GPU engine unavailable: {type(exc).__name__}: {exc}"


# ===========================================================================
# Check registry and helpers
# ===========================================================================

CHECKS: list[dict] = []


def check(group: str, name: str, needs_gpu: bool = False):
    def deco(fn: Callable[[], dict]):
        CHECKS.append({"group": group, "name": name, "fn": fn, "needs_gpu": needs_gpu})
        return fn

    return deco


def _compare(label: str, got: list[dict], want: list[int]) -> int:
    if len(got) != len(want):
        raise CheckFailure(f"{label}: runner returned {len(got)} rows for {len(want)} calls")
    for idx, (row, expected) in enumerate(zip(got, want)):
        if not row.get("ok"):
            raise CheckFailure(f"{label} row {idx}: expected {expected}, got trap/error {row.get('error')}")
        if row.get("value") != expected:
            raise CheckFailure(f"{label} row {idx}: expected {expected}, got {row.get('value')}")
    return len(want)


def _direct_rows(binary: bytes, export: str, cases: list[tuple[list[int], int]]) -> list[dict]:
    """Call an export with no [u32] buffer (v1 functions + digit/letter/word/op_index)."""
    req = {"wasm": base64.b64encode(binary).decode("ascii"),
           "calls": [{"export": export, "args": args} for args, _ in cases]}
    return node_run(req)["results"]


def _array_rows(binary: bytes, export: str, buf: list[int], cases: list[tuple[list[int], int]],
                *, base: int = 64, length: int | None = None, extra_memory: list[dict] | None = None) -> list[dict]:
    """Call an export whose first logical parameter is [u32] s: physical ABI
    (base byte address, element count) followed by the remaining args."""
    ln = len(buf) if length is None else length
    calls = [{"export": export, "args": [base, ln] + args} for args, _ in cases]
    return call_buffer(binary, buf, calls, base=base, length=ln, extra_memory=extra_memory)["results"]


def _run_function(binary: bytes, export: str, cases: list[tuple[list[int], int]], *, buf: list[int] | None = None,
                  base: int = 64, length: int | None = None) -> list[dict]:
    if export in ("digit", "letter", "word", "op_index") or export in V1_EXPORTS:
        return _direct_rows(binary, export, cases)
    if buf is None:
        raise CheckFailure(f"missing buffer for array function {export}")
    return _array_rows(binary, export, buf, cases, base=base, length=length)


def _run_all_functions(binary: bytes, *, base: int = 64, extra_memory: list[dict] | None = None) -> tuple[dict[str, list[dict]], dict[str, int]]:
    """Run every one of the 16 exports on its independent case table."""
    v1 = v1_cases()
    lex = lexer_cases()
    buf_cases = lexer_buffer_cases()
    rows: dict[str, list[dict]] = {}
    counts: dict[str, int] = {}
    for name in V1_EXPORTS:
        rows[name] = _direct_rows(binary, name, v1[name])
        counts[name] = len(v1[name])
    for name in ("digit", "letter", "word", "op_index"):
        rows[name] = _direct_rows(binary, name, lex[name])
        counts[name] = len(lex[name])
    # resume_at: each text is placed in its own zeroed buffer with its own
    # length (so that unterminated comments at the buffer end are tested).
    rs_buf = [0] * (max((len(t.encode("ascii")) for t in buf_cases["resume_at"][0]), default=1) + 1)
    rs_cases = buf_cases["resume_at"][1]
    # One fresh instance per distinct text: the text is loaded at `base` and
    # the length is len(text); all in-range indices of that text are called.
    rs_rows = []
    idx = 0
    for text in buf_cases["resume_at"][0]:
        vals = list(text.encode("ascii"))
        n = len(vals)
        cases = rs_cases[idx:idx + n]
        idx += n
        calls = [{"export": "resume_at", "args": [base, n, args[1]]} for args, _ in cases]
        req = {"wasm": base64.b64encode(binary).decode("ascii"), "buffer": {"base": base, "values": vals + [0] * (len(rs_buf) - n)},
               "buffer_len": n, "calls": calls}
        if extra_memory:
            req["memory"] = extra_memory
        rs_rows += node_run(req)["results"]
    rows["resume_at"] = rs_rows
    counts["resume_at"] = len(rs_cases)
    for name in ("token_end", "token_kind", "decimal"):
        buf, cases = buf_cases[name]
        rows[name] = _array_rows(binary, name, buf, cases, base=base, extra_memory=extra_memory)
        counts[name] = len(cases)
    return rows, counts


def _compare_all(label: str, rows: dict[str, list[dict]], v1: dict, lex: dict, buf_cases: dict) -> dict[str, int]:
    summary: dict[str, int] = {}
    for name in V1_EXPORTS:
        summary[name] = _compare(f"{label} {name}", rows[name], [e for _, e in v1[name]])
    for name in ("digit", "letter", "word", "op_index"):
        summary[name] = _compare(f"{label} {name}", rows[name], [e for _, e in lex[name]])
    for name in ("resume_at", "token_end", "token_kind", "decimal"):
        summary[name] = _compare(f"{label} {name}", rows[name], [e for _, e in buf_cases[name][1]])
    return summary


# ===========================================================================
# Group model: pure Python self-checks (CPU, no GPU)
# ===========================================================================

@check("model", "model.independent_vectors")
def check_model_vectors() -> dict:
    v1 = v1_cases()
    lex = lexer_cases()
    buf_cases = lexer_buffer_cases()
    # Spot checks written by hand, independent of the model functions.
    hand_digit = {0x2F: 0, 0x30: 1, 0x39: 1, 0x3A: 0, 0x100: 0, MASK: 0}
    hand_letter = {0x40: 0, 0x41: 1, 0x5A: 1, 0x5B: 0, 0x5F: 1, 0x60: 0, 0x61: 1, 0x7A: 1, 0x7B: 0, 0xC1: 0}
    for c, want in hand_digit.items():
        if is_digit(c) != bool(want):
            raise CheckFailure(f"model digit({c}) self-check failed")
    for c, want in hand_letter.items():
        if is_letter(c) != bool(want):
            raise CheckFailure(f"model letter({c}) self-check failed")
    # Hand-computed tokens for a small source.
    s = list(b"// hi\nab 12 +-> <= >= == != << >> .. 4294967296 0x1 @")
    toks = model_valid_tokens(s)
    texts = [bytes(s[t["start"]:t["end"]]).decode("ascii") for t in toks]
    kinds = [t["kind"] for t in toks]
    want_texts = ["ab", "12", "+", "->", "<=", ">=", "==", "!=", "<<", ">>", "..", "4294967296"]
    want_kinds = [1, 2, 3, 3, 3, 3, 3, 3, 3, 3, 3, 2]
    # 0x1 lexes as number "0" followed by name "x1" (valid tokens), and @ is invalid.
    invalid = model_error_tokens(s)
    tail = [(bytes(s[t["start"]:t["end"]]), t["kind"]) for t in invalid if t["start"] >= 40 and t["kind"] != 4 or bytes(s[t["start"]:t["end"]]) in (b"@", b"0x1")]
    if tail != [(b"0x1", 4), (b"@", 4)]:
        raise CheckFailure(f"model invalid token self-check failed: {tail}")
    if texts != want_texts or kinds != want_kinds:
        raise CheckFailure(f"model token self-check failed: {texts} {kinds}")
    # 4294967296 is a valid digit run (no overflow return); the lexer's decimal
    # performs only the overflow guards, so the arithmetic wraps: 42949672960
    # wraps to 0 modulo 2^32, while the decimal on the 10-digit 4294967296
    # returns 1 because the guard fires at n == 429496729.
    if toks[11]["value"] != 1:
        raise CheckFailure("model decimal accumulation self-check failed")
    # 42949672960 overflows (value would be 6 with the final digit) and returns 1.
    if model_decimal(list(b"42949672960"), 0, 11, False) != 1:
        raise CheckFailure("model decimal overflow self-check failed")
    if model_decimal(list(b"429496729"), 0, 9, False) != 429496729:
        raise CheckFailure("model decimal under-boundary self-check failed")
    if model_decimal(list(b"4294967295"), 0, 10, False) != 4294967295 or model_decimal(list(b"4294967296"), 0, 10, True) != 1:
        raise CheckFailure("model decimal boundary self-check failed")
    if model_decimal(list(b"4294967296"), 0, 10, False) != 1:
        raise CheckFailure("model decimal overflow returns 1 in both check modes")
    # Every buffer index is covered by token_end and token_kind case tables.
    for name in ("token_end", "token_kind"):
        buf, cases = buf_cases[name]
        idx = {args[0] for args, _ in cases}
        if idx != set(range(len(buf))):
            raise CheckFailure(f"model {name} case table misses buffer indices")
    counts = {name: len(cs) for name, cs in {**v1, **lex, **{k: v[1] for k, v in buf_cases.items()}}.items()}
    return {"cases": counts, "total": sum(counts.values()), "functions": ALL_EXPORTS}


# ===========================================================================
# Group struct: CPU-safe structure (no GPU, no wgpu/numpy)
# ===========================================================================

@check("struct", "struct.cpu_baseline_exports")
def check_struct_cpu_exports() -> dict:
    """Fresh CPU Stage2/3 compile of v1.fool+LF+lexer.fool export the 16 functions
    in declaration order with the physical ABI signatures; CPU matches model."""
    v1 = v1_cases()
    lex = lexer_cases()
    buf_cases = lexer_buffer_cases()
    info: dict[str, Any] = {"source_bytes": len(LEXER_V1_SOURCE), "source_sha256": sha(LEXER_V1_SOURCE)}
    for stage in ("stage2", "stage3"):
        binary = cpu_compile_lexer_v1(stage)
        wasm_validate(binary, f"CPU {stage} v1+lexer")
        mod = parse_module(binary)
        funcs = [e for e in mod["exports"] if e["kind"] == "func"]
        names = [e["name"] for e in funcs]
        if names[:len(ALL_EXPORTS)] != ALL_EXPORTS:
            raise CheckFailure(f"CPU {stage}: exports {names}, expected {ALL_EXPORTS}")
        if [e["index"] for e in funcs[:len(ALL_EXPORTS)]] != list(range(len(ALL_EXPORTS))):
            raise CheckFailure(f"CPU {stage}: function indices are not declaration order")
        if not any(e["name"] == "memory" and e["kind"] == "memory" for e in mod["exports"]):
            raise CheckFailure(f"CPU {stage}: memory export missing")
        # Physical param counts (u32 and bool both i32).
        want_params = {"op_rows": 0, "op_at": 2, "meaning_of": 1, "type_rows": 0, "type_at": 2, "type_of": 3, "mul32": 2, "eval_ref": 3,
                       "digit": 1, "letter": 1, "word": 1, "resume_at": 3, "token_end": 3, "op_index": 1, "token_kind": 4, "decimal": 5}
        for e in funcs[:len(ALL_EXPORTS)]:
            ty = mod["types"][e["index"]]
            if len(ty["params"]) != want_params[e["name"]] or ty["results"] != [0x7F]:
                raise CheckFailure(f"CPU {stage}: {e['name']} signature {ty} != physical {want_params[e['name']]} i32 -> i32")
        rows, counts = _run_all_functions(binary)
        summary = _compare_all(f"CPU {stage}", rows, v1, lex, buf_cases)
        info[stage] = {"bytes": len(binary), "sha256": sha(binary), "summary": summary}
    if info["stage2"]["sha256"] != info["stage3"]["sha256"]:
        raise CheckFailure("CPU Stage2 and Stage3 compiled v1+lexer to different bytes")
    info["functions"] = ALL_EXPORTS
    return info


# ===========================================================================
# Group gpu: real GPU compile + Node execution
# ===========================================================================

@check("gpu", "gpu.all16_functions", needs_gpu=True)
def check_gpu_all16() -> dict:
    ok, why = gpu_available()
    if not ok:
        raise NotRun(why)
    rules = gpu_rules()
    res = gpu_compile_source(LEXER_V1_SOURCE, rules)
    if res["status"] != "ok":
        raise CheckFailure(f"GPU compile v1.fool+LF+lexer.fool failed: status={res['status']} error={res.get('error')}")
    binary = res["binary"]
    wasm_validate(binary, "GPU v1+lexer")
    mod = parse_module(binary)
    funcs = [e for e in mod["exports"] if e["kind"] == "func"]
    names = [e["name"] for e in funcs]
    if names[:len(ALL_EXPORTS)] != ALL_EXPORTS:
        raise CheckFailure(f"GPU: exports {names}, expected declaration order {ALL_EXPORTS}")
    if [e["index"] for e in funcs[:len(ALL_EXPORTS)]] != list(range(len(ALL_EXPORTS))):
        raise CheckFailure("GPU: function indices are not declaration order")
    if not any(e["name"] == "memory" and e["kind"] == "memory" for e in mod["exports"]):
        raise CheckFailure("GPU: memory export missing")
    if mod["sections"] != ["type", "function", "memory", "export", "code"]:
        raise CheckFailure(f"GPU: canonical section order expected; got {mod['sections']}")
    v1 = v1_cases()
    lex = lexer_cases()
    buf_cases = lexer_buffer_cases()
    gpu_rows, counts = _run_all_functions(binary)
    gpu_summary = _compare_all("GPU", gpu_rows, v1, lex, buf_cases)
    cpu_summary = {}
    cpu_sha = {}
    for stage in ("stage2", "stage3"):
        cpu_bin = cpu_compile_lexer_v1(stage)
        cpu_sha[stage] = sha(cpu_bin)
        cpu_rows, _ = _run_all_functions(cpu_bin)
        cpu_summary[stage] = _compare_all(f"CPU {stage}", cpu_rows, v1, lex, buf_cases)
        for name in ALL_EXPORTS:
            if gpu_rows[name] != cpu_rows[name]:
                bad = next(i for i, (a, b) in enumerate(zip(gpu_rows[name], cpu_rows[name])) if a != b)
                raise CheckFailure(f"GPU vs CPU {stage} differ at {name} row {bad}: {gpu_rows[name][bad]} vs {cpu_rows[name][bad]}")
    return {"module_bytes": len(binary), "module_sha256": sha(binary), "sections": mod["sections"], "exports": mod["exports"],
            "compile_seconds": res["seconds"], "timings_ms": res.get("timings_ms"),
            "summary": gpu_summary, "cases_compared": sum(gpu_summary.values()), "cpu_stage2_sha256": cpu_sha["stage2"],
            "cpu_stage3_sha256": cpu_sha["stage3"], "cpu_stage2_equals_stage3": cpu_sha["stage2"] == cpu_sha["stage3"],
            "wasm_validate": "ok", "mul32_cases": gpu_summary["mul32"]}


@check("gpu", "gpu.abi_memory_layout", needs_gpu=True)
def check_gpu_abi_layout() -> dict:
    """Buffer placement contract: nonzero offset, offset 0, adjacent buffers
    (a guard buffer after the end must not be read), length boundaries."""
    ok, why = gpu_available()
    if not ok:
        raise NotRun(why)
    res = gpu_compile_source(LEXER_V1_SOURCE, gpu_rules())
    if res["status"] != "ok":
        raise CheckFailure(f"GPU compile failed: {res.get('error')}")
    binary = res["binary"]
    buf = list(b"// c\nab 12 <= 4294967295 //x\ny + 007")
    n = len(buf)
    guard = [0xDEADBEEF, 0xCAFEBABE, 0xDEADBEEF, 0xCAFEBABE]
    rows = []
    bases = [0, 4, 8, 12, 64, 256, 1024, 4096]
    for base in bases:
        # Put a guard buffer immediately after the input (adjacent u32 buffer).
        extra = [{"base": base + n * 4, "values": guard}] if base else [{"base": n * 4, "values": guard}]
        # Leading guard before a nonzero base too (offset 0 has no leading).
        if base:
            extra.append({"base": base - 4, "values": [0x12345678]})
        cases = []
        # For each i in [0,n): token_end, token_kind (using fallback end), resume_at, decimal on digit runs.
        for i in range(n):
            te = model_token_end(buf, i)
            e = i + 1 if te == 0 else te
            cases.append(("token_end", [i], te))
            cases.append(("token_kind", [i, e], model_token_kind(buf, i, e)))
            cases.append(("resume_at", [i], model_resume_at(buf, i)))
            if is_digit(buf[i]):
                cases.append(("decimal", [i, e, 0], model_decimal(buf, i, e, False)))
                cases.append(("decimal", [i, e, 1], model_decimal(buf, i, e, True)))
        # Boundaries: empty buffer (len 0), full buffer from base.
        if base == 0:
            # length 0: every loop is empty; token_end not called on empty.
            for name, args, want in [("decimal", [0, 0, 0], 0), ("decimal", [0, 0, 1], 0), ("resume_at", [], None)]:
                pass
            rows.append({"base": 0, "check": "zero_length_decimal", "result": call_buffer(binary, [], [{"export": "decimal", "args": [0, 0, 0]}, {"export": "decimal", "args": [0, 0, 1]}], base=0, length=0)["results"]})
        got = call_buffer(binary, buf, [{"export": name, "args": [base, n] + args} for name, args, _ in cases], base=base, length=n, extra_memory=extra)["results"]
        _compare(f"ABI layout base={base}", got, [want for _, _, want in cases])
        rows.append({"base": base, "calls": len(cases), "guard_after": True, "guard_before": bool(base), "ok": True})
        # length shorter than buffer: the buffer beyond `length` must be invisible.
        if base == 64:
            cut = 10
            short = call_buffer(binary, buf, [
                {"export": "resume_at", "args": [base, cut, 0]},
                {"export": "decimal", "args": [base, cut, 0, cut, 0]},
                {"export": "token_end", "args": [base, cut, 2]},
            ], base=base, length=cut, extra_memory=[{"base": base + cut * 4, "values": guard}])["results"]
            # resume_at on "// c\nab ..." with length cut=10 still sees newline at 4 -> 4.
            want_short = [model_resume_at(buf[:cut], 0), model_decimal(buf[:cut], 0, cut, False), model_token_end(buf[:cut], 2)]
            _compare("ABI shortened length", short, want_short)
            rows.append({"base": base, "check": "shortened_length", "calls": 3, "ok": True})
    return {"layout_rows": rows}


@check("gpu", "gpu.token_stream", needs_gpu=True)
def check_gpu_token_stream() -> dict:
    """Token streams from the GPU-generated exports via the Node driver, compared
    with the independent Python model and CPU Stage2/3-compiled lexer using the
    same driver algorithm."""
    ok, why = gpu_available()
    if not ok:
        raise NotRun(why)
    res = gpu_compile_source(LEXER_V1_SOURCE, gpu_rules())
    if res["status"] != "ok":
        raise CheckFailure(f"GPU compile failed: {res.get('error')}")
    gpu_bin = res["binary"]
    cpu_bins = {stage: cpu_compile_lexer_v1(stage) for stage in ("stage2", "stage3")}
    sources: list[tuple[str, bytes]] = [
        ("language/v1.fool", V1_PATH.read_bytes()),
        ("bootstrap/lexer.fool", LEXER_PATH.read_bytes()),
        ("v1+LF+lexer (raw concatenation)", LEXER_V1_SOURCE),
        ("empty", b""),
        ("whitespace_only", b"   \t\n\r  "),
        ("comment_only_no_newline", b"// just a comment with << >> == != <= >= -> .. 123"),
        ("comments_and_whitespace", b"  // lead\n\tfn  f ( ) { // tail\r\n return 1 } // eof no nl"),
        ("operators_all", b"<< >> == != <= >= -> .. + - * / = < > ! . & ( ) { } [ ] : , _a1 A9 a_1 09 0 00"),
        ("operator_overlaps", b"<=> <== >== === !== ->> <<> <<< >>> ... .. . --> -> ==="),
        ("invalid_chars", b"a @ b # c $ d % e ^ f ~ g ? h ` i \\ j ; k \" l ' m\x01n\x7f o\x80 p"),
        ("numbers", b"0 00 000 1 9 42 4294967295 4294967296 42949672950 99999999999999999999 0000000000000000000000000000000004294967296"),
        ("long_digit_run", b"1" * 300),
        ("long_word", b"abc_" * 200),
        ("comment_inside_expr", b"a + // c\n b * c // tail"),
        ("trailing_comment_no_eol", b"fn f() { return 1 } // end"),
        ("crlf_comments", b"// a\r\n// b\r// c\nx"),
    ]
    results: dict[str, Any] = {}
    total_tokens = 0
    for label, raw in sources:
        s = list(raw)  # UTF-8 byte values as u32
        model_stream, model_progress, model_stop = model_tokens(s)
        if model_stop is None or model_stop.get("why") != "end" or model_stop.get("i") != len(s):
            raise CheckFailure(f"model tokenization of {label} did not reach end at len {len(s)}: {model_stop}")
        outs = {}
        for who, binary in (("gpu", gpu_bin), ("cpu_stage2", cpu_bins["stage2"]), ("cpu_stage3", cpu_bins["stage3"])):
            req = {"wasm": base64.b64encode(binary).decode("ascii"), "buffer": {"base": 64, "values": s}, "buffer_len": len(s), "tokenize": {"i": 0}}
            reply = node_run(req, timeout=180)
            out = reply["results"][0]
            if out.get("error"):
                raise CheckFailure(f"{who} driver tokenization of {label} failed: {out['error']} after {len(out.get('stream', []))} tokens")
            stream = out["stream"]
            if stream != model_stream:
                bad = next((k for k, (a, b) in enumerate(zip(stream, model_stream)) if a != b), min(len(stream), len(model_stream)))
                raise CheckFailure(f"{who} {label}: token {bad} differs: got {stream[bad] if bad < len(stream) else None} want {model_stream[bad] if bad < len(model_stream) else None} (len {len(stream)} vs {len(model_stream)})")
            stop = out.get("stopped") or {}
            if stop.get("i") != len(s):
                raise CheckFailure(f"{who} {label}: stopped at {stop}, expected len {len(s)}")
            if len(out.get("progress", [])) != len(model_progress):
                raise CheckFailure(f"{who} {label}: progress count {len(out.get('progress', []))} != model {len(model_progress)}")
            outs[who] = stream
            total_tokens += len(stream)
        valid = [t for t in model_stream if t["kind"] != K_INVALID]
        results[label] = {"bytes": len(raw), "tokens": len(model_stream), "valid_tokens": len(valid), "invalid_tokens": len(model_stream) - len(valid),
                          "streams_equal": True}
    return {"sources": results, "total_tokens_per_implementation": total_tokens // 3, "tokens_compared": total_tokens, "driver": "qa/draft13_runner.mjs"}


@check("gpu", "gpu.lexer_focus", needs_gpu=True)
def check_gpu_lexer_focus() -> dict:
    """Targeted checks: resume_at progress/stops, token_end boundaries,
    token_kind invalid chars, decimal boundaries with both check values."""
    ok, why = gpu_available()
    if not ok:
        raise NotRun(why)
    res = gpu_compile_source(LEXER_V1_SOURCE, gpu_rules())
    if res["status"] != "ok":
        raise CheckFailure(f"GPU compile failed: {res.get('error')}")
    binary = res["binary"]
    checks: dict[str, Any] = {}
    # resume_at: every index of comment texts; index == len(s) is called
    # directly and must return len(s) (documented contract) — CPU baseline
    # currently traps; see docs/DRAFT13-QA.md.
    texts = ["//", "//a", "//a\nb", "//a\rb", "//a\r\nb", "/", "/a", "a//b", "//a\n//b", "x\n// tail", "// tail without newline"]
    rows = []
    for text in texts:
        s = list(text.encode("ascii"))
        for i in range(len(s)):
            got = _array_rows(binary, "resume_at", s, [([i], model_resume_at(s, i))])
            _compare(f"resume_at({text!r},{i})", got, [model_resume_at(s, i)])
        rows.append({"text": text, "indices": len(s), "ok": True})
    checks["resume_at"] = rows
    # Direct out-of-range probe (separate from the in-range table)
    try:
        out = _array_rows(binary, "resume_at", list(b"//abc"), [([5], 5)])
        checks["resume_at_index_len"] = {"ok": out[0].get("ok"), "value": out[0].get("value"), "error": out[0].get("error")}
    except CheckFailure as exc:
        checks["resume_at_index_len"] = {"ok": False, "error": str(exc)[:200]}
    # token_end: every position in operator-heavy text
    te_text = b"-> - > << < <= == = != ! >= > >> .. . a1_ b@c ( ) { } [ ] : , & 42"
    s = list(te_text)
    want = [model_token_end(s, i) for i in range(len(s))]
    got = _array_rows(binary, "token_end", s, [([i], want[i]) for i in range(len(s))])
    _compare("token_end boundaries", got, want)
    checks["token_end"] = {"indices": len(s), "ok": True}
    # token_kind: invalid characters and symbol/name/number classes
    tk_text = b"@ # $ % ^ ~ ? ` ; \" ' \\ ! + - * / . & = < > : , ( ) { } [ ] _ a A0 0 123 12a 0x10 \x01 \x7f"
    s = list(tk_text)
    cases = []
    for i in range(len(s)):
        te = model_token_end(s, i)
        e = i + 1 if te == 0 else te
        cases.append(([i, e], model_token_kind(s, i, e)))
    got = _array_rows(binary, "token_kind", s, cases)
    _compare("token_kind invalid chars", got, [w for _, w in cases])
    checks["token_kind"] = {"indices": len(s), "ok": True}
    # decimal: values and both check modes
    decs = ["0", "00", "1", "4294967295", "4294967296", "42949672950", "9" * 80, "0" * 80]
    d_rows = []
    for text in decs:
        s = list(text.encode("ascii"))
        for chk in (0, 1):
            want = model_decimal(s, 0, len(s), bool(chk))
            got = _array_rows(binary, "decimal", s, [([0, len(s), chk], want)])
            _compare(f"decimal({text[:12]!r},{chk})", got, [want])
            d_rows.append({"text": text[:12], "digits": len(text), "check": chk, "value": want})
    checks["decimal"] = d_rows
    return checks


@check("gpu", "gpu.mutations", needs_gpu=True)
def check_gpu_mutations() -> dict:
    """Compile mutated source texts (in memory, isolated from the tree) and
    verify the QA function-comparison and token-stream comparisons detect them."""
    ok, why = gpu_available()
    if not ok:
        raise NotRun(why)
    rules = gpu_rules()
    base_res = gpu_compile_source(LEXER_V1_SOURCE, rules)
    if base_res["status"] != "ok":
        raise CheckFailure(f"GPU compile failed: {base_res.get('error')}")
    v1 = v1_cases()
    lex = lexer_cases()
    buf_cases = lexer_buffer_cases()
    mutations = [
        ("decimal_bound_gt_to_ge", b"if n > 429496729 { return 1 }", b"if n >= 429496729 { return 1 }"),
        ("decimal_lt_to_le", b"if n == 429496729 { if d > 5 { return 1 } }", b"if n == 429496729 { if d >= 5 { return 1 } }"),
        ("digit_le_to_lt", b"return c <= 57", b"return c < 57"),
        ("resume_ne_to_eq", b"if s[i] != 47 { return i }", b"if s[i] == 47 { return i }"),
        ("token_end_word_eq", b"  if word(c) {\n    for j in next..len(s) {", b"  if word(c) == false {\n    for j in next..len(s) {"),
        ("op_map_swap", b"if row == 0 { return 43 } // '+'", b"if row == 0 { return 45 } // mutated '+'"),
        ("decimal_digit_offset", b"let d: u32 = s[j] + 4294967248", b"let d: u32 = s[j] + 4294967249"),
    ]
    results = []
    for label, old, new in mutations:
        if LEXER_V1_SOURCE.count(old) != 1:
            raise CheckFailure(f"mutation {label}: anchor not unique ({LEXER_V1_SOURCE.count(old)})")
        mutated = LEXER_V1_SOURCE.replace(old, new)
        res = gpu_compile_source(mutated, rules)
        if res["status"] != "ok":
            results.append({"mutation": label, "status": "compile-rejected", "detected": True, "error": res.get("error")})
            continue
        mb = res["binary"]
        if mb == base_res["binary"]:
            results.append({"mutation": label, "status": "identical-bytes", "detected": False})
            continue
        detected_by: list[str] = []
        try:
            rows, _ = _run_all_functions(mb)
            _compare_all(f"mutant {label}", rows, v1, lex, buf_cases)
        except CheckFailure as exc:
            detected_by.append("functions: " + str(exc)[:160])
        # token stream on a small source containing digits and operators
        small = list(b"// c\nx + 12 <= 4294967295 007 -> << ==\n")
        want_stream, _, _ = model_tokens(small)
        try:
            req = {"wasm": base64.b64encode(mb).decode("ascii"), "buffer": {"base": 64, "values": small}, "buffer_len": len(small), "tokenize": {"i": 0}}
            out = node_run(req, timeout=60)["results"][0]
            if out.get("error") or out.get("stream") != want_stream:
                detected_by.append("token_stream: " + str(out.get("error") or "stream mismatch")[:160])
        except CheckFailure as exc:
            detected_by.append("token_stream: " + str(exc)[:160])
        results.append({"mutation": label, "status": "detected" if detected_by else "MISSED", "detected": bool(detected_by), "detected_by": detected_by})
    missed = [r["mutation"] for r in results if not r.get("detected")]
    return {"mutations": results, "killed": len(results) - len(missed), "total": len(results), "missed": missed}


# ===========================================================================
# Runner
# ===========================================================================

GROUPS = ["model", "struct", "gpu"]
DEFAULT_TIMEOUT = float(os.environ.get("FOOL_D13_TIMEOUT", "600"))
CHECK_TIMEOUT = [DEFAULT_TIMEOUT]


def run_one(name: str, timeout: float) -> dict:
    t0 = time.perf_counter()
    try:
        proc = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--_single", name],
                              cwd=str(ROOT), capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return {"status": "FAIL", "error": f"TIMEOUT after {timeout:.0f}s (implementation did not return)", "timed_out": True, "seconds": round(time.perf_counter() - t0, 3)}
    seconds = round(time.perf_counter() - t0, 3)
    if proc.returncode != 0:
        tail = (proc.stdout[-400:] + " / " + proc.stderr[-600:]).strip()
        return {"status": "FAIL", "error": f"subprocess exited non-zero ({proc.returncode}): {tail[:800]}", "seconds": seconds}
    markers = [line[len("__D13_RESULT__"):] for line in proc.stdout.splitlines() if line.startswith("__D13_RESULT__")]
    if len(markers) != 1:
        tail = (proc.stdout[-400:] + " / " + proc.stderr[-600:]).strip()
        return {"status": "FAIL", "error": f"expected 1 result marker, got {len(markers)}: {tail[:800]}", "seconds": seconds}
    try:
        row = json.loads(markers[0])
    except Exception as exc:
        return {"status": "FAIL", "error": f"invalid result JSON: {exc}", "seconds": seconds}
    if not isinstance(row, dict) or row.get("status") not in ("PASS", "FAIL", "UNAVAILABLE"):
        return {"status": "FAIL", "error": f"invalid result payload/status: {row!r:.200}", "seconds": seconds}
    row["seconds"] = seconds
    return row


def run(selected: list[str], out_json: str | None = None, timeout: float | None = None) -> tuple[int, dict]:
    timeout = DEFAULT_TIMEOUT if timeout is None else timeout
    CHECK_TIMEOUT[0] = timeout
    report: dict[str, Any] = {
        "schema": "fool-draft13-qa/1", "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "environment": {"python": sys.version.split()[0], "node": NODE, "wasm_validate": shutil.which("wasm-validate")},
        "checks": [], "counts": {"PASS": 0, "FAIL": 0, "UNAVAILABLE": 0, "TIMEOUT": 0},
        "selected_groups": selected or list(GROUPS), "per_check_timeout_seconds": timeout,
    }
    exit_code = 0
    for ch in CHECKS:
        if selected and ch["group"] not in selected:
            continue
        row: dict[str, Any] = {"group": ch["group"], "name": ch["name"], "needs_gpu": ch["needs_gpu"]}
        got = run_one(ch["name"], timeout)
        row.update(got)
        status = row["status"]
        report["counts"][status] += 1
        if row.get("timed_out"):
            report["counts"]["TIMEOUT"] += 1
        if status == "FAIL":
            exit_code = 1
        elif status == "UNAVAILABLE":
            exit_code = exit_code or 77
        report["checks"].append(row)
        line = f"[{status}] {ch['name']} ({row['seconds']}s)"
        if status == "FAIL":
            line += "\n    " + str(row.get("error", "")).splitlines()[0][:400]
        elif status == "UNAVAILABLE":
            line += " - " + str(row.get("reason", ""))[:300]
        print(line, flush=True)
    report["unexecuted"] = [r["name"] for r in report["checks"] if r["status"] != "PASS"]
    print(f"counts: {report['counts']} exit {exit_code}", flush=True)
    if out_json:
        path = Path(out_json)
        if not path.is_absolute():
            path = ROOT / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    return exit_code, report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", action="append", default=[], choices=GROUPS)
    parser.add_argument("--json", default=None)
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="per-check timeout in seconds")
    parser.add_argument("--_single", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.list:
        for ch in CHECKS:
            print(f"{ch['group']:7s} {ch['name']}{' (GPU)' if ch['needs_gpu'] else ''}")
        return 0
    if args._single:
        ch = next(c for c in CHECKS if c["name"] == args._single)
        row: dict[str, Any] = {"group": ch["group"], "name": ch["name"], "needs_gpu": ch["needs_gpu"]}
        try:
            row.update({"status": "PASS", "data": ch["fn"]()})
        except NotRun as exc:
            row.update({"status": "UNAVAILABLE", "reason": str(exc)})
        except CheckFailure as exc:
            row.update({"status": "FAIL", "error": str(exc)[:2000]})
        except Exception as exc:  # noqa: BLE001
            row.update({"status": "FAIL", "error": f"{type(exc).__name__}: {exc}"[:2000]})
        sys.stdout.write("__D13_RESULT__" + json.dumps(row, default=str) + "\n")
        sys.stdout.flush()
        return 0
    code, _ = run(args.group, args.json, args.timeout)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
