"""Shared CPU analysis: lex, parse, type check, lint, IR and hover types."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from .lexer import Token, lex
from .limits import MAX_EXPR_DEPTH
from .parser import Expr, Function, make_diag, parse
from .rules import (
    MEANING_MUL,
    TYPE_BOOL,
    TYPE_NAMES,
    TYPE_U32,
    Rules,
    normalize_rules,
)

U32_MAX = 0xFFFFFFFF


def _unwrap_parens(expr: Optional[Expr]) -> Optional[Expr]:
    while expr is not None and expr.kind == "paren":
        expr = expr.inner
    return expr


class TypeChecker:
    """Bottom-up type inference for one syntactically valid function."""

    def __init__(self, tokens: List[Token], rules: Rules, function: Function) -> None:
        self.tokens = tokens
        self.rules = rules
        self.function = function
        self.diagnostics: List[Dict[str, Any]] = []
        self.error_count = 0
        self.token_types: List[List[Any]] = []
        self.param_types: Dict[str, int] = {}
        self.param_indices: Dict[str, int] = {}
        for index, param in enumerate(function.params):
            if param.name is not None and param.type_id in (TYPE_U32, TYPE_BOOL):
                if param.name not in self.param_types:
                    self.param_types[param.name] = param.type_id
                    self.param_indices[param.name] = index

    # -- diagnostic helpers -------------------------------------------
    def _error(self, code: str, start: int, end: int, args: Optional[List[str]] = None) -> None:
        self.diagnostics.append(make_diag(code, "error", start, end, args))
        self.error_count += 1

    def _warning(self, code: str, start: int, end: int, args: Optional[List[str]] = None) -> None:
        self.diagnostics.append(make_diag(code, "warning", start, end, args))

    def _record_token(self, token_index: Optional[int], type_id: int) -> None:
        if token_index is None or type_id not in TYPE_NAMES:
            return
        tok = self.tokens[token_index]
        self.token_types.append([tok.start, tok.end, TYPE_NAMES[type_id]])

    # -- checking ------------------------------------------------------
    def check_function(self) -> None:
        func = self.function
        assert func.body is not None
        self.check_expr(func.body, func.ret_type_id)

    def check_expr(self, expr: Expr, expected: int) -> Tuple[int, bool]:
        # Explicit-stack post-order traversal: a left-deep chain or a deep
        # parenthesis nest must not consume Python recursion frames.
        results: Dict[int, Tuple[int, bool]] = {}
        stack: List[Tuple[Expr, int, bool]] = [(expr, expected, False)]
        while stack:
            node, want, visited = stack.pop()
            if node.kind == "missing":
                node.type_id = 0
                node.valid = False
                results[id(node)] = (0, False)
                continue

            if node.kind == "lit":
                results[id(node)] = self._check_lit(node, want)
                continue

            if node.kind == "arg":
                results[id(node)] = self._check_arg(node, want)
                continue

            if node.kind == "paren":
                inner = node.inner
                assert inner is not None
                if not visited:
                    stack.append((node, want, True))
                    stack.append((inner, want, False))
                    continue
                actual, ok = results[id(inner)]
                node.type_id = actual
                node.valid = ok
                if ok and actual in TYPE_NAMES:
                    self._record_token(node.open_tok, actual)
                    self._record_token(node.close_tok, actual)
                results[id(node)] = (actual, ok)
                continue

            if node.kind == "binary":
                rule = self.rules.type_for(node.meaning)
                if rule is None:  # normalize_rules rejects this; defensive only
                    node.type_id = 0
                    node.valid = False
                    results[id(node)] = (0, False)
                    continue
                if not visited:
                    assert node.left is not None and node.right is not None
                    stack.append((node, want, True))
                    stack.append((node.right, rule.right, False))
                    stack.append((node.left, rule.left, False))
                    continue
                assert node.left is not None and node.right is not None
                left_type, left_ok = results[id(node.left)]
                right_type, right_ok = results[id(node.right)]
                actual = rule.result
                operands_ok = left_ok and right_ok
                ok = operands_ok
                if want not in (0, actual):
                    self._error("E0002", node.start, node.end)
                    ok = False
                node.type_id = actual
                node.valid = ok

                # Hover type of an operator token is known when both operands
                # have the types required by the Seed rule table.
                if operands_ok:
                    self._record_token(node.op_tok, actual)

                self._warn_mul_by_one(node, actual, rule, operands_ok)
                results[id(node)] = (actual, ok)
                continue

            raise AssertionError(f"unknown expression kind {node.kind!r}")
        return results[id(expr)]

    def _check_lit(self, expr: Expr, expected: int) -> Tuple[int, bool]:
        if expr.literal_kind == "int":
            actual = TYPE_U32
            ok = True
            if expr.value > U32_MAX or expr.value < 0:
                self._error("E0004", expr.start, expr.end)
                ok = False
            if expected not in (0, TYPE_U32):
                self._error("E0002", expr.start, expr.end)
                ok = False
            expr.type_id = actual
            expr.valid = ok
            self._record_token(expr.token, actual)
            return actual, ok

        actual = TYPE_BOOL
        ok = True
        if expected not in (0, TYPE_BOOL):
            self._error("E0002", expr.start, expr.end)
            ok = False
        expr.type_id = actual
        expr.valid = ok
        self._record_token(expr.token, actual)
        return actual, ok

    def _check_arg(self, expr: Expr, expected: int) -> Tuple[int, bool]:
        actual = self.param_types.get(expr.name or "", 0)
        ok = True
        if actual == 0:
            self._error("E0003", expr.start, expr.end)
            ok = False
        elif expected not in (0, actual):
            self._error("E0002", expr.start, expr.end)
            ok = False
        expr.type_id = actual
        expr.valid = ok and actual != 0
        if actual:
            self._record_token(expr.token, actual)
        return actual, ok

    def _warn_mul_by_one(self, expr: Expr, actual: int, rule: Any, operands_ok: bool) -> None:
        # W0001: a type-confirmed multiplication whose right operand is the
        # integer literal 1.  x * true never reaches this point because the
        # operands are not type-confirmed, and no implicit cast is attempted.
        if (
            expr.meaning == MEANING_MUL
            and actual == TYPE_U32
            and rule.left == TYPE_U32
            and rule.right == TYPE_U32
            and operands_ok
        ):
            right = _unwrap_parens(expr.right)
            if (
                right is not None
                and right.kind == "lit"
                and right.literal_kind == "int"
                and right.value == 1
            ):
                self._warning("W0001", expr.start, expr.end)

    # -- normalized IR -------------------------------------------------
    def build_ir(self, expr: Expr) -> Any:
        results: Dict[int, Any] = {}
        stack: List[Tuple[Expr, bool]] = [(expr, False)]
        while stack:
            node, visited = stack.pop()
            if node.kind == "lit":
                results[id(node)] = ["lit", node.type_id, node.value]
                continue
            if node.kind == "arg":
                results[id(node)] = ["arg", node.type_id, self.param_indices[node.name or ""]]
                continue
            if node.kind == "paren":
                assert node.inner is not None
                if not visited:
                    stack.append((node, True))
                    stack.append((node.inner, False))
                    continue
                results[id(node)] = results[id(node.inner)]
                continue
            if node.kind == "binary":
                assert node.left is not None and node.right is not None
                if not visited:
                    stack.append((node, True))
                    stack.append((node.right, False))
                    stack.append((node.left, False))
                    continue
                results[id(node)] = [
                    node.meaning, node.type_id, results[id(node.left)], results[id(node.right)]
                ]
                continue
            raise ValueError(f"cannot build IR from {node.kind!r} expression")
        return results[id(expr)]

    def build_root(self) -> Any:
        assert self.function.body is not None
        return self.build_ir(self.function.body)


def _diag_key(diag: Dict[str, Any]) -> Tuple[Any, ...]:
    return (diag["start"], diag["end"], diag["code"], tuple(diag["args"]))


def _finalize_diagnostics(diagnostics: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    unique: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    for diag in diagnostics:
        key = (diag["code"], diag["severity"], diag["start"], diag["end"], tuple(diag["args"]))
        unique.setdefault(key, diag)
    return sorted(unique.values(), key=_diag_key)


def _token_range(tokens: List[Token], index: Optional[int], fallback: int) -> List[int]:
    if index is not None and 0 <= index < len(tokens):
        tok = tokens[index]
        return [tok.start, tok.end]
    return [fallback, fallback]


def _truncated_expr(node: Expr) -> Dict[str, Any]:
    """Bounded placeholder for a node below the E0006 depth limit."""

    return {
        "kind": "truncated",
        "type": TYPE_NAMES.get(node.type_id),
        "valid": False,
        "range": [node.start, node.end],
    }


def _expr_json(expr: Expr, tokens: List[Token]) -> Dict[str, Any]:
    # Explicit stack plus a depth budget.  Accepted expressions are rendered in
    # full; an over-limit (E0006) expression is cut at MAX_EXPR_DEPTH so the
    # returned JSON stays finite and serialisable for arbitrarily deep input.
    results: Dict[int, Dict[str, Any]] = {}
    stack: List[Tuple[Expr, int, bool]] = [(expr, MAX_EXPR_DEPTH, False)]
    while stack:
        node, budget, visited = stack.pop()
        if budget <= 0:
            results[id(node)] = _truncated_expr(node)
            continue
        type_name = TYPE_NAMES.get(node.type_id)
        if node.kind == "lit":
            results[id(node)] = {
                "kind": "literal",
                "literal": node.literal_kind,
                "value": node.value,
                "type": type_name,
                "valid": bool(node.valid),
                "range": [node.start, node.end],
            }
            continue
        if node.kind == "arg":
            results[id(node)] = {
                "kind": "name",
                "name": node.name,
                "type": type_name,
                "valid": bool(node.valid),
                "range": [node.start, node.end],
            }
            continue
        if node.kind == "binary":
            if not visited:
                stack.append((node, budget, True))
                if node.right is not None:
                    stack.append((node.right, budget - 1, False))
                if node.left is not None:
                    stack.append((node.left, budget - 1, False))
                continue
            op_text = tokens[node.op_tok].text if node.op_tok is not None else None
            op_range = _token_range(tokens, node.op_tok, node.start)
            results[id(node)] = {
                "kind": "binary",
                "meaning": node.meaning,
                "operator": op_text,
                "op_range": op_range,
                "type": type_name,
                "valid": bool(node.valid),
                "range": [node.start, node.end],
                "left": results.get(id(node.left)) if node.left is not None else None,
                "right": results.get(id(node.right)) if node.right is not None else None,
            }
            continue
        if node.kind == "paren":
            if not visited:
                stack.append((node, budget, True))
                if node.inner is not None:
                    stack.append((node.inner, budget - 1, False))
                continue
            results[id(node)] = {
                "kind": "paren",
                "type": type_name,
                "valid": bool(node.valid),
                "range": [node.start, node.end],
                "open_range": _token_range(tokens, node.open_tok, node.start),
                "close_range": _token_range(tokens, node.close_tok, node.end),
                "inner": results.get(id(node.inner)) if node.inner is not None else None,
            }
            continue
        results[id(node)] = {
            "kind": "missing",
            "expected": node.expected,
            "type": None,
            "valid": False,
            "range": [node.start, node.end],
        }
    return results[id(expr)]


def _function_json(func: Function, tokens: List[Token]) -> Dict[str, Any]:
    params = []
    for param in func.params:
        params.append(
            {
                "name": param.name,
                "type": TYPE_NAMES.get(param.type_id),
                "name_range": [param.name_start, param.name_end],
                "type_range": [param.type_start, param.type_end],
            }
        )
    return {
        "kind": "function",
        "name": func.name,
        "name_range": [func.name_start, func.name_end],
        "return_type": TYPE_NAMES.get(func.ret_type_id),
        "params": params,
        "body": _expr_json(func.body, tokens) if func.body is not None else None,
    }


def analyze(source: str, rules: Any, *, reverse: bool = False) -> Dict[str, Any]:
    """Analyse ``source`` under ``rules`` and return the CONTRACT 1.0 value.

    Extra fields (allowed by the contract) retain the lossless information used
    by the formatter and LSP:

    ``trivia``      ordered whitespace/comments with UTF-8 byte ranges
    ``tree``        lossless AST with explicit ``paren`` and ``missing`` nodes
    ``missing``     flat list of zero-length missing virtual nodes
    ``token_types`` ``[start, end, "u32"|"bool"]`` for hover (UTF-8 bytes)
    """

    if not isinstance(source, str):
        raise TypeError("source must be str")
    rules_obj = rules if isinstance(rules, Rules) else normalize_rules(rules)

    lexed = lex(source, rules_obj)
    parsed = parse(lexed.tokens, rules_obj, lexed.byte_length)
    functions = parsed.functions
    tokens = lexed.tokens
    diagnostics: List[Dict[str, Any]] = []
    diagnostics.extend(
        make_diag(error.code, error.severity, error.start, error.end, error.args)
        for error in lexed.errors
    )
    diagnostics.extend(parsed.diagnostics)

    # E0005 for duplicate function names: the later name is reported, always
    # in declaration order even when bodies are processed in reverse.
    seen_functions: Dict[str, int] = {}
    for func in functions:
        if func.name is None:
            continue
        if func.name in seen_functions:
            diagnostics.append(make_diag("E0005", "error", func.name_start, func.name_end))
        else:
            seen_functions[func.name] = func.index

    # E0005 for duplicate parameter names, and the supported arity (one).
    for func in functions:
        seen_params = set()
        has_duplicate = False
        for param in func.params:
            if param.name is None:
                continue
            if param.name in seen_params:
                diagnostics.append(make_diag("E0005", "error", param.name_start, param.name_end))
                has_duplicate = True
            else:
                seen_params.add(param.name)
        func.has_duplicate_params = has_duplicate
        func.arity_error = False
        if not has_duplicate and len(func.params) != 1:
            if len(func.params) > 1:
                second = func.params[1]
                start, end = second.name_start, second.name_end
            else:
                start, end = _token_range(tokens, func.rparen_tok, func.name_end)
            diagnostics.append(make_diag("E0001", "error", start, end))
            func.arity_error = True

    # Type checking order is declaration order or its reverse.  Each function
    # is independent, so both orders give the same normalized IR and the same
    # sorted diagnostics.
    token_types: List[List[Any]] = []
    order = list(reversed(functions)) if reverse else list(functions)
    for func in order:
        if (
            func.syntax_error
            or func.arity_error
            or func.has_duplicate_params
        ):
            func.ir_body = None
            continue
        checker = TypeChecker(tokens, rules_obj, func)
        checker.check_function()
        diagnostics.extend(checker.diagnostics)
        token_types.extend(checker.token_types)
        func.ir_body = checker.build_root() if checker.error_count == 0 else None

    final_diagnostics = _finalize_diagnostics(diagnostics)
    has_error = any(diag["severity"] == "error" for diag in final_diagnostics)
    if has_error:
        ir: List[Any] = []
    else:
        ir = []
        for func in functions:
            if func.ir_body is None or func.name is None or len(func.params) != 1:
                # Defensive: a function without IR can only accompany an error.
                ir = []
                break
            ir.append({"name": func.name, "param": func.params[0].name, "body": func.ir_body})

    # Deduplicate and sort hover token types.
    type_unique: Dict[Tuple[int, int, str], List[Any]] = {}
    for item in token_types:
        type_unique.setdefault((item[0], item[1], item[2]), item)
    sorted_types = sorted(type_unique.values(), key=lambda item: (item[0], item[1], item[2]))

    return {
        "tokens": [tok.as_list() for tok in tokens],
        "ir": ir,
        "diagnostics": final_diagnostics,
        "trivia": [
            {"kind": item.kind, "start": item.start, "end": item.end, "text": item.text}
            for item in lexed.trivia
        ],
        "tree": {"kind": "program", "functions": [_function_json(f, tokens) for f in functions]},
        "missing": parsed.missing,
        "token_types": sorted_types,
    }


__all__ = ["analyze", "TypeChecker"]
