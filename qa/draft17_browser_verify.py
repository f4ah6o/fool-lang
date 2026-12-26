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
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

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


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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
        "ladderCases": ladder_cases,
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
            "detail": (
                f"Browser-generated 203-fn G0 compiled unseen {fn_name}({arg_x}) -> {actual} (expected {expected})"
                if ok
                else f"Child Wasm returned {actual}, expected {expected}"
            ),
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
    browser_launched = False
    console_errors: list[str] = []
    page_errors: list[str] = []
    offline_network_requests: list[dict[str, str]] = []

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(**launch_kwargs)
            browser_launched = True
            # Disable Service Workers to prevent hidden SW caching/interception.
            context = browser.new_context(service_workers="block")
            page = context.new_page()
            page.set_default_timeout(timeout_ms)
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text)
                if msg.type == "error"
                else None,
            )
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.goto(target_url, wait_until="networkidle", timeout=timeout_ms)
            page.evaluate("async () => await window.__WGSL_BUNDLE_READY__")

            # Stage A: PR 1 tokenize + saved_replay + server_reference
            harness_report = page.evaluate(
                "async (opts) => await window.runFullBrowserVerification(opts)",
                {"requireHardware": require_hardware},
            )

            # Stage B: Strictly OFFLINE full in-browser WebGPU compilation
            def _abort_offline(route: Any) -> None:
                req = route.request
                offline_network_requests.append(
                    {
                        "url": req.url,
                        "method": req.method,
                        "resource_type": req.resource_type,
                    }
                )
                route.abort()

            page.route("**/*", _abort_offline)
            payload_to_send = dict(offline_payload or build_offline_full_compile_payload())
            payload_to_send["requireHardware"] = require_hardware

            offline_report = page.evaluate(
                "async (pl) => await window.runOfflineFullCompileVerification(pl)",
                payload_to_send,
            )

            context.close()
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
            "runtime_error": f"{type(exc).__name__}: {exc}",
            "report": None,
            "offline_full_compile": None,
        }


def _validate_case_list(
    cases: Any,
    expected_ids: list[str],
    label: str,
    require_tokenize_correctness: bool = False,
) -> tuple[bool, list[str]]:
    errors: list[str] = []
    if not isinstance(cases, list) or len(cases) == 0:
        return False, [f"{label}: empty or non-list case array"]
    seen: set[str] = set()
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
    return len(errors) == 0, errors


