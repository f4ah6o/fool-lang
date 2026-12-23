"""CLI and real-stdio LSP regressions for deep expressions.

Both drivers load production rules through ``seed.api.load_rules()`` and must
handle the two ~500-level examples that previously raised RecursionError on
the CPU path.  Inputs beyond ``frontend.MAX_EXPR_DEPTH`` must stay alive and
surface E0006 consistently, never a traceback or a lost document.
"""

from __future__ import annotations

import json
import unittest

from frontend import MAX_EXPR_DEPTH

from tooling.tests.test_cli import run_cli
from tooling.tests.test_lsp import LspClient

PREFIX = "fn f(x:u32)->u32{return "
SUFFIX = "}"
CHAIN_498 = PREFIX + "+".join(["x"] * 498) + SUFFIX
PARENS_496 = PREFIX + "(" * 496 + "x" + ")" * 496 + SUFFIX
CHAIN_FORMATTED = "fn f(x: u32) -> u32 {\n  return " + " + ".join(["x"] * 498) + "\n}\n"
PARENS_FORMATTED = "fn f(x: u32) -> u32 {\n  return x\n}\n"


class CliDepthTests(unittest.TestCase):
    def test_check_format_lint_accept_both_500_level_examples(self):
        for name, source, expected_format in (
            ("chain", CHAIN_498, CHAIN_FORMATTED),
            ("parens", PARENS_496, PARENS_FORMATTED),
        ):
            with self.subTest(name=name):
                proc = run_cli(["check"], source.encode("utf-8"))
                self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
                self.assertEqual(proc.stderr, b"")
                result = json.loads(proc.stdout.decode("utf-8"))
                self.assertEqual(result["diagnostics"], [])
                self.assertEqual(len(result["ir"]), 1)
                if name == "chain":
                    node = result["ir"][0]["body"]
                    count = 0
                    while isinstance(node, list) and node[:2] == [1, 1] and len(node) == 4 and isinstance(node[2], list):
                        count += 1
                        node = node[2]
                    self.assertEqual(count, 497)
                    self.assertEqual(node, ["arg", 1, 0])
                else:
                    self.assertEqual(result["ir"][0]["body"], ["arg", 1, 0])
                    node = result["tree"]["functions"][0]["body"]
                    count = 0
                    while node["kind"] == "paren":
                        count += 1
                        node = node["inner"]
                    self.assertEqual(count, 496)

                proc = run_cli(["format"], source.encode("utf-8"))
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(proc.stderr, b"")
                formatted = proc.stdout.decode("utf-8")
                self.assertEqual(formatted, expected_format)
                again = run_cli(["format"], formatted.encode("utf-8"))
                self.assertEqual(again.returncode, 0)
                self.assertEqual(again.stdout.decode("utf-8"), formatted)
                # Re-analysis of the formatted document keeps the same IR.
                recheck = run_cli(["check"], formatted.encode("utf-8"))
                self.assertEqual(recheck.returncode, 0)
                self.assertEqual(json.loads(recheck.stdout)["ir"], result["ir"])

                proc = run_cli(["lint"], source.encode("utf-8"))
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(json.loads(proc.stdout), [])

    def test_deeper_than_limit_reports_E0006_without_traceback(self):
        for count in (MAX_EXPR_DEPTH, 5000, 20000):
            source = PREFIX + "(" * count + "x" + ")" * count + SUFFIX
            with self.subTest(count=count):
                proc = run_cli(["check"], source.encode("utf-8"))
                self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
                self.assertEqual(proc.stderr, b"")
                self.assertNotIn(b"Traceback", proc.stderr)
                result = json.loads(proc.stdout.decode("utf-8"))
                self.assertEqual(result["ir"], [])
                self.assertEqual(
                    result["diagnostics"],
                    [{
                        "code": "E0006",
                        "severity": "error",
                        "start": len(PREFIX),
                        "end": len(source) - 1,
                        "args": [str(MAX_EXPR_DEPTH)],
                    }],
                )
                # The tree is explicitly cut at the documented budget.
                node = result["tree"]["functions"][0]["body"]
                depth = 0
                while node["kind"] == "paren":
                    depth += 1
                    node = node["inner"]
                self.assertEqual(depth, MAX_EXPR_DEPTH)
                self.assertEqual(node["kind"], "truncated")

                proc = run_cli(["format"], source.encode("utf-8"))
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(proc.stderr, b"")
                self.assertEqual(proc.stdout.decode("utf-8"), source)
                proc = run_cli(["lint"], source.encode("utf-8"))
                self.assertEqual(proc.returncode, 0)
                self.assertEqual([d["code"] for d in json.loads(proc.stdout)], ["E0006"])

    def test_deep_operator_chain_reports_E0006_without_traceback(self):
        for count in (MAX_EXPR_DEPTH + 1, 5000, 20000):
            source = PREFIX + "+".join(["x"] * count) + SUFFIX
            with self.subTest(count=count):
                proc = run_cli(["check"], source.encode("utf-8"))
                self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
                self.assertEqual(proc.stderr, b"")
                self.assertNotIn(b"Traceback", proc.stderr)
                result = json.loads(proc.stdout.decode("utf-8"))
                self.assertEqual(result["ir"], [])
                self.assertEqual(
                    result["diagnostics"],
                    [{
                        "code": "E0006",
                        "severity": "error",
                        "start": len(PREFIX),
                        "end": len(source) - 1,
                        "args": [str(MAX_EXPR_DEPTH)],
                    }],
                )
                # The over-limit tree is cut at the documented budget.
                node = result["tree"]["functions"][0]["body"]
                depth = 0
                while node["kind"] == "binary":
                    depth += 1
                    node = node["left"]
                self.assertEqual(depth, MAX_EXPR_DEPTH)
                self.assertEqual(node["kind"], "truncated")

                proc = run_cli(["format"], source.encode("utf-8"))
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(proc.stderr, b"")
                self.assertEqual(proc.stdout.decode("utf-8"), source)
                proc = run_cli(["lint"], source.encode("utf-8"))
                self.assertEqual(proc.returncode, 0)
                self.assertEqual([d["code"] for d in json.loads(proc.stdout)], ["E0006"])


class LspDepthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = LspClient()
        self.addCleanup(self.client.close)

    def _open(self, uri: str, text: str, version: int = 1):
        self.client.notify(
            "textDocument/didOpen",
            {"textDocument": {"uri": uri, "languageId": "fool", "version": version, "text": text}},
        )
        return self.client.expect_publish(uri)

    def _change(self, uri: str, version: int, text: str):
        self.client.notify(
            "textDocument/didChange",
            {"textDocument": {"uri": uri, "version": version}, "contentChanges": [{"text": text}]},
        )
        return self.client.expect_publish(uri)

    def test_real_stdio_deep_documents_hover_format_diagnose(self):
        client = self.client
        client.initialize()

        # 1. 498-term left-deep addition: clean diagnostics, u32 hover,
        #    canonical formatting, and a second formatting is a no-op.
        uri = "file:///tmp/fool_deep_chain.fool"
        publish = self._open(uri, CHAIN_498)
        self.assertEqual(publish["params"]["version"], 1)
        self.assertEqual(publish["params"]["diagnostics"], [])
        for character in (24, 25, 1020 - 2):
            hover = client.request(
                "textDocument/hover",
                {"textDocument": {"uri": uri}, "position": {"line": 0, "character": character}},
            )
            self.assertEqual(hover["result"]["contents"], {"kind": "markdown", "value": "u32"})
        formatting = client.request(
            "textDocument/formatting",
            {"textDocument": {"uri": uri}, "options": {"tabSize": 2, "insertSpaces": True}},
        )
        client.assert_no_error(formatting)
        edits = formatting["result"]
        self.assertEqual(len(edits), 1)
        self.assertEqual(edits[0]["newText"], CHAIN_FORMATTED)
        self.assertEqual(
            edits[0]["range"],
            {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": len(CHAIN_498)}},
        )
        publish = self._change(uri, 2, edits[0]["newText"])
        self.assertEqual(publish["params"]["diagnostics"], [])
        again = client.request(
            "textDocument/formatting",
            {"textDocument": {"uri": uri}, "options": {"tabSize": 2, "insertSpaces": True}},
        )
        self.assertEqual(again["result"], [])

        # 2. 496 nested parentheses: accepted, hover works, redundant parens
        #    are removed and the formatted text still means `x`.
        uri2 = "file:///tmp/fool_deep_parens.fool"
        publish = self._open(uri2, PARENS_496)
        self.assertEqual(publish["params"]["diagnostics"], [])
        x_char = len(PREFIX) + 496
        hover = client.request(
            "textDocument/hover",
            {"textDocument": {"uri": uri2}, "position": {"line": 0, "character": x_char}},
        )
        self.assertEqual(hover["result"]["contents"], {"kind": "markdown", "value": "u32"})
        self.assertEqual(
            hover["result"]["range"],
            {"start": {"line": 0, "character": x_char}, "end": {"line": 0, "character": x_char + 1}},
        )
        formatting = client.request(
            "textDocument/formatting",
            {"textDocument": {"uri": uri2}, "options": {"tabSize": 2, "insertSpaces": True}},
        )
        edits = formatting["result"]
        self.assertEqual(len(edits), 1)
        self.assertEqual(edits[0]["newText"], PARENS_FORMATTED)
        publish = self._change(uri2, 2, edits[0]["newText"])
        self.assertEqual(publish["params"]["diagnostics"], [])
        again = client.request(
            "textDocument/formatting",
            {"textDocument": {"uri": uri2}, "options": {"tabSize": 2, "insertSpaces": True}},
        )
        self.assertEqual(again["result"], [])

        # 3. Beyond the limit: publish E0006 instead of crashing; formatting
        #    is non-destructive (empty edit list because text is unchanged).
        deep = PREFIX + "(" * 5000 + "x" + ")" * 5000 + SUFFIX
        publish = self._change(uri, 3, deep)
        self.assertEqual(publish["params"]["version"], 3)
        diagnostics = publish["params"]["diagnostics"]
        self.assertEqual(len(diagnostics), 1)
        diag = diagnostics[0]
        self.assertEqual(diag["code"], "E0006")
        self.assertEqual(diag["severity"], 1)
        self.assertEqual(diag["source"], "fool")
        self.assertEqual(diag["message"], "expression nesting exceeds supported limit")
        self.assertEqual(diag["data"], {"args": [str(MAX_EXPR_DEPTH)], "start": len(PREFIX), "end": len(deep) - 1})
        self.assertEqual(
            diag["range"],
            {"start": {"line": 0, "character": len(PREFIX)}, "end": {"line": 0, "character": len(deep) - 1}},
        )
        # No token types are confirmed for a rejected expression.
        hover = client.request(
            "textDocument/hover",
            {"textDocument": {"uri": uri}, "position": {"line": 0, "character": len(PREFIX) + 5000}},
        )
        self.assertIsNone(hover["result"])
        formatting = client.request(
            "textDocument/formatting",
            {"textDocument": {"uri": uri}, "options": {"tabSize": 2, "insertSpaces": True}},
        )
        client.assert_no_error(formatting)
        self.assertEqual(formatting["result"], [])

        # 4. Editing back to a valid deep expression clears the old E0006.
        publish = self._change(uri, 4, PARENS_496)
        self.assertEqual(publish["params"]["version"], 4)
        self.assertEqual(publish["params"]["diagnostics"], [])
        hover = client.request(
            "textDocument/hover",
            {"textDocument": {"uri": uri}, "position": {"line": 0, "character": x_char}},
        )
        self.assertEqual(hover["result"]["contents"], {"kind": "markdown", "value": "u32"})

        self.assertEqual(client.shutdown_and_exit(), 0)
        stderr = b"".join(client.stderr_chunks).decode("utf-8", "replace")
        self.assertEqual(stderr, "")

    def test_real_stdio_deep_operator_chain_beyond_limit(self):
        client = self.client
        client.initialize()
        uri = "file:///tmp/fool_deep_chain_limit.fool"
        source = PREFIX + "+".join(["x"] * 5000) + SUFFIX

        publish = self._open(uri, source)
        self.assertEqual(publish["params"]["version"], 1)
        diagnostics = publish["params"]["diagnostics"]
        self.assertEqual(len(diagnostics), 1)
        diag = diagnostics[0]
        self.assertEqual(diag["code"], "E0006")
        self.assertEqual(diag["severity"], 1)
        self.assertEqual(diag["message"], "expression nesting exceeds supported limit")
        self.assertEqual(
            diag["data"],
            {"args": [str(MAX_EXPR_DEPTH)], "start": len(PREFIX), "end": len(source) - 1},
        )

        hover = client.request(
            "textDocument/hover",
            {"textDocument": {"uri": uri}, "position": {"line": 0, "character": len(PREFIX)}},
        )
        self.assertIsNone(hover["result"])
        formatting = client.request(
            "textDocument/formatting",
            {"textDocument": {"uri": uri}, "options": {"tabSize": 2, "insertSpaces": True}},
        )
        client.assert_no_error(formatting)
        self.assertEqual(formatting["result"], [])
        self.assertEqual(client.shutdown_and_exit(), 0)
        stderr = b"".join(client.stderr_chunks).decode("utf-8", "replace")
        self.assertEqual(stderr, "")


if __name__ == "__main__":
    unittest.main()
