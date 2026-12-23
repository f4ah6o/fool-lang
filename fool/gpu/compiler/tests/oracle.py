"""Independent CPU oracle used only by the GPU compiler's differential tests.

It deliberately shares no code with ``gpu.compiler``.  It implements the
documented ASCII subset directly from the rule rows, using a precedence
climbing parser (the GPU uses shunting-yard), so it is an independent check of
token ranges, depths, parent links and normalized IR for valid documents.
"""

from __future__ import annotations

from dataclasses import dataclass, field

STRUCT_SYMBOLS = set(b"(){}:,")
WHITESPACE = set(b" \t\n\r")
RESERVED = {"fn", "u32", "bool", "return", "true", "false"}


def _is_alpha(c: int) -> bool:
    return 65 <= c <= 90 or 97 <= c <= 122


def _is_digit(c: int) -> bool:
    return 48 <= c <= 57


def _is_word_char(c: int) -> bool:
    return _is_alpha(c) or _is_digit(c) or c == 95


def tokenize(source: str, rules: dict) -> list[list[int]]:
    data = source.encode("utf-8")
    ops = {int(row[0]) for row in rules["ops"]}
    tokens: list[list[int]] = []
    i = 0
    n = len(data)
    while i < n:
        c = data[i]
        if c in WHITESPACE:
            i += 1
        elif _is_alpha(c) or c == 95:
            j = i + 1
            while j < n and _is_word_char(data[j]):
                j += 1
            tokens.append([1, i, j])
            i = j
        elif _is_digit(c):
            j = i + 1
            while j < n and _is_digit(data[j]):
                j += 1
            tokens.append([2, i, j])
            i = j
        elif c == 45 and i + 1 < n and data[i + 1] == 62:
            tokens.append([3, i, i + 2])
            i += 2
        elif c in STRUCT_SYMBOLS or c in ops:
            tokens.append([3, i, i + 1])
            i += 1
        else:
            tokens.append([4, i, i + 1])
            i += 1
    return tokens


@dataclass
class Node:
    kind: str  # "lit", "arg", "bin"
    anchor: int
    sem: int = 0
    ty: int = 1
    val: int = 0
    left: "Node | None" = None
    right: "Node | None" = None
    parent: "Node | None" = None
    children: list = field(default_factory=list)


def _ir(node: Node):
    if node.kind == "lit":
        return ["lit", node.ty, node.val]
    if node.kind == "arg":
        return ["arg", node.ty, node.val]
    return [node.sem, node.ty, _ir(node.left), _ir(node.right)]


def _walk(node: Node, parent=None):
    yield node, parent
    if node.kind == "bin":
        yield from _walk(node.left, node)
        yield from _walk(node.right, node)


