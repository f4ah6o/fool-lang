"""E04 の独立オラクル。

実装（research.e04.impl）のキー、区間木、スタック、再走査を一切使わず、
操車場法（shunting-yard）で式を構文木にして親位置を返す。再帰を使わないので
深い括弧でも Python の再帰上限に当たらない。検証用に Python ast との照合も行う。
"""

from __future__ import annotations

import ast
from typing import Any

PRECEDENCE = {"+": 1, "*": 2}
VARIABLES = frozenset("xyz")
OPERATORS = frozenset("+*")


def parse_parents(source: str) -> dict[int, int | None]:
    """正しい式の各変数・演算子位置について直接の親位置（根は None）を返す。

    変数は1文字の x,y,z、演算子は +,*、括弧は () のみ。空白やその他の文字は拒否する。
    文法違反は ValueError。
    """
    values: list[Any] = []
    ops: list[tuple[str, int]] = []

    def reduce_top() -> None:
        ch, idx = ops.pop()
        if ch == "(":
            raise ValueError("unmatched '('")
        if len(values) < 2:
            raise ValueError("missing operand")
        right = values.pop()
        left = values.pop()
        values.append(("op", idx, left, right))

    expect_operand = True
    for pos, ch in enumerate(source):
        if ch in VARIABLES:
            if not expect_operand:
                raise ValueError(f"unexpected variable at {pos}")
            values.append(("var", pos))
            expect_operand = False
        elif ch == "(":
            if not expect_operand:
                raise ValueError(f"unexpected '(' at {pos}")
            ops.append(("(", pos))
            expect_operand = True
        elif ch == ")":
            if expect_operand:
                raise ValueError(f"unexpected ')' at {pos}")
            while ops and ops[-1][0] != "(":
                reduce_top()
            if not ops:
                raise ValueError(f"unmatched ')' at {pos}")
            ops.pop()
            expect_operand = False
        elif ch in OPERATORS:
            if expect_operand:
                raise ValueError(f"unexpected operator at {pos}")
            while (
                ops
                and ops[-1][0] != "("
                and PRECEDENCE[ops[-1][0]] >= PRECEDENCE[ch]
            ):
                reduce_top()
            ops.append((ch, pos))
            expect_operand = True
        else:
            raise ValueError(f"unsupported character {ch!r} at {pos}")
    if expect_operand:
        raise ValueError("missing operand at end")
    while ops:
        if ops[-1][0] == "(":
            raise ValueError("unclosed '('")
        reduce_top()
    if len(values) != 1:
        raise ValueError("expression did not reduce to one tree")

    edges: dict[int, int | None] = {}
    stack: list[tuple[Any, int | None]] = [(values[0], None)]
    while stack:
        node, parent = stack.pop()
        if node[0] == "var":
            edges[node[1]] = parent
        else:
            _, idx, left, right = node
            edges[idx] = parent
            stack.append((left, idx))
            stack.append((right, idx))
    return edges


def ast_parents(source: str) -> dict[int, int | None]:
    """Python ast による第三の参照。中程度の大きさの式専用。"""
    tree = ast.parse(source, mode="eval")
    edges: dict[int, int | None] = {}

    def visit(node: ast.AST, parent: int | None) -> None:
        if isinstance(node, ast.Name):
            edges[node.col_offset] = parent
        elif isinstance(node, ast.BinOp):
            j = next(
                k
                for k in range(node.left.end_col_offset, node.right.col_offset)
                if source[k] in "+*"
            )
            edges[j] = parent
            visit(node.left, j)
            visit(node.right, j)
        else:
            raise TypeError(type(node))

    visit(tree.body, None)
    return edges


def generate_valid(max_length: int) -> list[str]:
    """長さ max_length 以下の正しい式を、重複なしで全列挙する。"""
    by_length: list[set[str]] = [set() for _ in range(max_length + 1)]
    for v in "xyz":
        by_length[1].add(v)
    for length in range(2, max_length + 1):
        if length >= 3:
            by_length[length].update("(" + inner + ")" for inner in by_length[length - 2])
        for left_len in range(1, length - 1):
            right_len = length - 1 - left_len
            if right_len < 1:
                continue
            for left in by_length[left_len]:
                for right in by_length[right_len]:
                    for op in "+*":
                        by_length[length].add(left + op + right)
    out: list[str] = []
    for length in range(1, max_length + 1):
        out.extend(sorted(by_length[length]))
    return out
