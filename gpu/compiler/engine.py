"""Host orchestration for the fool GPU compiler (wgpu / WGSL).

The host only does what a WebGPU host must do: allocate buffers, upload the
raw source bytes and the rule tables, encode and submit compute dispatches,
read results back, and encode the read-back normalized prefix IR as the JSON
shaped lists of CONTRACT.md 1.0.  It never tokenizes, parses, assigns
precedence, builds the AST or type checks on the CPU.
"""

from __future__ import annotations

import hashlib
import struct
import time
from typing import Any, Iterable

import numpy as np
import wgpu

from . import wasm_wgsl, wgsl

U32 = np.uint32
I32 = np.int32

ERROR_CODES = {1: "E0001", 2: "E0002", 3: "E0003", 4: "E0004", 5: "E0005"}
SEVERITIES = {1: "error", 2: "warning"}

_WG = wgsl.WORKGROUP_SIZE


class GPUUnavailableError(RuntimeError):
    """No usable WebGPU adapter/device is available."""


def _next_pow2(n: int) -> int:
    p = 1
    while p < n:
        p <<= 1
    return p


def _validate_rules(rules: dict) -> tuple[tuple[int, ...], tuple[int, ...]]:
    if not isinstance(rules, dict) or "ops" not in rules or "types" not in rules:
        raise ValueError("rules must be a dict with 'ops' and 'types' rows")
    ops: list[int] = []
    seen: set[int] = set()
    for row in rules["ops"]:
        if len(row) != 4:
            raise ValueError(f"ops row must have 4 integers: {row!r}")
        byte, prec, direction, sem = (int(v) for v in row)
        if not (0 <= byte <= 255):
            raise ValueError(f"op byte out of range: {byte}")
        if direction not in (0, 1):
            raise ValueError(f"op direction must be 0 or 1: {direction}")
        if byte in seen:
            raise ValueError(f"duplicate op byte in rules: {byte}")
        seen.add(byte)
        ops.extend((byte, prec, direction, sem))
    types: list[int] = []
    seen_sem: set[int] = set()
    for row in rules["types"]:
        if len(row) != 4:
            raise ValueError(f"types row must have 4 integers: {row!r}")
        sem, left, right, result = (int(v) for v in row)
        if sem in seen_sem:
            raise ValueError(f"duplicate semantic id in types: {sem}")
        seen_sem.add(sem)
        types.extend((sem, left, right, result))
    if not ops or not types:
        raise ValueError("rules must define at least one op and one type row")
    return tuple(ops), tuple(types)


