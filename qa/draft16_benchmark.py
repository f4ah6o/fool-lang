#!/usr/bin/env python3
"""Draft 16 (M6 / M7): Stage profiling and reproducible GPU compiler benchmarks.

Supports modes:
  - cold    : fresh GpuContext per run (measures adapter/device/shader/pipeline init)
  - warm    : explicit GpuContext reuse after warmup (measures steady-state compile)
  - scaling : warm compile across 8 / 16 / 67 / 72 / 116 / 203 functions

Reports min, median, mean, p95 (with sample count caveat), stdev, dispatchCount,
allocatedBytes, uploadBytes, readbackBytes, pipelineCreations, executionMode,
and timing source (`cpu_wall_clock_with_sync` when timestamp queries unavailable).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if os.path.isdir("/tmp/pylibs") and "/tmp/pylibs" not in sys.path:
    sys.path.insert(0, "/tmp/pylibs")


def _concat(*rels: str) -> str:
    return "\n".join((ROOT / r).read_text(encoding="utf-8") for r in rels)


def load_target_sources() -> dict[str, tuple[int, str]]:
    import bootstrap

    return {
        "8_v1": (8, _concat("language/v1.fool")),
        "16_lexer": (16, _concat("language/v1.fool", "bootstrap/lexer.fool")),
        "67_parser": (67, _concat("language/v1.fool", "bootstrap/lexer.fool", "bootstrap/parser.fool")),
        "72_wasm": (72, _concat("language/v1.fool", "bootstrap/lexer.fool", "bootstrap/parser.fool", "bootstrap/wasm.fool")),
        "116_module": (116, _concat("language/v1.fool", "bootstrap/lexer.fool", "bootstrap/parser.fool", "bootstrap/wasm.fool", "bootstrap/module.fool")),
        "203_compiler": (203, bootstrap.compiler_source()),
    }


def _stats(samples_ms: list[float]) -> dict[str, Any]:
    s = sorted(samples_ms)
    n = len(s)
    p95_idx = min(n - 1, max(0, math.ceil(0.95 * n) - 1))
    return {
        "sample_count": n,
        "min_ms": round(s[0], 3),
        "median_ms": round(statistics.median(s), 3),
        "mean_ms": round(statistics.fmean(s), 3),
        "p95_ms": round(s[p95_idx], 3),
        "p95_note": f"empirical p95 over n={n} samples" + (" (small sample size)" if n < 20 else ""),
        "stdev_ms": round(statistics.stdev(s), 3) if n >= 2 else 0.0,
        "samples_ms": [round(x, 3) for x in samples_ms],
    }


def run_benchmark(
    *,
    targets: list[str],
    iters: int = 3,
    warmup: int = 1,
    include_cold: bool = True,
    require_hardware: bool = False,
) -> dict[str, Any]:
    from seed.api import load_rules
    from gpu.compiler import GpuContext, program_compile

    rules = load_rules()
    all_sources = load_target_sources()

    cold_results: dict[str, Any] = {}
    if include_cold:
        # Measure one cold run on 8_v1 (fresh GpuContext) to isolate shader/pipeline compilation cost
        cold_target = "8_v1" if "8_v1" in targets else targets[0]
        _, csrc = all_sources[cold_target]
        cctx = GpuContext(require_hardware=require_hardware)
        try:
            res = program_compile(csrc, rules, context=cctx)
            cold_results[cold_target] = {
                "init_timings_ms": dict(cctx.init_timings_ms),
                "timings_ms": res["timings_ms"],
                "counters": res["counters"],
                "evidence": res.evidence,
                "wasm_bytes": len(res["module"]),
            }
        finally:
            cctx.destroy()

    ctx = GpuContext(require_hardware=require_hardware)
    try:
        # Warmup once on 8_v1 so shader modules & pipelines are populated
        if warmup > 0:
            _, wsrc = all_sources["8_v1"]
            for _ in range(warmup):
                program_compile(wsrc, rules, context=ctx)

        warm_results: dict[str, Any] = {}
        for tname in targets:
            expected_fns, src = all_sources[tname]
            totals: list[float] = []
            frontends: list[float] = []
            encoders: list[float] = []
            last_res = None
            for _ in range(iters):
                last_res = program_compile(src, rules, context=ctx)
                totals.append(last_res["timings_ms"]["total"])
                frontends.append(last_res["timings_ms"]["frontend"])
                encoders.append(last_res["timings_ms"]["encoder"])
            warm_results[tname] = {
                "expected_functions": expected_fns,
                "source_bytes": len(src.encode("utf-8")),
                "wasm_bytes": len(last_res["module"]),
                "total": _stats(totals),
                "frontend": _stats(frontends),
                "encoder": _stats(encoders),
                "last_frontend_stages_ms": last_res["timings_ms"].get("frontend_stages", {}),
                "counters": last_res["counters"],
                "evidence": last_res.evidence,
            }

        return {
            "schemaVersion": "fool-draft16-benchmark/1",
            "capabilities": ctx.capabilities.to_dict(),
            "iters": iters,
            "warmup": warmup,
            "timing_source": (
                "gpu_timestamp_and_cpu_wall_clock"
                if ctx.capabilities.supports_timestamp_query
                else "cpu_wall_clock_with_sync"
            ),
            "cold": cold_results,
            "warm": warm_results,
        }
    finally:
        ctx.destroy()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Draft 16 GPU compiler stage profiling & benchmarks.")
    parser.add_argument(
        "--targets",
        nargs="+",
        default=["8_v1", "16_lexer", "67_parser", "72_wasm", "116_module", "203_compiler"],
    )
    parser.add_argument("--iters", type=int, default=3)
    parser.add_argument("--warmup", type=int, default=1)
    parser.add_argument("--no-cold", action="store_true")
    parser.add_argument("--require-hardware", action="store_true")
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args(argv)

    rep = run_benchmark(
        targets=args.targets,
        iters=args.iters,
        warmup=args.warmup,
        include_cold=not args.no_cold,
        require_hardware=args.require_hardware,
    )
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(rep, indent=2) + "\n", encoding="utf-8")
    for name, row in rep["warm"].items():
        print(
            f"[bench] {name:14s}: wasm={row['wasm_bytes']:6d}B "
            f"median={row['total']['median_ms']:8.1f}ms "
            f"(frontend={row['frontend']['median_ms']:8.1f}ms, encoder={row['encoder']['median_ms']:6.1f}ms) "
            f"dispatches={row['counters']['dispatch_count']} "
            f"alloc={row['counters']['allocated_bytes']}B "
            f"readback={row['counters']['readback_bytes']}B "
            f"pipes={row['counters']['pipeline_creations']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
