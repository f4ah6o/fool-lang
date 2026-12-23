"""Draft 13 M4: smoke-test the GPU-compiled 67-function parser module.

Loads the GPU-generated Wasm module (default: the 12,660-byte module saved by
``draft13-m4-module.py``), and compares pure-u32 exports against the CPU
Stage2 baseline module compiled from the same raw concatenation, executing
both in Node/V8 via ``qa/draft13_runner.mjs``.

The expected values are computed in Python from the source semantics of the
selected pure exports (hand-written from ``bootstrap/parser.fool``), never
from the GPU module.  Only pure-u32 exports are called; no `[u32]` buffer is
allocated, so this is a compile/ABI smoke test, NOT parser end-to-end
execution on real parser inputs.

Usage (repository root):

    export PATH="$PWD/.cache/lean/bin:$PWD/.venv/bin:$PATH"
    PYTHONPATH="$PWD" .venv/bin/python gpu/compiler/results/draft13-m4-smoke.py \
        --gpu gpu/compiler/results/draft13-m4-gpu-parser.wasm \
        --baseline /tmp/fool-d12-baseline \
        --json gpu/compiler/results/draft13-m4-smoke.json
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
RUNNER = ROOT / "qa" / "draft13_runner.mjs"
NODE = os.environ.get("FOOL_NODE") or "node"
INPUTS = [0, 1, 2, 3, 4, 5, 9, 10, 11, 12, 13, 38, 60]  # 13 inputs


def U(x: int) -> int:
    return x & 0xFFFFFFFF


def cmp_meaning(c: int) -> int:
    return {9: 3, 10: 4, 60: 5, 11: 6, 62: 7, 12: 8}.get(c, 0)


def bit_meaning(c: int) -> int:
    return {19: 11, 20: 12, 38: 13}.get(c, 0)


def op_rows() -> int:
    return 2


def op_at(row: int, col: int) -> int:
    rows = [[43, 10, 0, 1], [42, 20, 0, 2]]
    if col == 0 and row == 0:
        return 43
    if col == 0 and row == 1:
        return 42
    if col == 1 and row == 0:
        return 10
    if col == 1 and row == 1:
        return 20
    if col == 2 and row in (0, 1):
        return 0
    if col == 3 and row == 0:
        return 1
    if col == 3 and row == 1:
        return 2
    return 4294967295


def op_index(c: int) -> int:
    for row in range(op_rows()):
        if op_at(row, 0) == c:
            return row + 3
    return 0


def is_operator(c: int) -> bool:
    return cmp_meaning(c) != 0 or bit_meaning(c) != 0 or op_index(c) != 0


def is_leaf_sym(c: int) -> bool:
    return c in (1, 2, 6, 13)


def prec_of(c: int) -> int:
    if cmp_meaning(c) != 0:
        return 5
    if bit_meaning(c) != 0:
        return 6 if c == 38 else 8
    op = op_index(c)
    if op == 0:
        return 0
    return op_at(U(op + 4294967293), 1)


def dir_of(c: int) -> int:
    if cmp_meaning(c) != 0 or bit_meaning(c) != 0:
        return 0
    op = op_index(c)
    if op == 0:
        return 0
    return op_at(U(op + 4294967293), 2)


def type_rows() -> int:
    return 2


def type_at(row: int, col: int) -> int:
    if col == 0 and row == 0:
        return 1
    if col == 0 and row == 1:
        return 2
    if col in (1, 2, 3) and row in (0, 1):
        return 1
    return 4294967295


def type_of(meaning: int, left: int, right: int) -> int:
    for row in range(type_rows()):
        if type_at(row, 0) == meaning and type_at(row, 1) == left and type_at(row, 2) == right:
            return type_at(row, 3)
    return 0


def op_side(m: int, left: int, right: int) -> int:
    if m in (3, 4):
        if left == right and left in (1, 2):
            return 0
        if left not in (1, 2):
            return 1
        if right not in (1, 2):
            return 2
        return 3
    if 4 < m < 9:
        if left != 1:
            return 1
        if right != 1:
            return 2
        return 0
    if 10 < m < 14:
        if left != 1:
            return 1
        if right != 1:
            return 2
        return 0
    if left != 1:
        return 1
    if right != 1:
        return 2
    if type_of(m, left, right) == 0:
        return 3
    return 0


def op_type(m: int, left: int, right: int) -> int:
    if op_side(m, left, right) != 0:
        return 0
    if m > 10:
        return 1
    if m > 2:
        return 2
    return type_of(m, left, right)


def param_at(k: int) -> int:
    return U(3 + U(k << 2))


def param_type(k: int) -> int:
    # param_type(t, k) reads token at param_at(k) + 2; a direct probe cannot
    # provide t, so the pure projection used here is param_at(k) + 2 with the
    # same token-type rule: token 4 (u32) -> 1, anything else -> 2.
    # Only param_at(k) itself is a pure-u32 function; param_type needs a
    # token array and is NOT smoke-tested here.
    raise NotImplementedError


def meaning(tag: int) -> int:
    if tag == 1:
        return 0
    if tag == 2:
        return 4294967295
    if tag > 66:
        return U(tag + 4294967232)
    return op_at(U(tag + 4294967293), 3)


def node_tag_r(i: int) -> int:
    # node_tag_r(t, lo, hi, i) needs t; the pure-u32 surface of node_tag is
    # not available.  Not smoke-tested here.
    raise NotImplementedError


def stmt_kind_at(c: int) -> int:
    # stmt_kind(t, i) = 1 for token 5 (return), 2 for token 14 (if), else 0;
    # stmt_kind needs t, so the pure projection tested is the token dispatch.
    if c == 5:
        return 1
    if c == 14:
        return 2
    return 0


def is_extended_tok(c: int) -> int:
    # is_extended(t) scans t; the pure projection is membership of the tokens
    # that make it return 1: 16, 18, 21, 91.
    return 1 if c in (16, 18, 21, 91) else 0


def first_leaf_r(j: int) -> int:
    # first_leaf_r(t, lo, hi) scans t; pure projection: the token is a leaf.
    return 1 if is_leaf_sym(j) else 0


# Pure-u32 exports whose value depends on scalar arguments only.
PURE = {
    "cmp_meaning": lambda a: cmp_meaning(a[0]),
    "bit_meaning": lambda a: bit_meaning(a[0]),
    "op_rows": lambda a: op_rows(),
    "op_at": lambda a: op_at(a[0], a[1]),
    "op_index": lambda a: op_index(a[0]),
    "is_operator": lambda a: 1 if is_operator(a[0]) else 0,
    "is_leaf_sym": lambda a: 1 if is_leaf_sym(a[0]) else 0,
    "prec_of": lambda a: prec_of(a[0]),
    "dir_of": lambda a: dir_of(a[0]),
    "type_rows": lambda a: type_rows(),
    "type_at": lambda a: type_at(a[0], a[1]),
    "type_of": lambda a: type_of(a[0], a[1], a[2]),
    "op_side": lambda a: op_side(a[0], a[1], a[2]),
    "op_type": lambda a: op_type(a[0], a[1], a[2]),
    "param_at": lambda a: param_at(a[0]),
    "meaning": lambda a: meaning(a[0]),
}


def run_node(wasm: bytes, calls: list[dict]) -> list[dict]:
    req = {"wasm": base64.b64encode(wasm).decode("ascii"), "calls": calls}
    proc = subprocess.run([NODE, str(RUNNER)], input=json.dumps(req), capture_output=True, text=True,
                          timeout=300, check=False)
    if proc.returncode != 0:
        raise SystemExit(f"node runner exit {proc.returncode}: {proc.stderr[:600]}")
    rep = json.loads(proc.stdout)
    if not rep.get("ok"):
        raise SystemExit(f"node runner error: {rep.get('error')}")
    return rep["results"]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--gpu", default=str(ROOT / "gpu" / "compiler" / "results" / "draft13-m4-gpu-parser.wasm"))
    ap.add_argument("--baseline", default=os.environ.get("FOOL_D12_BASELINE", "/tmp/fool-d12-baseline"))
    ap.add_argument("--json", default=None)
    args = ap.parse_args(argv)
    from bootstrap import abi

    gpu_wasm = Path(args.gpu).read_bytes()
    src = "\n".join((ROOT / f).read_text(encoding="utf-8") for f in ["language/v1.fool", "bootstrap/lexer.fool", "bootstrap/parser.fool"])
    cpu = abi.compile((Path(args.baseline) / "stage2" / "stage2.wasm").read_bytes(), src)
    if not cpu.get("ok"):
        raise SystemExit("CPU Stage2 baseline rejected the source")
    cpu_wasm = cpu["binary"]
    calls: list[dict] = []
    expected: list[int] = []
    labels: list[tuple[str, list[int]]] = []
    for name, fn in PURE.items():
        arity = {"op_rows": 0, "type_rows": 0, "op_at": 2, "type_at": 2, "type_of": 3, "op_side": 3,
                 "op_type": 3}.get(name, 1)
        if arity == 0:
            args_list = [[]]
        elif arity == 1:
            args_list = [[v] for v in INPUTS]
        elif arity == 2:
            args_list = [[v, col] for v in INPUTS for col in (0, 1, 2, 3, 4)]
        else:
            args_list = [[m, lt, rt] for m in range(0, 15) for lt in (0, 1, 2, 3) for rt in (0, 1, 2, 3)]
        for a in args_list:
            calls.append({"export": name, "args": a})
            expected.append(U(fn(a)))
            labels.append((name, a))
    gpu_rows = run_node(gpu_wasm, calls)
    cpu_rows = run_node(cpu_wasm, calls)
    mism = []
    traps = 0
    for i, (name, a) in enumerate(labels):
        g = gpu_rows[i]
        c = cpu_rows[i]
        if not g.get("ok"):
            traps += 1
            mism.append({"case": i, "export": name, "args": a, "gpu_error": g.get("error"), "expected": expected[i]})
            continue
        if not c.get("ok") or U(g["value"]) != expected[i] or U(c["value"]) != expected[i]:
            mism.append({"case": i, "export": name, "args": a, "gpu": g.get("value"), "cpu": c.get("value"), "expected": expected[i]})
    report = {
        "gpu_wasm": str(args.gpu), "gpu_bytes": len(gpu_wasm), "cpu_stage2_bytes": len(cpu_wasm),
        "cases": len(calls), "traps": traps, "mismatches": len(mism), "mismatch_rows": mism[:50],
        "exports_tested": {name: sum(1 for n, _ in labels if n == name) for name in PURE},
        "inputs": INPUTS,
    }
    if args.json:
        Path(args.json).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "mismatch_rows"}, ensure_ascii=False))
    return 0 if not mism and traps == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
