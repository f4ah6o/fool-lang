#!/usr/bin/env python3
"""Draft 17/18: Automated localhost server + Playwright Chromium WebGPU verifier.

Starts an ephemeral localhost HTTP server serving:
  - `/`                 : qa/draft17_browser/index.html
  - `/harness.mjs`      : qa/draft17_browser/harness.mjs
  - `/compiler_gpu.mjs` : qa/draft17_browser/compiler_gpu.mjs
  - `/wgsl_bundle.json` : static SSOT WGSL bundle from gpu/compiler/browser_bundle.py
  - `/api/wgsl`         : WGSL shaders exported directly from gpu/compiler/wgsl.py
  - `/api/cases`        : scaling test inputs from 1-fn up to 203-fn compiler_source()
  - `/api/compile`      : server_reference host-assisted fool-lang -> Wasm compilation
  - `/api/saved-g0`     : saved G0 Wasm artifact (explicitly labeled saved_replay)

Offline Full Browser WebGPU Compilation (Draft 18 PR 2):
  1. Loads static assets (`/`, `/harness.mjs`, `/compiler_gpu.mjs`, `/wgsl_bundle.json`)
     with Service Workers blocked (`service_workers="block"`).
  2. Installs `page.route("**/*", route => route.abort())` to block ALL network
     traffic and records every attempted request.
  3. Runs `window.runOfflineFullCompileVerification(...)` with fresh dynamically
     generated unseen numbers and function names (constants, branches, loops,
     calls, arrays, syntax error), input-edit mutation, 2x determinism,
     GPU-output-corruption negative test, and the unmodified scaling ladder
     `1 -> 8 -> 16 -> 67 -> 72 -> 116 -> 203` (`bootstrap.compiler_source()`).
  4. Asserts 0 network requests occurred during offline compilation.
  5. Independently verifies browser-generated 203-fn `G0`:
     - `browser_g0_self_exec`  : compiles and runs an unseen child program via host10.mjs
     - `browser_g0_fixed_point`: runs `G0 -> G1 -> G2 -> G3` vs fresh CPU `Stage2/Stage3`

Modes reported independently:
  - `static_audit`
  - `browser_tokenize`
  - `browser_full_compile`
  - `browser_g0_self_exec`
  - `browser_g0_fixed_point`
  - `physical_gpu`
  - `software_webgpu`
  - `saved_replay`
  - `server_reference`

Exit codes (strict, fail-closed):
  - 0  : all required modes explicitly PASS
  - 1  : any required mode FAIL (FAIL takes precedence over UNAVAILABLE)
  - 77 : no required mode FAIL, at least one required mode UNAVAILABLE
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import lzma
import random
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bootstrap
from gpu.compiler import browser_bundle, wgsl as compiler_wgsl
from qa.draft17_native_gpu import evaluate_fixedpoint, extract_ladder_sources

BROWSER_DIR = ROOT / "qa" / "draft17_browser"
SAVED_G0_PATH = ROOT / "gpu" / "compiler" / "results" / "draft15-gpu-compiler.wasm.json"
BROWSER_SMOKE_PATH = ROOT / "qa" / "browser_smoke.mjs"
HOST10_PATH = ROOT / "bootstrap" / "host10.mjs"

ALL_MODES = (
    "static_audit",
    "browser_tokenize",
    "browser_full_compile",
    "browser_g0_self_exec",
    "browser_g0_fixed_point",
    "browser_g0_inpage_exec",
    "browser_g0_inpage_fixed_point",
    "browser_gpu_optimization",
    "physical_gpu",
    "software_webgpu",
    "saved_replay",
    "server_reference",
)
DEFAULT_REQUIRED_MODES = (
    "static_audit",
    "browser_tokenize",
    "browser_full_compile",
    "saved_replay",
    "server_reference",
)
VALID_STATUSES = ("PASS", "FAIL", "UNAVAILABLE")
LADDER_RUNGS_FULL = (1, 8, 16, 67, 72, 116, 203)
OFFLINE_LOAD_ALLOWLIST = (
    "/",
    "/index.html",
    "/harness.mjs",
    "/compiler_gpu.mjs",
    "/inpage_g0_runner.mjs",
    "/wgsl_bundle.json",
    "/favicon.ico",
)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_WASM_VALTYPE_NAMES = {
    0x7F: "i32",
    0x7E: "i64",
    0x7D: "f32",
    0x7C: "f64",
}
_WASM_EXPORT_KINDS = {
    0x00: "func",
    0x01: "table",
    0x02: "memory",
    0x03: "global",
}
COMPILER_ABI_V2_SIGNATURES: dict[str, tuple[list[str], list[str]]] = {
    "compile_v2": (["i32", "i32", "i32", "i32", "i32", "i32"], ["i32"]),
    "scratch_required": (["i32"], ["i32"]),
    "workspace_required": (["i32"], ["i32"]),
    "result_len": (["i32"], ["i32"]),
    "result_error": (["i32"], ["i32"]),
    "result_position": (["i32"], ["i32"]),
}
COMPILER_ABI_V1_SIGNATURE: tuple[list[str], list[str]] = (
    ["i32", "i32", "i32", "i32"],
    ["i32"],
)
_SSOT_BUNDLE_CACHE: dict[str, Any] | None = None
_COMPILER_SOURCE_BYTES_CACHE: bytes | None = None


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_hex64(val: Any) -> bool:
    return isinstance(val, str) and bool(_HEX64_RE.match(val))


def _is_pos_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val > 0


def _get_ssot_bundle() -> dict[str, Any]:
    global _SSOT_BUNDLE_CACHE
    if _SSOT_BUNDLE_CACHE is None:
        _SSOT_BUNDLE_CACHE = browser_bundle.build_browser_bundle()
    return _SSOT_BUNDLE_CACHE


def _get_compiler_source_bytes() -> bytes:
    global _COMPILER_SOURCE_BYTES_CACHE
    if _COMPILER_SOURCE_BYTES_CACHE is None:
        _COMPILER_SOURCE_BYTES_CACHE = bootstrap.compiler_source().encode("utf-8")
    return _COMPILER_SOURCE_BYTES_CACHE


def _read_uleb128(data: bytes, pos: int, end: int) -> tuple[int, int]:
    result = 0
    shift = 0
    for _ in range(5):
        if pos >= end:
            raise ValueError("truncated uleb128")
        b = data[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if (b & 0x80) == 0:
            return result, pos
        shift += 7
    raise ValueError("uleb128 overflow")


def _read_wasm_name(data: bytes, pos: int, end: int) -> tuple[str, int]:
    n, pos = _read_uleb128(data, pos, end)
    if pos + n > end:
        raise ValueError("truncated wasm name")
    raw = data[pos : pos + n]
    try:
        return raw.decode("utf-8"), pos + n
    except UnicodeDecodeError as exc:
        raise ValueError(f"invalid UTF-8 in wasm name: {exc}") from exc


def inspect_wasm_module_bytes(
    wasm_bytes: bytes,
    require_compiler_abi_v2: bool = False,
    run_wasm_validate: bool = True,
) -> dict[str, Any]:
    """Independently parse and validate Wasm 1.0 binary structure and compiler ABI v2."""
    errors: list[str] = []
    info: dict[str, Any] = {
        "ok": False,
        "byte_length": len(wasm_bytes) if isinstance(wasm_bytes, (bytes, bytearray)) else 0,
        "import_count": 0,
        "memory_count": 0,
        "defined_function_count": 0,
        "code_body_count": 0,
        "export_count": 0,
        "function_export_count": 0,
        "has_memory_export": False,
        "exported_functions": {},
        "wasm_validate": None,
        "errors": errors,
    }
    if not isinstance(wasm_bytes, (bytes, bytearray)) or len(wasm_bytes) < 8:
        errors.append("wasm binary is empty or shorter than 8-byte header")
        return info
    data = bytes(wasm_bytes)
    if data[:4] != b"\x00asm":
        errors.append(f"invalid wasm magic: {data[:4]!r}")
        return info
    if data[4:8] != b"\x01\x00\x00\x00":
        errors.append(f"unsupported wasm version: {data[4:8]!r}")
        return info

    pos = 8
    total_len = len(data)
    last_sec_id = 0
    types: list[tuple[list[str], list[str]]] = []
    func_type_indices: list[int] = []
    exports_raw: list[tuple[str, str, int]] = []
    seen_export_names: set[str] = set()

    try:
        while pos < total_len:
            sec_id = data[pos]
            pos += 1
            if sec_id > 12:
                raise ValueError(f"invalid wasm section id {sec_id}")
            if sec_id != 0:
                if sec_id <= last_sec_id:
                    raise ValueError(
                        f"out-of-order or duplicate wasm section id {sec_id} after {last_sec_id}"
                    )
                last_sec_id = sec_id
            sec_size, pos = _read_uleb128(data, pos, total_len)
            sec_end = pos + sec_size
            if sec_end > total_len:
                raise ValueError(f"section {sec_id} extends past end of binary")

            if sec_id == 1:  # Type section
                count, cur = _read_uleb128(data, pos, sec_end)
                for _ in range(count):
                    if cur >= sec_end or data[cur] != 0x60:
                        raise ValueError("expected functype tag 0x60 in type section")
                    cur += 1
                    p_cnt, cur = _read_uleb128(data, cur, sec_end)
                    if cur + p_cnt > sec_end:
                        raise ValueError("truncated param types")
                    params: list[str] = []
                    for b in data[cur : cur + p_cnt]:
                        if b not in _WASM_VALTYPE_NAMES:
                            raise ValueError(f"unknown valtype 0x{b:02x}")
                        params.append(_WASM_VALTYPE_NAMES[b])
                    cur += p_cnt
                    r_cnt, cur = _read_uleb128(data, cur, sec_end)
                    if cur + r_cnt > sec_end:
                        raise ValueError("truncated result types")
                    results: list[str] = []
                    for b in data[cur : cur + r_cnt]:
                        if b not in _WASM_VALTYPE_NAMES:
                            raise ValueError(f"unknown valtype 0x{b:02x}")
                        results.append(_WASM_VALTYPE_NAMES[b])
                    cur += r_cnt
                    types.append((params, results))
                if cur != sec_end:
                    raise ValueError("trailing bytes in type section")
            elif sec_id == 2:  # Import section
                count, cur = _read_uleb128(data, pos, sec_end)
                info["import_count"] = count
            elif sec_id == 3:  # Function section
                count, cur = _read_uleb128(data, pos, sec_end)
                for _ in range(count):
                    t_idx, cur = _read_uleb128(data, cur, sec_end)
                    if t_idx >= len(types):
                        raise ValueError(f"function type index {t_idx} out of range ({len(types)})")
                    func_type_indices.append(t_idx)
                if cur != sec_end:
                    raise ValueError("trailing bytes in function section")
            elif sec_id == 5:  # Memory section
                count, cur = _read_uleb128(data, pos, sec_end)
                info["memory_count"] = count
            elif sec_id == 7:  # Export section
                count, cur = _read_uleb128(data, pos, sec_end)
                for _ in range(count):
                    name, cur = _read_wasm_name(data, cur, sec_end)
                    if cur >= sec_end:
                        raise ValueError("truncated export kind")
                    kind_b = data[cur]
                    cur += 1
                    if kind_b not in _WASM_EXPORT_KINDS:
                        raise ValueError(f"invalid export kind 0x{kind_b:02x}")
                    kind_name = _WASM_EXPORT_KINDS[kind_b]
                    idx, cur = _read_uleb128(data, cur, sec_end)
                    if name in seen_export_names:
                        raise ValueError(f"duplicate export name {name!r}")
                    seen_export_names.add(name)
                    exports_raw.append((name, kind_name, idx))
                if cur != sec_end:
                    raise ValueError("trailing bytes in export section")
            elif sec_id == 10:  # Code section
                count, cur = _read_uleb128(data, pos, sec_end)
                info["code_body_count"] = count
                for _ in range(count):
                    body_size, cur = _read_uleb128(data, cur, sec_end)
                    if cur + body_size > sec_end:
                        raise ValueError("truncated code body")
                    if body_size == 0 or data[cur + body_size - 1] != 0x0B:
                        raise ValueError("code body missing trailing 0x0b end opcode")
                    cur += body_size
                if cur != sec_end:
                    raise ValueError("trailing bytes in code section")

            pos = sec_end
    except ValueError as exc:
        errors.append(f"wasm binary parse error: {exc}")
        return info

    info["defined_function_count"] = len(func_type_indices)
    info["export_count"] = len(exports_raw)
    if info["defined_function_count"] != info["code_body_count"]:
        errors.append(
            f"function count ({info['defined_function_count']}) != code body count ({info['code_body_count']})"
        )

    exported_funcs: dict[str, dict[str, Any]] = {}
    for name, kind_name, idx in exports_raw:
        if kind_name == "memory" and name == "memory":
            info["has_memory_export"] = True
        elif kind_name == "func":
            if info["import_count"] == 0:
                if idx >= len(func_type_indices):
                    errors.append(f"exported function {name!r} index {idx} out of range")
                    continue
                params, results = types[func_type_indices[idx]]
                exported_funcs[name] = {"params": params, "results": results}
            else:
                exported_funcs[name] = {"params": None, "results": None}

    info["exported_functions"] = exported_funcs
    info["function_export_count"] = len(exported_funcs)

    if require_compiler_abi_v2:
        if info["import_count"] != 0:
            errors.append(f"compiler G0 must have 0 imports, found {info['import_count']}")
        if not info["has_memory_export"]:
            errors.append("compiler G0 missing exported linear 'memory'")
        if info["defined_function_count"] != 203:
            errors.append(
                f"compiler G0 defined_function_count={info['defined_function_count']} (expected 203)"
            )
        if info["function_export_count"] != 203:
            errors.append(
                f"compiler G0 function_export_count={info['function_export_count']} (expected 203)"
            )
        for fn_name, (exp_params, exp_results) in COMPILER_ABI_V2_SIGNATURES.items():
            sig = exported_funcs.get(fn_name)
            if sig is None:
                errors.append(f"compiler G0 missing required ABI v2 export {fn_name!r}")
            elif sig["params"] != exp_params or sig["results"] != exp_results:
                errors.append(
                    f"compiler G0 export {fn_name!r} signature mismatch: "
                    f"got ({sig['params']})->({sig['results']}), "
                    f"expected ({exp_params})->({exp_results})"
                )
        if "compile" in exported_funcs:
            sig = exported_funcs["compile"]
            exp_p, exp_r = COMPILER_ABI_V1_SIGNATURE
            if sig["params"] != exp_p or sig["results"] != exp_r:
                errors.append(
                    f"compiler G0 export 'compile' signature mismatch: "
                    f"got ({sig['params']})->({sig['results']}), expected ({exp_p})->({exp_r})"
                )

    if run_wasm_validate and shutil.which("wasm-validate"):
        with tempfile.TemporaryDirectory(prefix="fool-wasm-val-") as td:
            p = Path(td) / "mod.wasm"
            p.write_bytes(data)
            vp = subprocess.run(
                ["wasm-validate", str(p)],
                capture_output=True,
                text=True,
                check=False,
            )
            info["wasm_validate"] = vp.returncode == 0
            if vp.returncode != 0:
                errors.append(f"wasm-validate rejected binary: {vp.stderr.strip()}")

    info["ok"] = len(errors) == 0
    return info


def export_wgsl_shaders() -> dict[str, Any]:
    """Export real WGSL shader sources directly from gpu/compiler/wgsl.py."""
    shader_map = {
        "tokenize": compiler_wgsl.tokenize_shader(),
        "scan_u32_1": compiler_wgsl.scan_u32_shader(1),
        "scatter_tokens": compiler_wgsl.scatter_tokens_shader(),
        "depth_finalize": compiler_wgsl.depth_finalize_shader(),
        "mark_fn": compiler_wgsl.mark_fn_shader(),
        "init_brace": compiler_wgsl.init_brace_shader(),
        "scatter_fn": compiler_wgsl.scatter_fn_shader(),
        "parser": compiler_wgsl.parser_shader(False),
        "emit_ir": compiler_wgsl.emit_ir_shader(False),
        "typecheck": compiler_wgsl.typecheck_shader(False),
        "control_flow": compiler_wgsl.control_flow_shader(),
    }
    shaders: dict[str, Any] = {}
    for name, code in shader_map.items():
        raw = code.encode("utf-8")
        shaders[name] = {
            "source_module": "gpu/compiler/wgsl.py",
            "bytes": len(raw),
            "sha256": _sha256(raw),
            "code": code,
        }
    return {
        "source_module": "gpu/compiler/wgsl.py",
        "shader_count": len(shaders),
        "shaders": shaders,
    }


def _make_chain_source(n: int) -> str:
    lines = ["fn f0(x: u32) -> u32 {\n  return x + 1\n}"]
    for i in range(1, n):
        lines.append(f"fn f{i}(x: u32) -> u32 {{\n  return f{i - 1}(x) + 1\n}}")
    return "\n\n".join(lines) + "\n"


def build_test_cases() -> dict[str, Any]:
    """Build scaling test inputs for tokenize/server_reference checks."""
    compiler_src = bootstrap.compiler_source()
    cases = [
        {
            "id": "small_1fn",
            "fn_count": 1,
            "source": "fn add(a: u32, b: u32) -> u32 {\n  return a + b\n}\n",
            "invoke": {"fn": "add", "args": [20, 22], "expected": 42},
        },
        {
            "id": "small_2fn",
            "fn_count": 2,
            "source": "fn inc(x: u32) -> u32 {\n  return x + 1\n}\n\nfn main(x: u32) -> u32 {\n  return inc(inc(x))\n}\n",
            "invoke": {"fn": "main", "args": [10], "expected": 12},
        },
        {
            "id": "medium_8fn",
            "fn_count": 8,
            "source": _make_chain_source(8),
            "invoke": {"fn": "f7", "args": [5], "expected": 13},
        },
        {
            "id": "medium_16fn",
            "fn_count": 16,
            "source": _make_chain_source(16),
            "invoke": {"fn": "f15", "args": [3], "expected": 19},
        },
        {
            "id": "compiler_203fn",
            "fn_count": 203,
            "source": compiler_src,
            "invoke": None,
        },
    ]
    return {"case_count": len(cases), "cases": cases}


def build_inpage_differential_cases(seed: int = 20261226) -> list[dict[str, Any]]:
    """Build fixed-seed + runtime-tagged differential test cases for in-page G0."""
    rng = random.Random(seed)
    tag = secrets.token_hex(3)
    k1 = rng.randint(5, 37)
    k2 = rng.randint(11, 79)
    rt_a = 3 + secrets.randbelow(41)
    rt_b = 7 + secrets.randbelow(83)

    cases: list[dict[str, Any]] = [
        # 1. Constants & arithmetic (fixed seed + runtime constant)
        {
            "id": "diff_const_arith",
            "category": "constants",
            "expect_status": 0,
            "source": f"fn dconst_{tag}(x: u32) -> u32 {{\n  return (x + {k1}) * {rt_a} + {rt_b}\n}}\n",
            "invokes": [
                {"fn": f"dconst_{tag}", "args": [0], "expected": ((0 + k1) * rt_a + rt_b) & 0xFFFFFFFF},
                {"fn": f"dconst_{tag}", "args": [k2], "expected": ((k2 + k1) * rt_a + rt_b) & 0xFFFFFFFF},
            ],
        },
        # 2. Branches
        {
            "id": "diff_branch",
            "category": "branches",
            "expect_status": 0,
            "source": (
                f"fn dbranch_{tag}(x: u32) -> u32 {{\n"
                f"  if x <= {k1} {{\n"
                f"    return x + {k2}\n"
                f"  }} else {{\n"
                f"    return x * 2 + 1\n"
                f"  }}\n"
                f"}}\n"
            ),
            "invokes": [
                {"fn": f"dbranch_{tag}", "args": [k1], "expected": (k1 + k2) & 0xFFFFFFFF},
                {"fn": f"dbranch_{tag}", "args": [k1 + 5], "expected": ((k1 + 5) * 2 + 1) & 0xFFFFFFFF},
            ],
        },
        # 3. Loops
        {
            "id": "diff_loop",
            "category": "loops",
            "expect_status": 0,
            "source": (
                f"fn dloop_{tag}(n: u32) -> u32 {{\n"
                f"  let s: u32 = {rt_a}\n"
                f"  for i in 0..n {{\n"
                f"    s = s + i * 3 + 1\n"
                f"  }}\n"
                f"  return s\n"
                f"}}\n"
            ),
            "invokes": [
                {"fn": f"dloop_{tag}", "args": [0], "expected": rt_a & 0xFFFFFFFF},
                {"fn": f"dloop_{tag}", "args": [6], "expected": (rt_a + sum(i * 3 + 1 for i in range(6))) & 0xFFFFFFFF},
            ],
        },
        # 4. Arrays ([u32] + len)
        {
            "id": "diff_array",
            "category": "arrays",
            "expect_status": 0,
            "source": (
                f"fn darr_{tag}(a: [u32], idx: u32) -> u32 {{\n"
                f"  return a[idx] + len(a) * {k1}\n"
                f"}}\n"
            ),
            "invokes": [
                {
                    "fn": f"darr_{tag}",
                    "args": [0, 3, 2],
                    "mem_u32": {"offset": 0, "values": [10, 20, 30]},
                    "expected": (30 + 3 * k1) & 0xFFFFFFFF,
                }
            ],
        },
        # 5. Calls
        {
            "id": "diff_calls",
            "category": "calls",
            "expect_status": 0,
            "source": (
                f"fn dleaf_{tag}(v: u32) -> u32 {{\n"
                f"  return v * 2 + {k1}\n"
                f"}}\n\n"
                f"fn dcaller_{tag}(x: u32) -> u32 {{\n"
                f"  return dleaf_{tag}(x + 1) + dleaf_{tag}(x)\n"
                f"}}\n"
            ),
            "invokes": [
                {"fn": f"dcaller_{tag}", "args": [9], "expected": ((10 * 2 + k1) + (9 * 2 + k1)) & 0xFFFFFFFF},
            ],
        },
        # 6. Integer boundaries & wraparound (0, 1, 2147483647, 2147483648, 4294967295)
        {
            "id": "diff_int_boundaries",
            "category": "integer_boundaries",
            "expect_status": 0,
            "source": (
                f"fn dadd_{tag}(a: u32, b: u32) -> u32 {{\n  return a + b\n}}\n\n"
                f"fn dmul_{tag}(a: u32, b: u32) -> u32 {{\n  return a * b\n}}\n\n"
                f"fn dconsts_{tag}(sel: u32) -> u32 {{\n"
                f"  if sel == 0 {{ return 0 }}\n"
                f"  if sel == 1 {{ return 1 }}\n"
                f"  if sel == 2 {{ return 2147483647 }}\n"
                f"  if sel == 3 {{ return 2147483648 }}\n"
                f"  return 4294967295\n"
                f"}}\n"
            ),
            "invokes": [
                {"fn": f"dconsts_{tag}", "args": [0], "expected": 0},
                {"fn": f"dconsts_{tag}", "args": [1], "expected": 1},
                {"fn": f"dconsts_{tag}", "args": [2], "expected": 2147483647},
                {"fn": f"dconsts_{tag}", "args": [3], "expected": 2147483648},
                {"fn": f"dconsts_{tag}", "args": [4], "expected": 4294967295},
                {"fn": f"dadd_{tag}", "args": [4294967295, 1], "expected": 0},
                {"fn": f"dadd_{tag}", "args": [2147483647, 1], "expected": 2147483648},
                {"fn": f"dadd_{tag}", "args": [2147483648, 2147483648], "expected": 0},
                {"fn": f"dmul_{tag}", "args": [4294967295, 2], "expected": 4294967294},
                {"fn": f"dmul_{tag}", "args": [65536, 65536], "expected": 0},
            ],
        },
        # 7. Shifts (0, 1, 31, 32, 33 — Wasm i32.shl/shr_u masks shift count mod 32)
        {
            "id": "diff_shifts",
            "category": "integer_shifts",
            "expect_status": 0,
            "source": (
                f"fn dshl_{tag}(x: u32, s: u32) -> u32 {{\n  return x << s\n}}\n\n"
                f"fn dshr_{tag}(x: u32, s: u32) -> u32 {{\n  return x >> s\n}}\n"
            ),
            "invokes": [
                {"fn": f"dshl_{tag}", "args": [1, 0], "expected": 1},
                {"fn": f"dshl_{tag}", "args": [1, 1], "expected": 2},
                {"fn": f"dshl_{tag}", "args": [1, 31], "expected": 2147483648},
                {"fn": f"dshl_{tag}", "args": [1, 32], "expected": 1},
                {"fn": f"dshl_{tag}", "args": [1, 33], "expected": 2},
                {"fn": f"dshr_{tag}", "args": [2147483648, 0], "expected": 2147483648},
                {"fn": f"dshr_{tag}", "args": [2147483648, 1], "expected": 1073741824},
                {"fn": f"dshr_{tag}", "args": [2147483648, 31], "expected": 1},
                {"fn": f"dshr_{tag}", "args": [2147483648, 32], "expected": 2147483648},
                {"fn": f"dshr_{tag}", "args": [2147483648, 33], "expected": 1073741824},
            ],
        },
        # 8..14. Diagnostics 1..7
        {
            "id": "diff_diag_1_syntax",
            "category": "diagnostics",
            "expect_status": 2,
            "expected_error": 1,
            "source": f"fn dsyn_{tag}(x: u32) -> u32 {{\n  return x +\n}}\n",
        },
        {
            "id": "diff_diag_2_type",
            "category": "diagnostics",
            "expect_status": 2,
            "expected_error": 2,
            "source": f"fn dtype_{tag}(x: u32) -> u32 {{\n  return x < 1\n}}\n",
        },
        {
            "id": "diff_diag_3_name",
            "category": "diagnostics",
            "expect_status": 2,
            "expected_error": 3,
            "source": f"fn dname_{tag}(x: u32) -> u32 {{\n  return unknown_{tag}\n}}\n",
        },
        {
            "id": "diff_diag_4_integer_range",
            "category": "diagnostics",
            "expect_status": 2,
            "expected_error": 4,
            "source": f"fn dint_{tag}(x: u32) -> u32 {{\n  return 4294967296\n}}\n",
        },
        {
            "id": "diff_diag_5_duplicate",
            "category": "diagnostics",
            "expect_status": 2,
            "expected_error": 5,
            "source": f"fn ddup_{tag}(x: u32) -> u32 {{\n  return x\n}}\nfn ddup_{tag}(x: u32) -> u32 {{\n  return x + 1\n}}\n",
        },
        {
            "id": "diff_diag_6_control_flow",
            "category": "diagnostics",
            "expect_status": 2,
            "expected_error": 6,
            "source": f"fn dcf_{tag}(x: u32) -> u32 {{\n  if x > 0 {{\n    return 1\n  }}\n}}\n",
        },
        {
            "id": "diff_diag_7_read_only",
            "category": "diagnostics",
            "expect_status": 2,
            "expected_error": 7,
            "source": f"fn dro_{tag}(x: u32) -> u32 {{\n  x = 1\n  return x\n}}\n",
        },
    ]
    return cases


def build_offline_full_compile_payload() -> dict[str, Any]:
    """Build fresh dynamic unseen inputs and the full 1..203 scaling ladder.

    Every dynamic case uses freshly sampled random constants and function-name
    suffixes so no precomputed table or cached Wasm could ever satisfy them.
    """
    tag = secrets.token_hex(3)
    a = 3 + secrets.randbelow(40)
    b = 7 + secrets.randbelow(90)
    x0 = 5 + secrets.randbelow(50)

    # 1. Dynamic constants & arithmetic
    fn_const = f"calc_{tag}"
    case_const = {
        "id": "dyn_const",
        "category": "constants",
        "source": f"fn {fn_const}(x: u32) -> u32 {{\n  return x * {a} + {b}\n}}\n",
        "invokes": [
            {"fn": fn_const, "args": [x0], "expected": (x0 * a + b) & 0xFFFFFFFF}
        ],
    }

    # 2. Dynamic branches (if/else)
    fn_branch = f"choose_{tag}"
    thresh = 10 + secrets.randbelow(30)
    b_lo = 11 + secrets.randbelow(50)
    b_hi = 3 + secrets.randbelow(9)
    x_lo = thresh - 3
    x_hi = thresh + 4
    case_branch = {
        "id": "dyn_branch",
        "category": "branches",
        "source": (
            f"fn {fn_branch}(x: u32) -> u32 {{\n"
            f"  if x < {thresh} {{\n"
            f"    return x + {b_lo}\n"
            f"  }} else {{\n"
            f"    return x * {b_hi}\n"
            f"  }}\n"
            f"}}\n"
        ),
        "invokes": [
            {"fn": fn_branch, "args": [x_lo], "expected": (x_lo + b_lo) & 0xFFFFFFFF},
            {"fn": fn_branch, "args": [x_hi], "expected": (x_hi * b_hi) & 0xFFFFFFFF},
        ],
    }

    # 3. Dynamic bounded for loop
    fn_loop = f"sumloop_{tag}"
    init_v = 2 + secrets.randbelow(20)
    step_k = 2 + secrets.randbelow(7)
    n0 = 4 + secrets.randbelow(8)
    expected_loop = (init_v + sum(i * step_k + 1 for i in range(n0))) & 0xFFFFFFFF
    case_loop = {
        "id": "dyn_loop",
        "category": "loops",
        "source": (
            f"fn {fn_loop}(n: u32) -> u32 {{\n"
            f"  let acc: u32 = {init_v}\n"
            f"  for i in 0..n {{\n"
            f"    acc = acc + i * {step_k} + 1\n"
            f"  }}\n"
            f"  return acc\n"
            f"}}\n"
        ),
        "invokes": [{"fn": fn_loop, "args": [n0], "expected": expected_loop}],
    }

    # 4. Dynamic multi-function calls
    fn_callee = f"helper_{tag}"
    fn_caller = f"entry_{tag}"
    c_add = 2 + secrets.randbelow(15)
    d_add = 5 + secrets.randbelow(25)
    expected_call = (((x0 + c_add) * a + b) + d_add) & 0xFFFFFFFF
    case_call = {
        "id": "dyn_call",
        "category": "calls",
        "source": (
            f"fn {fn_callee}(v: u32) -> u32 {{\n"
            f"  return v * {a} + {b}\n"
            f"}}\n\n"
            f"fn {fn_caller}(x: u32) -> u32 {{\n"
            f"  return {fn_callee}(x + {c_add}) + {d_add}\n"
            f"}}\n"
        ),
        "invokes": [{"fn": fn_caller, "args": [x0], "expected": expected_call}],
    }

    # 5. Dynamic array / buffer ([u32]) indexing & len()
    fn_arr = f"pick_{tag}"
    arr_vals = [100 + secrets.randbelow(900) for _ in range(4)]
    arr_idx = secrets.randbelow(4)
    arr_k = 2 + secrets.randbelow(9)
    expected_arr = (arr_vals[arr_idx] + len(arr_vals) * arr_k) & 0xFFFFFFFF
    case_arr = {
        "id": "dyn_array",
        "category": "arrays",
        "source": (
            f"fn {fn_arr}(s: [u32], idx: u32) -> u32 {{\n"
            f"  return s[idx] + len(s) * {arr_k}\n"
            f"}}\n"
        ),
        "invokes": [
            {
                "fn": fn_arr,
                "args": [0, len(arr_vals), arr_idx],
                "mem_u32": {"offset": 0, "values": arr_vals},
                "expected": expected_arr,
            }
        ],
    }

    # 6. Dynamic syntax error (must be rejected cleanly by GPU frontend)
    fn_bad = f"broken_{tag}"
    case_syntax_err = {
        "id": "dyn_syntax_error",
        "category": "syntax_error",
        "expect_rejected": True,
        "source": f"fn {fn_bad}(x: u32) -> u32 {{\n  return x +\n}}\n",
    }

    # Input-edit mutation pair (same function name, mutated constant)
    fn_mut = f"mut_{tag}"
    m_base = 10 + secrets.randbelow(50)
    m_delta = 1 + secrets.randbelow(19)
    mutation_pair = {
        "base": {
            "id": "offline_mut_base",
            "category": "mutation",
            "source": f"fn {fn_mut}(x: u32) -> u32 {{\n  return x + {m_base}\n}}\n",
            "invokes": [{"fn": fn_mut, "args": [x0], "expected": (x0 + m_base) & 0xFFFFFFFF}],
        },
        "mutated": {
            "id": "offline_mut_changed",
            "category": "mutation",
            "source": f"fn {fn_mut}(x: u32) -> u32 {{\n  return x + {m_base + m_delta}\n}}\n",
            "invokes": [
                {"fn": fn_mut, "args": [x0], "expected": (x0 + m_base + m_delta) & 0xFFFFFFFF}
            ],
        },
    }

    # 2x determinism case & GPU corruption negative case
    fn_det = f"det_{tag}"
    det_case = {
        "id": "offline_determinism",
        "category": "determinism",
        "source": f"fn {fn_det}(x: u32, y: u32) -> u32 {{\n  return (x + {a}) * (y + {b})\n}}\n",
        "invokes": [
            {"fn": fn_det, "args": [x0, 3], "expected": ((x0 + a) * (3 + b)) & 0xFFFFFFFF}
        ],
    }
    corrupt_case = {
        "id": "offline_gpu_corruption",
        "category": "negative_corruption",
        "source": f"fn corrupt_{tag}(x: u32) -> u32 {{\n  return x + {a}\n}}\n",
    }

    # Full unmodified scaling ladder: 1 -> 8 -> 16 -> 67 -> 72 -> 116 -> 203
    fn_r1 = f"rung1_{tag}"
    ladder_cases: list[dict[str, Any]] = [
        {
            "id": "ladder_1fn",
            "rung": 1,
            "category": "ladder",
            "source": f"fn {fn_r1}(a: u32, b: u32) -> u32 {{\n  return a + b * {a}\n}}\n",
            "invokes": [{"fn": fn_r1, "args": [b, x0], "expected": (b + x0 * a) & 0xFFFFFFFF}],
        }
    ]
    for entry in extract_ladder_sources(
        source=bootstrap.compiler_source(), rungs=(8, 16, 67, 72, 116, 203)
    ):
        ladder_cases.append(
            {
                "id": f"ladder_{entry['rung']}fn",
                "rung": entry["rung"],
                "category": "ladder",
                "source": entry["source"],
                "invokes": [],
            }
        )

    return {
        "tag": tag,
        "dynamicCases": [
            case_const,
            case_branch,
            case_loop,
            case_call,
            case_arr,
            case_syntax_err,
        ],
        "mutationPair": mutation_pair,
        "determinismCase": det_case,
        "corruptionCase": corrupt_case,
        "irCorruptionCase": corrupt_case,
        "ladderCases": ladder_cases,
        "inpageSampleSource": f"fn inpage_abi_{tag}(x: u32) -> u32 {{\n  return x * {a} + {b}\n}}\n",
        "inpageDiffCases": build_inpage_differential_cases(seed=20261226),
    }


def load_saved_g0() -> dict[str, Any] | None:
    if not SAVED_G0_PATH.is_file():
        return None
    meta = json.loads(SAVED_G0_PATH.read_text(encoding="utf-8"))
    wasm_bytes = lzma.decompress(base64.b64decode(meta["wasm_lzma_base64"]))
    return {
        "mode": "saved_replay",
        "artifact": str(SAVED_G0_PATH.relative_to(ROOT)),
        "expected_sha256": meta["sha256"],
        "wasm_bytes": len(wasm_bytes),
        "wasm_base64": base64.b64encode(wasm_bytes).decode("ascii"),
    }


def build_chromium_launch_args(
    allow_software_fallback: bool = True,
    require_hardware: bool = False,
) -> list[str]:
    """Build Chromium WebGPU launch arguments.

    When `require_hardware` is True, SwiftShader software fallback flags are
    strictly forbidden.
    """
    args = ["--enable-unsafe-webgpu"]
    if allow_software_fallback and not require_hardware:
        args.extend(["--use-gl=angle", "--use-angle=swiftshader"])
    return args


def make_handler(
    wgsl_payload: dict[str, Any],
    cases_payload: dict[str, Any],
    bundle_bytes: bytes | None = None,
):
    saved_g0 = load_saved_g0()
    static_bundle_bytes = (
        bundle_bytes
        if bundle_bytes is not None
        else browser_bundle.serialize_bundle(browser_bundle.build_browser_bundle()).encode("utf-8")
    )

    class Draft17Handler(http.server.BaseHTTPRequestHandler):
        def _send_bytes(self, status: int, content_type: str, data: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, status: int, obj: Any) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", raw)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/" or path == "/index.html":
                self._send_bytes(
                    200,
                    "text/html; charset=utf-8",
                    (BROWSER_DIR / "index.html").read_bytes(),
                )
            elif path == "/harness.mjs":
                self._send_bytes(
                    200,
                    "application/javascript; charset=utf-8",
                    (BROWSER_DIR / "harness.mjs").read_bytes(),
                )
            elif path == "/compiler_gpu.mjs":
                self._send_bytes(
                    200,
                    "application/javascript; charset=utf-8",
                    (BROWSER_DIR / "compiler_gpu.mjs").read_bytes(),
                )
            elif path == "/inpage_g0_runner.mjs":
                self._send_bytes(
                    200,
                    "application/javascript; charset=utf-8",
                    (BROWSER_DIR / "inpage_g0_runner.mjs").read_bytes(),
                )
            elif path == "/wgsl_bundle.json":
                self._send_bytes(
                    200,
                    "application/json; charset=utf-8",
                    static_bundle_bytes,
                )
            elif path == "/api/wgsl":
                self._send_json(200, wgsl_payload)
            elif path == "/api/cases":
                self._send_json(200, cases_payload)
            elif path == "/api/saved-g0":
                if saved_g0 is None:
                    self._send_json(404, {"error": "saved G0 artifact not found"})
                else:
                    self._send_json(200, saved_g0)
            elif path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
            else:
                self._send_json(404, {"error": f"not found: {self.path}"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if path != "/api/compile":
                self._send_json(404, {"error": f"not found: {self.path}"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            try:
                req = json.loads(body.decode("utf-8"))
                source = req["source"]
                compiler_backend = "seed_c0"
                try:
                    compiled = bootstrap.compile_source(source)
                    if isinstance(compiled, dict):
                        if compiled.get("status") != 0 or not isinstance(
                            compiled.get("binary"), (bytes, bytearray)
                        ):
                            raise ValueError(
                                f"bootstrap.compile_source failed: status={compiled.get('status')} "
                                f"error={compiled.get('error_name')} pos={compiled.get('position')}"
                            )
                        wasm_bytes = bytes(compiled["binary"])
                    else:
                        wasm_bytes = bytes(compiled)
                except RuntimeError as seed_err:
                    if saved_g0 is None:
                        raise seed_err
                    g0_bytes = base64.b64decode(saved_g0["wasm_base64"])
                    with tempfile.TemporaryDirectory(prefix="fool-d18-compile-") as td:
                        td_p = Path(td)
                        g0_p = td_p / "g0.wasm"
                        src_p = td_p / "input.fool"
                        out_p = td_p / "out.wasm"
                        g0_p.write_bytes(g0_bytes)
                        src_p.write_text(source, encoding="utf-8")
                        proc = subprocess.run(
                            [
                                "node",
                                str(HOST10_PATH),
                                "--wasm",
                                str(g0_p),
                                "--source",
                                str(src_p),
                                "--out",
                                str(out_p),
                            ],
                            cwd=str(ROOT),
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        if proc.returncode != 0 or not out_p.is_file():
                            raise RuntimeError(
                                f"G0 host10 compile failed (rc={proc.returncode}): {proc.stderr.strip()}"
                            ) from seed_err
                        wasm_bytes = out_p.read_bytes()
                    compiler_backend = "g0_wasm_host10"
                self._send_json(
                    200,
                    {
                        "mode": "server_reference",
                        "compiler_backend": compiler_backend,
                        "source_sha256": _sha256(source.encode("utf-8")),
                        "wasm_bytes": len(wasm_bytes),
                        "wasm_sha256": _sha256(wasm_bytes),
                        "wasm_base64": base64.b64encode(wasm_bytes).decode("ascii"),
                    },
                )
            except Exception as exc:
                self._send_json(400, {"error": f"{type(exc).__name__}: {exc}"})

        def log_message(self, format: str, *args: Any) -> None:
            return

    return Draft17Handler


def run_static_audit() -> dict[str, Any]:
    """Invoke existing qa/browser_smoke.mjs intact for the static_audit row."""
    node_bin = shutil.which("node")
    if not node_bin:
        return {
            "status": "UNAVAILABLE",
            "reason": "node executable not found on PATH",
        }
    proc = subprocess.run(
        [node_bin, str(BROWSER_SMOKE_PATH)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        parsed = json.loads(proc.stdout)
    except Exception:
        parsed = {"stdout": proc.stdout, "stderr": proc.stderr}
    return {
        "status": "PASS"
        if proc.returncode == 0
        and isinstance(parsed, dict)
        and parsed.get("status") == "PASS"
        else "FAIL",
        "command": f"node {BROWSER_SMOKE_PATH.relative_to(ROOT)}",
        "returncode": proc.returncode,
        "report": parsed,
    }


def _host10_compile(compiler_wasm_path: Path, source_text: str, out_path: Path) -> tuple[bool, float, str]:
    src_path = out_path.with_suffix(".fool")
    src_path.write_text(source_text, encoding="utf-8")
    t0 = time.perf_counter()
    proc = subprocess.run(
        [
            "node",
            str(HOST10_PATH),
            "--wasm",
            str(compiler_wasm_path),
            "--source",
            str(src_path),
            "--out",
            str(out_path),
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    if proc.returncode != 0 or not out_path.is_file():
        return False, elapsed_ms, f"host10 rc={proc.returncode}: {proc.stderr.strip() or proc.stdout.strip()}"
    return True, elapsed_ms, ""


def run_browser_g0_self_exec(g0_bytes: bytes) -> dict[str, Any]:
    """Verify browser-generated 203-fn G0 compiles and executes an unseen child program."""
    node_bin = shutil.which("node")
    if not node_bin:
        return {"status": "UNAVAILABLE", "detail": "node executable not found on PATH"}

    tag = secrets.token_hex(3)
    k1 = 3 + secrets.randbelow(20)
    k2 = 11 + secrets.randbelow(40)
    arg_x = 5 + secrets.randbelow(30)
    fn_name = f"child_{tag}"
    child_src = f"fn {fn_name}(x: u32) -> u32 {{\n  return x * {k1} + {k2}\n}}\n"
    expected = (arg_x * k1 + k2) & 0xFFFFFFFF

    with tempfile.TemporaryDirectory(prefix="fool-d18-g0-child-") as td:
        td_p = Path(td)
        g0_p = td_p / "g0.wasm"
        child_out = td_p / "child.wasm"
        g0_p.write_bytes(g0_bytes)

        ok_compile, compile_ms, err = _host10_compile(g0_p, child_src, child_out)
        if not ok_compile:
            return {
                "status": "FAIL",
                "detail": f"Browser G0 failed to compile child program: {err}",
                "compile_ms": compile_ms,
            }

        child_bytes = child_out.read_bytes()
        wasm_val_ok: bool | None = None
        if shutil.which("wasm-validate"):
            vp = subprocess.run(
                ["wasm-validate", str(child_out)],
                capture_output=True,
                text=True,
                check=False,
            )
            wasm_val_ok = vp.returncode == 0
            if not wasm_val_ok:
                return {
                    "status": "FAIL",
                    "detail": f"wasm-validate rejected child Wasm: {vp.stderr.strip()}",
                }

        run_script = (
            "import fs from 'node:fs';\n"
            "const bytes = fs.readFileSync(process.argv[1]);\n"
            "const { instance } = await WebAssembly.instantiate(bytes, {});\n"
            "const val = instance.exports[process.argv[2]](Number(process.argv[3])) >>> 0;\n"
            "console.log(JSON.stringify({ actual: val }));\n"
        )
        ep = subprocess.run(
            [node_bin, "--input-type=module", "-e", run_script, str(child_out), fn_name, str(arg_x)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        if ep.returncode != 0:
            return {
                "status": "FAIL",
                "detail": f"Node execution of child Wasm failed: {ep.stderr.strip()}",
            }
        actual = int(json.loads(ep.stdout)["actual"])
        ok = actual == expected
        return {
            "status": "PASS" if ok else "FAIL",
            "execution_host": "node_host10",
            "detail": (
                f"Browser-generated 203-fn G0 compiled unseen {fn_name}({arg_x}) -> {actual} (expected {expected})"
                if ok
                else f"Child Wasm returned {actual}, expected {expected}"
            ),
            "g0_sha256": _sha256(g0_bytes),
            "child_fn": fn_name,
            "child_input_sha256": _sha256(child_src.encode("utf-8")),
            "child_wasm_bytes": len(child_bytes),
            "child_wasm_sha256": _sha256(child_bytes),
            "wasm_validate": wasm_val_ok,
            "compile_ms": compile_ms,
            "arg": arg_x,
            "expected": expected,
            "actual": actual,
        }


def run_browser_g0_fixed_point(g0_bytes: bytes) -> dict[str, Any]:
    """Run G0 -> G1 -> G2 -> G3 from browser-generated G0 vs fresh CPU Stage2/Stage3."""
    node_bin = shutil.which("node")
    if not node_bin:
        return {"status": "UNAVAILABLE", "detail": "node executable not found on PATH"}

    src = bootstrap.compiler_source()
    src_bytes = src.encode("utf-8")

    with tempfile.TemporaryDirectory(prefix="fool-d18-g0-fp-") as td:
        td_p = Path(td)
        g0_p = td_p / "g0.wasm"
        g1_p = td_p / "g1.wasm"
        g2_p = td_p / "g2.wasm"
        g3_p = td_p / "g3.wasm"
        g0_p.write_bytes(g0_bytes)

        g0_wasm_validate: bool | None = None
        if shutil.which("wasm-validate"):
            vp = subprocess.run(
                ["wasm-validate", str(g0_p)], capture_output=True, text=True, check=False
            )
            g0_wasm_validate = vp.returncode == 0
            if not g0_wasm_validate:
                return {
                    "status": "FAIL",
                    "detail": f"wasm-validate rejected browser G0: {vp.stderr.strip()}",
                    "g0_wasm_validate": False,
                }

        ok1, t_g1, err1 = _host10_compile(g0_p, src, g1_p)
        if not ok1:
            return {"status": "FAIL", "detail": f"G0 -> G1 failed: {err1}", "g0_to_g1_ms": t_g1}
        ok2, t_g2, err2 = _host10_compile(g1_p, src, g2_p)
        if not ok2:
            return {"status": "FAIL", "detail": f"G1 -> G2 failed: {err2}", "g1_to_g2_ms": t_g2}
        ok3, t_g3, err3 = _host10_compile(g2_p, src, g3_p)
        if not ok3:
            return {"status": "FAIL", "detail": f"G2 -> G3 failed: {err3}", "g2_to_g3_ms": t_g3}

        g1_bytes = g1_p.read_bytes()
        g2_bytes = g2_p.read_bytes()
        g3_bytes = g3_p.read_bytes()
        g_self_fp = g1_bytes == g2_bytes == g3_bytes and len(g1_bytes) > 0

        # Build fresh CPU Stage2/Stage3 baseline if MoonBit is available
        if not shutil.which("moonc") and not shutil.which("moon"):
            return {
                "status": "UNAVAILABLE",
                "detail": (
                    "MoonBit toolchain (moon/moonc) not installed; ran G0->G1->G2->G3 "
                    f"(G1==G2==G3={g_self_fp}, size={len(g1_bytes)}B) but cannot build fresh CPU Stage2/Stage3"
                ),
                "g0_wasm_validate": g0_wasm_validate,
                "g1_eq_g2_eq_g3": g_self_fp,
                "timings_ms": {
                    "g0_to_g1": t_g1,
                    "g1_to_g2": t_g2,
                    "g2_to_g3": t_g3,
                },
                "sizes": {
                    "g0": len(g0_bytes),
                    "g1": len(g1_bytes),
                    "g2": len(g2_bytes),
                    "g3": len(g3_bytes),
                },
                "sha256": {
                    "g0": _sha256(g0_bytes),
                    "g1": _sha256(g1_bytes),
                    "g2": _sha256(g2_bytes),
                    "g3": _sha256(g3_bytes),
                },
            }

        baseline_dir = td_p / "cpu-baseline"
        t_cpu0 = time.perf_counter()
        sp = subprocess.run(
            [sys.executable, "-m", "bootstrap.stage", "--out", str(baseline_dir), "--json"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        t_cpu_ms = round((time.perf_counter() - t_cpu0) * 1000.0, 3)
        if sp.returncode != 0:
            return {
                "status": "FAIL",
                "detail": f"Fresh CPU bootstrap.stage failed (rc={sp.returncode}): {sp.stderr.strip()}",
            }

        c2_bytes = (baseline_dir / "stage2" / "stage2.wasm").read_bytes()
        c3_bytes = (baseline_dir / "stage3" / "stage3.wasm").read_bytes()
        fp = evaluate_fixedpoint(g0_bytes, g1_bytes, g2_bytes, g3_bytes, c2_bytes, c3_bytes)
        return {
            **fp,
            "execution_host": "node_host10",
            "g0_sha256": _sha256(g0_bytes),
            "detail": (
                f"Raw-byte fixed point PASS: G1==G2==G3==C2==C3 ({fp['sizes']['g1']} bytes, sha256={fp['sha256']['g1']}); browser G0={fp['sizes']['g0']} bytes"
                if fp["status"] == "PASS"
                else "Fixed-point byte mismatch between G1/G2/G3 and fresh CPU Stage2/Stage3"
            ),
            "input_bytes": len(src_bytes),
            "input_sha256": _sha256(src_bytes),
            "g0_wasm_validate": g0_wasm_validate,
            "timings_ms": {
                "g0_to_g1": t_g1,
                "g1_to_g2": t_g2,
                "g2_to_g3": t_g3,
                "cpu_stage2_stage3": t_cpu_ms,
            },
        }


def _find_chromium_executable() -> str | None:
    for candidate in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _is_missing_browser_env_error(exc: Exception) -> bool:
    msg = str(exc)
    return (
        "Executable doesn't exist" in msg
        or "Please run the following command to download new browsers" in msg
        or ("Failed to launch" in msg and "No such file or directory" in msg)
    )


def run_playwright_verification(
    url: str,
    allow_software_fallback: bool = True,
    require_hardware: bool = False,
    timeout_ms: int = 300_000,
    offline_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        return {
            "available": False,
            "failure_kind": "unavailable",
            "reason": f"playwright is not importable: {type(exc).__name__}: {exc}",
        }

    executable = _find_chromium_executable()
    launch_args = build_chromium_launch_args(
        allow_software_fallback=allow_software_fallback,
        require_hardware=require_hardware,
    )

    launch_kwargs: dict[str, Any] = {"headless": True, "args": launch_args}
    if executable:
        launch_kwargs["executable_path"] = executable

    target_url = f"{url}?requireHardware=1" if require_hardware else url
    parsed_origin = urlparse(url)
    expected_origin = f"{parsed_origin.scheme}://{parsed_origin.netloc}"
    browser_launched = False
    console_errors: list[str] = []
    page_errors: list[str] = []
    offline_network_requests: list[dict[str, str]] = []
    load_phase_requests: list[dict[str, str]] = []
    disallowed_load_requests: list[dict[str, str]] = []
    probe_network_requests: list[dict[str, str]] = []
    offline_isolation: dict[str, Any] = {
        "service_workers": "blocked",
        "context_isolated": False,
        "route_abort_installed": False,
        "scope": "context_wide",
        "monitored_scopes": ["page", "popups_and_tabs", "workers", "subresources"],
        "unmonitored_scopes": ["browser_internal_gpu_process_ipc"],
        "load_allowlist": list(OFFLINE_LOAD_ALLOWLIST),
        "load_phase_requests": load_phase_requests,
        "disallowed_load_requests": disallowed_load_requests,
        "monitoring_window": {
            "started_before_compile": False,
            "ended_after_compile": False,
        },
        "injected_probe": {
            "url": f"{expected_origin}/api/offline-probe",
            "blocked": False,
            "recorded": False,
            "error": None,
        },
        "compile_network_requests": offline_network_requests,
    }

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(**launch_kwargs)
            browser_launched = True

            # Context 1: PR 1 tokenize + saved_replay + server_reference (online localhost)
            context_online = browser.new_context(service_workers="block")
            page_online = context_online.new_page()
            page_online.set_default_timeout(timeout_ms)
            page_online.on(
                "console",
                lambda msg: console_errors.append(msg.text)
                if msg.type == "error"
                else None,
            )
            page_online.on("pageerror", lambda err: page_errors.append(str(err)))
            page_online.goto(target_url, wait_until="networkidle", timeout=timeout_ms)
            page_online.evaluate("async () => await window.__WGSL_BUNDLE_READY__")

            harness_report = page_online.evaluate(
                "async (opts) => await window.runFullBrowserVerification(opts)",
                {"requireHardware": require_hardware},
            )
            context_online.close()

            # Context 2: Strictly isolated BrowserContext for offline full compilation.
            # Never fetches /api/compile, /api/saved-g0, /api/wgsl, or /api/cases.
            context_offline = browser.new_context(service_workers="block")
            offline_isolation["context_isolated"] = True
            phase_state = {"mode": "load"}

            def _offline_context_route(route: Any) -> None:
                req = route.request
                rec = {
                    "url": req.url,
                    "method": req.method,
                    "resource_type": req.resource_type,
                }
                mode = phase_state["mode"]
                if mode == "load":
                    parsed = urlparse(req.url)
                    req_origin = f"{parsed.scheme}://{parsed.netloc}"
                    if req_origin == expected_origin and parsed.path in OFFLINE_LOAD_ALLOWLIST:
                        load_phase_requests.append(rec)
                        route.continue_()
                    else:
                        disallowed_load_requests.append(rec)
                        route.abort()
                elif mode == "probe":
                    probe_network_requests.append(rec)
                    route.abort()
                else:
                    offline_network_requests.append(rec)
                    route.abort()

            context_offline.route("**/*", _offline_context_route)
            offline_isolation["route_abort_installed"] = True

            page_offline = context_offline.new_page()
            page_offline.set_default_timeout(timeout_ms)
            page_offline.on(
                "console",
                lambda msg: console_errors.append(msg.text)
                if msg.type == "error" and phase_state["mode"] != "probe"
                else None,
            )
            page_offline.on("pageerror", lambda err: page_errors.append(str(err)))
            page_offline.goto(target_url, wait_until="networkidle", timeout=timeout_ms)
            page_offline.evaluate("async () => await window.__WGSL_BUNDLE_READY__")

            # Verify context-wide route abort is active via an injected post-isolation probe
            phase_state["mode"] = "probe"
            probe_res = page_offline.evaluate(
                """async (probeUrl) => {
                  try {
                    const resp = await fetch(probeUrl, { method: 'GET', cache: 'no-store' });
                    return { blocked: false, status: resp.status, error: null };
                  } catch (err) {
                    return { blocked: true, status: null, error: String(err) };
                  }
                }""",
                offline_isolation["injected_probe"]["url"],
            )
            offline_isolation["injected_probe"]["blocked"] = bool(
                isinstance(probe_res, dict) and probe_res.get("blocked") is True
            )
            offline_isolation["injected_probe"]["recorded"] = any(
                r.get("url") == offline_isolation["injected_probe"]["url"]
                for r in probe_network_requests
            )
            offline_isolation["injected_probe"]["error"] = (
                probe_res.get("error") if isinstance(probe_res, dict) else None
            )

            # Switch to compile monitoring window (zero network requests allowed)
            phase_state["mode"] = "compile"
            offline_isolation["monitoring_window"]["started_before_compile"] = True
            payload_to_send = dict(offline_payload or build_offline_full_compile_payload())
            payload_to_send["requireHardware"] = require_hardware

            offline_report = page_offline.evaluate(
                "async (pl) => await window.runOfflineFullCompileVerification(pl)",
                payload_to_send,
            )
            offline_isolation["monitoring_window"]["ended_after_compile"] = True

            context_offline.close()
            browser.close()
            return {
                "available": True,
                "failure_kind": None,
                "executable": executable or "playwright-bundled-chromium",
                "launch_args": launch_args,
                "service_workers": "blocked",
                "console_errors": console_errors,
                "page_errors": page_errors,
                "offline_network_requests": offline_network_requests,
                "offline_isolation": offline_isolation,
                "report": harness_report,
                "offline_full_compile": offline_report,
            }
    except Exception as exc:
        if not browser_launched and _is_missing_browser_env_error(exc):
            return {
                "available": False,
                "failure_kind": "unavailable",
                "executable": executable,
                "launch_args": launch_args,
                "reason": f"Chromium binary unavailable: {type(exc).__name__}: {exc}",
            }
        return {
            "available": True,
            "failure_kind": "runtime_error",
            "executable": executable,
            "launch_args": launch_args,
            "console_errors": console_errors,
            "page_errors": page_errors,
            "offline_network_requests": offline_network_requests,
            "offline_isolation": offline_isolation,
            "runtime_error": f"{type(exc).__name__}: {exc}",
            "report": None,
            "offline_full_compile": None,
        }


def _validate_case_list(
    cases: Any,
    expected_ids: list[str],
    label: str,
    require_tokenize_correctness: bool = False,
    strict_order: bool = False,
) -> tuple[bool, list[str]]:
    errors: list[str] = []
    if not isinstance(cases, list) or len(cases) == 0:
        return False, [f"{label}: empty or non-list case array"]
    seen: set[str] = set()
    actual_ids: list[str] = []
    expected_set = set(expected_ids)
    for idx, item in enumerate(cases):
        if not isinstance(item, dict):
            errors.append(f"{label}[{idx}]: entry is not an object")
            continue
        cid = item.get("id")
        if not isinstance(cid, str) or not cid:
            errors.append(f"{label}[{idx}]: missing case id")
            continue
        if cid in seen:
            errors.append(f"{label}: duplicate case id {cid!r}")
        seen.add(cid)
        actual_ids.append(cid)
        if cid not in expected_set:
            errors.append(f"{label}: unexpected case id {cid!r}")
        if item.get("status") != "PASS":
            errors.append(f"{label}[{cid}]: status={item.get('status')!r} (expected 'PASS')")
        if require_tokenize_correctness:
            if item.get("dispatch_ok") is not True:
                errors.append(f"{label}[{cid}]: dispatch_ok is not True")
            corr = item.get("tokenize_correctness")
            if not isinstance(corr, dict) or corr.get("status") != "PASS":
                errors.append(f"{label}[{cid}]: tokenize_correctness did not PASS")
    missing = [eid for eid in expected_ids if eid not in seen]
    if missing:
        errors.append(f"{label}: missing required case ids {missing}")
    if strict_order and actual_ids != list(expected_ids):
        errors.append(f"{label}: case order mismatch: got {actual_ids}, expected {list(expected_ids)}")
    return len(errors) == 0, errors


def _extract_dispatched_adapter_mode(
    stage_report: Any,
    require_dispatches: bool = True,
) -> tuple[str, list[str]]:
    """Extract verified adapter mode strictly from dispatched_device_evidence."""
    errors: list[str] = []
    if not isinstance(stage_report, dict):
        return "unknown", ["stage report is not an object"]
    ev = stage_report.get("dispatched_device_evidence")
    if not isinstance(ev, dict):
        return "unknown", ["dispatched_device_evidence is missing or not an object"]
    if require_dispatches:
        if not _is_pos_int(ev.get("dispatches_executed")):
            errors.append(
                f"dispatched_device_evidence.dispatches_executed={ev.get('dispatches_executed')!r} (must be > 0)"
            )
        if not _is_pos_int(ev.get("readbacks_executed")):
            errors.append(
                f"dispatched_device_evidence.readbacks_executed={ev.get('readbacks_executed')!r} (must be > 0)"
            )
    if ev.get("device_lost"):
        errors.append(f"dispatched_device_evidence.device_lost={ev.get('device_lost')!r}")
    if ev.get("uncaptured_error_count") not in (0, None):
        errors.append(
            f"dispatched_device_evidence.uncaptured_error_count={ev.get('uncaptured_error_count')!r}"
        )
    cls = ev.get("adapter_classification")
    if not isinstance(cls, dict):
        errors.append("dispatched_device_evidence.adapter_classification missing")
        return "unknown", errors
    mode = cls.get("mode")
    if mode not in ("physical_gpu", "software_webgpu", "unknown"):
        errors.append(f"invalid adapter_classification.mode={mode!r}")
        return "unknown", errors
    return mode, errors


def validate_offline_full_compile(
    offline_report: Any,
    offline_network_requests: list[dict[str, str]] | None,
    expected_dynamic_ids: list[str],
    expected_ladder_rungs: tuple[int, ...] = LADDER_RUNGS_FULL,
    offline_isolation: dict[str, Any] | None = None,
    expected_bundle: dict[str, Any] | None = None,
    expected_compiler_source_bytes: bytes | None = None,
) -> tuple[dict[str, Any], list[str], bytes | None]:
    """Fail-closed validation of offline in-browser full WebGPU compilation."""
    errors: list[str] = []
    if offline_report is None:
        return (
            {
                "status": "UNAVAILABLE",
                "full_browser_compile_implemented": True,
                "detail": "Offline full compile did not run",
            },
            [],
            None,
        )
    if not isinstance(offline_report, dict):
        return (
            {
                "status": "FAIL",
                "full_browser_compile_implemented": True,
                "detail": "offline_full_compile report is not a JSON object",
            },
            ["offline_full_compile report is not a JSON object"],
            None,
        )

    if offline_report.get("available") is not True:
        return (
            {
                "status": "UNAVAILABLE",
                "full_browser_compile_implemented": True,
                "detail": offline_report.get("error") or "WebGPU unavailable for full compile",
            },
            [],
            None,
        )

    # 1. Strict offline network & isolation evidence (never coerce None -> [])
    if not isinstance(offline_network_requests, list):
        errors.append("offline_network_requests is missing or None (must be an explicit list)")
    elif len(offline_network_requests) > 0:
        errors.append(
            f"offline isolation violated: {len(offline_network_requests)} network request(s) attempted during offline compile: {offline_network_requests}"
        )

    if not isinstance(offline_isolation, dict):
        errors.append("offline_isolation evidence is missing or not an object")
    else:
        if offline_isolation.get("service_workers") != "blocked":
            errors.append(
                f"offline_isolation.service_workers={offline_isolation.get('service_workers')!r} (expected 'blocked')"
            )
        if offline_isolation.get("context_isolated") is not True:
            errors.append("offline_isolation.context_isolated is not True")
        if offline_isolation.get("route_abort_installed") is not True:
            errors.append("offline_isolation.route_abort_installed is not True")
        disallowed_load = offline_isolation.get("disallowed_load_requests")
        if not isinstance(disallowed_load, list) or len(disallowed_load) > 0:
            errors.append(
                f"offline_isolation.disallowed_load_requests non-empty or invalid: {disallowed_load!r}"
            )
        mw = offline_isolation.get("monitoring_window")
        if (
            not isinstance(mw, dict)
            or mw.get("started_before_compile") is not True
            or mw.get("ended_after_compile") is not True
        ):
            errors.append("offline_isolation.monitoring_window incomplete")
        probe = offline_isolation.get("injected_probe")
        if (
            not isinstance(probe, dict)
            or probe.get("blocked") is not True
            or probe.get("recorded") is not True
        ):
            errors.append(
                f"offline_isolation.injected_probe did not verify blocked+recorded: {probe!r}"
            )
        comp_reqs = offline_isolation.get("compile_network_requests")
        if not isinstance(comp_reqs, list) or len(comp_reqs) > 0:
            errors.append(
                f"offline_isolation.compile_network_requests non-empty or invalid: {comp_reqs!r}"
            )

    # 2. Runtime & device evidence
    if offline_report.get("error"):
        errors.append(f"offline full compile runtime error: {offline_report['error']}")
    if offline_report.get("device_lost"):
        errors.append(f"offline full compile GPUDevice lost: {offline_report['device_lost']}")
    if offline_report.get("uncaptured_errors"):
        errors.append(
            f"offline full compile uncaptured WebGPU errors: {offline_report['uncaptured_errors']}"
        )
    adapter_mode, ev_errs = _extract_dispatched_adapter_mode(offline_report, require_dispatches=True)
    for err in ev_errs:
        errors.append(f"offline {err}")

    # 3. Exact SSOT core WGSL shader validation (name, ok, error_count, sha256, bytes)
    ssot_bundle = expected_bundle if expected_bundle is not None else _get_ssot_bundle()
    expected_core_shaders = {
        name: spec
        for name, spec in ssot_bundle["shaders"].items()
        if (not name.startswith("scan_u32_") and not name.startswith("scan_i32_"))
        or name in ("scan_u32_1", "scan_i32_1")
    }
    sv = offline_report.get("shader_validation")
    if not isinstance(sv, dict) or sv.get("first_shader_error"):
        errors.append(f"offline shader_validation failed: {sv}")
    else:
        sc = sv.get("shader_compilation")
        if not isinstance(sc, list) or len(sc) == 0:
            errors.append("offline shader_validation.shader_compilation missing or empty")
        else:
            seen_shaders: dict[str, dict[str, Any]] = {}
            for idx, entry in enumerate(sc):
                if not isinstance(entry, dict):
                    errors.append(f"offline shader_compilation[{idx}] is not an object")
                    continue
                sname = entry.get("name")
                if not isinstance(sname, str) or not sname:
                    errors.append(f"offline shader_compilation[{idx}] missing shader name")
                    continue
                if sname in seen_shaders:
                    errors.append(f"offline shader_compilation duplicate shader {sname!r}")
                seen_shaders[sname] = entry
                if entry.get("ok") is not True or entry.get("error_count") != 0:
                    errors.append(f"offline shader {sname!r} failed compilation")
            for req_name, req_spec in expected_core_shaders.items():
                got = seen_shaders.get(req_name)
                if got is None:
                    errors.append(f"offline shader_validation missing SSOT core shader {req_name!r}")
                else:
                    if got.get("sha256") != req_spec["sha256"]:
                        errors.append(
                            f"offline shader {req_name!r} sha256 mismatch with SSOT bundle"
                        )
                    if got.get("bytes") != req_spec["bytes"]:
                        errors.append(
                            f"offline shader {req_name!r} byte length mismatch with SSOT bundle"
                        )

    # 4. Dynamic cases (exact IDs, order, input/output metadata & execution)
    dyn_cases = offline_report.get("dynamic_cases")
    dyn_ok, dyn_errs = _validate_case_list(
        dyn_cases,
        expected_dynamic_ids,
        "offline.dynamic_cases",
        strict_order=True,
    )
    if not dyn_ok:
        errors.extend(dyn_errs)
    if isinstance(dyn_cases, list):
        for item in dyn_cases:
            if not isinstance(item, dict):
                continue
            cid = item.get("id", "?")
            if not _is_pos_int(item.get("input_bytes")) or not _is_hex64(item.get("input_sha256")):
                errors.append(f"offline.dynamic_cases[{cid}]: missing valid input_bytes/input_sha256")
            if item.get("expect_rejected") is True:
                if item.get("compile_status") != "rejected":
                    errors.append(f"offline.dynamic_cases[{cid}]: expected compile_status='rejected'")
                if not isinstance(item.get("diagnostics"), list) or len(item["diagnostics"]) == 0:
                    errors.append(f"offline.dynamic_cases[{cid}]: missing diagnostics on rejected case")
            else:
                if item.get("compile_status") != "ok":
                    errors.append(f"offline.dynamic_cases[{cid}]: compile_status != 'ok'")
                if item.get("wasm_valid") is not True:
                    errors.append(f"offline.dynamic_cases[{cid}]: wasm_valid is not True")
                if not _is_pos_int(item.get("wasm_bytes")) or item.get("wasm_bytes", 0) <= 8:
                    errors.append(f"offline.dynamic_cases[{cid}]: invalid wasm_bytes")
                if not _is_hex64(item.get("wasm_sha256")):
                    errors.append(f"offline.dynamic_cases[{cid}]: invalid wasm_sha256")
                if not _is_pos_int(item.get("function_count")):
                    errors.append(f"offline.dynamic_cases[{cid}]: invalid function_count")
                if not _is_pos_int(item.get("export_count")):
                    errors.append(f"offline.dynamic_cases[{cid}]: invalid export_count")
                if item.get("exec_ok") is not True:
                    errors.append(f"offline.dynamic_cases[{cid}]: exec_ok is not True")

    # 5. Offline input-edit mutation
    im = offline_report.get("input_mutation")
    if (
        not isinstance(im, dict)
        or im.get("status") != "PASS"
        or im.get("wasm_changed") is not True
        or im.get("result_changed") is not True
        or not isinstance(im.get("base"), dict)
        or not isinstance(im.get("mutated"), dict)
        or im["base"].get("status") != "PASS"
        or im["mutated"].get("status") != "PASS"
        or not _is_hex64(im["base"].get("wasm_sha256"))
        or not _is_hex64(im["mutated"].get("wasm_sha256"))
        or im["base"].get("wasm_sha256") == im["mutated"].get("wasm_sha256")
    ):
        errors.append("offline input_mutation missing or failed")

    # 6. 2x determinism
    det = offline_report.get("determinism")
    if (
        not isinstance(det, dict)
        or det.get("status") != "PASS"
        or det.get("byte_identical") is not True
        or not _is_pos_int(det.get("wasm_bytes"))
        or det.get("wasm_bytes", 0) <= 8
        or not _is_hex64(det.get("run1_sha256"))
        or det.get("run1_sha256") != det.get("run2_sha256")
    ):
        errors.append("offline 2x determinism check missing or failed")

    # 7. GPU corruption negative checks (Phase 3 output + Phase 2 GPU-emitted IR)
    neg = offline_report.get("gpu_corruption_negative")
    if (
        not isinstance(neg, dict)
        or neg.get("status") != "PASS"
        or neg.get("detected") is not True
        or neg.get("wasm_valid_on_corrupted") is not False
    ):
        errors.append("offline GPU-output-corruption negative check missing or failed")

    neg_ir = offline_report.get("gpu_ir_corruption_negative")
    if (
        not isinstance(neg_ir, dict)
        or neg_ir.get("status") != "PASS"
        or neg_ir.get("detected") is not True
        or neg_ir.get("compile_status") != "unsupported"
        or not _is_pos_int(neg_ir.get("bad_ops_count"))
    ):
        errors.append("offline GPU-IR-corruption negative check missing or failed")

    # 8. Scaling ladder (strict IDs, rungs, order, per-rung hashes/counts, 203-fn source binding)
    compiler_src_bytes = (
        expected_compiler_source_bytes
        if expected_compiler_source_bytes is not None
        else _get_compiler_source_bytes()
    )
    compiler_src_sha = _sha256(compiler_src_bytes)
    expected_ladder_ids = [f"ladder_{r}fn" for r in expected_ladder_rungs]
    ladder_cases = offline_report.get("ladder_cases")
    lad_ok, lad_errs = _validate_case_list(
        ladder_cases,
        expected_ladder_ids,
        "offline.ladder_cases",
        strict_order=True,
    )
    if not lad_ok:
        errors.extend(lad_errs)

    ladder_203_entry: dict[str, Any] | None = None
    if isinstance(ladder_cases, list) and len(ladder_cases) == len(expected_ladder_rungs):
        for item, exp_rung in zip(ladder_cases, expected_ladder_rungs):
            if not isinstance(item, dict):
                continue
            cid = item.get("id", f"ladder_{exp_rung}fn")
            if item.get("rung") != exp_rung:
                errors.append(
                    f"offline.ladder_cases[{cid}]: rung={item.get('rung')!r} != {exp_rung}"
                )
            if not _is_pos_int(item.get("input_bytes")) or not _is_hex64(item.get("input_sha256")):
                errors.append(f"offline.ladder_cases[{cid}]: missing valid input_bytes/input_sha256")
            if item.get("function_count") != exp_rung:
                errors.append(
                    f"offline.ladder_cases[{cid}]: function_count={item.get('function_count')!r} != {exp_rung}"
                )
            if not _is_pos_int(item.get("wasm_bytes")) or item.get("wasm_bytes", 0) <= 8:
                errors.append(f"offline.ladder_cases[{cid}]: invalid wasm_bytes")
            if not _is_hex64(item.get("wasm_sha256")):
                errors.append(f"offline.ladder_cases[{cid}]: invalid wasm_sha256")
            if item.get("wasm_valid") is not True:
                errors.append(f"offline.ladder_cases[{cid}]: wasm_valid is not True")
            if not _is_pos_int(item.get("export_count")) or item["export_count"] < exp_rung:
                errors.append(
                    f"offline.ladder_cases[{cid}]: export_count={item.get('export_count')!r} < {exp_rung}"
                )
            if exp_rung == 203:
                ladder_203_entry = item
                if item.get("input_bytes") != len(compiler_src_bytes):
                    errors.append(
                        f"offline.ladder_cases[ladder_203fn]: input_bytes={item.get('input_bytes')} != {len(compiler_src_bytes)}"
                    )
                if item.get("input_sha256") != compiler_src_sha:
                    errors.append(
                        "offline.ladder_cases[ladder_203fn]: input_sha256 does not match bootstrap.compiler_source()"
                    )

    # 9. Independent Wasm 1.0 + ABI v2 inspection of raw compiler_203_g0 & cryptographic binding
    g0_bytes: bytes | None = None
    g0_inspection: dict[str, Any] | None = None
    g0_info = offline_report.get("compiler_203_g0")
    if isinstance(g0_info, dict) and isinstance(g0_info.get("wasm_base64"), str) and len(g0_info["wasm_base64"]) > 0:
        try:
            g0_bytes = base64.b64decode(g0_info["wasm_base64"], validate=True)
        except Exception as exc:
            errors.append(f"failed to decode browser 203-fn G0 base64: {exc}")
            g0_bytes = None
        if g0_bytes is not None:
            if len(g0_bytes) == 0:
                errors.append("decoded browser 203-fn G0 is empty (0 bytes)")
                g0_bytes = None
            else:
                actual_sha = _sha256(g0_bytes)
                if g0_info.get("wasm_bytes") != len(g0_bytes):
                    errors.append(
                        f"203-fn G0 wasm_bytes={g0_info.get('wasm_bytes')!r} != decoded length {len(g0_bytes)}"
                    )
                if actual_sha != g0_info.get("wasm_sha256"):
                    errors.append("decoded 203-fn G0 sha256 mismatch with browser report")
                if g0_info.get("function_count") != 203:
                    errors.append(f"203-fn G0 function_count={g0_info.get('function_count')} != 203")
                if g0_info.get("wasm_valid") is not True:
                    errors.append("203-fn G0 wasm_valid is not True")
                if g0_info.get("input_bytes") != len(compiler_src_bytes):
                    errors.append(
                        f"203-fn G0 input_bytes={g0_info.get('input_bytes')!r} != {len(compiler_src_bytes)}"
                    )
                if g0_info.get("input_sha256") != compiler_src_sha:
                    errors.append(
                        "203-fn G0 input_sha256 does not match bootstrap.compiler_source()"
                    )
                if ladder_203_entry is not None:
                    if ladder_203_entry.get("wasm_sha256") != actual_sha:
                        errors.append(
                            "ladder_203fn wasm_sha256 does not match decoded compiler_203_g0 bytes"
                        )
                    if ladder_203_entry.get("wasm_bytes") != len(g0_bytes):
                        errors.append(
                            "ladder_203fn wasm_bytes does not match decoded compiler_203_g0 length"
                        )
                g0_inspection = inspect_wasm_module_bytes(g0_bytes, require_compiler_abi_v2=True)
                if not g0_inspection["ok"]:
                    errors.extend(g0_inspection["errors"])
    else:
        errors.append("missing or empty browser-generated 203-fn G0 artifact")

    status = "PASS" if len(errors) == 0 else "FAIL"
    rungs_passed = [
        c.get("rung")
        for c in (ladder_cases if isinstance(ladder_cases, list) else [])
        if isinstance(c, dict) and c.get("status") == "PASS" and isinstance(c.get("rung"), int)
    ]
    entry = {
        "status": status,
        "full_browser_compile_implemented": True,
        "offline_network_request_count": (
            len(offline_network_requests) if isinstance(offline_network_requests, list) else None
        ),
        "adapter_mode": adapter_mode,
        "rungs_passed": rungs_passed,
        "g0_bytes": len(g0_bytes) if g0_bytes is not None else 0,
        "g0_sha256": _sha256(g0_bytes) if g0_bytes is not None else None,
        "g0_wasm_inspection": (
            {
                "ok": g0_inspection["ok"],
                "import_count": g0_inspection["import_count"],
                "has_memory_export": g0_inspection["has_memory_export"],
                "defined_function_count": g0_inspection["defined_function_count"],
                "function_export_count": g0_inspection["function_export_count"],
                "wasm_validate": g0_inspection["wasm_validate"],
            }
            if g0_inspection is not None
            else None
        ),
        "detail": (
            f"Offline WebGPU full compile PASS ({adapter_mode}, 0 network requests, "
            f"{len(expected_dynamic_ids)} dynamic cases, ladder {list(expected_ladder_rungs)}, "
            f"203-fn G0={len(g0_bytes) if g0_bytes else 0} bytes, ABI v2 verified)"
            if status == "PASS"
            else "; ".join(errors)
        ),
    }
    return entry, errors, (g0_bytes if status == "PASS" else None)


def compute_overall_verdict(
    modes: dict[str, dict[str, Any]],
    required_modes: list[str] | tuple[str, ...],
) -> tuple[str, int]:
    """Compute overall status and exit code strictly from required modes.

    Precedence:
      1. Any required mode FAIL (or missing/invalid status) -> ("FAIL", 1)
      2. Any required mode UNAVAILABLE                      -> ("UNAVAILABLE", 77)
      3. All required modes explicitly PASS                 -> ("PASS", 0)
    """
    if not required_modes:
        return "FAIL", 1

    any_fail = False
    any_unavailable = False
    for mode_name in required_modes:
        entry = modes.get(mode_name)
        status = entry.get("status") if isinstance(entry, dict) else None
        if status == "PASS":
            continue
        if status == "UNAVAILABLE":
            any_unavailable = True
        else:
            any_fail = True

    if any_fail:
        return "FAIL", 1
    if any_unavailable:
        return "UNAVAILABLE", 77
    return "PASS", 0


def _build_fresh_cpu_stage_baseline(td_p: Path) -> tuple[bytes | None, bytes | None, float, str | None]:
    """Build fresh CPU Stage2 and Stage3 Wasm binaries if MoonBit is available."""
    if not shutil.which("moonc") and not shutil.which("moon"):
        return None, None, 0.0, "MoonBit toolchain (moon/moonc) not installed"
    baseline_dir = td_p / "cpu-baseline"
    t0 = time.perf_counter()
    sp = subprocess.run(
        [sys.executable, "-m", "bootstrap.stage", "--out", str(baseline_dir), "--json"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    if sp.returncode != 0:
        return None, None, elapsed_ms, f"Fresh CPU bootstrap.stage failed (rc={sp.returncode}): {sp.stderr.strip()}"
    c2 = (baseline_dir / "stage2" / "stage2.wasm").read_bytes()
    c3 = (baseline_dir / "stage3" / "stage3.wasm").read_bytes()
    return c2, c3, elapsed_ms, None


def _run_cpu_differential_oracle(
    stage2_wasm: bytes,
    diff_cases: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]] | None, str | None]:
    """Compile all differential cases with fresh CPU Stage2 via host10 ABI v2."""
    node_bin = shutil.which("node")
    if not node_bin:
        return None, "node executable not found on PATH"
    with tempfile.TemporaryDirectory(prefix="fool-d19-diff-oracle-") as td:
        td_p = Path(td)
        c2_p = td_p / "stage2.wasm"
        cases_p = td_p / "cases.json"
        c2_p.write_bytes(stage2_wasm)
        cases_p.write_text(
            json.dumps([{"id": c["id"], "source": c["source"]} for c in diff_cases]),
            encoding="utf-8",
        )
        oracle_script = """
