"""Lossless UTF-8 lexer for the fool v1 surface syntax.

Token kinds are fixed by CONTRACT.md 1.0:

    1 word (keywords and identifiers), 2 number, 3 symbol, 4 invalid.

Whitespace and comments never appear in ``tokens``; they are kept in order in
``trivia`` so that the formatter can retain every comment.  All positions are
UTF-8 byte offsets into the original source, half-open ``[start, end)``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional

from .rules import Rules

TOKEN_WORD = 1
TOKEN_NUMBER = 2
TOKEN_SYMBOL = 3
TOKEN_INVALID = 4

TRIVIA_WHITESPACE = "whitespace"
TRIVIA_LINE_COMMENT = "line_comment"
TRIVIA_BLOCK_COMMENT = "block_comment"
TRIVIA_UNTERMINATED = "unterminated_comment"

KEYWORDS = frozenset({"fn", "return", "true", "false", "u32", "bool"})
TYPE_WORDS = frozenset({"u32", "bool"})
_STRUCTURAL = frozenset("(){}:,")
_IDENT_START = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_")
_IDENT_CONT = _IDENT_START | frozenset("0123456789")
_DIGITS = frozenset("0123456789")
_WHITESPACE = frozenset(" \t\r\n")


@dataclass
class Token:
    kind: int
    start: int  # UTF-8 byte offset, inclusive
    end: int  # UTF-8 byte offset, exclusive
    text: str
    index: int  # position among significant tokens

    def as_list(self) -> List[int]:
        return [self.kind, self.start, self.end]


@dataclass
class Trivia:
    kind: str
    start: int
    end: int
    text: str


@dataclass
class LexError:
    code: str
    severity: str
    start: int
    end: int
    args: List[str] = field(default_factory=list)


@dataclass
class LexResult:
    tokens: List[Token]
    trivia: List[Trivia]
    errors: List[LexError]
    byte_length: int
    # gap_comments[i] holds the comment trivia found after token i-1 and
    # before token i.  gap_comments[0] is before the first token and
    # gap_comments[len(tokens)] is after the last token.
    gap_comments: List[List[Trivia]] = field(default_factory=list)


def _byte_offsets(source: str) -> List[int]:
    offsets = [0] * (len(source) + 1)
    total = 0
    for i, ch in enumerate(source):
        total += len(ch.encode("utf-8"))
        offsets[i + 1] = total
    return offsets


def lex(source: str, rules: Rules) -> LexResult:
    """Split ``source`` into significant tokens and ordered trivia."""

    if not isinstance(source, str):
        raise TypeError("source must be str")
    n = len(source)
    offsets = _byte_offsets(source)
    tokens: List[Token] = []
    trivia: List[Trivia] = []
    errors: List[LexError] = []
    gap_comments: List[List[Trivia]] = [[]]

    def add_trivia(kind: str, start_char: int, end_char: int) -> None:
        item = Trivia(kind, offsets[start_char], offsets[end_char], source[start_char:end_char])
        trivia.append(item)
        if kind != TRIVIA_WHITESPACE:
            gap_comments[len(tokens)].append(item)

    def add_token(kind: int, start_char: int, end_char: int) -> None:
        tokens.append(
            Token(kind, offsets[start_char], offsets[end_char], source[start_char:end_char], len(tokens))
        )
        gap_comments.append([])

    i = 0
    while i < n:
        ch = source[i]
        if ch in _WHITESPACE:
            j = i + 1
            while j < n and source[j] in _WHITESPACE:
                j += 1
            add_trivia(TRIVIA_WHITESPACE, i, j)
            i = j
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            j = i + 2
            while j < n and source[j] not in "\r\n":
                j += 1
            add_trivia(TRIVIA_LINE_COMMENT, i, j)
            i = j
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            close = source.find("*/", i + 2)
            if close == -1:
                add_trivia(TRIVIA_UNTERMINATED, i, n)
                errors.append(LexError("E0001", "error", offsets[i], offsets[n]))
                i = n
            else:
                j = close + 2
                add_trivia(TRIVIA_BLOCK_COMMENT, i, j)
                i = j
            continue
        if ch in _IDENT_START:
            j = i + 1
            while j < n and source[j] in _IDENT_CONT:
                j += 1
            add_token(TOKEN_WORD, i, j)
            i = j
            continue
        if ch in _DIGITS:
            j = i + 1
            while j < n and source[j] in _DIGITS:
                j += 1
            add_token(TOKEN_NUMBER, i, j)
            i = j
            continue
        if ch == "-" and i + 1 < n and source[i + 1] == ">":
            add_token(TOKEN_SYMBOL, i, i + 2)
            i += 2
            continue
        if ch in _STRUCTURAL:
            add_token(TOKEN_SYMBOL, i, i + 1)
            i += 1
            continue
        if ch.isascii() and rules.op_for_char(ch) is not None:
            add_token(TOKEN_SYMBOL, i, i + 1)
            i += 1
            continue
        # One Unicode code point that the grammar does not accept outside a
        # comment.  It is reported as an invalid token spanning its UTF-8 bytes.
        add_token(TOKEN_INVALID, i, i + 1)
        i += 1

    return LexResult(tokens, trivia, errors, offsets[n], gap_comments)


__all__ = [
    "Token",
    "Trivia",
    "LexError",
    "LexResult",
    "lex",
    "TOKEN_WORD",
    "TOKEN_NUMBER",
    "TOKEN_SYMBOL",
    "TOKEN_INVALID",
    "TRIVIA_WHITESPACE",
    "TRIVIA_LINE_COMMENT",
    "TRIVIA_BLOCK_COMMENT",
    "TRIVIA_UNTERMINATED",
    "KEYWORDS",
    "TYPE_WORDS",
]
