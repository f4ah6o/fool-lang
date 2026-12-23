"""Tests for the minimal launcher ``bootstrap/host10.mjs`` (Draft 11, ABI v2)
and its Python binding ``bootstrap/abi.py``.

Run from the repository root:

    python3 bootstrap/tests/test_host10.py -v
    python3 -m unittest bootstrap.tests.test_host10 -v

The tests do not depend on the real compiler driver.  They use a small
hand-assembled mock Wasm module (``build_mock`` below) that implements the
exports and behaviour of ABI v2 (``docs/DRAFT11-ABI.md``; v1 remains described
in ``docs/DRAFT10-ABI.md``):

* ``workspace_required(n)`` returns a capacity guaranteed to hold the header
  plus ``n`` output bytes, ``scratch_required(n)`` the caller-provided scratch
  size; both return ``0xffffffff`` for ``n > MAX_SOURCE_BYTES``.  Variants
  under-report, request an impossible amount, or trap,
* ``compile_v2(input_ptr, input_len, workspace_ptr, capacity, scratch_ptr,
  scratch_len)`` never grows memory.  It checks its request (length over the
  limit, a wrapping range, or too little scratch) and returns 3 without
  touching memory.  Otherwise it XORs every source byte with 0x5a into the
  workspace, rejects the empty source with syntax error 1 at position 0, and
  treats ``ERR:<code>:<pos>`` as a rejected source with that error code and
  position and ``BADREQ...`` as status 3,
* the mock first fills its scratch region with garbage and checks the layout
  itself: input, workspace and scratch must be disjoint, the scratch region
  must hold ``scratch_required(n)`` bytes and the input must be untouched.
  A violation is reported as a trap (a launcher-level failure).  It also
  records the last layout in its scratch header so tests can inspect the
  regions the launcher chose,
* ``result_len`` / ``result_error`` / ``result_position`` read the 32-byte
  header the mock wrote, so the launcher has to use the getters rather than
  peeking at memory,
* a too-small capacity returns 1 without writing past ``workspace_ptr +
  capacity``.  With ``capacity < 32`` the mock does not touch the header at
  all,
* the legacy ``compile`` (v1) export is only present when requested and
  always traps, so a launcher that fell back to it would be caught.

Because the mock's output is a per-byte transform of the input, any mistake in
the input pointer/length, in memory growth, in reading the output length, or
in reusing a previous output is visible in the returned bytes.

The real-driver integration test builds the current compiler with Seed C0 by
default.  Set ``FOOL_HOST10_WASM`` to test a prebuilt compiler Wasm instead.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bootstrap  # noqa: E402
from bootstrap import abi  # noqa: E402

HOST10 = ROOT / "bootstrap" / "host10.mjs"
NODE = os.environ.get("FOOL_NODE", "node")
XOR = 0x5A
INTEGRATION_WASM = os.environ.get("FOOL_HOST10_WASM")

# ---------------------------------------------------------------------------
# Tiny Wasm assembler (only the instructions the mock needs)
# ---------------------------------------------------------------------------

I32 = 0x7F
VOID = 0x40
PAGE = 65536


def uleb(value: int) -> bytes:
    value &= 0xFFFFFFFF
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def sleb(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if (value == 0 and not byte & 0x40) or (value == -1 and byte & 0x40):
            out.append(byte)
            return bytes(out)
        out.append(byte | 0x80)


def vec(items: list[bytes]) -> bytes:
    return uleb(len(items)) + b"".join(items)


def section(section_id: int, payload: bytes) -> bytes:
    return bytes([section_id]) + uleb(len(payload)) + payload


def export_entry(name: str, kind: int, index: int) -> bytes:
    raw = name.encode("ascii")
    return uleb(len(raw)) + raw + bytes([kind]) + uleb(index)


def functype(params: list[int], results: list[int]) -> bytes:
    return b"\x60" + vec([bytes([p]) for p in params]) + vec([bytes([r]) for r in results])


# instruction helpers
def i32_const(value: int) -> bytes:
    return b"\x41" + sleb(value)


def local_get(index: int) -> bytes:
    return b"\x20" + uleb(index)


def local_set(index: int) -> bytes:
    return b"\x21" + uleb(index)


def local_tee(index: int) -> bytes:
    return b"\x22" + uleb(index)


def br(depth: int) -> bytes:
    return b"\x0c" + uleb(depth)


def br_if(depth: int) -> bytes:
    return b"\x0d" + uleb(depth)


def load(offset: int) -> bytes:
    return b"\x28" + uleb(2) + uleb(offset)


def load8(offset: int) -> bytes:
    return b"\x2d" + uleb(0) + uleb(offset)


def store(offset: int) -> bytes:
    return b"\x36" + uleb(2) + uleb(offset)


def store8(offset: int) -> bytes:
    return b"\x3a" + uleb(0) + uleb(offset)


def if_(then_body: bytes, else_body: bytes | None = None) -> bytes:
    out = b"\x04" + bytes([VOID]) + then_body
    if else_body is not None:
        out += b"\x05" + else_body
    return out + b"\x0b"


def block(body: bytes) -> bytes:
    return b"\x02" + bytes([VOID]) + body + b"\x0b"


def loop(body: bytes) -> bytes:
    return b"\x03" + bytes([VOID]) + body + b"\x0b"


def op(code: int) -> bytes:
    return bytes([code])


RETURN = op(0x0F)
UNREACHABLE = op(0x00)
EQZ = op(0x45)
EQ = op(0x46)
LT_U = op(0x49)
GT_U = op(0x4B)
GE_U = op(0x4F)
ADD = op(0x6A)
SUB = op(0x6B)
MUL = op(0x6C)
AND = op(0x71)
XOR_OP = op(0x73)

# ---------------------------------------------------------------------------
# Mock compiler (ABI v2): a hand-assembled Wasm module with no host imports
# ---------------------------------------------------------------------------

MAX_SOURCE_BYTES = 4194304
SENTINEL = 0xFFFFFFFF
LAYOUT_MAGIC = 0x4C415931  # "LAY1": written to the scratch base by compile_v2

# compile_v2() locals, after the six parameters (indices 0..5)
L_I = 6
L_OUT_LEN = 7
L_STATUS = 8
L_ERR = 9
L_POS = 10
L_CODE = 11
L_C = 12
L_FOUND = 13
L_END = 14
L_NEED = 15
LOCAL_COUNT = 10


def _set(local: int, value: int) -> bytes:
    return i32_const(value) + local_set(local)


def _scratch_required_expr() -> bytes:
    """scratch_required(n) = 16 + align8(n) * 3; the sentinel over the limit."""
    return (
        local_get(0) + i32_const(7) + ADD + i32_const(-8) + AND + i32_const(3) + MUL
        + i32_const(16) + ADD
    )


def _mock_scratch_required_body(scratch: str) -> bytes:
    normal = _scratch_required_expr()
    over_limit = local_get(0) + i32_const(MAX_SOURCE_BYTES) + GT_U
    if scratch == "normal":
        return over_limit + if_(i32_const(-1) + RETURN) + normal
    if scratch == "lie_small":
        # Under-reports: half of what the layout needs.
        return over_limit + if_(i32_const(-1) + RETURN) + i32_const(16) + RETURN + normal
    if scratch == "huge":
        # A valid u32 size (about 2 GiB) that cannot be reserved; over-limit
        # lengths still get the sentinel.
        return over_limit + if_(i32_const(-1) + RETURN) + i32_const(0x7FFF0000) + i32_const(2) + MUL
    if scratch == "near_u32":
        return i32_const(0xFFF00000)
    if scratch == "always_sentinel":
        return i32_const(-1)
    if scratch == "trap":
        return UNREACHABLE
    raise ValueError(scratch)


def _mock_workspace_required_body(required: str, huge_from: int | None) -> bytes:
    normal = (
        local_get(0) + i32_const(7) + ADD + i32_const(-8) + AND + i32_const(40) + ADD + i32_const(8) + ADD
    )
    over_limit = local_get(0) + i32_const(MAX_SOURCE_BYTES) + GT_U
    if required == "normal":
        return over_limit + if_(i32_const(-1) + RETURN) + normal
    if required == "exact32":
        return i32_const(32)
    if required == "huge":
        # 2,147,418,112 is a valid u32 but no engine can reserve it; larger
        # lengths still get the sentinel (MAX_SOURCE_BYTES is 4 MiB).
        return over_limit + if_(i32_const(-1) + RETURN) + i32_const(0x7FFF0000)
    if required == "near_u32":
        return i32_const(0xFFF00000)
    if required == "huge_from":
        assert huge_from is not None
        return local_get(0) + i32_const(huge_from) + GE_U + if_(i32_const(0x7FFF0000) + RETURN) + normal
    raise ValueError(required)


def _check_range(ptr: int, length: int) -> bytes:
    """Trap unless ptr + length does not wrap the 32-bit address space."""
    return (
        local_get(ptr) + local_get(length) + ADD + local_get(ptr) + LT_U
        + if_(UNREACHABLE)
    )


def _check_overlap(a_ptr: int, a_len: int, b_ptr: int, b_len: int) -> bytes:
    """Trap unless [a) and [b) are disjoint (empty regions never overlap)."""
    # overlap iff a_ptr < b_ptr + b_len && b_ptr < a_ptr + a_len
    overlap = (
        local_get(a_ptr) + local_get(b_ptr) + local_get(b_len) + ADD + LT_U
        + local_get(b_ptr) + local_get(a_ptr) + local_get(a_len) + ADD + LT_U
        + AND
    )
    return overlap + if_(UNREACHABLE)


def _mock_compile_body(
    *,
    required: str,
    lie_len: bool,
    trap: bool,
    status_override: int | None,
    huge_from: int | None,
    grow_during_call: bool = False,
    corrupt_input: bool = False,
) -> bytes:
    if trap:
        return UNREACHABLE
    if status_override is not None:
        return i32_const(status_override) + RETURN

    code = bytearray()
    # --- request validation (status 3, no memory touched) -------------------
    code += local_get(1) + i32_const(MAX_SOURCE_BYTES) + GT_U + if_(i32_const(3) + RETURN)
    code += _check_range(0, 1)
    code += _check_range(2, 3)
    code += _check_range(4, 5)
    code += local_get(5) + _scratch_required_expr() + LT_U + if_(i32_const(3) + RETURN)
    # The mock only supports input at address 0 and a workspace that follows it.
    code += local_get(0) + if_(UNREACHABLE)
    code += local_get(2) + i32_const(31) + ADD + i32_const(-32) + AND + local_get(1) + LT_U
    code += if_(UNREACHABLE)

    # --- the layout contract: disjoint regions, scratch big enough ---------
    code += _check_overlap(0, 1, 2, 3)
    code += _check_overlap(0, 1, 4, 5)
    code += _check_overlap(2, 3, 4, 5)
    code += local_get(5) + _scratch_required_expr() + LT_U + if_(UNREACHABLE)

    if grow_during_call:
        # A misbehaving compiler that grows memory inside the call.
        # memory.grow(1) followed by the reserved zero memory index byte
        # (V8 reads the index byte right after the opcode; 0 = memory 0);
        # drop the previous page count.
        code += i32_const(1) + op(0x40) + bytes([0]) + op(0x1A)

    # --- scratch starts as garbage; the mock writes its own header there ---
    code += _set(L_I, 0)
    fill = (
        local_get(L_I) + local_get(5) + GE_U + br_if(1)
        + local_get(4) + local_get(L_I) + ADD + i32_const(-91) + store8(0)
        + local_get(L_I) + i32_const(1) + ADD + local_set(L_I) + br(0)
    )
    code += block(loop(fill))
    # Layout record: [magic, input_ptr, input_len, ws_ptr, capacity, scratch_ptr, scratch_len]
    for offset, local in ((0, None), (4, 0), (8, 1), (12, 2), (16, 3), (20, 4), (24, 5)):
        code += local_get(4) + (i32_const(LAYOUT_MAGIC) if local is None else local_get(local)) + store(offset)

    if corrupt_input:
        # A misbehaving compiler that writes into the input region.
        code += local_get(0) + i32_const(0xEE) + store8(0)

    # --- capacity < 32: return 1, writing nothing (header is unspecified) --
    code += local_get(3) + i32_const(32) + LT_U + if_(i32_const(1) + RETURN)

    # Defaults: out_len = input_len, status = 0, error = 0, position = 0.
    code += local_get(1) + local_set(L_OUT_LEN)
    code += _set(L_STATUS, 0) + _set(L_ERR, 0) + _set(L_POS, 0)

    # --- empty input: rejected as syntax error 1 at position 0 ------------
    empty_body = _set(L_STATUS, 2) + _set(L_ERR, 1) + _set(L_OUT_LEN, 0)

    # --- "ERR:<code>:<pos>" -> rejected with that error and position ------
    err_checks = [
        local_get(0) + load8(i) + i32_const(ch) + EQ for i, ch in enumerate(b"ERR:")
    ]
    err_cond = local_get(1) + i32_const(7) + GE_U + err_checks[0] + AND
    for check in err_checks[1:]:
        err_cond += check + AND
    err_body = bytearray()
    err_body += _set(L_I, 4) + _set(L_CODE, 0) + _set(L_FOUND, 0)
    digits_loop = (
        local_get(L_I) + local_get(1) + GE_U + br_if(1)
        + local_get(0) + local_get(L_I) + ADD + load8(0) + local_tee(L_C)
        + i32_const(ord(":")) + EQ
        + if_(_set(L_FOUND, 1) + br(2))
        + local_get(L_CODE) + i32_const(10) + MUL
        + local_get(L_C) + i32_const(48) + SUB + ADD + local_set(L_CODE)
        + local_get(L_I) + i32_const(1) + ADD + local_set(L_I)
        + br(0)
    )
    err_body += block(loop(digits_loop))
    # Position digits after the ':'.
    err_body += local_get(L_I) + i32_const(1) + ADD + local_set(L_I) + _set(L_POS, 0)
    pos_loop = (
        local_get(L_I) + local_get(1) + GE_U + br_if(1)
        + local_get(L_POS) + i32_const(10) + MUL
        + local_get(0) + local_get(L_I) + ADD + load8(0) + i32_const(48) + SUB + ADD
        + local_set(L_POS)
        + local_get(L_I) + i32_const(1) + ADD + local_set(L_I)
        + br(0)
    )
    err_body += block(loop(pos_loop))
    accepted = _set(L_STATUS, 2) + local_get(L_CODE) + local_set(L_ERR) + _set(L_OUT_LEN, 0)
    malformed = _set(L_STATUS, 2) + _set(L_ERR, 1) + _set(L_OUT_LEN, 0)
    # Only a well-formed "ERR:<code>:<pos>" is rejected with its own code;
    # anything else with the prefix is a syntax error at position 0.
    err_then = bytes(err_body) + local_get(L_FOUND) + if_(accepted, malformed)
    else_body = err_cond + if_(err_then)

    # --- "BADREQ..." -> invalid request (status 3) ------------------------
    bad_checks = [
        local_get(0) + load8(i) + i32_const(ch) + EQ for i, ch in enumerate(b"BADREQ")
    ]
    bad_cond = local_get(1) + i32_const(6) + GE_U + bad_checks[0] + AND
    for check in bad_checks[1:]:
        bad_cond += check + AND
    bad_body = _set(L_STATUS, 3) + _set(L_ERR, -1) + _set(L_OUT_LEN, 0)
    else_body += bad_cond + if_(bad_body)

    code += local_get(1) + EQZ + if_(empty_body, else_body)

    # --- write the 32-byte header -----------------------------------------
    for offset, local in ((0, L_OUT_LEN), (4, L_ERR), (8, L_POS), (12, L_STATUS)):
        code += local_get(2) + local_get(local) + store(offset)
    for offset in (16, 20, 24, 28):
        code += local_get(2) + i32_const(0) + store(offset)

    # --- status 0: copy XOR(input) to ws+32, or report capacity shortage ---
    capacity_failure = (
        local_get(2) + i32_const(-1) + store(4)
        + local_get(2) + i32_const(0) + store(8)
        + local_get(2) + i32_const(1) + store(12)
        + i32_const(1) + RETURN
    )
    copy_loop = (
        local_get(L_I) + local_get(1) + GE_U + br_if(1)
        + local_get(2) + i32_const(32) + ADD + local_get(L_I) + ADD
        + local_get(0) + local_get(L_I) + ADD + load8(0) + i32_const(XOR) + XOR_OP
        + store8(0)
        + local_get(L_I) + i32_const(1) + ADD + local_set(L_I)
        + br(0)
    )
    success_body = (
        local_get(3) + i32_const(32) + SUB + local_get(L_OUT_LEN) + LT_U
        + if_(capacity_failure)
        + _set(L_I, 0)
        + block(loop(copy_loop))
    )
    if lie_len:
        # Deliberately broken: claim a result far larger than the workspace.
        success_body += local_get(2) + i32_const(0x7FFFFFFF) + store(0)
    success_body += i32_const(0) + RETURN

    code += local_get(L_STATUS) + EQZ + if_(success_body)
    code += local_get(L_STATUS) + RETURN
    return bytes(code)


def build_mock(
    *,
    required: str = "normal",
    scratch: str = "normal",
    huge_from: int | None = None,
    min_pages: int = 1,
    max_pages: int | None = None,
    lie_len: bool = False,
    trap: bool = False,
    status_override: int | None = None,
    grow_during_call: bool = False,
    corrupt_input: bool = False,
    omit_exports: tuple[str, ...] = (),
    omit_memory: bool = False,
    with_legacy: bool = False,
) -> bytes:
    """Assemble the mock compiler Wasm described in the module docstring.

    Exports: compile_v2 (type 0: six i32 parameters), scratch_required,
    workspace_required, result_len, result_error, result_position (type 1) and
    memory.  ``with_legacy`` additionally exports ``compile`` (type 2), a v1
    entry point that always traps.
    """
    types = vec([
        functype([I32] * 6, [I32]),              # compile_v2
        functype([I32], [I32]),                  # getters / size queries
        functype([I32, I32, I32, I32], [I32]),   # legacy compile (traps)
    ])
    names = ("compile_v2", "scratch_required", "workspace_required", "result_len", "result_error", "result_position")
    function_types = [0, 1, 1, 1, 1, 1] + ([2] if with_legacy else [])
    functions = vec([uleb(t) for t in function_types])
    if max_pages is None:
        limits = bytes([0x00]) + uleb(min_pages)
    else:
        limits = bytes([0x01]) + uleb(min_pages) + uleb(max_pages)
    memory = vec([limits])

    exports = []
    if not omit_memory:
        exports.append(export_entry("memory", 2, 0))
    for index, name in enumerate(names):
        if name not in omit_exports:
            exports.append(export_entry(name, 0, index))
    if with_legacy and "compile" not in omit_exports:
        exports.append(export_entry("compile", 0, 6))

    compile_body = _mock_compile_body(
        required=required,
        lie_len=lie_len,
        trap=trap,
        status_override=status_override,
        huge_from=huge_from,
        grow_during_call=grow_during_call,
        corrupt_input=corrupt_input,
    )
    bodies = [
        compile_body,
        _mock_scratch_required_body(scratch),
        _mock_workspace_required_body(required, huge_from),
        local_get(0) + load(0),   # result_len
        local_get(0) + load(4),   # result_error
        local_get(0) + load(8),   # result_position
    ]
    if with_legacy:
        bodies.append(UNREACHABLE)
    code_entries = []
    for index, body in enumerate(bodies):
        if index == 0:
            locals_vec = uleb(1) + uleb(LOCAL_COUNT) + bytes([I32])
        else:
            locals_vec = uleb(0)
        encoded = locals_vec + body + b"\x0b"
        code_entries.append(uleb(len(encoded)) + encoded)

    return (
        b"\x00asm\x01\x00\x00\x00"
        + section(1, types)
        + section(3, functions)
        + section(5, memory)
        + section(7, vec(exports))
        + section(10, vec(code_entries))
    )


def expected_output(data: bytes) -> bytes:
    return bytes(b ^ XOR for b in data)


def encode_b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


# ---------------------------------------------------------------------------
# Direct launcher tests (stdin JSON protocol)
# ---------------------------------------------------------------------------


def run_host(request: dict | str, *, cwd: Path | None = None, host: Path = HOST10) -> subprocess.CompletedProcess:
    payload = request if isinstance(request, str) else json.dumps(request)
    return subprocess.run(
        [NODE, str(host)],
        input=payload,
        capture_output=True,
        text=True,
        cwd=str(cwd or ROOT),
        check=False,
    )


def protocol(wasm: bytes, cases: list, **kwargs) -> list[dict]:
    proc = run_host({"wasm": encode_b64(wasm), "cases": cases}, **kwargs)
    if proc.returncode != 0:
        raise AssertionError("host10 exited %d: %s" % (proc.returncode, proc.stderr))
    answers = json.loads(proc.stdout)
    if not isinstance(answers, list) or len(answers) != len(cases):
        raise AssertionError("unexpected answers: %r" % (answers,))
    return answers


class MockModuleTests(unittest.TestCase):
    """The mock itself is a valid Wasm module and behaves as documented."""

    def test_mock_validates_with_wabt_when_available(self) -> None:
        wat_validate = shutil.which("wasm-validate")
        if wat_validate is None:
            self.skipTest("wasm-validate is not installed")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mock.wasm"
            path.write_bytes(build_mock())
            proc = subprocess.run([wat_validate, str(path)], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)


class HostSuccessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mock = build_mock()

    def test_success_returns_xor_output_and_status_fields(self) -> None:
        source = b"fn f(x: u32) -> u32 { return x + 1 }\n"
        [result] = protocol(self.mock, [{"source": source.decode()}])
        self.assertEqual(result["status"], 0)
        self.assertIs(result["ok"], True)
        self.assertEqual(result["error"], 0)
        self.assertIsNone(result["error_name"])
        self.assertEqual(result["position"], 0)
        self.assertEqual(result["input_bytes"], len(source))
        self.assertEqual(result["bytes"], len(source))
        self.assertEqual(base64.b64decode(result["binary"]), expected_output(source))
        self.assertGreaterEqual(result["capacity"], 32 + len(source))
        self.assertEqual(result["workspace_required"], result["capacity"])
        self.assertEqual(result["workspace_ptr"] % 4, 0)
        self.assertGreaterEqual(result["workspace_ptr"], len(source))

    def test_utf8_source_is_passed_as_utf8_bytes(self) -> None:
        source = "fn 加算(λ: u32) -> u32 { return λ + 1 } // 日本語"
        raw = source.encode("utf-8")
        [result] = protocol(self.mock, [{"source": source}])
        self.assertEqual(result["status"], 0, result)
        self.assertEqual(result["input_bytes"], len(raw))
        self.assertEqual(base64.b64decode(result["binary"]), expected_output(raw))

    def test_empty_source_is_rejected_as_syntax_error_at_zero(self) -> None:
        for case in ({"source": ""}, {"source_base64": ""}):
            with self.subTest(case=case):
                [result] = protocol(self.mock, [case])
                self.assertEqual(result["status"], 2)
                self.assertIs(result["ok"], False)
                self.assertEqual(result["error"], 1)
                self.assertEqual(result["error_name"], "syntax")
                self.assertEqual(result["position"], 0)
                self.assertEqual(result["input_bytes"], 0)
                self.assertNotIn("binary", result)
                self.assertIn("byte 0", result["message"])

    def test_python_wrapper_returns_a_single_result_mapping(self) -> None:
        result = abi.compile(self.mock, b"x")
        self.assertIsInstance(result, dict)
        self.assertEqual(result["status"], 0)
        self.assertEqual(result["binary"], expected_output(b"x"))

    def test_capacity_override_exact_boundary(self) -> None:
        source = b"ABCD"
        exact = 32 + len(source)
        [ok] = protocol(self.mock, [{"source": source.decode(), "capacity": exact}])
        self.assertEqual(ok["status"], 0, ok)
        self.assertEqual(base64.b64decode(ok["binary"]), expected_output(source))
        [short] = protocol(self.mock, [{"source": source.decode(), "capacity": exact - 1}])
        self.assertEqual(short["status"], 1)
        self.assertIs(short["ok"], False)
        self.assertEqual(short["required_bytes"], len(source))
        self.assertEqual(short["error"], 0xFFFFFFFF)
        self.assertEqual(short["error_name"], "capacity")
        self.assertNotIn("binary", short)
        self.assertIn("required output length is 4 bytes", short["message"])

    def test_capacity_below_header_reports_unknown_required_length(self) -> None:
        for capacity in (0, 1, 31):
            with self.subTest(capacity=capacity):
                [result] = protocol(self.mock, [{"source": "AB", "capacity": capacity}])
                self.assertEqual(result["status"], 1)
                self.assertEqual(result["capacity"], capacity)
                self.assertIsNone(result["required_bytes"])
                self.assertEqual(result["error"], 0xFFFFFFFF)
                self.assertEqual(result["error_name"], "capacity")
                self.assertNotIn("binary", result)

    def test_capacity_exactly_header_but_not_output(self) -> None:
        [result] = protocol(self.mock, [{"source": "AB", "capacity": 32}])
        self.assertEqual(result["status"], 1)
        self.assertEqual(result["required_bytes"], 2)
        self.assertEqual(result["error"], 0xFFFFFFFF)

    def test_underreporting_workspace_required_yields_status_one(self) -> None:
        mock = build_mock(required="exact32")
        source = b"12345678"
        [result] = protocol(mock, [{"source": source.decode()}])
        self.assertEqual(result["status"], 1)
        self.assertEqual(result["workspace_required"], 32)
        self.assertEqual(result["capacity"], 32)
        self.assertEqual(result["required_bytes"], len(source))
        self.assertNotIn("binary", result)
        # With enough capacity explicitly granted, the same mock succeeds.
        [ok] = protocol(mock, [{"source": source.decode(), "capacity": 32 + len(source)}])
        self.assertEqual(ok["status"], 0)
        self.assertEqual(base64.b64decode(ok["binary"]), expected_output(source))


class HostErrorReportingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mock = build_mock()

    def test_every_error_code_is_reported_with_position(self) -> None:
        expected = {
            1: "syntax",
            2: "type",
            3: "name",
            4: "integer_range",
            5: "duplicate",
            6: "control_flow",
            7: "read_only_assignment",
        }
        cases = [{"source": "ERR:%d:%d" % (code, code * 3)} for code in expected]
        results = protocol(self.mock, cases)
        for code, (result, case) in zip(expected.items(), zip(results, cases), strict=True):
            number, name = code
            with self.subTest(error=number):
                self.assertEqual(result["status"], 2)
                self.assertIs(result["ok"], False)
                self.assertEqual(result["error"], number)
                self.assertEqual(result["error_name"], name)
                self.assertEqual(result["position"], number * 3)
                self.assertNotIn("binary", result)
                self.assertIn("byte %d" % (number * 3), result["message"])
                self.assertIn(name, result["message"])
                self.assertEqual(result["input_bytes"], len(case["source"].encode()))

    def test_unknown_error_code_and_large_unsigned_position(self) -> None:
        results = protocol(
            self.mock,
            [
                {"source": "ERR:42:9"},
                {"source": "ERR:4:4294967295"},
                {"source": "ERR:7:0"},
            ],
        )
        unknown, large, zero = results
        self.assertEqual((unknown["status"], unknown["error"], unknown["error_name"]), (2, 42, "unknown"))
        self.assertEqual(unknown["position"], 9)
        self.assertEqual((large["status"], large["error"], large["error_name"]), (2, 4, "integer_range"))
        self.assertEqual(large["position"], 0xFFFFFFFF)
        self.assertEqual((zero["status"], zero["error"], zero["position"]), (2, 7, 0))

    def test_status_three_invalid_request(self) -> None:
        [result] = protocol(self.mock, [{"source": "BADREQ and more"}])
        self.assertEqual(result["status"], 3)
        self.assertIs(result["ok"], False)
        self.assertEqual(result["error"], 0xFFFFFFFF)
        self.assertEqual(result["error_name"], "invalid_request")
        self.assertEqual(result["position"], 0)
        self.assertNotIn("binary", result)
        self.assertIn("invalid", result["message"])

    def test_compile_trap_is_a_host_error_not_a_compile_failure(self) -> None:
        mock = build_mock(trap=True)
        results = protocol(mock, [{"source": "a"}, {"source": "b"}])
        for result in results:
            self.assertIsNone(result["status"])
            self.assertIs(result["ok"], False)
            self.assertEqual(result["host_error"], "compile_v2_trapped")
            self.assertIn("unreachable", result["message"])
            self.assertNotIn("binary", result)

    def test_unexpected_status_is_a_host_error(self) -> None:
        mock = build_mock(status_override=9)
        [result] = protocol(mock, [{"source": "a"}])
        self.assertIsNone(result["status"])
        self.assertEqual(result["host_error"], "unexpected_status")
        self.assertIn("status 9", result["message"])

    def test_result_len_beyond_capacity_is_rejected_without_reading(self) -> None:
        mock = build_mock(lie_len=True)
        [result] = protocol(mock, [{"source": "abcd"}])
        self.assertIsNone(result["status"])
        self.assertEqual(result["host_error"], "result_exceeds_capacity")
        self.assertIn("2147483647", result["message"])
        self.assertNotIn("binary", result)

    def test_memory_grow_failure_is_a_host_error_and_next_case_still_runs(self) -> None:
        # The mock has at most two pages; a 0x7fff0000-byte workspace cannot fit.
        mock = build_mock(required="huge_from", huge_from=10, max_pages=2)
        results = protocol(mock, [{"source": "this input is long enough to fail"}, {"source": "ok"}])
        failed, ok = results
        self.assertIsNone(failed["status"])
        self.assertEqual(failed["host_error"], "memory_grow_failed")
        self.assertNotIn("binary", failed)
        self.assertEqual(ok["status"], 0, ok)
        self.assertEqual(base64.b64decode(ok["binary"]), expected_output(b"ok"))

    def test_invalid_cases_are_reported_per_case_and_do_not_abort(self) -> None:
        cases = [
            {"source": 123},
            {},
            {"source": "a", "source_base64": "YQ=="},
            {"source": "a", "capacity": -1},
            {"source": "a", "capacity": 1.5},
            {"source": "a", "capacity": 4294967296},
            {"source_base64": "not base64!"},
            "a plain string is not a case object",
            {"source": "ok"},
        ]
        results = protocol(self.mock, cases)
        for result in results[:-1]:
            self.assertIsNone(result["status"], result)
            self.assertEqual(result["host_error"], "invalid_case", result)
        self.assertEqual(results[-1]["status"], 0)
        self.assertEqual(base64.b64decode(results[-1]["binary"]), expected_output(b"ok"))

    def test_malformed_requests_and_unusable_wasm_exit_with_code_two(self) -> None:
        bad_requests = [
            "not json",
            "[]",
            json.dumps({"wasm": 123, "cases": []}),
            json.dumps({"wasm": encode_b64(self.mock), "cases": {}}),
            json.dumps({"wasm": "!!!!", "cases": []}),
            json.dumps({"wasm": encode_b64(b"not wasm"), "cases": []}),
        ]
        for request in bad_requests:
            with self.subTest(request=request[:40]):
                proc = run_host(request)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertTrue(proc.stderr.startswith("host10: "), proc.stderr)

    def test_missing_exports_or_memory_are_fatal_with_a_clear_message(self) -> None:
        for name in (
            "compile_v2",
            "scratch_required",
            "workspace_required",
            "result_len",
            "result_error",
            "result_position",
        ):
            with self.subTest(export=name):
                mock = build_mock(omit_exports=(name,))
                proc = run_host({"wasm": encode_b64(mock), "cases": [{"source": "a"}]})
                self.assertEqual(proc.returncode, 2)
                self.assertIn("'%s'" % name, proc.stderr)
        proc = run_host({"wasm": encode_b64(build_mock(omit_memory=True)), "cases": []})
        self.assertEqual(proc.returncode, 2)
        self.assertIn("memory", proc.stderr)


# ---------------------------------------------------------------------------
# Reuse of one instance across cases
# ---------------------------------------------------------------------------


class HostReuseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mock = build_mock()

    def test_sequence_of_varying_lengths_does_not_reuse_stale_output(self) -> None:
        sources = [
            b"first-case-is-the-longest-one",
            b"ab",
            b"",
            b"third",
            b"ERR:2:1",
            b"z",
            b"BADREQ",
            b"12345678",
            b"q",
        ]
        results = protocol(self.mock, [{"source": s.decode()} for s in sources])
        self.assertEqual(len(results), len(sources))
        for source, result in zip(sources, results, strict=True):
            with self.subTest(source=source):
                if source == b"":
                    self.assertEqual(result["status"], 2)
                    self.assertEqual(result["error_name"], "syntax")
                    self.assertNotIn("binary", result)
                elif source == b"ERR:2:1":
                    self.assertEqual(result["status"], 2)
                    self.assertEqual((result["error"], result["position"]), (2, 1))
                    self.assertNotIn("binary", result)
                elif source == b"BADREQ":
                    self.assertEqual(result["status"], 3)
                    self.assertNotIn("binary", result)
                else:
                    self.assertEqual(result["status"], 0, result)
                    output = base64.b64decode(result["binary"])
                    self.assertEqual(output, expected_output(source))
                    self.assertEqual(len(output), len(source))
                    self.assertEqual(result["bytes"], len(source))
                    # No tail of the previous (possibly longer) output survives.
                    self.assertNotIn(b"\x00", output)

    def test_success_after_error_does_not_return_stale_bytes(self) -> None:
        results = protocol(
            self.mock,
            [
                {"source": "a much longer successful source"},
                {"source": "ERR:1:0"},
                {"source": "hi"},
                {"source": "BADREQ"},
                {"source": "ho"},
            ],
        )
        self.assertEqual(results[0]["status"], 0)
        self.assertEqual(results[1]["status"], 2)
        self.assertNotIn("binary", results[1])
        self.assertEqual(results[2]["status"], 0)
        self.assertEqual(base64.b64decode(results[2]["binary"]), expected_output(b"hi"))
        self.assertEqual(results[3]["status"], 3)
        self.assertNotIn("binary", results[3])
        self.assertEqual(results[4]["status"], 0)
        self.assertEqual(base64.b64decode(results[4]["binary"]), expected_output(b"ho"))

    def test_memory_grows_between_cases_and_output_is_still_copied(self) -> None:
        sizes = [1, 70000, 3, 8, 9, 15, 16, 17, 65535, 65536, 65537, 200000, 7, 131072, 0, 2]
        cases = []
        sources = []
        for index, size in enumerate(sizes):
            data = bytes(((i * 37 + index * 101 + 11) & 0xFF) for i in range(size))
            sources.append(data)
            cases.append({"source_base64": encode_b64(data)})
        results = protocol(self.mock, cases)
        for index, (source, result) in enumerate(zip(sources, results, strict=True)):
            with self.subTest(index=index, size=len(source)):
                if not source:
                    self.assertEqual(result["status"], 2)
                    self.assertEqual(result["position"], 0)
                    continue
                self.assertEqual(result["status"], 0, result)
                output = base64.b64decode(result["binary"])
                self.assertEqual(len(output), len(source))
                self.assertEqual(output, expected_output(source))
                # The workspace must not overlap the input bytes.
                self.assertGreaterEqual(result["workspace_ptr"], len(source))

    def test_large_first_case_grows_memory_from_initial_pages(self) -> None:
        source = bytes((i * 13 + 7) & 0xFF for i in range(180000))
        [result] = protocol(self.mock, [{"source_base64": encode_b64(source)}])
        self.assertEqual(result["status"], 0, result)
        self.assertEqual(base64.b64decode(result["binary"]), expected_output(source))

    def test_capacity_failure_does_not_poison_later_cases(self) -> None:
        results = protocol(
            self.mock,
            [
                {"source": "abcdefgh", "capacity": 32},
                {"source": "abcdefgh"},
                {"source": "abcdefgh", "capacity": 0},
                {"source": "xyz"},
            ],
        )
        self.assertEqual([r["status"] for r in results], [1, 0, 1, 0])
        self.assertEqual(base64.b64decode(results[1]["binary"]), expected_output(b"abcdefgh"))
        self.assertEqual(base64.b64decode(results[3]["binary"]), expected_output(b"xyz"))
        # The last capacity failure has capacity < 32, so the header (which the
        # previous success left populated) is unspecified and must not be read.
        self.assertEqual(results[2]["capacity"], 0)
        self.assertIsNone(results[2]["required_bytes"])
        self.assertEqual(results[2]["error"], 0xFFFFFFFF)


# ---------------------------------------------------------------------------
# ABI v2: caller-provided scratch, region layout and high-water reuse
# ---------------------------------------------------------------------------


def align8(value: int) -> int:
    return (value + 7) & ~7


def mock_workspace_required(length: int) -> int:
    return align8(length) + 48


def mock_scratch_required(length: int) -> int:
    return align8(length) * 3 + 16


class AbiV2LayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mock = build_mock()

    def test_normal_call_reports_three_disjoint_regions_and_v2_abi(self) -> None:
        for size in (1, 7, 8, 9, 1000, 65536):
            with self.subTest(size=size):
                source = bytes((i * 7 + 3) & 0xFF for i in range(size))
                # A fixed manual capacity keeps the layout below one page;
                # larger layouts are covered by the high-water tests.
                [result] = protocol(self.mock, [{"source_base64": encode_b64(source), "capacity": 200000}])
                self.assertEqual(result["status"], 0, result)
                self.assertEqual(result["abi_version"], 2)
                self.assertEqual(result["input_ptr"], 0)
                self.assertEqual(result["input_bytes"], size)
                ws = align8(size)
                cap = 200000
                scratch = align8(ws + cap)
                need = mock_scratch_required(size)
                self.assertEqual(result["workspace_required"], mock_workspace_required(size))
                self.assertEqual(result["capacity"], cap)
                self.assertEqual(result["workspace_ptr"], ws)
                self.assertEqual(result["scratch_required"], need)
                self.assertEqual(result["scratch_len"], need)
                self.assertEqual(result["scratch_ptr"], scratch)
                # Ascending, 8-byte aligned, pairwise disjoint.
                for ptr in (result["workspace_ptr"], result["scratch_ptr"]):
                    self.assertEqual(ptr % 8, 0)
                self.assertLessEqual(0 + size, ws)
                self.assertLessEqual(ws + cap, scratch)
                self.assertGreaterEqual(result["memory_before"], scratch + need)
                self.assertEqual(result["memory_before"], result["memory_after"])
                self.assertEqual(result["memory_before"] % PAGE, 0)
                self.assertEqual(base64.b64decode(result["binary"]), expected_output(source))

    def test_v1_only_module_is_rejected_and_legacy_compile_is_never_called(self) -> None:
        # A v1-only module: the five Draft 10 exports, no compile_v2/scratch_required.
        v1_only = build_mock(omit_exports=("compile_v2", "scratch_required"))
        proc = run_host({"wasm": encode_b64(v1_only), "cases": [{"source": "a"}]})
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(proc.stdout, "")
        self.assertIn("compile_v2", proc.stderr)
        # A module that exports v2 and a legacy compile that traps: if the
        # launcher called the legacy export, every result would be a host error.
        with_legacy = build_mock(with_legacy=True)
        results = protocol(with_legacy, [{"source": "x"}, {"source": "abcd"}, {"source": ""}])
        self.assertEqual([r["status"] for r in results], [0, 0, 2])
        self.assertEqual(base64.b64decode(results[0]["binary"]), expected_output(b"x"))
        self.assertEqual(base64.b64decode(results[1]["binary"]), expected_output(b"abcd"))
        self.assertEqual(results[2]["error_name"], "syntax")

    def test_size_query_trap_and_memory_growth_failure_are_clear_host_failures(self) -> None:
        # A trapping size query is a host failure, not a compile failure.  A
        # size that is valid as a u32 but cannot be reserved is a memory grow
        # failure before compile_v2 is called; nothing was grown.  V8 commits
        # large (uncommitted) memory lazily, so "huge" is capped at two pages.
        for variant, host_error in (
            (build_mock(scratch="trap"), "scratch_required_trapped"),
            (build_mock(required="huge", max_pages=2), "memory_grow_failed"),
            (build_mock(scratch="huge", max_pages=2), "memory_grow_failed"),
        ):
            with self.subTest(host_error=host_error):
                [result] = protocol(variant, [{"source": "abc"}])
                self.assertIsNone(result["status"], result)
                self.assertIs(result["ok"], False)
                self.assertEqual(result["host_error"], host_error)
                self.assertNotIn("binary", result)
                self.assertEqual(result["memory_before"], result["memory_after"])

    def test_over_limit_length_is_rejected_by_the_host_with_the_sentinel(self) -> None:
        # The mock's size queries return 0xffffffff for lengths above
        # MAX_SOURCE_BYTES.  A protocol case that long is impractical to send,
        # so the launcher's handling of the sentinel is tested directly against
        # the mock exports with Node: the sentinel is never treated as a size.
        self.assertEqual(MAX_SOURCE_BYTES, 4194304)
        self.assertEqual(abi.MAX_SOURCE_BYTES, MAX_SOURCE_BYTES)
        self.assertEqual(abi.SIZE_SENTINEL, SENTINEL)
        self.assertEqual(abi.ABI_VERSION, 2)
        script = """
