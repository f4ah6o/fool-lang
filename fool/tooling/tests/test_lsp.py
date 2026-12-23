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
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
BASE = "fn f(x:u32)->u32{return 1+x*2}"
BASE_FORMATTED = "fn f(x: u32) -> u32 {\n  return 1 + x * 2\n}\n"


class LspClient:
    def __init__(self) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "tooling.lsp"],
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
            chunk = self.proc.stderr.read(4096)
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


if __name__ == "__main__":
    unittest.main()
