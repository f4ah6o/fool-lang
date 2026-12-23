"""Draft 13 M4 probe: run the GPU program_ir frontend on a source made of
unmodified files joined by a single LF, and print diagnostics in source
coordinates (UTF-8 byte offset, 1-based line, function name).

Usage (from the repository root, with the venv python and PYTHONPATH=.):
    .venv/bin/python gpu/compiler/results/draft13-m4-try.py language/v1.fool bootstrap/lexer.fool bootstrap/parser.fool
    .venv/bin/python gpu/compiler/results/draft13-m4-try.py --json out.json --source-string 'fn f() -> u32 { return 1 }'
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from seed.api import load_rules  # noqa: E402
from gpu.compiler.program_ir import program_ir  # noqa: E402


def line_col(raw: bytes, pos: int) -> tuple[int, int]:
    pos = max(0, min(pos, len(raw)))
    line = raw[:pos].count(b"\n") + 1
    start = raw.rfind(b"\n", 0, pos) + 1
    return line, pos - start + 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="*")
    ap.add_argument("--rules", default=str(ROOT / "language" / "v1.fool"))
    ap.add_argument("--source-string", default=None)
    ap.add_argument("--json", default=None)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)
    if args.source_string is not None:
        src = args.source_string
    else:
        src = "\n".join(Path(p).read_bytes().decode("utf-8") for p in args.files)
    raw = src.encode("utf-8")
    rules = load_rules(args.rules)
    t0 = time.perf_counter()
    res = program_ir(src, rules)
    secs = time.perf_counter() - t0
    out = {
        "files": args.files,
        "bytes": len(raw),
        "seconds": round(secs, 3),
        "status": res.get("status"),
        "function_count": len(res.get("functions", [])),
        "adapter": res.get("adapter"),
        "dispatches": res.get("dispatches"),
        "diagnostics": [],
        "functions": [
            {"name": f["name"], "param_count": f["param_count"], "param_names": f["param_names"],
             "local_count": f["local_count"], "instruction_count": f["instruction_count"],
             "name_range": f["name_range"]}
            for f in res.get("functions", [])
        ],
    }
    for d in res.get("diagnostics", []):
        s, e = d["start"], d["end"]
        line, col = line_col(raw, s)
        out["diagnostics"].append({**d, "line": line, "col": col,
                                   "context": raw[max(0, s - 40):min(len(raw), e + 30)].decode("utf-8", "replace")})
    if not args.quiet:
        print(f"status={out['status']} functions={out['function_count']} bytes={len(raw)} seconds={secs:.1f} dispatches={out['dispatches']}")
        for d in out["diagnostics"]:
            print(f"{d['code']} start={d['start']} end={d['end']} line={d['line']} col={d['col']} {d['context']!r}")
        for f in out["functions"]:
            print(f"  fn {f['name']}({', '.join(f['param_names'])}) locals={f['local_count']} instrs={f['instruction_count']}")
    if args.json:
        Path(args.json).write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