import { readFileSync } from 'node:fs';
const { instance } = await WebAssembly.instantiate(readFileSync(process.argv[2]), {});
const e = instance.exports;
const out = {};
for (const n of [4194304, 4194305, 0xffffffff]) {
  out[n] = { ws: e.workspace_required(n) >>> 0, sc: e.scratch_required(n) >>> 0 };
}
process.stdout.write(JSON.stringify(out));
"""
        with tempfile.TemporaryDirectory(prefix="fool-host10-sentinel-") as tmp:
            wasm_path = Path(tmp) / "mock.wasm"
            wasm_path.write_bytes(self.mock)
            script_path = Path(tmp) / "check.mjs"
            script_path.write_text(script, encoding="utf-8")
            proc = subprocess.run([NODE, str(script_path), str(wasm_path)], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
        self.assertEqual(out[str(MAX_SOURCE_BYTES)], {
            "ws": mock_workspace_required(MAX_SOURCE_BYTES),
            "sc": mock_scratch_required(MAX_SOURCE_BYTES),
        })
        self.assertEqual(out[str(MAX_SOURCE_BYTES + 1)], {"ws": SENTINEL, "sc": SENTINEL})
        self.assertEqual(out["4294967295"], {"ws": SENTINEL, "sc": SENTINEL})
        # The launcher's own sentinel handling is exercised in
        # test_launcher_rejects_over_limit_lengths_with_the_sentinel; the
        # explicit rejection is also required in the source.
        text = HOST10.read_text(encoding="utf-8")
        self.assertIn("if (value === SENTINEL)", text)
        self.assertIn("size_over_limit", text)
        self.assertIn("MAX_SOURCE_BYTES = 4194304", text)

    def test_launcher_rejects_over_limit_lengths_with_the_sentinel(self) -> None:
        # Send a real request whose source is over the limit (4 MiB + 1 bytes).
        # The compiler is the mock, whose size queries return the sentinel.
        raw = b"a" * (MAX_SOURCE_BYTES + 1)
        [result] = protocol(self.mock, [{"source_base64": encode_b64(raw)}])
        self.assertIsNone(result["status"], result)
        self.assertIs(result["ok"], False)
        self.assertEqual(result["host_error"], "size_over_limit")
        self.assertIn("workspace_required", result["message"])
        self.assertIn("4194305", result["message"])
        self.assertIn("0xffffffff", result["message"])
        self.assertIn("4194304", result["message"])
        self.assertNotIn("binary", result)
        # Nothing was allocated for the over-limit request.
        self.assertEqual(result["memory_before"], result["memory_after"])
        self.assertIsNone(result["workspace_ptr"])
        # Exactly at the limit is allowed by the size queries (the layout may
        # still be too large for memory, which is a different, clear failure).
        [at_limit] = protocol(self.mock, [{"source_base64": encode_b64(b"a" * MAX_SOURCE_BYTES)}])
        self.assertNotEqual(at_limit.get("host_error"), "size_over_limit", at_limit)

    def test_scratch_sentinel_is_reported_separately(self) -> None:
        # A compiler whose workspace_required answers normally but whose
        # scratch_required returns the sentinel for every length.
        sentinel_scratch = build_mock(scratch="always_sentinel")
        [result] = protocol(sentinel_scratch, [{"source": "abc"}])
        self.assertIsNone(result["status"], result)
        self.assertEqual(result["host_error"], "size_over_limit")
        self.assertIn("scratch_required", result["message"])
        self.assertIsNone(result["scratch_ptr"])
        self.assertNotIn("binary", result)
        self.assertEqual(result["memory_before"], result["memory_after"])

    def test_manual_capacity_is_used_and_regions_stay_disjoint(self) -> None:
        source = b"0123456789abcdef"
        cap = 64
        [result] = protocol(self.mock, [{"source": source.decode(), "capacity": cap}])
        self.assertEqual(result["status"], 0, result)
        self.assertEqual(result["capacity"], cap)
        self.assertEqual(result["workspace_required"], mock_workspace_required(len(source)))
        ws = result["workspace_ptr"]
        scratch = result["scratch_ptr"]
        self.assertEqual(ws, align8(len(source)))
        self.assertEqual(scratch, align8(ws + cap))
        self.assertLessEqual(ws + cap, scratch)
        self.assertEqual(result["scratch_len"], mock_scratch_required(len(source)))
        self.assertEqual(base64.b64decode(result["binary"]), expected_output(source))
        # Too small: status 1, header only when capacity >= 32, never past it.
        for capacity, required in ((0, None), (8, None), (31, None), (32, 16), (47, 16)):
            with self.subTest(capacity=capacity):
                [short] = protocol(self.mock, [{"source": source.decode(), "capacity": capacity}])
                self.assertEqual(short["status"], 1)
                self.assertEqual(short["capacity"], capacity)
                self.assertEqual(short["required_bytes"], required)
                self.assertEqual(short["workspace_ptr"], ws)
                self.assertEqual(short["scratch_ptr"], align8(ws + capacity))
                self.assertNotIn("binary", short)

    def test_compiler_that_grows_memory_during_a_call_is_reported(self) -> None:
        [result] = protocol(build_mock(grow_during_call=True), [{"source": "abc"}])
        self.assertIsNone(result["status"], result)
        self.assertEqual(result["host_error"], "unexpected_memory_growth")
        self.assertEqual(result["memory_after"], result["memory_before"] + PAGE)
        self.assertNotIn("binary", result)

    def test_mock_detects_overlapping_or_undersized_regions(self) -> None:
        # Negative control for the mock itself: calling compile_v2 directly with
        # a scratch region that overlaps the workspace traps, and a too-small
        # scratch returns 3.
        script = """
