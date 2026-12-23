"""Validation and indexing of the rule value produced by the Seed.

The public rule exchange format is the one fixed by CONTRACT.md 1.0::

    {"ops":   [[ascii, precedence, direction, meaning_id], ...],
     "types": [[meaning_id, left_type, right_type, result_type], ...]}

Nothing in the frontend hard-codes an operator symbol, a precedence or an
associativity.  The parser, the type checker, the linter and the formatter all
read the same :class:`Rules` object built from that value.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Tuple

# Type IDs fixed by CONTRACT.md 1.0.
TYPE_UNKNOWN = 0
TYPE_U32 = 1
TYPE_BOOL = 2
TYPE_NAMES = {TYPE_U32: "u32", TYPE_BOOL: "bool"}
TYPE_BY_NAME = {name: ident for ident, name in TYPE_NAMES.items()}

# Meaning IDs fixed by CONTRACT.md 1.0.
MEANING_ADD = 1
MEANING_MUL = 2

# Characters that the surface grammar always owns.  An operator rule may not
# steal them.
_RESERVED = set("(){}:,")
_IDENT_START = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_")
_IDENT_CONT = _IDENT_START | set("0123456789")
_WHITESPACE = set(" \t\r\n")


class RuleError(ValueError):
    """The rule value is malformed.  Raised before any source is analysed."""


@dataclass(frozen=True)
class OpRule:
    ascii: int
    symbol: str
    precedence: int
    direction: int  # 0 = left associative, 1 = right associative
    meaning: int


@dataclass(frozen=True)
class TypeRule:
    meaning: int
    left: int
    right: int
    result: int


@dataclass(frozen=True)
class Rules:
    ops: Tuple[OpRule, ...]
    types: Tuple[TypeRule, ...]
    by_ascii: Mapping[int, OpRule]
    by_meaning: Mapping[int, TypeRule]

    def op_for_char(self, ch: str) -> OpRule | None:
        return self.by_ascii.get(ord(ch))

    def type_for(self, meaning: int) -> TypeRule | None:
        return self.by_meaning.get(meaning)


def _int(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise RuleError(f"{what} must be an integer, got {value!r}")
    return value


def _seq(value: Any, what: str) -> Iterable[Any]:
    if not isinstance(value, (list, tuple)):
        raise RuleError(f"{what} must be a list, got {type(value).__name__}")
    return value


def normalize_rules(rules: Any) -> Rules:
    """Validate ``rules`` and return an immutable indexed view.

    A malformed rule value raises :class:`RuleError` (a ``ValueError``).
    The input object is never mutated.
    """

    if not isinstance(rules, Mapping):
        raise RuleError(f"rules must be a mapping, got {type(rules).__name__}")
    if "ops" not in rules or "types" not in rules:
        raise RuleError("rules must contain both 'ops' and 'types'")

    ops: List[OpRule] = []
    by_ascii: Dict[int, OpRule] = {}
    for index, row in enumerate(_seq(rules["ops"], "rules['ops']")):
        cells = list(_seq(row, f"ops[{index}]"))
        if len(cells) != 4:
            raise RuleError(f"ops[{index}] must have 4 cells, got {len(cells)}")
        ascii_code, precedence, direction, meaning = (
            _int(cell, f"ops[{index}][{column}]")
            for column, cell in enumerate(cells)
        )
        if not 0x21 <= ascii_code <= 0x7E:
            raise RuleError(
                f"ops[{index}] ASCII {ascii_code} is not a printable ASCII symbol"
            )
        symbol = chr(ascii_code)
        if symbol in _RESERVED:
            raise RuleError(f"ops[{index}] symbol {symbol!r} is reserved by the grammar")
        if symbol in _IDENT_START or symbol in _IDENT_CONT or symbol in _WHITESPACE:
            raise RuleError(f"ops[{index}] symbol {symbol!r} cannot be an operator")
        if ascii_code in by_ascii:
            raise RuleError(f"duplicate operator symbol {symbol!r} (ASCII {ascii_code})")
        if direction not in (0, 1):
            raise RuleError(f"ops[{index}] direction must be 0 or 1, got {direction}")
        if meaning <= 0:
            raise RuleError(f"ops[{index}] meaning id must be positive, got {meaning}")
        op = OpRule(ascii_code, symbol, precedence, direction, meaning)
        ops.append(op)
        by_ascii[ascii_code] = op

    types: List[TypeRule] = []
    by_meaning: Dict[int, TypeRule] = {}
    for index, row in enumerate(_seq(rules["types"], "rules['types']")):
        cells = list(_seq(row, f"types[{index}]"))
        if len(cells) != 4:
            raise RuleError(f"types[{index}] must have 4 cells, got {len(cells)}")
        meaning, left, right, result = (
            _int(cell, f"types[{index}][{column}]")
            for column, cell in enumerate(cells)
        )
        if meaning in by_meaning:
            raise RuleError(f"duplicate type rule for meaning id {meaning}")
        for label, type_id in (("left", left), ("right", right), ("result", result)):
            if type_id not in TYPE_NAMES:
                raise RuleError(
                    f"types[{index}] {label} type id {type_id} is not a known type"
                )
        rule = TypeRule(meaning, left, right, result)
        types.append(rule)
        by_meaning[meaning] = rule

    for op in ops:
        if op.meaning not in by_meaning:
            raise RuleError(
                f"operator {op.symbol!r} uses meaning id {op.meaning} with no type rule"
            )

    return Rules(tuple(ops), tuple(types), dict(by_ascii), dict(by_meaning))


def rules_to_exchange(rules: Rules) -> Dict[str, List[List[int]]]:
    """Inverse of :func:`normalize_rules` for logs and fixtures."""

    return {
        "ops": [[op.ascii, op.precedence, op.direction, op.meaning] for op in rules.ops],
        "types": [[t.meaning, t.left, t.right, t.result] for t in rules.types],
    }


__all__ = [
    "RuleError",
    "OpRule",
    "TypeRule",
    "Rules",
    "normalize_rules",
    "rules_to_exchange",
    "TYPE_UNKNOWN",
    "TYPE_U32",
    "TYPE_BOOL",
    "TYPE_NAMES",
    "TYPE_BY_NAME",
    "MEANING_ADD",
    "MEANING_MUL",
]
