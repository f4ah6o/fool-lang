"""Automated unit, negative & integration tests for Draft 17/18 browser WebGPU verification."""

from __future__ import annotations

import copy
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

from qa import draft17_browser_verify as d17b

EXPECTED_CASE_IDS = [
    "small_1fn",
    "small_2fn",
    "medium_8fn",
    "medium_16fn",
    "compiler_203fn",
]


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
        "schemaVersion": "fool-draft18-browser-harness/1",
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
        "modes": {
            "browser_full_compile": {
                "status": "UNAVAILABLE",
                "full_browser_compile_implemented": False,
                "detail": "Not yet implemented in PR 1",
            }
        },
    }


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
    """Direct run_verification() tests for PR 1 verdict, precedence, and negative cases."""

    def test_regression_playwright_unavailable_must_not_pass(self) -> None:
        """PR 1 #1: static_audit=PASS + playwright unavailable must return UNAVAILABLE / exit 77."""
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
            self.assertEqual(report["modes"]["saved_replay"]["status"], "UNAVAILABLE")
            self.assertEqual(report["modes"]["server_reference"]["status"], "UNAVAILABLE")

    def test_static_only_mode_passes_without_browser(self) -> None:
        with mock.patch.object(d17b, "run_static_audit", return_value={"status": "PASS"}):
            report = d17b.run_verification(static_only=True)
            self.assertEqual(report["status"], "PASS")
            self.assertEqual(report["exit_code"], 0)
            self.assertEqual(report["required_modes"], ["static_audit"])
            self.assertEqual(report["modes"]["browser_tokenize"]["status"], "UNAVAILABLE")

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
        good_pw = {
            "available": True,
            "failure_kind": None,
            "report": _make_passing_browser_report("software_webgpu"),
        }
        with (
            mock.patch.object(d17b, "run_static_audit", return_value={"status": "PASS"}),
            mock.patch.object(d17b, "run_playwright_verification", return_value=good_pw),
        ):
            report = d17b.run_verification()
            self.assertEqual(report["status"], "PASS")
            self.assertEqual(report["exit_code"], 0)
            self.assertEqual(report["modes"]["physical_gpu"]["status"], "UNAVAILABLE")
            self.assertEqual(report["modes"]["software_webgpu"]["status"], "PASS")
            self.assertEqual(report["modes"]["browser_tokenize"]["status"], "PASS")
            self.assertEqual(report["modes"]["browser_full_compile"]["status"], "UNAVAILABLE")

    def test_require_hardware_forbids_swiftshader_flags_and_returns_77_on_software(self) -> None:
        hw_args = d17b.build_chromium_launch_args(
            allow_software_fallback=True, require_hardware=True
        )
        self.assertNotIn("--use-angle=swiftshader", hw_args)
        self.assertNotIn("--use-gl=angle", hw_args)

        sw_pw = {
            "available": True,
            "failure_kind": None,
            "report": _make_passing_browser_report("software_webgpu"),
        }
        with (
            mock.patch.object(d17b, "run_static_audit", return_value={"status": "PASS"}),
            mock.patch.object(d17b, "run_playwright_verification", return_value=sw_pw) as mocked_pw,
        ):
            report = d17b.run_verification(require_hardware=True)
            self.assertEqual(report["status"], "UNAVAILABLE")
            self.assertEqual(report["exit_code"], 77)
            self.assertEqual(report["modes"]["physical_gpu"]["status"], "UNAVAILABLE")
            _, kwargs = mocked_pw.call_args
            self.assertTrue(kwargs["require_hardware"])
            self.assertFalse(kwargs["allow_software_fallback"])

    def test_runtime_exception_timeout_malformed_json_are_fail(self) -> None:
        bad_pw_cases = [
            {
                "available": True,
                "failure_kind": "runtime_error",
                "runtime_error": "TimeoutError: page.evaluate exceeded 120000ms",
                "report": None,
            },
            {
                "available": True,
                "failure_kind": None,
                "page_errors": ["ReferenceError: boom"],
                "report": _make_passing_browser_report(),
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
            ):
                report = d17b.run_verification()
                self.assertEqual(report["status"], "FAIL", f"expected FAIL for {bad_pw}")
                self.assertEqual(report["exit_code"], 1)

    def test_shader_error_device_lost_case_defects_and_missing_mutation_are_fail(self) -> None:
        mutations = []

        # 1. Shader compilation error
        r1 = _make_passing_browser_report()
        r1["webgpu"]["first_shader_error"] = {"shader": "tokenize", "message": "syntax error"}
        r1["webgpu"]["shader_compilation"][0]["ok"] = False
        mutations.append(("shader_error", r1))

        # 2. Device lost
        r2 = _make_passing_browser_report()
        r2["webgpu"]["device_lost"] = {"reason": "unknown", "message": "GPU reset"}
        mutations.append(("device_lost", r2))

        # 3. Missing required case in dispatch_cases
        r3 = _make_passing_browser_report()
        r3["webgpu"]["dispatch_cases"].pop()
        mutations.append(("missing_dispatch_case", r3))

        # 4. Duplicate case in dispatch_cases
        r4 = _make_passing_browser_report()
        r4["webgpu"]["dispatch_cases"].append(copy.deepcopy(r4["webgpu"]["dispatch_cases"][0]))
        mutations.append(("duplicate_dispatch_case", r4))

        # 5. Empty dispatch_cases
        r5 = _make_passing_browser_report()
        r5["webgpu"]["dispatch_cases"] = []
        mutations.append(("empty_dispatch_cases", r5))

        # 6. Missing input_mutation
        r6 = _make_passing_browser_report()
        r6["input_mutation"] = None
        mutations.append(("missing_mutation", r6))

        # 7. Non-PASS status (must never pass just because status != 'FAIL')
        r7 = _make_passing_browser_report()
        r7["webgpu"]["dispatch_cases"][0]["status"] = "SKIPPED"
        mutations.append(("non_pass_status", r7))

        # 8. Dispatch OK but tokenize_correctness FAIL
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
                        return_value={"available": True, "failure_kind": None, "report": bad_report},
                    ),
                ):
                    report = d17b.run_verification()
                    self.assertEqual(report["status"], "FAIL", f"{label} did not FAIL")
                    self.assertEqual(report["exit_code"], 1)

    def test_cli_exit_codes_0_and_77(self) -> None:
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

            # Exit code 1 (FAIL) via CLI main() and FAIL > UNAVAILABLE precedence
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

        # Empty info must be unknown (NEVER software_webgpu and NEVER physical_gpu)
        self.assertEqual(res["empty_no_flag"]["mode"], "unknown")
        self.assertFalse(res["empty_no_flag"]["info"]["fallback_flag_present"])
        self.assertIsNone(res["empty_no_flag"]["info"]["isFallbackAdapter"])
        self.assertEqual(res["empty_false_flag"]["mode"], "unknown")

        # Known real GPUs
        self.assertEqual(res["real_apple"]["mode"], "physical_gpu")
        self.assertEqual(res["real_nvidia_no_flag"]["mode"], "physical_gpu")
        self.assertFalse(res["real_nvidia_no_flag"]["info"]["fallback_flag_present"])

        # Contradictory info must be unknown and never physical_gpu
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
                self.assertEqual(modes["saved_replay"]["status"], "PASS")
                self.assertEqual(modes["server_reference"]["status"], "PASS")
                self.assertEqual(modes["browser_full_compile"]["status"], "UNAVAILABLE")
                br = report["browser_report"]
                self.assertEqual(br["input_mutation"]["mode"], "server_reference")
                self.assertEqual(br["input_mutation"]["status"], "PASS")
                self.assertTrue(br["input_mutation"]["wasm_changed"])
                self.assertTrue(br["input_mutation"]["result_changed"])


if __name__ == "__main__":
    unittest.main()
