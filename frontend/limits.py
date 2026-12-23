"""Explicit resource limits of the CPU frontend.

The frontend traverses expressions iteratively, so these limits are not
Python's recursion limit.  They bound the work and memory a single expression
may demand and make an over-limit input an explicit diagnostic (``E0006``)
instead of a crash.  ``MAX_EXPR_DEPTH`` counts expression nodes on the
longest path from the function body root to a literal, argument or missing
leaf; binary nodes and ``paren`` nodes each add one level.
"""

MAX_EXPR_DEPTH = 1024

__all__ = ["MAX_EXPR_DEPTH"]