import fs from 'node:fs';
import crypto from 'node:crypto';
const wasmBytes = fs.readFileSync(process.argv[1]);
const cases = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const { instance } = await WebAssembly.instantiate(wasmBytes, {});
const ex = instance.exports;
const align8 = (n) => (n + 7) & ~7;
const out = {};
for (const tc of cases) {
  const src = Buffer.from(tc.source, 'utf8');
  const L = src.length;
  const wsReq = ex.workspace_required(L) >>> 0;
  const scrReq = ex.scratch_required(L) >>> 0;
  const wsPtr = align8(L);
  const scrPtr = align8(wsPtr + wsReq);
  const total = scrPtr + scrReq;
  if (total > ex.memory.buffer.byteLength) {
    ex.memory.grow(Math.ceil((total - ex.memory.buffer.byteLength) / 65536));
  }
  new Uint8Array(ex.memory.buffer).set(src, 0);
  const status = ex.compile_v2(0, L, wsPtr, wsReq, scrPtr, scrReq) >>> 0;
  const rlen = ex.result_len(wsPtr) >>> 0;
  const rerr = ex.result_error(wsPtr) >>> 0;
  const rpos = ex.result_position(wsPtr) >>> 0;
  let sha = null;
  let bytesLen = 0;
  if (status === 0) {
    const view = new Uint8Array(ex.memory.buffer);
    const mod = view.slice(wsPtr + 32, wsPtr + 32 + rlen);
    bytesLen = mod.length;
    sha = crypto.createHash('sha256').update(mod).digest('hex');
  }
  out[tc.id] = { status, result_error: rerr, result_position: rpos, wasm_bytes: bytesLen, wasm_sha256: sha };
}
console.log(JSON.stringify(out));
"""
        proc = subprocess.run(
            [node_bin, "--input-type=module", "-e", oracle_script, str(c2_p), str(cases_p)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            return None, f"CPU Stage2 differential oracle failed: {proc.stderr.strip()}"
        return json.loads(proc.stdout), None


def validate_inpage_g0_exec(
    offline_raw: Any,
    diff_cases: list[dict[str, Any]] | None,
    c2_bytes: bytes | None,
    cpu_err: str | None = None,
) -> dict[str, Any]:
    """Validate Draft 19 in-page WebAssembly.instantiate ABI & differential suite."""
    if not isinstance(offline_raw, dict):
        return {"status": "UNAVAILABLE", "execution_host": "browser_inpage_webassembly", "detail": "offline report unavailable"}
    abi = offline_raw.get("inpage_g0_abi")
    diff = offline_raw.get("inpage_g0_differential")
    if not isinstance(abi, dict) or not isinstance(diff, dict):
        return {
            "status": "UNAVAILABLE",
            "execution_host": "browser_inpage_webassembly",
            "detail": "In-page G0 execution report not present in offline_full_compile",
        }
    errors: list[str] = []
    minimal_failing_input: dict[str, Any] | None = None

    if abi.get("execution_host") != "browser_inpage_webassembly":
        errors.append("inpage_g0_abi missing execution_host='browser_inpage_webassembly'")
    if abi.get("status") != "PASS":
        errors.append(f"inpage_g0_abi failed: {abi.get('checks')}")
    if diff.get("execution_host") != "browser_inpage_webassembly":
        errors.append("inpage_g0_differential missing execution_host='browser_inpage_webassembly'")
    if diff.get("status") != "PASS":
        errors.append(f"inpage_g0_differential failed ({diff.get('failed_cases')} failing cases)")

    oracle_compared = False
    oracle_mismatches: list[dict[str, Any]] = []
    if c2_bytes is not None and isinstance(diff_cases, list) and len(diff_cases) > 0:
        oracle_map, o_err = _run_cpu_differential_oracle(c2_bytes, diff_cases)
        if o_err or oracle_map is None:
            errors.append(f"CPU Stage2 differential oracle error: {o_err}")
        else:
            oracle_compared = True
            case_src_by_id = {c["id"]: c["source"] for c in diff_cases}
            seen_diag_codes: set[int] = set()
            for item in diff.get("cases", []):
                cid = item.get("id")
                exp = oracle_map.get(cid)
                if exp is None:
                    errors.append(f"differential case {cid!r} missing from CPU Stage2 oracle")
                    continue
                if item.get("compile_status") != exp["status"]:
                    oracle_mismatches.append({"id": cid, "reason": "status_mismatch", "browser": item.get("compile_status"), "cpu_stage2": exp["status"]})
                elif exp["status"] == 0:
                    if item.get("wasm_sha256") != exp["wasm_sha256"] or item.get("wasm_bytes") != exp["wasm_bytes"]:
                        oracle_mismatches.append({"id": cid, "reason": "wasm_bytes_mismatch", "browser_sha256": item.get("wasm_sha256"), "cpu_stage2_sha256": exp["wasm_sha256"]})
                elif exp["status"] == 2:
                    if item.get("result_error") != exp["result_error"] or item.get("result_position") != exp["result_position"]:
                        oracle_mismatches.append({"id": cid, "reason": "diagnostic_mismatch", "browser": [item.get("result_error"), item.get("result_position")], "cpu_stage2": [exp["result_error"], exp["result_position"]]})
                    if isinstance(exp["result_error"], int):
                        seen_diag_codes.add(exp["result_error"])
            if oracle_mismatches:
                first_id = oracle_mismatches[0]["id"]
                minimal_failing_input = {
                    "case_id": first_id,
                    "mismatch": oracle_mismatches[0],
                    "source": case_src_by_id.get(first_id),
                }
                errors.append(f"differential mismatch vs fresh CPU Stage2 on {len(oracle_mismatches)} case(s): {first_id}")
            missing_diags = sorted(set(range(1, 8)) - seen_diag_codes)
            if missing_diags:
                errors.append(f"differential suite missing diagnostic codes {missing_diags}")
    elif cpu_err:
        return {
            "status": "UNAVAILABLE",
            "execution_host": "browser_inpage_webassembly",
            "detail": f"In-page G0 ran, but CPU Stage2 differential oracle unavailable: {cpu_err}",
            "abi_status": abi.get("status"),
            "differential_cases": diff.get("total_cases"),
        }

    status = "PASS" if len(errors) == 0 else "FAIL"
    return {
        "status": status,
        "execution_host": "browser_inpage_webassembly",
        "abi_status": abi.get("status"),
        "abi_checks_passed": sum(1 for c in (abi.get("checks") or {}).values() if isinstance(c, dict) and c.get("status") == "PASS"),
        "abi_checks_total": len(abi.get("checks") or {}),
        "abi_high_water_memory_bytes": abi.get("high_water_memory_bytes"),
        "abi_memory_grow_count": abi.get("memory_grow_count"),
        "differential_total_cases": diff.get("total_cases"),
        "differential_passed_cases": diff.get("passed_cases"),
        "differential_high_water_memory_bytes": diff.get("high_water_memory_bytes"),
        "cpu_stage2_oracle_compared": oracle_compared,
        "oracle_mismatches": oracle_mismatches,
        "minimal_failing_input": minimal_failing_input,
        "detail": (
            f"In-page WebAssembly.instantiate G0 PASS: ABI v2 ({len(abi.get('checks') or {})} checks incl. memory.grow/reuse) + "
            f"{diff.get('passed_cases')}/{diff.get('total_cases')} differential cases matched fresh CPU Stage2"
            if status == "PASS"
            else "; ".join(errors)
        ),
    }


def validate_inpage_g0_fixed_point(
    offline_raw: Any,
    g0_bytes: bytes,
    c2_bytes: bytes | None,
    c3_bytes: bytes | None,
    cpu_err: str | None = None,
) -> dict[str, Any]:
    """Validate Draft 19 in-page G0->G1->G2->G3 raw bytes against fresh CPU Stage2/Stage3."""
    if not isinstance(offline_raw, dict):
        return {"status": "UNAVAILABLE", "execution_host": "browser_inpage_webassembly", "detail": "offline report unavailable"}
    fp_raw = offline_raw.get("inpage_g0_fixed_point")
    if not isinstance(fp_raw, dict):
        return {
            "status": "UNAVAILABLE",
            "execution_host": "browser_inpage_webassembly",
            "detail": "inpage_g0_fixed_point not present in offline_full_compile",
        }
    if fp_raw.get("status") != "PASS":
        return {
            "status": "FAIL",
            "execution_host": "browser_inpage_webassembly",
            "last_completed_generation": fp_raw.get("last_completed_generation"),
            "halted_at": fp_raw.get("halted_at"),
            "error": fp_raw.get("error"),
            "generations": fp_raw.get("generations"),
            "detail": f"In-page G0->G1->G2->G3 halted at {fp_raw.get('halted_at')}: {fp_raw.get('error')}",
        }
    try:
        g1_bytes = base64.b64decode(fp_raw["g1_base64"], validate=True)
        g2_bytes = base64.b64decode(fp_raw["g2_base64"], validate=True)
        g3_bytes = base64.b64decode(fp_raw["g3_base64"], validate=True)
    except Exception as exc:
        return {
            "status": "FAIL",
            "execution_host": "browser_inpage_webassembly",
            "detail": f"Failed to decode in-page G1/G2/G3 base64: {exc}",
        }

    if c2_bytes is None or c3_bytes is None:
        return {
            "status": "UNAVAILABLE",
            "execution_host": "browser_inpage_webassembly",
            "detail": f"In-page G1==G2==G3={g1_bytes == g2_bytes == g3_bytes} ({len(g1_bytes)}B), but CPU Stage2/3 unavailable: {cpu_err}",
            "generations": fp_raw.get("generations"),
        }

    fp = evaluate_fixedpoint(g0_bytes, g1_bytes, g2_bytes, g3_bytes, c2_bytes, c3_bytes)
    return {
        **fp,
        "execution_host": "browser_inpage_webassembly",
        "g0_sha256": _sha256(g0_bytes),
        "last_completed_generation": fp_raw.get("last_completed_generation"),
        "generations": fp_raw.get("generations"),
        "detail": (
            f"In-page WebAssembly.instantiate raw-byte fixed point PASS: G1==G2==G3==C2==C3 "
            f"({fp['sizes']['g1']} bytes, sha256={fp['sha256']['g1']})"
            if fp["status"] == "PASS"
            else "In-page fixed-point byte mismatch against fresh CPU Stage2/Stage3"
        ),
    }


def validate_gpu_optimization(offline_raw: Any) -> dict[str, Any]:
    """Validate Draft 19 same-machine before/after GPU optimization benchmark."""
    if not isinstance(offline_raw, dict):
        return {"status": "UNAVAILABLE", "detail": "offline report unavailable"}
    opt = offline_raw.get("gpu_optimization_benchmark")
    if not isinstance(opt, dict):
        return {"status": "UNAVAILABLE", "detail": "gpu_optimization_benchmark not present"}
    cases = opt.get("cases")
    if not isinstance(cases, list) or len(cases) == 0:
        return {"status": "FAIL", "detail": "gpu_optimization_benchmark.cases missing or empty"}
    errors: list[str] = []
    for c in cases:
        cid = c.get("id", "?")
        if c.get("status") != "PASS":
            errors.append(f"{cid}: status={c.get('status')!r}")
        if c.get("byte_identical") is not True:
            errors.append(f"{cid}: byte_identical is not True")
        if not _is_hex64(c.get("baseline_sha256")) or c.get("baseline_sha256") != c.get("optimized_sha256"):
            errors.append(f"{cid}: baseline_sha256 != optimized_sha256")
        base_c = (c.get("baseline") or {}).get("counters") or {}
        opt_c = (c.get("optimized") or {}).get("counters") or {}
        if not (opt_c.get("readbacks", 999999) < base_c.get("readbacks", 0)):
            errors.append(f"{cid}: readbacks did not decrease")
        if not (opt_c.get("queue_submits", 999999) < base_c.get("queue_submits", 0)):
            errors.append(f"{cid}: queue_submits did not decrease")
    status = "PASS" if len(errors) == 0 and opt.get("status") == "PASS" else "FAIL"
    return {
        "status": status,
        "optimization": opt.get("optimization"),
        "wgsl_modified": opt.get("wgsl_modified"),
        "adapter_mode": opt.get("adapter_mode"),
        "cases": cases,
        "detail": (
            f"GPU optimization '{opt.get('optimization')}' PASS across {len(cases)} ladder rung(s) "
            f"(byte-for-byte SHA-256 identical, readbacks and queue_submits reduced)"
            if status == "PASS"
            else "; ".join(errors)
        ),
    }


def _build_modes_from_playwright(
    pw: dict[str, Any],
    static_audit: dict[str, Any],
    expected_case_ids: list[str],
    require_hardware: bool,
    expected_dynamic_ids: list[str] | None = None,
    run_g0_downstream: bool = True,
    inpage_diff_cases: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any], Any, list[str]]:
    validation_errors: list[str] = []
    dyn_ids = expected_dynamic_ids or [
        "dyn_const",
        "dyn_branch",
        "dyn_loop",
        "dyn_call",
        "dyn_array",
        "dyn_syntax_error",
    ]

    # Case 1: Pre-launch environment genuinely unavailable
    if not pw.get("available") and pw.get("failure_kind", "unavailable") == "unavailable":
        reason = pw.get("reason", "Playwright/Chromium unavailable")
        modes = {
            "static_audit": static_audit,
            "browser_tokenize": {"status": "UNAVAILABLE", "detail": reason},
            "browser_full_compile": {
                "status": "UNAVAILABLE",
                "full_browser_compile_implemented": True,
                "detail": "Browser runtime unavailable",
            },
            "browser_g0_self_exec": {"status": "UNAVAILABLE", "execution_host": "node_host10", "detail": "Browser runtime unavailable"},
            "browser_g0_fixed_point": {"status": "UNAVAILABLE", "execution_host": "node_host10", "detail": "Browser runtime unavailable"},
            "browser_g0_inpage_exec": {"status": "UNAVAILABLE", "execution_host": "browser_inpage_webassembly", "detail": "Browser runtime unavailable"},
            "browser_g0_inpage_fixed_point": {"status": "UNAVAILABLE", "execution_host": "browser_inpage_webassembly", "detail": "Browser runtime unavailable"},
            "browser_gpu_optimization": {"status": "UNAVAILABLE", "detail": "Browser runtime unavailable"},
            "physical_gpu": {"status": "UNAVAILABLE", "detail": "Browser runtime unavailable"},
            "software_webgpu": {"status": "UNAVAILABLE", "detail": "Browser runtime unavailable"},
            "saved_replay": {"status": "UNAVAILABLE", "detail": "Browser runtime unavailable"},
            "server_reference": {"status": "UNAVAILABLE", "detail": "Browser runtime unavailable"},
        }
        diagnostics = {
            "last_success_input": None,
            "first_shader_error": None,
            "requested_limits": {},
            "actual_limits": None,
            "repro_command": "python3 qa/draft17_browser_verify.py --json /tmp/fool-browser.json",
        }
        return modes, diagnostics, None, validation_errors

    # Case 2: Post-launch runtime error, timeout, pageerror, or malformed report -> FAIL
    runtime_error = pw.get("runtime_error")
    page_errors = pw.get("page_errors") or []
    raw_report = pw.get("report")

    if isinstance(raw_report, str):
        try:
            raw_report = json.loads(raw_report)
        except Exception as exc:
            validation_errors.append(f"malformed JSON browser report: {exc}")
            raw_report = None

    if runtime_error:
        validation_errors.append(f"browser runtime error: {runtime_error}")
    if page_errors:
        validation_errors.append(f"browser page errors: {page_errors}")
    if raw_report is None or not isinstance(raw_report, dict):
        validation_errors.append("browser harness did not return a valid JSON object")

    if validation_errors and (raw_report is None or not isinstance(raw_report, dict)):
        err_detail = "; ".join(validation_errors)
        modes = {
            "static_audit": static_audit,
            "browser_tokenize": {"status": "FAIL", "detail": err_detail},
            "browser_full_compile": {
                "status": "FAIL",
                "full_browser_compile_implemented": True,
                "detail": err_detail,
            },
            "browser_g0_self_exec": {"status": "FAIL", "execution_host": "node_host10", "detail": err_detail},
            "browser_g0_fixed_point": {"status": "FAIL", "execution_host": "node_host10", "detail": err_detail},
            "browser_g0_inpage_exec": {"status": "FAIL", "execution_host": "browser_inpage_webassembly", "detail": err_detail},
            "browser_g0_inpage_fixed_point": {"status": "FAIL", "execution_host": "browser_inpage_webassembly", "detail": err_detail},
            "browser_gpu_optimization": {"status": "FAIL", "detail": err_detail},
            "physical_gpu": {
                "status": "FAIL" if require_hardware else "UNAVAILABLE",
                "detail": err_detail,
            },
            "software_webgpu": {"status": "FAIL", "detail": err_detail},
            "saved_replay": {"status": "FAIL", "detail": err_detail},
            "server_reference": {"status": "FAIL", "detail": err_detail},
        }
        diagnostics = {
            "last_success_input": None,
            "first_shader_error": None,
            "requested_limits": {},
            "actual_limits": None,
            "repro_command": "python3 qa/draft17_browser_verify.py --json /tmp/fool-browser.json",
        }
        return modes, diagnostics, None, validation_errors

    # Case 3: Structured browser report received — perform strict fail-closed validation
    browser_report: dict[str, Any] = raw_report
    webgpu = browser_report.get("webgpu")
    if not isinstance(webgpu, dict):
        validation_errors.append("browser_report.webgpu is missing or not an object")
        webgpu = {}

    tok_errors: list[str] = list(validation_errors)
    webgpu_available = webgpu.get("available") is True

    if webgpu_available:
        if webgpu.get("device_lost"):
            tok_errors.append(f"GPUDevice lost: {webgpu.get('device_lost')}")
        if webgpu.get("uncaptured_errors"):
            tok_errors.append(f"uncaptured WebGPU errors: {webgpu.get('uncaptured_errors')}")
        if webgpu.get("first_shader_error"):
            tok_errors.append(f"WGSL shader error: {webgpu.get('first_shader_error')}")
        shaders = webgpu.get("shader_compilation")
        if not isinstance(shaders, list) or len(shaders) == 0:
            tok_errors.append("shader_compilation is empty or missing")
        elif any(not isinstance(s, dict) or s.get("ok") is not True for s in shaders):
            tok_errors.append("one or more WGSL shaders failed compilation")
        if webgpu.get("pipeline_created") is not True:
            tok_errors.append("tokenize compute pipeline was not created")
        disp_ok, disp_errs = _validate_case_list(
            webgpu.get("dispatch_cases"),
            expected_case_ids,
            "dispatch_cases",
            require_tokenize_correctness=True,
        )
        if not disp_ok:
            tok_errors.extend(disp_errs)
        mut_checks = webgpu.get("tokenize_mutation_checks")
        if not isinstance(mut_checks, dict) or mut_checks.get("status") != "PASS":
            tok_errors.append("tokenize_mutation_checks missing or failed")

        tokenize_status = "PASS" if len(tok_errors) == 0 else "FAIL"
    else:
        tokenize_status = "FAIL" if len(validation_errors) > 0 else "UNAVAILABLE"

    # Offline full browser WebGPU compile validation (PR 2)
    offline_raw = pw.get("offline_full_compile")
    offline_reqs = pw.get("offline_network_requests")
    offline_isolation = pw.get("offline_isolation")
    full_compile_entry, full_compile_errs, g0_bytes = validate_offline_full_compile(
        offline_raw,
        offline_reqs,
        expected_dynamic_ids=dyn_ids,
        offline_isolation=offline_isolation,
    )
    if validation_errors and full_compile_entry["status"] == "PASS":
        full_compile_entry["status"] = "FAIL"
        full_compile_entry["detail"] = "; ".join(validation_errors)
        full_compile_errs.extend(validation_errors)
        g0_bytes = None

    # Downstream verification of browser-generated 203-fn G0.
    # Upstream browser_full_compile FAIL strictly blocks downstream PASS.
    if full_compile_entry["status"] == "PASS" and g0_bytes is not None and run_g0_downstream:
        g0_self_exec = run_browser_g0_self_exec(g0_bytes)
        g0_fixed_point = run_browser_g0_fixed_point(g0_bytes)
        has_inpage_work = isinstance(offline_raw, dict) and (
            isinstance(offline_raw.get("inpage_g0_abi"), dict)
            or isinstance(offline_raw.get("inpage_g0_fixed_point"), dict)
        )
        c2_bytes: bytes | None = None
        c3_bytes: bytes | None = None
        cpu_err: str | None = None
        if has_inpage_work:
            with tempfile.TemporaryDirectory(prefix="fool-d19-cpu-base-") as td_cpu:
                c2_bytes, c3_bytes, _t_cpu, cpu_err = _build_fresh_cpu_stage_baseline(Path(td_cpu))
        g0_inpage_exec = validate_inpage_g0_exec(
            offline_raw, inpage_diff_cases, c2_bytes, cpu_err=cpu_err
        )
        g0_inpage_fixed_point = validate_inpage_g0_fixed_point(
            offline_raw, g0_bytes, c2_bytes, c3_bytes, cpu_err=cpu_err
        )
        gpu_optimization = validate_gpu_optimization(offline_raw)
    else:
        if full_compile_entry["status"] == "UNAVAILABLE":
            downstream_status = "UNAVAILABLE"
            reason_g0 = "Browser-generated 203-fn G0 unavailable (offline full compile did not run)"
        else:
            downstream_status = "FAIL"
            reason_g0 = "Blocked: upstream browser_full_compile failed"
        g0_self_exec = {"status": downstream_status, "execution_host": "node_host10", "detail": reason_g0}
        g0_fixed_point = {"status": downstream_status, "execution_host": "node_host10", "detail": reason_g0}
        g0_inpage_exec = {"status": downstream_status, "execution_host": "browser_inpage_webassembly", "detail": reason_g0}
        g0_inpage_fixed_point = {"status": downstream_status, "execution_host": "browser_inpage_webassembly", "detail": reason_g0}
        gpu_optimization = {"status": downstream_status, "detail": reason_g0}

    # Separate per-stage dispatched device evidence (tokenize vs offline_full_compile)
    tok_adapter_mode, tok_ev_errs = (
        _extract_dispatched_adapter_mode(webgpu, require_dispatches=True)
        if webgpu_available
        else ("unknown", [])
    )
    if webgpu_available and tok_ev_errs:
        tok_errors.extend([f"tokenize {e}" for e in tok_ev_errs])
        tokenize_status = "FAIL"

    full_compile_ran = isinstance(offline_raw, dict) and offline_raw.get("available") is True
    full_adapter_mode = (
        full_compile_entry.get("adapter_mode", "unknown")
        if full_compile_ran
        else "unavailable"
    )
    stage_adapter_modes = {
        "browser_tokenize": tok_adapter_mode,
        "browser_full_compile": full_adapter_mode,
    }

    # physical_gpu requires BOTH tokenize and offline_full_compile to execute & PASS on physical_gpu
    hw_mismatch = (
        webgpu_available
        and full_compile_ran
        and (
            (tok_adapter_mode == "physical_gpu" and full_adapter_mode != "physical_gpu")
            or (full_adapter_mode == "physical_gpu" and tok_adapter_mode != "physical_gpu")
        )
    )
    if hw_mismatch:
        physical_status = "FAIL"
        physical_detail = (
            f"Device evidence mismatch between stages: tokenize={tok_adapter_mode}, "
            f"offline_full_compile={full_adapter_mode}"
        )
        full_compile_errs.append(physical_detail)
    elif (
        webgpu_available
        and full_compile_ran
        and tok_adapter_mode == "physical_gpu"
        and full_adapter_mode == "physical_gpu"
    ):
        if tokenize_status == "PASS" and full_compile_entry["status"] == "PASS":
            physical_status = "PASS"
            physical_detail = "Hardware WebGPU device verified on both tokenize and offline full compile"
        else:
            physical_status = "FAIL"
            physical_detail = (
                f"Hardware WebGPU device failed (tokenize={tokenize_status}, "
                f"offline_full_compile={full_compile_entry['status']})"
            )
    elif len(validation_errors) > 0 and require_hardware:
        physical_status = "FAIL"
        physical_detail = "; ".join(validation_errors)
    elif (
        webgpu_available
        and tok_adapter_mode == "physical_gpu"
        and not full_compile_ran
    ):
        physical_status = "UNAVAILABLE"
        physical_detail = (
            "Offline full compile did not run on hardware WebGPU "
            f"(tokenize={tok_adapter_mode}, offline_full_compile={full_adapter_mode})"
        )
    else:
        physical_status = "UNAVAILABLE"
        physical_detail = (
            "No verified hardware WebGPU device across both stages "
            f"(tokenize={tok_adapter_mode}, offline_full_compile={full_adapter_mode})"
        )

    # software_webgpu requires BOTH tokenize and offline_full_compile to execute & PASS on software_webgpu
    if (
        webgpu_available
        and full_compile_ran
        and tok_adapter_mode == "software_webgpu"
        and full_adapter_mode == "software_webgpu"
    ):
        if tokenize_status == "PASS" and full_compile_entry["status"] == "PASS":
            software_status = "PASS"
            software_detail = "Software WebGPU device verified on both tokenize and offline full compile"
        else:
            software_status = "FAIL"
            software_detail = (
                f"Software WebGPU device failed (tokenize={tokenize_status}, "
                f"offline_full_compile={full_compile_entry['status']})"
            )
    elif (
        webgpu_available
        and full_compile_ran
        and (tok_adapter_mode == "software_webgpu" or full_adapter_mode == "software_webgpu")
    ):
        software_status = "FAIL"
        software_detail = (
            f"Device evidence mismatch between stages: tokenize={tok_adapter_mode}, "
            f"offline_full_compile={full_adapter_mode}"
        )
    else:
        software_status = "UNAVAILABLE"
        software_detail = (
            "Software WebGPU adapter was not verified across both stages "
            f"(tokenize={tok_adapter_mode}, offline_full_compile={full_adapter_mode})"
        )

    # Validate server_reference (/api/compile cases + input_mutation)
    srv_errors: list[str] = list(validation_errors)
    cc_ok, cc_errs = _validate_case_list(
        browser_report.get("compile_cases"),
        expected_case_ids,
        "compile_cases",
        require_tokenize_correctness=False,
    )
    if not cc_ok:
        srv_errors.extend(cc_errs)
    im = browser_report.get("input_mutation")
    if not isinstance(im, dict):
        srv_errors.append("input_mutation is missing or not an object")
    else:
        if im.get("status") != "PASS":
            srv_errors.append(f"input_mutation status={im.get('status')!r}")
        if im.get("wasm_changed") is not True:
            srv_errors.append("input_mutation wasm_changed is not True")
        if im.get("result_changed") is not True:
            srv_errors.append("input_mutation result_changed is not True")
    server_ref_status = "PASS" if len(srv_errors) == 0 else "FAIL"

    # Validate saved_replay
    sr = browser_report.get("saved_replay")
    if len(validation_errors) > 0:
        saved_replay_status = "FAIL"
        saved_replay_detail = "; ".join(validation_errors)
    elif not isinstance(sr, dict):
        saved_replay_status = "FAIL"
        saved_replay_detail = "saved_replay is missing or not an object"
    elif sr.get("status") == "PASS":
        saved_replay_status = "PASS"
        saved_replay_detail = (
            f"Validated saved G0 artifact ({sr.get('wasm_bytes')} bytes); not counted as live browser compile"
        )
    elif sr.get("status") == "UNAVAILABLE":
        saved_replay_status = "UNAVAILABLE"
        saved_replay_detail = sr.get("reason", "Saved G0 unavailable")
    else:
        saved_replay_status = "FAIL"
        saved_replay_detail = sr.get("reason", f"saved_replay status={sr.get('status')!r}")

    all_validation_errors = sorted(set(tok_errors + srv_errors + full_compile_errs))
    modes = {
        "static_audit": static_audit,
        "browser_tokenize": {
            "status": tokenize_status,
            "adapter_mode": tok_adapter_mode,
            "detail": (
                "; ".join(tok_errors)
                if tok_errors
                else (
                    webgpu.get("error")
                    if not webgpu_available
                    else f"Compiled {len(webgpu.get('shader_compilation', []))} WGSL shaders and verified tokenize on {len(webgpu.get('dispatch_cases', []))} cases"
                )
            ),
        },
        "browser_full_compile": full_compile_entry,
        "browser_g0_self_exec": g0_self_exec,
        "browser_g0_fixed_point": g0_fixed_point,
        "browser_g0_inpage_exec": g0_inpage_exec,
        "browser_g0_inpage_fixed_point": g0_inpage_fixed_point,
        "browser_gpu_optimization": gpu_optimization,
        "physical_gpu": {
            "status": physical_status,
            "adapter_mode": full_adapter_mode if full_compile_ran else tok_adapter_mode,
            "stage_adapter_modes": stage_adapter_modes,
            "detail": physical_detail,
        },
        "software_webgpu": {
            "status": software_status,
            "adapter_mode": full_adapter_mode if full_compile_ran else tok_adapter_mode,
            "stage_adapter_modes": stage_adapter_modes,
            "detail": software_detail,
        },
        "saved_replay": {
            "status": saved_replay_status,
            "detail": saved_replay_detail,
        },
        "server_reference": {
            "status": server_ref_status,
            "detail": (
                "; ".join(srv_errors)
                if srv_errors
                else f"Verified {len(browser_report.get('compile_cases', []))} /api/compile server_reference cases and input mutation"
            ),
        },
    }

    # Strip large base64 blobs from the returned JSON report while keeping metadata
    offline_summary = None
    if isinstance(offline_raw, dict):
        offline_summary = dict(offline_raw)
        if isinstance(offline_summary.get("compiler_203_g0"), dict):
            g0_meta = dict(offline_summary["compiler_203_g0"])
            g0_meta.pop("wasm_base64", None)
            offline_summary["compiler_203_g0"] = g0_meta
        if isinstance(offline_summary.get("inpage_g0_fixed_point"), dict):
            fp_meta = dict(offline_summary["inpage_g0_fixed_point"])
            fp_meta.pop("g1_base64", None)
            fp_meta.pop("g2_base64", None)
            fp_meta.pop("g3_base64", None)
            offline_summary["inpage_g0_fixed_point"] = fp_meta

    diagnostics = {
        "last_success_input": webgpu.get("last_success_input"),
        "first_shader_error": webgpu.get("first_shader_error"),
        "requested_limits": webgpu.get("requested_limits", {}),
        "actual_limits": webgpu.get("actual_limits"),
        "offline_network_requests": offline_reqs,
        "offline_isolation": offline_isolation,
        "validation_errors": all_validation_errors,
        "repro_command": "python3 qa/draft17_browser_verify.py --require-hardware --require-mode browser_full_compile --require-mode physical_gpu --json /tmp/fool-browser-hw.json",
    }
    combined_browser = {
        "harness": browser_report,
        "offline_full_compile": offline_summary,
    }
    return modes, diagnostics, combined_browser, all_validation_errors


def run_verification(
    allow_software_fallback: bool = True,
    required_modes: list[str] | tuple[str, ...] | None = None,
    require_hardware: bool = False,
    static_only: bool = False,
    timeout_ms: int = 300_000,
) -> dict[str, Any]:
    if required_modes is None:
        req = ["static_audit"] if static_only else list(DEFAULT_REQUIRED_MODES)
    else:
        req = list(dict.fromkeys(required_modes))
    if require_hardware and "physical_gpu" not in req:
        req.append("physical_gpu")
    effective_require_hw = require_hardware or ("physical_gpu" in req)
    effective_allow_sw = allow_software_fallback and not effective_require_hw

    static_audit = run_static_audit()
    wgsl_payload = export_wgsl_shaders()
    cases_payload = build_test_cases()
    expected_case_ids = [c["id"] for c in cases_payload["cases"]]
    offline_payload = build_offline_full_compile_payload()
    expected_dynamic_ids = [c["id"] for c in offline_payload["dynamicCases"]]

    if static_only:
        pw: dict[str, Any] = {
            "available": False,
            "failure_kind": "unavailable",
            "reason": "Skipped browser execution (--static-only)",
        }
    else:
        bundle_bytes = browser_bundle.serialize_bundle(
            browser_bundle.build_browser_bundle()
        ).encode("utf-8")
        handler = make_handler(wgsl_payload, cases_payload, bundle_bytes=bundle_bytes)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        url = f"http://127.0.0.1:{port}/"
        try:
            pw = run_playwright_verification(
                url,
                allow_software_fallback=effective_allow_sw,
                require_hardware=effective_require_hw,
                timeout_ms=timeout_ms,
                offline_payload=offline_payload,
            )
        finally:
            server.shutdown()
            server.server_close()

    modes, diagnostics, combined_browser, validation_errors = _build_modes_from_playwright(
        pw=pw,
        static_audit=static_audit,
        expected_case_ids=expected_case_ids,
        require_hardware=effective_require_hw,
        expected_dynamic_ids=expected_dynamic_ids,
        inpage_diff_cases=offline_payload.get("inpageDiffCases"),
    )
    overall_status, exit_code = compute_overall_verdict(modes, req)

    return {
        "schemaVersion": "fool-draft18-browser-verify/2",
        "status": overall_status,
        "exit_code": exit_code,
        "required_modes": req,
        "require_hardware": effective_require_hw,
        "wgsl_source_module": wgsl_payload["source_module"],
        "wgsl_shader_count": wgsl_payload["shader_count"],
        "playwright": {
            "available": pw.get("available", False),
            "failure_kind": pw.get("failure_kind"),
            "executable": pw.get("executable"),
            "launch_args": pw.get("launch_args"),
            "service_workers": pw.get("service_workers"),
            "offline_network_requests": pw.get("offline_network_requests"),
            "offline_isolation": pw.get("offline_isolation"),
            "console_errors": pw.get("console_errors", []),
            "page_errors": pw.get("page_errors", []),
            "runtime_error": pw.get("runtime_error"),
            "reason": pw.get("reason"),
        },
        "modes": modes,
        "validation_errors": validation_errors,
        "diagnostics": diagnostics,
        "browser_report": combined_browser["harness"] if isinstance(combined_browser, dict) else None,
        "offline_full_compile": combined_browser["offline_full_compile"] if isinstance(combined_browser, dict) else None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Draft 17/18 browser WebGPU verification runner"
    )
    parser.add_argument(
        "--json",
        dest="json_path",
        default=None,
        help="Optional path to write the structured JSON report",
    )
    parser.add_argument(
        "--require-mode",
        dest="required_modes",
        action="append",
        choices=ALL_MODES,
        default=None,
        help="Explicitly require a mode (repeatable).",
    )
    parser.add_argument(
        "--require-hardware",
        action="store_true",
        help="Require a verified physical GPU (forbids SwiftShader flags and fallback adapter retry).",
    )
    parser.add_argument(
        "--static-only",
        action="store_true",
        help="Run only static_audit without launching a browser.",
    )
    parser.add_argument(
        "--no-software-fallback",
        action="store_true",
        help="Do not pass SwiftShader ANGLE flags to Chromium.",
    )
    parser.add_argument(
        "--timeout-ms",
        type=int,
        default=300_000,
        help="Playwright page/evaluation timeout in milliseconds.",
    )
    parser.add_argument(
        "--serve",
        type=int,
        default=None,
        help="Serve the localhost verification page interactively on the given port (0 for ephemeral).",
    )
    args = parser.parse_args(argv)

    if args.serve is not None:
        handler = make_handler(export_wgsl_shaders(), build_test_cases())
        server = http.server.ThreadingHTTPServer(("127.0.0.1", args.serve), handler)
        port = server.server_address[1]
        print(f"Serving Draft 18 browser verification at http://127.0.0.1:{port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0

    report = run_verification(
        allow_software_fallback=not args.no_software_fallback,
        required_modes=args.required_modes,
        require_hardware=args.require_hardware,
        static_only=args.static_only,
        timeout_ms=args.timeout_ms,
    )
    out_text = json.dumps(report, indent=2) + "\n"
    if args.json_path:
        out_path = Path(args.json_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(out_text, encoding="utf-8")
    print(out_text, end="")
    return int(report["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
