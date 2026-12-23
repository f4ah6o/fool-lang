"""GPU compiler path for fool (CONTRACT.md 1.0).

Public API::

    from gpu.compiler import analyze, analyze_detailed, wasm_plan

    analyze(source: str, rules: dict) -> {
        "tokens": [[kind, start, end], ...],
        "ir": [{"name": ..., "param": ..., "body": ...}, ...],
        "diagnostics": [{"code": ..., "severity": ..., "start": ..., "end": ..., "args": []}, ...],
    }

All lexing, depth computation, syntax validation, parent linking, normalized
IR emission and type checking run in WGSL compute shaders on a real wgpu
adapter.  See README.md for the stage table and the host responsibilities.
"""

from .engine import (
    GPUUnavailableError,
    Engine,
    adapter_summary,
    analyze,
    analyze_detailed,
    get_engine,
    wasm_plan,
)

__all__ = [
    "GPUUnavailableError",
    "Engine",
    "adapter_summary",
    "analyze",
    "analyze_detailed",
    "get_engine",
    "wasm_plan",
]
