"""Language Server Protocol endpoint for fool v1 over real stdio.

    python -m tooling.lsp [--rules PATH]

Default rules are loaded once at startup with ``seed.api.load_rules()``.  The
server speaks JSON-RPC 2.0 with ``Content-Length`` framing on stdin/stdout and
never writes diagnostics or logs to stdout.  Supported messages:

    initialize, initialized, shutdown, exit
    textDocument/didOpen, didChange (full and incremental range edits), didClose
    textDocument/hover            (u32/bool for expression tokens and operators)
    textDocument/formatting       (one full-document TextEdit, or [] if unchanged)

All LSP positions are UTF-16 (line, character); the frontend works in UTF-8
byte offsets and conversion happens at this boundary only.
"""

from __future__ import annotations

import argparse
import json
import sys
import traceback
from dataclasses import dataclass
from typing import Any, BinaryIO, Dict, List, Mapping, Optional

from frontend import analyze, format_source

from .lsp_positions import (
    apply_content_changes,
    full_document_range,
    position_to_index,
    utf8_range_to_lsp_range,
)
from .rules_loader import RulesUnavailable, load_default_rules, load_rules_file

JSONRPC_VERSION = "2.0"

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
SERVER_NOT_INITIALIZED = -32002

DIAGNOSTIC_MESSAGES = {
    "E0001": "syntax error",
    "E0002": "type mismatch",
    "E0003": "undefined name",
    "E0004": "number out of u32 range",
    "E0005": "duplicate name",
    "E0006": "expression nesting exceeds supported limit",
    "W0001": "multiplication by 1 can be simplified",
}


@dataclass
class Document:
    uri: str
    version: Optional[int]
    text: str
    # ``text``/``version``/``analysis`` are the last successfully analysed
    # snapshot and are only replaced together.  ``buffer``/``buffer_version``
    # follow the client's current text, so range edits keep applying to the
    # right text even while analysis of that text is failing.
    buffer: str = ""
    buffer_version: Optional[int] = None
    analysis: Optional[Dict[str, Any]] = None


def _index_to_utf8_byte(text: str, index: int) -> int:
    if index <= 0:
        return 0
    if index > len(text):
        index = len(text)
    return len(text[:index].encode("utf-8"))


