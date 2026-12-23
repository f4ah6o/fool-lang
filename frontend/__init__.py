"""fool frontend: shared CPU analysis and canonical formatting.

Public API fixed by CONTRACT.md 1.0:

    frontend.analyze(source, rules, *, reverse=False) -> dict
    frontend.format_source(source, rules) -> str

The rule value is always supplied by the caller (normally
``seed.api.load_rules()``); this package never contains a fallback operator
table.
"""

from .analyzer import analyze
from .formatter import format_source
from .limits import MAX_EXPR_DEPTH
from .rules import RuleError, normalize_rules, rules_to_exchange

__all__ = [
    "analyze",
    "format_source",
    "MAX_EXPR_DEPTH",
    "RuleError",
    "normalize_rules",
    "rules_to_exchange",
]
