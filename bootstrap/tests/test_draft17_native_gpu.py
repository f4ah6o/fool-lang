"""GPU-free unit and contract tests for Draft 17 native real-GPU verification (Section 4.A)."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bootstrap import compiler_source
from gpu.compiler.context import EVIDENCE_SCHEMA_VERSION, ExecutionMode
from qa import draft17_native_gpu as d17


def _make_fake_compile_result(
    module_bytes: bytes = b"\x00asm\x01\x00\x00\x00",
    *,
    adapter: dict | None = None,
    execution_mode: str = ExecutionMode.WEBGPU_HARDWARE.value,
    function_count: int = d17.SSOT_EXPECTED_FUNCTIONS,
    total_ms: float = 12.5,
    dispatch_count: int = 18,
    readbacks: int = 3,
    readback_bytes: int = 96_000,
    upload_bytes: int = 324_257,
    pipeline_creations: int | None = 11,
    pipeline_cache_hits: int | None = 0,
    include_counters: bool = True,
) -> dict:
    ad = (
        {"adapter_type": "discrete-gpu", "backend_type": "Vulkan", "device": "NVIDIA RTX 4090"}
        if adapter is None
        else adapter
    )
    ev = {
        "schemaVersion": EVIDENCE_SCHEMA_VERSION,
        "commit": "deadbeef",
        "sourceSha256": hashlib.sha256(b"src").hexdigest(),
        "artifactSha256": hashlib.sha256(module_bytes).hexdigest(),
        "executionMode": execution_mode,
        "adapter": ad,
        "backend": ad.get("backend_type") if isinstance(ad, dict) else None,
        "deviceLimits": {"maxStorageBufferBindingSize": 134217728},
        "deviceFeatures": [],
        "inputBytes": upload_bytes,
        "functionCount": function_count,
        "dispatchCount": dispatch_count,
        "allocatedBytes": upload_bytes + readback_bytes,
        "uploadBytes": upload_bytes,
        "readbackBytes": readback_bytes,
        "timings": {"frontend": 4.0, "encoder": total_ms - 4.0, "total": total_ms},
        "status": "ok",
    }
    res: dict = {"module": module_bytes, "evidence": ev}
    if include_counters:
        counters: dict = {"readbacks": readbacks}
        if pipeline_creations is not None:
            counters["pipeline_creations"] = pipeline_creations
        if pipeline_cache_hits is not None:
            counters["pipeline_cache_hits"] = pipeline_cache_hits
        res["counters"] = counters
    return res


class TestSsotAndLadder(unittest.TestCase):
    def test_ssot_size_and_function_count(self) -> None:
        src = compiler_source()
        raw = src.encode("utf-8")
        self.assertEqual(len(raw), d17.SSOT_EXPECTED_BYTES)
        ladder = d17.extract_ladder_sources(src)
        self.assertEqual([e["rung"] for e in ladder], list(d17.LADDER_RUNGS))
        self.assertEqual(ladder[-1]["function_count"], d17.SSOT_EXPECTED_FUNCTIONS)
        self.assertEqual(ladder[-1]["input_bytes"], d17.SSOT_EXPECTED_BYTES)
        self.assertEqual(ladder[-1]["input_sha256"], hashlib.sha256(raw).hexdigest())

    def test_ladder_sizes_strictly_monotonic(self) -> None:
        ladder = d17.extract_ladder_sources()
        sizes = [e["input_bytes"] for e in ladder]
        self.assertEqual(sizes, sorted(sizes))
        self.assertEqual(len(set(sizes)), len(sizes))

    def test_ladder_invalid_rung_raises(self) -> None:
        with self.assertRaises(ValueError):
            d17.extract_ladder_sources(rungs=(0,))
        with self.assertRaises(ValueError):
            d17.extract_ladder_sources(rungs=(999,))

    def test_shader_hashes_deterministic_without_wgpu(self) -> None:
        h1 = d17.collect_shader_hashes()
        h2 = d17.collect_shader_hashes()
        self.assertEqual(h1, h2)
        self.assertGreaterEqual(len(h1), 11)
        for name, digest in h1.items():
            self.assertEqual(len(digest), 64, msg=f"bad sha256 for {name}")


class TestAdapterClassification(unittest.TestCase):
    def test_discrete_and_integrated_hardware_accepted(self) -> None:
        d = d17.classify_and_verify_adapter(
            {"adapter_type": "discrete-gpu", "backend_type": "Vulkan", "device": "RTX 4090"},
            require_hardware=True,
        )
        self.assertEqual(d["executionMode"], "webgpu_hardware")
        self.assertTrue(d["accepted"])

        i = d17.classify_and_verify_adapter(
            {"adapter_type": "integrated-gpu", "backend_type": "Metal", "device": "Apple M3"},
            require_hardware=True,
        )
        self.assertEqual(i["executionMode"], "webgpu_hardware")
        self.assertTrue(i["accepted"])

    def test_software_and_unknown_never_promoted_to_hardware(self) -> None:
        for info, expected_mode in [
            ({"adapter_type": "CPU", "device": "llvmpipe (LLVM 15.0.6)"}, "webgpu_software"),
            ({"adapter_type": "discrete-gpu", "device": "Microsoft Basic Render Driver (WARP)"}, "webgpu_software"),
            ({"adapter_type": "discrete-gpu", "device": "SwiftShader"}, "webgpu_software"),
            ({}, "unknown"),
            (None, "unknown"),
            ({"adapter_type": "other", "device": "mystery"}, "unknown"),
        ]:
            res = d17.classify_and_verify_adapter(info, require_hardware=True)
            self.assertEqual(res["executionMode"], expected_mode)
            self.assertFalse(res["accepted"])
            self.assertNotEqual(res["executionMode"], "webgpu_hardware")


class TestLadderEvaluation(unittest.TestCase):
    def test_all_rungs_pass(self) -> None:
        runs = [{"rung": r, "status": "PASS"} for r in d17.LADDER_RUNGS]
        ev = d17.evaluate_ladder_runs(runs)
        self.assertEqual(ev["status"], "PASS")
        self.assertEqual(ev["last_successful_rung"], 203)
        self.assertIsNone(ev["first_failure"])

    def test_partial_failure_records_last_success_and_first_failure(self) -> None:
        runs = [
            {"rung": 8, "status": "PASS"},
            {"rung": 16, "status": "PASS"},
            {"rung": 67, "status": "FAIL", "stage": "gpu_compile", "error": "GPULimitError: buffer too large"},
        ]
        ev = d17.evaluate_ladder_runs(runs)
        self.assertEqual(ev["status"], "FAIL")
        self.assertEqual(ev["last_successful_rung"], 16)
        self.assertIsNotNone(ev["first_failure"])
        self.assertEqual(ev["first_failure"]["rung"], 67)
        self.assertEqual(ev["first_failure"]["stage"], "gpu_compile")

    def test_first_rung_failure_has_none_last_success(self) -> None:
        runs = [{"rung": 8, "status": "FAIL", "stage": "validate", "error": "invalid wasm"}]
        ev = d17.evaluate_ladder_runs(runs)
        self.assertEqual(ev["status"], "FAIL")
        self.assertIsNone(ev["last_successful_rung"])
        self.assertEqual(ev["first_failure"]["rung"], 8)


class TestDoubleGeneration(unittest.TestCase):
    def test_deterministic_valid_passes(self) -> None:
        adapter = {"adapter_type": "discrete-gpu", "backend_type": "Vulkan", "device": "RTX 4090"}
        r1 = _make_fake_compile_result(b"\x00asm\x01\x00\x00\x00", adapter=adapter)
        r2 = _make_fake_compile_result(b"\x00asm\x01\x00\x00\x00", adapter=adapter)
        res = d17.evaluate_double_generation(
            r1, r2, expected_adapter=adapter, wasm_validate_fn=lambda _b: (True, "ok")
        )
        self.assertEqual(res["status"], "PASS")
        self.assertTrue(res["deterministic"])
        self.assertTrue(res["adapter_consistent"])

    def test_nondeterministic_fails(self) -> None:
        r1 = _make_fake_compile_result(b"\x00asm\x01\x00\x00\x00")
        r2 = _make_fake_compile_result(b"\x00asm\x01\x00\x00\x01")
        res = d17.evaluate_double_generation(r1, r2, wasm_validate_fn=lambda _b: (True, "ok"))
        self.assertEqual(res["status"], "FAIL")
        self.assertFalse(res["deterministic"])

    def test_substituted_adapter_fails(self) -> None:
        dispatch_adapter = {"adapter_type": "discrete-gpu", "backend_type": "Vulkan", "device": "RTX 4090"}
        other_adapter = {"adapter_type": "discrete-gpu", "backend_type": "Vulkan", "device": "Different GPU"}
        r1 = _make_fake_compile_result(b"\x00asm\x01\x00\x00\x00", adapter=other_adapter)
        r2 = _make_fake_compile_result(b"\x00asm\x01\x00\x00\x00", adapter=other_adapter)
        res = d17.evaluate_double_generation(
            r1, r2, expected_adapter=dispatch_adapter, wasm_validate_fn=lambda _b: (True, "ok")
        )
        self.assertEqual(res["status"], "FAIL")
        self.assertFalse(res["adapter_consistent"])


class TestFixedpointContract(unittest.TestCase):
    def test_positive_g0_differs_from_g1_but_g1_eq_g2_eq_g3_eq_c2_eq_c3(self) -> None:
        res = d17.evaluate_fixedpoint(
            g0=b"gpu-stage0-bytes",
            g1=b"fixedpoint-bytes",
            g2=b"fixedpoint-bytes",
            g3=b"fixedpoint-bytes",
            c2=b"fixedpoint-bytes",
            c3=b"fixedpoint-bytes",
        )
        self.assertEqual(res["status"], "PASS")
        self.assertFalse(res["g0_eq_g1"])
        self.assertTrue(res["g1_eq_g2"])
        self.assertTrue(res["g2_eq_g3"])
        self.assertTrue(res["g1_eq_c2"])
        self.assertTrue(res["g3_eq_c3"])

    def test_negative_g1_mismatch_c2_fails(self) -> None:
        res = d17.evaluate_fixedpoint(
            g0=b"g0", g1=b"g1-bytes", g2=b"g1-bytes", g3=b"g1-bytes", c2=b"c2-bytes", c3=b"c2-bytes"
        )
        self.assertEqual(res["status"], "FAIL")
        self.assertFalse(res["g1_eq_c2"])

    def test_negative_g2_mismatch_g3_fails(self) -> None:
        res = d17.evaluate_fixedpoint(
            g0=b"g0", g1=b"same", g2=b"same", g3=b"drift", c2=b"same", c3=b"same"
        )
        self.assertEqual(res["status"], "FAIL")
        self.assertFalse(res["g2_eq_g3"])

    def test_negative_empty_bytes_fails(self) -> None:
        res = d17.evaluate_fixedpoint(b"", b"", b"", b"", b"", b"")
        self.assertEqual(res["status"], "FAIL")
        self.assertFalse(res["non_empty"])


class TestBenchmarkStats(unittest.TestCase):
    def test_cold_vs_warm_median_and_counters_pass(self) -> None:
        cold = [
            _make_fake_compile_result(total_ms=100.0, pipeline_creations=11, pipeline_cache_hits=0),
            _make_fake_compile_result(total_ms=120.0, pipeline_creations=11, pipeline_cache_hits=0),
        ]
        # Intentionally make warm_ms slower to prove timing is NOT a pass/fail gate.
        warm = [
            _make_fake_compile_result(total_ms=150.0, pipeline_creations=0, pipeline_cache_hits=11),
            _make_fake_compile_result(total_ms=130.0, pipeline_creations=0, pipeline_cache_hits=11),
            _make_fake_compile_result(total_ms=140.0, pipeline_creations=0, pipeline_cache_hits=11),
        ]
        res = d17.summarize_benchmark_series(cold, warm, wasm_validate_fn=lambda _b: (True, "ok"))
        self.assertEqual(res["status"], "PASS")
        self.assertEqual(res["cold"]["median_ms"], 110.0)
        self.assertEqual(res["warm"]["median_ms"], 140.0)
        self.assertEqual(res["cold"]["dispatch_counts"], [18, 18])
        self.assertEqual(res["warm"]["readback_counts"], [3, 3, 3])
        self.assertEqual(res["warm"]["pipeline_creations"], [0, 0, 0])

    def test_warm_recreating_pipelines_fails(self) -> None:
        cold = [_make_fake_compile_result(pipeline_creations=11, pipeline_cache_hits=0)]
        warm = [_make_fake_compile_result(pipeline_creations=1, pipeline_cache_hits=10)]
        res = d17.summarize_benchmark_series(cold, warm, wasm_validate_fn=lambda _b: (True, "ok"))
        self.assertEqual(res["status"], "FAIL")
        self.assertFalse(res["warm_pipeline_reused"])

    def test_missing_counters_fails(self) -> None:
        cold = [_make_fake_compile_result(include_counters=False)]
        warm = [_make_fake_compile_result(include_counters=False)]
        res = d17.summarize_benchmark_series(cold, warm, wasm_validate_fn=lambda _b: (True, "ok"))
        self.assertEqual(res["status"], "FAIL")
        self.assertFalse(res["counters_present"])


class TestCliExitCodes(unittest.TestCase):
    def test_contract_group_passes_exit_0(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "report.json"
            rc = d17.main(["--group", "contract", "--json", str(out)])
            self.assertEqual(rc, 0)
            payload = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(payload["schemaVersion"], d17.SCHEMA_VERSION)
            self.assertEqual(payload["summary"], {"PASS": 1, "FAIL": 0, "UNAVAILABLE": 0})

    def test_require_hardware_unavailable_exit_77(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "qa" / "draft17_native_gpu.py"), "--require-hardware", "--group", "hardware-ladder"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 77, msg=proc.stdout + proc.stderr)
        self.assertIn("UNAVAILABLE", proc.stdout)

    def test_fail_takes_precedence_over_unavailable(self) -> None:
        with (
            mock.patch.object(d17, "group_contract", return_value={"group": "contract", "status": "FAIL", "error": "boom"}),
            mock.patch.object(d17, "group_hardware_ladder", return_value={"group": "hardware-ladder", "status": "UNAVAILABLE", "reason": "no gpu"}),
        ):
            rc = d17.main(["--group", "contract", "--group", "hardware-ladder"])
            self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