class FoolLspServer:
    """Protocol logic independent of the stdio transport (easy to unit test)."""

    def __init__(self, rules: Any) -> None:
        self.rules = rules
        self.documents: Dict[str, Document] = {}
        self.initialized = False
        self.shutdown_requested = False
        self.exit_requested = False
        self.exit_code = 1

    # -- helpers -------------------------------------------------------
    @staticmethod
    def _valid_version(value: Any) -> Optional[int]:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        return None

    @staticmethod
    def _is_current(doc: Document) -> bool:
        """True when the analysed snapshot describes the client's current text."""

        return (
            doc.analysis is not None
            and doc.buffer == doc.text
            and doc.buffer_version == doc.version
        )

    def _analyze(self, uri: str, text: str) -> Optional[Dict[str, Any]]:
        try:
            return analyze(text, self.rules)
        except Exception:
            # The failure is reported on stderr only.  Callers keep the old
            # snapshot intact and never publish it as the result for new text.
            print(f"fool-lsp: analysis failed for {uri}", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            return None

    @staticmethod
    def _empty_publish(uri: str, version: Optional[int]) -> Dict[str, Any]:
        params: Dict[str, Any] = {"uri": uri, "diagnostics": []}
        if version is not None:
            params["version"] = version
        return {"jsonrpc": JSONRPC_VERSION, "method": "textDocument/publishDiagnostics", "params": params}

    def _publish(self, doc: Document) -> Dict[str, Any]:
        lsp_diagnostics = []
        analysis = doc.analysis or {}
        for diag in analysis.get("diagnostics", []):
            code = diag["code"]
            lsp_diagnostics.append(
                {
                    "range": utf8_range_to_lsp_range(doc.text, diag["start"], diag["end"]),
                    "severity": 1 if diag["severity"] == "error" else 2,
                    "code": code,
                    "source": "fool",
                    "message": DIAGNOSTIC_MESSAGES.get(code, code),
                    "data": {
                        "args": list(diag["args"]),
                        "start": diag["start"],
                        "end": diag["end"],
                    },
                }
            )
        params: Dict[str, Any] = {"uri": doc.uri, "diagnostics": lsp_diagnostics}
        if doc.version is not None:
            params["version"] = doc.version
        return {"jsonrpc": JSONRPC_VERSION, "method": "textDocument/publishDiagnostics", "params": params}

    @staticmethod
    def _result(msg_id: Any, result: Any) -> Dict[str, Any]:
        return {"jsonrpc": JSONRPC_VERSION, "id": msg_id, "result": result}

    @staticmethod
    def _error(msg_id: Any, code: int, message: str) -> Dict[str, Any]:
        return {"jsonrpc": JSONRPC_VERSION, "id": msg_id, "error": {"code": code, "message": message}}

    # -- dispatch ------------------------------------------------------
    def process(self, message: Any) -> List[Dict[str, Any]]:
        if not isinstance(message, Mapping):
            return [self._error(None, INVALID_REQUEST, "request must be an object")]
        method = message.get("method")
        has_id = "id" in message
        msg_id = message.get("id")
        params = message.get("params") if isinstance(message.get("params"), Mapping) else {}

        if not isinstance(method, str):
            # A response from the client (we send no requests) is ignored.
            if "result" in message or "error" in message:
                return []
            return [self._error(msg_id if has_id else None, INVALID_REQUEST, "missing method")]

        if method == "exit":
            self.exit_requested = True
            self.exit_code = 0 if self.shutdown_requested else 1
            return []

        if self.shutdown_requested and method != "exit":
            if has_id:
                return [self._error(msg_id, INVALID_REQUEST, "server is shutting down")]
            return []

        try:
            if method == "initialize":
                return [self._result(msg_id, self._initialize())] if has_id else []
            if method == "initialized":
                self.initialized = True
                return []
            if method == "shutdown":
                self.shutdown_requested = True
                return [self._result(msg_id, None)] if has_id else []
            if method == "textDocument/didOpen":
                return self._did_open(params)
            if method == "textDocument/didChange":
                return self._did_change(params)
            if method == "textDocument/didClose":
                return self._did_close(params)
            if method == "textDocument/hover":
                if not has_id:
                    return []
                return [self._result(msg_id, self._hover(params))]
            if method == "textDocument/formatting":
                if not has_id:
                    return []
                return [self._result(msg_id, self._formatting(params))]
            if method in ("initialized", "$/cancelRequest", "$/setTrace", "workspace/didChangeConfiguration", "textDocument/didSave"):
                return []
            if has_id:
                return [self._error(msg_id, METHOD_NOT_FOUND, f"method not found: {method}")]
            # Unknown notifications are ignored per JSON-RPC.
            return []
        except Exception as exc:  # keep the server alive on a bad request
            print(f"fool-lsp: internal error handling {method}: {exc}", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            if has_id:
                return [self._error(msg_id, INTERNAL_ERROR, f"internal error: {exc}")]
            return []

    # -- request handlers ---------------------------------------------
    def _initialize(self) -> Dict[str, Any]:
        return {
            "capabilities": {
                "positionEncoding": "utf-16",
                "textDocumentSync": {"openClose": True, "change": 2},
                "hoverProvider": True,
                "documentFormattingProvider": True,
            },
            "serverInfo": {"name": "fool-lsp", "version": "0.1.0"},
        }

    def _did_open(self, params: Mapping[str, Any]) -> List[Dict[str, Any]]:
        item = params.get("textDocument") or {}
        uri = item.get("uri")
        text = item.get("text", "")
        if not isinstance(uri, str) or not isinstance(text, str):
            return []
        version = self._valid_version(item.get("version"))
        doc = Document(
            uri=uri, version=version, text=text, buffer=text, buffer_version=version
        )
        self.documents[uri] = doc
        doc.analysis = self._analyze(uri, text)
        if doc.analysis is None:
            return [self._empty_publish(uri, version)]
        return [self._publish(doc)]

    def _did_change(self, params: Mapping[str, Any]) -> List[Dict[str, Any]]:
        item = params.get("textDocument") or {}
        uri = item.get("uri")
        if not isinstance(uri, str):
            return []
        doc = self.documents.get(uri)
        if doc is None:
            return []
        new_version = self._valid_version(item.get("version"))
        if new_version is None:
            print(f"fool-lsp: didChange without an integer version for {uri}", file=sys.stderr)
            return []
        # Only a strictly newer version may change the document.  Older and
        # duplicate versions are ignored without applying or publishing them.
        latest_version = doc.buffer_version if doc.buffer_version is not None else doc.version
        if latest_version is not None and new_version <= latest_version:
            return []
        changes = params.get("contentChanges")
        if not isinstance(changes, list):
            return []
        try:
            # Apply to the client-synchronised buffer, not to the last analysed
            # snapshot: after a failed analysis the two intentionally differ.
            new_text = apply_content_changes(doc.buffer, changes)
        except (KeyError, TypeError, ValueError, AttributeError, IndexError) as exc:
            print(f"fool-lsp: invalid contentChanges for {uri}: {exc}", file=sys.stderr)
            return []
        # The edit itself is valid, so the client's text advances even if
        # analysis fails below.  The published snapshot is not touched yet.
        doc.buffer = new_text
        doc.buffer_version = new_version
        analysis = self._analyze(uri, new_text)
        if analysis is None:
            # Withdraw diagnostics of the previous version instead of showing
            # them over the new text; hover and formatting also refuse to use
            # the stale snapshot until a later edit analyses successfully.
            return [self._empty_publish(uri, new_version)]
        # Publish the new snapshot atomically: text, version and analysis
        # describe the same document state before anything is emitted.
        doc.text = new_text
        doc.version = new_version
        doc.analysis = analysis
        return [self._publish(doc)]

    def _did_close(self, params: Mapping[str, Any]) -> List[Dict[str, Any]]:
        item = params.get("textDocument") or {}
        uri = item.get("uri")
        if not isinstance(uri, str):
            return []
        doc = self.documents.pop(uri, None)
        version: Optional[int] = None
        if doc is not None:
            version = doc.buffer_version if doc.buffer_version is not None else doc.version
        return [self._empty_publish(uri, version)]

    def _hover(self, params: Mapping[str, Any]) -> Any:
        item = params.get("textDocument") or {}
        uri = item.get("uri")
        position = params.get("position") or {}
        if not isinstance(uri, str) or uri not in self.documents:
            return None
        doc = self.documents[uri]
        if not self._is_current(doc):
            return None
        try:
            line = int(position["line"])
            character = int(position["character"])
        except (KeyError, TypeError, ValueError):
            return None
        index = position_to_index(doc.text, line, character)
        byte_offset = _index_to_utf8_byte(doc.text, index)
        for start, end, type_name in doc.analysis.get("token_types", []):
            if start <= byte_offset < end:
                return {
                    "contents": {"kind": "markdown", "value": type_name},
                    "range": utf8_range_to_lsp_range(doc.text, start, end),
                }
        return None

    def _formatting(self, params: Mapping[str, Any]) -> Any:
        item = params.get("textDocument") or {}
        uri = item.get("uri")
        if not isinstance(uri, str) or uri not in self.documents:
            return None
        doc = self.documents[uri]
        if not self._is_current(doc):
            # Never format the stale snapshot over the client's newer text.
            return []
        try:
            formatted = format_source(doc.text, self.rules)
        except Exception:
            print(f"fool-lsp: formatting failed for {uri}", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            return []
        if formatted == doc.text:
            return []
        return [{"range": full_document_range(doc.text), "newText": formatted}]


# -- stdio transport ---------------------------------------------------

class ProtocolError(Exception):
    pass


def read_message(stream: BinaryIO) -> Optional[Any]:
    """Read one Content-Length framed JSON message; None on clean EOF."""

    headers: Dict[str, str] = {}
    while True:
        line = stream.readline()
        if not line:
            if not headers:
                return None
            raise EOFError("unexpected EOF in message headers")
        if line in (b"\r\n", b"\n"):
            break
        try:
            text = line.decode("ascii").strip()
        except UnicodeDecodeError as exc:
            raise ProtocolError("header is not ASCII") from exc
        if ":" not in text:
            raise ProtocolError(f"malformed header line: {text!r}")
        name, value = text.split(":", 1)
        headers[name.strip().lower()] = value.strip()
    length_text = headers.get("content-length")
    if length_text is None:
        raise ProtocolError("missing Content-Length")
    try:
        length = int(length_text)
    except ValueError as exc:
        raise ProtocolError("invalid Content-Length") from exc
    if length < 0:
        raise ProtocolError("negative Content-Length")
    body = b""
    while len(body) < length:
        chunk = stream.read(length - len(body))
        if not chunk:
            raise EOFError("unexpected EOF in message body")
        body += chunk
    return json.loads(body.decode("utf-8"))


def write_message(stream: BinaryIO, message: Mapping[str, Any]) -> None:
    body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
    stream.write(header + body)
    stream.flush()


def serve(server: FoolLspServer, stdin: BinaryIO, stdout: BinaryIO) -> int:
    while not server.exit_requested:
        try:
            message = read_message(stdin)
        except json.JSONDecodeError as exc:
            write_message(stdout, {"jsonrpc": JSONRPC_VERSION, "id": None, "error": {"code": PARSE_ERROR, "message": f"parse error: {exc}"}})
            continue
        except ProtocolError as exc:
            write_message(stdout, {"jsonrpc": JSONRPC_VERSION, "id": None, "error": {"code": PARSE_ERROR, "message": str(exc)}})
            break
        except EOFError:
            break
        if message is None:
            break
        for outgoing in server.process(message):
            write_message(stdout, outgoing)
    if server.exit_requested:
        return server.exit_code
    return 0 if server.shutdown_requested else 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tooling.lsp", description="fool language server over stdio")
    parser.add_argument("--rules", metavar="PATH", help="explicit rule fixture (tests only; default: seed.api.load_rules())")
    args = parser.parse_args(argv)
    try:
        rules = load_rules_file(args.rules) if args.rules is not None else load_default_rules()
    except RulesUnavailable as exc:
        print(f"fool-lsp: environment unavailable: {exc}", file=sys.stderr)
        return 77
    except (OSError, ValueError) as exc:
        print(f"fool-lsp: cannot load rules: {exc}", file=sys.stderr)
        return 1
    server = FoolLspServer(rules)
    return serve(server, sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
