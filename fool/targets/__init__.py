"""E: the three executable targets generated from the same typed IR.

Public contract (共有契約 1.0):

    targets.run_wasm(ir, xs) -> list[int]
    targets.run_wgsl(ir, xs) -> list[int]
    targets.emit_lean(ir) -> str

Additional helpers used by tests and proofs:

    targets.emit_wasm(ir) -> bytes
    targets.emit_wgsl(ir) -> str
    targets.emit_lean(ir) -> str
    targets.lean_def_name(ir) -> str
    targets.eval_ir(ir, x) -> int        (Python cross-check only)
    targets.adapter_info() -> dict       (GPU actually used by run_wgsl)
"""

from .ir import IrError, check_function, eval_ir
from .lean import emit_lean, lean_def_name
from .wasm import emit_wasm, run_wasm
from .wgsl import adapter_info, emit_wgsl, run_wgsl

__all__ = [
    "IrError",
    "check_function",
    "eval_ir",
    "emit_wasm",
    "emit_wgsl",
    "emit_lean",
    "lean_def_name",
    "run_wasm",
    "run_wgsl",
    "adapter_info",
]
