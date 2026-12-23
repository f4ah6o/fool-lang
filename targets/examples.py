"""Fixed contract-1.0 IR examples used by tests and by the Lean proof checks.

Expected values are written by hand from the specification, not produced by
any target or by the rule implementation.
"""

from __future__ import annotations

from .ir import ADD, MUL, U32

X = ["arg", U32, 0]
ONE = ["lit", U32, 1]
TWO = ["lit", U32, 2]
THREE = ["lit", U32, 3]
SEVEN = ["lit", U32, 7]
MAX = ["lit", U32, 4294967295]


def add(a, b):
    return [ADD, U32, a, b]


def mul(a, b):
    return [MUL, U32, a, b]


# §11 input: fn f(x:u32)->u32{return 1+x*2}
F = {"name": "f", "param": "x", "body": add(ONE, mul(X, TWO))}

# (1+x)*2
G = {"name": "g", "param": "x", "body": mul(add(ONE, X), TWO)}

# x*x + 3*x + 7, with parameter named y
POLY = {"name": "poly", "param": "y", "body": add(add(mul(X, X), mul(THREE, X)), SEVEN)}

# 4294967295 * 4294967295 + 4294967295  (does not use the argument)
WRAP = {"name": "wrap", "param": "x", "body": add(mul(MAX, MAX), MAX)}

# Right-nested and left-nested chains to exercise code generation shapes.
DEEP_RIGHT = {
    "name": "deep_right",
    "param": "x",
    "body": mul(X, add(ONE, mul(X, add(ONE, mul(X, add(ONE, mul(X, TWO))))))),
}
DEEP_LEFT = {
    "name": "deep_left",
    "param": "x",
    "body": add(add(add(add(mul(mul(X, X), X), mul(X, X)), X), ONE), TWO),
}

EXAMPLES = [F, G, POLY, WRAP, DEEP_RIGHT, DEEP_LEFT]

# Hand-written checks (x, expected u32).  Used for Wasm, WGSL and Lean alike.
CHECKS = {
    "f": [(0, 1), (1, 3), (2, 5), (3, 7), (7, 15), (2147483647, 4294967295),
          (2147483648, 1), (2147483649, 3), (4294967295, 4294967295)],
    "g": [(0, 2), (1, 4), (3, 8), (2147483647, 0), (2147483648, 2),
          (4294967295, 0)],
    "poly": [(0, 7), (1, 11), (2, 17), (3, 25), (2147483648, 2147483655),
             (4294967295, 5)],
    "wrap": [(0, 0), (1, 0), (3, 0), (4294967295, 0)],
    # x*(1 + x*(1 + x*(1 + x*2)))
    "deep_right": [(0, 0), (1, 5), (2, 46), (3, 201), (4294967295, 1)],
    # x*x*x + x*x + x + 1 + 2
    "deep_left": [(0, 3), (1, 6), (2, 17), (3, 42), (4294967295, 2)],
}