def validate_offline_full_compile(
    offline_report: Any,
    offline_network_requests: list[dict[str, str]] | None,
    expected_dynamic_ids: list[str],
    expected_ladder_rungs: tuple[int, ...] = LADDER_RUNGS_FULL,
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

    if offline_network_requests:
        errors.append(
            f"offline isolation violated: {len(offline_network_requests)} network request(s) attempted during offline compile: {offline_network_requests}"
        )
    if offline_report.get("error"):
        errors.append(f"offline full compile runtime error: {offline_report['error']}")
    if offline_report.get("device_lost"):
        errors.append(f"offline full compile GPUDevice lost: {offline_report['device_lost']}")
    if offline_report.get("uncaptured_errors"):
        errors.append(
            f"offline full compile uncaptured WebGPU errors: {offline_report['uncaptured_errors']}"
        )

    sv = offline_report.get("shader_validation")
    if not isinstance(sv, dict) or sv.get("first_shader_error"):
        errors.append(f"offline shader_validation failed: {sv}")
    else:
        sc = sv.get("shader_compilation")
        if not isinstance(sc, list) or len(sc) < 25 or any(s.get("ok") is not True for s in sc):
            errors.append("offline shader_validation missing or failed core WGSL shaders")

    dyn_ok, dyn_errs = _validate_case_list(
        offline_report.get("dynamic_cases"),
        expected_dynamic_ids,
        "offline.dynamic_cases",
    )
    if not dyn_ok:
        errors.extend(dyn_errs)

    im = offline_report.get("input_mutation")
    if not isinstance(im, dict) or im.get("status") != "PASS" or not im.get("wasm_changed") or not im.get("result_changed"):
        errors.append("offline input_mutation missing or failed")

    det = offline_report.get("determinism")
    if not isinstance(det, dict) or det.get("status") != "PASS" or not det.get("byte_identical"):
        errors.append("offline 2x determinism check missing or failed")

    neg = offline_report.get("gpu_corruption_negative")
    if not isinstance(neg, dict) or neg.get("status") != "PASS" or not neg.get("detected"):
        errors.append("offline GPU-output-corruption negative check missing or failed")

    expected_ladder_ids = [f"ladder_{r}fn" for r in expected_ladder_rungs]
    lad_ok, lad_errs = _validate_case_list(
        offline_report.get("ladder_cases"),
        expected_ladder_ids,
        "offline.ladder_cases",
    )
    if not lad_ok:
        errors.extend(lad_errs)

    g0_bytes: bytes | None = None
    g0_info = offline_report.get("compiler_203_g0")
    if isinstance(g0_info, dict) and isinstance(g0_info.get("wasm_base64"), str):
        try:
            g0_bytes = base64.b64decode(g0_info["wasm_base64"])
            actual_sha = _sha256(g0_bytes)
            if actual_sha != g0_info.get("wasm_sha256"):
                errors.append("decoded 203-fn G0 sha256 mismatch with browser report")
            if g0_info.get("function_count") != 203:
                errors.append(f"203-fn G0 function_count={g0_info.get('function_count')} != 203")
        except Exception as exc:
            errors.append(f"failed to decode browser 203-fn G0 base64: {exc}")
            g0_bytes = None
    else:
        errors.append("missing browser-generated 203-fn G0 artifact")

    status = "PASS" if len(errors) == 0 else "FAIL"
    ev = offline_report.get("dispatched_device_evidence") or {}
    adapter_mode = (
        ev.get("adapter_classification", {}).get("mode", "unknown")
        if isinstance(ev, dict)
        else "unknown"
    )
    entry = {
        "status": status,
        "full_browser_compile_implemented": True,
        "offline_network_request_count": len(offline_network_requests or []),
        "adapter_mode": adapter_mode,
        "rungs_passed": [
            c.get("rung") for c in (offline_report.get("ladder_cases") or []) if c.get("status") == "PASS"
        ],
        "g0_bytes": len(g0_bytes) if g0_bytes is not None else 0,
        "g0_sha256": _sha256(g0_bytes) if g0_bytes is not None else None,
        "detail": (
            f"Offline WebGPU full compile PASS ({adapter_mode}, 0 network requests, "
            f"{len(expected_dynamic_ids)} dynamic cases, ladder {list(expected_ladder_rungs)}, "
            f"203-fn G0={len(g0_bytes) if g0_bytes else 0} bytes)"
            if status == "PASS"
            else "; ".join(errors)
        ),
    }
    return entry, errors, g0_bytes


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


def _build_modes_from_playwright(
    pw: dict[str, Any],
    static_audit: dict[str, Any],
    expected_case_ids: list[str],
    require_hardware: bool,
    expected_dynamic_ids: list[str] | None = None,
    run_g0_downstream: bool = True,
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
            "browser_g0_self_exec": {"status": "UNAVAILABLE", "detail": "Browser runtime unavailable"},
            "browser_g0_fixed_point": {"status": "UNAVAILABLE", "detail": "Browser runtime unavailable"},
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
            "browser_g0_self_exec": {"status": "FAIL", "detail": err_detail},
            "browser_g0_fixed_point": {"status": "FAIL", "detail": err_detail},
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
    offline_reqs = pw.get("offline_network_requests") or []
    full_compile_entry, full_compile_errs, g0_bytes = validate_offline_full_compile(
        offline_raw,
        offline_reqs,
        expected_dynamic_ids=dyn_ids,
    )
    if validation_errors and full_compile_entry["status"] == "PASS":
        full_compile_entry["status"] = "FAIL"
        full_compile_entry["detail"] = "; ".join(validation_errors)
        full_compile_errs.extend(validation_errors)

    # Downstream verification of browser-generated 203-fn G0
    if g0_bytes is not None and run_g0_downstream:
        g0_self_exec = run_browser_g0_self_exec(g0_bytes)
        g0_fixed_point = run_browser_g0_fixed_point(g0_bytes)
    else:
        reason_g0 = (
            "Browser-generated 203-fn G0 unavailable"
            if full_compile_entry["status"] == "UNAVAILABLE"
            else "Browser-generated 203-fn G0 not produced"
        )
        g0_self_exec = {"status": "UNAVAILABLE" if full_compile_entry["status"] == "UNAVAILABLE" else "FAIL", "detail": reason_g0}
        g0_fixed_point = {"status": "UNAVAILABLE" if full_compile_entry["status"] == "UNAVAILABLE" else "FAIL", "detail": reason_g0}

    # Adapter classification from actually dispatched device evidence
    evidence = webgpu.get("dispatched_device_evidence")
    if isinstance(evidence, dict) and isinstance(evidence.get("adapter_classification"), dict):
        evidence_mode = evidence["adapter_classification"].get("mode", "unknown")
    elif isinstance(webgpu.get("adapter_classification"), dict):
        evidence_mode = webgpu["adapter_classification"].get("mode", "unknown")
    else:
        evidence_mode = "unknown"

    combined_gpu_status = (
        "FAIL"
        if "FAIL" in (tokenize_status, full_compile_entry["status"])
        else (
            "PASS"
            if tokenize_status == "PASS" and full_compile_entry["status"] in ("PASS", "UNAVAILABLE")
            else "UNAVAILABLE"
        )
    )

    if webgpu_available and evidence_mode == "physical_gpu":
        physical_status = combined_gpu_status
        physical_detail = f"Hardware WebGPU device verified ({combined_gpu_status})"
    elif len(validation_errors) > 0 and require_hardware:
        physical_status = "FAIL"
        physical_detail = "; ".join(validation_errors)
    else:
        physical_status = "UNAVAILABLE"
        physical_detail = f"No verified hardware WebGPU device (observed adapter mode: {evidence_mode})"

    if webgpu_available and evidence_mode == "software_webgpu":
        software_status = combined_gpu_status
        software_detail = f"Software WebGPU device verified ({combined_gpu_status})"
    else:
        software_status = "UNAVAILABLE"
        software_detail = f"Software WebGPU adapter was not used (observed adapter mode: {evidence_mode})"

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
            "adapter_mode": evidence_mode,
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
        "physical_gpu": {
            "status": physical_status,
            "adapter_mode": evidence_mode,
            "detail": physical_detail,
        },
        "software_webgpu": {
            "status": software_status,
            "adapter_mode": evidence_mode,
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

    # Strip large base64 blob from the returned JSON report while keeping metadata
    offline_summary = None
    if isinstance(offline_raw, dict):
        offline_summary = dict(offline_raw)
        if isinstance(offline_summary.get("compiler_203_g0"), dict):
            g0_meta = dict(offline_summary["compiler_203_g0"])
            g0_meta.pop("wasm_base64", None)
            offline_summary["compiler_203_g0"] = g0_meta

    diagnostics = {
        "last_success_input": webgpu.get("last_success_input"),
        "first_shader_error": webgpu.get("first_shader_error"),
        "requested_limits": webgpu.get("requested_limits", {}),
        "actual_limits": webgpu.get("actual_limits"),
        "offline_network_requests": offline_reqs,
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
            "offline_network_requests": pw.get("offline_network_requests", []),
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
