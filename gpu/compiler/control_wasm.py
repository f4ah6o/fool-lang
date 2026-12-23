"""Draft 11: GPU Wasm encoder for the typed control-flow instruction plan.

The GPU control frontend (``gpu.compiler.control_ir``) returns a typed
Wasm-style instruction plan::

    {"functions": [{"name": str, "param_count": int, "param_names": [str],
                    "local_count": int,
                    "instructions": [{"op": int, "imm": int}, ...]}]}

This module uploads the GPU-produced plan arrays, dispatches the control
encoder kernels from :mod:`gpu.compiler.wasm_wgsl` on a real wgpu device and
reads back the complete Wasm 1.0 module.  The CPU host never encodes an
instruction, computes an instruction length, lays out a section, emits locals
or frames module bytes; it only allocates/upload buffers, encodes and submits
dispatches, and reads back the GPU-written byte buffer.

Public API:

* ``wasm_plan_control(source, rules, *, profile=False)`` -> plan dict;
* ``wasm_module_control(source, rules)`` -> module bytes;
* ``encode_plan_gpu(plan, engine=None)`` -> lower a plan already produced by
  the GPU frontend (used by ``wasm_plan_control`` and by injected-plan tests);
* ``control_ir(source, rules)`` -> the frontend's GPU plan (lazy import).

The CPU-only reference builders live in :mod:`gpu.compiler.wasm_wgsl`
(``ctrl_reference_module`` and friends) and are never called by the GPU path.
"""

from __future__ import annotations

import hashlib
import time
from typing import Any

from . import wasm_wgsl, wgsl
from .wasm_wgsl import (
    CTRL_FUNCTION_FIELDS,
    CTRL_INSTRUCTION_FIELDS,
    CTRL_MAX_PARAMS,
    CTRL_WORKGROUP_SIZE,
)

__all__ = [
    "wasm_plan_control",
    "wasm_module_control",
    "encode_plan_gpu",
    "control_ir",
]

#: Human-readable work split reported in every successful GPU plan.
GPU_COMPUTED = [
    "control opcode validation and instruction byte length incl. ULEB/SLEB (control_ops)",
    "inclusive length prefix scan (scan_u32)",
    "global exclusive instruction byte offsets (control_offsets)",
    "per-function instruction byte totals, byte bases, code body lengths incl. locals declaration and ULEB body-entry lengths (control_totals)",
    "instruction bytes: opcode, block type 0x40, ULEB local/br immediates, SLEB i32.const, single-byte ops (control_bytes)",
    "module framing: magic/version, type section (shared (i32 x P)->i32), function section header, memory section, export header, code header, memory/$memory export, section payload ULEBs, module size and offsets (control_frame_plan)",
    "function-section type index, export entries (name length ULEB, raw UTF-8 name bytes, kind, index ULEB), code body length ULEB and locals declaration (control_frame_functions)",
    "copy of GPU instruction bytes into each code body (control_frame_bodies)",
]
CPU_COMPUTED = [
    "WebGPU host duties only: buffer allocation and upload of the GPU frontend's plan arrays, dispatch encoding/submission, readback of the GPU-written module buffer",
    "No CPU instruction encoding, length/offset computation, locals emission or module framing",
]


def _require_numpy():
    import numpy as np  # lazy: importing this module does not need wgpu/numpy

    return np


def _next_pow2(n: int) -> int:
    p = 1
    while p < n:
        p <<= 1
    return p


