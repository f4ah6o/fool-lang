"""Generic compute-WGSL emitter for fool-lang extended u32 functions.

This module is strictly for compiling *user fool functions* into WGSL compute
shaders (distinct from ``gpu/compiler/``, which runs the fool compiler itself
on WebGPU).  It parses and type-checks the extended fool u32 subset (multi-arg
functions, ``let``, assignment, ``if``/``else``, bounded ``for i in a..b``,
``+``, ``*``, ``&``, ``<<``, logical ``>>``, comparisons, and non-recursive
helper calls) into a typed IR, then emits a valid WGSL compute shader operating
over contiguous ``array<u32>`` storage buffers.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

U32_MAX = 0xFFFFFFFF

_KEYWORDS = frozenset({"fn", "let", "return", "if", "else", "for", "in", "u32", "bool", "true", "false"})
_TWO_CHAR = frozenset({"->", "..", "<<", ">>", "==", "!=", "<=", ">="})
_ONE_CHAR = frozenset("(){}:,+*&<>=")


class ComputeIrError(ValueError):
    """Raised when fool source fails parsing or type-checking for compute WGSL."""


@dataclass(frozen=True)
class Tok:
    kind: str  # WORD, NUM, SYM, EOF
    text: str
    pos: int


def tokenize(source: str) -> list[Tok]:
    out: list[Tok] = []
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        if ch in " \t\r\n":
            i += 1
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            i += 2
            while i < n and source[i] not in "\r\n":
                i += 1
            continue
        if ch.isalpha() or ch == "_":
            j = i + 1
            while j < n and (source[j].isalnum() or source[j] == "_"):
                j += 1
            out.append(Tok("WORD", source[i:j], i))
            i = j
            continue
        if ch.isdigit():
            j = i + 1
            while j < n and source[j].isdigit():
                j += 1
            out.append(Tok("NUM", source[i:j], i))
            i = j
            continue
        if i + 1 < n and source[i : i + 2] in _TWO_CHAR:
            out.append(Tok("SYM", source[i : i + 2], i))
            i += 2
            continue
        if ch in _ONE_CHAR:
            out.append(Tok("SYM", ch, i))
            i += 1
            continue
        raise ComputeIrError(f"unexpected character {ch!r} at byte {i}")
    out.append(Tok("EOF", "", n))
    return out


# ---- Typed AST / IR --------------------------------------------------------

@dataclass(frozen=True)
class LitU32:
    value: int


@dataclass(frozen=True)
class LitBool:
    value: bool


@dataclass(frozen=True)
class VarRef:
    name: str
    ty: str


@dataclass(frozen=True)
class BinOp:
    op: str
    left: "Expr"
    right: "Expr"
    ty: str


@dataclass(frozen=True)
class CallExpr:
    callee: str
    args: tuple["Expr", ...]
    ty: str


Expr = LitU32 | LitBool | VarRef | BinOp | CallExpr


@dataclass(frozen=True)
class LetStmt:
    name: str
    ty: str
    init: Expr


@dataclass(frozen=True)
class AssignStmt:
    name: str
    value: Expr


@dataclass(frozen=True)
class ReturnStmt:
    value: Expr


@dataclass(frozen=True)
class IfStmt:
    cond: Expr
    then_body: tuple["Stmt", ...]
    else_body: tuple["Stmt", ...]


@dataclass(frozen=True)
class ForStmt:
    var: str
    start: Expr
    end: Expr
    body: tuple["Stmt", ...]


Stmt = LetStmt | AssignStmt | ReturnStmt | IfStmt | ForStmt


@dataclass(frozen=True)
class FnDecl:
    name: str
    params: tuple[tuple[str, str], ...]
    ret_ty: str
    body: tuple[Stmt, ...]


@dataclass(frozen=True)
class ComputeProgram:
    functions: tuple[FnDecl, ...]


# ---- Parser ----------------------------------------------------------------

class _Parser:
    def __init__(self, tokens: list[Tok]) -> None:
        self.tokens = tokens
        self.pos = 0

    def peek(self, offset: int = 0) -> Tok:
        idx = self.pos + offset
        if idx >= len(self.tokens):
            return self.tokens[-1]
        return self.tokens[idx]

    def eat(self, kind: str | None = None, text: str | None = None) -> Tok:
        tok = self.peek()
        if kind is not None and tok.kind != kind:
            raise ComputeIrError(f"expected {kind} got {tok.kind} ({tok.text!r}) at {tok.pos}")
        if text is not None and tok.text != text:
            raise ComputeIrError(f"expected {text!r} got {tok.text!r} at {tok.pos}")
        self.pos += 1
        return tok

    def parse_program(self) -> list[dict[str, Any]]:
        fns: list[dict[str, Any]] = []
        while self.peek().kind != "EOF":
            fns.append(self._parse_fn())
        if not fns:
            raise ComputeIrError("program contains no functions")
        return fns

    def _parse_type(self) -> str:
        tok = self.eat("WORD")
        if tok.text not in ("u32", "bool"):
            raise ComputeIrError(f"unsupported type {tok.text!r} at {tok.pos}")
        return tok.text

    def _parse_fn(self) -> dict[str, Any]:
        self.eat("WORD", "fn")
        name = self.eat("WORD").text
        if name in _KEYWORDS:
            raise ComputeIrError(f"reserved keyword {name!r} as function name")
        self.eat("SYM", "(")
        params: list[tuple[str, str]] = []
        if self.peek().text != ")":
            while True:
                pname = self.eat("WORD").text
                self.eat("SYM", ":")
                pty = self._parse_type()
                params.append((pname, pty))
                if self.peek().text == ",":
                    self.eat("SYM", ",")
                else:
                    break
        self.eat("SYM", ")")
        self.eat("SYM", "->")
        ret_ty = self._parse_type()
        body = self._parse_block()
        return {"name": name, "params": params, "ret_ty": ret_ty, "body": body}

    def _parse_block(self) -> list[dict[str, Any]]:
        self.eat("SYM", "{")
        stmts: list[dict[str, Any]] = []
        while self.peek().text != "}":
            if self.peek().kind == "EOF":
                raise ComputeIrError("unterminated block")
            stmts.append(self._parse_stmt())
        self.eat("SYM", "}")
        return stmts

    def _parse_stmt(self) -> dict[str, Any]:
        tok = self.peek()
        if tok.kind == "WORD" and tok.text == "let":
            self.eat("WORD", "let")
            name = self.eat("WORD").text
            self.eat("SYM", ":")
            ty = self._parse_type()
            self.eat("SYM", "=")
            init = self._parse_expr()
            return {"kind": "let", "name": name, "ty": ty, "init": init}
        if tok.kind == "WORD" and tok.text == "return":
            self.eat("WORD", "return")
            val = self._parse_expr()
            return {"kind": "return", "value": val}
        if tok.kind == "WORD" and tok.text == "if":
            self.eat("WORD", "if")
            cond = self._parse_expr()
            then_body = self._parse_block()
            else_body: list[dict[str, Any]] = []
            if self.peek().kind == "WORD" and self.peek().text == "else":
                self.eat("WORD", "else")
                if self.peek().kind == "WORD" and self.peek().text == "if":
                    else_body = [self._parse_stmt()]
                else:
                    else_body = self._parse_block()
            return {"kind": "if", "cond": cond, "then": then_body, "else": else_body}
        if tok.kind == "WORD" and tok.text == "for":
            self.eat("WORD", "for")
            var = self.eat("WORD").text
            self.eat("WORD", "in")
            start = self._parse_expr()
            self.eat("SYM", "..")
            end = self._parse_expr()
            body = self._parse_block()
            return {"kind": "for", "var": var, "start": start, "end": end, "body": body}
        if tok.kind == "WORD" and self.peek(1).text == "=":
            name = self.eat("WORD").text
            self.eat("SYM", "=")
            val = self._parse_expr()
            return {"kind": "assign", "name": name, "value": val}
        raise ComputeIrError(f"unexpected statement starting with {tok.text!r} at {tok.pos}")

    # Precedence (matching fool bootstrap): cmp < & < <</>> < + < *
    def _parse_expr(self) -> dict[str, Any]:
        return self._parse_cmp()

    def _parse_cmp(self) -> dict[str, Any]:
        left = self._parse_bitand()
        while self.peek().text in ("==", "!=", "<", "<=", ">", ">="):
            op = self.eat("SYM").text
            right = self._parse_bitand()
            left = {"kind": "bin", "op": op, "left": left, "right": right}
        return left

    def _parse_bitand(self) -> dict[str, Any]:
        left = self._parse_shift()
        while self.peek().text == "&":
            op = self.eat("SYM").text
            right = self._parse_shift()
            left = {"kind": "bin", "op": op, "left": left, "right": right}
        return left

    def _parse_shift(self) -> dict[str, Any]:
        left = self._parse_add()
        while self.peek().text in ("<<", ">>"):
            op = self.eat("SYM").text
            right = self._parse_add()
            left = {"kind": "bin", "op": op, "left": left, "right": right}
        return left

    def _parse_add(self) -> dict[str, Any]:
        left = self._parse_mul()
        while self.peek().text == "+":
            op = self.eat("SYM").text
            right = self._parse_mul()
            left = {"kind": "bin", "op": op, "left": left, "right": right}
        return left

    def _parse_mul(self) -> dict[str, Any]:
        left = self._parse_atom()
        while self.peek().text == "*":
            op = self.eat("SYM").text
            right = self._parse_atom()
            left = {"kind": "bin", "op": op, "left": left, "right": right}
        return left

    def _parse_atom(self) -> dict[str, Any]:
        tok = self.peek()
        if tok.kind == "NUM":
            self.eat("NUM")
            val = int(tok.text, 10)
            if not (0 <= val <= U32_MAX):
                raise ComputeIrError(f"u32 literal out of range: {val}")
            return {"kind": "lit_u32", "value": val}
        if tok.kind == "WORD" and tok.text in ("true", "false"):
            self.eat("WORD")
            return {"kind": "lit_bool", "value": tok.text == "true"}
        if tok.kind == "SYM" and tok.text == "(":
            self.eat("SYM", "(")
            inner = self._parse_expr()
            self.eat("SYM", ")")
            return inner
        if tok.kind == "WORD":
            name = self.eat("WORD").text
            if name in _KEYWORDS:
                raise ComputeIrError(f"unexpected keyword {name!r} in expression at {tok.pos}")
            if self.peek().text == "(":
                self.eat("SYM", "(")
                args: list[dict[str, Any]] = []
                if self.peek().text != ")":
                    while True:
                        args.append(self._parse_expr())
                        if self.peek().text == ",":
                            self.eat("SYM", ",")
                        else:
                            break
                self.eat("SYM", ")")
                return {"kind": "call", "callee": name, "args": args}
            return {"kind": "var", "name": name}
        raise ComputeIrError(f"unexpected token {tok.text!r} at {tok.pos}")


# ---- Type-checker ----------------------------------------------------------

def parse_and_typecheck(source: str) -> ComputeProgram:
    raw_fns = _Parser(tokenize(source)).parse_program()
    sigs: dict[str, tuple[tuple[str, ...], str]] = {}
    for rf in raw_fns:
        name = rf["name"]
        if name in sigs:
            raise ComputeIrError(f"duplicate function {name!r}")
        sigs[name] = (tuple(ty for _, ty in rf["params"]), rf["ret_ty"])

    call_graph: dict[str, set[str]] = {rf["name"]: set() for rf in raw_fns}

    def check_expr(
        node: dict[str, Any],
        env: dict[str, tuple[str, bool]],
        cur_fn: str,
    ) -> Expr:
        k = node["kind"]
        if k == "lit_u32":
            return LitU32(node["value"])
        if k == "lit_bool":
            return LitBool(node["value"])
        if k == "var":
            name = node["name"]
            if name not in env:
                raise ComputeIrError(f"{cur_fn}: undefined variable {name!r}")
            return VarRef(name, env[name][0])
        if k == "call":
            callee = node["callee"]
            if callee not in sigs:
                raise ComputeIrError(f"{cur_fn}: undefined function {callee!r}")
            call_graph[cur_fn].add(callee)
            param_tys, ret_ty = sigs[callee]
            args = tuple(check_expr(a, env, cur_fn) for a in node["args"])
            if len(args) != len(param_tys):
                raise ComputeIrError(
                    f"{cur_fn}: {callee} expects {len(param_tys)} args, got {len(args)}"
                )
            for idx, (a, want) in enumerate(zip(args, param_tys)):
                got = _expr_ty(a)
                if got != want:
                    raise ComputeIrError(
                        f"{cur_fn}: arg {idx} of {callee} expects {want}, got {got}"
                    )
            return CallExpr(callee, args, ret_ty)
        if k == "bin":
            op = node["op"]
            left = check_expr(node["left"], env, cur_fn)
            right = check_expr(node["right"], env, cur_fn)
            lt, rt = _expr_ty(left), _expr_ty(right)
            if op in ("+", "*", "&", "<<", ">>"):
                if lt != "u32" or rt != "u32":
                    raise ComputeIrError(f"{cur_fn}: operator {op!r} requires u32 operands")
                return BinOp(op, left, right, "u32")
            if op in ("<", "<=", ">", ">="):
                if lt != "u32" or rt != "u32":
                    raise ComputeIrError(f"{cur_fn}: comparison {op!r} requires u32 operands")
                return BinOp(op, left, right, "bool")
            if op in ("==", "!="):
                if lt != rt:
                    raise ComputeIrError(f"{cur_fn}: {op!r} operands must have same type")
                return BinOp(op, left, right, "bool")
            raise ComputeIrError(f"unsupported binary op {op!r}")
        raise ComputeIrError(f"unknown expr kind {k!r}")

    def check_block(
        stmts: list[dict[str, Any]],
        outer_env: dict[str, tuple[str, bool]],
        ret_ty: str,
        cur_fn: str,
    ) -> tuple[tuple[Stmt, ...], bool]:
        env = dict(outer_env)
        local_names: set[str] = set()
        out: list[Stmt] = []
        always_returns = False
        for st in stmts:
            k = st["kind"]
            if k == "let":
                name = st["name"]
                if name in local_names:
                    raise ComputeIrError(f"{cur_fn}: duplicate local {name!r}")
                init = check_expr(st["init"], env, cur_fn)
                if _expr_ty(init) != st["ty"]:
                    raise ComputeIrError(
                        f"{cur_fn}: let {name}: {st['ty']} got {_expr_ty(init)}"
                    )
                local_names.add(name)
                env[name] = (st["ty"], True)
                out.append(LetStmt(name, st["ty"], init))
            elif k == "assign":
                name = st["name"]
                if name not in env:
                    raise ComputeIrError(f"{cur_fn}: undefined variable {name!r}")
                vty, mutable = env[name]
                if not mutable:
                    raise ComputeIrError(f"{cur_fn}: cannot assign read-only binding {name!r}")
                val = check_expr(st["value"], env, cur_fn)
                if _expr_ty(val) != vty:
                    raise ComputeIrError(f"{cur_fn}: assign {name}: expected {vty}, got {_expr_ty(val)}")
                out.append(AssignStmt(name, val))
            elif k == "return":
                val = check_expr(st["value"], env, cur_fn)
                if _expr_ty(val) != ret_ty:
                    raise ComputeIrError(f"{cur_fn}: return expected {ret_ty}, got {_expr_ty(val)}")
                out.append(ReturnStmt(val))
                always_returns = True
            elif k == "if":
                cond = check_expr(st["cond"], env, cur_fn)
                if _expr_ty(cond) != "bool":
                    raise ComputeIrError(f"{cur_fn}: if condition must be bool")
                tb, tr = check_block(st["then"], env, ret_ty, cur_fn)
                eb, er = check_block(st["else"], env, ret_ty, cur_fn)
                out.append(IfStmt(cond, tb, eb))
                if tr and er:
                    always_returns = True
            elif k == "for":
                start = check_expr(st["start"], env, cur_fn)
                end = check_expr(st["end"], env, cur_fn)
                if _expr_ty(start) != "u32" or _expr_ty(end) != "u32":
                    raise ComputeIrError(f"{cur_fn}: for bounds must be u32")
                loop_env = dict(env)
                loop_env[st["var"]] = ("u32", False)
                body, _ = check_block(st["body"], loop_env, ret_ty, cur_fn)
                out.append(ForStmt(st["var"], start, end, body))
            else:
                raise ComputeIrError(f"unknown stmt kind {k!r}")
        return tuple(out), always_returns

    typed_fns: list[FnDecl] = []
    for rf in raw_fns:
        env: dict[str, tuple[str, bool]] = {}
        for pname, pty in rf["params"]:
            if pname in env:
                raise ComputeIrError(f"{rf['name']}: duplicate param {pname!r}")
            env[pname] = (pty, False)
        body, ret_ok = check_block(rf["body"], env, rf["ret_ty"], rf["name"])
        if not ret_ok:
            raise ComputeIrError(f"{rf['name']}: not all paths return a value")
        typed_fns.append(
            FnDecl(rf["name"], tuple(rf["params"]), rf["ret_ty"], body)
        )

    # Reject recursion (cycles in call_graph) to match fool's non-recursive contract.
    visiting: set[str] = set()
    visited: set[str] = set()

    def dfs(fn_name: str) -> None:
        if fn_name in visiting:
            raise ComputeIrError(f"recursion detected involving {fn_name!r}")
        if fn_name in visited:
            return
        visiting.add(fn_name)
        for dep in call_graph[fn_name]:
            dfs(dep)
        visiting.remove(fn_name)
        visited.add(fn_name)

    for fn_name in call_graph:
        dfs(fn_name)

    return ComputeProgram(tuple(typed_fns))


def _expr_ty(e: Expr) -> str:
    if isinstance(e, LitU32):
        return "u32"
    if isinstance(e, LitBool):
        return "bool"
    return e.ty


# ---- WGSL Emission ---------------------------------------------------------

def _safe_ident(name: str) -> str:
    # Prefix with fool_ to avoid any WGSL reserved keywords and never use leading '__'.
    cleaned = "".join(ch if (ch.isascii() and (ch.isalnum() or ch == "_")) else "_" for ch in name)
    return f"fool_{cleaned}"


def _emit_expr_wgsl(e: Expr) -> str:
    if isinstance(e, LitU32):
        return f"{e.value}u"
    if isinstance(e, LitBool):
        return "true" if e.value else "false"
    if isinstance(e, VarRef):
        return _safe_ident(e.name)
    if isinstance(e, CallExpr):
        args = ", ".join(_emit_expr_wgsl(a) for a in e.args)
        return f"{_safe_ident(e.callee)}({args})"
    assert isinstance(e, BinOp)
    l = _emit_expr_wgsl(e.left)
    r = _emit_expr_wgsl(e.right)
    if e.op in ("<<", ">>"):
        return f"({l} {e.op} ({r} & 31u))"
    return f"({l} {e.op} {r})"


def _emit_stmts_wgsl(stmts: tuple[Stmt, ...], indent: str, counter: list[int]) -> list[str]:
    lines: list[str] = []
    for st in stmts:
        if isinstance(st, LetStmt):
            lines.append(f"{indent}var {_safe_ident(st.name)}: {st.ty} = {_emit_expr_wgsl(st.init)};")
        elif isinstance(st, AssignStmt):
            lines.append(f"{indent}{_safe_ident(st.name)} = {_emit_expr_wgsl(st.value)};")
        elif isinstance(st, ReturnStmt):
            lines.append(f"{indent}return {_emit_expr_wgsl(st.value)};")
        elif isinstance(st, IfStmt):
            lines.append(f"{indent}if ({_emit_expr_wgsl(st.cond)}) {{")
            lines.extend(_emit_stmts_wgsl(st.then_body, indent + "  ", counter))
            if st.else_body:
                lines.append(f"{indent}}} else {{")
                lines.extend(_emit_stmts_wgsl(st.else_body, indent + "  ", counter))
            lines.append(f"{indent}}}")
        elif isinstance(st, ForStmt):
            cid = counter[0]
            counter[0] += 1
            start_v = f"fool_for_start_{cid}"
            end_v = f"fool_for_end_{cid}"
            iv = _safe_ident(st.var)
            lines.append(f"{indent}let {start_v}: u32 = {_emit_expr_wgsl(st.start)};")
            lines.append(f"{indent}let {end_v}: u32 = {_emit_expr_wgsl(st.end)};")
            lines.append(f"{indent}for (var {iv}: u32 = {start_v}; {iv} < {end_v}; {iv} = {iv} + 1u) {{")
            lines.extend(_emit_stmts_wgsl(st.body, indent + "  ", counter))
            lines.append(f"{indent}}}")
    return lines


def emit_compute_wgsl(
    source: str,
    *,
    dispatch_table: list[tuple[int, str, int]] | None = None,
    workgroup_size: int = 64,
) -> str:
    """Compile fool source into a WGSL compute shader for batch (state, input) -> output.

    ``dispatch_table`` is a list of ``(fn_id, fn_name, arity)`` entries where
    ``arity`` is 2 for ``(state, input)`` or 3 for ``(state, input, iters)``.
    """
    prog = parse_and_typecheck(source)
    fn_map = {fn.name: fn for fn in prog.functions}
    if dispatch_table is None:
        dispatch_table = []
        fid = 1
        for fn in prog.functions:
            if fn.ret_ty == "u32" and len(fn.params) in (2, 3) and all(t == "u32" for _, t in fn.params):
                dispatch_table.append((fid, fn.name, len(fn.params)))
                fid += 1
    if not dispatch_table:
        raise ComputeIrError("no eligible (u32, u32[, u32]) -> u32 functions for compute dispatch")
    for fid, fname, arity in dispatch_table:
        if fname not in fn_map:
            raise ComputeIrError(f"dispatch_table references unknown function {fname!r}")
        fn = fn_map[fname]
        if len(fn.params) != arity or fn.ret_ty != "u32":
            raise ComputeIrError(f"function {fname!r} does not match arity {arity} -> u32")

    lines = [
        "// Generated by fool-lang targets/compute_wgsl.py from typed fool IR.",
        "// User-function compute shader (NOT the compiler-on-GPU pipeline).",
        "",
        "struct BatchParams {",
        "  count: u32,",
        "  fn_id: u32,",
        "  iters: u32,",
        "  reserved: u32,",
        "};",
        "",
        "@group(0) @binding(0) var<storage, read> fool_states: array<u32>;",
        "@group(0) @binding(1) var<storage, read> fool_inputs: array<u32>;",
        "@group(0) @binding(2) var<storage, read_write> fool_outputs: array<u32>;",
        "@group(0) @binding(3) var<uniform> fool_params: BatchParams;",
        "",
    ]

    counter = [0]
    for fn in prog.functions:
        params_wgsl = ", ".join(f"{_safe_ident(n)}: {t}" for n, t in fn.params)
        lines.append(f"fn {_safe_ident(fn.name)}({params_wgsl}) -> {fn.ret_ty} {{")
        lines.extend(_emit_stmts_wgsl(fn.body, "  ", counter))
        lines.append("}")
        lines.append("")

    lines.extend([
        f"@compute @workgroup_size({workgroup_size})",
        "fn main(@builtin(global_invocation_id) gid: vec3<u32>) {",
        "  let idx: u32 = gid.x;",
        "  if (idx >= fool_params.count) { return; }",
        "  let st: u32 = fool_states[idx];",
        "  let inp: u32 = fool_inputs[idx];",
        "  var out_val: u32 = 0u;",
        "  switch (fool_params.fn_id) {",
    ])
    for fid, fname, arity in dispatch_table:
        if arity == 2:
            call = f"{_safe_ident(fname)}(st, inp)"
        else:
            call = f"{_safe_ident(fname)}(st, inp, fool_params.iters)"
        lines.append(f"    case {fid}u: {{ out_val = {call}; }}")
    lines.extend([
        "    default: { out_val = 0u; }",
        "  }",
        "  fool_outputs[idx] = out_val;",
        "}",
        "",
    ])
    return "\n".join(lines)


def classify_adapter_kind(info: dict[str, Any]) -> str:
    """Classify a WebGPU adapter strictly into hardware / software / unknown."""
    raw_type = str(info.get("adapter_type", info.get("type", ""))).lower().replace("_", "")
    desc = " ".join(
        str(info.get(k, "")).lower()
        for k in ("device", "description", "vendor", "architecture")
    )
    if any(tok in desc for tok in ("swiftshader", "llvmpipe", "lavapipe", "software", "warp", "cpu")):
        return "software"
    if raw_type in ("cpu", "software"):
        return "software"
    if raw_type in ("discretegpu", "integratedgpu"):
        return "hardware"
    return "unknown"
