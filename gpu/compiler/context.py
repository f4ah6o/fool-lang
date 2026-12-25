"""Draft 16 (M2 / P1-02): Explicit GPU adapter/device ownership, capabilities, and execution evidence.

Binds adapter detection, device creation, limit checking, shader/pipeline caching,
and per-compile execution evidence into a single explicit owner (``GpuContext``) so
that reported adapter/backend metadata always comes from the exact WebGPU device
that executed the compute shaders.
"""
from __future__ import annotations

import hashlib
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

try:
    import wgpu
except ImportError:  # pragma: no cover - CPU-only environments
    wgpu = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parent.parent.parent

EVIDENCE_SCHEMA_VERSION = "fool-gpu-evidence/1"


class ExecutionMode(str, Enum):
    CPU = "cpu"
    SAVED_REPLAY = "saved_replay"
    WEBGPU_SOFTWARE = "webgpu_software"
    WEBGPU_HARDWARE = "webgpu_hardware"
    UNKNOWN = "unknown"


_VALID_EXECUTION_MODES = {m.value for m in ExecutionMode}
_REQUIRED_EVIDENCE_KEYS = (
    "schemaVersion",
    "commit",
    "sourceSha256",
    "artifactSha256",
    "executionMode",
    "adapter",
    "backend",
    "deviceLimits",
    "deviceFeatures",
    "inputBytes",
    "functionCount",
    "dispatchCount",
    "allocatedBytes",
    "uploadBytes",
    "readbackBytes",
    "timings",
    "status",
)


