"""Draft 13 M4 probe: CPU baseline vs GPU program_ir on minimal sources.

For each case the unmodified source text is compiled with
  * the fresh CPU baseline Stage2 Wasm (``FOOL_D12_BASELINE``/stage2/stage2.wasm),
    through ``bootstrap.abi.compile`` (ABI v2, Node launcher), and
  * the GPU frontend ``gpu.compiler.program_ir`` with the v1 rule tables.
The report records status, diagnostics with source coordinates, and for
accepted CPU programs the export signature (params/results) read with a
minimal independent reader.

Usage (from the repository root):
    PATH="$PWD/.venv/bin:$PATH" PYTHONPATH=. .venv/bin/python gpu/compiler/results/draft13-m4-probe.py \
        --baseline /tmp/fool-d12-baseline --json gpu/compiler/results/draft13-m4-probe-cases.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CASES: dict[str, str] = {
    "bool_return": "fn f(x: u32) -> bool { return true }",
    "bool_param": "fn f(b: bool) -> u32 { return 1 }",
    "array_param": "fn f(s: [u32], i: u32) -> u32 { return s[i] }",
    "array_param_inert": "fn f(s: [u32], i: u32) -> u32 { return i }",
    "len_call": "fn f(s: [u32]) -> u32 { return len(s) }",
    "bool_and_compare": "fn f(x: u32) -> bool { if x == 0 { return true } return x <= 5 }",
    "bit_and": "fn f(x: u32) -> u32 { return x & 1 }",
    "shl": "fn f(x: u32) -> u32 { return x << 2 }",
    "unary_minus": "fn f(x: u32) -> u32 { return -x }",
    "two_calls_expr": "fn a(x: u32) -> u32 { return x }\nfn b(x: u32) -> u32 { return x }\nfn f(x: u32) -> u32 { return a(x) + b(x) }",
    "call_in_operand": "fn a(x: u32) -> u32 { return x }\nfn f(x: u32) -> u32 { return 1 + a(x) }",
    "if_no_else_return": "fn f(x: u32) -> u32 { if x == 0 { return 1 } return 2 }",
    "dangling_else": "fn f(x: u32) -> u32 { if x == 0 { return 1 } else { return 2 } return 3 }",
    "else_if": "fn f(x: u32) -> u32 { if x == 0 { return 1 } else if x == 1 { return 2 } else { return 3 } }",
    "for_else": "fn f(x: u32) -> u32 { for i in 0..x { if i == 1 { let t: u32 = 1 } else { let t: u32 = 2 } } return x }",
    # Draft 13 working-snapshot boundary cases (first unsupported construct).
    "array_pass_only": "fn g(s: [u32]) -> u32 { return 1 }\nfn f(s: [u32]) -> u32 { return g(s) }",
    "len_in_call": "fn f(s: [u32]) -> u32 { return len(s) }\nfn g(s: [u32]) -> u32 { return f(s) + 1 }",
    "array_pass_add": "fn g(s: [u32]) -> u32 { return len(s) }\nfn f(s: [u32]) -> u32 { return g(s) + 1 }",
    "index_add_param": "fn f(s: [u32], i: u32) -> u32 { return s[i + 1] }",
    "index_local": "fn f(s: [u32], i: u32) -> u32 { let j: u32 = i + 1 return s[j] }",
    "len_for": "fn f(s: [u32]) -> u32 { for i in 0..len(s) { if s[i] == 47 { return i } } return len(s) }",
    "bool_eq": "fn f(b: bool) -> bool { return b == true }",
    "for_let_assign": "fn f(x: u32) -> u32 { let n: u32 = 0 for i in 0..x { let t: u32 = i n = n + t } return n }",
    "nested_call": "fn f(x: u32) -> u32 { return x }\nfn g(x: u32) -> u32 { return f(f(x)) }",
    "nested_call_arg": "fn a(x: u32) -> u32 { return x }\nfn b(x: u32, y: u32) -> u32 { return x + y }\nfn f(x: u32) -> u32 { return b(a(x), 1) }",
    "call_after_add": "fn a(x: u32) -> u32 { return x }\nfn f(x: u32) -> u32 { return 1 + a(x) }",
    "index_call": "fn a(x: u32) -> u32 { return x }\nfn f(s: [u32], i: u32) -> u32 { return s[i + a(i)] }",
    "self_arr_same": "fn f(s: [u32]) -> u32 { return f(s) }",
}


def line_col(raw: bytes, pos: int) -> tuple[int, int]:
    pos = max(0, min(pos, len(raw)))
    line = raw[:pos].count(b"\n") + 1
    start = raw.rfind(b"\n", 0, pos) + 1
    return line, pos - start + 1


def _uleb(data: bytes, pos: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


VALTYPE = {0x7F: "i32", 0x7E: "i64", 0x7D: "f32", 0x7C: "f64"}


def module_signatures(data: bytes) -> dict:
    """Minimal reader: type/function/export sections -> export name -> signature."""
    assert data[:8] == b"\x00asm\x01\x00\x00\x00"
    pos, types, func_types, exports = 8, [], [], {}
    while pos < len(data):
        sid = data[pos]
        size, pos = _uleb(data, pos + 1)
        payload = data[pos:pos + size]
        pos += size
        if sid == 1:
            count, p = _uleb(payload, 0)
            for _ in range(count):
                assert payload[p] == 0x60
                p += 1
                np, p = _uleb(payload, p)
                params = [VALTYPE.get(payload[p + k], hex(payload[p + k])) for k in range(np)]
                p += np
                nr, p = _uleb(payload, p)
                results = [VALTYPE.get(payload[p + k], hex(payload[p + k])) for k in range(nr)]
                p += nr
                types.append({"params": params, "results": results})
        elif sid == 3:
            count, p = _uleb(payload, 0)
            for _ in range(count):
                idx, p = _uleb(payload, p)
                func_types.append(idx)
        elif sid == 7:
            count, p = _uleb(payload, 0)
            for _ in range(count):
                n, p = _uleb(payload, p)
                name = payload[p:p + n].decode("utf-8")
                p += n
                kind = payload[p]
                p += 1
                idx, p = _uleb(payload, p)
                if kind == 0:
                    exports[name] = {"type_index": func_types[idx], **types[func_types[idx]]}
    return exports


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--baseline", default=os.environ.get("FOOL_D12_BASELINE", "/tmp/fool-d12-baseline"))
    ap.add_argument("--rules", default=str(ROOT / "language" / "v1.fool"))
    ap.add_argument("--json", default=None)
    ap.add_argument("--skip-gpu", action="store_true")
    args = ap.parse_args(argv)
    from bootstrap import abi
    from seed.api import load_rules

    stage2 = Path(args.baseline) / "stage2" / "stage2.wasm"
    cpu_wasm = stage2.read_bytes()
    rules = load_rules(args.rules)
    gpu_ir = None
    gpu_info = None
    if not args.skip_gpu:
        from gpu.compiler.program_ir import program_ir
        gpu_ir = program_ir
    report = {"baseline": str(stage2), "rules": args.rules, "cases": {}}
    for name, src in CASES.items():
        raw = src.encode("utf-8")
        cpu = abi.compile(cpu_wasm, src)
        entry = {
            "source": src,
            "cpu": {k: cpu.get(k) for k in ("status", "ok", "error", "error_name", "position", "bytes")},
        }
        if cpu.get("ok"):
            entry["cpu"]["signatures"] = module_signatures(cpu["binary"])
        if gpu_ir is not None:
            t0 = time.perf_counter()
            g = gpu_ir(src, rules)
            diags = []
            for d in g.get("diagnostics", []):
                line, col = line_col(raw, d["start"])
                diags.append({"code": d["code"], "start": d["start"], "end": d["end"], "line": line, "col": col,
                              "text": raw[d["start"]:d["end"]].decode("utf-8", "replace")})
            entry["gpu"] = {
                "status": g.get("status"),
                "functions": len(g.get("functions", [])),
                "seconds": round(time.perf_counter() - t0, 3),
                "diagnostics": diags,
            }
            if gpu_ir is not None and gpu_info is None:
                gpu_info = g.get("adapter")
                report["gpu_source_sha256"] = hashlib.sha256(Path(__file__).resolve().parents[1].joinpath("program_ir.py").read_bytes()).hexdigest()
        report["cases"][name] = entry
        c, gp = entry["cpu"], entry.get("gpu", {})
        print(f"{name:20s} CPU {c['status']} {c['error_name'] or 'ok'} pos={c['position']} | GPU {gp.get('status')} "
              + ", ".join(f"{d['code']}@{d['start']} {d['text']!r}" for d in gp.get("diagnostics", [])))
    report["gpu_adapter"] = gpu_info
    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
