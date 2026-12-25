#!/usr/bin/env python3
"""Draft 17: Automated localhost server + Playwright Chromium WebGPU verifier.

Starts an ephemeral localhost HTTP server serving:
  - `/`             : qa/draft17_browser/index.html
  - `/harness.mjs`  : qa/draft17_browser/harness.mjs
  - `/api/wgsl`     : real WGSL shaders exported directly from gpu/compiler/wgsl.py
  - `/api/cases`    : scaling test inputs from 1-fn up to 203-fn compiler_source()
  - `/api/compile`  : host-assisted fool-lang -> Wasm compilation (bootstrap.compile_source)
  - `/api/saved-g0` : saved G0 Wasm artifact (explicitly labeled saved_replay)

Then:
  1. Invokes the existing `node qa/browser_smoke.mjs` static WGSL audit intact
     for the `static_audit` mode row.
  2. Launches headless Chromium via Playwright (when available), opens the
     localhost page, runs `window.runFullBrowserVerification()`, and records
     explicitly separated mode rows:
       - browser_webgpu_live
       - physical_gpu
       - software_webgpu
       - saved_replay
       - static_audit
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import lzma
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bootstrap
from gpu.compiler import wgsl as compiler_wgsl

BROWSER_DIR = ROOT / "qa" / "draft17_browser"
SAVED_G0_PATH = ROOT / "gpu" / "compiler" / "results" / "draft15-gpu-compiler.wasm.json"
BROWSER_SMOKE_PATH = ROOT / "qa" / "browser_smoke.mjs"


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
            "sha256": hashlib.sha256(raw).hexdigest(),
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
    """Build scaling test inputs from 1 function up to the 203-fn compiler_source()."""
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


def make_handler(wgsl_payload: dict[str, Any], cases_payload: dict[str, Any]):
    saved_g0 = load_saved_g0()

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
            if self.path == "/" or self.path == "/index.html":
                self._send_bytes(
                    200,
                    "text/html; charset=utf-8",
                    (BROWSER_DIR / "index.html").read_bytes(),
                )
            elif self.path == "/harness.mjs":
                self._send_bytes(
                    200,
                    "application/javascript; charset=utf-8",
                    (BROWSER_DIR / "harness.mjs").read_bytes(),
                )
            elif self.path == "/api/wgsl":
                self._send_json(200, wgsl_payload)
            elif self.path == "/api/cases":
                self._send_json(200, cases_payload)
            elif self.path == "/api/saved-g0":
                if saved_g0 is None:
                    self._send_json(404, {"error": "saved G0 artifact not found"})
                else:
                    self._send_json(200, saved_g0)
            else:
                self._send_json(404, {"error": f"not found: {self.path}"})

        def do_POST(self) -> None:
            if self.path != "/api/compile":
                self._send_json(404, {"error": f"not found: {self.path}"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            try:
                req = json.loads(body.decode("utf-8"))
                source = req["source"]
                compiler_backend = "seed_c0"
                try:
                    wasm_bytes = bootstrap.compile_source(source)
                except RuntimeError as seed_err:
                    if saved_g0 is None:
                        raise seed_err
                    import tempfile

                    g0_bytes = base64.b64decode(saved_g0["wasm_base64"])
                    with tempfile.TemporaryDirectory(prefix="fool-d17-compile-") as td:
                        td_p = Path(td)
                        g0_p = td_p / "g0.wasm"
                        src_p = td_p / "input.fool"
                        out_p = td_p / "out.wasm"
                        g0_p.write_bytes(g0_bytes)
                        src_p.write_text(source, encoding="utf-8")
                        proc = subprocess.run(
                            [
                                "node",
                                str(ROOT / "bootstrap" / "host10.mjs"),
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
                        "mode": "host_compile",
                        "compiler_backend": compiler_backend,
                        "source_sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
                        "wasm_bytes": len(wasm_bytes),
                        "wasm_sha256": hashlib.sha256(wasm_bytes).hexdigest(),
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
        "status": "PASS" if proc.returncode == 0 and parsed.get("status") == "PASS" else "FAIL",
        "command": f"node {BROWSER_SMOKE_PATH.relative_to(ROOT)}",
        "returncode": proc.returncode,
        "report": parsed,
    }


def _find_chromium_executable() -> str | None:
    for candidate in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def run_playwright_verification(
    url: str,
    allow_software_fallback: bool = True,
) -> dict[str, Any]:
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        return {
            "available": False,
            "reason": f"playwright is not importable: {type(exc).__name__}: {exc}",
        }

    executable = _find_chromium_executable()
    launch_args = ["--enable-unsafe-webgpu"]
    if allow_software_fallback:
        launch_args.extend(["--use-gl=angle", "--use-angle=swiftshader"])

    launch_kwargs: dict[str, Any] = {"headless": True, "args": launch_args}
    if executable:
        launch_kwargs["executable_path"] = executable

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(**launch_kwargs)
            page = browser.new_page()
            console_errors: list[str] = []
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text)
                if msg.type == "error"
                else None,
            )
            page.goto(url, wait_until="networkidle")
            harness_report = page.evaluate(
                "async () => await window.runFullBrowserVerification()"
            )
            browser.close()
            return {
                "available": True,
                "executable": executable or "playwright-bundled-chromium",
                "launch_args": launch_args,
                "console_errors": console_errors,
                "report": harness_report,
            }
    except Exception as exc:
        return {
            "available": False,
            "executable": executable,
            "launch_args": launch_args,
            "reason": f"Chromium launch/execution failed: {type(exc).__name__}: {exc}",
        }


def run_verification(allow_software_fallback: bool = True) -> dict[str, Any]:
    static_audit = run_static_audit()
    wgsl_payload = export_wgsl_shaders()
    cases_payload = build_test_cases()

    handler = make_handler(wgsl_payload, cases_payload)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    url = f"http://127.0.0.1:{port}/"
    try:
        pw = run_playwright_verification(
            url, allow_software_fallback=allow_software_fallback
        )
    finally:
        server.shutdown()
        server.server_close()

    if not pw.get("available"):
        modes = {
            "browser_webgpu_live": {
                "status": "UNAVAILABLE",
                "detail": pw.get("reason", "Playwright/Chromium unavailable"),
            },
            "physical_gpu": {
                "status": "UNAVAILABLE",
                "detail": "Browser runtime unavailable",
            },
            "software_webgpu": {
                "status": "UNAVAILABLE",
                "detail": "Browser runtime unavailable",
            },
            "saved_replay": {
                "status": "UNAVAILABLE",
                "detail": "Browser runtime unavailable",
            },
            "static_audit": static_audit,
        }
        diagnostics = {
            "last_success_input": None,
            "first_shader_error": None,
            "requested_limits": {},
            "actual_limits": None,
            "repro_command": "python3 qa/draft17_browser_verify.py --json /tmp/d17_browser.json",
        }
        browser_report = None
    else:
        browser_report = pw["report"]
        b_modes = browser_report["modes"]
        modes = {
            "browser_webgpu_live": b_modes["browser_webgpu_live"],
            "physical_gpu": b_modes["physical_gpu"],
            "software_webgpu": b_modes["software_webgpu"],
            "saved_replay": b_modes["saved_replay"],
            "static_audit": static_audit,
        }
        webgpu = browser_report["webgpu"]
        diagnostics = {
            "last_success_input": webgpu.get("last_success_input"),
            "first_shader_error": webgpu.get("first_shader_error"),
            "requested_limits": webgpu.get("requested_limits", {}),
            "actual_limits": webgpu.get("actual_limits"),
            "repro_command": "python3 qa/draft17_browser_verify.py --json /tmp/d17_browser.json",
        }

    # Overall status: FAIL if any executed check failed; otherwise PASS.
    any_fail = any(m.get("status") == "FAIL" for m in modes.values())
    if browser_report is not None:
        if any(c.get("status") == "FAIL" for c in browser_report.get("compile_cases", [])):
            any_fail = True
        if browser_report.get("input_mutation", {}).get("status") == "FAIL":
            any_fail = True

    return {
        "schemaVersion": "fool-draft17-browser-verify/1",
        "status": "FAIL" if any_fail else "PASS",
        "wgsl_source_module": wgsl_payload["source_module"],
        "wgsl_shader_count": wgsl_payload["shader_count"],
        "playwright": {
            "available": pw.get("available", False),
            "executable": pw.get("executable"),
            "launch_args": pw.get("launch_args"),
            "console_errors": pw.get("console_errors", []),
            "reason": pw.get("reason"),
        },
        "modes": modes,
        "diagnostics": diagnostics,
        "browser_report": browser_report,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Draft 17 browser WebGPU verification runner"
    )
    parser.add_argument(
        "--json",
        dest="json_path",
        default=None,
        help="Optional path to write the structured JSON report",
    )
    parser.add_argument(
        "--no-software-fallback",
        action="store_true",
        help="Do not pass SwiftShader ANGLE flags to Chromium",
    )
    parser.add_argument(
        "--serve",
        type=int,
        default=None,
        help="Serve the localhost verification page interactively on the given port (0 for ephemeral)",
    )
    args = parser.parse_args(argv)

    if args.serve is not None:
        handler = make_handler(export_wgsl_shaders(), build_test_cases())
        server = http.server.ThreadingHTTPServer(("127.0.0.1", args.serve), handler)
        port = server.server_address[1]
        print(f"Serving Draft 17 browser verification at http://127.0.0.1:{port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0

    report = run_verification(allow_software_fallback=not args.no_software_fallback)
    out_text = json.dumps(report, indent=2) + "\n"
    if args.json_path:
        out_path = Path(args.json_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(out_text, encoding="utf-8")
    print(out_text, end="")
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
