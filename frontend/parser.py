"""Iterative Pratt parser for fool v1.

The parser builds a lossless tree: parentheses are explicit ``paren`` nodes and
a missing operand or delimiter is a zero-length ``missing`` node recorded both
in the tree and in the flat ``missing`` list.  Operator precedence and
associativity come exclusively from :class:`frontend.rules.Rules`.
Expression depth is measured while nodes are built and checked against
``frontend.limits.MAX_EXPR_DEPTH``; an over-limit body gets ``E0006``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .lexer import (
    KEYWORDS,
    TOKEN_INVALID,
    TOKEN_NUMBER,
    TOKEN_SYMBOL,
    TOKEN_WORD,
    Token,
    TYPE_WORDS,
)
from .limits import MAX_EXPR_DEPTH
from .rules import TYPE_BY_NAME, Rules

# u32 values end at 2**32 - 1.  A literal above that range is represented by
# this sentinel so the type checker can report E0004 for the whole token
# without the parser ever constructing a larger integer.
U32_MAX = 0xFFFFFFFF
_OUT_OF_RANGE_LITERAL = U32_MAX + 1


def _parse_int_literal(text: str) -> int:
    """Convert a decimal literal with bounded work and no unbounded integer.

    Leading zeros carry no value, so ``0...0`` is the literal 0 regardless of
    its length.  The accumulator stops growing as soon as the value is known
    to exceed u32, which keeps Python's int-string conversion limit out of
    the frontend entirely.
    """
    value = 0
    for ch in text:
        value = value * 10 + (ord(ch) - ord("0"))
        if value > U32_MAX:
            return _OUT_OF_RANGE_LITERAL
    return value


def make_diag(code: str, severity: str, start: int, end: int, args: Optional[List[str]] = None) -> Dict[str, Any]:
    return {
        "code": code,
        "severity": severity,
        "start": start,
        "end": end,
        "args": list(args) if args else [],
    }


@dataclass
class Expr:
    kind: str  # lit | arg | binary | paren | missing
    start: int
    end: int
    start_tok: Optional[int] = None
    end_tok: Optional[int] = None
    type_id: int = 0
    valid: bool = False
    # literal
    literal_kind: Optional[str] = None  # "int" | "bool"
    value: Any = None
    token: Optional[int] = None
    # argument
    name: Optional[str] = None
    index: int = 0
    # binary
    meaning: int = 0
    op_tok: Optional[int] = None
    left: Optional["Expr"] = None
    right: Optional["Expr"] = None
    # paren
    open_tok: Optional[int] = None
    close_tok: Optional[int] = None
    inner: Optional["Expr"] = None
    # missing
    expected: str = ""
    # longest path from this node to a leaf, in expression nodes
    depth: int = 1


@dataclass
class Param:
    name: Optional[str]
    name_tok: Optional[int]
    name_start: int
    name_end: int
    type_id: int
    type_name: Optional[str]
    type_tok: Optional[int]
    type_start: int
    type_end: int
    colon_tok: Optional[int] = None


@dataclass
class Function:
    index: int
    fn_tok: int
    name: Optional[str]
    name_tok: Optional[int]
    name_start: int
    name_end: int
    lparen_tok: Optional[int]
    params: List[Param]
    comma_toks: List[int]
    rparen_tok: Optional[int]
    arrow_tok: Optional[int]
    ret_type_id: int
    ret_tok: Optional[int]
    lbrace_tok: Optional[int]
    return_tok: Optional[int]
    body: Optional[Expr]
    rbrace_tok: Optional[int]
    syntax_error: bool = False
    # filled by the analyzer
    has_duplicate_params: bool = False
    arity_error: bool = False
    ir_body: Any = None
    type_errors: int = 0


@dataclass
class ParseResult:
    functions: List[Function]
    diagnostics: List[Dict[str, Any]]
    missing: List[Dict[str, Any]] = field(default_factory=list)


_OPERAND_TERMINATORS = frozenset({")", "}", ","})


class Parser:
    def __init__(self, tokens: List[Token], rules: Rules, byte_length: int) -> None:
        self.tokens = tokens
        self.rules = rules
        self.byte_length = byte_length
        self.pos = 0
        self.diagnostics: List[Dict[str, Any]] = []
        self.missing: List[Dict[str, Any]] = []

    # -- token helpers -------------------------------------------------
    def peek(self, ahead: int = 0) -> Optional[Token]:
        index = self.pos + ahead
        if 0 <= index < len(self.tokens):
            return self.tokens[index]
        return None

    def advance(self) -> Optional[Token]:
        tok = self.peek()
        if tok is not None:
            self.pos += 1
        return tok

    def cur_offset(self) -> int:
        tok = self.peek()
        return tok.start if tok is not None else self.byte_length

    @staticmethod
    def is_word(tok: Optional[Token], text: Optional[str] = None) -> bool:
        return tok is not None and tok.kind == TOKEN_WORD and (text is None or tok.text == text)

    @staticmethod
    def is_ident(tok: Optional[Token]) -> bool:
        return tok is not None and tok.kind == TOKEN_WORD and tok.text not in KEYWORDS

    @staticmethod
    def is_symbol(tok: Optional[Token], text: Optional[str] = None) -> bool:
        return tok is not None and tok.kind == TOKEN_SYMBOL and (text is None or tok.text == text)

    # -- diagnostics ---------------------------------------------------
    def _error(self, start: int, end: int, args: Optional[List[str]] = None) -> None:
        self.diagnostics.append(make_diag("E0001", "error", start, end, args))

    def _missing_node(self, kind: str, offset: int) -> None:
        self.missing.append({"kind": kind, "start": offset, "end": offset, "expected": kind})

    def _missing_token(self, kind: str) -> None:
        """Record a missing delimiter at the next token / EOF without consuming."""

        offset = self.cur_offset()
        self._error(offset, offset)
        self._missing_node(kind, offset)

    def _missing_expr(self, offset: int) -> Expr:
        self._error(offset, offset)
        self._missing_node("expression", offset)
        return Expr(kind="missing", start=offset, end=offset, expected="expression")

    def _unexpected(self, tok: Token) -> Expr:
        """An actual token that cannot start an expression."""

        self._error(tok.start, tok.end)
        self._missing_node("expression", tok.start)
        return Expr(kind="missing", start=tok.start, end=tok.start, expected="expression")

    # -- grammar -------------------------------------------------------
    def parse_program(self) -> List[Function]:
        functions: List[Function] = []
        while self.peek() is not None:
            tok = self.peek()
            if self.is_word(tok, "fn"):
                functions.append(self.parse_function(len(functions)))
            else:
                self._error(tok.start, tok.end)
                self.advance()
        return functions

    def parse_function(self, index: int) -> Function:
        diag_mark = len(self.diagnostics)
        fn_tok = self.advance()
        assert fn_tok is not None

        tok = self.peek()
        if self.is_ident(tok):
            assert tok is not None
            self.advance()
            name: Optional[str] = tok.text
            name_tok: Optional[int] = tok.index
            name_start, name_end = tok.start, tok.end
        else:
            name = None
            name_tok = None
            name_start = name_end = self.cur_offset()
            self._error(name_start, name_start)
            self._missing_node("function name", name_start)

        lparen = self._expect_symbol("(")
        params, comma_toks = self.parse_params()
        rparen = self._expect_symbol(")")
        arrow = self._expect_symbol("->")

        ret_type_id = 0
        ret_tok: Optional[int] = None
        tok = self.peek()
        if self.is_word(tok) and tok is not None and tok.text in TYPE_WORDS:
            self.advance()
            ret_type_id = TYPE_BY_NAME[tok.text]
            ret_tok = tok.index
        else:
            offset = self.cur_offset()
            self._error(offset, offset)
            self._missing_node("return type", offset)
            if tok is not None and tok.kind in (TOKEN_WORD, TOKEN_NUMBER) and tok.text not in ("return", "fn"):
                self._error(tok.start, tok.end)
                self.advance()

        lbrace = self._expect_symbol("{")

        tok = self.peek()
        return_tok: Optional[int] = None
        if self.is_word(tok, "return"):
            assert tok is not None
            self.advance()
            return_tok = tok.index
        else:
            offset = self.cur_offset()
            self._error(offset, offset)
            self._missing_node("return", offset)

        body = self.parse_expr(0)
        if body.depth > MAX_EXPR_DEPTH:
            self.diagnostics.append(
                make_diag("E0006", "error", body.start, body.end, [str(MAX_EXPR_DEPTH)])
            )

        tok = self.peek()
        rbrace: Optional[int] = None
        if self.is_symbol(tok, "}"):
            assert tok is not None
            self.advance()
            rbrace = tok.index
        else:
            offset = self.cur_offset()
            self._error(offset, offset)
            self._missing_node("}", offset)
            # Recover to the closing brace or to the next top-level function.
            while True:
                tok = self.peek()
                if tok is None or self.is_symbol(tok, "}") or self.is_word(tok, "fn"):
                    break
                self.advance()
            if self.is_symbol(self.peek(), "}"):
                rbrace = self.advance().index  # type: ignore[union-attr]

        function = Function(
            index=index,
            fn_tok=fn_tok.index,
            name=name,
            name_tok=name_tok,
            name_start=name_start,
            name_end=name_end,
            lparen_tok=lparen.index if lparen else None,
            params=params,
            comma_toks=comma_toks,
            rparen_tok=rparen.index if rparen else None,
            arrow_tok=arrow.index if arrow else None,
            ret_type_id=ret_type_id,
            ret_tok=ret_tok,
            lbrace_tok=lbrace.index if lbrace else None,
            return_tok=return_tok,
            body=body,
            rbrace_tok=rbrace,
        )
        function.syntax_error = len(self.diagnostics) > diag_mark
        return function

    def _expect_symbol(self, text: str) -> Optional[Token]:
        tok = self.peek()
        if self.is_symbol(tok, text):
            return self.advance()
        self._missing_token(text)
        return None

    def parse_params(self) -> Tuple[List[Param], List[int]]:
        params: List[Param] = []
        comma_toks: List[int] = []
        tok = self.peek()
        if tok is None or self.is_symbol(tok, ")"):
            return params, comma_toks
        while True:
            params.append(self.parse_param())
            tok = self.peek()
            if self.is_symbol(tok, ","):
                comma_toks.append(self.advance().index)  # type: ignore[union-attr]
                tok = self.peek()
                if tok is None or self.is_symbol(tok, ")"):
                    offset = self.cur_offset()
                    self._error(offset, offset)
                    self._missing_node("parameter", offset)
                    break
                continue
            break
        return params, comma_toks

    def parse_param(self) -> Param:
        tok = self.peek()
        if self.is_ident(tok):
            assert tok is not None
            self.advance()
            name: Optional[str] = tok.text
            name_tok: Optional[int] = tok.index
            name_start, name_end = tok.start, tok.end
        else:
            name = None
            name_tok = None
            name_start = name_end = self.cur_offset()
            self._error(name_start, name_start)
            self._missing_node("parameter name", name_start)

        colon = self._expect_symbol(":")

        type_id = 0
        type_name: Optional[str] = None
        type_tok: Optional[int] = None
        type_start = type_end = self.cur_offset()
        tok = self.peek()
        if self.is_word(tok) and tok is not None and tok.text in TYPE_WORDS:
            self.advance()
            type_id = TYPE_BY_NAME[tok.text]
            type_name = tok.text
            type_tok = tok.index
            type_start, type_end = tok.start, tok.end
        else:
            offset = self.cur_offset()
            self._error(offset, offset)
            self._missing_node("parameter type", offset)
            if tok is not None and tok.kind in (TOKEN_WORD, TOKEN_NUMBER) and tok.text not in ("return", "fn"):
                self._error(tok.start, tok.end)
                self.advance()

        return Param(
            name, name_tok, name_start, name_end, type_id, type_name, type_tok,
            type_start, type_end, colon.index if colon is not None else None,
        )

    def parse_expr(self, min_prec: int) -> Expr:
        # Iterative Pratt parser.  Explicit frames replace Python recursion so
        # that deeply nested parentheses and right-associative operator chains
        # cannot raise RecursionError.
        #   ("op", left, op_tok, op_rule, saved_min) waits for a right operand
        #   ("paren", open_tok, saved_min) waits for the inner expression and
        #   its closing parenthesis.
        frames: List[Tuple[Any, ...]] = []
        cur_min = min_prec
        left: Optional[Expr] = None
        need_operand = True
        while True:
            if need_operand:
                tok = self.peek()
                if tok is not None and tok.kind == TOKEN_SYMBOL and tok.text == "(":
                    self.advance()
                    frames.append(("paren", tok, cur_min))
                    cur_min = 0
                    continue
                left = self._parse_atom()
                need_operand = False
                continue

            assert left is not None
            tok = self.peek()
            if tok is not None and tok.kind == TOKEN_SYMBOL and len(tok.text) == 1:
                op = self.rules.op_for_char(tok.text)
                if op is not None and op.precedence >= cur_min:
                    self.advance()
                    next_min = op.precedence if op.direction == 1 else op.precedence + 1
                    frames.append(("op", left, tok, op, cur_min))
                    cur_min = next_min
                    left = None
                    need_operand = True
                    continue

            if not frames:
                return left
            frame = frames.pop()
            if frame[0] == "paren":
                _, open_tok, saved_min = frame
                close = self.peek()
                if self.is_symbol(close, ")"):
                    assert close is not None
                    self.advance()
                    left = Expr(
                        kind="paren", start=open_tok.start, end=close.end,
                        start_tok=open_tok.index, end_tok=close.index,
                        open_tok=open_tok.index, close_tok=close.index, inner=left,
                        depth=left.depth + 1,
                    )
                else:
                    offset = self.cur_offset()
                    self._error(offset, offset)
                    self._missing_node(")", offset)
                    left = Expr(
                        kind="paren", start=open_tok.start, end=left.end,
                        start_tok=open_tok.index, end_tok=left.end_tok,
                        open_tok=open_tok.index, close_tok=None, inner=left,
                        depth=left.depth + 1,
                    )
                cur_min = saved_min
                continue

            _, saved_left, op_tok, op, saved_min = frame
            left = Expr(
                kind="binary",
                start=saved_left.start,
                end=left.end,
                start_tok=saved_left.start_tok if saved_left.start_tok is not None else left.start_tok,
                end_tok=left.end_tok if left.end_tok is not None else saved_left.end_tok,
                meaning=op.meaning,
                op_tok=op_tok.index,
                left=saved_left,
                right=left,
                depth=max(saved_left.depth, left.depth) + 1,
            )
            cur_min = saved_min

    def _parse_atom(self) -> Expr:
        tok = self.peek()
        if tok is None:
            return self._missing_expr(self.byte_length)

        if tok.kind == TOKEN_NUMBER:
            self.advance()
            return Expr(
                kind="lit",
                start=tok.start,
                end=tok.end,
                start_tok=tok.index,
                end_tok=tok.index,
                literal_kind="int",
                value=_parse_int_literal(tok.text),
                token=tok.index,
            )

        if tok.kind == TOKEN_WORD:
            if tok.text == "true":
                self.advance()
                return Expr(
                    kind="lit", start=tok.start, end=tok.end,
                    start_tok=tok.index, end_tok=tok.index,
                    literal_kind="bool", value=True, token=tok.index,
                )
            if tok.text == "false":
                self.advance()
                return Expr(
                    kind="lit", start=tok.start, end=tok.end,
                    start_tok=tok.index, end_tok=tok.index,
                    literal_kind="bool", value=False, token=tok.index,
                )
            if tok.text not in KEYWORDS:
                self.advance()
                return Expr(
                    kind="arg", start=tok.start, end=tok.end,
                    start_tok=tok.index, end_tok=tok.index,
                    name=tok.text, token=tok.index,
                )
            # A keyword in operand position is an actual unexpected token.
            self.advance()
            return self._unexpected(tok)

        if tok.kind == TOKEN_SYMBOL and tok.text in _OPERAND_TERMINATORS:
            # Missing operand before a closing delimiter: zero-width at its start.
            return self._missing_expr(tok.start)

        # Any other symbol or an invalid character is an actual unexpected token.
        self.advance()
        return self._unexpected(tok)


def parse(tokens: List[Token], rules: Rules, byte_length: int) -> ParseResult:
    parser = Parser(tokens, rules, byte_length)
    functions = parser.parse_program()
    return ParseResult(functions, parser.diagnostics, parser.missing)


__all__ = ["Expr", "Param", "Function", "ParseResult", "Parser", "parse", "make_diag"]
