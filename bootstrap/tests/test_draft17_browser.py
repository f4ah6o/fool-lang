"""Automated unit, negative & integration tests for Draft 17/18 browser WebGPU verification."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gpu.compiler import browser_bundle
from qa import draft17_browser_verify as d17b

EXPECTED_CASE_IDS = [
    "small_1fn",
    "small_2fn",
    "medium_8fn",
    "medium_16fn",
    "compiler_203fn",
]
EXPECTED_DYNAMIC_IDS = [
    "dyn_const",
    "dyn_branch",
    "dyn_loop",
    "dyn_call",
    "dyn_array",
    "dyn_syntax_error",
]
_VALID_203_G0_CACHE: bytes | None = None


def _get_real_203_g0_bytes() -> bytes:
    global _VALID_203_G0_CACHE
    if _VALID_203_G0_CACHE is None:
        saved = d17b.load_saved_g0()
        assert saved is not None
        _VALID_203_G0_CACHE = base64.b64decode(saved["wasm_base64"], validate=True)
    return _VALID_203_G0_CACHE


def _make_minimal_valid_wasm_1fn(export_name: str = "foo") -> bytes:
    """Build a valid 1-function Wasm 1.0 module (0 imports, 1 export, no ABI v2)."""
    name_b = export_name.encode("utf-8")
    type_sec = bytes([1, 5, 1, 0x60, 1, 0x7F, 1, 0x7F])  # (i32)->i32
    func_sec = bytes([3, 2, 1, 0])
    mem_sec = bytes([5, 3, 1, 0, 1])
    exp_payload = bytes([2, len(name_b)]) + name_b + bytes([0, 0, 6]) + b"memory" + bytes([2, 0])
    exp_sec = bytes([7, len(exp_payload)]) + exp_payload
    body = bytes([0, 0x20, 0, 0x0B])  # local.get 0; end
    code_payload = bytes([1, len(body)]) + body
    code_sec = bytes([10, len(code_payload)]) + code_payload
    return b"\x00asm\x01\x00\x00\x00" + type_sec + func_sec + mem_sec + exp_sec + code_sec


def _make_passing_offline_isolation() -> dict:
    return {
        "service_workers": "blocked",
        "context_isolated": True,
        "route_abort_installed": True,
        "scope": "context_wide",
        "monitored_scopes": ["page", "popups_and_tabs", "workers", "subresources"],
        "unmonitored_scopes": ["browser_internal_gpu_process_ipc"],
        "load_allowlist": list(d17b.OFFLINE_LOAD_ALLOWLIST),
        "load_phase_requests": [
            {"url": "http://127.0.0.1:8000/", "method": "GET", "resource_type": "document"},
            {"url": "http://127.0.0.1:8000/wgsl_bundle.json", "method": "GET", "resource_type": "fetch"},
        ],
        "disallowed_load_requests": [],
        "monitoring_window": {
            "started_before_compile": True,
            "ended_after_compile": True,
        },
        "injected_probe": {
            "url": "http://127.0.0.1:8000/api/offline-probe",
            "blocked": True,
            "recorded": True,
            "error": "TypeError: Failed to fetch",
        },
        "compile_network_requests": [],
    }


def _make_passing_offline_report(adapter_mode: str = "software_webgpu") -> dict:
    is_sw = adapter_mode == "software_webgpu"
    is_hw = adapter_mode == "physical_gpu"
    cls = {
        "info": {
            "vendor": "apple" if is_hw else ("google" if is_sw else ""),
            "architecture": "metal-3" if is_hw else "",
            "device": "Apple M4" if is_hw else "",
            "description": "Apple M4" if is_hw else ("Google SwiftShader" if is_sw else ""),
            "isFallbackAdapter": True if is_sw else (False if is_hw else None),
            "fallback_flag_present": is_sw or is_hw,
        },
        "classification": "hardware" if is_hw else ("software" if is_sw else "unknown"),
        "isSoftware": is_sw,
        "isHardware": is_hw,
        "contradictory": False,
        "mode": adapter_mode,
    }
    g0_bytes = _get_real_203_g0_bytes()
    g0_sha = hashlib.sha256(g0_bytes).hexdigest()
    g0_b64 = base64.b64encode(g0_bytes).decode("ascii")
    compiler_src_bytes = d17b._get_compiler_source_bytes()
    compiler_src_sha = hashlib.sha256(compiler_src_bytes).hexdigest()

    ssot_bundle = browser_bundle.build_browser_bundle()
    core_shaders = [
        {
            "name": name,
            "packed": bool(spec["packed"]),
            "sha256": spec["sha256"],
            "bytes": spec["bytes"],
            "ok": True,
            "error_count": 0,
            "warning_count": 0,
            "errors": [],
        }
        for name, spec in ssot_bundle["shaders"].items()
        if (not name.startswith("scan_u32_") and not name.startswith("scan_i32_"))
        or name in ("scan_u32_1", "scan_i32_1")
    ]

    dynamic_cases = []
    for idx, cid in enumerate(EXPECTED_DYNAMIC_IDS):
        if cid == "dyn_syntax_error":
            dynamic_cases.append(
                {
                    "id": cid,
                    "category": "syntax_error",
                    "expect_rejected": True,
                    "input_bytes": 40,
                    "input_sha256": hashlib.sha256(f"in-{cid}".encode()).hexdigest(),
                    "compile_status": "rejected",
                    "diagnostics": [{"code": "E0001", "severity": "error", "start": 25, "end": 26, "args": []}],
                    "wasm_bytes": 0,
                    "wasm_valid": False,
                    "status": "PASS",
                }
            )
        else:
            dynamic_cases.append(
                {
                    "id": cid,
                    "category": cid.replace("dyn_", ""),
                    "input_bytes": 60 + idx,
                    "input_sha256": hashlib.sha256(f"in-{cid}".encode()).hexdigest(),
                    "compile_status": "ok",
                    "function_count": 2 if cid == "dyn_call" else 1,
                    "wasm_bytes": 80 + idx,
                    "wasm_sha256": hashlib.sha256(f"out-{cid}".encode()).hexdigest(),
                    "wasm_valid": True,
                    "export_count": 2 if cid == "dyn_call" else 1,
                    "exec_ok": True,
                    "status": "PASS",
                }
            )

    ladder_cases = []
    for r in d17b.LADDER_RUNGS_FULL:
        if r == 203:
            ladder_cases.append(
                {
                    "id": "ladder_203fn",
                    "rung": 203,
                    "function_count": 203,
                    "input_bytes": len(compiler_src_bytes),
                    "input_sha256": compiler_src_sha,
                    "wasm_bytes": len(g0_bytes),
                    "wasm_sha256": g0_sha,
                    "wasm_valid": True,
                    "export_count": 204,
                    "status": "PASS",
                }
            )
        else:
            ladder_cases.append(
                {
                    "id": f"ladder_{r}fn",
                    "rung": r,
                    "function_count": r,
                    "input_bytes": 50 * r,
                    "input_sha256": hashlib.sha256(f"lad-in-{r}".encode()).hexdigest(),
                    "wasm_bytes": 60 + 20 * r,
                    "wasm_sha256": hashlib.sha256(f"lad-out-{r}".encode()).hexdigest(),
                    "wasm_valid": True,
                    "export_count": r + 1,
                    "status": "PASS",
                }
            )

    return {
        "schemaVersion": "fool-draft18-offline-full-compile/1",
        "available": True,
        "adapter_classification": cls,
        "dispatched_device_evidence": {
            "device_label": "fool-draft18-full-compiler",
            "adapter_classification": cls,
            "dispatches_executed": 120,
            "readbacks_executed": 40,
            "device_lost": None,
            "uncaptured_error_count": 0,
        },
        "shader_validation": {
            "validated_count": len(core_shaders),
            "first_shader_error": None,
            "shader_compilation": core_shaders,
        },
        "dynamic_cases": dynamic_cases,
        "input_mutation": {
            "mode": "browser_full_compile",
            "status": "PASS",
            "base": {"status": "PASS", "wasm_sha256": "1" * 64},
            "mutated": {"status": "PASS", "wasm_sha256": "2" * 64},
            "wasm_changed": True,
            "result_changed": True,
        },
        "determinism": {
            "status": "PASS",
            "byte_identical": True,
            "wasm_bytes": 64,
            "run1_sha256": "b" * 64,
            "run2_sha256": "b" * 64,
        },
        "gpu_corruption_negative": {
            "status": "PASS",
            "detected": True,
            "wasm_valid_on_corrupted": False,
        },
        "gpu_ir_corruption_negative": {
            "status": "PASS",
            "detected": True,
            "compile_status": "unsupported",
            "bad_ops_count": 1,
            "first_bad_op": {"index": 0, "op": 0xFE, "imm": 0, "state": 2},
        },
        "ladder_cases": ladder_cases,
        "compiler_203_g0": {
            "input_bytes": len(compiler_src_bytes),
            "input_sha256": compiler_src_sha,
            "function_count": 203,
            "wasm_bytes": len(g0_bytes),
            "wasm_sha256": g0_sha,
            "wasm_valid": True,
            "export_count": 204,
            "wasm_base64": g0_b64,
        },
        "device_lost": None,
        "uncaptured_errors": [],
        "error": None,
    }


def _make_passing_browser_report(adapter_mode: str = "software_webgpu") -> dict:
    is_sw = adapter_mode == "software_webgpu"
    is_hw = adapter_mode == "physical_gpu"
    cls = {
        "info": {
            "vendor": "apple" if is_hw else ("google" if is_sw else ""),
            "architecture": "metal-3" if is_hw else "",
            "device": "Apple M4" if is_hw else "",
            "description": "Apple M4" if is_hw else ("Google SwiftShader" if is_sw else ""),
            "isFallbackAdapter": True if is_sw else (False if is_hw else None),
            "fallback_flag_present": is_sw or is_hw,
        },
        "classification": "hardware" if is_hw else ("software" if is_sw else "unknown"),
        "isSoftware": is_sw,
        "isHardware": is_hw,
        "contradictory": False,
        "mode": adapter_mode,
    }
    dispatch_cases = [
        {
            "id": cid,
            "fn_count": 1,
            "source_bytes": 42,
            "workgroups": 1,
            "scan_sum": 10,
            "token_count": 10,
            "readback_bytes": 504,
            "elapsed_ms": 1.2,
            "dispatch_ok": True,
            "tokenize_correctness": {"status": "PASS", "expected_count": 10, "actual_count": 10, "exact_match": True},
            "status": "PASS",
        }
        for cid in EXPECTED_CASE_IDS
    ]
    compile_cases = [
        {
            "id": cid,
            "fn_count": 1,
            "source_bytes": 42,
            "wasm_bytes": 64,
            "wasm_sha256": "a" * 64,
            "wasm_valid": True,
            "exec_result": 42,
            "exec_expected": 42,
            "exec_ok": True,
            "mode": "server_reference",
            "compilation_host": "server_reference",
            "status": "PASS",
        }
        for cid in EXPECTED_CASE_IDS
    ]
    return {
        "schemaVersion": "fool-draft18-browser-harness/2",
        "webgpu": {
            "available": True,
            "adapter_classification": cls,
            "dispatched_device_evidence": {
                "device_label": "fool-draft18-device",
                "adapter_classification": cls,
                "dispatches_executed": len(EXPECTED_CASE_IDS) + 6,
                "readbacks_executed": len(EXPECTED_CASE_IDS) + 6,
                "device_lost": None,
                "uncaptured_error_count": 0,
            },
            "shader_compilation": [{"name": "tokenize", "ok": True, "error_count": 0}],
            "first_shader_error": None,
            "pipeline_created": True,
            "dispatch_cases": dispatch_cases,
            "tokenize_mutation_checks": {
                "status": "PASS",
                "checks": [
                    {"mutation": "all_zero", "detected": True},
                    {"mutation": "trailing_missing", "detected": True},
                    {"mutation": "same_count_shifted_span", "detected": True},
                ],
            },
            "last_success_input": "compiler_203fn",
            "device_lost": None,
            "uncaptured_errors": [],
        },
        "compile_cases": compile_cases,
        "input_mutation": {
            "mode": "server_reference",
            "status": "PASS",
            "wasm_changed": True,
            "result_changed": True,
        },
        "saved_replay": {
            "status": "PASS",
            "mode": "saved_replay",
            "wasm_bytes": 56423,
            "wasm_valid": True,
            "sha256_match": True,
        },
    }


def _make_passing_pw(
    adapter_mode: str = "software_webgpu",
    full_compile_adapter_mode: str | None = None,
) -> dict:
    fc_mode = full_compile_adapter_mode if full_compile_adapter_mode is not None else adapter_mode
    return {
        "available": True,
        "failure_kind": None,
        "service_workers": "blocked",
        "offline_network_requests": [],
        "offline_isolation": _make_passing_offline_isolation(),
        "report": _make_passing_browser_report(adapter_mode),
        "offline_full_compile": _make_passing_offline_report(fc_mode),
    }


class TestDraft18BrowserBundle(unittest.TestCase):
    """SSOT WGSL browser bundle exporter & 3-binding storage-pool packer tests."""

    def test_bundle_ssot_and_storage_binding_cap(self) -> None:
        bundle = browser_bundle.build_browser_bundle()
        self.assertEqual(bundle["schemaVersion"], browser_bundle.SCHEMA_VERSION)
        self.assertGreaterEqual(bundle["shader_count"], 60)
        # All packed shaders must be mechanically reduced to 3 bindings, and
        # every shader in the bundle must fit within maxStorageBuffersPerShaderStage=8.
        for name, spec in bundle["shaders"].items():
            self.assertGreater(
                spec["original_binding_count"],
                0,
                f"shader {name} parsed 0 bindings",
            )
            self.assertEqual(
                [b["slot"] for b in spec["bindings"]],
                list(range(spec["original_binding_count"])),
                f"shader {name} has non-contiguous bindings: {spec['bindings']}",
            )
            self.assertLessEqual(
                spec["binding_count"],
                8,
                f"shader {name} exceeds 8 storage bindings ({spec['binding_count']})",
            )
            if spec["packed"]:
                self.assertEqual(spec["binding_count"], 3, name)
                self.assertIn("fool_ro_pool", spec["code"])
                self.assertIn("fool_rw_pool", spec["code"])
                self.assertIn("fool_pool_meta", spec["code"])
        self.assertEqual(bundle["shaders"]["program_ops"]["binding_count"], 5)
        self.assertEqual(bundle["shaders"]["program_bytes"]["binding_count"], 4)
        for must_be_packed in (
            "scatter_tokens",
            "pir_cap",
            "pir_decl",
            "pir_call_scan",
            "pir_graph",
            "pir_front",
        ):
            self.assertIn(must_be_packed, bundle["packed_shaders"])
        # Static bundle must never embed per-input Wasm or answers
        for forbidden_key in ("wasm_base64", "wasm_lzma_base64", "tokens", "answers"):
            self.assertNotIn(forbidden_key, bundle)

    def test_bundle_export_determinism_and_cli_check(self) -> None:
        s1 = browser_bundle.serialize_bundle(browser_bundle.build_browser_bundle())
        s2 = browser_bundle.serialize_bundle(browser_bundle.build_browser_bundle())
        self.assertEqual(s1, s2)

        with tempfile.TemporaryDirectory(prefix="fool-d18-bundle-") as td:
            out_path = Path(td) / "wgsl_bundle.json"
            self.assertEqual(browser_bundle.main(["--check-determinism"]), 0)
            self.assertEqual(browser_bundle.main(["--out", str(out_path)]), 0)
            self.assertEqual(browser_bundle.main(["--check", str(out_path)]), 0)
            # Mutate the bundle file and verify --check fails
            out_path.write_text(out_path.read_text(encoding="utf-8") + " ", encoding="utf-8")
            self.assertEqual(browser_bundle.main(["--check", str(out_path)]), 1)


class TestDraft17BrowserArtifacts(unittest.TestCase):
    def test_wgsl_bundle_shares_repo_shaders(self) -> None:
        bundle = d17b.export_wgsl_shaders()
        self.assertEqual(bundle["source_module"], "gpu/compiler/wgsl.py")
        self.assertGreaterEqual(bundle["shader_count"], 11)
        names = set(bundle["shaders"].keys())
        for required in ("tokenize", "parser", "emit_ir", "typecheck", "control_flow"):
            self.assertIn(required, names)
            self.assertGreater(bundle["shaders"][required]["bytes"], 0)

    def test_scaling_cases_include_small_to_203fn(self) -> None:
        payload = d17b.build_test_cases()
        ids = [c["id"] for c in payload["cases"]]
        self.assertEqual(ids, EXPECTED_CASE_IDS)
        c203 = payload["cases"][-1]
        self.assertEqual(c203["fn_count"], 203)
        self.assertEqual(len(c203["source"].encode("utf-8")), 324257)

    def test_offline_payload_is_dynamic_and_covers_full_ladder(self) -> None:
        p1 = d17b.build_offline_full_compile_payload()
        p2 = d17b.build_offline_full_compile_payload()
        self.assertNotEqual(p1["tag"], p2["tag"])
        self.assertEqual([c["id"] for c in p1["dynamicCases"]], EXPECTED_DYNAMIC_IDS)
        self.assertEqual([c["rung"] for c in p1["ladderCases"]], list(d17b.LADDER_RUNGS_FULL))
        self.assertEqual(len(p1["ladderCases"][-1]["source"].encode("utf-8")), 324257)

    def test_static_audit_intact(self) -> None:
        audit = d17b.run_static_audit()
        if shutil.which("node") is None:
            self.assertEqual(audit["status"], "UNAVAILABLE")
        else:
            self.assertEqual(audit["status"], "PASS")
            self.assertTrue(audit["report"]["all_private_limits_ok"])

    def test_saved_g0_separated_mode_label(self) -> None:
        g0 = d17b.load_saved_g0()
        self.assertIsNotNone(g0)
        assert g0 is not None
        self.assertEqual(g0["mode"], "saved_replay")
        self.assertGreater(g0["wasm_bytes"], 50000)


class TestDraft18VerdictAndNegativeCases(unittest.TestCase):
    """Direct run_verification() tests for PR 1 & PR 2 verdict, precedence, and negative cases."""

    def test_regression_playwright_unavailable_must_not_pass(self) -> None:
        with (
            mock.patch.object(d17b, "run_static_audit", return_value={"status": "PASS"}),
            mock.patch.object(
                d17b,
                "run_playwright_verification",
                return_value={
                    "available": False,
                    "failure_kind": "unavailable",
                    "reason": "playwright not installed",
                },
            ),
        ):
            report = d17b.run_verification()
            self.assertEqual(report["status"], "UNAVAILABLE")
            self.assertEqual(report["exit_code"], 77)
            self.assertEqual(report["modes"]["static_audit"]["status"], "PASS")
            self.assertEqual(report["modes"]["browser_tokenize"]["status"], "UNAVAILABLE")
            self.assertEqual(report["modes"]["browser_full_compile"]["status"], "UNAVAILABLE")

    def test_static_only_mode_passes_without_browser(self) -> None:
        with mock.patch.object(d17b, "run_static_audit", return_value={"status": "PASS"}):
            report = d17b.run_verification(static_only=True)
            self.assertEqual(report["status"], "PASS")
            self.assertEqual(report["exit_code"], 0)
            self.assertEqual(report["required_modes"], ["static_audit"])
            self.assertEqual(report["modes"]["browser_tokenize"]["status"], "UNAVAILABLE")
            self.assertEqual(report["modes"]["browser_full_compile"]["status"], "UNAVAILABLE")

    def test_fail_takes_precedence_over_unavailable(self) -> None:
        modes = {
            "static_audit": {"status": "FAIL"},
            "browser_tokenize": {"status": "UNAVAILABLE"},
            "saved_replay": {"status": "PASS"},
        }
        status, rc = d17b.compute_overall_verdict(
            modes, ["static_audit", "browser_tokenize", "saved_replay"]
        )
        self.assertEqual(status, "FAIL")
        self.assertEqual(rc, 1)

    def test_optional_physical_gpu_absence_does_not_fail_software_run(self) -> None:
        good_pw = _make_passing_pw("software_webgpu")
        with (
            mock.patch.object(d17b, "run_static_audit", return_value={"status": "PASS"}),
            mock.patch.object(d17b, "run_playwright_verification", return_value=good_pw),
            mock.patch.object(d17b, "run_browser_g0_self_exec", return_value={"status": "PASS"}),
            mock.patch.object(d17b, "run_browser_g0_fixed_point", return_value={"status": "PASS"}),
        ):
            report = d17b.run_verification()
            self.assertEqual(report["status"], "PASS")
            self.assertEqual(report["exit_code"], 0)
            self.assertEqual(report["modes"]["physical_gpu"]["status"], "UNAVAILABLE")
            self.assertEqual(report["modes"]["software_webgpu"]["status"], "PASS")
            self.assertEqual(report["modes"]["browser_tokenize"]["status"], "PASS")
            self.assertEqual(report["modes"]["browser_full_compile"]["status"], "PASS")

    def test_require_hardware_forbids_swiftshader_flags_and_returns_77_on_software(self) -> None:
        hw_args = d17b.build_chromium_launch_args(
            allow_software_fallback=True, require_hardware=True
        )
        self.assertNotIn("--use-angle=swiftshader", hw_args)
        self.assertNotIn("--use-gl=angle", hw_args)

        sw_pw = _make_passing_pw("software_webgpu")
        with (
            mock.patch.object(d17b, "run_static_audit", return_value={"status": "PASS"}),
            mock.patch.object(d17b, "run_playwright_verification", return_value=sw_pw) as mocked_pw,
            mock.patch.object(d17b, "run_browser_g0_self_exec", return_value={"status": "PASS"}),
            mock.patch.object(d17b, "run_browser_g0_fixed_point", return_value={"status": "PASS"}),
        ):
            report = d17b.run_verification(require_hardware=True)
            self.assertEqual(report["status"], "UNAVAILABLE")
            self.assertEqual(report["exit_code"], 77)
            self.assertEqual(report["modes"]["physical_gpu"]["status"], "UNAVAILABLE")
            _, kwargs = mocked_pw.call_args
            self.assertTrue(kwargs["require_hardware"])
            self.assertFalse(kwargs["allow_software_fallback"])

    def test_offline_full_compile_negative_cases_are_fail(self) -> None:
        """PR 2 negative tests: network leakage, GPU corruption miss, non-determinism, missing rung."""
        cases = []

        # 1. Network request attempted during offline compile (e.g. /api/compile)
        pw1 = _make_passing_pw()
        pw1["offline_network_requests"] = [
            {"url": "http://127.0.0.1:8000/api/compile", "method": "POST", "resource_type": "fetch"}
        ]
        cases.append(("offline_network_leak", pw1))

        # 2. GPU output corruption negative test failed to detect corruption
        pw2 = _make_passing_pw()
        pw2["offline_full_compile"]["gpu_corruption_negative"]["detected"] = False
        pw2["offline_full_compile"]["gpu_corruption_negative"]["status"] = "FAIL"
        cases.append(("gpu_corruption_undetected", pw2))

        # 3. 2x determinism mismatch
        pw3 = _make_passing_pw()
        pw3["offline_full_compile"]["determinism"]["byte_identical"] = False
        pw3["offline_full_compile"]["determinism"]["status"] = "FAIL"
        cases.append(("determinism_mismatch", pw3))

        # 4. Missing 203-fn rung in ladder_cases
        pw4 = _make_passing_pw()
        pw4["offline_full_compile"]["ladder_cases"].pop()
        cases.append(("missing_203fn_rung", pw4))

        # 5. Missing dynamic syntax error case
        pw5 = _make_passing_pw()
        pw5["offline_full_compile"]["dynamic_cases"].pop()
        cases.append(("missing_dyn_syntax_error", pw5))

        # 6. Phase 2 GPU-emitted IR corruption negative test failed
        pw6 = _make_passing_pw()
        pw6["offline_full_compile"]["gpu_ir_corruption_negative"]["detected"] = False
        pw6["offline_full_compile"]["gpu_ir_corruption_negative"]["status"] = "FAIL"
        cases.append(("gpu_ir_corruption_undetected", pw6))

        for label, bad_pw in cases:
            with self.subTest(case=label):
                with (
                    mock.patch.object(d17b, "run_static_audit", return_value={"status": "PASS"}),
                    mock.patch.object(d17b, "run_playwright_verification", return_value=bad_pw),
                    mock.patch.object(d17b, "run_browser_g0_self_exec", return_value={"status": "PASS"}) as m_se,
                    mock.patch.object(d17b, "run_browser_g0_fixed_point", return_value={"status": "PASS"}) as m_fp,
                ):
                    report = d17b.run_verification()
                    self.assertEqual(report["status"], "FAIL", f"{label} did not FAIL")
                    self.assertEqual(report["exit_code"], 1)
                    self.assertEqual(report["modes"]["browser_full_compile"]["status"], "FAIL")
                    # Upstream browser_full_compile FAIL must block downstream PASS
                    self.assertEqual(report["modes"]["browser_g0_self_exec"]["status"], "FAIL")
                    self.assertEqual(report["modes"]["browser_g0_fixed_point"]["status"], "FAIL")
                    m_se.assert_not_called()
                    m_fp.assert_not_called()

    def test_counterexample_empty_g0_and_forged_fields_must_fail(self) -> None:
        """Exact regression for review §3.A counterexample (empty G0, None net reqs, dummy shaders)."""
        counterexample_report = {
            "available": True,
            "shader_validation": {
                "first_shader_error": None,
                "shader_compilation": [{"ok": True} for _ in range(25)],
            },
            "dynamic_cases": [{"id": cid, "status": "PASS"} for cid in EXPECTED_DYNAMIC_IDS],
            "input_mutation": {"status": "PASS", "wasm_changed": True, "result_changed": True},
            "determinism": {"status": "PASS", "byte_identical": True},
            "gpu_corruption_negative": {"status": "PASS", "detected": True},
            "ladder_cases": [{"id": f"ladder_{r}fn", "status": "PASS"} for r in d17b.LADDER_RUNGS_FULL],
            "compiler_203_g0": {
                "wasm_base64": "",
                "wasm_sha256": hashlib.sha256(b"").hexdigest(),
                "function_count": 203,
            },
        }
        entry, errs, g0 = d17b.validate_offline_full_compile(
            counterexample_report,
            offline_network_requests=None,
            expected_dynamic_ids=EXPECTED_DYNAMIC_IDS,
            offline_isolation=None,
        )
        self.assertEqual(entry["status"], "FAIL")
        self.assertIsNone(g0)
        self.assertGreaterEqual(len(errs), 5)

    def test_single_field_drop_and_wasm_abi_negative_cases(self) -> None:
        """Dropping or forging any single critical field from a complete valid report must FAIL."""
        # Baseline complete report must PASS
        base_report = _make_passing_offline_report("software_webgpu")
        base_iso = _make_passing_offline_isolation()
        ok_entry, ok_errs, ok_g0 = d17b.validate_offline_full_compile(
            base_report,
            offline_network_requests=[],
            expected_dynamic_ids=EXPECTED_DYNAMIC_IDS,
            offline_isolation=base_iso,
        )
        self.assertEqual(ok_entry["status"], "PASS", ok_errs)
        self.assertIsNotNone(ok_g0)
        self.assertEqual(ok_entry["g0_wasm_inspection"]["function_export_count"], 203)
        self.assertTrue(ok_entry["g0_wasm_inspection"]["has_memory_export"])
        self.assertEqual(ok_entry["g0_wasm_inspection"]["import_count"], 0)

        mutations: list[tuple[str, dict, list | None, dict | None]] = []

        # 1. offline_network_requests=None (must not be coerced to [])
        mutations.append(("offline_reqs_none", copy.deepcopy(base_report), None, copy.deepcopy(base_iso)))

        # 2. Missing offline_isolation
        mutations.append(("missing_offline_isolation", copy.deepcopy(base_report), [], None))

        # 3. Injected probe not blocked
        iso_nb = copy.deepcopy(base_iso)
        iso_nb["injected_probe"]["blocked"] = False
        mutations.append(("probe_not_blocked", copy.deepcopy(base_report), [], iso_nb))

        # 4. Injected probe not recorded
        iso_nr = copy.deepcopy(base_iso)
        iso_nr["injected_probe"]["recorded"] = False
        mutations.append(("probe_not_recorded", copy.deepcopy(base_report), [], iso_nr))

        # 5. Context not isolated
        iso_ni = copy.deepcopy(base_iso)
        iso_ni["context_isolated"] = False
        mutations.append(("context_not_isolated", copy.deepcopy(base_report), [], iso_ni))

        # 6. Disallowed load request during offline context init
        iso_dl = copy.deepcopy(base_iso)
        iso_dl["disallowed_load_requests"] = [{"url": "http://127.0.0.1:8000/api/saved-g0"}]
        mutations.append(("disallowed_load_req", copy.deepcopy(base_report), [], iso_dl))

        # 7. Missing dispatched_device_evidence
        r_ev = copy.deepcopy(base_report)
        r_ev["dispatched_device_evidence"] = None
        mutations.append(("missing_device_evidence", r_ev, [], copy.deepcopy(base_iso)))

        # 8. Zero dispatches executed
        r_zd = copy.deepcopy(base_report)
        r_zd["dispatched_device_evidence"]["dispatches_executed"] = 0
        mutations.append(("zero_dispatches", r_zd, [], copy.deepcopy(base_iso)))

        # 9. Missing one SSOT core shader
        r_sh = copy.deepcopy(base_report)
        r_sh["shader_validation"]["shader_compilation"].pop()
        mutations.append(("missing_ssot_shader", r_sh, [], copy.deepcopy(base_iso)))

        # 10. Wrong SSOT shader sha256
        r_sh2 = copy.deepcopy(base_report)
        r_sh2["shader_validation"]["shader_compilation"][0]["sha256"] = "0" * 64
        mutations.append(("wrong_ssot_shader_sha", r_sh2, [], copy.deepcopy(base_iso)))

        # 11. Wrong ladder order
        r_ord = copy.deepcopy(base_report)
        r_ord["ladder_cases"][0], r_ord["ladder_cases"][1] = (
            r_ord["ladder_cases"][1],
            r_ord["ladder_cases"][0],
        )
        mutations.append(("wrong_ladder_order", r_ord, [], copy.deepcopy(base_iso)))

        # 12. Unexpected extra ladder case
        r_ext = copy.deepcopy(base_report)
        extra = copy.deepcopy(r_ext["ladder_cases"][0])
        extra["id"] = "ladder_999fn"
        r_ext["ladder_cases"].append(extra)
        mutations.append(("unexpected_ladder_id", r_ext, [], copy.deepcopy(base_iso)))

        # 13. ladder_203fn input_sha256 does not match bootstrap.compiler_source()
        r_src = copy.deepcopy(base_report)
        r_src["ladder_cases"][-1]["input_sha256"] = "f" * 64
        mutations.append(("ladder_203_source_mismatch", r_src, [], copy.deepcopy(base_iso)))

        # 14. ladder_203fn wasm_sha256 does not match compiler_203_g0 (swapped output)
        r_swp = copy.deepcopy(base_report)
        r_swp["ladder_cases"][-1]["wasm_sha256"] = "e" * 64
        mutations.append(("ladder_203_g0_hash_mismatch", r_swp, [], copy.deepcopy(base_iso)))

        # 15. Valid Wasm 1.0 module but wrong ABI (1-fn module pretending to be 203-fn G0)
        wrong_abi = _make_minimal_valid_wasm_1fn("not_compiler")
        wrong_sha = hashlib.sha256(wrong_abi).hexdigest()
        r_abi = copy.deepcopy(base_report)
        r_abi["compiler_203_g0"]["wasm_base64"] = base64.b64encode(wrong_abi).decode("ascii")
        r_abi["compiler_203_g0"]["wasm_bytes"] = len(wrong_abi)
        r_abi["compiler_203_g0"]["wasm_sha256"] = wrong_sha
        r_abi["ladder_cases"][-1]["wasm_bytes"] = len(wrong_abi)
        r_abi["ladder_cases"][-1]["wasm_sha256"] = wrong_sha
        mutations.append(("valid_wasm_wrong_abi", r_abi, [], copy.deepcopy(base_iso)))

        # 16. Corrupted Wasm header (8-byte stub only)
        stub = b"\x00asm\x01\x00\x00\x00"
        stub_sha = hashlib.sha256(stub).hexdigest()
        r_stub = copy.deepcopy(base_report)
        r_stub["compiler_203_g0"]["wasm_base64"] = base64.b64encode(stub).decode("ascii")
        r_stub["compiler_203_g0"]["wasm_bytes"] = len(stub)
        r_stub["compiler_203_g0"]["wasm_sha256"] = stub_sha
        r_stub["ladder_cases"][-1]["wasm_bytes"] = len(stub)
        r_stub["ladder_cases"][-1]["wasm_sha256"] = stub_sha
        mutations.append(("stub_wasm_only", r_stub, [], copy.deepcopy(base_iso)))

        # 17. Invalid non-Base64 string
        r_b64 = copy.deepcopy(base_report)
        r_b64["compiler_203_g0"]["wasm_base64"] = "!!!not-base64!!!"
        mutations.append(("invalid_base64", r_b64, [], copy.deepcopy(base_iso)))

        # 18. Missing Phase 2 GPU-IR corruption negative check
        r_ir = copy.deepcopy(base_report)
        r_ir["gpu_ir_corruption_negative"] = None
        mutations.append(("missing_gpu_ir_corruption_neg", r_ir, [], copy.deepcopy(base_iso)))

        for label, rep, reqs, iso in mutations:
            with self.subTest(case=label):
                entry, errs, g0 = d17b.validate_offline_full_compile(
                    rep,
                    offline_network_requests=reqs,
                    expected_dynamic_ids=EXPECTED_DYNAMIC_IDS,
                    offline_isolation=iso,
                )
                self.assertEqual(entry["status"], "FAIL", f"{label} unexpectedly passed")
                self.assertIsNone(g0, f"{label} must not return g0_bytes on FAIL")
                self.assertGreater(len(errs), 0)

    def test_per_stage_device_evidence_mismatch_and_hardware_rules(self) -> None:
        """Review §3.B: per-stage device evidence for tokenize vs offline_full_compile."""
        # 1. Both stages PASS on physical_gpu -> physical_gpu=PASS, software_webgpu=UNAVAILABLE
        pw_hw = _make_passing_pw("physical_gpu", "physical_gpu")
        with (
            mock.patch.object(d17b, "run_static_audit", return_value={"status": "PASS"}),
            mock.patch.object(d17b, "run_playwright_verification", return_value=pw_hw),
            mock.patch.object(d17b, "run_browser_g0_self_exec", return_value={"status": "PASS"}),
            mock.patch.object(d17b, "run_browser_g0_fixed_point", return_value={"status": "PASS"}),
        ):
            rep = d17b.run_verification(require_hardware=True)
            self.assertEqual(rep["status"], "PASS")
            self.assertEqual(rep["exit_code"], 0)
            self.assertEqual(rep["modes"]["physical_gpu"]["status"], "PASS")
            self.assertEqual(rep["modes"]["software_webgpu"]["status"], "UNAVAILABLE")

        # 2. hw tokenize + sw full_compile -> physical_gpu=FAIL, software_webgpu=FAIL
        pw_hw_sw = _make_passing_pw("physical_gpu", "software_webgpu")
        with (
            mock.patch.object(d17b, "run_static_audit", return_value={"status": "PASS"}),
            mock.patch.object(d17b, "run_playwright_verification", return_value=pw_hw_sw),
            mock.patch.object(d17b, "run_browser_g0_self_exec", return_value={"status": "PASS"}),
            mock.patch.object(d17b, "run_browser_g0_fixed_point", return_value={"status": "PASS"}),
        ):
            rep = d17b.run_verification(require_hardware=True)
            self.assertEqual(rep["status"], "FAIL")
            self.assertEqual(rep["exit_code"], 1)
            self.assertEqual(rep["modes"]["physical_gpu"]["status"], "FAIL")
            self.assertEqual(rep["modes"]["software_webgpu"]["status"], "FAIL")

        # 3. sw tokenize + hw full_compile -> physical_gpu=FAIL, software_webgpu=FAIL
        pw_sw_hw = _make_passing_pw("software_webgpu", "physical_gpu")
        with (
            mock.patch.object(d17b, "run_static_audit", return_value={"status": "PASS"}),
            mock.patch.object(d17b, "run_playwright_verification", return_value=pw_sw_hw),
            mock.patch.object(d17b, "run_browser_g0_self_exec", return_value={"status": "PASS"}),
            mock.patch.object(d17b, "run_browser_g0_fixed_point", return_value={"status": "PASS"}),
        ):
            rep = d17b.run_verification(require_hardware=True)
            self.assertEqual(rep["status"], "FAIL")
            self.assertEqual(rep["exit_code"], 1)
            self.assertEqual(rep["modes"]["physical_gpu"]["status"], "FAIL")

        # 4. unknown adapter on both stages -> physical_gpu=UNAVAILABLE, software_webgpu=UNAVAILABLE
        pw_unk = _make_passing_pw("unknown", "unknown")
        with (
            mock.patch.object(d17b, "run_static_audit", return_value={"status": "PASS"}),
            mock.patch.object(d17b, "run_playwright_verification", return_value=pw_unk),
            mock.patch.object(d17b, "run_browser_g0_self_exec", return_value={"status": "PASS"}),
            mock.patch.object(d17b, "run_browser_g0_fixed_point", return_value={"status": "PASS"}),
        ):
            rep = d17b.run_verification(require_hardware=True)
            self.assertEqual(rep["status"], "UNAVAILABLE")
            self.assertEqual(rep["exit_code"], 77)
            self.assertEqual(rep["modes"]["physical_gpu"]["status"], "UNAVAILABLE")
            self.assertEqual(rep["modes"]["software_webgpu"]["status"], "UNAVAILABLE")

        # 5. hw tokenize + full_compile not run (None) -> physical_gpu=UNAVAILABLE
        pw_norun = _make_passing_pw("physical_gpu", "physical_gpu")
        pw_norun["offline_full_compile"] = None
        with (
            mock.patch.object(d17b, "run_static_audit", return_value={"status": "PASS"}),
            mock.patch.object(d17b, "run_playwright_verification", return_value=pw_norun),
        ):
            rep = d17b.run_verification(require_hardware=True)
            self.assertEqual(rep["status"], "UNAVAILABLE")
            self.assertEqual(rep["exit_code"], 77)
            self.assertEqual(rep["modes"]["physical_gpu"]["status"], "UNAVAILABLE")

        # 6. hw tokenize + hw full_compile with device_lost -> physical_gpu=FAIL
        pw_lost = _make_passing_pw("physical_gpu", "physical_gpu")
        pw_lost["offline_full_compile"]["device_lost"] = {"reason": "unknown", "message": "GPU reset"}
        with (
            mock.patch.object(d17b, "run_static_audit", return_value={"status": "PASS"}),
            mock.patch.object(d17b, "run_playwright_verification", return_value=pw_lost),
        ):
            rep = d17b.run_verification(require_hardware=True)
            self.assertEqual(rep["status"], "FAIL")
            self.assertEqual(rep["exit_code"], 1)
            self.assertEqual(rep["modes"]["physical_gpu"]["status"], "FAIL")
            self.assertEqual(rep["modes"]["browser_full_compile"]["status"], "FAIL")

    def test_runtime_exception_timeout_malformed_json_are_fail(self) -> None:
        bad_pw_cases = [
            {
                "available": True,
                "failure_kind": "runtime_error",
                "runtime_error": "TimeoutError: page.evaluate exceeded 300000ms",
                "report": None,
            },
            {
                "available": True,
                "failure_kind": None,
                "page_errors": ["ReferenceError: boom"],
                "report": _make_passing_browser_report(),
                "offline_full_compile": _make_passing_offline_report(),
            },
            {
                "available": True,
                "failure_kind": None,
                "report": "{malformed json",
            },
        ]
        for bad_pw in bad_pw_cases:
            with (
                mock.patch.object(d17b, "run_static_audit", return_value={"status": "PASS"}),
                mock.patch.object(d17b, "run_playwright_verification", return_value=bad_pw),
                mock.patch.object(d17b, "run_browser_g0_self_exec", return_value={"status": "PASS"}),
                mock.patch.object(d17b, "run_browser_g0_fixed_point", return_value={"status": "PASS"}),
            ):
                report = d17b.run_verification()
                self.assertEqual(report["status"], "FAIL", f"expected FAIL for {bad_pw}")
                self.assertEqual(report["exit_code"], 1)

    def test_shader_error_device_lost_case_defects_and_missing_mutation_are_fail(self) -> None:
        mutations = []

        r1 = _make_passing_browser_report()
        r1["webgpu"]["first_shader_error"] = {"shader": "tokenize", "message": "syntax error"}
        r1["webgpu"]["shader_compilation"][0]["ok"] = False
        mutations.append(("shader_error", r1))

        r2 = _make_passing_browser_report()
        r2["webgpu"]["device_lost"] = {"reason": "unknown", "message": "GPU reset"}
        mutations.append(("device_lost", r2))

        r3 = _make_passing_browser_report()
        r3["webgpu"]["dispatch_cases"].pop()
        mutations.append(("missing_dispatch_case", r3))

        r4 = _make_passing_browser_report()
        r4["webgpu"]["dispatch_cases"].append(copy.deepcopy(r4["webgpu"]["dispatch_cases"][0]))
        mutations.append(("duplicate_dispatch_case", r4))

        r5 = _make_passing_browser_report()
        r5["webgpu"]["dispatch_cases"] = []
        mutations.append(("empty_dispatch_cases", r5))

        r6 = _make_passing_browser_report()
        r6["input_mutation"] = None
        mutations.append(("missing_mutation", r6))

        r7 = _make_passing_browser_report()
        r7["webgpu"]["dispatch_cases"][0]["status"] = "SKIPPED"
        mutations.append(("non_pass_status", r7))

        r8 = _make_passing_browser_report()
        r8["webgpu"]["dispatch_cases"][0]["tokenize_correctness"]["status"] = "FAIL"
        mutations.append(("tokenize_correctness_fail", r8))

        for label, bad_report in mutations:
            with self.subTest(case=label):
                with (
                    mock.patch.object(d17b, "run_static_audit", return_value={"status": "PASS"}),
                    mock.patch.object(
                        d17b,
                        "run_playwright_verification",
                        return_value={
                            "available": True,
                            "failure_kind": None,
                            "offline_network_requests": [],
                            "offline_isolation": _make_passing_offline_isolation(),
                            "report": bad_report,
                            "offline_full_compile": _make_passing_offline_report(),
                        },
                    ),
                    mock.patch.object(d17b, "run_browser_g0_self_exec", return_value={"status": "PASS"}),
                    mock.patch.object(d17b, "run_browser_g0_fixed_point", return_value={"status": "PASS"}),
                ):
                    report = d17b.run_verification()
                    self.assertEqual(report["status"], "FAIL", f"{label} did not FAIL")
                    self.assertEqual(report["exit_code"], 1)

    def test_cli_exit_codes_0_1_and_77(self) -> None:
        if shutil.which("node") is None:
            self.skipTest("node required for static_audit CLI test")
        with tempfile.TemporaryDirectory(prefix="fool-d18-cli-") as td:
            out0 = Path(td) / "static.json"
            p0 = subprocess.run(
                [sys.executable, str(ROOT / "qa" / "draft17_browser_verify.py"), "--static-only", "--json", str(out0)],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p0.returncode, 0, p0.stderr)
            d0 = json.loads(out0.read_text(encoding="utf-8"))
            self.assertEqual(d0["status"], "PASS")
            self.assertEqual(d0["exit_code"], 0)

            out77 = Path(td) / "unavail.json"
            p77 = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "qa" / "draft17_browser_verify.py"),
                    "--static-only",
                    "--require-mode",
                    "browser_full_compile",
                    "--json",
                    str(out77),
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p77.returncode, 77, p77.stderr)
            d77 = json.loads(out77.read_text(encoding="utf-8"))
            self.assertEqual(d77["status"], "UNAVAILABLE")
            self.assertEqual(d77["exit_code"], 77)
            self.assertFalse(d77["playwright"]["available"])

            out1 = Path(td) / "fail.json"
            p1 = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import sys\n"
                        "from unittest import mock\n"
                        "from qa import draft17_browser_verify as m\n"
                        "with mock.patch.object(m, 'run_static_audit', return_value={'status': 'FAIL'}):\n"
                        "    raise SystemExit(m.main(['--static-only', '--require-mode', 'static_audit',\n"
                        "        '--require-mode', 'browser_full_compile', '--json', sys.argv[1]]))\n"
                    ),
                    str(out1),
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p1.returncode, 1, p1.stderr)
            d1 = json.loads(out1.read_text(encoding="utf-8"))
            self.assertEqual(d1["status"], "FAIL")
            self.assertEqual(d1["exit_code"], 1)


class TestDraft18HarnessJsLogic(unittest.TestCase):
    """Node-executed unit tests for harness.mjs classifyAdapter and tokenize correctness."""

    def _run_node(self, script: str) -> dict:
        if shutil.which("node") is None:
            self.skipTest("node not installed")
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"node failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}")
        return json.loads(proc.stdout)

    def test_classify_adapter_five_categories(self) -> None:
        script = """
        import { classifyAdapter } from './qa/draft17_browser/harness.mjs';
        const out = {
          swiftshader: classifyAdapter({ info: { vendor: 'google', description: 'Google SwiftShader' }, isFallbackAdapter: true }),
          llvmpipe: classifyAdapter({ info: { vendor: 'mesa', device: 'llvmpipe (LLVM 18.1.3, 256 bits)' } }),
          empty_no_flag: classifyAdapter({ info: {} }),
          empty_false_flag: classifyAdapter({ info: {}, isFallbackAdapter: false }),
          real_apple: classifyAdapter({ info: { vendor: 'apple', architecture: 'metal-3', device: 'Apple M4', description: 'Apple M4' }, isFallbackAdapter: false }),
          real_nvidia_no_flag: classifyAdapter({ info: { vendor: 'nvidia', device: 'NVIDIA GeForce RTX 4090' } }),
          contra_hw_sw: classifyAdapter({ info: { vendor: 'nvidia', device: 'GeForce RTX 4090', description: 'SwiftShader' } }),
          contra_hw_fallback: classifyAdapter({ info: { vendor: 'apple', device: 'Apple M4' }, isFallbackAdapter: true }),
          contra_sw_not_fallback: classifyAdapter({ info: { vendor: 'google', description: 'SwiftShader' }, isFallbackAdapter: false }),
        };
        console.log(JSON.stringify(out));
        """
        res = self._run_node(script)
        self.assertEqual(res["swiftshader"]["mode"], "software_webgpu")
        self.assertEqual(res["llvmpipe"]["mode"], "software_webgpu")
        self.assertEqual(res["empty_no_flag"]["mode"], "unknown")
        self.assertFalse(res["empty_no_flag"]["info"]["fallback_flag_present"])
        self.assertIsNone(res["empty_no_flag"]["info"]["isFallbackAdapter"])
        self.assertEqual(res["empty_false_flag"]["mode"], "unknown")
        self.assertEqual(res["real_apple"]["mode"], "physical_gpu")
        self.assertEqual(res["real_nvidia_no_flag"]["mode"], "physical_gpu")
        self.assertFalse(res["real_nvidia_no_flag"]["info"]["fallback_flag_present"])
        for k in ("contra_hw_sw", "contra_hw_fallback", "contra_sw_not_fallback"):
            self.assertEqual(res[k]["mode"], "unknown", k)
            self.assertTrue(res[k]["contradictory"], k)
            self.assertFalse(res[k]["isHardware"], k)

    def test_tokenize_correctness_and_mutations(self) -> None:
        script = """
        import {
          referenceTokenize,
          verifyTokenizeOutput,
          runTokenizeMutationChecks,
        } from './qa/draft17_browser/harness.mjs';
        const src = '// comment\\nfn f(x: u32) -> u32 { return 12abc + x <= 10 }';
        const toks = referenceTokenize(src);
        const good = verifyTokenizeOutput(src, toks);
        const muts = runTokenizeMutationChecks(src);
        const emptyOk = verifyTokenizeOutput('', []);
        const emptyFail = verifyTokenizeOutput('fn a() {}', []);
        console.log(JSON.stringify({ toks, good, muts, emptyOk, emptyFail }));
        """
        res = self._run_node(script)
        self.assertEqual(res["good"]["status"], "PASS")
        self.assertEqual(res["muts"]["status"], "PASS")
        by_name = {c["mutation"]: c for c in res["muts"]["checks"]}
        self.assertTrue(by_name["all_zero"]["detected"])
        self.assertTrue(by_name["trailing_missing"]["detected"])
        self.assertTrue(by_name["same_count_shifted_span"]["detected"])
        self.assertEqual(res["emptyOk"]["status"], "PASS")
        self.assertEqual(res["emptyFail"]["status"], "FAIL")


class TestDraft19InPageAndOptimization(unittest.TestCase):
    """Draft 19 unit & negative tests for in-page G0 ABI v2, differential oracle, and GPU optimization."""

    def test_inpage_runner_abi_and_differential_on_g0(self) -> None:
        if shutil.which("node") is None:
            self.skipTest("node not installed")
        g0_bytes = _get_real_203_g0_bytes()
        diff_cases = d17b.build_inpage_differential_cases(seed=20261226)
        with tempfile.TemporaryDirectory(prefix="fool-d19-runner-") as td:
            td_p = Path(td)
            g0_p = td_p / "g0.wasm"
            cases_p = td_p / "cases.json"
            g0_p.write_bytes(g0_bytes)
            cases_p.write_text(json.dumps(diff_cases), encoding="utf-8")
            script = """
