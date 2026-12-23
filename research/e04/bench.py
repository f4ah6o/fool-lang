"""E04 の生ベンチマーク。

実行（リポジトリ直下で）:
    .venv/bin/python -m research.e04.bench

出力:
    research/e04/results/e04_bench.json  … 全試行の生値（時間サンプル、計数、メモリ）
    research/e04/results/e04_bench.csv   … 1行1構成の要約

時間は ``time.perf_counter_ns`` で ``run_config`` 全体（深さの累積和、キー生成、
ブロック最小値の区間木の構築、ブロック内探索、ブロック外探索、候補統合、結果辞書）
を測る。入力生成と独立オラクルによる正誤判定は時間に含めない。
メモリは別の1回を ``tracemalloc`` で測った Python の割当ピークで、結果辞書を含む。
最適化オプションは付けず、乱数は固定シードのみ使う（入力はすべて決定的生成）。
"""

from __future__ import annotations

import argparse
import csv
import gc
import json
import platform
import statistics
import sys
import time
import tracemalloc
from datetime import datetime, timezone
from pathlib import Path

from research.e04 import impl
from research.e04.tests import oracle

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
TARGET_LENGTHS = (129, 513, 2049, 4097, 8193, 16385)
DEFAULT_REPS = 7


def flat(k: int) -> str:
    return "x+" * k + "y"


def right(d: int) -> str:
    return "x+(" * d + "y" + ")" * d


def left(d: int) -> str:
    return "(" * (d - 1) + "x" + "+y)" * (d - 1)


def balanced(h: int) -> str:
    level = "x"
    for depth in range(1, h + 1):
        op = "+" if depth % 2 == 1 else "*"
        level = "(" + level + op + level + ")"
    return level


def redundant(d: int) -> str:
    return "(" * d + "x" + ")" * d + "+y"


def cross(shift: int, k: int) -> str:
    return "(" * shift + "x+" * k + "y" + ")" * shift


def family_inputs() -> list[dict]:
    out: list[dict] = []
    for length in TARGET_LENGTHS:
        k = (length - 1) // 2
        assert len(flat(k)) == length
        out.append({"family": "flat", "label": f"flat_len{length}", "source": flat(k)})
    for length in TARGET_LENGTHS:
        d = (length - 1) // 4
        assert len(right(d)) == length
        out.append({"family": "right", "label": f"right_len{length}", "source": right(d)})
    for d in (43, 171, 683, 1365, 2731, 5461):
        out.append({"family": "left", "label": f"left_d{d}", "source": left(d)})
    for h in (5, 7, 9, 10, 11, 12):
        out.append({"family": "balanced", "label": f"balanced_h{h}", "source": balanced(h)})
    for length in TARGET_LENGTHS:
        d = (length - 3) // 2
        assert len(redundant(d)) == length
        out.append({"family": "redundant", "label": f"redundant_len{length}", "source": redundant(d)})
    for length in TARGET_LENGTHS:
        shift = 7
        k = (length - 2 * shift - 1) // 2
        assert len(cross(shift, k)) == length
        out.append({"family": "cross", "label": f"cross_len{length}", "source": cross(shift, k)})
    return out


SMALL_BODIES = (
    "x+x*x+x*x+x",
    "x*(x+x)+y*x",
    "x+x+x+x+x+x+x",
    "x*(y+x*(x+y))",
    "(x+y)*(x+y)+x",
    "x+x*x",
    "x*(y+z)",
)
MANY_SMALL_COUNT = 2048


def time_samples(source: str, config: tuple[str, str, int], reps: int) -> tuple[list[float], dict, dict]:
    samples: list[float] = []
    out: dict = {}
    stats: dict = {}
    for _ in range(reps):
        t0 = time.perf_counter_ns()
        out, stats = impl.run_config(source, config)
        samples.append((time.perf_counter_ns() - t0) / 1e6)
    return samples, out, stats


def measure_memory(source: str, config: tuple[str, str, int]) -> tuple[int, dict, dict]:
    gc.collect()
    tracemalloc.start()
    try:
        out, stats = impl.run_config(source, config)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return peak, out, stats


