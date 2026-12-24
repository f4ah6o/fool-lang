"""Draft 16 (M2 / M7): Tests for GpuContext ownership, evidence binding, and cache safety."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if os.path.isdir("/tmp/pylibs") and "/tmp/pylibs" not in sys.path:
    sys.path.insert(0, "/tmp/pylibs")

from seed.api import load_rules


def _try_import_gpu():
    try:
        from gpu.compiler import (
            GPUDeviceLostError,
            GPUHardwareRequiredError,
            GPULimitError,
            GPUUnavailableError,
            GpuContext,
            classify_execution_mode,
            program_compile,
        )

        return (
            GpuContext,
            GPUDeviceLostError,
            GPUHardwareRequiredError,
            GPULimitError,
            GPUUnavailableError,
            classify_execution_mode,
            program_compile,
        )
    except Exception as exc:
        raise unittest.SkipTest(f"GPU compiler unavailable: {exc}") from exc


class TestGpuContextClassification(unittest.TestCase):
    def test_classify_execution_mode(self):
        from gpu.compiler.context import classify_execution_mode

        self.assertEqual(
            classify_execution_mode({"adapter_type": "CPU", "device": "llvmpipe"}),
            "webgpu_software",
        )
        self.assertEqual(
            classify_execution_mode({"adapter_type": "DiscreteGPU", "device": "RTX 4090"}),
            "webgpu_hardware",
        )
        self.assertEqual(
            classify_execution_mode({"adapter_type": "IntegratedGPU", "device": "Apple M4"}),
            "webgpu_hardware",
        )
        self.assertEqual(
            classify_execution_mode({"adapter_type": "DiscreteGPU", "device": "SwiftShader"}),
            "webgpu_software",
        )
        self.assertEqual(classify_execution_mode(None), "unknown")
        self.assertEqual(classify_execution_mode({}), "unknown")


class TestGpuContextLive(unittest.TestCase):
    def setUp(self):
        (
            self.GpuContext,
            self.GPUDeviceLostError,
            self.GPUHardwareRequiredError,
            self.GPULimitError,
            self.GPUUnavailableError,
            self.classify_execution_mode,
            self.program_compile,
        ) = _try_import_gpu()
        self.rules = load_rules()
        self.v1_src = (ROOT / "language" / "v1.fool").read_text(encoding="utf-8")

    def test_context_reuse_evidence_and_destroy(self):
        try:
            ctx = self.GpuContext()
        except self.GPUUnavailableError as exc:
            self.skipTest(str(exc))

        try:
            r1 = self.program_compile(self.v1_src, self.rules, context=ctx)
            r2 = self.program_compile(self.v1_src, self.rules, context=ctx)
            self.assertEqual(r1["module"], r2["module"])
            self.assertEqual(len(r1["module"]), 681)

            ev1 = r1.evidence
            ev2 = r2.evidence
            self.assertEqual(ev1["schemaVersion"], "fool-gpu-evidence/1")
            self.assertEqual(ev1["contextId"], ctx.context_id)
            self.assertEqual(ev2["contextId"], ctx.context_id)
            self.assertEqual(ev1["functionCount"], 8)
            self.assertGreater(ev1["dispatchCount"], 0)
            self.assertGreater(ev1["allocatedBytes"], 0)
            self.assertGreater(ev1["uploadBytes"], 0)
            self.assertGreater(ev1["readbackBytes"], 0)
            self.assertEqual(ev1["artifactSha256"], ev2["artifactSha256"])
            # Warm reuse on the same context must not recreate pipelines
            self.assertEqual(r2["counters"]["pipeline_creations"], 0)

            # Failure followed by success must not leak state
            with self.assertRaises(ValueError):
                self.program_compile("fn bad( -> u32 { return 1 }", self.rules, context=ctx)
            r3 = self.program_compile(self.v1_src, self.rules, context=ctx)
            self.assertEqual(r3["module"], r1["module"])

            # Separate context must be isolated with its own context_id
            ctx2 = self.GpuContext()
            try:
                self.assertNotEqual(ctx.context_id, ctx2.context_id)
                r_iso = self.program_compile(
                    "fn f(x: u32) -> u32 {\n  return x + 1\n}", self.rules, context=ctx2
                )
                self.assertEqual(r_iso.evidence["contextId"], ctx2.context_id)
            finally:
                ctx2.destroy()
        finally:
            ctx.destroy()

        # Destroyed context must raise GPUDeviceLostError
        with self.assertRaises(self.GPUDeviceLostError):
            self.program_compile(self.v1_src, self.rules, context=ctx)

    def test_hardware_required_rejects_software_adapter(self):
        try:
            ctx = self.GpuContext()
        except self.GPUUnavailableError as exc:
            self.skipTest(str(exc))
        mode = ctx.capabilities.execution_mode
        ctx.destroy()
        if mode == "webgpu_software":
            with self.assertRaises(self.GPUHardwareRequiredError):
                self.GpuContext(require_hardware=True)

    def test_limit_error_diagnosed(self):
        try:
            with self.assertRaises(self.GPULimitError):
                self.GpuContext(required_limits={"maxStorageBufferBindingSize": 10**18})
        except self.GPUUnavailableError as exc:
            self.skipTest(str(exc))


if __name__ == "__main__":
    unittest.main()
