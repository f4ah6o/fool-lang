"""Draft 13 M4: compile unmodified v1 + LF + lexer + LF + parser with the GPU
pipeline (``gpu.compiler.program_compile``), validate the single Wasm module,
list its exports/signatures and optionally compare against the CPU Stage2
baseline module.

Usage (repository root, real GPU):

    export PATH="$PWD/.cache/lean/bin:$PWD/.venv/bin:$PATH"
    PYTHONPATH="$PWD" .venv/bin/python gpu/compiler/results/draft13-m4-module.py \
        --baseline /tmp/fool-d12-baseline \
        --json gpu/compiler/results/draft13-m4-module.json \
        --wasm gpu/compiler/results/draft13-m4-gpu-parser.wasm
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FILES = ["language/v1.fool", "bootstrap/lexer.fool", "bootstrap/parser.fool"]


def uleb(data: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


VALTYPE = {0x7F: "i32", 0x7E: "i64", 0x7D: "f32", 0x7C: "f64"}


def module_info(data: bytes) -> dict:
    """Minimal independent reader: sections, exports, export signatures."""
    if data[:8] != b"\x00asm\x01\x00\x00\x00":
        raise SystemExit("bad Wasm header")
    pos, types, func_types, exports, sections = 8, [], [], [], []
    while pos < len(data):
        sid = data[pos]
        size, pos = uleb(data, pos + 1)
        payload = data[pos:pos + size]
        pos += size
        sections.append({"id": sid, "size": size})
        if sid == 1:
            count, p = uleb(payload, 0)
            for _ in range(count):
                if payload[p] != 0x60:
                    raise SystemExit("unexpected type form")
                p += 1
                np, p = uleb(payload, p)
                params = [VALTYPE.get(payload[p + k], hex(payload[p + k])) for k in range(np)]
                p += np
                nr, p = uleb(payload, p)
                results = [VALTYPE.get(payload[p + k], hex(payload[p + k])) for k in range(nr)]
                p += nr
                types.append({"params": params, "results": results})
        elif sid == 3:
            count, p = uleb(payload, 0)
            for _ in range(count):
                idx, p = uleb(payload, p)
                func_types.append(idx)
        elif sid == 7:
            count, p = uleb(payload, 0)
            for _ in range(count):
                n, p = uleb(payload, p)
                name = payload[p:p + n].decode("utf-8")
                p += n
                kind = payload[p]
                p += 1
                idx, p = uleb(payload, p)
                entry = {"name": name, "kind": ["func", "table", "memory", "global"][kind], "index": idx}
                if kind == 0:
                    entry["signature"] = types[func_types[idx]]
                exports.append(entry)
    funcs = [e for e in exports if e["kind"] == "func"]
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "sections": sections, "function_exports": funcs,
            "memory_exports": [e["name"] for e in exports if e["kind"] == "memory"]}


def validate(path: Path) -> dict:
    proc = subprocess.run(["wasm-validate", str(path)], capture_output=True, text=True, check=False)
    return {"tool": "wasm-validate", "status": "ok" if proc.returncode == 0 else "failed",
            "exit_code": proc.returncode, "stderr": proc.stderr.strip()[:400]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--baseline", default="/tmp/fool-d12-baseline")
    ap.add_argument("--rules", default=str(ROOT / "language" / "v1.fool"))
    ap.add_argument("--json", default=None)
    ap.add_argument("--wasm", default=None)
    ap.add_argument("--skip-gpu", action="store_true")
    args = ap.parse_args(argv)
    from seed.api import load_rules
    from bootstrap import abi

    rules = load_rules(args.rules)
    src = "\n".join((ROOT / f).read_text(encoding="utf-8") for f in FILES)
    raw = src.encode("utf-8")
    report: dict = {"files": FILES, "input_bytes": len(raw), "input_sha256": hashlib.sha256(raw).hexdigest()}
    cpu = abi.compile((Path(args.baseline) / "stage2" / "stage2.wasm").read_bytes(), src)
    report["cpu_stage2"] = {k: cpu.get(k) for k in ("status", "ok", "error", "error_name", "position", "bytes")}
    if cpu.get("ok"):
        ci = module_info(cpu["binary"])
        report["cpu_stage2"].update({"sha256": ci["sha256"], "function_exports": len(ci["function_exports"]),
                                     "sections": ci["sections"]})
    if not args.skip_gpu:
        from gpu.compiler import program_compile

        t0 = time.perf_counter()
        res = program_compile(raw, rules)
        secs = time.perf_counter() - t0
        mod = res.get("module")
        if res.get("status") != "ok" or not isinstance(mod, (bytes, bytearray)):
            report["gpu"] = {"status": res.get("status"), "error": str(res.get("error") or res.get("diagnostics"))[:800]}
        else:
            mod = bytes(mod)
            wasm_path = Path(args.wasm) if args.wasm else Path("/tmp/m4-gpu-parser.wasm")
            wasm_path.write_bytes(mod)
            info = module_info(mod)
            report["gpu"] = {
                "status": "ok",
                "seconds": round(secs, 3),
                "timings_ms": res.get("timings_ms"),
                "module_bytes": len(mod),
                "module_sha256": info["sha256"],
                "reported_module_sha256": res.get("module_sha256"),
                "n_funcs": res.get("n_funcs"),
                "n_instrs": res.get("n_instrs"),
                "dispatches": res.get("dispatches"),
                "adapter": res.get("adapter"),
                "validate": validate(wasm_path),
                "function_exports": info["function_exports"],
                "memory_exports": info["memory_exports"],
                "sections": info["sections"],
                "wasm_saved_to": str(wasm_path),
            }
            if cpu.get("ok"):
                cfuncs = module_info(cpu["binary"])["function_exports"]
                gnames = [e["name"] for e in info["function_exports"]]
                cnames = [e["name"] for e in cfuncs]
                report["export_order_equal"] = gnames == cnames
                sigdiff = [{"name": g["name"], "gpu": g["signature"], "cpu": c["signature"]}
                           for g, c in zip(info["function_exports"], cfuncs) if g["signature"] != c["signature"]]
                report["signature_mismatches"] = sigdiff
    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k not in ("gpu", "cpu_stage2")}, ensure_ascii=False))
    if "gpu" in report:
        g = report["gpu"]
        print("gpu:", {k: g.get(k) for k in ("status", "seconds", "module_bytes", "module_sha256", "n_funcs", "n_instrs", "validate", "wasm_saved_to")})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
