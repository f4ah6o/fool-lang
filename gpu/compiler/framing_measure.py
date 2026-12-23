"""Draft 10 measurement: GPU-written Wasm module framing boundaries.

Run from the repository root::

    .venv/bin/python -m gpu.compiler.framing_measure

The script uses ``seed.api.load_rules()`` (the same rule table as the
production seed path), compiles the boundary cases through the real-GPU
``wasm_plan`` path, compares every framed module with the independent
CPU reference built from ``frontend.analyze`` + ``wasm_wgsl`` and writes
``results/draft10-e-gpu-framing.json`` / ``.md``.

Timings are wall-clock medians of the complete ``wasm_plan`` call (phase 1 +
phase 2 + lowering + framing + readback) on the real adapter.  No speed-up
claim is made; the numbers only show that the GPU framing path ran.
"""

from __future__ import annotations

import hashlib
import json
import platform
import statistics
import sys
import time
from pathlib import Path

from . import wasm_wgsl
from .engine import adapter_summary, wasm_plan

ROOT = Path(__file__).resolve().parents[2]
RESULTS = Path(__file__).resolve().parent / "results"
BIG = "2147483647"
MASK = 2**32 - 1


def fn(body: str, name: str = "f", param: str = "x") -> str:
    return f"fn {name}({param}:u32)->u32{{return {body}}}"


def _flat(n: int, big: int) -> str:
    terms = [BIG] * big + ["1"] * (n - big)
    return "+".join(terms)


def _many(count: int, body: str = "x+1") -> str:
    return " ".join(fn(body, f"f{i}") for i in range(count))


def build_cases() -> list[tuple[str, str, str]]:
    cases: list[tuple[str, str, str]] = [
        ("contract_example", fn("1+x*2"), "single function, small module"),
        ("body_len_127", fn(_flat(42, 0)), "expr 125 bytes -> body_len 127 (1-byte body ULEB)"),
        ("body_len_128", fn(_flat(41, 1)), "expr 126 bytes -> body_len 128 (2-byte body ULEB)"),
        ("code_payload_127", fn(_flat(40, 1)), "code payload 127 bytes (1-byte section ULEB)"),
        ("code_payload_128", fn(_flat(39, 2)), "code payload 128 bytes (2-byte section ULEB)"),
        ("export_payload_127", fn("x+1", "f" * 114), "export name len 114 -> export payload 127"),
        ("export_payload_128", fn("x+1", "f" * 115), "export name len 115 -> export payload 128"),
        ("export_name_len_127", fn("x+1", "f" * 127), "export name length ULEB boundary 127"),
        ("export_name_len_128", fn("x+1", "f" * 128), "export name length ULEB boundary 128"),
        ("functions_126", _many(126), "function payload 127; export index < 128"),
        ("functions_127", _many(127), "function payload 128; export index < 128"),
        ("functions_128", _many(128), "vector count 128 ULEB 2 bytes; export index 127/128"),
        ("functions_129", _many(129), "export index 128 needs 2-byte ULEB"),
        ("memory_named_function_second", fn("x+1", "a") + " " + fn("x*2", "memory") + " " + fn("x+3", "z"), "memory export renamed $memory"),
        ("long_name_1000", fn("x+1", "f" * 1000), "source-byte-sized name with only 13 tokens"),
        ("u32_literal_boundaries", " ".join(fn(str(v), f"v{i}") for i, v in enumerate([0, 63, 64, 127, 128, 2**31 - 1, 2**31, MASK])), "SLEB width boundaries inside framed bodies"),
    ]
    return cases


DIAGNOSTIC_CASES = [
    "fn f(x:u32)->u32{return 1+x*}}",
    "fn f(x:u32)->u32{return 1+x)}}",
    "fn f(x:u32)->u32{return 1+x*} fn g(y:u32)->u32{return y*}}",
    "fn f(x:u32)->u32{return 1++2}",
    "fn f(x:u32)->u32{return true+1}",
    "fn f(x:u32)->u32{return 1+x*4294967296}",
    "fn f(x:u32)->u32{return 1+x*2} fn f(y:u32)->u32{return y}",
    "fn f(x:u32)->u32{return x} // tail",
    "fn f(x:u32)->u32{return x} /* tail */",
    "fn f(x:u32)->u32{return x*1}",
    "fn f(x:u32)->u32{return x} é",
]


def _errors(result: dict) -> list[dict]:
    return [
        {"code": d["code"], "start": d["start"], "end": d["end"], "severity": d["severity"]}
        for d in result["diagnostics"]
    ]


