"""Automated unit & integration tests for Draft 17 browser WebGPU verification."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from qa import draft17_browser_verify as d17b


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
        self.assertEqual(
            ids,
            ["small_1fn", "small_2fn", "medium_8fn", "medium_16fn", "compiler_203fn"],
        )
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


class TestDraft17BrowserPlaywrightIntegration(unittest.TestCase):
    def test_end_to_end_browser_runner_if_available(self) -> None:
        try:
            import playwright  # noqa: F401
        except ImportError:
            self.skipTest("playwright not installed in this Python environment")

        with tempfile.TemporaryDirectory(prefix="fool-d17-browser-test-") as td:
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
            for key in ("browser_webgpu_live", "physical_gpu", "software_webgpu", "saved_replay", "static_audit"):
                self.assertIn(key, modes)
            self.assertEqual(modes["static_audit"]["status"], "PASS")
            self.assertEqual(modes["saved_replay"]["status"], "PASS")
            if report["status"] == "PASS":
                br = report["browser_report"]
                self.assertEqual(br["input_mutation"]["status"], "PASS")
                self.assertTrue(br["input_mutation"]["wasm_changed"])
                self.assertTrue(br["input_mutation"]["result_changed"])
                self.assertFalse(modes["browser_webgpu_live"]["full_browser_compile_implemented"])


if __name__ == "__main__":
    unittest.main()