def validate_evidence_dict(payload: Any) -> list[str]:
    """Return a list of schema validation errors for a fool-gpu-evidence/1 dict."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["evidence must be a dict"]
    if payload.get("schemaVersion") != EVIDENCE_SCHEMA_VERSION:
        errors.append(f"invalid schemaVersion: {payload.get('schemaVersion')!r}")
    mode = payload.get("executionMode")
    if mode not in _VALID_EXECUTION_MODES:
        errors.append(f"invalid executionMode: {mode!r}")
    for k in _REQUIRED_EVIDENCE_KEYS:
        if k not in payload:
            errors.append(f"missing required key: {k}")
    if mode == ExecutionMode.WEBGPU_HARDWARE.value:
        if classify_execution_mode(payload.get("adapter")) != ExecutionMode.WEBGPU_HARDWARE.value:
            errors.append("executionMode claims webgpu_hardware but adapter is not hardware")
    return errors

_SOFTWARE_TOKENS = (
    "llvmpipe",
    "swiftshader",
    "lavapipe",
    "software",
    "microsoft basic render",
    "warp",
)


class GPUUnavailableError(RuntimeError):
    """Raised when no usable WebGPU adapter/device or optional GPU dependency is available."""


class GPUDeviceLostError(RuntimeError):
    """Raised when attempting to compile on a destroyed or lost GpuContext."""


class GPULimitError(RuntimeError):
    """Raised when the WebGPU device limits cannot satisfy required minimums."""


class GPUHardwareRequiredError(RuntimeError):
    """Raised when require_hardware=True but only a software/unknown adapter exists."""


def classify_execution_mode(adapter_info: dict[str, Any] | None) -> str:
    """Classify an adapter info dict into webgpu_hardware | webgpu_software | unknown."""
    if not adapter_info or not isinstance(adapter_info, dict):
        return "unknown"
    atype = str(adapter_info.get("adapter_type", "")).strip().lower()
    haystack = " ".join(
        str(adapter_info.get(k, "")).lower()
        for k in ("vendor", "device", "description", "architecture")
    )
    if atype == "cpu" or any(tok in haystack for tok in _SOFTWARE_TOKENS):
        return "webgpu_software"
    if atype in ("discretegpu", "integratedgpu", "discrete-gpu", "integrated-gpu"):
        return "webgpu_hardware"
    return "unknown"


def _git_head_sha() -> str | None:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            sha = proc.stdout.strip()
            if len(sha) >= 7:
                return sha
    except Exception:
        pass
    return None


def _extract_limits(obj: Any) -> dict[str, Any]:
    limits = getattr(obj, "limits", None)
    if limits is None:
        return {}
    if isinstance(limits, dict):
        return {str(k): v for k, v in limits.items()}
    out: dict[str, Any] = {}
    for k in dir(limits):
        if k.startswith("_"):
            continue
        try:
            v = getattr(limits, k)
            if isinstance(v, (int, float, str, bool)):
                out[k] = v
        except Exception:
            pass
    return out


def _extract_features(obj: Any) -> list[str]:
    feats = getattr(obj, "features", None)
    if feats is None:
        return []
    try:
        return sorted(str(f) for f in feats)
    except Exception:
        return []


@dataclass(frozen=True)
class GpuCapabilities:
    """Immutable snapshot of the adapter/device capabilities bound to a GpuContext."""

    adapter_info: dict[str, Any]
    adapter_type: str
    backend_type: str
    execution_mode: str
    device_limits: dict[str, Any]
    device_features: list[str]
    supports_timestamp_query: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "adapter": dict(self.adapter_info),
            "adapterType": self.adapter_type,
            "backend": self.backend_type,
            "executionMode": self.execution_mode,
            "deviceLimits": dict(self.device_limits),
            "deviceFeatures": list(self.device_features),
            "supportsTimestampQuery": self.supports_timestamp_query,
        }


@dataclass
class GpuExecutionEvidence:
    """Structured execution evidence bound to a single GPU compilation run."""

    schemaVersion: str = EVIDENCE_SCHEMA_VERSION
    commit: str | None = None
    sourceSha256: str | None = None
    artifactSha256: str | None = None
    executionMode: str = "unknown"
    adapter: dict[str, Any] | None = None
    backend: str | None = None
    deviceLimits: dict[str, Any] | None = None
    deviceFeatures: list[str] | None = None
    inputBytes: int | None = None
    functionCount: int | None = None
    tokenCount: int | None = None
    irCount: int | None = None
    dispatchCount: int | None = None
    allocatedBytes: int | None = None
    uploadBytes: int | None = None
    readbackBytes: int | None = None
    timings: dict[str, Any] = field(default_factory=dict)
    validation: dict[str, Any] | None = None
    status: str = "unknown"
    reason: str | None = None
    contextId: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schemaVersion": self.schemaVersion,
            "commit": self.commit,
            "sourceSha256": self.sourceSha256,
            "artifactSha256": self.artifactSha256,
            "executionMode": self.executionMode,
            "adapter": self.adapter,
            "backend": self.backend,
            "deviceLimits": self.deviceLimits,
            "deviceFeatures": self.deviceFeatures,
            "inputBytes": self.inputBytes,
            "functionCount": self.functionCount,
            "tokenCount": self.tokenCount,
            "irCount": self.irCount,
            "dispatchCount": self.dispatchCount,
            "allocatedBytes": self.allocatedBytes,
            "uploadBytes": self.uploadBytes,
            "readbackBytes": self.readbackBytes,
            "timings": self.timings,
            "validation": self.validation,
            "status": self.status,
            "reason": self.reason,
            "contextId": self.contextId,
        }


class GpuCompilationResult(dict):
    """Dict-compatible compilation result with typed accessors for evidence and timings."""

    @property
    def evidence(self) -> dict[str, Any] | None:
        return self.get("evidence")

    @property
    def module(self) -> bytes | None:
        return self.get("module")

    @property
    def status(self) -> str:
        return str(self.get("status", "unknown"))

    @property
    def timings(self) -> dict[str, Any]:
        return dict(self.get("timings_ms", {}))


class GpuContext:
    """Explicit owner of a WebGPU adapter, device, pipeline cache, and accounting counters.

    Guarantees:
    - Adapter metadata and device limits are queried from the exact adapter/device
      that executes the compute shaders.
    - Explicit reuse of one GpuContext shares its device, shader modules, pipelines,
      and immutable rules buffers across compilations.
    - Separate GpuContext instances are completely isolated (no cross-context state).
    - ``require_hardware=True`` rejects software/unknown adapters rather than silently
      falling back.
    """

    def __init__(
        self,
        *,
        power_preference: str = "high-performance",
        require_hardware: bool = False,
        required_limits: dict[str, int] | None = None,
        label: str = "fool-gpu-compiler",
    ) -> None:
        self.context_id = uuid.uuid4().hex[:12]
        self.require_hardware = bool(require_hardware)
        self._destroyed = False
        self._lost_reason: str | None = None
        self.init_retry_history: list[dict[str, Any]] = []

        if wgpu is None:
            raise GPUUnavailableError("wgpu is not installed in this Python environment")

        # Use engine.GPUUnavailableError when engine is importable so callers catching
        # either engine.GPUUnavailableError or context.GPUUnavailableError match.
        unavail_cls: type[RuntimeError] = GPUUnavailableError
        try:
            from .engine import GPUUnavailableError as _EngineGPUUnavailableError
            unavail_cls = _EngineGPUUnavailableError
        except ImportError as exc:
            mod_root = (getattr(exc, "name", None) or "").split(".")[0]
            if mod_root in ("wgpu", "numpy"):
                raise GPUUnavailableError(f"optional GPU dependency missing: {exc}") from exc
            raise

        t0 = time.perf_counter_ns()
        adapter = wgpu.gpu.request_adapter_sync(power_preference=power_preference)
        self.init_retry_history.append({
            "stage": "request_adapter",
            "power_preference": power_preference,
            "outcome": "found" if adapter is not None else "none",
        })
        if adapter is None and power_preference != "low-power":
            adapter = wgpu.gpu.request_adapter_sync(power_preference="low-power")
            self.init_retry_history.append({
                "stage": "request_adapter_retry",
                "power_preference": "low-power",
                "outcome": "found" if adapter is not None else "none",
            })
        if adapter is None:
            raise unavail_cls("no WebGPU adapter is available")
        t1 = time.perf_counter_ns()

        adapter_info = dict(adapter.info)
        exec_mode = classify_execution_mode(adapter_info)
        if require_hardware and exec_mode != "webgpu_hardware":
            raise GPUHardwareRequiredError(
                f"hardware GPU required, but adapter classified as {exec_mode!r}: "
                f"{adapter_info.get('device', adapter_info)}"
            )

        if required_limits:
            avail_limits = _extract_limits(adapter)
            norm_avail = {k.replace("_", "").replace("-", "").lower(): (k, v) for k, v in avail_limits.items()}
            for k, min_val in required_limits.items():
                nk = k.replace("_", "").replace("-", "").lower()
                hit = norm_avail.get(nk)
                if hit is None:
                    raise GPULimitError(f"adapter does not report required limit {k!r}")
                orig_k, got = hit
                if int(got) < int(min_val):
                    raise GPULimitError(
                        f"adapter limit {orig_k}={got} is below required minimum {min_val}"
                    )

        device = adapter.request_device_sync(label=label)
        t2 = time.perf_counter_ns()

        self.adapter = adapter
        self.device = device
        self.adapter_info = adapter_info
        dev_limits = _extract_limits(device) or _extract_limits(adapter)
        dev_features = _extract_features(device)
        self.capabilities = GpuCapabilities(
            adapter_info=adapter_info,
            adapter_type=str(adapter_info.get("adapter_type", "unknown")),
            backend_type=str(adapter_info.get("backend_type", "unknown")),
            execution_mode=exec_mode,
            device_limits=dev_limits,
            device_features=dev_features,
            supports_timestamp_query="timestamp-query" in dev_features,
        )
        self.init_timings_ms = {
            "adapter_init_ms": round((t1 - t0) / 1e6, 3),
            "device_init_ms": round((t2 - t1) / 1e6, 3),
        }
        self._pipelines: dict[str, tuple[Any, Any]] = {}
        self._shader_modules: dict[str, Any] = {}
        self._counters = self._fresh_counters()

    @staticmethod
    def _fresh_counters() -> dict[str, int]:
        return {
            "dispatch_count": 0,
            "allocated_bytes": 0,
            "upload_bytes": 0,
            "readback_bytes": 0,
            "pipeline_creations": 0,
            "pipeline_cache_hits": 0,
            "shader_compilations": 0,
            "shader_cache_hits": 0,
            "buffer_allocations": 0,
        }

    def check_buffer_limit(self, nbytes: int, *, label: str = "buffer") -> None:
        """Raise GPULimitError if nbytes exceeds device max_storage_buffer_binding_size or max_buffer_size."""
        self.ensure_alive()
        norm = {k.replace("_", "").replace("-", "").lower(): int(v) for k, v in self.capabilities.device_limits.items()}
        for key in ("maxstoragebufferbindingsize", "maxbuffersize"):
            if key in norm and int(nbytes) > norm[key]:
                raise GPULimitError(
                    f"{label} size {nbytes} exceeds device limit {key}={norm[key]}"
                )

    def ensure_alive(self) -> None:
        if self._destroyed:
            raise GPUDeviceLostError(
                self._lost_reason or f"GpuContext {self.context_id} has been destroyed"
            )

    def mark_lost(self, reason: str = "device lost") -> None:
        self._destroyed = True
        self._lost_reason = reason
        self._pipelines.clear()
        self._shader_modules.clear()

    def destroy(self) -> None:
        if not self._destroyed:
            try:
                destroy_fn = getattr(self.device, "destroy", None)
                if callable(destroy_fn):
                    destroy_fn()
            except Exception:
                pass
            self.mark_lost("context destroyed")

    def reset_counters(self) -> None:
        self.ensure_alive()
        self._counters = self._fresh_counters()

    def snapshot_counters(self) -> dict[str, int]:
        return dict(self._counters)

    def record_allocation(self, nbytes: int, *, uploaded: bool = False) -> None:
        n = max(4, int(nbytes))
        self._counters["allocated_bytes"] += n
        self._counters["buffer_allocations"] += 1
        if uploaded:
            self._counters["upload_bytes"] += n

    def record_dispatch(self) -> None:
        self._counters["dispatch_count"] += 1

    def record_readback(self, nbytes: int) -> None:
        self._counters["readback_bytes"] += int(nbytes)

    def record_pipeline_creation(self) -> None:
        self._counters["pipeline_creations"] += 1

    def record_pipeline_cache_hit(self) -> None:
        self._counters["pipeline_cache_hits"] += 1

    def record_shader_compilation(self) -> None:
        self._counters["shader_compilations"] += 1

    def record_shader_cache_hit(self) -> None:
        self._counters["shader_cache_hits"] += 1

    def pipeline_cache_key(self, key: str, code: str, bindings: list[str] | tuple[str, ...]) -> tuple[str, str]:
        """Compute device-, shader-, and layout-scoped cache keys for a compute pipeline."""
        code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
        device_id = id(self.device)
        layout_sig = ",".join(str(b) for b in bindings)
        mod_key = f"{device_id}:{key}:{code_hash}"
        pipe_key = f"{device_id}:{key}:{code_hash}:{layout_sig}"
        return pipe_key, mod_key

    def get_or_create_pipeline(
        self,
        key: str,
        code: str,
        bindings: list[str] | tuple[str, ...],
        *,
        create_shader_fn: Any,
        create_pipeline_fn: Any,
        enable_cache: bool = True,
    ) -> tuple[Any, Any]:
        """Return a cached (pipeline, bgl) or create and record it.

        Cache keys include ``id(self.device)``, full SHA-256 of ``code``, and the
        exact binding layout signature so different shaders, layouts, or devices
        never improperly reuse a cached pipeline.
        """
        self.ensure_alive()
        pipe_key, mod_key = self.pipeline_cache_key(key, code, bindings)
        if enable_cache:
            cached = self._pipelines.get(pipe_key)
            if cached is not None:
                self.record_pipeline_cache_hit()
                return cached
        module = self._shader_modules.get(mod_key) if enable_cache else None
        if module is not None:
            self.record_shader_cache_hit()
        else:
            module = create_shader_fn(code, key)
            if enable_cache:
                self._shader_modules[mod_key] = module
            self.record_shader_compilation()
        pipeline, bgl = create_pipeline_fn(module, bindings, key)
        if enable_cache:
            self._pipelines[pipe_key] = (pipeline, bgl)
        self.record_pipeline_creation()
        return pipeline, bgl

    def build_evidence(
        self,
        *,
        source_bytes: bytes,
        artifact_bytes: bytes | None,
        function_count: int | None,
        token_count: int | None,
        ir_count: int | None,
        timings: dict[str, Any],
        status: str,
        reason: str | None = None,
        validation: dict[str, Any] | None = None,
    ) -> GpuExecutionEvidence:
        c = self.snapshot_counters()
        timing_payload = dict(timings)
        timing_payload.setdefault("adapter_init_ms", self.init_timings_ms["adapter_init_ms"])
        timing_payload.setdefault("device_init_ms", self.init_timings_ms["device_init_ms"])
        if self.capabilities.supports_timestamp_query:
            timing_payload.setdefault("timingSource", "gpu_timestamp_and_cpu_wall_clock")
        else:
            timing_payload.setdefault("timingSource", "cpu_wall_clock_with_sync")
            timing_payload.setdefault("gpuTimestampNs", None)
            timing_payload.setdefault(
                "gpuTimestampReason", "timestamp-query feature unavailable on device"
            )
        return GpuExecutionEvidence(
            schemaVersion=EVIDENCE_SCHEMA_VERSION,
            commit=_git_head_sha(),
            sourceSha256=hashlib.sha256(source_bytes).hexdigest(),
            artifactSha256=hashlib.sha256(artifact_bytes).hexdigest() if artifact_bytes is not None else None,
            executionMode=self.capabilities.execution_mode,
            adapter=dict(self.capabilities.adapter_info),
            backend=self.capabilities.backend_type,
            deviceLimits=dict(self.capabilities.device_limits),
            deviceFeatures=list(self.capabilities.device_features),
            inputBytes=len(source_bytes),
            functionCount=function_count,
            tokenCount=token_count,
            irCount=ir_count,
            dispatchCount=c["dispatch_count"],
            allocatedBytes=c["allocated_bytes"],
            uploadBytes=c["upload_bytes"],
            readbackBytes=c["readback_bytes"],
            timings=timing_payload,
            validation=validation,
            status=status,
            reason=reason,
            contextId=self.context_id,
        )
