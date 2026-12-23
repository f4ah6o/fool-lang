"""Canonical formatter driven by the same AST and operator rules as analysis.

Layout rules
------------
* Two spaces before ``return``; one space around binary operators and ``->``;
  no spaces just inside parentheses; ``x: u32`` in parameter lists.
* Parentheses are decided from the Seed precedence and associativity: a pair
  is emitted exactly when the child would otherwise bind differently.  Thus
  ``(1 + x) * 2`` keeps its parentheses under the default table, while the
  same source under a table where ``+`` binds tighter than ``*`` becomes
  ``1 + x * 2``.  The normalized meaning is unchanged in both cases.
* Comments are emitted in their original order in the gap between the same
  surviving tokens.  Line comments force a newline; comments in structural
  gaps occupy their own line.  The output always ends in exactly one LF (an
  empty document stays empty).
* Any E0001 syntax error makes ``format_source`` return the original text
  unchanged.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Set, Tuple

from .analyzer import analyze
from .lexer import TOKEN_SYMBOL, Token, Trivia, lex
from .parser import Expr, Function, parse
from .rules import Rules, normalize_rules

_PUNCT_AFTER_NO_SPACE = frozenset({")", ",", ";"})


def _unwrap(expr: Optional[Expr]) -> Optional[Expr]:
    while expr is not None and expr.kind == "paren":
        expr = expr.inner
    return expr


class _Layout:
    def __init__(self, tokens: List[Token], rules: Rules) -> None:
        self.tokens = tokens
        self.rules = rules
        self.sep: Dict[int, str] = {}
        self.dropped: Set[int] = set()
        self.body_indent: Set[int] = set()

    def _op_rule(self, expr: Expr) -> Any:
        assert expr.kind == "binary" and expr.op_tok is not None
        tok = self.tokens[expr.op_tok]
        rule = self.rules.op_for_char(tok.text)
        assert rule is not None
        return rule

    def _needs_parens(self, inner: Optional[Expr], parent_ctx: Optional[Tuple[Expr, str]]) -> bool:
        if parent_ctx is None:
            return False
        root = _unwrap(inner)
        if root is None or root.kind != "binary":
            return False
        parent_expr, side = parent_ctx
        child_rule = self._op_rule(root)
        parent_rule = self._op_rule(parent_expr)
        if child_rule.precedence < parent_rule.precedence:
            return True
        if child_rule.precedence > parent_rule.precedence:
            return False
        # Equal precedence: the side and the parent's associativity decide.
        if side == "left":
            return parent_rule.direction == 1
        return parent_rule.direction == 0

    def assign_expr(
        self, expr: Optional[Expr], first_sep: str, parent_ctx: Optional[Tuple[Expr, str]]
    ) -> None:
        # Explicit stack instead of recursion, so deeply nested parentheses and
        # long left-deep chains are laid out without Python recursion frames.
        stack: List[Tuple[Expr, str, Optional[Tuple[Expr, str]]]] = [(expr, first_sep, parent_ctx)]
        while stack:
            expr, first_sep, parent_ctx = stack.pop()
            assert expr is not None
            if expr.kind in ("lit", "arg"):
                assert expr.token is not None
                self.sep[expr.token] = first_sep
                continue
            if expr.kind == "paren":
                assert expr.open_tok is not None and expr.close_tok is not None and expr.inner is not None
                if self._needs_parens(expr.inner, parent_ctx):
                    self.sep[expr.open_tok] = first_sep
                    stack.append((expr.inner, "", None))
                    self.sep[expr.close_tok] = ""
                else:
                    self.dropped.add(expr.open_tok)
                    self.dropped.add(expr.close_tok)
                    stack.append((expr.inner, first_sep, parent_ctx))
                continue
            if expr.kind == "binary":
                assert expr.left is not None and expr.right is not None and expr.op_tok is not None
                stack.append((expr.right, " ", (expr, "right")))
                self.sep[expr.op_tok] = " "
                stack.append((expr.left, first_sep, (expr, "left")))
                continue
            raise ValueError(f"cannot format {expr.kind!r} expression")

    def assign_function(self, func: Function, first: bool) -> None:
        assert (
            func.fn_tok is not None
            and func.name_tok is not None
            and func.lparen_tok is not None
            and func.rparen_tok is not None
            and func.arrow_tok is not None
            and func.ret_tok is not None
            and func.lbrace_tok is not None
            and func.return_tok is not None
            and func.rbrace_tok is not None
            and func.body is not None
        )
        self.sep[func.fn_tok] = "" if first else "\n"
        self.sep[func.name_tok] = " "
        self.sep[func.lparen_tok] = ""
        for index, param in enumerate(func.params):
            assert param.name_tok is not None and param.colon_tok is not None and param.type_tok is not None
            self.sep[param.name_tok] = "" if index == 0 else " "
            self.sep[param.colon_tok] = ""
            self.sep[param.type_tok] = " "
        for comma in func.comma_toks:
            self.sep[comma] = ""
        self.sep[func.rparen_tok] = ""
        self.sep[func.arrow_tok] = " "
        self.sep[func.ret_tok] = " "
        self.sep[func.lbrace_tok] = " "
        self.sep[func.return_tok] = "\n  "
        self.assign_expr(func.body, " ", None)
        self.sep[func.rbrace_tok] = "\n"
        for index in range(func.return_tok, func.rbrace_tok):
            self.body_indent.add(index)


def _render_gap(
    prev: Optional[Token],
    next_tok: Optional[Token],
    base_sep: str,
    comments: List[Trivia],
    cont_indent: str,
) -> str:
    if not comments:
        return base_sep

    structural = prev is None or base_sep.startswith("\n")
    if structural:
        line_indent = base_sep.rsplit("\n", 1)[1] if base_sep.startswith("\n") else ""
        out = ""
        if prev is not None:
            out += "\n" + line_indent
        for index, comment in enumerate(comments):
            if index > 0:
                out += "\n" + line_indent
            out += comment.text
        out += "\n" + line_indent
        return out

    # Inline gap: keep comments beside the surrounding tokens.  A line comment
    # ends the line and continuation is indented to the body level.
    out = ""
    prev_was_line = False
    for index, comment in enumerate(comments):
        if index == 0:
            if prev is not None and not (base_sep == "" and prev.text == "("):
                out += " "
        else:
            if prev_was_line:
                out += "\n" + cont_indent
            else:
                out += " "
        out += comment.text
        prev_was_line = comment.kind == "line_comment"
    if prev_was_line:
        out += "\n" + cont_indent
    elif next_tok is not None:
        if base_sep == " ":
            out += " "
        elif next_tok.text not in _PUNCT_AFTER_NO_SPACE:
            out += " "
    return out


def format_source(source: str, rules: Any) -> str:
    """Return the canonical formatting of ``source`` or the original on E0001."""

    if not isinstance(source, str):
        raise TypeError("source must be str")
    rules_obj = rules if isinstance(rules, Rules) else normalize_rules(rules)

    # Syntax errors are non-destructive: return the exact original text.
    analysis = analyze(source, rules_obj)
    if any(diag["code"] == "E0001" for diag in analysis["diagnostics"]):
        return source

    lexed = lex(source, rules_obj)
    parsed = parse(lexed.tokens, rules_obj, lexed.byte_length)
    tokens = lexed.tokens
    functions = parsed.functions
    if any(func.syntax_error for func in functions):
        return source

    layout = _Layout(tokens, rules_obj)
    for index, func in enumerate(functions):
        layout.assign_function(func, index == 0)

    kept = [tok.index for tok in tokens if tok.index not in layout.dropped]
    gap_comments = lexed.gap_comments
    out: List[str] = []
    prev_kept = -1

    def collect_comments(prev_index: int, next_index: int) -> List[Trivia]:
        comments: List[Trivia] = []
        for gap in range(prev_index + 1, next_index + 1):
            comments.extend(gap_comments[gap])
        return comments

    for index in kept:
        comments = collect_comments(prev_kept, index)
        prev_tok = tokens[prev_kept] if prev_kept >= 0 else None
        base = layout.sep.get(index, "")
        cont = "  " if index in layout.body_indent else ""
        out.append(_render_gap(prev_tok, tokens[index], base, comments, cont))
        out.append(tokens[index].text)
        prev_kept = index

    trailing = collect_comments(prev_kept, len(tokens))
    if prev_kept >= 0:
        out.append(_render_gap(tokens[prev_kept], None, "\n", trailing, ""))
    else:
        # Empty document or comments-only document.
        if not tokens and not trailing:
            return ""
        out.append(_render_gap(None, None, "", trailing, ""))
    return "".join(out)


__all__ = ["format_source"]