import { readFileSync } from 'node:fs';
const wasm = readFileSync(process.argv[2]);
const { instance } = await WebAssembly.instantiate(wasm, {});
const e = instance.exports;
const src = Buffer.from('abc');
const ws = 8, cap = 80, sp = 88;
new Uint8Array(e.memory.buffer, 0, src.length).set(src);
const out = {};
out.small = e.compile_v2(0, 3, ws, cap, sp, 0);           // scratch too small
out.overlong = e.compile_v2(0, 4194305, ws, cap, sp, 20000000);
out.ok = e.compile_v2(0, 3, ws, cap, sp, 64);
process.stdout.write(JSON.stringify(out));
"""
        with tempfile.TemporaryDirectory(prefix="fool-host10-mockcheck-") as tmp:
            wasm_path = Path(tmp) / "mock.wasm"
            wasm_path.write_bytes(self.mock)
            script_path = Path(tmp) / "check.mjs"
            script_path.write_text(script, encoding="utf-8")
            proc = subprocess.run([NODE, str(script_path), str(wasm_path)], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["small"], 3)
            self.assertEqual(out["overlong"], 3)
            self.assertEqual(out["ok"], 0)

    def test_overlapping_scratch_traps_the_mock(self) -> None:
        script = """
import { readFileSync } from 'node:fs';
const wasm = readFileSync(process.argv[2]);
const { instance } = await WebAssembly.instantiate(wasm, {});
const e = instance.exports;
const src = Buffer.from('abc');
new Uint8Array(e.memory.buffer, 0, src.length).set(src);
try { e.compile_v2(0, 3, 8, 80, 8 + 16, 64); process.stdout.write('NO TRAP'); }
catch (err) { process.stdout.write('TRAP ' + err.message); }
"""
        with tempfile.TemporaryDirectory(prefix="fool-host10-mockcheck-") as tmp:
            wasm_path = Path(tmp) / "mock.wasm"
            wasm_path.write_bytes(self.mock)
            script_path = Path(tmp) / "check.mjs"
            script_path.write_text(script, encoding="utf-8")
            proc = subprocess.run([NODE, str(script_path), str(wasm_path)], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(proc.stdout.startswith("TRAP "), proc.stdout)


class HighWaterReuseTests(unittest.TestCase):
    """Repeated mixed small/large/small calls on ONE instance keep memory at the
    first maximum and return exactly what a fresh instance returns."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.mock = build_mock()

    def _source(self, index: int, size: int) -> bytes:
        return bytes(((i * 37 + index * 101 + 11) & 0xFF) for i in range(size))

    def test_small_large_small_on_one_instance_stays_at_high_water(self) -> None:
        sizes = [3, 20, 65537, 5, 131072, 1, 65536, 2, 200000, 7, 4, 65535, 8, 9, 15, 16, 17, 300000, 2, 3]
        sources = [self._source(i, n) for i, n in enumerate(sizes)]
        cases = [{"source_base64": encode_b64(s)} for s in sources]
        results = protocol(self.mock, cases)
        fresh = [protocol(self.mock, [case])[0] for case in cases]
        peak = 0
        for i, (source, result, f) in enumerate(zip(sources, results, fresh, strict=True)):
            with self.subTest(index=i, size=len(source)):
                self.assertEqual(result["status"], 0, result)
                self.assertEqual(result["binary"], f["binary"])
                self.assertEqual(result["bytes"], len(source))
                self.assertEqual(base64.b64decode(result["binary"]), expected_output(source))
                for key in ("input_ptr", "input_bytes", "capacity", "workspace_ptr", "scratch_ptr", "scratch_len", "workspace_required", "scratch_required"):
                    self.assertEqual(result[key], f[key], key)
                total = result["scratch_ptr"] + result["scratch_len"]
                peak = max(peak, -(-total // PAGE) * PAGE)
                self.assertEqual(result["memory_after"], result["memory_before"])
                # Memory is never below the high-water mark and never above it.
                self.assertEqual(result["memory_before"], peak)
                self.assertEqual(result["memory_after"], peak)
                # Disjoint regions for every call, even when earlier calls were larger.
                self.assertLessEqual(result["input_bytes"], result["workspace_ptr"])
                self.assertLessEqual(result["workspace_ptr"] + result["capacity"], result["scratch_ptr"])
                self.assertLessEqual(result["scratch_ptr"] + result["scratch_len"], peak)
        # Only the first call (3 bytes, one page) did not grow; growth happened
        # exactly when the high-water mark rose, never on the smaller calls.
        before = [r["memory_before"] for r in results]
        after = [r["memory_after"] for r in results]
        self.assertEqual(before, after)
        self.assertEqual(before[0], PAGE)
        # Once the maximum (300000-byte source) is reached, nothing grows after.
        max_index = sizes.index(max(sizes))
        self.assertEqual(len(set(after[max_index:])), 1)
        self.assertEqual(after[-1], after[max_index])

    def test_failures_between_successes_do_not_grow_memory_or_poison_results(self) -> None:
        big = self._source(1, 70000)
        small = self._source(2, 5)
        cases = [
            {"source_base64": encode_b64(big)},
            {"source_base64": encode_b64(small), "capacity": 32},
            {"source_base64": encode_b64(small), "capacity": 0},
            {"source": ""},
            {"source": "ERR:4:3"},
            {"source": "BADREQ"},
            {"source_base64": encode_b64(small)},
            {"source_base64": encode_b64(big)},
        ]
        results = protocol(self.mock, cases)
        self.assertEqual([r["status"] for r in results], [0, 1, 1, 2, 2, 3, 0, 0])
        fresh_big = protocol(self.mock, [{"source_base64": encode_b64(big)}])[0]
        fresh_small = protocol(self.mock, [{"source_base64": encode_b64(small)}])[0]
        self.assertEqual(results[0]["binary"], fresh_big["binary"])
        self.assertEqual(results[7]["binary"], fresh_big["binary"])
        self.assertEqual(results[6]["binary"], fresh_small["binary"])
        self.assertEqual(results[3]["error_name"], "syntax")
        self.assertEqual(results[4]["position"], 3)
        self.assertEqual(results[5]["error_name"], "invalid_request")
        # Every case after the first large one stayed at the same high-water mark.
        self.assertEqual({r["memory_before"] for r in results}, {results[0]["memory_before"]})
        self.assertEqual({r["memory_after"] for r in results}, {results[0]["memory_before"]})

    def test_capacity_override_larger_than_requested_moves_scratch_region(self) -> None:
        source = self._source(3, 100)
        cases = [
            {"source_base64": encode_b64(source)},
            {"source_base64": encode_b64(source), "capacity": 200000},
            {"source_base64": encode_b64(source)},
        ]
        results = protocol(self.mock, cases)
        self.assertEqual([r["status"] for r in results], [0, 0, 0])
        self.assertEqual(results[0]["scratch_ptr"], align8(results[0]["workspace_ptr"] + results[0]["capacity"]))
        self.assertEqual(results[1]["capacity"], 200000)
        self.assertEqual(results[1]["scratch_ptr"], align8(results[1]["workspace_ptr"] + 200000))
        self.assertGreater(results[1]["scratch_ptr"], results[0]["scratch_ptr"])
        self.assertGreaterEqual(results[1]["memory_before"], results[1]["scratch_ptr"] + results[1]["scratch_len"])
        # Back to the small call: the scratch region moves back down, memory stays.
        self.assertEqual(results[2]["scratch_ptr"], results[0]["scratch_ptr"])
        self.assertEqual(results[2]["memory_before"], results[1]["memory_before"])
        self.assertEqual(results[2]["binary"], results[0]["binary"])
        self.assertEqual(results[1]["binary"], results[0]["binary"])


# ---------------------------------------------------------------------------
# Python binding
# ---------------------------------------------------------------------------


class AbiPythonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mock = build_mock()

    def test_str_and_bytes_sources_are_equivalent(self) -> None:
        text = "fn f(x: u32) -> u32 { return x + 1 }"
        from_str = abi.compile(self.mock, text)
        from_bytes = abi.compile(self.mock, text.encode("utf-8"))
        self.assertEqual(from_str["status"], 0)
        self.assertEqual(from_str["binary"], from_bytes["binary"])
        self.assertEqual(from_str["binary"], expected_output(text.encode("utf-8")))
        self.assertIsInstance(from_str["binary"], bytes)

    def test_raw_bytes_are_not_decoded_or_rewritten(self) -> None:
        raw = b"\xff\xfe\x00\x80abc\x00"
        result = abi.compile(self.mock, raw)
        self.assertEqual(result["status"], 0, result)
        self.assertEqual(result["input_bytes"], len(raw))
        self.assertEqual(result["binary"], expected_output(raw))

    def test_compile_many_reuses_one_instance_in_order(self) -> None:
        sources = [b"longer-source", b"x", b"", b"ERR:5:2", b"BADREQ", b"tail"]
        results = abi.compile_many(self.mock, sources)
        self.assertEqual(len(results), len(sources))
        self.assertEqual([r["status"] for r in results], [0, 0, 2, 2, 3, 0])
        self.assertEqual(results[0]["binary"], expected_output(b"longer-source"))
        self.assertEqual(results[1]["binary"], expected_output(b"x"))
        self.assertEqual(results[5]["binary"], expected_output(b"tail"))

    def test_run_accepts_mappings_and_capacity(self) -> None:
        results = abi.run(self.mock, [{"source": "abcd", "capacity": 35}, {"source": "abcd", "capacity": 36}])
        self.assertEqual(results[0]["status"], 1)
        self.assertEqual(results[0]["required_bytes"], 4)
        self.assertEqual(results[1]["status"], 0)
        self.assertEqual(results[1]["binary"], expected_output(b"abcd"))

    def test_compile_capacity_keyword(self) -> None:
        result = abi.compile(self.mock, "abcd", capacity=32)
        self.assertEqual(result["status"], 1)
        self.assertEqual(result["required_bytes"], 4)
        self.assertNotIn("binary", result)

    def test_host_error_raises_host_error(self) -> None:
        with self.assertRaises(abi.HostError):
            abi.compile(b"not wasm", "x")
        with self.assertRaises(abi.HostError) as caught:
            abi.compile(build_mock(omit_exports=("result_position",)), "x")
        self.assertIn("result_position", str(caught.exception))
        with self.assertRaises(abi.HostError) as caught:
            abi.compile(build_mock(trap=True), "x")
        self.assertIn("compile_v2_trapped", str(caught.exception))

    def test_compile_error_is_returned_not_raised(self) -> None:
        result = abi.compile(self.mock, "ERR:1:3")
        self.assertEqual(result["status"], 2)
        self.assertEqual(result["error_name"], "syntax")
        self.assertEqual(result["position"], 3)
        self.assertIsInstance(result, dict)

    def test_bad_arguments_raise_type_error(self) -> None:
        with self.assertRaises(TypeError):
            abi.compile("not bytes", "x")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            abi.run(self.mock, [123])  # type: ignore[list-item]
        with self.assertRaises(ValueError):
            abi.run(self.mock, [{}])

    def test_error_names_match_abi(self) -> None:
        self.assertEqual(
            abi.ERROR_NAMES,
            {
                1: "syntax",
                2: "type",
                3: "name",
                4: "integer_range",
                5: "duplicate",
                6: "control_flow",
                7: "read_only_assignment",
            },
        )


# ---------------------------------------------------------------------------
# Standalone CLI, copied into an isolated directory
# ---------------------------------------------------------------------------


class HostIsolationCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="fool-host10-")
        self.addCleanup(self._tmp.cleanup)
        self.isolated = Path(self._tmp.name)
        self.launcher = self.isolated / "host10.mjs"
        shutil.copyfile(HOST10, self.launcher)
        self.wasm = self.isolated / "mock.wasm"
        self.wasm.write_bytes(build_mock())

    def run_cli(self, *args: str, stdin: bytes | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [NODE, str(self.launcher), *args],
            input=stdin,
            capture_output=True,
            cwd=str(cwd or self.isolated),
            check=False,
        )

    def test_launcher_has_no_relative_imports(self) -> None:
        text = HOST10.read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"""(?:from|import)\s*\(?\s*['"]\.""", text))
        imports = re.findall(r"""^import\s+.*?from\s+['"]([^'"]+)['"]""", text, flags=re.MULTILINE)
        self.assertEqual(imports, ["node:fs"])

    def test_cli_source_file_out_file_works_in_isolated_directory(self) -> None:
        source = "fn 加算(x: u32) -> u32 {\r\n  return x + 1 // 日本語\r\n}\r\n".encode("utf-8")
        (self.isolated / "S").write_bytes(source)
        out = self.isolated / "out.wasm"
        proc = self.run_cli("--wasm", "mock.wasm", "--source", "S", "--out", "out.wasm")
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        self.assertEqual(out.read_bytes(), expected_output(source))
        summary = json.loads(proc.stdout.decode())
        self.assertEqual(summary["status"], 0)
        self.assertEqual(summary["bytes"], len(source))
        self.assertEqual(base64.b64decode(summary["binary"]), expected_output(source))

    def test_cli_without_out_writes_raw_binary_to_stdout(self) -> None:
        (self.isolated / "S").write_bytes(b"raw source")
        proc = self.run_cli("--wasm", "mock.wasm", "--source", "S")
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        self.assertEqual(proc.stdout, expected_output(b"raw source"))

    def test_cli_json_without_out_prints_result(self) -> None:
        (self.isolated / "S").write_bytes(b"json please")
        proc = self.run_cli("--wasm", "mock.wasm", "--source", "S", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        result = json.loads(proc.stdout.decode())
        self.assertEqual(result["status"], 0)
        self.assertEqual(base64.b64decode(result["binary"]), expected_output(b"json please"))

    def test_cli_source_dash_reads_stdin_bytes(self) -> None:
        raw = b"\x00\xff binary source\r\n"
        proc = self.run_cli("--wasm", "mock.wasm", "--source", "-", "--json", stdin=raw)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        result = json.loads(proc.stdout.decode())
        self.assertEqual(result["status"], 0)
        self.assertEqual(result["input_bytes"], len(raw))
        self.assertEqual(base64.b64decode(result["binary"]), expected_output(raw))

    def test_cli_compile_failure_exits_one_and_does_not_write_out(self) -> None:
        (self.isolated / "bad").write_bytes(b"ERR:1:2")
        out = self.isolated / "out.wasm"
        proc = self.run_cli("--wasm", "mock.wasm", "--source", "bad", "--out", "out.wasm")
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(out.exists())
        stderr = proc.stderr.decode()
        self.assertIn("syntax", stderr)
        self.assertIn("byte 2", stderr)

    def test_cli_capacity_override_and_usage_errors(self) -> None:
        (self.isolated / "S").write_bytes(b"abcd")
        proc = self.run_cli("--wasm", "mock.wasm", "--source", "S", "--capacity", "35", "--json")
        self.assertEqual(proc.returncode, 1)
        result = json.loads(proc.stdout.decode())
        self.assertEqual(result["status"], 1)
        self.assertEqual(result["required_bytes"], 4)

        usage_cases = [
            ("--wasm", "mock.wasm"),
            ("--source", "S"),
            ("--wasm", "mock.wasm", "--source", "S", "--bogus"),
            ("--wasm", "missing.wasm", "--source", "S"),
            ("--wasm", "mock.wasm", "--source", "missing-source"),
            ("--wasm", "mock.wasm", "--source", "S", "--capacity", "x"),
            ("--wasm", "mock.wasm", "--source", "S", "--capacity", "4294967296"),
        ]
        for args in usage_cases:
            with self.subTest(args=args):
                proc = self.run_cli(*args)
                self.assertEqual(proc.returncode, 2, proc.stderr.decode())
                self.assertTrue(proc.stderr.startswith(b"host10: "), proc.stderr)

    def test_cli_invalid_compiler_wasm_exits_two(self) -> None:
        (self.isolated / "broken.wasm").write_bytes(b"not wasm")
        (self.isolated / "S").write_bytes(b"x")
        proc = self.run_cli("--wasm", "broken.wasm", "--source", "S")
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(proc.stdout, b"")
        self.assertIn(b"cannot instantiate", proc.stderr)

    def test_help(self) -> None:
        proc = self.run_cli("--help")
        self.assertEqual(proc.returncode, 0)
        self.assertIn(b"usage:", proc.stdout)


# ---------------------------------------------------------------------------
# Integration with the real compiler Wasm
# ---------------------------------------------------------------------------


class RealDriverIntegrationTests(unittest.TestCase):
    """Compile fresh programs through the real fool driver and this launcher.

    ``FOOL_HOST10_WASM`` may point at a prebuilt compiler Wasm; otherwise the
    current compiler source is built with Seed C0.  A successful result must be
    a valid Wasm module and must execute to the expected value.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.wasm = Path(INTEGRATION_WASM).read_bytes() if INTEGRATION_WASM else bootstrap.compiler()

    def test_real_compiler_compiles_a_source(self) -> None:
        source = "fn f(x: u32) -> u32 { return x + 1 }\n"
        result = abi.compile(self.wasm, source)
        self.assertEqual(result["status"], 0, result)
        self.assertEqual(result["abi_version"], 2)
        self.assertEqual(result["memory_before"], result["memory_after"])
        self.assertTrue(result["binary"].startswith(b"\x00asm"))
        self.assertEqual(result["bytes"], len(result["binary"]))
        validate = shutil.which("wasm-validate")
        if validate:
            proc = subprocess.run([validate, "-"], input=result["binary"], capture_output=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        from seed.wasm import run_function
        self.assertEqual(run_function(result["binary"], "f", [41]), 42)

    def test_dirty_scratch_reuse_small_then_small_after_large_matches_fresh_instance(self) -> None:
        # The first compile leaves its scratch tables behind; the second, much
        # smaller source must not observe them (regression: Stage2 once trapped
        # with memory OOB on this sequence when scratch was reused dirty).
        first = "fn f(x: u32) -> u32 { return 1 + x * 2 }\n"
        second = "fn one() -> u32 { return 1 }\nfn main(x: u32) -> u32 { return x + one() }\n"
        large = "fn big(x: u32) -> u32 { let s: u32 = 0 for i in 0..x { s = s + i * 3 + 1 } return s }\n"
        sources = [first, second, large, second, first]
        results = abi.compile_many(self.wasm, sources, timeout=600)
        self.assertEqual([r["status"] for r in results], [0] * len(sources), [r.get("message") for r in results])
        fresh = [abi.compile(self.wasm, s, timeout=600) for s in sources]
        for index, (result, one) in enumerate(zip(results, fresh, strict=True)):
            with self.subTest(index=index):
                self.assertEqual(result["binary"], one["binary"])
                self.assertEqual(result["workspace_ptr"], one["workspace_ptr"])
                self.assertEqual(result["scratch_ptr"], one["scratch_ptr"])
                self.assertEqual(result["memory_before"], result["memory_after"])
        from seed.wasm import run_function
        self.assertEqual(run_function(results[0]["binary"], "f", [41]), 83)
        self.assertEqual(run_function(results[1]["binary"], "main", [41]), 42)
        self.assertEqual(run_function(results[3]["binary"], "main", [7]), 8)
        self.assertEqual(run_function(results[2]["binary"], "big", [10]), sum(i * 3 + 1 for i in range(10)))
        # Memory stays at the high-water mark of the largest call for the rest.
        peak = max(r["memory_before"] for r in results)
        for r in results:
            self.assertEqual(r["memory_before"], peak)
            self.assertEqual(r["memory_after"], peak)

    def test_real_over_limit_length_is_rejected_by_the_compiler_and_host(self) -> None:
        # Exactly over MAX_SOURCE_BYTES: the host refuses before allocating.
        big = b"a" * (abi.MAX_SOURCE_BYTES + 1)
        with self.assertRaises(abi.HostError) as caught:
            abi.compile(self.wasm, big, timeout=600)
        self.assertIn("size_over_limit", str(caught.exception))
        # Manual capacity too small reports status 1 with the required length.
        source = "fn f(x: u32) -> u32 { return x + 1 }\n"
        full = abi.compile(self.wasm, source, timeout=600)
        self.assertEqual(full["status"], 0)
        needed = len(full["binary"])
        short = abi.compile(self.wasm, source, capacity=32 + needed - 1, timeout=600)
        self.assertEqual(short["status"], 1)
        self.assertEqual(short["required_bytes"], needed)
        self.assertEqual(short["error"], 0xFFFFFFFF)
        self.assertEqual(short["error_name"], "capacity")
        exact = abi.compile(self.wasm, source, capacity=32 + needed, timeout=600)
        self.assertEqual(exact["status"], 0, exact)
        self.assertEqual(exact["binary"], full["binary"])
        self.assertEqual(exact["scratch_ptr"], align8(exact["workspace_ptr"] + 32 + needed))


if __name__ == "__main__":
    unittest.main()
