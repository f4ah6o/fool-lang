"""fool Seed package: C0 and v0 rules API (contract 1.0, part B)."""
from .api import (
    C0_EXECUTABLE,
    DEFAULT_RULES,
    WasmRuntimeError,
    WasmTrap,
    compile_v0,
    evaluate,
    load_rules,
    rules_source,
)

__all__ = [
    "compile_v0",
    "load_rules",
    "evaluate",
    "rules_source",
    "WasmTrap",
    "WasmRuntimeError",
    "DEFAULT_RULES",
    "C0_EXECUTABLE",
]
