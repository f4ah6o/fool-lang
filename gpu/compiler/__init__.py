"""GPU compiler path for fool (CONTRACT.md 1.0).

Public API::

    from gpu.compiler import analyze, analyze_detailed, wasm_plan, wasm_module

    analyze(source: str, rules: dict) -> {
        "tokens": [[kind, start, end], ...],
        "ir": [{"name": ..., "param": ..., "body": ...}, ...],
        "diagnostics": [{"code": ..., "severity": ..., "start": ..., "end": ..., "args": []}, ...],
    }

All lexing, depth computation, syntax validation, parent linking, normalized
IR emission and type checking run in WGSL compute shaders on a real wgpu
adapter.  See README.md for the stage table and the host responsibilities.

CPU reference path (no wgpu / numpy needed)::

    from gpu.compiler import wasm_wgsl
    wasm_wgsl.reference_module(source)     # frontend.analyze + CPU encoder + framing
    python -m gpu.compiler.wasm_wgsl ...   # reproducible GPU-free runner

Importing this package does not require wgpu: the GPU engine is imported
lazily/optionally, so ``gpu.compiler.wasm_wgsl`` remains usable on a machine
without a GPU adapter or the wgpu package.  Calling a GPU API in that state
raises ``GPUUnavailableError``.
"""

from . import wasm_wgsl
from .wasm_wgsl import (
    assemble_module,
    encode_instruction,
    reference_module,
    reference_module_from_ir,
    sleb32,
    uleb32,
)

try:  # pragma: no cover - environment dependent
    from .engine import (
        GPUUnavailableError,
        Engine,
        adapter_summary,
        analyze,
        analyze_detailed,
        control_ir,
        get_engine,
        wasm_module,
        wasm_plan,
    )
except Exception as _exc:  # pragma: no cover - only when wgpu/numpy is absent
    _ENGINE_IMPORT_ERROR: Exception | None = _exc

    class GPUUnavailableError(RuntimeError):  # type: ignore[no-redef]
        """No usable WebGPU adapter/device is available (engine not importable)."""

    def _unavailable(*_args, **_kwargs):
        raise GPUUnavailableError(f"GPU compiler engine is unavailable: {_ENGINE_IMPORT_ERROR}")

    Engine = _unavailable  # type: ignore[assignment]
    adapter_summary = _unavailable  # type: ignore[assignment]
    analyze = _unavailable  # type: ignore[assignment]
    analyze_detailed = _unavailable  # type: ignore[assignment]
    control_ir = _unavailable  # type: ignore[assignment]
    get_engine = _unavailable  # type: ignore[assignment]
    wasm_plan = _unavailable  # type: ignore[assignment]
    wasm_module = _unavailable  # type: ignore[assignment]
else:
    _ENGINE_IMPORT_ERROR = None

__all__ = [
    "GPUUnavailableError",
    "Engine",
    "adapter_summary",
    "analyze",
    "analyze_detailed",
    "control_ir",
    "get_engine",
    "wasm_plan",
    "wasm_module",
    "wasm_wgsl",
    "assemble_module",
    "encode_instruction",
    "reference_module",
    "reference_module_from_ir",
    "sleb32",
    "uleb32",
]
