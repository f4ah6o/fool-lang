"""Load the production rule value from the Seed; never fall back to a fixture.

``tooling.cli`` and ``tooling.lsp`` call :func:`load_default_rules` when no
explicit ``--rules`` file is given.  That function imports ``seed.api`` and
calls ``load_rules()`` with no arguments, so the operator table, precedence,
associativity and type rules are exactly those compiled from
``language/v1.fool`` by C0.  If the Seed is not built or not importable, the
tools exit with code 77 instead of using a hand-written table.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from frontend.rules import RuleError, normalize_rules


class RulesUnavailable(RuntimeError):
    """The Seed or its rule value is not available in this environment."""


def load_default_rules() -> Any:
    try:
        from seed import api as seed_api  # imported lazily on purpose
    except Exception as exc:  # ImportError, OSError from a half-built Seed
        raise RulesUnavailable(f"seed.api is not importable: {exc}") from exc
    loader = getattr(seed_api, "load_rules", None)
    if not callable(loader):
        raise RulesUnavailable("seed.api.load_rules is missing")
    try:
        rules = loader()
    except (ImportError, OSError) as exc:
        raise RulesUnavailable(f"seed.api.load_rules failed: {exc}") from exc
    # A malformed rule value is a real failure, not an unavailable environment.
    normalize_rules(rules)
    return rules


def load_rules_file(path: str) -> Any:
    """Load an explicit rule file (used only for fixture-driven tests)."""

    with open(path, "r", encoding="utf-8") as handle:
        rules = json.load(handle)
    normalize_rules(rules)
    return rules


__all__ = ["RulesUnavailable", "load_default_rules", "load_rules_file", "RuleError"]
