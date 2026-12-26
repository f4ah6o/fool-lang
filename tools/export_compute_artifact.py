"""Compile fool-lang compute kernels with the real self-hosted fool compiler,
emit typed-IR compute WGSL, verify against an independent Python oracle, and
write a provenance manifest.

Usage:
    python3 tools/export_compute_artifact.py --out /tmp/fool-compute --verify
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bootstrap  # noqa: E402
from bootstrap import abi  # noqa: E402
from targets.compute_wgsl import emit_compute_wgsl  # noqa: E402

DEFAULT_SOURCE = ROOT / "examples" / "kernel_batch" / "xorshift32.fool"

DISPATCH_TABLE = [
    (1, "step_xorshift32", 2),
    (2, "step_xorshift32_heavy", 3),
    (3, "step_mix_alt", 2),
    (4, "step_xorshift32_mutant_shl12", 2),
    (5, "step_xorshift32_mutant_shr16", 2),
]

KNOWN_EDGE_PAIRS: list[tuple[int, int]] = [
    (0, 0),
    (0, 1),
    (1, 0),
    (0xFFFFFFFF, 0),
    (0, 0xFFFFFFFF),
    (0xFFFFFFFF, 0xFFFFFFFF),
    (0x80000000, 0),
    (0x80000000, 0x7FFFFFFF),
    (0x7FFFFFFF, 0x80000000),
    (0x12345678, 0x9ABCDEF0),
    (0xDEADBEEF, 0xCAFEBABE),
]


def oracle_step_xorshift32(state: int, inp: int) -> int:
    x = (state ^ inp) & 0xFFFFFFFF
    x = (x ^ ((x << 13) & 0xFFFFFFFF)) & 0xFFFFFFFF
    x = (x ^ (x >> 17)) & 0xFFFFFFFF
    x = (x ^ ((x << 5) & 0xFFFFFFFF)) & 0xFFFFFFFF
    return x


def oracle_step_xorshift32_heavy(state: int, inp: int, iters: int) -> int:
    x = oracle_step_xorshift32(state, inp)
    for i in range(1, iters):
        x = oracle_step_xorshift32(x, i)
    return x


def oracle_step_mix_alt(state: int, inp: int) -> int:
    x = (state * 1664525 + inp + 1013904223) & 0xFFFFFFFF
    x = (x ^ (x >> 16)) & 0xFFFFFFFF
    return (x * 2246822519) & 0xFFFFFFFF


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git_head() -> str:
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout.strip() if proc.returncode == 0 else "unknown"


def _run_wasm_cases(wasm_path: Path, cases: list[dict]) -> list[int]:
    script = """
