"""Real stdio LSP integration tests: subprocess + Content-Length framing.

The server is started as ``python -m tooling.lsp`` with no ``--rules`` option,
so it loads production rules through ``seed.api.load_rules()``.
"""

from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
BASE = "fn f(x:u32)->u32{return 1+x*2}"
BASE_FORMATTED = "fn f(x: u32) -> u32 {\n  return 1 + x * 2\n}\n"


def run_cli(source: str, subcommand: str = "check") -> "subprocess.CompletedProcess[bytes]":
    return subprocess.run(
        [sys.executable, "-m", "tooling.cli", subcommand],
        input=source.encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(ROOT),
        timeout=60,
    )


class LspClient:
    def __init__(self, command: Optional[List[str]] = None) -> None:
        self.proc = subprocess.Popen(
            command if command is not None else [sys.executable, "-m", "tooling.lsp"],
            cwd=str(ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.queue: "queue.Queue[Any]" = queue.Queue()
        self.stderr_chunks: List[bytes] = []
        self.notifications: List[Dict[str, Any]] = []
        self.next_id = 1
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        self._err_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self._err_reader.start()

    def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        while True:
            # read1 returns whatever is available so tests can observe stderr
            # while the server is still running, not only at EOF.
            chunk = self.proc.stderr.read1(4096)
            if not chunk:
                break
            self.stderr_chunks.append(chunk)

    def _read_loop(self) -> None:
        stream = self.proc.stdout
        assert stream is not None
        try:
            while True:
                headers: Dict[str, str] = {}
                while True:
                    line = stream.readline()
                    if not line:
                        return
                    if line in (b"\r\n", b"\n"):
                        break
                    name, value = line.decode("ascii").split(":", 1)
                    headers[name.strip().lower()] = value.strip()
                length = int(headers["content-length"])
                body = b""
                while len(body) < length:
                    chunk = stream.read(length - len(body))
                    if not chunk:
                        return
                    body += chunk
                self.queue.put(json.loads(body.decode("utf-8")))
        except Exception as exc:  # surfaced to the test thread
            self.queue.put({"__reader_error__": repr(exc)})

    def send(self, message: Dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        body = json.dumps(message, ensure_ascii=False).encode("utf-8")
        self.proc.stdin.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
        self.proc.stdin.flush()

    def recv(self, timeout: float = 10.0) -> Dict[str, Any]:
        try:
            message = self.queue.get(timeout=timeout)
        except queue.Empty:
            stderr = b"".join(self.stderr_chunks).decode("utf-8", "replace")
            raise AssertionError(f"timed out waiting for LSP message; stderr={stderr!r}")
        if isinstance(message, dict) and "__reader_error__" in message:
            raise AssertionError(f"reader failed: {message['__reader_error__']}")
        return message

    def request(self, method: str, params: Any = None) -> Dict[str, Any]:
        msg_id = self.next_id
        self.next_id += 1
        message: Dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id, "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)
        while True:
            incoming = self.recv()
            if incoming.get("id") == msg_id and "method" not in incoming:
                return incoming
            if "method" in incoming:
                self.notifications.append(incoming)
                continue
            raise AssertionError(f"unexpected message while waiting for {method}: {incoming!r}")

    def notify(self, method: str, params: Any = None) -> None:
        message: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)

    def expect_publish(self, uri: str, timeout: float = 10.0) -> Dict[str, Any]:
        while True:
            incoming = self.recv(timeout)
            if incoming.get("method") == "textDocument/publishDiagnostics" and incoming["params"]["uri"] == uri:
                return incoming
            self.notifications.append(incoming)

    def initialize(self) -> Dict[str, Any]:
        response = self.request(
            "initialize",
            {"processId": None, "rootUri": None, "capabilities": {}, "clientInfo": {"name": "fool-test"}},
        )
        self.assert_no_error(response)
        self.notify("initialized", {})
        return response["result"]

    @staticmethod
    def assert_no_error(response: Dict[str, Any]) -> None:
        if "error" in response:
            raise AssertionError(f"unexpected JSON-RPC error: {response['error']!r}")

    def shutdown_and_exit(self) -> int:
        response = self.request("shutdown")
        if "error" in response or response.get("result") is not None:
            raise AssertionError(f"bad shutdown response: {response!r}")
        self.notify("exit")
        return self.proc.wait(timeout=10)

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=10)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass


class LspStdioTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = LspClient()
        self.addCleanup(self.client.close)

    def _open(self, uri: str, text: str, version: int = 1) -> Dict[str, Any]:
        self.client.notify(
            "textDocument/didOpen",
            {"textDocument": {"uri": uri, "languageId": "fool", "version": version, "text": text}},
        )
        return self.client.expect_publish(uri)

    def test_initialize_didopen_hover_format_didchange_shutdown_exit(self):
        client = self.client
        result = client.initialize()
        capabilities = result["capabilities"]
        self.assertEqual(capabilities["positionEncoding"], "utf-16")
        self.assertEqual(capabilities["textDocumentSync"]["change"], 2)
        self.assertTrue(capabilities["textDocumentSync"]["openClose"])
        self.assertTrue(capabilities["hoverProvider"])
        self.assertTrue(capabilities["documentFormattingProvider"])

        uri = "file:///tmp/fool_lifecycle.fool"
        publish = self._open(uri, BASE)
        self.assertEqual(publish["params"]["version"], 1)
        self.assertEqual(publish["params"]["diagnostics"], [])

        # Hover on '*' in `1+x*2` is u32; x and 2 are also u32.
        hover = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 0, "character": 27}})
        client.assert_no_error(hover)
        self.assertEqual(hover["result"]["contents"], {"kind": "markdown", "value": "u32"})
        self.assertEqual(hover["result"]["range"], {"start": {"line": 0, "character": 27}, "end": {"line": 0, "character": 28}})
        for character, expected_type in ((26, "u32"), (24, "u32"), (28, "u32")):
            response = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 0, "character": character}})
            self.assertEqual(response["result"]["contents"]["value"], expected_type)

        # Formatting returns one full-document edit with the canonical text.
        formatting = client.request(
            "textDocument/formatting",
            {"textDocument": {"uri": uri}, "options": {"tabSize": 2, "insertSpaces": True}},
        )
        client.assert_no_error(formatting)
        edits = formatting["result"]
        self.assertEqual(len(edits), 1)
        self.assertEqual(edits[0]["newText"], BASE_FORMATTED)
        self.assertEqual(edits[0]["range"], {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 30}})

        # Apply the edit through an incremental range didChange (version 2).
        client.notify(
            "textDocument/didChange",
            {"textDocument": {"uri": uri, "version": 2}, "contentChanges": [{"range": edits[0]["range"], "text": edits[0]["newText"]}]},
        )
        publish = client.expect_publish(uri)
        self.assertEqual(publish["params"]["version"], 2)
        self.assertEqual(publish["params"]["diagnostics"], [])
        # Second formatting is a zero change.
        again = client.request("textDocument/formatting", {"textDocument": {"uri": uri}, "options": {"tabSize": 2, "insertSpaces": True}})
        self.assertEqual(again["result"], [])

        # Delete the trailing 2 on line 1: missing RHS at the following '}'.
        client.notify(
            "textDocument/didChange",
            {
                "textDocument": {"uri": uri, "version": 3},
                "contentChanges": [{"range": {"start": {"line": 1, "character": 17}, "end": {"line": 1, "character": 18}}, "text": ""}],
            },
        )
        publish = client.expect_publish(uri)
        self.assertEqual(publish["params"]["version"], 3)
        diagnostics = publish["params"]["diagnostics"]
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0]["code"], "E0001")
        self.assertEqual(diagnostics[0]["severity"], 1)
        self.assertEqual(diagnostics[0]["range"], {"start": {"line": 2, "character": 0}, "end": {"line": 2, "character": 0}})
        self.assertEqual(diagnostics[0]["source"], "fool")

        # Reinsert 2 at the same place (version 4): the diagnostic disappears.
        client.notify(
            "textDocument/didChange",
            {
                "textDocument": {"uri": uri, "version": 4},
                "contentChanges": [{"range": {"start": {"line": 1, "character": 17}, "end": {"line": 1, "character": 17}}, "text": "2"}],
            },
        )
        publish = client.expect_publish(uri)
        self.assertEqual(publish["params"]["version"], 4)
        self.assertEqual(publish["params"]["diagnostics"], [])

        # A stale version 3 change must not overwrite version 4.
        client.notifications.clear()
        client.notify(
            "textDocument/didChange",
            {"textDocument": {"uri": uri, "version": 3}, "contentChanges": [{"text": "fn f(x:u32)->u32{return x*}"}]},
        )
        hover = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 1, "character": 15}})
        self.assertEqual(hover["result"]["contents"]["value"], "u32")
        self.assertEqual(hover["result"]["range"], {"start": {"line": 1, "character": 15}, "end": {"line": 1, "character": 16}})
        stale_publishes = [n for n in client.notifications if n.get("method") == "textDocument/publishDiagnostics"]
        self.assertEqual(stale_publishes, [], "stale didChange must not publish diagnostics")

        # didClose clears diagnostics for the document.
        client.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
        publish = client.expect_publish(uri)
        self.assertEqual(publish["params"]["diagnostics"], [])

        code = client.shutdown_and_exit()
        self.assertEqual(code, 0)
        stderr = b"".join(client.stderr_chunks).decode("utf-8", "replace")
        self.assertEqual(stderr, "")

    def test_cli_and_lsp_return_same_code_severity_and_range(self):
        client = self.client
        client.initialize()
        source = "fn f(x:u32)->u32{return x*true}"
        uri = "file:///tmp/fool_mismatch.fool"
        publish = self._open(uri, source)
        diagnostics = publish["params"]["diagnostics"]
        self.assertEqual(len(diagnostics), 1)
        lsp_diag = diagnostics[0]
        self.assertEqual(lsp_diag["code"], "E0002")
        self.assertEqual(lsp_diag["severity"], 1)
        self.assertEqual(lsp_diag["range"], {"start": {"line": 0, "character": 26}, "end": {"line": 0, "character": 30}})
        self.assertEqual(lsp_diag["data"]["start"], 26)
        self.assertEqual(lsp_diag["data"]["end"], 30)

        cli_proc = subprocess.run(
            [sys.executable, "-m", "tooling.cli", "check"],
            input=source.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(ROOT),
            timeout=30,
        )
        self.assertEqual(cli_proc.returncode, 0)
        cli_result = json.loads(cli_proc.stdout.decode("utf-8"))
        self.assertEqual(len(cli_result["diagnostics"]), 1)
        cli_diag = cli_result["diagnostics"][0]
        self.assertEqual(cli_diag["code"], lsp_diag["code"])
        self.assertEqual(cli_diag["severity"], "error")
        self.assertEqual(lsp_diag["severity"], 1)
        self.assertEqual(cli_diag["start"], lsp_diag["range"]["start"]["character"])
        self.assertEqual(cli_diag["end"], lsp_diag["range"]["end"]["character"])
        self.assertEqual(cli_diag["args"], lsp_diag["data"]["args"])

        # The operator * has no confirmed type when an operand mismatches;
        # the bool literal itself still hovers as bool.
        hover_op = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 0, "character": 25}})
        self.assertIsNone(hover_op["result"])
        hover_true = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 0, "character": 26}})
        self.assertEqual(hover_true["result"]["contents"]["value"], "bool")

        self.assertEqual(client.shutdown_and_exit(), 0)

    def test_utf16_after_emoji_and_non_ascii_comment(self):
        client = self.client
        client.initialize()
        source = "fn f(x:u32)->u32{return /*😀*/ x*true}"
        prefix = source[: source.index("true")]
        start_byte = len(prefix.encode("utf-8"))
        start_char = len(prefix.encode("utf-16-le")) // 2
        self.assertEqual(start_char, len(prefix) + 1)

        uri = "file:///tmp/fool_emoji.fool"
        publish = self._open(uri, source)
        diagnostics = publish["params"]["diagnostics"]
        self.assertEqual(len(diagnostics), 1)
        diag = diagnostics[0]
        self.assertEqual(diag["code"], "E0002")
        self.assertEqual(diag["severity"], 1)
        self.assertEqual(diag["range"], {"start": {"line": 0, "character": start_char}, "end": {"line": 0, "character": start_char + 4}})
        self.assertEqual(diag["data"]["start"], start_byte)
        self.assertEqual(diag["data"]["end"], start_byte + 4)

        # CLI uses the same UTF-8 byte offsets; verify the cross-conversion.
        cli_proc = subprocess.run(
            [sys.executable, "-m", "tooling.cli", "check"],
            input=source.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(ROOT),
            timeout=30,
        )
        cli_diag = json.loads(cli_proc.stdout.decode("utf-8"))["diagnostics"][0]
        self.assertEqual(cli_diag["code"], "E0002")
        self.assertEqual(cli_diag["start"], start_byte)
        self.assertEqual(cli_diag["end"], start_byte + 4)
        self.assertEqual(start_byte, start_char + 2, "emoji adds 4 UTF-8 bytes but 2 UTF-16 units")

        # Hover on x after the emoji uses UTF-16 columns correctly.  (The '*'
        # has no confirmed type yet because its right operand is bool.)
        x_index = source.index("x*")
        x_char = len(source[:x_index].encode("utf-16-le")) // 2
        hover = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 0, "character": x_char}})
        self.assertEqual(hover["result"]["contents"]["value"], "u32")
        self.assertEqual(hover["result"]["range"], {"start": {"line": 0, "character": x_char}, "end": {"line": 0, "character": x_char + 1}})
        star_index = x_index + 1  # the operator, not the '*' in '/*'
        star_char = len(source[:star_index].encode("utf-16-le")) // 2
        hover_star = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 0, "character": star_char}})
        self.assertIsNone(hover_star["result"])

        # Range-edit true -> x using UTF-16 columns after the emoji.
        client.notify(
            "textDocument/didChange",
            {
                "textDocument": {"uri": uri, "version": 2},
                "contentChanges": [{"range": {"start": {"line": 0, "character": start_char}, "end": {"line": 0, "character": start_char + 4}}, "text": "x"}],
            },
        )
        publish = client.expect_publish(uri)
        self.assertEqual(publish["params"]["version"], 2)
        self.assertEqual(publish["params"]["diagnostics"], [])
        # After the edit x*true -> x*x the operator * is confirmed u32.
        hover_star2 = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 0, "character": star_char}})
        self.assertEqual(hover_star2["result"]["contents"]["value"], "u32")
        self.assertEqual(hover_star2["result"]["range"], {"start": {"line": 0, "character": star_char}, "end": {"line": 0, "character": star_char + 1}})

        # Japanese line comment: the error on the next line is at line 1 char 2.
        multiline = "fn f(x:u32)->u32{return x // 日本語😀\n* true}"
        uri2 = "file:///tmp/fool_multiline.fool"
        publish2 = self._open(uri2, multiline)
        diagnostics2 = publish2["params"]["diagnostics"]
        self.assertEqual(len(diagnostics2), 1)
        self.assertEqual(diagnostics2[0]["code"], "E0002")
        self.assertEqual(diagnostics2[0]["range"], {"start": {"line": 1, "character": 2}, "end": {"line": 1, "character": 6}})
        cli2 = subprocess.run(
            [sys.executable, "-m", "tooling.cli", "check"],
            input=multiline.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(ROOT),
            timeout=30,
        )
        cli2_diag = json.loads(cli2.stdout.decode("utf-8"))["diagnostics"][0]
        self.assertEqual(cli2_diag["start"], len(multiline[: multiline.index("true")].encode("utf-8")))
        self.assertEqual(cli2_diag["end"], cli2_diag["start"] + 4)
        self.assertEqual(client.shutdown_and_exit(), 0)

    def test_unknown_request_and_exit_without_shutdown(self):
        client = self.client
        client.initialize()
        unknown = client.request("textDocument/definition", {"textDocument": {"uri": "file:///none.fool"}, "position": {"line": 0, "character": 0}})
        self.assertEqual(unknown["error"]["code"], -32601)
        missing_hover = client.request("textDocument/hover", {"textDocument": {"uri": "file:///none.fool"}, "position": {"line": 0, "character": 0}})
        self.assertIsNone(missing_hover["result"])
        client.notify("exit")
        code = client.proc.wait(timeout=10)
        self.assertEqual(code, 1, "exit without shutdown must use exit code 1")

    def test_huge_integer_literals_over_stdio_and_cli(self):
        client = self.client
        client.initialize()
        nine = "9" * 5000
        uri = "file:///tmp/fool_bigint_nine.fool"
        source = "fn f(x:u32)->u32{return " + nine + "}"
        publish = self._open(uri, source, version=1)
        diags = publish["params"]["diagnostics"]
        self.assertEqual(len(diags), 1)
        diag = diags[0]
        self.assertEqual(diag["code"], "E0004")
        self.assertEqual(diag["severity"], 1)
        self.assertEqual(diag["message"], "number out of u32 range")
        self.assertEqual(diag["range"], {"start": {"line": 0, "character": 24}, "end": {"line": 0, "character": 5024}})
        self.assertEqual(diag["data"], {"args": [], "start": 24, "end": 5024})

        # CLI check reports the same code, severity, range and args without crashing.
        proc = run_cli(source, "check")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, b"")
        cli_result = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(cli_result["ir"], [])
        self.assertEqual(
            cli_result["diagnostics"],
            [{"code": "E0004", "severity": "error", "start": 24, "end": 5024, "args": []}],
        )

        # Formatting keeps every digit and is canonical even though E0004 is present.
        formatted = client.request(
            "textDocument/formatting",
            {"textDocument": {"uri": uri}, "options": {"tabSize": 2, "insertSpaces": True}},
        )
        client.assert_no_error(formatted)
        edits = formatted["result"]
        self.assertEqual(len(edits), 1)
        self.assertEqual(edits[0]["newText"], "fn f(x: u32) -> u32 {\n  return " + nine + "\n}\n")

        # Apply the formatting edit (v2): the same literal is E0004 on line 1.
        client.notify(
            "textDocument/didChange",
            {
                "textDocument": {"uri": uri, "version": 2},
                "contentChanges": [{"range": edits[0]["range"], "text": edits[0]["newText"]}],
            },
        )
        publish = client.expect_publish(uri)
        self.assertEqual(publish["params"]["version"], 2)
        diags = publish["params"]["diagnostics"]
        self.assertEqual(len(diags), 1)
        self.assertEqual(diags[0]["code"], "E0004")
        self.assertEqual(diags[0]["range"], {"start": {"line": 1, "character": 9}, "end": {"line": 1, "character": 5009}})
        prefix = "fn f(x: u32) -> u32 {\n  return "
        self.assertEqual(diags[0]["data"]["start"], len(prefix.encode("utf-8")))
        self.assertEqual(diags[0]["data"]["end"], len(prefix.encode("utf-8")) + 5000)

        # Replace with 5000 zeros (v3): the value is u32 0 and the diagnostic clears.
        zeros = "0" * 5000
        zero_source = "fn f(x:u32)->u32{return " + zeros + "}"
        client.notify(
            "textDocument/didChange",
            {"textDocument": {"uri": uri, "version": 3}, "contentChanges": [{"text": zero_source}]},
        )
        publish = client.expect_publish(uri)
        self.assertEqual(publish["params"]["version"], 3)
        self.assertEqual(publish["params"]["diagnostics"], [])
        proc_zero = run_cli(zero_source, "check")
        self.assertEqual(proc_zero.returncode, 0, proc_zero.stderr)
        zero_result = json.loads(proc_zero.stdout.decode("utf-8"))
        self.assertEqual(zero_result["diagnostics"], [])
        self.assertEqual(zero_result["ir"], [{"name": "f", "param": "x", "body": ["lit", 1, 0]}])
        fmt_zero = client.request(
            "textDocument/formatting",
            {"textDocument": {"uri": uri}, "options": {"tabSize": 2, "insertSpaces": True}},
        )
        client.assert_no_error(fmt_zero)
        self.assertEqual(fmt_zero["result"][0]["newText"], "fn f(x: u32) -> u32 {\n  return " + zeros + "\n}\n")

        # W0001 is still decided by the literal value 1, not by the digit count.
        one_uri = "file:///tmp/fool_bigint_one.fool"
        one_source = "fn f(x:u32)->u32{return x*" + "0" * 4999 + "1}"
        publish = self._open(one_uri, one_source, version=1)
        diags = publish["params"]["diagnostics"]
        self.assertEqual(
            [(d["code"], d["severity"], d["range"], d["data"]["args"]) for d in diags],
            [("W0001", 2, {"start": {"line": 0, "character": 24}, "end": {"line": 0, "character": 5026}}, [])],
        )
        self.assertEqual(client.shutdown_and_exit(), 0)
        self.assertEqual(b"".join(client.stderr_chunks).decode("utf-8", "replace"), "")

    def test_invalid_edits_are_rejected_atomically_and_next_version_recovers(self):
        client = self.client
        client.initialize()
        uri = "file:///tmp/fool_invalid_edit.fool"
        publish = self._open(uri, BASE, version=1)
        self.assertEqual(publish["params"]["diagnostics"], [])
        invalid_notifications = [
            # range.start is missing.
            {"textDocument": {"uri": uri, "version": 2}, "contentChanges": [{"range": {"end": {"line": 0, "character": 0}}, "text": "X"}]},
            # replacement text is not a string.
            {"textDocument": {"uri": uri, "version": 3}, "contentChanges": [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 2}}, "text": 123}]},
            # position components have the wrong type.
            {"textDocument": {"uri": uri, "version": 4}, "contentChanges": [{"range": {"start": {"line": "0", "character": 0}, "end": {"line": 0, "character": 2}}, "text": "X"}]},
            # First change is valid, second is malformed: the whole notification is rejected.
            {"textDocument": {"uri": uri, "version": 5}, "contentChanges": [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 2}}, "text": "FN"}, {"range": {"start": {"line": 0}}, "text": "X"}]},
            # contentChanges is not a list.
            {"textDocument": {"uri": uri, "version": 6}, "contentChanges": "not-a-list"},
            # A change entry is not an object.
            {"textDocument": {"uri": uri, "version": 7}, "contentChanges": [42]},
            # range.end is missing.
            {"textDocument": {"uri": uri, "version": 8}, "contentChanges": [{"range": {"start": {"line": 0, "character": 0}}, "text": "X"}]},
        ]
        for notification in invalid_notifications:
            with self.subTest(version=notification["textDocument"]["version"]):
                client.notifications.clear()
                client.notify("textDocument/didChange", notification)
                # The hover request is a barrier: any publish from didChange arrives before its response.
                hover = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 0, "character": 27}})
                client.assert_no_error(hover)
                self.assertEqual(hover["result"]["contents"], {"kind": "markdown", "value": "u32"})
                self.assertEqual(hover["result"]["range"], {"start": {"line": 0, "character": 27}, "end": {"line": 0, "character": 28}})
                publishes = [n for n in client.notifications if n.get("method") == "textDocument/publishDiagnostics"]
                self.assertEqual(publishes, [])
                formatting = client.request(
                    "textDocument/formatting",
                    {"textDocument": {"uri": uri}, "options": {"tabSize": 2, "insertSpaces": True}},
                )
                client.assert_no_error(formatting)
                self.assertEqual(formatting["result"][0]["newText"], BASE_FORMATTED)

        # Rejected notifications did not advance the version: version 2 is still next.
        client.notify(
            "textDocument/didChange",
            {"textDocument": {"uri": uri, "version": 2}, "contentChanges": [{"text": "fn f(x:u32)->u32{return 1+x*1}"}]},
        )
        publish = client.expect_publish(uri)
        self.assertEqual(publish["params"]["version"], 2)
        diags = publish["params"]["diagnostics"]
        self.assertEqual(
            [(d["code"], d["severity"], d["range"]) for d in diags],
            [("W0001", 2, {"start": {"line": 0, "character": 26}, "end": {"line": 0, "character": 29}})],
        )
        self.assertEqual(client.shutdown_and_exit(), 0)
        stderr = b"".join(client.stderr_chunks).decode("utf-8", "replace")
        self.assertIn("invalid contentChanges", stderr)

    def test_missing_text_and_reversed_range_leave_document_buffer_version_unchanged(self):
        """A bad content change must not be silently turned into an edit.

        The initial document carries a diagnostic so that any publish would be
        observable.  Missing ``text`` used to be read as an empty string (a
        full-document wipe), and a reversed range used to be swapped into a
        deletion.  Neither may change the document, the synchronised buffer,
        the accepted version, the diagnostics, hover or formatting.
        """
        client = self.client
        client.initialize()
        uri = "file:///tmp/fool_invalid_content_change.fool"
        bad = "fn f(x:u32)->u32{return x*true}"
        bad_formatted = "fn f(x: u32) -> u32 {\n  return x * true\n}\n"
        publish = self._open(uri, bad, version=1)
        self.assertEqual(
            [(d["code"], d["range"]) for d in publish["params"]["diagnostics"]],
            [("E0002", {"start": {"line": 0, "character": 26}, "end": {"line": 0, "character": 30}})],
        )

        invalid_notifications = [
            # [{}]: text is missing, so this is not an empty full-document replacement.
            ("missing_text_full", [{}]),
            # Missing text with a valid range: not a deletion.
            ("missing_text_range", [{"range": {"start": {"line": 0, "character": 24}, "end": {"line": 0, "character": 25}}}]),
            # start character 2 is after end character 1: must not be swapped.
            ("reversed_range", [{"range": {"start": {"line": 0, "character": 2}, "end": {"line": 0, "character": 1}}, "text": "X"}]),
            # Reversed across lines.
            ("reversed_multiline_range", [{"range": {"start": {"line": 1, "character": 0}, "end": {"line": 0, "character": 1}}, "text": "X"}]),
            # First change is valid (shifts every character), second is invalid:
            # the whole notification is rejected, not just the second change.
            ("atomic_multi_missing_text", [
                {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}}, "text": "//x\n"},
                {"range": {"start": {"line": 1, "character": 0}, "end": {"line": 1, "character": 1}}},
            ]),
            ("atomic_multi_reversed", [
                {"text": BASE},
                {"range": {"start": {"line": 0, "character": 2}, "end": {"line": 0, "character": 1}}, "text": "X"},
            ]),
        ]
        for index, (label, changes) in enumerate(invalid_notifications):
            version = 2 + index
            with self.subTest(case=label):
                client.notifications.clear()
                client.notify(
                    "textDocument/didChange",
                    {"textDocument": {"uri": uri, "version": version}, "contentChanges": changes},
                )
                # The hover request is a barrier: any publish from didChange
                # would arrive before its response.
                hover = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 0, "character": 24}})
                client.assert_no_error(hover)
                self.assertEqual(hover["result"]["contents"], {"kind": "markdown", "value": "u32"})
                self.assertEqual(hover["result"]["range"], {"start": {"line": 0, "character": 24}, "end": {"line": 0, "character": 25}})
                literal = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 0, "character": 27}})
                client.assert_no_error(literal)
                self.assertEqual(literal["result"]["contents"], {"kind": "markdown", "value": "bool"})
                self.assertEqual(literal["result"]["range"], {"start": {"line": 0, "character": 26}, "end": {"line": 0, "character": 30}})
                publishes = [n for n in client.notifications if n.get("method") == "textDocument/publishDiagnostics"]
                self.assertEqual(publishes, [], "invalid edit must not publish diagnostics")
                formatting = client.request(
                    "textDocument/formatting",
                    {"textDocument": {"uri": uri}, "options": {"tabSize": 2, "insertSpaces": True}},
                )
                client.assert_no_error(formatting)
                # Formatting is computed from the unchanged document text.
                self.assertEqual(formatting["result"][0]["newText"], bad_formatted)

        # None of the rejected notifications advanced the accepted version or
        # the buffer: version 2 is still next, and this incremental edit (true
        # -> x at 26..30) applies to the original bad text, clearing E0002.
        client.notify(
            "textDocument/didChange",
            {
                "textDocument": {"uri": uri, "version": 2},
                "contentChanges": [{"range": {"start": {"line": 0, "character": 26}, "end": {"line": 0, "character": 30}}, "text": "x"}],
            },
        )
        publish = client.expect_publish(uri)
        self.assertEqual(publish["params"]["version"], 2)
        self.assertEqual(publish["params"]["diagnostics"], [])
        hover = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 0, "character": 24}})
        client.assert_no_error(hover)
        self.assertEqual(hover["result"]["contents"], {"kind": "markdown", "value": "u32"})
        formatting = client.request(
            "textDocument/formatting",
            {"textDocument": {"uri": uri}, "options": {"tabSize": 2, "insertSpaces": True}},
        )
        client.assert_no_error(formatting)
        self.assertEqual(formatting["result"][0]["newText"], "fn f(x: u32) -> u32 {\n  return x * x\n}\n")

        # A legitimate deletion with an explicit empty string still applies
        # (remove '*' at 25..26 -> undefined name `xx`), then reinserting it recovers.
        client.notify(
            "textDocument/didChange",
            {
                "textDocument": {"uri": uri, "version": 3},
                "contentChanges": [{"range": {"start": {"line": 0, "character": 25}, "end": {"line": 0, "character": 26}}, "text": ""}],
            },
        )
        publish = client.expect_publish(uri)
        self.assertEqual(publish["params"]["version"], 3)
        self.assertEqual(
            [(d["code"], d["range"]) for d in publish["params"]["diagnostics"]],
            [("E0003", {"start": {"line": 0, "character": 24}, "end": {"line": 0, "character": 26}})],
        )
        client.notify(
            "textDocument/didChange",
            {
                "textDocument": {"uri": uri, "version": 4},
                "contentChanges": [{"range": {"start": {"line": 0, "character": 25}, "end": {"line": 0, "character": 25}}, "text": "*"}],
            },
        )
        publish = client.expect_publish(uri)
        self.assertEqual(publish["params"]["version"], 4)
        self.assertEqual(publish["params"]["diagnostics"], [])

        self.assertEqual(client.shutdown_and_exit(), 0)
        stderr = b"".join(client.stderr_chunks).decode("utf-8", "replace")
        # Rejection is reported as invalid contentChanges, not as an analysis
        # exception: the document state was never advanced or withdrawn.
        self.assertIn("invalid contentChanges", stderr)
        self.assertNotIn("analysis failed", stderr)
        self.assertNotIn("Traceback", stderr)

    def test_old_same_and_invalid_versions_are_ignored_then_next_edit_recovers(self):
        client = self.client
        client.initialize()
        uri = "file:///tmp/fool_versions.fool"
        bad = "fn f(x:u32)->u32{return x*true}"
        bad_formatted = "fn f(x: u32) -> u32 {\n  return x * true\n}\n"
        publish = self._open(uri, bad, version=2)
        self.assertEqual(
            [(d["code"], d["range"]) for d in publish["params"]["diagnostics"]],
            [("E0002", {"start": {"line": 0, "character": 26}, "end": {"line": 0, "character": 30}})],
        )
        ignored = [
            ("older version", {"textDocument": {"uri": uri, "version": 1}, "contentChanges": [{"text": BASE}]}),
            ("same version", {"textDocument": {"uri": uri, "version": 2}, "contentChanges": [{"text": BASE}]}),
            ("missing version", {"textDocument": {"uri": uri}, "contentChanges": [{"text": BASE}]}),
            ("string version", {"textDocument": {"uri": uri, "version": "3"}, "contentChanges": [{"text": BASE}]}),
            ("bool version", {"textDocument": {"uri": uri, "version": True}, "contentChanges": [{"text": BASE}]}),
            ("null version", {"textDocument": {"uri": uri, "version": None}, "contentChanges": [{"text": BASE}]}),
        ]
        for label, notification in ignored:
            with self.subTest(case=label):
                client.notifications.clear()
                client.notify("textDocument/didChange", notification)
                hover = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 0, "character": 24}})
                client.assert_no_error(hover)
                self.assertEqual(hover["result"]["contents"], {"kind": "markdown", "value": "u32"})
                self.assertEqual(hover["result"]["range"], {"start": {"line": 0, "character": 24}, "end": {"line": 0, "character": 25}})
                publishes = [n for n in client.notifications if n.get("method") == "textDocument/publishDiagnostics"]
                self.assertEqual(publishes, [])
                formatting = client.request(
                    "textDocument/formatting",
                    {"textDocument": {"uri": uri}, "options": {"tabSize": 2, "insertSpaces": True}},
                )
                client.assert_no_error(formatting)
                self.assertEqual(formatting["result"][0]["newText"], bad_formatted)

        # The next strictly newer edit applies to the accepted bad text: true -> x at 26..30.
        client.notify(
            "textDocument/didChange",
            {
                "textDocument": {"uri": uri, "version": 3},
                "contentChanges": [{"range": {"start": {"line": 0, "character": 26}, "end": {"line": 0, "character": 30}}, "text": "x"}],
            },
        )
        publish = client.expect_publish(uri)
        self.assertEqual(publish["params"]["version"], 3)
        self.assertEqual(publish["params"]["diagnostics"], [])
        hover_star = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 0, "character": 25}})
        client.assert_no_error(hover_star)
        self.assertEqual(hover_star["result"]["contents"], {"kind": "markdown", "value": "u32"})
        self.assertEqual(hover_star["result"]["range"], {"start": {"line": 0, "character": 25}, "end": {"line": 0, "character": 26}})
        self.assertEqual(client.shutdown_and_exit(), 0)

    def test_crlf_emoji_utf16_edit_missing_operand_and_recovery(self):
        client = self.client
        client.initialize()
        uri = "file:///tmp/fool_crlf_emoji.fool"
        source = "fn f(x:u32)->u32{\r\n  return /*😀*/ x*true\r\n}\r\n"
        publish = self._open(uri, source, version=1)
        diags = publish["params"]["diagnostics"]
        self.assertEqual(
            [(d["code"], d["range"], d["data"]["start"], d["data"]["end"]) for d in diags],
            [("E0002", {"start": {"line": 1, "character": 18}, "end": {"line": 1, "character": 22}}, 39, 43)],
        )
        # Replace true with x using UTF-16 columns on a CRLF line after an emoji (v2).
        client.notify(
            "textDocument/didChange",
            {
                "textDocument": {"uri": uri, "version": 2},
                "contentChanges": [{"range": {"start": {"line": 1, "character": 18}, "end": {"line": 1, "character": 22}}, "text": "x"}],
            },
        )
        publish = client.expect_publish(uri)
        self.assertEqual(publish["params"]["version"], 2)
        self.assertEqual(publish["params"]["diagnostics"], [])
        hover_star = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 1, "character": 17}})
        client.assert_no_error(hover_star)
        self.assertEqual(hover_star["result"]["contents"], {"kind": "markdown", "value": "u32"})
        self.assertEqual(hover_star["result"]["range"], {"start": {"line": 1, "character": 17}, "end": {"line": 1, "character": 18}})

        # Delete the right operand while editing (v3): a zero-width E0001 before '}'.
        client.notify(
            "textDocument/didChange",
            {
                "textDocument": {"uri": uri, "version": 3},
                "contentChanges": [{"range": {"start": {"line": 1, "character": 18}, "end": {"line": 1, "character": 19}}, "text": ""}],
            },
        )
        publish = client.expect_publish(uri)
        self.assertEqual(publish["params"]["version"], 3)
        diags = publish["params"]["diagnostics"]
        self.assertEqual(
            [(d["code"], d["range"], d["data"]["start"], d["data"]["end"]) for d in diags],
            [("E0001", {"start": {"line": 2, "character": 0}, "end": {"line": 2, "character": 0}}, 41, 41)],
        )
        hover_missing = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 1, "character": 17}})
        client.assert_no_error(hover_missing)
        self.assertIsNone(hover_missing["result"])
        formatting_missing = client.request(
            "textDocument/formatting",
            {"textDocument": {"uri": uri}, "options": {"tabSize": 2, "insertSpaces": True}},
        )
        client.assert_no_error(formatting_missing)
        self.assertEqual(formatting_missing["result"], [])

        # Reinsert the operand at the UTF-16 position after '*' (v4): recovery.
        client.notify(
            "textDocument/didChange",
            {
                "textDocument": {"uri": uri, "version": 4},
                "contentChanges": [{"range": {"start": {"line": 1, "character": 18}, "end": {"line": 1, "character": 18}}, "text": "x"}],
            },
        )
        publish = client.expect_publish(uri)
        self.assertEqual(publish["params"]["version"], 4)
        self.assertEqual(publish["params"]["diagnostics"], [])
        hover_star2 = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 1, "character": 17}})
        self.assertEqual(hover_star2["result"]["contents"], {"kind": "markdown", "value": "u32"})
        formatting = client.request(
            "textDocument/formatting",
            {"textDocument": {"uri": uri}, "options": {"tabSize": 2, "insertSpaces": True}},
        )
        client.assert_no_error(formatting)
        self.assertEqual(formatting["result"][0]["newText"], "fn f(x: u32) -> u32 {\n  return /*😀*/ x * x\n}\n")
        self.assertEqual(client.shutdown_and_exit(), 0)
        self.assertEqual(b"".join(client.stderr_chunks).decode("utf-8", "replace"), "")