class _Parser:
    def __init__(self, source: str, rules: dict):
        self.raw = source.encode("utf-8")
        self.tokens = tokenize(source, rules)
        self.ops = {int(r[0]): (int(r[1]), int(r[2]), int(r[3])) for r in rules["ops"]}
        self.types = {int(r[0]): (int(r[1]), int(r[2]), int(r[3])) for r in rules["types"]}
        self.i = 0

    def text(self, idx: int) -> str:
        t = self.tokens[idx]
        return self.raw[t[1]:t[2]].decode("utf-8")

    def peek(self):
        if self.i >= len(self.tokens):
            return None
        return self.tokens[self.i]

    def take(self, kind=None, text=None):
        tok = self.peek()
        if tok is None:
            raise ValueError("unexpected end of input")
        if kind is not None and tok[0] != kind:
            raise ValueError(f"expected kind {kind} at token {self.i}, got {tok}")
        if text is not None and self.text(self.i) != text:
            raise ValueError(f"expected {text!r} at token {self.i}, got {self.text(self.i)!r}")
        self.i += 1
        return tok

    def parse_document(self):
        funcs = []
        while self.peek() is not None:
            funcs.append(self.parse_function())
        return funcs

    def parse_function(self):
        self.take(1, "fn")
        name_tok = self.take(1)
        name = self.text(self.i - 1)
        self.take(3, "(")
        param_tok = self.take(1)
        param = self.text(self.i - 1)
        self.take(3, ":")
        self.take(1, "u32")
        self.take(3, ")")
        self.take(3, "->")
        self.take(1, "u32")
        self.take(3, "{")
        self.take(1, "return")
        body = self.parse_expr(0)
        self.take(3, "}")
        return {
            "name": name, "param": param, "body": body,
            "name_range": [name_tok[1], name_tok[2]],
            "param_range": [param_tok[1], param_tok[2]],
        }

    def parse_expr(self, min_prec: int) -> Node:
        left = self.parse_primary()
        while True:
            tok = self.peek()
            if tok is None or tok[0] != 3 or tok[2] - tok[1] != 1:
                break
            c = self.raw[tok[1]]
            if c not in self.ops:
                break
            prec, direction, sem = self.ops[c]
            if prec < min_prec:
                break
            self.i += 1
            next_min = prec + 1 if direction == 0 else prec
            right = self.parse_expr(next_min)
            if sem not in self.types:
                raise ValueError(f"semantic id {sem} has no type row")
            _, _, result_ty = self.types[sem]
            node = Node("bin", tok[1], sem=sem, ty=result_ty, left=left, right=right)
            left.parent = node
            right.parent = node
            left = node
        return left

    def parse_primary(self) -> Node:
        tok = self.peek()
        if tok is None:
            raise ValueError("expected expression, got end of input")
        if tok[0] == 2:
            self.i += 1
            val = int(self.text(self.i - 1))
            if val > 0xFFFFFFFF:
                raise ValueError("literal out of u32 range")
            return Node("lit", tok[1], ty=1, val=val)
        if tok[0] == 1:
            word = self.text(self.i)
            if word in ("true", "false"):
                raise ValueError("bool literal in u32 expression")
            if word in RESERVED:
                raise ValueError(f"reserved word {word!r} in expression")
            self.i += 1
            if word != self.param:
                raise ValueError(f"undefined name {word!r}")
            return Node("arg", tok[1], ty=1, val=0)
        if tok[0] == 3 and tok[2] - tok[1] == 1 and self.raw[tok[1]] == 40:
            self.i += 1
            node = self.parse_expr(0)
            self.take(3, ")")
            return node
        raise ValueError(f"unexpected token {tok}")


def analyze_valid(source: str, rules: dict) -> dict:
    """Return the expected contract result for a syntactically valid document."""
    p = _Parser(source, rules)
    p.param = None
    funcs = []
    # parse functions one by one, exposing the current parameter to expressions
    while p.peek() is not None:
        # inline parse_function so that param is visible while parsing body
        p.take(1, "fn")
        name_tok = p.take(1)
        name = p.text(p.i - 1)
        p.take(3, "(")
        param_tok = p.take(1)
        param = p.text(p.i - 1)
        p.param = param
        p.take(3, ":")
        p.take(1, "u32")
        p.take(3, ")")
        p.take(3, "->")
        p.take(1, "u32")
        p.take(3, "{")
        p.take(1, "return")
        body = p.parse_expr(0)
        p.take(3, "}")
        funcs.append({
            "name": name, "param": param, "body": body,
            "name_range": [name_tok[1], name_tok[2]],
            "param_range": [param_tok[1], param_tok[2]],
        })
    tokens = p.tokens
    depth = []
    d = 0
    for t in tokens:
        depth.append(d)
        if t[0] == 3 and t[2] - t[1] == 1:
            c = p.raw[t[1]]
            if c == 40:
                d += 1
            elif c == 41:
                d -= 1
    parents = []
    for f in funcs:
        for node, parent in _walk(f["body"]):
            parents.append((node.anchor, None if parent is None else parent.anchor))
    ir = [{"name": f["name"], "param": f["param"], "body": _ir(f["body"])} for f in funcs]
    return {
        "tokens": tokens,
        "ir": ir,
        "diagnostics": [],
        "depth": depth,
        "parents": parents,
    }