import fs from 'node:fs';
import {
  runInPageAbiChecks,
  runInPageDifferentialSuite,
} from './qa/draft17_browser/inpage_g0_runner.mjs';
const g0 = new Uint8Array(fs.readFileSync(process.argv[1]));
const cases = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const abi = await runInPageAbiChecks(g0, 'fn sample(x: u32) -> u32 {\\n  return x * 3 + 7\\n}\\n');
const diff = await runInPageDifferentialSuite(g0, cases);
console.log(JSON.stringify({ abi, diff }));
"""
            proc = subprocess.run(
                ["node", "--input-type=module", "-e", script, str(g0_p), str(cases_p)],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual(out["abi"]["execution_host"], "browser_inpage_webassembly")
            self.assertEqual(out["abi"]["status"], "PASS", out["abi"])
            for k in (
                "over_limit_sentinel",
                "empty_input",
                "capacity_lt_32",
                "capacity_ge_32_short",
                "exact_capacity_retry",
                "memory_grow_view_refresh",
                "repeated_compile_reuse",
            ):
                self.assertEqual(out["abi"]["checks"][k]["status"], "PASS", k)
            self.assertEqual(out["diff"]["execution_host"], "browser_inpage_webassembly")
            self.assertEqual(out["diff"]["status"], "PASS", out["diff"])
            self.assertEqual(out["diff"]["passed_cases"], len(diff_cases))
            self.assertEqual(out["diff"]["failed_cases"], 0)

    def test_validate_inpage_g0_exec_emits_minimal_failing_input_on_oracle_mismatch(self) -> None:
        diff_cases = [{"id": "c1", "source": "fn f(x: u32) -> u32 {\n  return x + 1\n}\n"}]
        offline_raw = {
            "inpage_g0_abi": {
                "execution_host": "browser_inpage_webassembly",
                "status": "PASS",
                "checks": {"over_limit_sentinel": {"status": "PASS"}},
            },
            "inpage_g0_differential": {
                "execution_host": "browser_inpage_webassembly",
                "status": "PASS",
                "total_cases": 1,
                "passed_cases": 1,
                "failed_cases": 0,
                "cases": [
                    {
                        "id": "c1",
                        "compile_status": 0,
                        "wasm_bytes": 64,
                        "wasm_sha256": "a" * 64,
                    }
                ],
            },
        }
        fake_oracle = {
            "c1": {
                "status": 0,
                "result_error": 0,
                "result_position": 0,
                "wasm_bytes": 64,
                "wasm_sha256": "b" * 64,
            }
        }
        with mock.patch.object(
            d17b, "_run_cpu_differential_oracle", return_value=(fake_oracle, None)
        ):
            res = d17b.validate_inpage_g0_exec(offline_raw, diff_cases, b"\x00asm\x01\x00\x00\x00")
            self.assertEqual(res["status"], "FAIL")
            self.assertEqual(res["execution_host"], "browser_inpage_webassembly")
            self.assertIsNotNone(res["minimal_failing_input"])
            self.assertEqual(res["minimal_failing_input"]["case_id"], "c1")
            self.assertIn("return x + 1", res["minimal_failing_input"]["source"])

    def test_validate_gpu_optimization_rejects_byte_mismatch_or_no_sync_reduction(self) -> None:
        good = {
            "gpu_optimization_benchmark": {
                "optimization": "batched_pir_front_command_encoding",
                "wgsl_modified": False,
                "adapter_mode": "software_webgpu",
                "status": "PASS",
                "cases": [
                    {
                        "id": "ladder_16fn",
                        "status": "PASS",
                        "byte_identical": True,
                        "baseline_sha256": "a" * 64,
                        "optimized_sha256": "a" * 64,
                        "baseline": {"counters": {"readbacks": 282, "queue_submits": 631}},
                        "optimized": {"counters": {"readbacks": 29, "queue_submits": 35}},
                    }
                ],
            }
        }
        self.assertEqual(d17b.validate_gpu_optimization(good)["status"], "PASS")

        bad_sha = copy.deepcopy(good)
        bad_sha["gpu_optimization_benchmark"]["cases"][0]["optimized_sha256"] = "b" * 64
        self.assertEqual(d17b.validate_gpu_optimization(bad_sha)["status"], "FAIL")

        bad_rb = copy.deepcopy(good)
        bad_rb["gpu_optimization_benchmark"]["cases"][0]["optimized"]["counters"]["readbacks"] = 300
        self.assertEqual(d17b.validate_gpu_optimization(bad_rb)["status"], "FAIL")


class TestDraft17BrowserPlaywrightIntegration(unittest.TestCase):
    def test_end_to_end_browser_runner_if_available(self) -> None:
        try:
            import playwright  # noqa: F401
        except ImportError:
            self.skipTest("playwright not installed in this Python environment")

        with tempfile.TemporaryDirectory(prefix="fool-d18-browser-test-") as td:
            out_json = Path(td) / "report.json"
            proc = subprocess.run(
                [sys.executable, str(ROOT / "qa" / "draft17_browser_verify.py"), "--json", str(out_json)],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertIn(proc.returncode, (0, 77), f"unexpected rc={proc.returncode}: {proc.stderr}")
            self.assertTrue(out_json.is_file())
            report = json.loads(out_json.read_text(encoding="utf-8"))
            modes = report["modes"]
            for key in d17b.ALL_MODES:
                self.assertIn(key, modes)
            self.assertEqual(modes["static_audit"]["status"], "PASS")
            if proc.returncode == 0:
                self.assertEqual(modes["browser_tokenize"]["status"], "PASS")
                self.assertEqual(modes["browser_full_compile"]["status"], "PASS")
                self.assertEqual(modes["browser_g0_self_exec"]["status"], "PASS")
                self.assertEqual(modes["saved_replay"]["status"], "PASS")
                self.assertEqual(modes["server_reference"]["status"], "PASS")
                self.assertEqual(report["playwright"]["offline_network_requests"], [])
                self.assertEqual(report["playwright"]["service_workers"], "blocked")
                iso = report["playwright"]["offline_isolation"]
                self.assertTrue(iso["context_isolated"])
                self.assertTrue(iso["route_abort_installed"])
                self.assertEqual(iso["disallowed_load_requests"], [])
                self.assertTrue(iso["injected_probe"]["blocked"])
                self.assertTrue(iso["injected_probe"]["recorded"])
                self.assertEqual(
                    report["offline_full_compile"]["gpu_ir_corruption_negative"]["status"],
                    "PASS",
                )
                self.assertEqual(modes["browser_gpu_optimization"]["status"], "PASS")
                if shutil.which("moonc") or shutil.which("moon"):
                    self.assertEqual(modes["browser_g0_fixed_point"]["status"], "PASS")
                    self.assertEqual(modes["browser_g0_inpage_exec"]["status"], "PASS")
                    self.assertEqual(modes["browser_g0_inpage_fixed_point"]["status"], "PASS")


if __name__ == "__main__":
    unittest.main()