# A stdio server with injected failures.  It is the real ``tooling.lsp.main``
# and real Content-Length framing; only the analysis/formatting calls raise for
# texts carrying the marker strings, so recovery is tested over actual pipes
# without adding any test hook to the production server.
INJECTED_SERVER = "\n".join(
    [
        "import tooling.lsp as lsp",
        "real_analyze = lsp.analyze",
        "real_format = lsp.format_source",
        "def analyze(source, rules):",
        "    if 'BOOM' in source:",
        "        raise RuntimeError('injected analysis failure')",
        "    return real_analyze(source, rules)",
        "def format_source(source, rules):",
        "    if 'FMT' in source:",
        "        raise RuntimeError('injected formatting failure')",
        "    return real_format(source, rules)",
        "lsp.analyze = analyze",
        "lsp.format_source = format_source",
        "raise SystemExit(lsp.main([]))",
    ]
)


class LspInjectedFailureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = LspClient(command=[sys.executable, "-c", INJECTED_SERVER])
        self.addCleanup(self.client.close)

    @staticmethod
    def _wait_stderr(client: LspClient, needle: str, timeout: float = 10.0) -> str:
        deadline = time.time() + timeout
        while True:
            text = b"".join(client.stderr_chunks).decode("utf-8", "replace")
            if needle in text or time.time() >= deadline:
                return text
            time.sleep(0.05)

    def test_analysis_exception_withdraws_diagnostics_and_incremental_edit_recovers(self):
        client = self.client
        client.initialize()
        uri = "file:///tmp/fool_injected_analyze.fool"
        bad = "fn f(x:u32)->u32{return x*true}"
        client.notify(
            "textDocument/didOpen",
            {"textDocument": {"uri": uri, "languageId": "fool", "version": 1, "text": bad}},
        )
        publish = client.expect_publish(uri)
        self.assertEqual(
            [(d["code"], d["range"]) for d in publish["params"]["diagnostics"]],
            [("E0002", {"start": {"line": 0, "character": 26}, "end": {"line": 0, "character": 30}})],
        )

        # v2 makes analysis raise.  The old v1 diagnostics must not survive on the new text.
        client.notify(
            "textDocument/didChange",
            {"textDocument": {"uri": uri, "version": 2}, "contentChanges": [{"text": "fn f(x:u32)->u32{return BOOM}"}]},
        )
        publish = client.expect_publish(uri)
        self.assertEqual(publish["params"]["version"], 2)
        self.assertEqual(publish["params"]["diagnostics"], [])
        self.assertIn("injected analysis failure", self._wait_stderr(client, "injected analysis failure"))

        # Hover and formatting refuse the stale snapshot while the text is unanalysed.
        hover = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 0, "character": 24}})
        client.assert_no_error(hover)
        self.assertIsNone(hover["result"])
        formatting = client.request(
            "textDocument/formatting",
            {"textDocument": {"uri": uri}, "options": {"tabSize": 2, "insertSpaces": True}},
        )
        client.assert_no_error(formatting)
        self.assertEqual(formatting["result"], [])

        # The failed version still counts as the latest accepted version:
        # replaying version 2 is ignored and does not publish or change the text.
        client.notifications.clear()
        client.notify(
            "textDocument/didChange",
            {"textDocument": {"uri": uri, "version": 2}, "contentChanges": [{"text": BASE}]},
        )
        replay_hover = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 0, "character": 24}})
        client.assert_no_error(replay_hover)
        self.assertIsNone(replay_hover["result"])
        replay_publishes = [n for n in client.notifications if n.get("method") == "textDocument/publishDiagnostics"]
        self.assertEqual(replay_publishes, [])

        # A range edit against the failed text (BOOM at 24..28) still applies to the right text.
        client.notify(
            "textDocument/didChange",
            {
                "textDocument": {"uri": uri, "version": 3},
                "contentChanges": [{"range": {"start": {"line": 0, "character": 24}, "end": {"line": 0, "character": 28}}, "text": "1+x*2"}],
            },
        )
        publish = client.expect_publish(uri)
        self.assertEqual(publish["params"]["version"], 3)
        self.assertEqual(publish["params"]["diagnostics"], [])
        hover = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 0, "character": 27}})
        client.assert_no_error(hover)
        self.assertEqual(hover["result"]["contents"], {"kind": "markdown", "value": "u32"})
        self.assertEqual(hover["result"]["range"], {"start": {"line": 0, "character": 27}, "end": {"line": 0, "character": 28}})
        formatting = client.request(
            "textDocument/formatting",
            {"textDocument": {"uri": uri}, "options": {"tabSize": 2, "insertSpaces": True}},
        )
        client.assert_no_error(formatting)
        self.assertEqual(formatting["result"][0]["newText"], BASE_FORMATTED)
        self.assertEqual(client.shutdown_and_exit(), 0)

    def test_failed_open_and_formatting_exception_keep_server_usable(self):
        client = self.client
        client.initialize()
        uri = "file:///tmp/fool_injected_open.fool"
        client.notify(
            "textDocument/didOpen",
            {"textDocument": {"uri": uri, "languageId": "fool", "version": 1, "text": "fn f(x:u32)->u32{return BOOM}"}},
        )
        publish = client.expect_publish(uri)
        self.assertEqual(publish["params"]["version"], 1)
        self.assertEqual(publish["params"]["diagnostics"], [])
        hover = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 0, "character": 24}})
        client.assert_no_error(hover)
        self.assertIsNone(hover["result"])

        # A later valid edit recovers a document whose didOpen analysis failed.
        client.notify(
            "textDocument/didChange",
            {"textDocument": {"uri": uri, "version": 2}, "contentChanges": [{"text": BASE}]},
        )
        publish = client.expect_publish(uri)
        self.assertEqual(publish["params"]["version"], 2)
        self.assertEqual(publish["params"]["diagnostics"], [])
        hover = client.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 0, "character": 27}})
        client.assert_no_error(hover)
        self.assertEqual(hover["result"]["contents"], {"kind": "markdown", "value": "u32"})

        # Formatting failure is contained: no edit, no JSON-RPC error, later formatting works.
        uri2 = "file:///tmp/fool_injected_format.fool"
        fmt_source = "fn f(x:u32)->u32{return 1+x*2} // FMT"
        client.notify(
            "textDocument/didOpen",
            {"textDocument": {"uri": uri2, "languageId": "fool", "version": 1, "text": fmt_source}},
        )
        publish = client.expect_publish(uri2)
        self.assertEqual(publish["params"]["diagnostics"], [])
        formatting = client.request(
            "textDocument/formatting",
            {"textDocument": {"uri": uri2}, "options": {"tabSize": 2, "insertSpaces": True}},
        )
        client.assert_no_error(formatting)
        self.assertEqual(formatting["result"], [])
        self.assertIn("injected formatting failure", self._wait_stderr(client, "injected formatting failure"))

        # Same document, next version without the marker: formatting works again.
        client.notify(
            "textDocument/didChange",
            {"textDocument": {"uri": uri2, "version": 2}, "contentChanges": [{"text": BASE}]},
        )
        publish = client.expect_publish(uri2)
        self.assertEqual(publish["params"]["version"], 2)
        formatting = client.request(
            "textDocument/formatting",
            {"textDocument": {"uri": uri2}, "options": {"tabSize": 2, "insertSpaces": True}},
        )
        client.assert_no_error(formatting)
        self.assertEqual(formatting["result"][0]["newText"], BASE_FORMATTED)
        self.assertEqual(client.shutdown_and_exit(), 0)


if __name__ == "__main__":
    unittest.main()
