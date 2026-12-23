"""Shared constants for GPU compiler tests (hand-fixed from CONTRACT.md 1.0)."""

RULES = {"ops": [[43, 10, 0, 1], [42, 20, 0, 2]], "types": [[1, 1, 1, 1], [2, 1, 1, 1]]}
# Reversed precedence experiment: '+' binds tighter than '*'.
RULES_REVERSED = {"ops": [[43, 20, 0, 1], [42, 10, 0, 2]], "types": [[1, 1, 1, 1], [2, 1, 1, 1]]}
# Both operators right associative.
RULES_RIGHT = {"ops": [[43, 10, 1, 1], [42, 20, 1, 2]], "types": [[1, 1, 1, 1], [2, 1, 1, 1]]}
# Same precedence, both left associative.
RULES_SAME = {"ops": [[43, 10, 0, 1], [42, 10, 0, 2]], "types": [[1, 1, 1, 1], [2, 1, 1, 1]]}
# Swap semantic ids assigned to the two symbols to prove the GPU follows rules.
RULES_SWAPPED = {"ops": [[43, 10, 0, 2], [42, 20, 0, 1]], "types": [[1, 1, 1, 1], [2, 1, 1, 1]]}

MAX_U32 = 0xFFFFFFFF


def fn(body: str, name: str = "f", param: str = "x") -> str:
    return f"fn {name}({param}:u32)->u32{{return {body}}}"


def lit(v: int):
    return ["lit", 1, v]


def arg(i: int = 0):
    return ["arg", 1, i]


def add(a, b):
    return [1, 1, a, b]


def mul(a, b):
    return [2, 1, a, b]


def ir_single(body, name="f", param="x"):
    return [{"name": name, "param": param, "body": body}]