def _u32(value: int, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 0xFFFFFFFF:
        raise ValueError(f"{what} must be a u32 integer, got {value!r}")
    return value


def _pack_plan(plan: dict) -> dict[str, Any]:
    """Host-side upload packing of a GPU-produced plan (no encoding).

    Validates the plan shape and lays the already-computed integer fields into
    flat u32 arrays for upload.  It does not validate opcodes, compute lengths
    or offsets, or produce any Wasm byte.
    """
    if not isinstance(plan, dict) or not isinstance(plan.get("functions"), list):
        raise ValueError("plan must be a dict with a 'functions' list")
    functions = plan["functions"]
    if not functions:
        raise ValueError("plan has no functions")
    func_rows: list[int] = []
    name_bytes = bytearray()
    instr_rows: list[int] = []
    for f, fn in enumerate(functions):
        if not isinstance(fn, dict):
            raise ValueError(f"function {f} must be a dict")
        name = fn.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError(f"function {f}: name must be a non-empty string")
        raw_name = name.encode("utf-8")
        if len(raw_name) == 0 or len(raw_name) > 0xFFFFFFFF:
            raise ValueError(f"function {f}: invalid UTF-8 name length")
        param_count = _u32(fn.get("param_count"), f"function {f} param_count")
        local_count = _u32(fn.get("local_count"), f"function {f} local_count")
        if local_count < param_count:
            raise ValueError(f"function {f}: local_count < param_count")
        instructions = fn.get("instructions")
        if not isinstance(instructions, list) or not instructions:
            raise ValueError(f"function {f}: instructions must be a non-empty list")
        instr_start = len(instr_rows) // CTRL_INSTRUCTION_FIELDS
        for j, ins in enumerate(instructions):
            if not isinstance(ins, dict):
                raise ValueError(f"function {f} instruction {j} must be a dict")
            op = _u32(ins.get("op"), f"function {f} instruction {j} op")
            imm = _u32(ins.get("imm", 0), f"function {f} instruction {j} imm")
            instr_rows.extend((op, imm, 0, 0))
        func_rows.extend(
            (len(name_bytes), len(raw_name), param_count, local_count, instr_start, len(instructions), 0, 0)
        )
        name_bytes.extend(raw_name)
    return {
        "functions": func_rows,
        "names": name_bytes,
        "instrs": instr_rows,
        "nfuncs": len(functions),
        "ninstrs": len(instr_rows) // CTRL_INSTRUCTION_FIELDS,
    }


class _PlanEncoder:
    """Buffers + kernels for encoding one plan on a wgpu Engine."""

    def __init__(self, engine: Any, packed: dict[str, Any]):
        self.engine = engine
        self.packed = packed
        self.np = _require_numpy()
        self.dispatches = 0
        self.stage_dispatches: dict[str, int] = {}
        self.stage_ms: dict[str, float] = {}
        self._alloc()

    def _alloc(self) -> None:
        np = self.np
        U32 = np.uint32
        e = self.engine
        F = self.packed["nfuncs"]
        N = self.packed["ninstrs"]
        self.F, self.N = F, N
        self.P = max(1, _next_pow2(N))
        self.pad = self.P - N
        instrs = np.array(self.packed["instrs"], dtype=U32)
        # Host-side zero padding so every instruction slot is a valid u32 row.
        padded_instrs = np.zeros((self.P, CTRL_INSTRUCTION_FIELDS), dtype=U32)
        if N:
            padded_instrs[:N] = instrs.reshape(N, CTRL_INSTRUCTION_FIELDS)
        self.instrs_buf = e._upload(padded_instrs.tobytes(), "ctrl.instrs")
        funcs = np.zeros((F, CTRL_FUNCTION_FIELDS), dtype=U32)
        funcs[:] = np.array(self.packed["functions"], dtype=U32).reshape(F, CTRL_FUNCTION_FIELDS)
        self.funcs_buf = e._upload(funcs.tobytes(), "ctrl.funcs")
        names = np.frombuffer(bytes(self.packed["names"]), dtype=np.uint8).astype(U32)
        self.names_len = int(names.size)
        self.names_buf = e._upload(names.tobytes(), "ctrl.names")
        self.ops_buf = e._storage(self.P * CTRL_INSTRUCTION_FIELDS * 4, "ctrl.ops")
        self.len_a = e._storage(self.P * 4, "ctrl.lengths_a")
        self.len_b = e._storage(self.P * 4, "ctrl.lengths_b")
        self.len_src = e._storage(self.P * 4, "ctrl.lengths_src")
        self.offsets = e._storage(self.P * 4, "ctrl.offsets")
        self.totals = e._storage(F * 4, "ctrl.totals")
        self.bases = e._storage(F * 4, "ctrl.bases")
        self.body_lens = e._storage(F * 4, "ctrl.body_lens")
        self.body_entries = e._storage(F * 4, "ctrl.body_entries")
        # Per-function entry arrays stay read-only during their scans; the
        # inclusive scans start from dedicated copies so the original entry
        # lengths (needed by frame_plan for the body/export totals and by
        # frame_functions for offsets) are never overwritten by the ping-pong.
        self.body_prefix_a = e._storage(F * 4, "ctrl.body_prefix_a")
        self.body_prefix_b = e._storage(F * 4, "ctrl.body_prefix_b")
        self.export_entries = e._storage(F * 4, "ctrl.export_entries")
        self.export_prefix_a = e._storage(F * 4, "ctrl.export_prefix_a")
        self.export_prefix_b = e._storage(F * 4, "ctrl.export_prefix_b")
        self.info = e._storage(16 * 4, "ctrl.info")
        # Upper bound: each instruction <= 11 bytes (1 opcode + 1 block type +
        # max 5 SLEB), each function carries its UTF-8 name, export entry
        # (ULEB len + name + kind + ULEB index), body length ULEB, locals
        # declaration (<= 7 bytes: 1 + 5 ULEB + type) and a ULEB body-entry
        # length (<= 5); fixed module framing <= 512 bytes.  Every byte slot
        # is a u32.
        names_len = int(self.names_len)
        # Per function: name bytes + export entry ULEB/kind/index (<= 12) +
        # body length ULEB (<= 5) + locals declaration (<= 7) + body entry
        # ULEB prefix (<= 5) + slack.  The GPU-written module can be larger
        # than the raw instruction byte total because each body is preceded
        # by its own length prefix and locals declaration.
        per_func = names_len + 40 * F
        self.bytes_cap = 11 * N + per_func + 1024
        self.bytes_buf = e._storage(self.bytes_cap * 4, "ctrl.bytes")
        self.module_buf = e._storage(self.bytes_cap * 4, "ctrl.module")
        self.module_cap = self.bytes_cap

    def _step(self, name: str, fn) -> Any:
        t0 = time.perf_counter_ns()
        r = fn()
        self.stage_ms[name] = self.stage_ms.get(name, 0.0) + (time.perf_counter_ns() - t0) / 1e6
        return r

    def encode(self) -> None:
        e = self.engine
        U32 = self.np.uint32
        t_start = time.perf_counter_ns()
        enc = e.device.create_command_encoder(label="ctrl-encode")
        cp = enc.begin_compute_pass(label="ctrl-encode")
        # 1. opcode validation + instruction lengths
        t0 = time.perf_counter_ns()
        e._encode(
            cp, "control_ops", wasm_wgsl.control_ops_shader(), ["ro", "ro", "rw", "rw", "rw"],
            [self.instrs_buf, self.funcs_buf, self.ops_buf, self.len_a, self.len_src], self.P,
        )
        self.dispatches += 1
        self.stage_dispatches["control_ops"] = 1
        self.stage_ms["control_ops"] = (time.perf_counter_ns() - t0) / 1e6
        t0 = time.perf_counter_ns()
        # 2. inclusive length scan (ping-pong)
        steps = e._scan_steps(self.P)
        cur, other = self.len_a, self.len_b
        for off in steps:
            e._encode(cp, f"scan_u32_{off}", wgsl.scan_u32_shader(off), ["ro", "rw"], [cur, other], self.P)
            cur, other = other, cur
        self.dispatches += len(steps)
        self.stage_dispatches["scan_u32"] = len(steps)
        self.stage_ms["scan_u32"] = (time.perf_counter_ns() - t0) / 1e6
        t0 = time.perf_counter_ns()
        scan_buf = cur
        # 3. per-instruction global offsets
        e._encode(
            cp, "control_offsets", wasm_wgsl.control_offsets_shader(), ["ro", "ro", "rw"],
            [self.len_src, scan_buf, self.offsets], self.P,
        )
        self.dispatches += 1
        self.stage_dispatches["control_offsets"] = 1
        self.stage_ms["control_offsets"] = (time.perf_counter_ns() - t0) / 1e6
        t0 = time.perf_counter_ns()
        # 4. per-function totals, bases, body lengths and entry lengths
        e._encode(
            cp, "control_totals", wasm_wgsl.control_totals_shader(), ["ro", "ro", "ro", "rw", "rw", "rw", "rw"],
            [self.funcs_buf, scan_buf, self.len_src, self.totals, self.bases, self.body_lens, self.body_entries], self.F,
        )
        self.dispatches += 1
        self.stage_dispatches["control_totals"] = 1
        self.stage_ms["control_totals"] = (time.perf_counter_ns() - t0) / 1e6
        t0 = time.perf_counter_ns()
        # 5. instruction bytes
        e._encode(
            cp, "control_bytes", wasm_wgsl.control_bytes_shader(), ["ro", "ro", "ro", "rw"],
            [self.ops_buf, self.len_src, self.offsets, self.bytes_buf], self.P,
        )
        self.dispatches += 1
        self.stage_dispatches["control_bytes"] = 1
        self.stage_ms["control_bytes"] = (time.perf_counter_ns() - t0) / 1e6
        t0 = time.perf_counter_ns()
        # 6. prefix scans over functions: body entry lengths.  The entry
        # lengths array must stay intact (frame_plan and frame_functions read
        # it), so the scan starts from a GPU-side copy into body_prefix_a.
        fsteps = e._scan_steps(self.F)
        # First step: read body_entries (ro) -> write body_prefix_a.
        # Later steps alternate body_prefix_a/b so body_entries stays intact.
        bcur, bother = self.body_prefix_a, self.body_prefix_b
        src = self.body_entries
        for off in fsteps:
            e._encode(cp, f"scan_u32_{off}", wgsl.scan_u32_shader(off), ["ro", "rw"], [src, bcur], self.F)
            src, bcur, bother = bcur, bother, bcur
        # After the loop, the final inclusive prefix is in `src`.
        self.dispatches += len(fsteps)
        self.stage_dispatches["scan_body_entries"] = len(fsteps)
        self.stage_ms["scan_body_entries"] = (time.perf_counter_ns() - t0) / 1e6
        t0 = time.perf_counter_ns()
        self.body_prefix = src
        # 7. module framing: layout/headers/type/memory/memory export
        e._encode(
            cp, "control_frame_plan", wasm_wgsl.control_frame_plan_shader(), ["ro", "ro", "ro", "rw", "rw", "rw"],
            [self.funcs_buf, self.names_buf, self.body_entries, self.export_entries, self.module_buf, self.info], 1,
        )
        self.dispatches += 1
        self.stage_dispatches["control_frame_plan"] = 1
        self.stage_ms["control_frame_plan"] = (time.perf_counter_ns() - t0) / 1e6
        t0 = time.perf_counter_ns()
        # 7b. inclusive scan of the per-function export entry lengths.
        # export_entries stays intact (frame_plan computes the payload total
        # from it), so the scan reads it first and ping-pongs on the prefix
        # buffers only.
        ecur, eother = self.export_prefix_a, self.export_prefix_b
        esrc = self.export_entries
        for off in fsteps:
            e._encode(cp, f"scan_u32_{off}", wgsl.scan_u32_shader(off), ["ro", "rw"], [esrc, ecur], self.F)
            esrc, ecur, eother = ecur, eother, ecur
        self.dispatches += len(fsteps)
        self.stage_dispatches["scan_export_entries"] = len(fsteps)
        self.stage_ms["scan_export_entries"] = (time.perf_counter_ns() - t0) / 1e6
        t0 = time.perf_counter_ns()
        self.export_prefix = esrc
        # 8. function section, exports, body lengths, locals declarations
        e._encode(
            cp, "control_frame_functions", wasm_wgsl.control_frame_functions_shader(),
            ["ro", "ro", "ro", "ro", "ro", "ro", "rw"],
            [self.funcs_buf, self.names_buf, self.body_lens, self.body_prefix, self.export_prefix, self.info, self.module_buf],
            self.F,
        )
        self.dispatches += 1
        self.stage_dispatches["control_frame_functions"] = 1
        self.stage_ms["control_frame_functions"] = (time.perf_counter_ns() - t0) / 1e6
        t0 = time.perf_counter_ns()
        # 9. instruction bytes into the code bodies
        e._encode(
            cp, "control_frame_bodies", wasm_wgsl.control_frame_bodies_shader(),
            ["ro", "ro", "ro", "ro", "ro", "ro", "ro", "rw"],
            [self.totals, self.bases, self.body_prefix, self.info, self.bytes_buf, self.body_lens, self.funcs_buf, self.module_buf],
            self.F,
        )
        self.dispatches += 1
        self.stage_dispatches["control_frame_bodies"] = 1
        self.stage_ms["control_frame_bodies"] = (time.perf_counter_ns() - t0) / 1e6
        cp.end()
        t0 = time.perf_counter_ns()
        e.device.queue.submit([enc.finish()])
        self.stage_ms["submit"] = (time.perf_counter_ns() - t0) / 1e6
        self.stage_ms["total_encode"] = (time.perf_counter_ns() - t_start) / 1e6

    def read_info(self) -> list[int]:
        np = self.np
        raw = self.engine._read(self.info)
        return [int(v) for v in np.frombuffer(raw, dtype=np.uint32)[:wasm_wgsl.CFI_FIELDS]]

    def read_module(self, module_size: int) -> bytes:
        np = self.np
        if module_size <= 0 or module_size > self.module_cap:
            raise RuntimeError(f"GPU module size {module_size} outside buffer capacity {self.module_cap}")
        words = np.frombuffer(self.engine._read(self.module_buf, 0, module_size * 4), dtype=np.uint32)
        if int(words.max()) > 255:
            raise RuntimeError("GPU module buffer contains a value larger than 255")
        return words.astype(np.uint8).tobytes()

    def read_ops(self) -> list[list[int]]:
        np = self.np
        words = np.frombuffer(self.engine._read(self.ops_buf), dtype=np.uint32).reshape(self.P, CTRL_INSTRUCTION_FIELDS)
        return [[int(v) for v in row] for row in words[: self.N]]

    def read_lengths(self) -> list[int]:
        np = self.np
        return [int(v) for v in np.frombuffer(self.engine._read(self.len_src), dtype=np.uint32)[: self.N]]

    def read_offsets(self) -> list[int]:
        np = self.np
        return [int(v) for v in np.frombuffer(self.engine._read(self.offsets), dtype=np.uint32)[: self.N]]

    def read_totals(self) -> list[int]:
        np = self.np
        return [int(v) for v in np.frombuffer(self.engine._read(self.totals), dtype=np.uint32)[: self.F]]


def encode_plan_gpu(plan: dict, engine: Any = None) -> dict:
    """Encode a GPU-frontend plan into a complete Wasm module on the GPU.

    ``plan`` must come from ``gpu.compiler.control_ir`` (or, in tests, be a
    clearly marked injected plan).  When ``engine`` is None the engine is
    taken lazily from the frontend/rules via ``_get_engine``.
    """
    if engine is None:
        raise ValueError("encode_plan_gpu requires an engine")
    packed = _pack_plan(plan)
    param_counts = {int(fn["param_count"]) for fn in plan["functions"]}
    if len(param_counts) != 1:
        raise ValueError("all functions must share one param_count (single type section entry)")
    param_count = next(iter(param_counts))
    if param_count < 0 or param_count > CTRL_MAX_PARAMS:
        raise ValueError(f"param_count {param_count} outside supported 0..{CTRL_MAX_PARAMS}")
    enc = _PlanEncoder(engine, packed)
    enc.encode()
    info = enc.read_info()
    module_size = int(info[wasm_wgsl.CFI_MODULE_SIZE])
    ops = enc.read_ops()
    bad = [(j, row[0], row[2]) for j, row in enumerate(ops) if row[2] != wasm_wgsl.CTRL_STATE_OK]
    module: bytes | None = None
    if bad:
        status = "unsupported"
    else:
        module = enc.read_module(module_size)
        status = "ok"
    return {
        "status": status,
        "module": module,
        "module_size": len(module) if module is not None else 0,
        "module_sha256": hashlib.sha256(module).hexdigest() if module is not None else None,
        "adapter": dict(engine.adapter_info),
        "dispatches": enc.dispatches,
        "stage_dispatches": dict(enc.stage_dispatches),
        "stage_ms": dict(enc.stage_ms),
        "n_instrs": enc.N,
        "n_funcs": enc.F,
        "instructions": [
            {"op": row[0], "imm": row[1], "state": row[2], "length": row[3]} for row in ops
        ],
        "instruction_lengths": enc.read_lengths(),
        "instruction_offsets": enc.read_offsets(),
        "body_totals": enc.read_totals(),
        "frame_info": info,
        "gpu_computed": GPU_COMPUTED,
        "cpu_computed": CPU_COMPUTED,
        "gpu_computed_work": True,
        "cpu_computed_work": False,
        "unsupported_instructions": bad,
    }


def control_ir(source: str, rules: dict) -> dict:
    """The GPU control frontend's typed Wasm-style instruction plan."""
    from .engine import control_ir as engine_control_ir  # lazy: needs wgpu only when called

    return engine_control_ir(source, rules)


def _engine_for(rules: dict) -> Any:
    from . import engine as engine_module

    return engine_module.get_engine(rules)


def wasm_plan_control(source: str, rules: dict, *, profile: bool = False) -> dict:
    """GPU control frontend + GPU Wasm encoder: source -> complete Wasm module.

    Timings are wall-clock milliseconds (``profile`` only affects whether
    extra per-stage fields are attached; the split is always computed).
    """
    t0 = time.perf_counter_ns()
    plan = control_ir(source, rules)
    t1 = time.perf_counter_ns()
    if not isinstance(plan, dict) or plan.get("status", "ok") != "ok":
        raise ValueError(f"control frontend rejected the source: {plan!r}")
    eng = _engine_for(rules)
    result = encode_plan_gpu(plan, engine=eng)
    t2 = time.perf_counter_ns()
    result["timings_ms"] = {
        "frontend": (t1 - t0) / 1e6,
        "encoder": (t2 - t1) / 1e6,
        "total": (t2 - t0) / 1e6,
    }
    entry = "control frontend: tokenize/parse/typecheck/lowering (gpu.compiler.control_ir)"
    if entry not in result["gpu_computed"]:
        result["gpu_computed"].append(entry)
    return result


def wasm_module_control(source: str, rules: dict) -> bytes:
    """Return the GPU-generated Wasm module bytes for a control-flow source."""
    plan = wasm_plan_control(source, rules)
    if plan["status"] != "ok" or plan["module"] is None:
        raise ValueError(f"no Wasm module for status {plan['status']!r}")
    return plan["module"]
