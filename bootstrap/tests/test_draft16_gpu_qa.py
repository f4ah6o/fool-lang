"""Draft 16 Section 3.B: GPU-free tests for GPU init exception classification,
CLI exit-code aggregation, and benchmark cache verification.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gpu.compiler import context as gpu_ctx_mod
from gpu.compiler.context import (
    GPUDeviceLostError,
    GPUHardwareRequiredError,
    GPUUnavailableError,
    GpuContext,
)
from qa import draft16_independent as d16

# Minimal valid Wasm 1.0 module (magic + version)
MINIMAL_VALID_WASM = b"\x00asm\x01\x00\x00\x00"


class TestGpuInitExceptionClassification(unittest.TestCase):
    def setUp(self):
        d16._SHARED_CTX.clear()
        d16._LIVE_G0_CACHE.clear()

    def tearDown(self):
        d16._SHARED_CTX.clear()
        d16._LIVE_G0_CACHE.clear()

    def test_missing_optional_wgpu_is_unavailable(self):
        err = ModuleNotFoundError("No module named 'wgpu'", name="wgpu")
        with mock.patch.object(gpu_ctx_mod, "GpuContext", side_effect=err):
            ctx, diag = d16.open_gpu_context_classified(require_hardware=False, fresh=True)
        self.assertIsNone(ctx)
        self.assertEqual(diag["status"], "UNAVAILABLE")
        self.assertEqual(diag["exception_type"], "ModuleNotFoundError")
        self.assertEqual(diag["stage"], "open_gpu_context")

    def test_hardware_rejection_is_unavailable(self):
        err = GPUHardwareRequiredError("hardware GPU required, got webgpu_software")
        with mock.patch.object(gpu_ctx_mod, "GpuContext", side_effect=err):
            ctx, diag = d16.open_gpu_context_classified(require_hardware=True, fresh=True)
        self.assertIsNone(ctx)
        self.assertEqual(diag["status"], "UNAVAILABLE")
        self.assertEqual(diag["exception_type"], "GPUHardwareRequiredError")

    def test_no_adapter_is_unavailable(self):
        err = GPUUnavailableError("no WebGPU adapter is available")
        with mock.patch.object(gpu_ctx_mod, "GpuContext", side_effect=err):
            ctx, diag = d16.open_gpu_context_classified(require_hardware=False, fresh=True)
        self.assertIsNone(ctx)
        self.assertEqual(diag["status"], "UNAVAILABLE")
        self.assertEqual(diag["exception_type"], "GPUUnavailableError")

    def test_type_error_is_fail(self):
        err = TypeError("unexpected keyword argument 'bad'")
        with mock.patch.object(gpu_ctx_mod, "GpuContext", side_effect=err):
            ctx, diag = d16.open_gpu_context_classified(require_hardware=False, fresh=True)
        self.assertIsNone(ctx)
        self.assertEqual(diag["status"], "FAIL")
        self.assertEqual(diag["exception_type"], "TypeError")
        self.assertEqual(diag["stage"], "open_gpu_context")
        self.assertIn("TypeError", diag["cause"])

    def test_unexpected_runtime_error_is_fail(self):
        err = RuntimeError("internal driver assertion failed")
        with mock.patch.object(gpu_ctx_mod, "GpuContext", side_effect=err):
            ctx, diag = d16.open_gpu_context_classified(require_hardware=False, fresh=True)
        self.assertIsNone(ctx)
        self.assertEqual(diag["status"], "FAIL")
        self.assertEqual(diag["exception_type"], "RuntimeError")
        self.assertEqual(diag["stage"], "open_gpu_context")

    def test_internal_import_error_is_fail(self):
        err = ModuleNotFoundError(
            "No module named 'gpu.compiler.broken_internal'",
            name="gpu.compiler.broken_internal",
        )
        with mock.patch.object(gpu_ctx_mod, "GpuContext", side_effect=err):
            ctx, diag = d16.open_gpu_context_classified(require_hardware=False, fresh=True)
        self.assertIsNone(ctx)
        self.assertEqual(diag["status"], "FAIL")
        self.assertEqual(diag["exception_type"], "ModuleNotFoundError")

    def test_device_lost_is_fail(self):
        err = GPUDeviceLostError("device lost mid-dispatch")
        with mock.patch.object(gpu_ctx_mod, "GpuContext", side_effect=err):
            ctx, diag = d16.open_gpu_context_classified(require_hardware=False, fresh=True)
        self.assertIsNone(ctx)
        self.assertEqual(diag["status"], "FAIL")
        self.assertEqual(diag["exception_type"], "GPUDeviceLostError")

    def test_adapter_retry_history_recorded_and_type_error_not_swallowed(self):
        # 1. high-performance returns None -> retries low-power -> records history
        fake_device = SimpleNamespace(limits={}, features=[])
        fake_adapter = SimpleNamespace(
            info={"adapter_type": "CPU", "device": "llvmpipe", "backend_type": "Vulkan"},
            limits={},
            request_device_sync=lambda label="": fake_device,
        )
        calls = []

        def req_adapter(power_preference="high-performance"):
            calls.append(power_preference)
            return None if power_preference == "high-performance" else fake_adapter

        fake_wgpu = SimpleNamespace(gpu=SimpleNamespace(request_adapter_sync=req_adapter))
        with mock.patch.object(gpu_ctx_mod, "wgpu", fake_wgpu):
            # Also stub engine import so numpy/wgpu isn't needed
            fake_engine = SimpleNamespace(GPUUnavailableError=GPUUnavailableError)
            with mock.patch.dict(sys.modules, {"gpu.compiler.engine": fake_engine}):
                ctx = GpuContext(power_preference="high-performance", require_hardware=False)
                self.assertEqual(calls, ["high-performance", "low-power"])
                self.assertEqual(len(ctx.init_retry_history), 2)
                self.assertEqual(ctx.init_retry_history[0]["outcome"], "none")
                self.assertEqual(ctx.init_retry_history[1]["outcome"], "found")

        # 2. TypeError in request_adapter_sync must NOT be swallowed as GPUUnavailableError
        def bad_req_adapter(power_preference="high-performance"):
            raise TypeError("broken signature")

        bad_wgpu = SimpleNamespace(gpu=SimpleNamespace(request_adapter_sync=bad_req_adapter))
        with mock.patch.object(gpu_ctx_mod, "wgpu", bad_wgpu):
            fake_engine = SimpleNamespace(GPUUnavailableError=GPUUnavailableError)
            with mock.patch.dict(sys.modules, {"gpu.compiler.engine": fake_engine}):
                with self.assertRaises(TypeError):
                    GpuContext()


class TestDraft16CliExitCodeAggregation(unittest.TestCase):
    def setUp(self):
        d16._SHARED_CTX.clear()
        d16._LIVE_G0_CACHE.clear()

    def tearDown(self):
        d16._SHARED_CTX.clear()
        d16._LIVE_G0_CACHE.clear()

    def _run_cli(self, argv: list[str]) -> tuple[int, dict]:
        with tempfile.TemporaryDirectory() as td:
            out_json = Path(td) / "report.json"
            rc = d16.main([*argv, "--json", str(out_json)])
            payload = json.loads(out_json.read_text(encoding="utf-8"))
            return rc, payload

    def test_cli_pass_returns_0(self):
        rc, payload = self._run_cli(["--group", "model"])
        self.assertEqual(rc, 0)
        self.assertEqual(payload["exit_code"], 0)
        self.assertEqual(payload["summary"], {"PASS": 1, "FAIL": 0, "UNAVAILABLE": 0})

    def test_cli_missing_wgpu_returns_77(self):
        err = ModuleNotFoundError("No module named 'wgpu'", name="wgpu")
        with mock.patch.object(gpu_ctx_mod, "GpuContext", side_effect=err):
            rc, payload = self._run_cli(["--group", "benchmark"])
        self.assertEqual(rc, 77)
        self.assertEqual(payload["results"][0]["status"], "UNAVAILABLE")

    def test_cli_hardware_rejection_returns_77(self):
        err = GPUHardwareRequiredError("software adapter rejected")
        with mock.patch.object(gpu_ctx_mod, "GpuContext", side_effect=err):
            rc, payload = self._run_cli(["--require-hardware", "--group", "capacity"])
        self.assertEqual(rc, 77)
        self.assertEqual(payload["results"][0]["status"], "UNAVAILABLE")

    def test_cli_type_error_returns_1(self):
        with mock.patch.object(gpu_ctx_mod, "GpuContext", side_effect=TypeError("bug")):
            rc, payload = self._run_cli(["--group", "capacity"])
        self.assertEqual(rc, 1)
        self.assertEqual(payload["results"][0]["status"], "FAIL")
        self.assertEqual(payload["results"][0]["exception_type"], "TypeError")
        self.assertIn("stage", payload["results"][0])

    def test_cli_runtime_error_returns_1(self):
        with mock.patch.object(gpu_ctx_mod, "GpuContext", side_effect=RuntimeError("boom")):
            rc, payload = self._run_cli(["--group", "benchmark"])
        self.assertEqual(rc, 1)
        self.assertEqual(payload["results"][0]["status"], "FAIL")
        self.assertEqual(payload["results"][0]["exception_type"], "RuntimeError")

    def test_cli_internal_import_error_returns_1(self):
        err = ModuleNotFoundError("No module named 'gpu.compiler.missing'", name="gpu.compiler.missing")
        with mock.patch.object(gpu_ctx_mod, "GpuContext", side_effect=err):
            rc, payload = self._run_cli(["--group", "benchmark"])
        self.assertEqual(rc, 1)
        self.assertEqual(payload["results"][0]["status"], "FAIL")

    def test_cli_mixed_fail_and_pass_returns_1_fail_priority(self):
        # First group FAILs, second group PASSes -> FAIL must never be overwritten
        with mock.patch.object(gpu_ctx_mod, "GpuContext", side_effect=TypeError("bug")):
            rc, payload = self._run_cli(["--group", "capacity", "--group", "model"])
        self.assertEqual(rc, 1)
        self.assertEqual(payload["summary"]["FAIL"], 1)
        self.assertEqual(payload["summary"]["PASS"], 1)

    def test_cli_mixed_fail_and_unavailable_returns_1_fail_priority(self):
        # capacity -> UNAVAILABLE, benchmark -> FAIL => overall exit code MUST be 1
        side_effects = [
            GPUUnavailableError("no adapter"),
            RuntimeError("unexpected failure"),
        ]
        with mock.patch.object(gpu_ctx_mod, "GpuContext", side_effect=side_effects):
            rc, payload = self._run_cli(["--group", "capacity", "--group", "benchmark"])
        self.assertEqual(rc, 1)
        self.assertEqual(payload["summary"]["UNAVAILABLE"], 1)
        self.assertEqual(payload["summary"]["FAIL"], 1)


class TestBenchmarkCacheVerification(unittest.TestCase):
    def _make_run(self, *, module=MINIMAL_VALID_WASM, counters=None, total_ms=10.0):
        res = {
            "module": module,
            "evidence": {
                "executionMode": "webgpu_software",
                "timings": {"total": total_ms},
            },
        }
        if counters is not None:
            res["counters"] = counters
        return res

    def test_valid_cache_reuse_passes_even_when_warm_slower_than_cold(self):
        r1 = self._make_run(counters={"pipeline_creations": 5, "pipeline_cache_hits": 0}, total_ms=5.0)
        r2 = self._make_run(counters={"pipeline_creations": 0, "pipeline_cache_hits": 5}, total_ms=25.0)
        out = d16.evaluate_benchmark_runs(r1, r2, wasm_validate_fn=lambda b: (True, "ok"))
        self.assertEqual(out["status"], "PASS")
        self.assertTrue(out["cached"])
        self.assertTrue(out["counters_present"])
        self.assertTrue(out["byte_identical"])
        self.assertEqual(out["cold_ms"], 5.0)
        self.assertEqual(out["warm_ms"], 25.0)

    def test_mutation_cache_disabled_fails(self):
        # Mutation: cache disabled -> second compile recreates pipelines
        r1 = self._make_run(counters={"pipeline_creations": 5, "pipeline_cache_hits": 0}, total_ms=10.0)
        r2 = self._make_run(counters={"pipeline_creations": 5, "pipeline_cache_hits": 0}, total_ms=2.0)
        out = d16.evaluate_benchmark_runs(r1, r2, wasm_validate_fn=lambda b: (True, "ok"))
        self.assertEqual(out["status"], "FAIL")
        self.assertFalse(out["cached"])

    def test_missing_counters_fails_not_treated_as_zero(self):
        r1 = self._make_run(counters={"pipeline_creations": 5})
        r2 = self._make_run(counters={})  # missing pipeline_creations!
        out = d16.evaluate_benchmark_runs(r1, r2, wasm_validate_fn=lambda b: (True, "ok"))
        self.assertEqual(out["status"], "FAIL")
        self.assertFalse(out["counters_present"])
        self.assertFalse(out["cached"])

        r1_no = self._make_run(counters=None)
        r2_no = self._make_run(counters=None)
        out2 = d16.evaluate_benchmark_runs(r1_no, r2_no, wasm_validate_fn=lambda b: (True, "ok"))
        self.assertEqual(out2["status"], "FAIL")
        self.assertFalse(out2["counters_present"])

    def test_byte_mismatch_fails(self):
        r1 = self._make_run(module=MINIMAL_VALID_WASM, counters={"pipeline_creations": 3})
        r2 = self._make_run(module=MINIMAL_VALID_WASM + b"\x00", counters={"pipeline_creations": 0})
        out = d16.evaluate_benchmark_runs(r1, r2, wasm_validate_fn=lambda b: (True, "ok"))
        self.assertEqual(out["status"], "FAIL")
        self.assertFalse(out["byte_identical"])

    def test_wasm_validate_failure_fails(self):
        r1 = self._make_run(counters={"pipeline_creations": 3})
        r2 = self._make_run(counters={"pipeline_creations": 0})
        out = d16.evaluate_benchmark_runs(r1, r2, wasm_validate_fn=lambda b: (False, "invalid wasm"))
        self.assertEqual(out["status"], "FAIL")
        self.assertFalse(out["wasm_validate"])

    def test_group_benchmark_uses_fresh_context_and_destroys_it(self):
        destroyed = []
        fake_ctx = SimpleNamespace(destroy=lambda: destroyed.append(True))
        runs = [
            self._make_run(counters={"pipeline_creations": 4, "pipeline_cache_hits": 0}, total_ms=10.0),
            self._make_run(counters={"pipeline_creations": 0, "pipeline_cache_hits": 4}, total_ms=12.0),
        ]
        with mock.patch.object(d16, "open_gpu_context_classified", return_value=(fake_ctx, None)) as m_open, \
             mock.patch.object(d16, "_gpu_compile", side_effect=runs), \
             mock.patch.object(d16, "_wasm_validate", return_value=(True, "ok")):
            out = d16.group_benchmark(require_hardware=False)
        m_open.assert_called_once_with(require_hardware=False, fresh=True)
        self.assertEqual(destroyed, [True])
        self.assertEqual(out["status"], "PASS")
        self.assertTrue(out["cached"])


if __name__ == "__main__":
    unittest.main()