def preprocess_only(source: str, width: int) -> tuple[float, int]:
    """共通前処理（深さ、キー、ブロック最小値の区間木）だけの時間と比較回数。"""
    t0 = time.perf_counter_ns()
    keys, n, limit = impl.build_keys(source)
    b = width if width < n else n
    _tree, _m, tree_build = impl._build_block_tree(keys, n, b)
    return (time.perf_counter_ns() - t0) / 1e6, tree_build


def run_expression_bench(reps: int) -> tuple[list[dict], list[dict], dict]:
    rows: list[dict] = []
    prep_rows: list[dict] = []
    inputs = family_inputs()
    for item in inputs:
        source = item["source"]
        expected = oracle.parse_parents(source)
        for config in impl.CONFIGS:
            label, variant, width = config
            # 正しさは計測前に独立オラクルと照合する。
            out_check, stats_check = impl.run_config(source, config)
            if out_check != expected:
                raise AssertionError(f"correctness failed: {item['label']} {label}")
            samples, _out, stats = time_samples(source, config, reps)
            peak, out_mem, stats_mem = measure_memory(source, config)
            if out_mem != expected or stats_mem != stats_check:
                raise AssertionError(f"memory run mismatch: {item['label']} {label}")
            del out_mem, out_check
            row = {
                "family": item["family"],
                "label": item["label"],
                "source_length": len(source),
                "padded_length": stats["padded_length"],
                "config": label,
                "variant": variant,
                "width": width,
                "capacity": stats["capacity"],
                "stats": stats,
                "local_state": impl.local_state_words(
                    variant, width, stats["max_stack"]
                ),
                "time_ms_samples": samples,
                "time_ms_median": statistics.median(samples),
                "time_ms_min": min(samples),
                "peak_bytes": peak,
                "peak_kib": peak / 1024.0,
                "correct": True,
            }
            rows.append(row)
        for width_label, width in (("width8", 8), ("seq_widthN", max(1, len(impl.depth_scan(source))))):
            psamples = []
            tree_build = 0
            for _ in range(reps):
                elapsed, tree_build = preprocess_only(source, width)
                psamples.append(elapsed)
            prep_rows.append(
                {
                    "family": item["family"],
                    "label": item["label"],
                    "source_length": len(source),
                    "padded_length": len(impl.depth_scan(source)),
                    "width_label": width_label,
                    "width": width,
                    "preprocess_ms_samples": psamples,
                    "preprocess_ms_median": statistics.median(psamples),
                    "tree_build_comparisons": tree_build,
                }
            )
    return rows, prep_rows, {"input_count": len(inputs)}


def run_many_small(reps: int, count: int = MANY_SMALL_COUNT) -> list[dict]:
    bodies = [SMALL_BODIES[i % len(SMALL_BODIES)] for i in range(count)]
    expected_by_body = {body: oracle.parse_parents(body) for body in set(SMALL_BODIES)}
    rows: list[dict] = []
    for config in impl.CONFIGS:
        label, variant, width = config
        # 正しさ: 各関数を独立オラクルと照合する。
        for body in bodies:
            out, _ = impl.run_config(body, config)
            if out != expected_by_body[body]:
                raise AssertionError(f"many_small correctness failed: {label} {body}")
        samples: list[float] = []
        for _ in range(reps):
            t0 = time.perf_counter_ns()
            for body in bodies:
                impl.run_config(body, config)
            samples.append((time.perf_counter_ns() - t0) / 1e6)
        # 集計値（1関数あたりの構成は全関数で同じ計数を合計する）。
        aggregate = {
            "stack": 0,
            "inblock_rescan": 0,
            "block_tree_build": 0,
            "block_tree_search": 0,
            "hit_rescan": 0,
            "merge": 0,
            "key_comparisons_total": 0,
            "max_stack": 0,
        }
        sample_stats: dict = {}
        for body in bodies:
            _, stats = impl.run_config(body, config)
            sample_stats = stats
            for key in aggregate:
                if key == "max_stack":
                    aggregate[key] = max(aggregate[key], stats[key])
                else:
                    aggregate[key] += stats[key]
        gc.collect()
        tracemalloc.start()
        try:
            for body in bodies:
                out, _ = impl.run_config(body, config)
                if out != expected_by_body[body]:
                    raise AssertionError(f"many_small memory-run mismatch: {label} {body}")
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        total_ms = statistics.median(samples)
        rows.append(
            {
                "family": "many_small",
                "label": f"many_small_M{count}",
                "function_count": count,
                "total_source_chars": sum(len(b) for b in bodies),
                "templates": list(SMALL_BODIES),
                "config": label,
                "variant": variant,
                "width": width,
                "capacity": width if variant == "fixed" else None,
                "aggregate_stats": aggregate,
                "stack_storage": sample_stats.get("stack_storage", "none"),
                "key_comparisons_total": aggregate["key_comparisons_total"],
                "local_state": impl.local_state_words(variant, width, aggregate["max_stack"]),
                "time_ms_samples": samples,
                "time_ms_median": total_ms,
                "time_ms_per_function_median": total_ms / count,
                "time_ms_min": min(samples),
                "peak_bytes": peak,
                "peak_kib": peak / 1024.0,
                "correct": True,
            }
        )
    return rows


