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


class TestGpuContextCacheIsolation(unittest.TestCase):
    """GPU-free tests for pipeline cache isolation across shader, layout, and device."""

    def _make_fake_context(self, device_obj=None):
        from gpu.compiler.context import GpuCapabilities, GpuContext

        ctx = GpuContext.__new__(GpuContext)
        ctx.context_id = "fake-ctx"
        ctx.require_hardware = False
        ctx._destroyed = False
        ctx._lost_reason = None
        ctx.init_retry_history = []
        ctx.adapter = object()
        ctx.device = device_obj if device_obj is not None else object()
        ctx.adapter_info = {"adapter_type": "CPU", "device": "fake-llvmpipe"}
        ctx.capabilities = GpuCapabilities(
            adapter_info=ctx.adapter_info,
            adapter_type="CPU",
            backend_type="Vulkan",
            execution_mode="webgpu_software",
            device_limits={},
            device_features=[],
            supports_timestamp_query=False,
        )
        ctx.init_timings_ms = {"adapter_init_ms": 0.1, "device_init_ms": 0.1}
        ctx._pipelines = {}
        ctx._shader_modules = {}
        ctx._counters = GpuContext._fresh_counters()
        return ctx

    def test_same_shader_layout_device_reuses_pipeline(self):
        ctx = self._make_fake_context()
        shader_calls = []
        pipe_calls = []

        def mk_shader(code, key):
            tok = ("shader", len(shader_calls), key)
            shader_calls.append((code, key))
            return tok

        def mk_pipe(mod, bindings, key):
            tok = (("pipe", len(pipe_calls), mod, tuple(bindings)), ("bgl", len(pipe_calls)))
            pipe_calls.append((mod, tuple(bindings), key))
            return tok

        p1, _ = ctx.get_or_create_pipeline("k", "fn main() {}", ["ro", "rw"], create_shader_fn=mk_shader, create_pipeline_fn=mk_pipe)
        c1 = ctx.snapshot_counters()
        self.assertEqual(c1["pipeline_creations"], 1)
        self.assertEqual(c1["pipeline_cache_hits"], 0)
        self.assertEqual(c1["shader_compilations"], 1)

        p2, _ = ctx.get_or_create_pipeline("k", "fn main() {}", ["ro", "rw"], create_shader_fn=mk_shader, create_pipeline_fn=mk_pipe)
        c2 = ctx.snapshot_counters()
        self.assertIs(p1, p2)
        self.assertEqual(c2["pipeline_creations"], 1)
        self.assertEqual(c2["pipeline_cache_hits"], 1)
        self.assertEqual(c2["shader_compilations"], 1)

    def test_different_shader_does_not_reuse_pipeline(self):
        ctx = self._make_fake_context()
        seq = [0]

        def mk_shader(code, key):
            seq[0] += 1
            return ("shader", seq[0], code)

        def mk_pipe(mod, bindings, key):
            seq[0] += 1
            return (("pipe", seq[0], mod), ("bgl", seq[0]))

        p1, _ = ctx.get_or_create_pipeline("k", "fn main() { /* v1 */ }", ["ro"], create_shader_fn=mk_shader, create_pipeline_fn=mk_pipe)
        p2, _ = ctx.get_or_create_pipeline("k", "fn main() { /* v2 */ }", ["ro"], create_shader_fn=mk_shader, create_pipeline_fn=mk_pipe)
        self.assertIsNot(p1, p2)
        c = ctx.snapshot_counters()
        self.assertEqual(c["pipeline_creations"], 2)
        self.assertEqual(c["pipeline_cache_hits"], 0)
        self.assertEqual(c["shader_compilations"], 2)

    def test_different_layout_does_not_reuse_pipeline(self):
        ctx = self._make_fake_context()
        seq = [0]

        def mk_shader(code, key):
            seq[0] += 1
            return ("shader", seq[0])

        def mk_pipe(mod, bindings, key):
            seq[0] += 1
            return (("pipe", seq[0], tuple(bindings)), ("bgl", seq[0]))

        p1, _ = ctx.get_or_create_pipeline("k", "fn main() {}", ["ro", "rw"], create_shader_fn=mk_shader, create_pipeline_fn=mk_pipe)
        p2, _ = ctx.get_or_create_pipeline("k", "fn main() {}", ["rw", "rw"], create_shader_fn=mk_shader, create_pipeline_fn=mk_pipe)
        self.assertIsNot(p1, p2)
        c = ctx.snapshot_counters()
        self.assertEqual(c["pipeline_creations"], 2)
        self.assertEqual(c["pipeline_cache_hits"], 0)
        # Same shader module on same device can be reused, but pipeline must be distinct
        self.assertEqual(c["shader_compilations"], 1)
        self.assertEqual(c["shader_cache_hits"], 1)

    def test_different_device_does_not_reuse_pipeline(self):
        dev_a = object()
        dev_b = object()
        ctx_a = self._make_fake_context(device_obj=dev_a)
        ctx_b = self._make_fake_context(device_obj=dev_b)
        seq = [0]

        def mk_shader(code, key):
            seq[0] += 1
            return ("shader", seq[0])

        def mk_pipe(mod, bindings, key):
            seq[0] += 1
            return (("pipe", seq[0]), ("bgl", seq[0]))

        p_a, _ = ctx_a.get_or_create_pipeline("k", "fn main() {}", ["ro"], create_shader_fn=mk_shader, create_pipeline_fn=mk_pipe)
        p_b, _ = ctx_b.get_or_create_pipeline("k", "fn main() {}", ["ro"], create_shader_fn=mk_shader, create_pipeline_fn=mk_pipe)
        self.assertIsNot(p_a, p_b)
        self.assertEqual(ctx_a.snapshot_counters()["pipeline_creations"], 1)
        self.assertEqual(ctx_b.snapshot_counters()["pipeline_creations"], 1)

        # Even if a context's device object changes, the cache key includes id(device)
        ctx_a.device = dev_b
        p_a2, _ = ctx_a.get_or_create_pipeline("k", "fn main() {}", ["ro"], create_shader_fn=mk_shader, create_pipeline_fn=mk_pipe)
        self.assertIsNot(p_a, p_a2)
        self.assertEqual(ctx_a.snapshot_counters()["pipeline_creations"], 2)
        self.assertEqual(ctx_a.snapshot_counters()["pipeline_cache_hits"], 0)

    def test_disabled_cache_recreates_every_time(self):
        ctx = self._make_fake_context()
        seq = [0]

        def mk_shader(code, key):
            seq[0] += 1
            return ("shader", seq[0])

        def mk_pipe(mod, bindings, key):
            seq[0] += 1
            return (("pipe", seq[0]), ("bgl", seq[0]))

        p1, _ = ctx.get_or_create_pipeline("k", "fn main() {}", ["ro"], create_shader_fn=mk_shader, create_pipeline_fn=mk_pipe, enable_cache=False)
        p2, _ = ctx.get_or_create_pipeline("k", "fn main() {}", ["ro"], create_shader_fn=mk_shader, create_pipeline_fn=mk_pipe, enable_cache=False)
        self.assertIsNot(p1, p2)
        c = ctx.snapshot_counters()
        self.assertEqual(c["pipeline_creations"], 2)
        self.assertEqual(c["pipeline_cache_hits"], 0)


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
        from gpu.compiler import context as ctx_mod

        if ctx_mod.wgpu is None:
            self.skipTest("wgpu is not installed in this Python environment")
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
