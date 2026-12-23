"""Independent QA oracle for the v1 arithmetic subset and section 13 placement.

This module deliberately imports nothing from the implementation under test.
It was written from fool/CONTRACT.md 1.0 and the original draft 06 before any
implementation file was read.  It is an oracle for supplementary property
checks only; the hand-frozen tables in expected_v1.json, expected_edges.json
and placement_cases.json are the primary expectations and are never produced
by this file.
"""

from __future__ import annotations

U32_MOD = 1 << 32
U32_MAX = U32_MOD - 1

# Meaning IDs and type IDs fixed by CONTRACT.md 1.0.
ADD = 1
MUL = 2
U32 = 1

# Frozen operator rules for the v1 experiment: ASCII -> (precedence, right_assoc, meaning)
V1_OPS = {
    ord("+"): (10, False, ADD),
    ord("*"): (20, False, MUL),
}


def u32(value: int) -> int:
    return value & U32_MAX


def eval_expr(expr, x: int) -> int:
    """Evaluate one frozen-format IR expression with u32 wraparound."""
    tag = expr[0]
    if tag == "lit":
        if expr[1] != U32:
            raise ValueError("reference evaluator only handles u32 literals")
        value = expr[2]
        if not isinstance(value, int) or not 0 <= value <= U32_MAX:
            raise ValueError("literal outside u32: %r" % (value,))
        return value
    if tag == "arg":
        if expr[1] != U32 or expr[2] != 0:
            raise ValueError("reference evaluator only handles the first u32 argument")
        return u32(x)
    if tag in (ADD, MUL):
        if expr[1] != U32:
            raise ValueError("reference evaluator only handles u32 operations")
        left = eval_expr(expr[2], x)
        right = eval_expr(expr[3], x)
        if tag == ADD:
            return u32(left + right)
        return u32(left * right)
    raise ValueError("unknown expression node: %r" % (tag,))


def eval_func(func: dict, x: int) -> int:
    if func.get("param") is None or "body" not in func:
        raise ValueError("not a single-function IR value")
    return eval_expr(func["body"], x)


def eval_funcs(funcs, xs):
    if len(funcs) != 1:
        raise ValueError("expected exactly one function")
    return [eval_func(funcs[0], x) for x in xs]


# ---------------------------------------------------------------------------
# Independent tokenizer + Pratt parser for the restricted v1 grammar used by
# supplementary generalized inputs (ASCII, no comments).
# ---------------------------------------------------------------------------

class ReferenceSyntaxError(ValueError):
    pass


def _tokenize(source: str):
    tokens = []
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        if ch in " \t\r\n":
            i += 1
            continue
        if ch.isalpha() or ch == "_":
            j = i + 1
            while j < n and (source[j].isalnum() or source[j] == "_"):
                j += 1
            tokens.append(("ident", source[i:j], i, j))
            i = j
            continue
        if ch.isdigit():
            j = i + 1
            while j < n and source[j].isdigit():
                j += 1
            tokens.append(("number", source[i:j], i, j))
            i = j
            continue
        if source.startswith("->", i):
            tokens.append(("symbol", "->", i, i + 2))
            i += 2
            continue
        if ch in "(){}:,+-*":
            tokens.append(("symbol", ch, i, i + 1))
            i += 1
            continue
        raise ReferenceSyntaxError("unexpected character %r at %d" % (ch, i))
    tokens.append(("eof", "", n, n))
    return tokens


class _Parser:
    def __init__(self, source: str):
        self.tokens = _tokenize(source)
        self.pos = 0
        self.param = None

    def peek(self, value=None, kind=None):
        tok = self.tokens[self.pos]
        if value is not None and tok[1] != value:
            raise ReferenceSyntaxError("expected %r at %d, got %r" % (value, tok[2], tok[1]))
        if kind is not None and tok[0] != kind:
            raise ReferenceSyntaxError("expected %s at %d, got %r" % (kind, tok[2], tok[1]))
        return tok

    def take(self, value=None, kind=None):
        tok = self.peek(value, kind)
        self.pos += 1
        return tok

    def program(self):
        funcs = []
        while self.tokens[self.pos][0] != "eof":
            funcs.append(self.function())
        return funcs

    def function(self):
        self.take("fn")
        name = self.take(kind="ident")[1]
        self.take("(")
        param = self.take(kind="ident")[1]
        self.param = param
        self.take(":")
        self.take("u32")
        self.take(")")
        self.take("->")
        self.take("u32")
        self.take("{")
        self.take("return")
        body = self.expr(0)
        self.take("}")
        return {"name": name, "param": param, "body": body}

    def expr(self, min_prec):
        left = self.primary()
        while True:
            tok = self.tokens[self.pos]
            if tok[0] != "symbol" or len(tok[1]) != 1 or ord(tok[1]) not in V1_OPS:
                break
            prec, right_assoc, meaning = V1_OPS[ord(tok[1])]
            if prec < min_prec:
                break
            self.pos += 1
            next_min = prec if right_assoc else prec + 1
            right = self.expr(next_min)
            left = [meaning, U32, left, right]
        return left

    def primary(self):
        tok = self.tokens[self.pos]
        if tok[0] == "number":
            self.pos += 1
            value = int(tok[1])
            if value > U32_MAX:
                raise ReferenceSyntaxError("number outside u32: %s" % tok[1])
            return ["lit", U32, value]
        if tok[0] == "ident":
            self.pos += 1
            if tok[1] != self.param:
                raise ReferenceSyntaxError("unknown identifier %r (parameter is %r)" % (tok[1], self.param))
            return ["arg", U32, 0]
        if tok[1] == "(":
            self.pos += 1
            inner = self.expr(0)
            self.take(")")
            return inner
        raise ReferenceSyntaxError("unexpected token %r at %d" % (tok[1], tok[2]))


def parse_v1(source: str):
    """Return the frozen-format function list for the restricted v1 subset."""
    return _Parser(source).program()


# ---------------------------------------------------------------------------
# Section 13 independent oracle
# ---------------------------------------------------------------------------

def layout_oracle(counts):
    offsets = []
    total = 0
    for count in counts:
        if not isinstance(count, int) or isinstance(count, bool) or count < 0 or count > U32_MAX:
            raise ValueError("count is not a u32: %r" % (count,))
        offsets.append(total)
        total += count
        if total > U32_MAX:
            raise OverflowError("total exceeds u32")
    return offsets, total


def owners_oracle(counts):
    offsets, total = layout_oracle(counts)
    if total > U32_MAX:
        raise OverflowError("total exceeds u32")
    owners = []
    for index, count in enumerate(counts):
        for local in range(count):
            owners.append((index, local))
    return owners