const fs = require('node:fs');
const wasmPath = process.argv[1];
const cases = JSON.parse(fs.readFileSync(0, 'utf8'));
const bytes = fs.readFileSync(wasmPath);
if (!WebAssembly.validate(bytes)) {
  throw new Error('WebAssembly.validate rejected module');
}
const inst = new WebAssembly.Instance(new WebAssembly.Module(bytes), {});
const out = cases.map((c) => {
  const fn = inst.exports[c.fn];
  if (typeof fn !== 'function') throw new Error('missing export: ' + c.fn);
  return fn(...c.args) >>> 0;
});
process.stdout.write(JSON.stringify(out));
"""
    proc = subprocess.run(
        ["node", "-e", script, str(wasm_path)],
        input=json.dumps(cases),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"node wasm verification failed: {proc.stderr.strip()}")
    return [int(v) for v in json.loads(proc.stdout)]


def build_artifact(source_path: Path, out_dir: Path, verify: bool = True) -> dict:
    source_bytes = source_path.read_bytes()
    source_text = source_bytes.decode("utf-8")

    # Compile using the real self-hosted fool compiler via ABI v2 (Stage1 -> Stage2).
    stage1_wasm = bootstrap.compiler()
    stage2_res = abi.compile(stage1_wasm, bootstrap.compiler_source())
    if stage2_res.get("status") != abi.STATUS_SUCCESS:
        raise RuntimeError(f"failed to build Stage2 fool compiler: {stage2_res}")
    stage2_wasm = stage2_res["binary"]

    compiled = abi.compile(stage2_wasm, source_bytes)
    if compiled.get("status") != abi.STATUS_SUCCESS:
        raise RuntimeError(f"fool Stage2 compiler rejected {source_path}: {compiled}")
    wasm_bytes = compiled["binary"]

    # Validate Wasm 1.0 module with independent WABT wasm-validate if present.
    subprocess.run(["wasm-validate", "-"], input=wasm_bytes, check=True)

    wgsl_text = emit_compute_wgsl(source_text, dispatch_table=DISPATCH_TABLE)
    wgsl_bytes = wgsl_text.encode("utf-8")

    out_dir.mkdir(parents=True, exist_ok=True)
    wasm_path = out_dir / "xorshift32.wasm"
    wgsl_path = out_dir / "xorshift32.wgsl"
    src_copy = out_dir / "xorshift32.fool"
    wasm_path.write_bytes(wasm_bytes)
    wgsl_path.write_bytes(wgsl_bytes)
    src_copy.write_bytes(source_bytes)

    vectors: list[dict] = []
    if verify:
        cases: list[dict] = []
        expected: list[int] = []
        for s, inp in KNOWN_EDGE_PAIRS:
            cases.append({"fn": "step_xorshift32", "args": [s, inp]})
            exp = oracle_step_xorshift32(s, inp)
            expected.append(exp)
            vectors.append({"fn": "step_xorshift32", "state": s, "input": inp, "expected": exp})
        for s, inp in KNOWN_EDGE_PAIRS[:4]:
            cases.append({"fn": "step_xorshift32_heavy", "args": [s, inp, 16]})
            exp_h = oracle_step_xorshift32_heavy(s, inp, 16)
            expected.append(exp_h)
            vectors.append({"fn": "step_xorshift32_heavy", "state": s, "input": inp, "iters": 16, "expected": exp_h})
        for s, inp in KNOWN_EDGE_PAIRS[:4]:
            cases.append({"fn": "step_mix_alt", "args": [s, inp]})
            exp_a = oracle_step_mix_alt(s, inp)
            expected.append(exp_a)
            vectors.append({"fn": "step_mix_alt", "state": s, "input": inp, "expected": exp_a})
        got = _run_wasm_cases(wasm_path, cases)
        for idx, (g, e) in enumerate(zip(got, expected)):
            if g != e:
                raise AssertionError(f"mismatch at case {idx} ({cases[idx]}): got {g:#x}, expected {e:#x}")

    manifest = {
        "schema": "fool-compute-artifact/1",
        "fool_repo_sha": _git_head(),
        "source_path": str(source_path.relative_to(ROOT)) if source_path.is_relative_to(ROOT) else str(source_path),
        "source_sha256": _sha256(source_bytes),
        "compiler_stage": "stage2_abi_v2",
        "compiler_stage2_sha256": _sha256(stage2_wasm),
        "build_options": {"abi": "v2", "wgsl_workgroup_size": 64},
        "wasm_file": wasm_path.name,
        "wasm_bytes": len(wasm_bytes),
        "wasm_sha256": _sha256(wasm_bytes),
        "wgsl_file": wgsl_path.name,
        "wgsl_bytes": len(wgsl_bytes),
        "wgsl_sha256": _sha256(wgsl_bytes),
        "dispatch_table": [
            {"fn_id": fid, "export": name, "arity": arity}
            for fid, name, arity in DISPATCH_TABLE
        ],
        "verified_vectors": len(vectors),
        "known_vectors": vectors,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--verify", action="store_true")
    args = ap.parse_args()
    manifest = build_artifact(args.source, args.out, verify=args.verify)
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
