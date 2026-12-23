#!/usr/bin/env python3
"""Independent P1 regression checks for deep expressions, huge literals and LSP state.

The expectations live in conformance/p1_expected.json and are handwritten
closed forms / contract rules, not outputs captured from the implementation.
This file deliberately does not import or modify the frozen conformance
oracle or the existing QA runner.

Exit codes:
    0   every selected check passed
    1   at least one check failed
    77  no failure, but at least one required check could not run because a
        dependency (Node.js, wgpu/GPU, Lean, or the LSP environment) is missing
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

QA_DIR = Path(__file__).resolve().parent
REPO_ROOT = QA_DIR.parent
EXPECTATIONS_PATH = REPO_ROOT / "conformance" / "p1_expected.json"

RULES_FIXTURE = {
    "ops": [[43, 10, 0, 1], [42, 20, 0, 2]],
    "types": [[1, 1, 1, 1], [2, 1, 1, 1]],
}

MASK = (1 << 32) - 1
FORBIDDEN_LEAN = re.compile(r"\b(sorry|admit|axiom)\b")


class Unavailable(Exception):
    """A required external dependency is not available in this environment."""


class Report:
    def __init__(self) -> None:
        self.results: list[dict] = []

    def add(self, test_id: str, status: str, detail: str = "", group: str | None = None) -> None:
        if status not in ("PASS", "FAIL", "UNAVAILABLE"):
            raise ValueError(status)
        entry = {"id": test_id, "status": status, "detail": str(detail)[:2000]}
        if group:
            entry["suite"] = group
        self.results.append(entry)

    def check(self, test_id: str, fn, group: str) -> None:
        try:
            detail = fn()
        except Unavailable as exc:
            self.add(test_id, "UNAVAILABLE", str(exc), group)
        except AssertionError as exc:
            self.add(test_id, "FAIL", str(exc) or "assertion failed", group)
        except Exception as exc:  # noqa: BLE001 - every unexpected error is a failure
            self.add(test_id, "FAIL", "%s: %s\n%s" % (type(exc).__name__, exc, traceback.format_exc(limit=4)), group)
        else:
            self.add(test_id, "PASS", "" if detail is None else detail, group)


def short(value, limit: int = 900) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return text if len(text) <= limit else text[:limit] + "..."


def eq(actual, expected, label: str) -> None:
    if actual != expected:
        raise AssertionError("%s mismatch\n  expected: %s\n  actual:   %s" % (label, short(expected), short(actual)))


def rules() -> dict:
    return json.loads(json.dumps(RULES_FIXTURE))


def import_impl(name: str):
    try:
        return __import__(name)
    except ModuleNotFoundError as exc:
        raise Unavailable("module %s is unavailable: %s" % (name, exc))


# ---------------------------------------------------------------------------
# Expectation self-validation (independent closed forms, no implementation)
# ---------------------------------------------------------------------------


def deep_source(deep: dict, case: dict) -> str:
    shape = case["shape"]
    if shape == "left_chain":
        expr = "+".join(["x"] * case["terms"])
    elif shape == "right_nested_add":
        expr = "x"
        for _ in range(case["terms"] - 1):
            expr = "x+(" + expr + ")"
    elif shape == "parens":
        expr = "(" * case["pairs"] + "x" + ")" * case["pairs"]
    elif shape == "balanced_add":
        level = ["x"] * case["leaves"]
        while len(level) > 1:
            nxt = []
            for index in range(0, len(level) - 1, 2):
                nxt.append("(" + level[index] + "+" + level[index + 1] + ")")
            if len(level) % 2:
                nxt.append(level[-1])
            level = nxt
        expr = level[0]
    else:
        raise AssertionError("unknown deep shape: %r" % (shape,))
    return deep["prefix"] + expr + deep["suffix"]


def literal_text(spec: dict) -> str:
    return spec.get("repeat", "") * spec.get("count", 0) + spec.get("then", "")


def literal_source(literals: dict, case: dict) -> str:
    literal = literal_text(case["literal"])
    prefix = literals["prefix"]
    if case["position"] == "mul_rhs":
        return prefix + "x*" + literal + literals["suffix"]
    if case["position"] == "bare":
        return prefix + literal + literals["suffix"]
    raise AssertionError("unknown literal position: %r" % (case["position"],))


def literal_expected_ir(case: dict) -> list:
    if "ir_body" in case:
        return [{"name": "f", "param": "x", "body": case["ir_body"]}]
    return case["ir"]


def literal_leaf_values(node) -> list:
    values = []
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            if len(item) == 3 and item[0] == "lit":
                values.append(item[2])
            elif len(item) == 4 and item[0] in (1, 2):
                stack.append(item[2])
                stack.append(item[3])
            elif len(item) == 3 and item[0] == "arg":
                pass
            else:
                raise AssertionError("unexpected literal IR node: %r" % (item,))
        else:
            raise AssertionError("unexpected literal IR value: %r" % (item,))
    return values


def byte_offset_to_lsp(raw: bytes, offset: int) -> dict:
    """Independent UTF-8 byte -> LSP UTF-16 position conversion."""

    prefix = raw[:offset].decode("utf-8")
    lines = prefix.split("\n")
    return {"line": len(lines) - 1, "character": len(lines[-1].encode("utf-16-le")) // 2}


def load_expectations(path: Path) -> dict:
    exp = json.loads(path.read_text(encoding="utf-8"))
    if exp.get("schema") != "fool-p1-independent-expectations/1":
        raise AssertionError("unexpected expectations schema: %r" % (exp.get("schema"),))

    deep = exp["deep"]
    for case in deep["accepted"]:
        shape = case["shape"]
        if shape == "parens":
            factor = 1
        elif shape in ("left_chain", "right_nested_add"):
            factor = case["terms"]
        elif shape == "balanced_add":
            factor = case["leaves"]
        else:
            raise AssertionError("unknown accepted shape: %r" % (shape,))
        closed_form = [(factor * x) & MASK for x in case["xs"]]
        eq(closed_form, case["expected"], "closed form for %s" % case["id"])
    for case in deep["rejected"]:
        source = deep_source(deep, case)
        eq(len(source.encode("utf-8")), case["source_bytes"], "source bytes for %s" % case["id"])
        eq(case["diagnostics"][0]["code"], "E0006", "rejected code for %s" % case["id"])
        eq(case["diagnostics"][0]["args"], [str(deep["max_expr_depth"])], "E0006 args for %s" % case["id"])

    literals = exp["literals"]
    prefix_bytes = len(literals["prefix"].encode("utf-8"))
    for case in literals["cases"]:
        literal = literal_text(case["literal"])
        digits = literal.lstrip("0") or "0"
        fits = len(digits) <= 10 and int(digits) <= MASK
        codes = [d["code"] for d in case["diagnostics"]]
        if fits:
            if "E0004" in codes or "ir_body" not in case:
                raise AssertionError("fits-u32 case marked rejected: %s" % case["id"])
            value = int(digits)
            leaves = literal_leaf_values(case["ir_body"])
            if value not in leaves:
                raise AssertionError("literal value %d missing from IR of %s: %r" % (value, case["id"], leaves))
            if (value == 1) != ("W0001" in codes):
                raise AssertionError("W0001/value disagreement for %s" % case["id"])
        elif codes != ["E0004"] or "ir_body" in case:
            raise AssertionError("out-of-range literal must be E0004 only: %s" % case["id"])

        source = literal_source(literals, case)
        literal_bytes = len(literal.encode("utf-8"))
        literal_start = prefix_bytes + (2 if case["position"] == "mul_rhs" else 0)
        for diag in case["diagnostics"]:
            if diag["code"] == "E0004":
                eq((diag["start"], diag["end"]), (literal_start, literal_start + literal_bytes),
                   "E0004 span for %s" % case["id"])
            elif diag["code"] == "W0001":
                eq((diag["start"], diag["end"]), (prefix_bytes, prefix_bytes + 2 + literal_bytes),
                   "W0001 span for %s" % case["id"])
            else:
                raise AssertionError("unexpected literal diagnostic %r in %s" % (diag, case["id"]))
        if len(source) == 0:
            raise AssertionError("empty source for %s" % case["id"])

    lsp = exp["lsp"]
    base = lsp["base"]
    eq(base["hover_x_char24"]["range"], {"start": {"line": 0, "character": 24}, "end": {"line": 0, "character": 25}},
       "base hover range")
    eq(base["hover_star_char25"], None, "base star hover")
    eq(base["diagnostics"][0]["range"], {"start": {"line": 0, "character": 26}, "end": {"line": 0, "character": 30}},
       "base E0002 range")
    clean = lsp["clean"]
    star_index = clean["source"].index("*")
    eq(clean["hover_star_char27"]["range"],
       {"start": {"line": 0, "character": star_index}, "end": {"line": 0, "character": star_index + 1}},
       "clean star hover range")

    crlf = lsp["crlf_emoji"]
    raw = crlf["source"].encode("utf-8")
    true_positions = []
    cursor = 0
    while True:
        index = raw.find(b"true", cursor)
        if index < 0:
            break
        true_positions.append({
            "start": byte_offset_to_lsp(raw, index),
            "end": byte_offset_to_lsp(raw, index + 4),
        })
        cursor = index + 1
    eq(true_positions, [d["range"] for d in crlf["diagnostics"]], "CRLF+emoji independent UTF-16 ranges")
    return exp


# ---------------------------------------------------------------------------
# Deep expressions
# ---------------------------------------------------------------------------


def check_deep_shape(body, case: dict) -> None:
    shape = case["shape"]
    arg = ["arg", 1, 0]
    if shape in ("left_chain", "right_nested_add"):
        node = body
        adds = 0
        while isinstance(node, list) and len(node) == 4 and node[0] == 1 and node[1] == 1:
            if shape == "left_chain":
                eq(node[3], arg, "left_chain right operand")
                node = node[2]
            else:
                eq(node[2], arg, "right_nested_add left operand")
                node = node[3]
            adds += 1
        eq(node, arg, "deep chain leaf")
        eq(adds, case["terms"] - 1, "deep chain operator count")
        return
    if shape == "parens":
        eq(body, arg, "parenthesized leaf IR")
        return
    if shape == "balanced_add":
        stack = [body]
        leaves = 0
        adds = 0
        while stack:
            node = stack.pop()
            if node == arg:
                leaves += 1
            elif isinstance(node, list) and len(node) == 4 and node[0] == 1 and node[1] == 1:
                adds += 1
                stack.append(node[2])
                stack.append(node[3])
            else:
                raise AssertionError("unexpected balanced tree node: %s" % short(node, 160))
        eq(leaves, case["leaves"], "balanced tree leaf count")
        eq(adds, leaves - 1, "balanced tree add count")
        return
    raise AssertionError("unknown shape: %r" % (shape,))


def deep_accept(case: dict, deep: dict) -> str:
    frontend = import_impl("frontend")
    targets = import_impl("targets")
    source = deep_source(deep, case)
    result = frontend.analyze(source, rules())
    eq(result.get("diagnostics"), [], "diagnostics for %s" % case["id"])
    ir = result.get("ir")
    if not isinstance(ir, list) or len(ir) != 1:
        raise AssertionError("expected one IR function for %s, got %s" % (case["id"], short(ir, 200)))
    fn = ir[0]
    eq((fn.get("name"), fn.get("param")), ("f", "x"), "IR header for %s" % case["id"])
    check_deep_shape(fn.get("body"), case)

    targets.check_function(ir[0])
    got = [targets.eval_ir(ir[0], x) for x in case["xs"]]
    eq(got, case["expected"], "eval_ir for %s" % case["id"])
    wasm = targets.emit_wasm(ir[0])
    if not isinstance(wasm, (bytes, bytearray)) or bytes(wasm[:4]) != b"\x00asm":
        raise AssertionError("emit_wasm did not return Wasm magic for %s" % case["id"])
    wgsl = targets.emit_wgsl(ir[0])
    if not isinstance(wgsl, str) or not wgsl.strip():
        raise AssertionError("emit_wgsl did not return shader text for %s" % case["id"])
    lean = targets.emit_lean(ir[0])
    if not isinstance(lean, str) or not lean.strip():
        raise AssertionError("emit_lean did not return Lean text for %s" % case["id"])
    match = FORBIDDEN_LEAN.search(lean)
    if match:
        raise AssertionError("emitted Lean contains forbidden %r for %s" % (match.group(0), case["id"]))
    return "shape ok; eval_ir=%s; wasm=%d bytes" % (got, len(wasm))


def deep_wasm(case: dict, deep: dict) -> str:
    frontend = import_impl("frontend")
    targets = import_impl("targets")
    ir = frontend.analyze(deep_source(deep, case), rules())["ir"]
    try:
        got = targets.run_wasm(ir[0], list(case["xs"]))
    except (ModuleNotFoundError, FileNotFoundError) as exc:
        raise Unavailable("independent Wasm runtime unavailable: %s: %s" % (type(exc).__name__, exc))
    eq(list(got), case["expected"], "run_wasm for %s" % case["id"])
    return "run_wasm=%s" % (list(got),)


def deep_wgsl(case: dict, deep: dict) -> str:
    frontend = import_impl("frontend")
    targets = import_impl("targets")
    ir = frontend.analyze(deep_source(deep, case), rules())["ir"]
    try:
        got = targets.run_wgsl(ir[0], list(case["xs"]))
    except (ModuleNotFoundError, FileNotFoundError) as exc:
        raise Unavailable("real GPU/wgpu unavailable: %s: %s" % (type(exc).__name__, exc))
    eq(list(got), case["expected"], "run_wgsl for %s" % case["id"])
    return "run_wgsl=%s" % (list(got),)


def find_lean(root: Path) -> str | None:
    for candidate in (os.environ.get("FOOL_LEAN"), shutil.which("lean"), str(root / ".cache" / "lean" / "bin" / "lean")):
        if candidate and Path(candidate).is_file():
            return candidate
    return None


def deep_lean(case: dict, deep: dict, root: Path) -> str:
    frontend = import_impl("frontend")
    targets = import_impl("targets")
    ir = frontend.analyze(deep_source(deep, case), rules())["ir"]
    text = targets.emit_lean(ir[0])
    match = FORBIDDEN_LEAN.search(text)
    if match:
        raise AssertionError("emitted Lean contains forbidden %r for %s" % (match.group(0), case["id"]))
    lean = find_lean(root)
    if lean is None:
        raise Unavailable("Lean executable not found (FOOL_LEAN, PATH, or .cache/lean/bin/lean)")
    harness = text + "\n" + "".join("#eval fool_f %d#32\n" % x for x in case["xs"])
    env = dict(os.environ)
    env["PATH"] = str(Path(lean).parent) + os.pathsep + env.get("PATH", "")
    with tempfile.TemporaryDirectory(prefix="fool-p1-lean-") as tmp:
        path = Path(tmp) / ("%s.lean" % case["id"])
        path.write_text(harness, encoding="utf-8")
        proc = subprocess.run([lean, str(path)], cwd=tmp, capture_output=True, text=True, timeout=120, env=env)
    if proc.returncode != 0:
        raise AssertionError("Lean rejected %s: %s" % (case["id"], (proc.stdout + proc.stderr)[-700:]))
    lines = []
    for raw_line in proc.stdout.splitlines():
        candidate = raw_line.strip()
        if re.fullmatch(r"(?:0x[0-9a-fA-F]+|\d+)#32", candidate):
            lines.append(candidate)
    eq(len(lines), len(case["xs"]), "Lean #eval value count for %s (stdout=%s)" % (case["id"], proc.stdout[-300:]))
    got = []
    for line in lines:
        m = re.fullmatch(r"(?:0x([0-9a-fA-F]+)|(\d+))#32", line)
        got.append(int(m.group(1), 16) if m.group(1) is not None else int(m.group(2)))
    eq(got, case["expected"], "Lean kernel values for %s" % case["id"])
    return "Lean #eval=%s" % (got,)


def deep_rejected(case: dict, deep: dict) -> str:
    frontend = import_impl("frontend")
    source = deep_source(deep, case)
    eq(len(source.encode("utf-8")), case["source_bytes"], "source bytes for %s" % case["id"])
    result = frontend.analyze(source, rules())
    eq(result.get("diagnostics"), case["diagnostics"], "diagnostics for %s" % case["id"])
    eq(result.get("ir"), [], "ir for %s" % case["id"])
    eq(frontend.format_source(source, rules()), source, "format_source non-destructive for %s" % case["id"])
    return "E0006 at 24..2073; format unchanged"


def suite_deep_cpu(rep: Report, root: Path, exp: dict) -> None:
    """Deep expressions on CPU only: frontend, IR, Wasm execution, WGSL text, Lean.

    No GPU adapter or wgpu module is needed: ``deep_accept`` only asks
    ``emit_wgsl`` for shader *text* and never dispatches it.
    """
    deep = exp["deep"]
    for case in deep["accepted"]:
        cid = case["id"]
        rep.check("p1.deep.accept.%s" % cid, lambda case=case: deep_accept(case, deep), "deep-cpu")
        rep.check("p1.deep.wasm.%s" % cid, lambda case=case: deep_wasm(case, deep), "deep-cpu")
        rep.check("p1.deep.lean.%s" % cid, lambda case=case: deep_lean(case, deep, root), "deep-cpu")
    for case in deep["rejected"]:
        rep.check("p1.deep.reject.%s" % case["id"], lambda case=case: deep_rejected(case, deep), "deep-cpu")


def suite_deep_gpu(rep: Report, root: Path, exp: dict) -> None:
    """Deep expressions dispatched on a real GPU through wgpu (independent group)."""
    deep = exp["deep"]
    for case in deep["accepted"]:
        cid = case["id"]
        rep.check("p1.deep.wgsl.%s" % cid, lambda case=case: deep_wgsl(case, deep), "deep-gpu")


# ---------------------------------------------------------------------------
# Huge literals
# ---------------------------------------------------------------------------


def literal_frontend(case: dict, literals: dict) -> str:
    frontend = import_impl("frontend")
    source = literal_source(literals, case)
    result = frontend.analyze(source, rules())
    eq(result.get("diagnostics"), case["diagnostics"], "diagnostics for %s" % case["id"])
    eq(result.get("ir"), literal_expected_ir(case), "ir for %s" % case["id"])
    return "diagnostics=%s" % short(case["diagnostics"])


def literal_format(case: dict, literals: dict) -> str:
    frontend = import_impl("frontend")
    source = literal_source(literals, case)
    out = frontend.format_source(source, rules())
    if not isinstance(out, str) or not out:
        raise AssertionError("format_source returned no text for %s" % case["id"])
    if not out.endswith("\n") or out.endswith("\n\n"):
        raise AssertionError("formatted text must end with exactly one LF for %s" % case["id"])
    again = frontend.format_source(out, rules())
    eq(again, out, "format idempotence for %s" % case["id"])
    after = frontend.analyze(out, rules())
    eq(after.get("ir"), literal_expected_ir(case), "re-analysed IR after format for %s" % case["id"])
    signature = lambda diagnostics: [(d["code"], d["severity"], d["args"]) for d in diagnostics]
    eq(signature(after.get("diagnostics", [])), signature(case["diagnostics"]),
       "re-analysed diagnostic semantics after format for %s" % case["id"])
    return "format %d chars; idempotent; re-analysis equivalent" % len(out)


def literal_cli(case: dict, literals: dict, root: Path) -> str:
    frontend = import_impl("frontend")
    source = literal_source(literals, case)
    encoded = source.encode("utf-8")
    for subcommand in ("check", "lint", "format"):
        proc = subprocess.run(
            [sys.executable, "-m", "tooling.cli", subcommand],
            input=encoded, cwd=str(root), capture_output=True, timeout=90,
        )
        stderr = proc.stderr.decode("utf-8", "replace")
        if proc.returncode == 77 or "environment unavailable" in stderr:
            raise Unavailable("CLI environment unavailable: %s" % stderr[-300:])
        if proc.returncode != 0:
            raise AssertionError("CLI %s failed for %s: rc=%s stderr=%r" % (subcommand, case["id"], proc.returncode, stderr[-400:]))
        if proc.stderr:
            raise AssertionError("CLI %s wrote stderr for %s: %r" % (subcommand, case["id"], stderr[-400:]))
        stdout = proc.stdout.decode("utf-8")
        if subcommand == "check":
            data = json.loads(stdout)
            eq(data.get("diagnostics"), case["diagnostics"], "CLI check diagnostics for %s" % case["id"])
            eq(data.get("ir"), literal_expected_ir(case), "CLI check ir for %s" % case["id"])
        elif subcommand == "lint":
            eq(json.loads(stdout), case["diagnostics"], "CLI lint for %s" % case["id"])
        else:
            eq(stdout, frontend.format_source(source, rules()), "CLI format vs frontend format for %s" % case["id"])
    return "CLI check/lint/format rc=0"


def suite_literal(rep: Report, root: Path, exp: dict) -> None:
    literals = exp["literals"]
    for case in literals["cases"]:
        cid = case["id"]
        rep.check("p1.literal.frontend.%s" % cid, lambda case=case: literal_frontend(case, literals), "literal")
        rep.check("p1.literal.format.%s" % cid, lambda case=case: literal_format(case, literals), "literal")
        rep.check("p1.literal.cli.%s" % cid, lambda case=case: literal_cli(case, literals, root), "literal")


# ---------------------------------------------------------------------------
# LSP over real stdio
# ---------------------------------------------------------------------------


def lsp_diag_core(diag: dict) -> dict:
    code = diag.get("code")
    if isinstance(code, dict):
        code = code.get("value")
    if isinstance(code, int):
        code = str(code)
    return {"code": code, "severity": diag.get("severity"), "range": diag.get("range")}


class LspClient:
    def __init__(self, root: Path, command: list[str] | None = None) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
        try:
            self.proc = subprocess.Popen(
                command if command is not None else [sys.executable, "-m", "tooling.lsp"],
                cwd=str(root), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
            )
        except (FileNotFoundError, ModuleNotFoundError) as exc:
            raise Unavailable("cannot start LSP server: %s: %s" % (type(exc).__name__, exc))
        self.queue: queue.Queue = queue.Queue()
        self.stderr_chunks: list[bytes] = []
        self.next_id = 0
        self._stdout_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _read_stderr(self) -> None:
        try:
            for chunk in iter(lambda: self.proc.stderr.read(4096), b""):
                self.stderr_chunks.append(chunk)
        except Exception:  # noqa: BLE001
            pass

    def _read_stdout(self) -> None:
        stream = self.proc.stdout
        try:
            while True:
                headers: dict[str, str] = {}
                while True:
                    line = stream.readline()
                    if not line:
                        self.queue.put(("eof", None))
                        return
                    if line in (b"\r\n", b"\n"):
                        break
                    key, _, value = line.decode("ascii", "replace").partition(":")
                    headers[key.strip().lower()] = value.strip()
                length = int(headers.get("content-length", "-1"))
                if length < 0:
                    self.queue.put(("protocol-error", "missing Content-Length: %r" % headers))
                    return
                body = stream.read(length)
                if len(body) != length:
                    self.queue.put(("protocol-error", "short JSON-RPC body"))
                    return
                try:
                    message = json.loads(body.decode("utf-8"))
                except Exception as exc:  # noqa: BLE001
                    self.queue.put(("protocol-error", "bad JSON body: %s" % exc))
                    return
                self.queue.put(("message", message))
        except Exception as exc:  # noqa: BLE001
            self.queue.put(("protocol-error", repr(exc)))

    def stderr_text(self) -> str:
        self._stderr_thread.join(timeout=1.0)
        return b"".join(self.stderr_chunks).decode("utf-8", "replace")

    def _closed(self, waiting: str) -> None:
        stderr = self.stderr_text()
        if ("environment unavailable" in stderr or "ModuleNotFoundError" in stderr
                or "No module named" in stderr):
            raise Unavailable("LSP environment unavailable: %s" % stderr[-400:])
        raise AssertionError("LSP server closed stdout while waiting for %s (rc=%s stderr=%r)" % (
            waiting, self.proc.poll(), stderr[-500:]))

    def send(self, message: dict) -> None:
        body = json.dumps(message, ensure_ascii=False).encode("utf-8")
        header = ("Content-Length: %d\r\n\r\n" % len(body)).encode("ascii")
        try:
            self.proc.stdin.write(header + body)
            self.proc.stdin.flush()
        except (BrokenPipeError, ValueError) as exc:
            raise AssertionError("LSP server stdin closed while sending: %s; stderr=%r" % (exc, self.stderr_text()[-400:]))

    def notify(self, method: str, params=None) -> None:
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)

    def request_notes(self, method: str, params=None, timeout: float = 30.0) -> tuple[dict, list[dict]]:
        self.next_id += 1
        rid = self.next_id
        message = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)
        deadline = time.time() + timeout
        notes: list[dict] = []
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise AssertionError("timeout waiting for LSP %s; stderr=%r" % (method, self.stderr_text()[-500:]))
            try:
                kind, payload = self.queue.get(timeout=remaining)
            except queue.Empty:
                continue
            if kind == "eof":
                self._closed(method)
            if kind == "protocol-error":
                raise AssertionError("LSP protocol error: %s" % payload)
            incoming = payload
            if incoming.get("id") == rid and "method" not in incoming and ("result" in incoming or "error" in incoming):
                return incoming, notes
            notes.append(incoming)

    def expect_publish(self, uri: str, timeout: float = 30.0) -> dict:
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise AssertionError("timeout waiting for publishDiagnostics for %s; stderr=%r" % (uri, self.stderr_text()[-500:]))
            try:
                kind, payload = self.queue.get(timeout=remaining)
            except queue.Empty:
                continue
            if kind == "eof":
                self._closed("publishDiagnostics")
            if kind == "protocol-error":
                raise AssertionError("LSP protocol error: %s" % payload)
            incoming = payload
            if incoming.get("method") == "textDocument/publishDiagnostics":
                if incoming.get("params", {}).get("uri") == uri:
                    return incoming

    def initialize(self) -> dict:
        response, _notes = self.request_notes(
            "initialize",
            {"processId": None, "rootUri": None, "capabilities": {}},
            timeout=40,
        )
        assert_no_error(response, "initialize")
        result = response.get("result")
        if not isinstance(result, dict) or "capabilities" not in result:
            raise AssertionError("initialize result must contain capabilities: %s" % short(result))
        self.notify("initialized", {})
        return result

    def shutdown_and_exit(self) -> int:
        response, _notes = self.request_notes("shutdown", None, timeout=20)
        assert_no_error(response, "shutdown")
        if response.get("result") is not None:
            raise AssertionError("shutdown result must be null, got %s" % short(response.get("result")))
        self.notify("exit")
        try:
            return self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            raise AssertionError("LSP server did not exit after exit notification; stderr=%r" % self.stderr_text()[-400:])

    def close(self) -> None:
        try:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:  # noqa: BLE001
                pass


def assert_no_error(response: dict, label: str) -> None:
    if "error" in response:
        raise AssertionError("LSP %s returned JSON-RPC error: %s" % (label, short(response["error"])))


def assert_publish(client: LspClient, uri: str, version: int, diagnostics: list[dict], label: str) -> None:
    message = client.expect_publish(uri)
    params = message.get("params", {})
    eq(params.get("version"), version, "%s publish version" % label)
    actual = [lsp_diag_core(d) for d in params.get("diagnostics", [])]
    eq(actual, diagnostics, "%s publish diagnostics" % label)


def full_document_range(text: str) -> dict:
    if "\n" in text or "\r" in text:
        raise AssertionError("full_document_range helper only used for single-line fixtures")
    return {
        "start": {"line": 0, "character": 0},
        "end": {"line": 0, "character": len(text.encode("utf-16-le")) // 2},
    }


def hover(client: LspClient, uri: str, line: int, character: int):
    response, notes = client.request_notes(
        "textDocument/hover",
        {"textDocument": {"uri": uri}, "position": {"line": line, "character": character}},
    )
    assert_no_error(response, "hover")
    return response.get("result"), notes


def formatting(client: LspClient, uri: str):
    response, notes = client.request_notes(
        "textDocument/formatting",
        {"textDocument": {"uri": uri}, "options": {"tabSize": 2, "insertSpaces": True}},
    )
    assert_no_error(response, "formatting")
    return response.get("result"), notes


def publishes(notes: list[dict], uri: str) -> list[dict]:
    return [
        note for note in notes
        if note.get("method") == "textDocument/publishDiagnostics"
        and note.get("params", {}).get("uri") == uri
    ]


def barrier_hover(client: LspClient, uri: str, line: int, character: int, expected, label: str) -> None:
    """Use a hover request as a barrier after a notification that must be ignored."""

    result, notes = hover(client, uri, line, character)
    stray = publishes(notes, uri)
    if stray:
        raise AssertionError("%s unexpectedly published diagnostics: %s" % (label, short(stray)))
    eq(result, expected, "%s hover after ignored change" % label)


def normal_steps(exp: dict) -> list[tuple[str, callable]]:
    base = exp["lsp"]["base"]
    clean = exp["lsp"]["clean"]
    uri = base["uri"]
    steps: list[tuple[str, callable]] = []

    def open_base(client: LspClient) -> str:
        client.notify("textDocument/didOpen", {"textDocument": {
            "uri": uri, "languageId": "fool", "version": base["version"], "text": base["source"]}})
        assert_publish(client, uri, base["version"], base["diagnostics"], "open base")
        return "open v%d published %s" % (base["version"], short(base["diagnostics"]))

    steps.append(("p1.lsp.open.base_diagnostics", open_base))

    for ignore in exp["lsp"]["version_ignores"]:
        def step(client: LspClient, ignore=ignore) -> str:
            text_document = {"uri": uri}
            if not ignore.get("omit_version"):
                text_document["version"] = ignore["version"]
            client.notify("textDocument/didChange", {
                "textDocument": text_document,
                "contentChanges": [{"text": clean["source"]}],
            })
            barrier_hover(client, uri, 0, 25, base["hover_star_char25"], "version %s" % ignore["id"])
            return "ignored without publish; old hover preserved"

        steps.append(("p1.lsp.version.%s_ignored" % ignore["id"], step))

    for invalid in exp["lsp"]["invalid_edits"]:
        def step(client: LspClient, invalid=invalid) -> str:
            params: dict = {"textDocument": {"uri": uri, "version": 2}}
            if "contentChanges" in invalid:
                params["contentChanges"] = invalid["contentChanges"]
            client.notify("textDocument/didChange", params)
            barrier_hover(client, uri, 0, 25, base["hover_star_char25"], "invalid edit %s" % invalid["id"])
            return "whole notification rejected; old hover preserved"

        steps.append(("p1.lsp.invalid_edit.%s" % invalid["id"], step))

    def valid_clean(client: LspClient) -> str:
        client.notify("textDocument/didChange", {
            "textDocument": {"uri": uri, "version": clean["version"]},
            "contentChanges": [{"text": clean["source"]}],
        })
        assert_publish(client, uri, clean["version"], clean["diagnostics"], "valid clean change")
        result, notes = hover(client, uri, 0, 27)
        if publishes(notes, uri):
            raise AssertionError("valid clean change produced an extra publish: %s" % short(notes))
        eq(result, clean["hover_star_char27"], "clean hover at char27")
        edits, notes = formatting(client, uri)
        eq(edits, [{"range": full_document_range(clean["source"]), "newText": clean["formatted"]}],
           "formatting after valid clean change")
        return "v%d clean published; hover and formatting match" % clean["version"]

    steps.append(("p1.lsp.valid_change.clean_publish_hover_format", valid_clean))

    def stale_after_v2(client: LspClient) -> str:
        client.notify("textDocument/didChange", {
            "textDocument": {"uri": uri, "version": 1},
            "contentChanges": [{"text": base["source"]}],
        })
        barrier_hover(client, uri, 0, 27, clean["hover_star_char27"], "stale v1 after v2")
        return "stale version ignored without publish; v2 hover preserved"

    steps.append(("p1.lsp.version.stale_after_v2_ignored", stale_after_v2))

    def same_after_v2(client: LspClient) -> str:
        client.notify("textDocument/didChange", {
            "textDocument": {"uri": uri, "version": 2},
            "contentChanges": [{"text": base["source"]}],
        })
        barrier_hover(client, uri, 0, 27, clean["hover_star_char27"], "same v2 after v2")
        return "same version ignored without publish; v2 hover preserved"

    steps.append(("p1.lsp.version.same_after_v2_ignored", same_after_v2))

    def shutdown(client: LspClient) -> str:
        eq(client.shutdown_and_exit(), 0, "exit code after shutdown")
        return "shutdown -> exit rc 0"

    steps.append(("p1.lsp.shutdown.normal", shutdown))
    return steps


def injection_wrapper(marker: str) -> str:
    return "\n".join([
        "import tooling.lsp as lsp",
        "_original_analyze = lsp.analyze",
        "MARKER = %r" % (marker,),
        "def _injected_analyze(text, rules):",
        "    if MARKER in text:",
        "        raise RuntimeError('injected analysis failure')",
        "    return _original_analyze(text, rules)",
        "lsp.analyze = _injected_analyze",
        "raise SystemExit(lsp.main())",
        "",
    ])


def injection_steps(exp: dict) -> list[tuple[str, callable]]:
    base = exp["lsp"]["base"]
    inj = exp["lsp"]["injection"]
    uri = inj["uri"]
    steps: list[tuple[str, callable]] = []

    def open_base(client: LspClient) -> str:
        client.notify("textDocument/didOpen", {"textDocument": {
            "uri": uri, "languageId": "fool", "version": base["version"], "text": base["source"]}})
        assert_publish(client, uri, base["version"], base["diagnostics"], "open base before injection")
        return "open v%d published E0002" % base["version"]

    steps.append(("p1.lsp.inject.open_base", open_base))

    def failed_change(client: LspClient) -> str:
        client.notify("textDocument/didChange", {
            "textDocument": {"uri": uri, "version": inj["failed_version"]},
            "contentChanges": [{"text": inj["failed_source"]}],
        })
        assert_publish(client, uri, inj["failed_version"], [], "failed analysis")
        return "v%d published empty diagnostics" % inj["failed_version"]

    steps.append(("p1.lsp.inject.failed_change_empty_diagnostics", failed_change))

    def hover_and_format(client: LspClient) -> str:
        result, notes = hover(client, uri, 0, 24)
        if result is not None:
            raise AssertionError("hover after failed analysis must be null, got %s" % short(result))
        if publishes(notes, uri):
            raise AssertionError("hover after failed analysis produced unexpected publish: %s" % short(notes))
        edits, notes = formatting(client, uri)
        eq(edits, [], "formatting while analysis is stale")
        if publishes(notes, uri):
            raise AssertionError("formatting after failed analysis produced unexpected publish: %s" % short(notes))
        return "hover null; formatting [] without JSON-RPC error"

    steps.append(("p1.lsp.inject.hover_null_and_formatting_empty", hover_and_format))

    def invalid_while_failed(client: LspClient) -> str:
        client.notify("textDocument/didChange", {
            "textDocument": {"uri": uri, "version": inj["invalid_edit_version"]},
            "contentChanges": inj["invalid_contentChanges"],
        })
        barrier_hover(client, uri, 0, 24, None, "invalid edit while analysis failed")
        return "invalid edit ignored; buffer/version not advanced"

    steps.append(("p1.lsp.inject.invalid_edit_ignored", invalid_while_failed))

    def incremental_recovery(client: LspClient) -> str:
        client.notify("textDocument/didChange", {
            "textDocument": {"uri": uri, "version": inj["recovery_version"]},
            "contentChanges": [inj["recovery_change"]],
        })
        assert_publish(client, uri, inj["recovery_version"], [], "incremental recovery")
        result, notes = hover(client, uri, 0, 24)
        if publishes(notes, uri):
            raise AssertionError("hover after recovery produced unexpected publish: %s" % short(notes))
        eq(result, inj["hover_x_char24"], "recovered hover at char24")
        edits, notes = formatting(client, uri)
        eq(edits, [{"range": full_document_range(inj["recovered_source"]), "newText": inj["recovered_formatted"]}],
           "formatting after incremental recovery")
        return "v%d recovered via incremental edit; hover/format match" % inj["recovery_version"]

    steps.append(("p1.lsp.inject.incremental_recovery", incremental_recovery))

    def shutdown(client: LspClient) -> str:
        eq(client.shutdown_and_exit(), 0, "exit code after injected-failure session")
        return "shutdown -> exit rc 0"

    steps.append(("p1.lsp.inject.shutdown", shutdown))
    return steps


def crlf_steps(exp: dict) -> list[tuple[str, callable]]:
    crlf = exp["lsp"]["crlf_emoji"]
    uri = crlf["uri"]
    steps: list[tuple[str, callable]] = []

    def open_doc(client: LspClient) -> str:
        client.notify("textDocument/didOpen", {"textDocument": {
            "uri": uri, "languageId": "fool", "version": crlf["version"], "text": crlf["source"]}})
        assert_publish(client, uri, crlf["version"], crlf["diagnostics"], "CRLF+emoji open")
        return "CRLF+emoji ranges match independent UTF-16 calculation"

    steps.append(("p1.lsp.crlf_emoji.open_diagnostics", open_doc))

    def edit_and_hover(client: LspClient) -> str:
        client.notify("textDocument/didChange", {
            "textDocument": {"uri": uri, "version": crlf["edit_version"]},
            "contentChanges": crlf["changes"],
        })
        assert_publish(client, uri, crlf["edit_version"], crlf["after_diagnostics"], "CRLF+emoji incremental edit")
        result1, notes1 = hover(client, uri, 1, 32)
        if publishes(notes1, uri):
            raise AssertionError("hover after CRLF edit produced unexpected publish: %s" % short(notes1))
        eq(result1, crlf["hover_star_line1_char32"], "hover on line 1 star after CRLF edit")
        result0, notes0 = hover(client, uri, 0, 25)
        if publishes(notes0, uri):
            raise AssertionError("hover after CRLF edit produced unexpected publish: %s" % short(notes0))
        eq(result0, crlf["hover_star_line0_char25"], "hover on line 0 star after CRLF edit")
        return "two sequential range edits applied; both stars confirmed u32"

    steps.append(("p1.lsp.crlf_emoji.incremental_edit_clean", edit_and_hover))

    def shutdown(client: LspClient) -> str:
        eq(client.shutdown_and_exit(), 0, "exit code after CRLF+emoji session")
        eq(client.stderr_text(), "", "stderr after normal CRLF+emoji session")
        return "shutdown -> exit rc 0; stderr empty"

    steps.append(("p1.lsp.crlf_emoji.shutdown", shutdown))
    return steps


def lsp_literal_steps(exp: dict) -> list[tuple[str, callable]]:
    literal_lsp = exp["lsp"]["literal"]
    literals = exp["literals"]
    uri = literal_lsp["uri"]
    cases = {case["id"]: case for case in literals["cases"]}
    nines_source = literal_source(literals, cases["nines_5000_bare"])
    zeros_source = literal_source(literals, cases["zeros_5000_bare"])
    steps: list[tuple[str, callable]] = []

    def huge_ranges(client: LspClient) -> str:
        client.notify("textDocument/didOpen", {"textDocument": {
            "uri": uri, "languageId": "fool", "version": literal_lsp["nines_version"], "text": nines_source}})
        assert_publish(client, uri, literal_lsp["nines_version"], literal_lsp["nines_diagnostics"], "LSP huge nines")
        client.notify("textDocument/didChange", {
            "textDocument": {"uri": uri, "version": literal_lsp["zeros_version"]},
            "contentChanges": [{"text": zeros_source}],
        })
        assert_publish(client, uri, literal_lsp["zeros_version"], literal_lsp["zeros_diagnostics"], "LSP huge zeros")
        return "5000-digit nines -> E0004; zeros -> clean, no crash"

    steps.append(("p1.lsp.literal.huge_publish_ranges", huge_ranges))

    def shutdown(client: LspClient) -> str:
        eq(client.shutdown_and_exit(), 0, "exit code after literal session")
        eq(client.stderr_text(), "", "stderr after normal literal session")
        return "shutdown -> exit rc 0; stderr empty"

    steps.append(("p1.lsp.literal.shutdown", shutdown))
    return steps


def run_session(rep: Report, root: Path, steps: list[tuple[str, callable]], command: list[str] | None = None) -> None:
    ids = [test_id for test_id, _fn in steps]
    client = None
    try:
        try:
            client = LspClient(root, command)
        except Unavailable as exc:
            for test_id in ids:
                rep.add(test_id, "UNAVAILABLE", str(exc), "lsp")
            return
        except Exception as exc:  # noqa: BLE001
            for test_id in ids:
                rep.add(test_id, "FAIL", "%s: %s\n%s" % (type(exc).__name__, exc, traceback.format_exc(limit=4)), "lsp")
            return
        try:
            client.initialize()
        except Unavailable as exc:
            for test_id in ids:
                rep.add(test_id, "UNAVAILABLE", str(exc), "lsp")
            return
        except Exception as exc:  # noqa: BLE001
            rep.add("p1.lsp.initialize", "FAIL", "%s: %s\n%s" % (type(exc).__name__, exc, traceback.format_exc(limit=4)), "lsp")
            return
        for test_id, fn in steps:
            rep.check(test_id, lambda fn=fn: fn(client), "lsp")
    finally:
        if client is not None:
            client.close()


def suite_lsp(rep: Report, root: Path, exp: dict) -> None:
    run_session(rep, root, normal_steps(exp))
    marker = exp["lsp"]["injection"]["marker"]
    run_session(rep, root, injection_steps(exp), [sys.executable, "-c", injection_wrapper(marker)])
    run_session(rep, root, crlf_steps(exp))
    run_session(rep, root, lsp_literal_steps(exp))


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(REPO_ROOT), help="repository root containing the implementation packages")
    parser.add_argument("--json", dest="json_path", help="optional path for a machine-readable report")
    parser.add_argument(
        "--group",
        action="append",
        choices=["deep", "deep-cpu", "deep-gpu", "literal", "lsp"],
        help=(
            "run only this group (repeatable). deep-cpu needs no GPU (frontend/IR, "
            "Wasm execution, WGSL text generation, Lean); deep-gpu dispatches WGSL "
            "on a real GPU; deep selects both"
        ),
    )
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    if not root.is_dir():
        print("root directory not found: %s" % root, file=sys.stderr)
        return 1
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    try:
        exp = load_expectations(EXPECTATIONS_PATH)
    except Exception as exc:  # noqa: BLE001
        print("P1 expectations invalid: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 1

    selected = args.group or ["deep", "literal", "lsp"]
    groups: list[str] = []
    for group in selected:
        expanded = ["deep-cpu", "deep-gpu"] if group == "deep" else [group]
        for name in expanded:
            if name not in groups:
                groups.append(name)
    rep = Report()
    started = time.time()
    if "deep-cpu" in groups:
        suite_deep_cpu(rep, root, exp)
    if "deep-gpu" in groups:
        suite_deep_gpu(rep, root, exp)
    if "literal" in groups:
        suite_literal(rep, root, exp)
    if "lsp" in groups:
        suite_lsp(rep, root, exp)

    counts = {"PASS": 0, "FAIL": 0, "UNAVAILABLE": 0}
    for item in rep.results:
        counts[item["status"]] += 1
    exit_code = 1 if counts["FAIL"] else (77 if counts["UNAVAILABLE"] else 0)
    for item in rep.results:
        line = "[%s] %s" % (item["status"], item["id"])
        if item["status"] != "PASS" and item["detail"]:
            line += " :: " + item["detail"].splitlines()[0][:260]
        print(line)
    print("SUMMARY PASS=%d FAIL=%d UNAVAILABLE=%d exit=%d root=%s elapsed=%.2fs" % (
        counts["PASS"], counts["FAIL"], counts["UNAVAILABLE"], exit_code, root, time.time() - started))
    if args.json_path:
        path = Path(args.json_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        report = {
            "root": str(root), "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "selected_groups": selected, "executed_groups": groups, "expectations": str(EXPECTATIONS_PATH),
            "summary": counts, "exit_code": exit_code, "results": rep.results,
        }
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
