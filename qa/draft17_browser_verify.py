#!/usr/bin/env python3
"""Draft 17/18: Automated localhost server + Playwright Chromium WebGPU verifier.

Starts an ephemeral localhost HTTP server serving:
  - `/`             : qa/draft17_browser/index.html
  - `/harness.mjs`  : qa/draft17_browser/harness.mjs
  - `/api/wgsl`     : real WGSL shaders exported directly from gpu/compiler/wgsl.py
  - `/api/cases`    : scaling test inputs from 1-fn up to 203-fn compiler_source()
  - `/api/compile`  : server_reference host-assisted fool-lang -> Wasm compilation
  - `/api/saved-g0` : saved G0 Wasm artifact (explicitly labeled saved_replay)

Modes reported independently:
  - `static_audit`
  - `browser_tokenize`
  - `browser_full_compile`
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

ALL_MODES = (
    "static_audit",
    "browser_tokenize",
    "browser_full_compile",
    "physical_gpu",
    "software_webgpu",
    "saved_replay",
    "server_reference",
)
DEFAULT_REQUIRED_MODES = (
    "static_audit",
    "browser_tokenize",
    "saved_replay",
    "server_reference",
)
VALID_STATUSES = ("PASS", "FAIL", "UNAVAILABLE")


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
            elif path == "/api/wgsl":
                self._send_json(200, wgsl_payload)
            elif path == "/api/cases":
                self._send_json(200, cases_payload)
            elif path == "/api/saved-g0":
                if saved_g0 is None:
                    self._send_json(404, {"error": "saved G0 artifact not found"})
                else:
                    self._send_json(200, saved_g0)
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
                    wasm_bytes = bootstrap.compile_source(source)
                except RuntimeError as seed_err:
                    if saved_g0 is None:
                        raise seed_err
                    import tempfile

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
                        "mode": "server_reference",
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
        "status": "PASS" if proc.returncode == 0 and isinstance(parsed, dict) and parsed.get("status") == "PASS" else "FAIL",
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


def _is_missing_browser_env_error(exc: Exception) -> bool:
    msg = str(exc)
    return (
        "Executable doesn't exist" in msg
        or "Please run the following command to download new browsers" in msg
        or "Failed to launch" in msg and "No such file or directory" in msg
    )


def run_playwright_verification(
    url: str,
    allow_software_fallback: bool = True,
    require_hardware: bool = False,
    timeout_ms: int = 120_000,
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

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(**launch_kwargs)
            browser_launched = True
            page = browser.new_page()
            page.set_default_timeout(timeout_ms)
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text)
                if msg.type == "error"
                else None,
            )
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.goto(target_url, wait_until="networkidle", timeout=timeout_ms)
            harness_report = page.evaluate(
                "async (opts) => await window.runFullBrowserVerification(opts)",
                {"requireHardware": require_hardware},
            )
            browser.close()
            return {
                "available": True,
                "failure_kind": None,
                "executable": executable or "playwright-bundled-chromium",
                "launch_args": launch_args,
                "console_errors": console_errors,
                "page_errors": page_errors,
                "report": harness_report,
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
            "runtime_error": f"{type(exc).__name__}: {exc}",
            "report": None,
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
) -> tuple[dict[str, dict[str, Any]], dict[str, Any], Any, list[str]]:
    validation_errors: list[str] = []

    # Case 1: Pre-launch environment genuinely unavailable
    if not pw.get("available") and pw.get("failure_kind", "unavailable") == "unavailable":
        reason = pw.get("reason", "Playwright/Chromium unavailable")
        modes = {
            "static_audit": static_audit,
            "browser_tokenize": {"status": "UNAVAILABLE", "detail": reason},
            "browser_full_compile": {
                "status": "UNAVAILABLE",
                "full_browser_compile_implemented": False,
                "detail": "Browser runtime unavailable",
            },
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
                "status": "UNAVAILABLE",
                "full_browser_compile_implemented": False,
                "detail": err_detail,
            },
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

    # Validate WebGPU / tokenize stage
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

    # Adapter classification from actually dispatched device evidence
    evidence = webgpu.get("dispatched_device_evidence")
    if isinstance(evidence, dict) and isinstance(evidence.get("adapter_classification"), dict):
        evidence_mode = evidence["adapter_classification"].get("mode", "unknown")
    elif isinstance(webgpu.get("adapter_classification"), dict):
        evidence_mode = webgpu["adapter_classification"].get("mode", "unknown")
    else:
        evidence_mode = "unknown"

    if webgpu_available and evidence_mode == "physical_gpu":
        physical_status = tokenize_status
        physical_detail = f"Hardware WebGPU device verified ({tokenize_status})"
    elif len(validation_errors) > 0 and require_hardware:
        physical_status = "FAIL"
        physical_detail = "; ".join(validation_errors)
    else:
        physical_status = "UNAVAILABLE"
        physical_detail = f"No verified hardware WebGPU device (observed adapter mode: {evidence_mode})"

    if webgpu_available and evidence_mode == "software_webgpu":
        software_status = tokenize_status
        software_detail = f"Software WebGPU device verified ({tokenize_status})"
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

    # browser_full_compile (explicitly separated; PR 1 does not implement it)
    b_modes = browser_report.get("modes") if isinstance(browser_report.get("modes"), dict) else {}
    bfc = b_modes.get("browser_full_compile")
    if isinstance(bfc, dict) and bfc.get("status") in VALID_STATUSES:
        full_compile_entry = dict(bfc)
    else:
        full_compile_entry = {
            "status": "UNAVAILABLE",
            "full_browser_compile_implemented": False,
            "detail": "In-browser full WebGPU Wasm compilation is not implemented",
        }

    all_validation_errors = sorted(set(tok_errors + srv_errors))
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

    diagnostics = {
        "last_success_input": webgpu.get("last_success_input"),
        "first_shader_error": webgpu.get("first_shader_error"),
        "requested_limits": webgpu.get("requested_limits", {}),
        "actual_limits": webgpu.get("actual_limits"),
        "validation_errors": all_validation_errors,
        "repro_command": "python3 qa/draft17_browser_verify.py --json /tmp/fool-browser.json",
    }
    return modes, diagnostics, browser_report, all_validation_errors


def run_verification(
    allow_software_fallback: bool = True,
    required_modes: list[str] | tuple[str, ...] | None = None,
    require_hardware: bool = False,
    static_only: bool = False,
    timeout_ms: int = 120_000,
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

    if static_only and req == ["static_audit"]:
        pw: dict[str, Any] = {
            "available": False,
            "failure_kind": "unavailable",
            "reason": "Skipped browser execution (--static-only)",
        }
    else:
        handler = make_handler(wgsl_payload, cases_payload)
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
            )
        finally:
            server.shutdown()
            server.server_close()

    modes, diagnostics, browser_report, validation_errors = _build_modes_from_playwright(
        pw=pw,
        static_audit=static_audit,
        expected_case_ids=expected_case_ids,
        require_hardware=effective_require_hw,
    )
    overall_status, exit_code = compute_overall_verdict(modes, req)

    return {
        "schemaVersion": "fool-draft18-browser-verify/1",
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
            "console_errors": pw.get("console_errors", []),
            "page_errors": pw.get("page_errors", []),
            "runtime_error": pw.get("runtime_error"),
            "reason": pw.get("reason"),
        },
        "modes": modes,
        "validation_errors": validation_errors,
        "diagnostics": diagnostics,
        "browser_report": browser_report,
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
        help="Explicitly require a mode (repeatable). Defaults to static_audit + browser_tokenize + saved_replay + server_reference.",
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
        default=120_000,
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
