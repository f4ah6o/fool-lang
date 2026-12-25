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

Draft 12 additive APIs (see docs/DRAFT12-GPU-CONTROL-IR.md)::

    from gpu.compiler import program_ir, program_compile, program_wasm

    plan = program_ir(source, rules)        # multi-function typed plan (task B)
    result = program_compile(source, rules) # GPU frontend + GPU encoder
    binary = program_wasm(source, rules)    # module bytes

Status 2026-12-23: the GPU encoder (`program_wasm.encode_program_gpu`) passes
its injected-plan tests on the real GPU, but `program_ir` is not passing yet
(Metal miscompile in the split expression kernel); see docs/STATUS.md.  The
Draft 11 `control_ir` now performs the all-paths return analysis fix.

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
    from .context import (
        GPUDeviceLostError,
        GPUHardwareRequiredError,
        GPULimitError,
        GpuCapabilities,
        GpuCompilationResult,
        GpuContext,
        GpuExecutionEvidence,
        classify_execution_mode,
    )
    from .program_ir import program_ir, program_ir_engine
    from .program_wasm import (
        encode_program_gpu,
        program_compile,
        program_reference_module,
        program_wasm,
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
    program_ir = _unavailable  # type: ignore[assignment]
    program_ir_engine = _unavailable  # type: ignore[assignment]
    encode_program_gpu = _unavailable  # type: ignore[assignment]
    program_reference_module = _unavailable  # type: ignore[assignment]
    program_compile = _unavailable  # type: ignore[assignment]
    program_wasm = _unavailable  # type: ignore[assignment]
    GpuContext = _unavailable  # type: ignore[assignment]
    GpuCapabilities = _unavailable  # type: ignore[assignment]
    GpuExecutionEvidence = _unavailable  # type: ignore[assignment]
    GpuCompilationResult = _unavailable  # type: ignore[assignment]
    class GPUDeviceLostError(RuntimeError):  # type: ignore[no-redef]
        pass
    class GPUHardwareRequiredError(GPUUnavailableError):  # type: ignore[no-redef]
        pass
    class GPULimitError(RuntimeError):  # type: ignore[no-redef]
        pass
    def classify_execution_mode(adapter_info):  # type: ignore[no-redef]
        return "unknown"
else:
    _ENGINE_IMPORT_ERROR = None

__all__ = [
    "GPUUnavailableError",
    "Engine",
    "adapter_summary",
    "analyze",
    "analyze_detailed",
    "control_ir",
    "program_ir",
    "program_ir_engine",
    "encode_program_gpu",
    "program_reference_module",
    "program_compile",
    "program_wasm",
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
    "GpuContext",
    "GpuCapabilities",
    "GpuExecutionEvidence",
    "GpuCompilationResult",
    "GPUDeviceLostError",
    "GPUHardwareRequiredError",
    "GPULimitError",
    "classify_execution_mode",
]