class Engine:
    """A wgpu device (owned by a GpuContext) plus cached pipelines for one operator/type table."""

    def __init__(
        self,
        ops: Iterable[int],
        types: Iterable[int],
        power_preference: str = "high-performance",
        *,
        context: Any = None,
        require_hardware: bool = False,
    ):
        from .context import GpuContext

        self.ops = tuple(int(v) for v in ops)
        self.types = tuple(int(v) for v in types)
        if context is None:
            context = GpuContext(
                power_preference=power_preference,
                require_hardware=require_hardware,
                label="fool-gpu-compiler",
            )
        else:
            context.ensure_alive()
            if require_hardware and context.capabilities.execution_mode != "webgpu_hardware":
                from .context import GPUHardwareRequiredError

                raise GPUHardwareRequiredError(
                    f"hardware GPU required, but context is {context.capabilities.execution_mode!r}"
                )
        self.context = context
        self.adapter = context.adapter
        self.adapter_info = dict(context.adapter_info)
        self.capabilities = context.capabilities
        self.device = context.device
        self._pipelines = context._pipelines
        ops_bytes = np.asarray(self.ops, dtype=U32).tobytes()
        types_bytes = np.asarray(self.types, dtype=U32).tobytes()
        self._ops_buf = self.device.create_buffer_with_data(
            data=ops_bytes,
            usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_DST,
            label="rules.ops",
        )
        self._types_buf = self.device.create_buffer_with_data(
            data=types_bytes,
            usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_DST,
            label="rules.types",
        )

    # ------------------------------------------------------------------ helpers
    def _storage(self, nbytes: int, label: str = "") -> Any:
        self.context.ensure_alive()
        sz = max(4, int(nbytes))
        self.context.record_allocation(sz, uploaded=False)
        return self.device.create_buffer(
            size=sz,
            usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC | wgpu.BufferUsage.COPY_DST,
            label=label,
        )

    def _upload(self, data: bytes, label: str = "") -> Any:
        self.context.ensure_alive()
        self.context.record_allocation(len(data), uploaded=True)
        return self.device.create_buffer_with_data(
            data=data,
            usage=wgpu.BufferUsage.STORAGE | wgpu.BufferUsage.COPY_SRC | wgpu.BufferUsage.COPY_DST,
            label=label,
        )

    def _pipeline(self, key: str, code: str, bindings: list[str]) -> tuple[Any, Any]:
        self.context.ensure_alive()
        code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()[:16]
        cache_key = f"{key}:{code_hash}:{','.join(bindings)}"
        cached = self._pipelines.get(cache_key)
        if cached is not None:
            return cached
        mod_key = f"{key}:{code_hash}"
        module = self.context._shader_modules.get(mod_key)
        if module is None:
            module = self.device.create_shader_module(code=code, label=key)
            self.context._shader_modules[mod_key] = module
            self.context.record_shader_compilation()
        entries = []
        for i, access in enumerate(bindings):
            btype = wgpu.BufferBindingType.read_only_storage if access == "ro" else wgpu.BufferBindingType.storage
            entries.append(
                {
                    "binding": i,
                    "visibility": wgpu.ShaderStage.COMPUTE,
                    "buffer": {"type": btype},
                }
            )
        bgl = self.device.create_bind_group_layout(entries=entries, label=key + ".bgl")
        layout = self.device.create_pipeline_layout(bind_group_layouts=[bgl], label=key + ".layout")
        pipeline = self.device.create_compute_pipeline(
            layout=layout,
            compute={"module": module, "entry_point": "main"},
            label=key,
        )
        self._pipelines[cache_key] = (pipeline, bgl)
        self.context.record_pipeline_creation()
        return pipeline, bgl

    def _encode(self, cp: Any, key: str, code: str, bindings: list[str], buffers: list[Any], count: int) -> None:
        if count <= 0:
            return
        self.context.ensure_alive()
        pipeline, bgl = self._pipeline(key, code, bindings)
        bg = self.device.create_bind_group(
            layout=bgl,
            entries=[
                {"binding": i, "resource": {"buffer": buf, "offset": 0, "size": buf.size}}
                for i, buf in enumerate(buffers)
            ],
            label=key + ".bg",
        )
        cp.set_pipeline(pipeline)
        cp.set_bind_group(0, bg)
        cp.dispatch_workgroups((count + _WG - 1) // _WG)
        self.context.record_dispatch()

    def _encode_scan(
        self,
        cp: Any,
        kind: str,
        src_buf: Any,
        dst_buf: Any,
        steps: list[int],
    ) -> int:
        """Encode a Hillis-Steele scan; returns number of dispatches.

        ``src_buf`` already holds the per-element input; results end up in the
        buffer that is current after the last swap.  The caller tracks the
        returned buffer via ``_scan_final``.
        """
        cur, other = src_buf, dst_buf
        shader_fn = wgsl.scan_u32_shader if kind == "u32" else wgsl.scan_i32_shader
        for off in steps:
            self._encode(cp, f"scan_{kind}_{off}", shader_fn(off), ["ro", "rw"], [cur, other], cur.size // 4)
            cur, other = other, cur
        return len(steps)

    @staticmethod
    def _scan_steps(n: int) -> list[int]:
        steps = []
        off = 1
        while off < n:
            steps.append(off)
            off <<= 1
        return steps

    def _read(self, buf: Any, offset: int = 0, nbytes: int | None = None) -> bytes:
        self.context.ensure_alive()
        if nbytes is None:
            nbytes = buf.size - offset
        if nbytes <= 0:
            return b""
        data = bytes(self.device.queue.read_buffer(buf, offset, nbytes))
        self.context.record_readback(len(data))
        return data

    # ------------------------------------------------------------------ control IR (Draft 11)
    def control_ir(self, source: str, *, profile: bool = False) -> dict:
        """GPU control-flow frontend: raw source -> typed Wasm-style plan.

        GPU: tokenizer (``//`` comments skipped on the GPU), token scatter,
        function placement, per-function statement parse, type check, local
        numbering and instruction emission.  CPU: upload, dispatch, readback.
        """
        detailed = self.analyze_detailed(source, profile=profile, include_details=False)
        p1 = detailed.pop("_phase1", None)
        timings = detailed.get("details", {}).get("timings_ms")
        adapter = self.adapter_info
        base = {
            "diagnostics": [], "functions": [], "tokens": detailed["tokens"],
            "adapter": adapter, "dispatches": detailed["details"]["dispatches"],
            "gpu_computed": [
                "tokenizer incl. // line-comment skipping (tokenize)",
                "token scatter, function placement (scatter_tokens, scatter_fn)",
                "statement parse, expression precedence/type check, local numbering and instruction emission (control_flow)",
            ],
            "cpu_computed": [
                "WebGPU host duties only: UTF-8 encode, buffer allocation/upload, dispatch encoding, readback, JSON shaping",
            ],
        }
        if p1 is None:
            return {**base, "status": "empty"}
        T = p1["T"]
        F_eff = p1["F_gpu"] if p1["F_gpu"] > 0 else 1
        starts = p1["starts"]
        regions = [(0 if f == 0 else starts[f], starts[f + 1] if f + 1 < len(starts) else T) for f in range(F_eff)]
        raw = p1["raw"]
        f_start_buf = self._upload(np.array([r[0] for r in regions], dtype=U32).tobytes(), "cf_f_start")
        f_end_buf = self._upload(np.array([r[1] for r in regions], dtype=U32).tobytes(), "cf_f_end")
        cap = 4 * T + 64
        plan_buf = self._storage(cap * 2 * 4, "cf_plan")
        res_buf = self._storage(F_eff * wgsl.CF_RESULT_FIELDS * 4, "cf_result")
        pnames_cap = 4 * T + 16
        pnames_buf = self._storage(pnames_cap * 4, "cf_param_names")
        diags_buf = self._storage(F_eff * wgsl.CF_DIAG_FIELDS * 4, "cf_diags")
        meta_buf = self._upload(np.array([T, F_eff, p1["src_len"], 0, 0, 0, 0, 0], dtype=U32).tobytes(), "cf_meta")
        # run the control kernel until the instruction buffer fits (plan re-dispatch)
        offset = 0
        gpu_dispatches = 0
        while True:
            meta_words = np.frombuffer(self._read(meta_buf, 0, 32), dtype=U32).copy()
            meta_words[3] = offset
            meta_words[4] = 0
            meta_words[5] = 0
            self.device.queue.write_buffer(meta_buf, 0, meta_words.tobytes())
            enc = self.device.create_command_encoder(label="control_flow")
            cp = enc.begin_compute_pass(label="control_flow")
            self._encode(
                cp, "control_flow", wgsl.control_flow_shader(),
                ["ro", "ro", "ro", "ro", "ro", "ro", "ro", "ro", "rw", "rw", "rw", "rw", "ro"],
                [p1["src"], p1["tok_kind"], p1["tok_start"], p1["tok_end"], self._ops_buf, self._types_buf,
                 f_start_buf, f_end_buf, res_buf, pnames_buf, plan_buf, diags_buf, meta_buf],
                F_eff,
            )
            cp.end()
            self.device.queue.submit([enc.finish()])
            gpu_dispatches += 1
            res = np.frombuffer(self._read(res_buf, 0, F_eff * wgsl.CF_RESULT_FIELDS * 4), dtype=U32).reshape(F_eff, wgsl.CF_RESULT_FIELDS)
            counts = [int(res[f, 4]) for f in range(F_eff)]
            ok_f = [int(res[f, 7]) == 0 for f in range(F_eff)]
            need = sum(c for c, k in zip(counts, ok_f) if k)
            if need <= cap:
                break
            cap = need + 64
            plan_buf = self._storage(cap * 2 * 4, "cf_plan")
        # readback
        diagnostics: list[dict] = []
        functions: list[dict] = []
        if any(int(res[f, 7]) != 0 for f in range(F_eff)):
            draw = self._read(diags_buf, 0, F_eff * wgsl.CF_DIAG_FIELDS * 4)
            darr = np.frombuffer(draw, dtype=U32).reshape(F_eff, wgsl.CF_DIAG_FIELDS)
            for f in range(F_eff):
                if int(res[f, 7]) == 0:
                    continue
                code_num, ds, de = (int(v) for v in darr[f])
                diagnostics.append({"code": wgsl.CF_DIAG_CODES.get(code_num, f"E{code_num:04d}"),
                                    "severity": "error", "start": ds, "end": de, "args": []})
            diagnostics.sort(key=lambda d: (d["start"], d["end"], d["code"], d["args"]))
            unsupported = any(int(res[f, 7]) == wgsl.CF_STATE_UNSUPPORTED for f in range(F_eff))
            return {**base, "status": "unsupported" if unsupported else "rejected",
                    "diagnostics": diagnostics, "functions": [], "dispatches": base["dispatches"] + gpu_dispatches}
        plan_raw = self._read(plan_buf, 0, max(1, sum(counts)) * wgsl.PLAN_FIELDS * 4)
        plan_arr = np.frombuffer(plan_raw, dtype=U32).reshape(-1, wgsl.PLAN_FIELDS)
        pn_raw = self._read(pnames_buf, 0, max(1, pnames_cap) * 4)
        pn_arr = np.frombuffer(pn_raw, dtype=U32)
        for f in range(F_eff):
            ns, ne = int(res[f, 0]), int(res[f, 1])
            pcount, lcount, icount, ibase, poff = (int(v) for v in res[f, 2:7])
            name = raw[ns:ne].decode("utf-8")
            pranges = [[int(p1["tok_start_arr"][int(pn_arr[poff + k])]), int(p1["tok_end_arr"][int(pn_arr[poff + k])])] for k in range(pcount)]
            pnames = [raw[s:e].decode("utf-8") for s, e in pranges]
            instrs = [{"op": int(plan_arr[ibase + k, 0]), "imm": int(plan_arr[ibase + k, 1])} for k in range(icount)]
            functions.append({
                "name": name, "param_count": pcount, "param_names": pnames, "local_count": lcount,
                "instructions": instrs, "instruction_count": icount,
                "region": [int(res[f, 10]), int(res[f, 11])],
                "name_range": [ns, ne], "param_ranges": pranges,
            })
        return {**base, "status": "ok", "functions": functions, "dispatches": base["dispatches"] + gpu_dispatches}

    # ------------------------------------------------------------------ compile
    def analyze_detailed(
        self,
        source: str,
        *,
        profile: bool = False,
        include_details: bool = True,
        reverse_functions: bool = False,
        include_wasm_plan: bool = False,
    ) -> dict:
        t0 = time.perf_counter_ns() if profile else 0
        timings: dict[str, float] = {}

        def mark(name: str) -> None:
            nonlocal t0
            if profile:
                now = time.perf_counter_ns()
                timings[name] = (now - t0) / 1e6
                t0 = now

        raw = source.encode("utf-8")
        L = len(raw)
        N = _next_pow2(max(1, L))
        Tmax = max(1, L)

        # ---- host: upload raw bytes and zeroed metadata -------------------
        src_words = np.zeros(N, dtype=U32)
        if L:
            src_words[:L] = np.frombuffer(raw, dtype=np.uint8).astype(U32)
        src = self._upload(src_words.tobytes(), "source.bytes")
        meta = self._upload(np.array([0, 0, L, 0, 0, 0, 0, 0], dtype=U32).tobytes(), "meta")
        scan_a = self._storage(N * 4, "scan_a")
        scan_b = self._storage(N * 4, "scan_b")
        byte_kind = self._storage(N * 4, "byte_kind")
        byte_len = self._storage(N * 4, "byte_len")
        tok_kind = self._storage(Tmax * 4, "tok_kind")
        tok_start = self._storage(Tmax * 4, "tok_start")
        tok_end = self._storage(Tmax * 4, "tok_end")
        depth_a = self._storage(Tmax * 4, "depth_a")
        depth_b = self._storage(Tmax * 4, "depth_b")
        depth_before = self._storage(Tmax * 4, "depth_before")
        brace_a = self._storage(Tmax * 4, "brace_a")
        brace_b = self._storage(Tmax * 4, "brace_b")
        fn_a = self._storage(Tmax * 4, "fn_a")
        fn_b = self._storage(Tmax * 4, "fn_b")
        func_starts = self._storage(Tmax * 4, "func_starts")
        mark("host_setup_upload")

        dispatches = 0
        # ---- phase 1: tokenizer, owner scan, token scatter, depth scan, fn placement
        enc = self.device.create_command_encoder(label="phase1")
        cp = enc.begin_compute_pass(label="phase1")
        self._encode(
            cp, "tokenize", wgsl.tokenize_shader(),
            ["ro", "ro", "rw", "rw", "rw", "ro"],
            [src, self._ops_buf, scan_a, byte_kind, byte_len, meta], N,
        )
        dispatches += 1
        owner_steps = self._scan_steps(N)
        # Track the final owner-scan buffer by replaying the ping-pong swap.
        cur, other = scan_a, scan_b
        for off in owner_steps:
            self._encode(cp, f"scan_u32_{off}", wgsl.scan_u32_shader(off), ["ro", "rw"], [cur, other], N)
            cur, other = other, cur
        dispatches += len(owner_steps)
        self._encode(
            cp, "scatter_tokens", wgsl.scatter_tokens_shader(),
            ["ro", "ro", "ro", "ro", "rw", "rw", "rw", "rw", "rw"],
            [src, byte_kind, byte_len, cur, tok_kind, tok_start, tok_end, depth_a, meta], N,
        )
        dispatches += 1
        # depth prefix scan over tokens
        dcur, dother = depth_a, depth_b
        for off in self._scan_steps(Tmax):
            self._encode(cp, f"scan_i32_{off}", wgsl.scan_i32_shader(off), ["ro", "rw"], [dcur, dother], Tmax)
            dcur, dother = dother, dcur
            dispatches += 1
        self._encode(
            cp, "depth_finalize", wgsl.depth_finalize_shader(),
            ["ro", "ro", "ro", "ro", "ro", "rw", "ro"],
            [src, tok_kind, tok_start, tok_end, dcur, depth_before, meta], Tmax,
        )
        dispatches += 1
        # brace depth: used only to decide where a top-level function declaration starts
        self._encode(
            cp, "init_brace", wgsl.init_brace_shader(),
            ["ro", "ro", "ro", "ro", "rw", "ro"],
            [src, tok_kind, tok_start, tok_end, brace_a, meta], Tmax,
        )
        dispatches += 1
        bcur, bother = brace_a, brace_b
        for off in self._scan_steps(Tmax):
            self._encode(cp, f"scan_i32_{off}", wgsl.scan_i32_shader(off), ["ro", "rw"], [bcur, bother], Tmax)
            bcur, bother = bother, bcur
            dispatches += 1
        # function keyword placement
        self._encode(
            cp, "mark_fn", wgsl.mark_fn_shader(),
            ["ro", "ro", "ro", "ro", "rw", "ro", "ro"],
            [src, tok_kind, tok_start, tok_end, fn_a, meta, bcur], Tmax,
        )
        dispatches += 1
        fcur, fother = fn_a, fn_b
        for off in self._scan_steps(Tmax):
            self._encode(cp, f"scan_u32_{off}", wgsl.scan_u32_shader(off), ["ro", "rw"], [fcur, fother], Tmax)
            fcur, fother = fother, fcur
            dispatches += 1
        self._encode(
            cp, "scatter_fn", wgsl.scatter_fn_shader(),
            ["ro", "ro", "ro", "ro", "ro", "rw", "rw"],
            [src, tok_kind, tok_start, tok_end, fcur, func_starts, meta], Tmax,
        )
        dispatches += 1
        cp.end()
        self.device.queue.submit([enc.finish()])
        mark("phase1_encode_submit")

        meta_vals = np.frombuffer(self._read(meta, 0, 32), dtype=U32)
        T = int(meta_vals[0])
        F_gpu = int(meta_vals[1])
        starts = [int(v) for v in np.frombuffer(self._read(func_starts, 0, max(1, F_gpu) * 4), dtype=U32)[:F_gpu]] if F_gpu else []
        mark("phase1_readback")

        if T == 0:
            result = {
                "tokens": [], "ir": [], "diagnostics": [],
                "details": {
                    "depth": [], "nodes": [], "functions": [], "ir_prefix": [],
                    "token_count": 0, "function_count": 0,
                    "dispatches": dispatches,
                    "adapter": self.adapter_info,
                },
            }
            if profile:
                result["details"]["timings_ms"] = timings
            if include_wasm_plan:
                result["wasm_plan"] = {
                    "status": "empty",
                    "functions": [],
                    "total_bytes": 0,
                    "unsupported": [],
                    "dispatches": 0,
                    "frame_dispatches": 0,
                    "total_dispatches": 0,
                    "adapter": self.adapter_info,
                    "lowering_order": "postorder",
                    "order": "left-right-root",
                    "bytes_emitted": False,
                    "module_framed": False,
                    "module": None,
                    "module_size": 0,
                    "module_sha256": None,
                    "gpu_computed": [],
                    "cpu_computed": [],
                    "reverse_functions": bool(reverse_functions),
                }
            return result

        # ---- host: deterministic function regions from GPU function starts
        if F_gpu == 0:
            F_eff = 1
            regions = [(0, T)]
        else:
            F_eff = F_gpu
            regions = []
            for f in range(F_eff):
                rs = 0 if f == 0 else starts[f]
                re_ = starts[f + 1] if f + 1 < F_eff else T
                regions.append((rs, re_))
        f_start_arr = np.array([r[0] for r in regions], dtype=U32)
        f_end_arr = np.array([r[1] for r in regions], dtype=U32)
        f_start_buf = self._upload(f_start_arr.tobytes(), "f_start")
        f_end_buf = self._upload(f_end_arr.tobytes(), "f_end")
        nodes_buf = self._storage(T * wgsl.NODE_SIZE, "nodes")
        valstack_buf = self._storage(T * 4, "valstack")
        opstack_buf = self._storage(T * 4, "opstack")
        state_buf = self._storage(F_eff * wgsl.STATE_FIELDS * 4, "state")
        diags_buf = self._storage(T * wgsl.DIAG_SIZE, "diags")
        f_result_buf = self._storage(F_eff * wgsl.FRESULT_FIELDS * 4, "f_result")
        ir_nodes_buf = self._storage(T * wgsl.IRNODE_SIZE, "ir_nodes")
        mark("phase2_setup_upload")

        # ---- phase 2: parse (+parent links), emit normalized prefix IR, type check
        # ``reverse_functions`` maps invocation gid.x to function number
        # F-1-gid.x in all three kernels (audit mode); results must be equal.
        variant = "_rev" if reverse_functions else ""
        enc = self.device.create_command_encoder(label="phase2")
        cp = enc.begin_compute_pass(label="phase2")
        self._encode(
            cp, "parse" + variant, wgsl.parser_shader(reverse_functions),
            ["ro", "ro", "ro", "ro", "ro", "ro", "ro", "ro", "rw", "rw", "rw", "rw", "rw", "rw", "ro"],
            [src, tok_kind, tok_start, tok_end, self._ops_buf, self._types_buf, f_start_buf, f_end_buf,
             nodes_buf, valstack_buf, opstack_buf, state_buf, diags_buf, f_result_buf, meta],
            F_eff,
        )
        dispatches += 1
        self._encode(
            cp, "emit_ir" + variant, wgsl.emit_ir_shader(reverse_functions),
            ["ro", "ro", "ro", "rw", "rw", "ro"],
            [f_start_buf, f_end_buf, nodes_buf, opstack_buf, ir_nodes_buf, f_result_buf],
            F_eff,
        )
        dispatches += 1
        self._encode(
            cp, "typecheck" + variant, wgsl.typecheck_shader(reverse_functions),
            ["ro", "ro", "ro", "ro", "ro", "ro", "ro", "ro", "rw", "rw", "rw", "rw", "rw", "rw", "ro"],
            [src, tok_kind, tok_start, tok_end, self._ops_buf, self._types_buf, f_start_buf, f_end_buf,
             nodes_buf, valstack_buf, opstack_buf, state_buf, diags_buf, f_result_buf, meta],
            F_eff,
        )
        dispatches += 1
        cp.end()
        self.device.queue.submit([enc.finish()])
        mark("phase2_encode_submit")

        # ---- readback -----------------------------------------------------
        tok_k = np.frombuffer(self._read(tok_kind, 0, T * 4), dtype=U32)
        tok_s = np.frombuffer(self._read(tok_start, 0, T * 4), dtype=U32)
        tok_e = np.frombuffer(self._read(tok_end, 0, T * 4), dtype=U32)
        tokens = [[int(k), int(s), int(e)] for k, s, e in zip(tok_k, tok_s, tok_e)]
        mark("readback_tokens")

        if include_details:
            depth_arr = np.frombuffer(self._read(depth_before, 0, T * 4), dtype=I32)
            depth = [int(v) for v in depth_arr]
        else:
            depth = []
        state = np.frombuffer(self._read(state_buf, 0, F_eff * wgsl.STATE_FIELDS * 4), dtype=U32).reshape(F_eff, wgsl.STATE_FIELDS)
        f_result = np.frombuffer(self._read(f_result_buf, 0, F_eff * wgsl.FRESULT_FIELDS * 4), dtype=U32).reshape(F_eff, wgsl.FRESULT_FIELDS)
        diag_counts = [int(state[f, 3]) for f in range(F_eff)]
        diag_raw = self._read(diags_buf, 0, T * wgsl.DIAG_SIZE)
        diag_all = np.frombuffer(diag_raw, dtype=U32).reshape(T, wgsl.DIAG_FIELDS)
        diagnostics: list[dict] = []
        for f in range(F_eff):
            base = regions[f][0]
            for k in range(diag_counts[f]):
                code_num, sev_num, ds, de = (int(v) for v in diag_all[base + k])
                diagnostics.append(
                    {
                        "code": ERROR_CODES.get(code_num, f"E{code_num:04d}"),
                        "severity": SEVERITIES.get(sev_num, "error"),
                        "start": ds,
                        "end": de,
                        "args": [],
                    }
                )
        diagnostics.sort(key=lambda d: (d["start"], d["end"], d["code"], d["args"]))
        mark("readback_state_diags")

        # nodes are read back for the detailed/debug API only when requested by tests;
        # the contract result is built from the GPU normalized prefix stream.
        ir: list[dict] = []
        functions_detail: list[dict] = []
        ir_prefix_all: list[list[list[int]]] = []
        if not diagnostics:
            ir_raw = self._read(ir_nodes_buf, 0, T * wgsl.IRNODE_SIZE)
            ir_all = np.frombuffer(ir_raw, dtype=U32).reshape(T, wgsl.IRNODE_FIELDS)
            for f in range(F_eff):
                base = regions[f][0]
                n = int(f_result[f, 5])
                prefix = ir_all[base:base + n]
                body = _decode_prefix(prefix)
                name = raw[int(f_result[f, 0]):int(f_result[f, 1])].decode("utf-8")
                param = raw[int(f_result[f, 2]):int(f_result[f, 3])].decode("utf-8")
                ir.append({"name": name, "param": param, "body": body})
                functions_detail.append({
                    "name": name, "param": param,
                    "region": [base, regions[f][1]],
                    "name_range": [int(f_result[f, 0]), int(f_result[f, 1])],
                    "param_range": [int(f_result[f, 2]), int(f_result[f, 3])],
                    "root": int(f_result[f, 4]), "node_count": n,
                    "ir_prefix": [[int(v) for v in row] for row in prefix],
                })
                ir_prefix_all.append([[int(v) for v in row] for row in prefix])
        mark("readback_ir")

        # Optional AST parent detail.  Parent links were produced on the GPU.
        nodes_detail: list[dict] = []
        if include_details and not diagnostics:
            nodes_raw = self._read(nodes_buf, 0, T * wgsl.NODE_SIZE)
            nodes_all = np.frombuffer(nodes_raw, dtype=U32).reshape(T, wgsl.NODE_FIELDS)
            for f in range(F_eff):
                base = regions[f][0]
                n = int(f_result[f, 5])
                for i in range(n):
                    row = nodes_all[base + i]
                    parent_idx = int(row[10])
                    tok_idx = int(row[11])
                    parent_tok = None if parent_idx == wgsl.SENTINEL else int(nodes_all[base + parent_idx, 11])
                    nodes_detail.append({
                        "function": f, "index": i, "kind": int(row[0]), "sem": int(row[1]),
                        "type": int(row[2]), "left": int(row[3]) if int(row[0]) == 2 else None,
                        "right": int(row[4]) if int(row[0]) == 2 else None,
                        "val": int(row[5]), "start": int(row[6]), "end": int(row[7]),
                        "parent": None if parent_idx == wgsl.SENTINEL else parent_idx,
                        "parent_start": None if parent_idx == wgsl.SENTINEL else int(nodes_all[base + parent_idx, 6]),
                        "tok": tok_idx, "anchor": int(tok_s[tok_idx]),
                        "parent_tok": parent_tok,
                        "parent_anchor": None if parent_tok is None else int(tok_s[parent_tok]),
                    })
        if include_details:
            mark("readback_nodes_decode")

        # ---- optional GPU Wasm instruction plan ---------------------------
        # The new stage consumes the GPU buffers ir_nodes / f_result / f_start
        # directly; the CPU nested IR decoded above is never its input.  It
        # only runs for a diagnostic-free document, because the contract IR
        # (and therefore the Wasm target) is defined only for such documents.
        wasm_plan_result: dict | None = None
        if include_wasm_plan:
            if diagnostics:
                wasm_plan_result = {
                    "status": "rejected",
                    "functions": [],
                    "total_bytes": 0,
                    "unsupported": [],
                    "dispatches": 0,
                    "frame_dispatches": 0,
                    "total_dispatches": 0,
                    "adapter": self.adapter_info,
                    "lowering_order": "postorder",
                    "order": "left-right-root",
                    "bytes_emitted": False,
                    "module_framed": False,
                    "module": None,
                    "module_size": 0,
                    "module_sha256": None,
                    "gpu_computed": [],
                    "cpu_computed": [],
                    "reverse_functions": bool(reverse_functions),
                    "reason": "document has diagnostics; Wasm lowering requires diagnostic-free GPU IR",
                    "diagnostics": diagnostics,
                }
            else:
                wasm_plan_result = self._wasm_plan_stage(
                    f_start_buf=f_start_buf,
                    f_result_buf=f_result_buf,
                    ir_nodes_buf=ir_nodes_buf,
                    T=T,
                    F=F_eff,
                    raw=raw,
                    regions=regions,
                    f_result=f_result,
                    reverse_functions=reverse_functions,
                )
                dispatches += wasm_plan_result["total_dispatches"]
                if profile:
                    mark("wasm_plan_stage")

        result = {
            "tokens": tokens,
            "ir": ir,
            "diagnostics": diagnostics,
            "_phase1": {
                "src": src, "src_len": L, "meta": meta, "tok_kind": tok_kind,
                "tok_start": tok_start, "tok_end": tok_end, "func_starts": func_starts,
                "T": T, "F_gpu": F_gpu, "starts": starts, "dispatches": dispatches,
                "raw": raw, "tok_start_arr": tok_s, "tok_end_arr": tok_e,
            },
            "details": {
                "depth": depth,
                "nodes": nodes_detail,
                "functions": functions_detail,
                "ir_prefix": ir_prefix_all,
                "token_count": T,
                "function_count": F_gpu,
                "dispatches": dispatches,
                "adapter": self.adapter_info,
                "function_starts_gpu": starts,
            },
        }
        if profile:
            timings["total"] = sum(timings.values())
            result["details"]["timings_ms"] = timings
        if include_wasm_plan:
            result["wasm_plan"] = wasm_plan_result
        return result

    def _wasm_plan_stage(
        self,
        *,
        f_start_buf: Any,
        f_result_buf: Any,
        ir_nodes_buf: Any,
        T: int,
        F: int,
        raw: bytes,
        regions: list[tuple[int, int]],
        f_result: np.ndarray,
        reverse_functions: bool,
    ) -> dict:
        """Lower the GPU prefix IR to postorder Wasm instruction bytes.

        Inputs are the phase-2 GPU storage buffers, not the CPU-decoded nested
        IR.  Dispatch order inside one compute pass:

        1. ``wasm_place``    prefix IR -> deterministic postorder node stream
        2. ``wasm_lower``    per postorder slot: opcode, imm, instruction length
        3. ``scan_u32_*``    inclusive Hillis-Steele prefix sum of lengths
        4. ``wasm_offsets``  function-relative exclusive offsets (postorder)
        5. ``wasm_totals``   per-function body sizes and global byte bases
        6. ``wasm_bytes``    actual instruction bytes (opcode + SLEB/ULEB)

        The Wasm module frame is then written on the GPU as well:

        7. ``wasm_frame_sizes``            per-function body/export entry lengths
        8. ``scan_u32_*`` over functions   inclusive prefix sums of both lengths
        9. ``wasm_frame_plan``             single invocation: magic/version, type
                                           and memory sections, every section
                                           header with ULEB payload lengths and
                                           vector counts, the memory export
                                           entry and the module layout/size
        10. ``wasm_frame_function_section`` per-function function-section entry
        11. ``wasm_frame_exports``          export name ULEB length + raw name
                                            bytes + kind + ULEB index
        12. ``wasm_frame_bodies``           body length ULEB, locals ``0x00``,
                                            GPU expr byte copy, ``end`` ``0x0B``

        Every returned module byte comes from the GPU module buffer; the host
        only reads it back (no CPU framing helper is called).  ``dispatches``
        keeps its historical meaning (lowering dispatches 1-6) for existing
        callers; ``frame_dispatches`` counts 7-12 and ``total_dispatches`` is
        their sum.
        """
        variant = "_rev" if reverse_functions else ""
        # ---- GPU buffers ---------------------------------------------------
        post_nodes_buf = self._storage(T * wgsl.IRNODE_SIZE, "wasm_post_nodes")
        slot_rank_buf = self._storage(T * 4, "wasm_slot_rank")
        post_slot_buf = self._storage(T * 4, "wasm_post_slot")
        subtree_buf = self._storage(T * 4, "wasm_subtree")
        place_stack_buf = self._storage(2 * T * 4, "wasm_place_stack")
        ops_buf = self._storage(T * wasm_wgsl.WASM_OP_SIZE, "wasm_ops")
        # len_src is written once by wasm_lower and never overwritten: the
        # scan ping-pongs between len_a/len_b, so the original per-node
        # lengths must stay available to the offsets/totals/bytes kernels.
        len_src = self._storage(T * 4, "wasm_lengths")
        len_a = self._storage(T * 4, "wasm_len_a")
        len_b = self._storage(T * 4, "wasm_len_b")
        offset_buf = self._storage(T * 4, "wasm_offsets")
        totals_buf = self._storage(F * 4, "wasm_totals")
        bases_buf = self._storage(F * 4, "wasm_bases")
        # Every IR node lowers to at most 6 bytes (i32.const + 5-byte SLEB),
        # and there are at most T IR nodes, so 8*T byte slots is an upper bound.
        byte_capacity = 8 * T
        bytes_buf = self._storage(byte_capacity * 4, "wasm_bytes")
        table = [int(v) for pair in wasm_wgsl.OPCODE_TABLE for v in pair]
        table_buf = self._upload(np.asarray(table, dtype=U32).tobytes(), "wasm_opcode_table")
        # ---- GPU module-framing buffers -----------------------------------
        # The framing kernels read the function names straight from the raw
        # source bytes (uploaded again as a zero-padded u32-per-byte buffer)
        # and write the complete module into module_buf.
        src_len = len(raw)
        frame_src_words = np.zeros(max(4, ((src_len + 3) // 4) * 4), dtype=U32)
        if src_len:
            frame_src_words[:src_len] = np.frombuffer(raw, dtype=np.uint8).astype(U32)
        frame_src_buf = self._upload(frame_src_words.tobytes(), "wasm_frame_src")
        body_entry_len_buf = self._storage(F * 4, "wasm_frame_body_entry_len")
        body_scan_buf = self._storage(F * 4, "wasm_frame_body_scan")
        export_entry_len_buf = self._storage(F * 4, "wasm_frame_export_entry_len")
        export_scan_buf = self._storage(F * 4, "wasm_frame_export_scan")
        frame_info_buf = self._storage(wasm_wgsl.FRAME_INFO_FIELDS * 4, "wasm_frame_info")
        # Upper bound: header 8 + type 8 + memory 5 + function section (11+F)
        # + export section (25 + source bytes + 11*F) + code section
        # (11 + 8*T + 7*F) <= source bytes + 32*T + 128 with F <= T.
        module_capacity = src_len + 32 * T + 128
        module_buf = self._storage(module_capacity * 4, "wasm_frame_module")

        enc = self.device.create_command_encoder(label="wasm_plan")
        cp = enc.begin_compute_pass(label="wasm_plan")
        stage_dispatches = 0
        # 1. deterministic postorder placement (one invocation per function)
        self._encode(
            cp, "wasm_place" + variant, wasm_wgsl.place_shader(reverse_functions),
            ["ro", "ro", "ro", "rw", "rw", "rw", "rw", "rw"],
            [ir_nodes_buf, f_start_buf, f_result_buf, post_nodes_buf, slot_rank_buf,
             post_slot_buf, subtree_buf, place_stack_buf], F,
        )
        stage_dispatches += 1
        # 2. lower the postorder node stream
        self._encode(
            cp, "wasm_lower" + variant, wasm_wgsl.lower_shader(reverse_functions),
            ["ro", "ro", "ro", "ro", "rw", "rw", "rw"],
            [post_nodes_buf, f_start_buf, f_result_buf, table_buf, ops_buf, len_a, len_src], T,
        )
        stage_dispatches += 1
        # 3. exclusive offsets are derived from the same inclusive u32 Hillis-
        # Steele scan that phase 1 uses for token owners.  Slots outside the
        # IR prefixes hold length 0, so one whole-buffer scan is sufficient.
        steps = self._scan_steps(T)
        cur, other = len_a, len_b
        for off in steps:
            self._encode(cp, f"scan_u32_{off}", wgsl.scan_u32_shader(off), ["ro", "rw"], [cur, other], T)
            cur, other = other, cur
            stage_dispatches += 1
        # A single slot needs no scan step: len_a already holds its length,
        # which is its own inclusive prefix.
        scan_final = cur
        # 4. function-relative offsets in postorder (= final byte positions)
        self._encode(
            cp, "wasm_offsets" + variant, wasm_wgsl.offsets_shader(reverse_functions),
            ["ro", "ro", "ro", "ro", "rw"],
            [len_src, scan_final, f_start_buf, f_result_buf, offset_buf], T,
        )
        stage_dispatches += 1
        # 5. per-function body sizes and global byte bases
        self._encode(
            cp, "wasm_totals" + variant, wasm_wgsl.totals_shader(reverse_functions),
            ["ro", "ro", "ro", "ro", "rw", "rw"],
            [len_src, scan_final, f_start_buf, f_result_buf, totals_buf, bases_buf], F,
        )
        stage_dispatches += 1
        # 6. actual instruction bytes into the global postorder byte stream
        self._encode(
            cp, "wasm_bytes" + variant, wasm_wgsl.bytes_shader(reverse_functions),
            ["ro", "ro", "ro", "ro", "ro", "rw"],
            [ops_buf, len_src, scan_final, f_start_buf, f_result_buf, bytes_buf], T,
        )
        stage_dispatches += 1
        # ---- GPU module framing (7..12) -----------------------------------
        # 7. per-function body/export entry lengths
        self._encode(
            cp, "wasm_frame_sizes" + variant, wasm_wgsl.frame_sizes_shader(reverse_functions),
            ["ro", "ro", "rw", "rw"],
            [totals_buf, f_result_buf, body_entry_len_buf, export_entry_len_buf], F,
        )
        frame_dispatches = 1
        # 8. inclusive prefix sums over the functions (no step for F == 1)
        frame_steps = self._scan_steps(F)
        bcur, bother = body_entry_len_buf, body_scan_buf
        for off in frame_steps:
            self._encode(cp, f"scan_u32_{off}", wgsl.scan_u32_shader(off), ["ro", "rw"], [bcur, bother], F)
            bcur, bother = bother, bcur
            frame_dispatches += 1
        body_prefix_buf = bcur
        ecur, eother = export_entry_len_buf, export_scan_buf
        for off in frame_steps:
            self._encode(cp, f"scan_u32_{off}", wgsl.scan_u32_shader(off), ["ro", "rw"], [ecur, eother], F)
            ecur, eother = eother, ecur
            frame_dispatches += 1
        export_prefix_buf = ecur
        # 9. single invocation: layout, ULEB section lengths/headers, memory export
        self._encode(
            cp, "wasm_frame_plan" + variant, wasm_wgsl.frame_plan_shader(reverse_functions),
            ["ro", "ro", "ro", "ro", "rw", "rw"],
            [body_prefix_buf, export_prefix_buf, f_result_buf, frame_src_buf, module_buf, frame_info_buf], 1,
        )
        frame_dispatches += 1
        # 10. per-function function-section entries
        self._encode(
            cp, "wasm_frame_function_section" + variant,
            wasm_wgsl.frame_function_section_shader(reverse_functions),
            ["ro", "ro", "rw"], [totals_buf, frame_info_buf, module_buf], F,
        )
        frame_dispatches += 1
        # 11. per-function export entries (ULEB name length + raw name + kind + index)
        self._encode(
            cp, "wasm_frame_exports" + variant, wasm_wgsl.frame_exports_shader(reverse_functions),
            ["ro", "ro", "ro", "ro", "ro", "rw"],
            [totals_buf, f_result_buf, frame_src_buf, export_prefix_buf, frame_info_buf, module_buf], F,
        )
        frame_dispatches += 1
        # 12. per-function code bodies (ULEB length, locals 0x00, expr copy, end 0x0B)
        self._encode(
            cp, "wasm_frame_bodies" + variant, wasm_wgsl.frame_bodies_shader(reverse_functions),
            ["ro", "ro", "ro", "ro", "ro", "rw"],
            [totals_buf, bases_buf, body_prefix_buf, frame_info_buf, bytes_buf, module_buf], F,
        )
        frame_dispatches += 1
        cp.end()
        self.device.queue.submit([enc.finish()])

        # ---- readback (host copies GPU results; no re-encoding here) -------
        ops = np.frombuffer(self._read(ops_buf, 0, T * wasm_wgsl.WASM_OP_SIZE), dtype=U32).reshape(
            T, wasm_wgsl.WASM_OP_FIELDS
        )
        offsets = np.frombuffer(self._read(offset_buf, 0, T * 4), dtype=U32)
        totals = np.frombuffer(self._read(totals_buf, 0, F * 4), dtype=U32)
        bases = np.frombuffer(self._read(bases_buf, 0, F * 4), dtype=U32)
        post_slot = np.frombuffer(self._read(post_slot_buf, 0, T * 4), dtype=U32)
        # The inclusive scan over all slots ends with the sum of every length.
        total_bytes = int(np.frombuffer(self._read(scan_final, (T - 1) * 4, 4), dtype=U32)[0])
        if total_bytes > byte_capacity:
            raise RuntimeError(f"GPU byte stream of {total_bytes} bytes exceeds buffer capacity {byte_capacity}")
        frame_info = np.frombuffer(
            self._read(frame_info_buf, 0, wasm_wgsl.FRAME_INFO_FIELDS * 4), dtype=U32
        )
        gpu_bytes = b""
        if total_bytes > 0:
            words = np.frombuffer(self._read(bytes_buf, 0, total_bytes * 4), dtype=U32)
            if int(words.max()) > 255:
                raise RuntimeError("GPU byte buffer contains a value larger than 255")
            gpu_bytes = bytes(int(v) for v in words)

        functions: list[dict] = []
        unsupported: list[dict] = []
        for f in range(F):
            base = regions[f][0]
            ok = int(f_result[f, 7]) == 1
            n = int(f_result[f, 5]) if ok else 0
            gbase = int(bases[f])
            instructions: list[dict] = []
            for j in range(n):
                i = base + j
                opcode, imm, length, state = (int(v) for v in ops[i])
                if state != wasm_wgsl.STATE_LOWERED:
                    unsupported.append({"function": f, "rank": j, "prefix_slot": int(post_slot[i]), "state": state})
                off = int(offsets[i])
                chunk = gpu_bytes[gbase + off:gbase + off + length] if (length > 0 and state == wasm_wgsl.STATE_LOWERED) else b""
                instructions.append(
                    {
                        "opcode": opcode,
                        "imm": imm,
                        "length": length,
                        "offset": off,
                        "state": state,
                        "prefix_slot": int(post_slot[i]),
                        "bytes": chunk,
                    }
                )
            name = raw[int(f_result[f, 0]):int(f_result[f, 1])].decode("utf-8")
            param = raw[int(f_result[f, 2]):int(f_result[f, 3])].decode("utf-8")
            functions.append(
                {
                    "name": name,
                    "param": param,
                    "region": [base, regions[f][1]],
                    "body_size": int(totals[f]),
                    "byte_base": gbase,
                    "postorder_slots": [int(post_slot[base + j]) for j in range(n)],
                    "instructions": instructions,
                }
            )

        gpu_computed = [
            "postorder placement (wasm_place)",
            "opcode, raw immediate and instruction length (wasm_lower)",
            "inclusive length prefix scan (scan_u32)",
            "function-relative exclusive offsets in postorder (wasm_offsets)",
            "function body sizes and global byte bases (wasm_totals)",
            "instruction bytes incl. SLEB/ULEB continuation bytes (wasm_bytes)",
            "per-function body/export entry lengths incl. ULEB prefixes (wasm_frame_sizes)",
            "module framing: magic/version, type/memory sections, section ids, payload ULEB lengths and vector counts, module layout and size (wasm_frame_plan)",
            "export names: ULEB name lengths, raw UTF-8 name bytes and ULEB function indices (wasm_frame_exports); memory/$memory export entry (wasm_frame_plan)",
            "function section entries (wasm_frame_function_section)",
            "per-function code body lengths ULEB, locals 0x00, GPU-side expression byte copy and end 0x0B (wasm_frame_bodies)",
        ]
        cpu_computed = [
            "WebGPU host duties only: buffer allocation/upload, dispatch encoding, readback",
            "No CPU module framing: magic/version, section headers and ULEB lengths, export names, locals 0x00, end 0x0B and the complete module bytes are written by GPU kernels and only read back",
        ]

        status = "ok" if not unsupported else "unsupported"
        module: bytes | None = None
        if unsupported:
            total_bytes = 0
        else:
            if sum(int(t) for t in totals) != total_bytes or len(gpu_bytes) != total_bytes:
                raise RuntimeError(
                    f"inconsistent GPU byte stream: scan total {total_bytes}, function totals {sum(int(t) for t in totals)}, readback {len(gpu_bytes)}"
                )
            module_size = int(frame_info[wasm_wgsl.FRAME_MODULE_SIZE])
            if module_size <= 0 or module_size > module_capacity:
                raise RuntimeError(
                    f"GPU module size {module_size} outside buffer capacity {module_capacity}"
                )
            module_words = np.frombuffer(self._read(module_buf, 0, module_size * 4), dtype=U32)
            if int(module_words.max()) > 255:
                raise RuntimeError("GPU module buffer contains a value larger than 255")
            # Pure readback of the GPU-written module bytes: no CPU framing,
            # re-encoding, patching or copying from a CPU-built module.
            module = module_words.astype(np.uint8).tobytes()
            if len(module) != module_size:
                raise RuntimeError(f"GPU module readback size {len(module)} != reported {module_size}")

        return {
            "status": status,
            "functions": functions,
            "total_bytes": total_bytes,
            "unsupported": unsupported,
            "dispatches": stage_dispatches,
            "frame_dispatches": frame_dispatches,
            "total_dispatches": stage_dispatches + frame_dispatches,
            "adapter": self.adapter_info,
            "lowering_order": "postorder",
            "order": "left-right-root",
            "bytes_emitted": status == "ok",
            "module_framed": status == "ok",
            "module": module,
            "module_size": len(module) if module is not None else 0,
            "module_sha256": hashlib.sha256(module).hexdigest() if module is not None else None,
            "gpu_computed": gpu_computed,
            "cpu_computed": cpu_computed,
            "reverse_functions": bool(reverse_functions),
        }


def _decode_prefix(prefix: np.ndarray) -> Any:
    """Encode the GPU prefix-order IR stream as nested contract lists.

    This is serialization only: node order, semantic ids, type ids, values and
    child relations were all decided by the GPU kernels.
    """
    frames: list[list[Any]] = []
    root: Any = None
    n = len(prefix)
    i = 0
    while i < n:
        kind, sem, ty, val = (int(v) for v in prefix[i][:4])
        i += 1
        if kind == 0:
            obj: Any = ["lit", ty, val]
            arity = 0
        elif kind == 1:
            obj = ["arg", ty, val]
            arity = 0
        elif kind == 2:
            obj = [sem, ty]
            arity = 2
        else:  # pragma: no cover - defensive
            raise RuntimeError(f"unknown GPU IR node kind {kind}")
        if frames:
            frames[-1][0].append(obj)
            frames[-1][1] -= 1
        else:
            root = obj
        if arity:
            frames.append([obj, arity])
        else:
            while frames and frames[-1][1] == 0:
                frames.pop()
    if frames or i != n:  # pragma: no cover - defensive
        raise RuntimeError("malformed GPU prefix IR stream")
    return root


_ENGINES: dict[tuple[Any, ...], Engine] = {}


def get_engine(rules: dict, *, context: Any = None, require_hardware: bool = False) -> Engine:
    ops, types = _validate_rules(rules)
    if context is not None:
        context.ensure_alive()
        key = ("ctx", context.context_id, ops, types)
        engine = _ENGINES.get(key)
        if engine is None or engine.context._destroyed:
            engine = Engine(ops, types, context=context, require_hardware=require_hardware)
            _ENGINES[key] = engine
        return engine
    key = ("default", bool(require_hardware), ops, types)
    engine = _ENGINES.get(key)
    if engine is None or engine.context._destroyed:
        engine = Engine(ops, types, require_hardware=require_hardware)
        _ENGINES[key] = engine
    return engine


def analyze_detailed(
    source: str,
    rules: dict,
    *,
    profile: bool = False,
    reverse_functions: bool = False,
    include_wasm_plan: bool = False,
) -> dict:
    """Like :func:`analyze` but with depths, parent links and timings."""
    return get_engine(rules).analyze_detailed(
        source,
        profile=profile,
        reverse_functions=reverse_functions,
        include_wasm_plan=include_wasm_plan,
    )


def analyze(source: str, rules: dict) -> dict:
    """Compile one fool source document on the GPU.

    Returns exactly the CONTRACT.md 1.0 shape: ``tokens``, ``ir``,
    ``diagnostics``.
    """
    detailed = get_engine(rules).analyze_detailed(source, profile=False, include_details=False)
    return {"tokens": detailed["tokens"], "ir": detailed["ir"], "diagnostics": detailed["diagnostics"]}


def wasm_plan(source: str, rules: dict, *, reverse_functions: bool = False) -> dict:
    """Return the GPU Wasm plan and module for one fool source document.

    The GPU places the prefix IR in deterministic left-to-right postorder,
    lowers each postorder slot to ``{opcode, imm, length, offset, state,
    prefix_slot, bytes}``, computes the exclusive byte offsets, per-function
    ``body_size`` / ``byte_base`` and the actual instruction bytes (opcode,
    SLEB/ULEB continuation bytes).  The complete Wasm module frame (magic and
    version, type/memory sections, section headers with ULEB payload lengths
    and vector counts, function-section entries, export names, locals
    ``0x00``, ``end`` ``0x0B`` and the final module bytes) is then written by
    the ``wasm_frame_*`` GPU kernels; the host only reads the module buffer
    back.  ``gpu_computed`` / ``cpu_computed`` record the split.

    Returned keys: ``status``, ``functions``, ``total_bytes``, ``unsupported``,
    ``dispatches`` (lowering dispatches), ``frame_dispatches`` (module-framing
    dispatches), ``total_dispatches`` (both), ``adapter``, ``lowering_order``
    (``"postorder"``),
    ``order`` (``"left-right-root"``), ``bytes_emitted``, ``module_framed``,
    ``module`` (``bytes`` when status is ``"ok"``, else ``None``),
    ``module_size``, ``module_sha256``, ``gpu_computed``, ``cpu_computed`` and
    ``reverse_functions``.

    ``status`` is:

    * ``"ok"``          -- diagnostic-free document, every node lowered;
    * ``"empty"``       -- empty/whitespace-only document, no functions;
    * ``"rejected"``    -- the GPU reported diagnostics, so there is no IR;
    * ``"unsupported"`` -- an IR node's semantic ID/type is outside the Wasm
                          contract subset; see ``unsupported``; no bytes and
                          no module are claimed.

    ``reverse_functions=True`` additionally runs the upstream parse/emit_ir/
    typecheck and the new place/lower/offset/totals/bytes kernels with
    reversed invocation mapping for order-independence auditing; the returned
    values must be equal.
    """
    detailed = get_engine(rules).analyze_detailed(
        source,
        profile=False,
        include_details=False,
        reverse_functions=reverse_functions,
        include_wasm_plan=True,
    )
    return detailed["wasm_plan"]


def wasm_module(source: str, rules: dict, *, reverse_functions: bool = False) -> bytes:
    """Return the Wasm module bytes for a diagnostic-free fool document.

    Raises ``ValueError`` when the plan status is not ``"ok"`` (empty,
    rejected or unsupported input).
    """
    plan = wasm_plan(source, rules, reverse_functions=reverse_functions)
    if plan["status"] != "ok" or plan["module"] is None:
        raise ValueError(f"no Wasm module for status {plan['status']!r}")
    return plan["module"]


def control_ir(source: str, rules: dict) -> dict:
    """Draft 11 GPU control-flow frontend (see docs/DRAFT11-GPU-CONTROL-IR.md)."""
    return get_engine(rules).control_ir(source)


def adapter_summary() -> dict:
    """Return information about the adapter wgpu selects; needs no rule table."""
    adapter = wgpu.gpu.request_adapter_sync(power_preference="high-performance")
    if adapter is None:
        raise GPUUnavailableError("no WebGPU adapter is available")
    return dict(adapter.info)