def write_csv(rows: list[dict], path: Path) -> None:
    columns = [
        "family",
        "label",
        "source_length",
        "padded_length",
        "config",
        "variant",
        "width",
        "capacity",
        "stack_storage",
        "key_comparisons_total",
        "stack",
        "inblock_rescan",
        "block_tree_build",
        "block_tree_search",
        "hit_rescan",
        "merge",
        "max_stack",
        "time_ms_median",
        "time_ms_min",
        "peak_kib",
        "correct",
    ]
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            flat_row = {
                "family": row["family"],
                "label": row["label"],
                "source_length": row["source_length"],
                "padded_length": row["padded_length"],
                "config": row["config"],
                "variant": row["variant"],
                "width": row["width"],
                "capacity": row["capacity"],
                "stack_storage": row["stats"]["stack_storage"],
                "time_ms_median": row["time_ms_median"],
                "time_ms_min": row["time_ms_min"],
                "peak_kib": row["peak_kib"],
                "correct": row["correct"],
            }
            for key in (
                "key_comparisons_total",
                "stack",
                "inblock_rescan",
                "block_tree_build",
                "block_tree_search",
                "hit_rescan",
                "merge",
                "max_stack",
            ):
                flat_row[key] = row["stats"][key]
            writer.writerow(flat_row)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reps", type=int, default=DEFAULT_REPS)
    parser.add_argument("--many-small-count", type=int, default=MANY_SMALL_COUNT)
    parser.add_argument("--out-dir", type=Path, default=RESULTS)
    args = parser.parse_args(argv)
    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    meta = {
        "experiment": "E04",
        "started_utc": datetime.now(timezone.utc).isoformat(),
        "python": sys.version,
        "python_optimize": sys.flags.optimize,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "timer": "time.perf_counter_ns",
        "reps": args.reps,
        "memory_method": "gc.collect(); tracemalloc.start(); run_config; peak=tracemalloc.get_traced_memory()[1]",
        "time_scope": "run_config whole pipeline (depth scan, key build, block tree build, search, merge, result dict); excludes input generation and oracle check",
        "note": "Python model. fixed_* uses a non-resizable ctypes.c_uint32 * w array with an explicit top and bounds check; dynamic_* and seq use Python lists; rescan_* uses scalar locals only. None is a v0 or GPU implementation.",
        "fixed_storage": "ctypes.c_uint32 * capacity (non-resizable; no append/pop; bounds checked before write)",
        "dynamic_storage": "Python list (resizable)",
        "widths": list(impl.WIDTHS),
        "configs": [list(c) for c in impl.CONFIGS],
        "target_lengths": list(TARGET_LENGTHS),
    }
    rows, prep_rows, _ = run_expression_bench(args.reps)
    many_rows = run_many_small(args.reps, args.many_small_count)
    payload = {
        "meta": meta,
        "finished_utc": datetime.now(timezone.utc).isoformat(),
        "expression_rows": rows,
        "preprocessing_rows": prep_rows,
        "many_small_rows": many_rows,
    }
    json_path = out_dir / "e04_bench.json"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    write_csv(rows, out_dir / "e04_bench.csv")
    print(f"wrote {json_path} ({json_path.stat().st_size} bytes), rows={len(rows)}, prep_rows={len(prep_rows)}, many_small_rows={len(many_rows)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