def main() -> int:
    rules = None
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from frontend import analyze as cpu_analyze
    from seed.api import load_rules

    rules = load_rules()
    # Warm up pipelines and rule cache before timing.
    wasm_plan(fn("1+x*2"), rules)

    records = []
    for label, src, note in build_cases():
        runs = 7
        times: list[float] = []
        plan = None
        for _ in range(runs):
            t0 = time.perf_counter_ns()
            plan = wasm_plan(src, rules)
            times.append((time.perf_counter_ns() - t0) / 1e6)
        assert plan is not None
        cpu_result = cpu_analyze(src, rules)
        cpu_errors = [d for d in cpu_result["diagnostics"] if d["severity"] == "error"]
        expected = wasm_wgsl.reference_module_from_ir(cpu_result["ir"]) if not cpu_errors else None
        module = plan["module"]
        records.append(
            {
                "label": label,
                "note": note,
                "source_bytes": len(src.encode("utf-8")),
                "tokens": plan["functions"][0]["region"][1] if len(plan["functions"]) == 1 else None,
                "functions": len(plan["functions"]),
                "expr_bytes": plan["total_bytes"],
                "module_size": plan["module_size"],
                "module_sha256": plan["module_sha256"],
                "module_matches_cpu_reference": module == expected,
                "lowering_dispatches": plan["dispatches"],
                "frame_dispatches": plan["frame_dispatches"],
                "total_dispatches": plan["total_dispatches"],
                "median_ms": round(statistics.median(times), 3),
                "runs_ms": [round(t, 3) for t in times],
                "status": plan["status"],
            }
        )
        assert plan["status"] == "ok" and module == expected, label

    diagnostics = []
    for src in DIAGNOSTIC_CASES:
        gpu_result = cpu_result = None
        # GPU analyze is embedded in wasm_plan's diagnostics for rejected
        # documents; use the public analyze API for the full GPU diagnostic.
        from . import analyze

        gpu_result = analyze(src, rules)
        cpu_result = cpu_analyze(src, rules)
        plan = wasm_plan(src, rules)
        diagnostics.append(
            {
                "source": src,
                "gpu": _errors(gpu_result),
                "cpu": _errors(cpu_result),
                "gpu_plan_status": plan["status"],
                "gpu_module_framed": plan["module_framed"],
                "gpu_module_size": plan["module_size"],
            }
        )

    payload = {
        "draft": "Draft 10 / E: GPU",
        "environment": {
            "platform": platform.platform(),
            "machine": platform.machine(),
            "python": platform.python_version(),
            "adapter": adapter_summary(),
        },
        "framing": records,
        "diagnostics": diagnostics,
    }
    RESULTS.mkdir(parents=True, exist_ok=True)
    json_path = RESULTS / "draft10-e-gpu-framing.json"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    adapter = payload["environment"]["adapter"]
    lines = [
        "# Draft 10 E: GPU-written Wasm module framing — measurements",
        "",
        f"- Environment: {platform.platform()} / {platform.machine()}, Python {platform.python_version()}",
        f"- Adapter: {adapter.get('device')} / backend {adapter.get('backend_type')} / {adapter.get('adapter_type')}",
        "- Command: `.venv/bin/python -m gpu.compiler.framing_measure`",
        "- Rule table: `seed.api.load_rules()`",
        "- Timing: wall-clock median of the complete real-GPU `wasm_plan` call (warm; 7 runs). Not a speed-up claim.",
        "",
        "## Framing boundary cases",
        "",
        "| case | note | functions | expr bytes | module bytes | frame disp. | total disp. | median ms | module == CPU reference | sha256 (first 16) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---|---|",
    ]
    for r in records:
        lines.append(
            f"| {r['label']} | {r['note']} | {r['functions']} | {r['expr_bytes']} | {r['module_size']} | "
            f"{r['frame_dispatches']} | {r['total_dispatches']} | {r['median_ms']} | "
            f"{'PASS' if r['module_matches_cpu_reference'] else 'FAIL'} | `{r['module_sha256'][:16]}` |"
        )
    lines += [
        "",
        "All modules above were produced with `status=ok`, `bytes_emitted=true`, `module_framed=true`; every byte was written by the GPU `wasm_frame_*` kernels and read back by the host.",
        "",
        "## CPU/GPU diagnostic comparison (observed)",
        "",
        "| source | GPU | CPU | GPU plan |",
        "|---|---|---|---|",
    ]
    for d in diagnostics:
        def fmt(items: list[dict]) -> str:
            if not items:
                return "—"
            return ", ".join(f"{x['code']} [{x['start']},{x['end']}) {x['severity'][0]}" for x in items)

        src = d["source"].replace("|", "\\|")
        lines.append(f"| `{src}` | {fmt(d['gpu'])} | {fmt(d['cpu'])} | {d['gpu_plan_status']} |")
    lines += [
        "",
        "`e` = error, `w` = warning. GPU positions are UTF-8 byte offsets; CPU positions are code-point offsets.",
        "",
        "## Valid input range",
        "",
        "- GPU: ASCII subset without comments; u32 one-argument functions, decimal u32 literals, `+`/`*`, parentheses, variables, bool literal type errors. Comments are rejected as `E0001`; `W0001` is not emitted; non-ASCII diagnostic ranges are byte-based. Diagnostics suppress lowering/framing (`status=rejected`, no module).",
        "- CPU reference (`frontend.analyze` + `wasm_wgsl`): same core subset, but comments are trivia and `W0001` is emitted as a warning; error diagnostics use code-point offsets and recover multiple errors inside one function. The CPU reference is used only for comparison and GPU-free reproduction, not as a source of bytes for the GPU path.",
        "",
        "See `gpu/compiler/tests/test_wasm_framing.py` (F01–F08) for the assertions behind these records.",
        "",
    ]
    md_path = RESULTS / "draft10-e-gpu-framing.md"
    md_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote {json_path}")
    print(f"wrote {md_path}")
    return 0


if __name__ == "__main__":  # pragma: no cover - manual runner
    raise SystemExit(main())
