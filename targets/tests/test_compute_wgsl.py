"""Unit and differential tests for fool-lang compute WGSL and xorshift32 Wasm artifact."""

from __future__ import annotations

import json
import random
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

from targets.compute_wgsl import (  # noqa: E402
    ComputeIrError,
    classify_adapter_kind,
    emit_compute_wgsl,
    parse_and_typecheck,
)
from tools.export_compute_artifact import (  # noqa: E402
    DEFAULT_SOURCE,
    DISPATCH_TABLE,
    KNOWN_EDGE_PAIRS,
    _run_wasm_cases,
    build_artifact,
    oracle_step_mix_alt,
    oracle_step_xorshift32,
    oracle_step_xorshift32_heavy,
)


class ComputeWgslAndWasmTests(unittest.TestCase):
    def test_wgsl_emission_is_deterministic_and_tint_safe(self) -> None:
        source = DEFAULT_SOURCE.read_text(encoding="utf-8")
        wgsl1 = emit_compute_wgsl(source, dispatch_table=DISPATCH_TABLE)
        wgsl2 = emit_compute_wgsl(source, dispatch_table=DISPATCH_TABLE)
        self.assertEqual(wgsl1, wgsl2)
        self.assertIn("@compute @workgroup_size(64)", wgsl1)
        self.assertIn("fn fool_xor32(", wgsl1)
        self.assertIn("fn fool_step_xorshift32(", wgsl1)
        self.assertIn("fn fool_step_xorshift32_heavy(", wgsl1)
        self.assertIn("fn fool_step_mix_alt(", wgsl1)
        # Dawn/Tint forbids leading '__' identifiers.
        self.assertNotIn("__", wgsl1)

    def test_typechecker_rejects_invalid_programs(self) -> None:
        bad_cases = [
            "fn f(x: u32) -> u32 { x = 1 return x }",  # read-only param assignment
            "fn f(x: u32) -> u32 { return f(x) }",  # direct recursion
            "fn f(x: u32) -> u32 { return true }",  # return type mismatch
            "fn f(x: u32) -> u32 { let y: u32 = x + true return y }",  # operand type mismatch
            "fn f(x: u32) -> u32 { if x == 0 { return 1 } }",  # missing return path
        ]
        for src in bad_cases:
            with self.subTest(src=src):
                with self.assertRaises(ComputeIrError):
                    parse_and_typecheck(src)

    def test_adapter_classification(self) -> None:
        self.assertEqual(
            classify_adapter_kind({"adapter_type": "CPU", "device": "SwiftShader Device"}),
            "software",
        )
        self.assertEqual(
            classify_adapter_kind({"adapter_type": "DiscreteGPU", "device": "NVIDIA RTX 4090"}),
            "hardware",
        )
        self.assertEqual(classify_adapter_kind({}), "unknown")

    def test_stage2_compiled_wasm_matches_independent_oracle_and_mutants_differ(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fool-compute-test-") as td:
            out_dir = Path(td)
            manifest = build_artifact(DEFAULT_SOURCE, out_dir, verify=True)
            self.assertEqual(manifest["schema"], "fool-compute-artifact/1")
            self.assertGreater(manifest["wasm_bytes"], 0)
            self.assertEqual(len(manifest["wasm_sha256"]), 64)

            wasm_path = out_dir / manifest["wasm_file"]
            rng = random.Random(20261226)
            pairs = list(KNOWN_EDGE_PAIRS) + [
                (rng.randrange(1 << 32), rng.randrange(1 << 32)) for _ in range(128)
            ]

            cases = [{"fn": "step_xorshift32", "args": [s, i]} for s, i in pairs]
            got = _run_wasm_cases(wasm_path, cases)
            expected = [oracle_step_xorshift32(s, i) for s, i in pairs]
            self.assertEqual(got, expected)

            # Heavy iters == 1 must equal single step; iters == 32 must match oracle.
            heavy1 = _run_wasm_cases(
                wasm_path, [{"fn": "step_xorshift32_heavy", "args": [s, i, 1]} for s, i in pairs[:16]]
            )
            self.assertEqual(heavy1, expected[:16])
            heavy32 = _run_wasm_cases(
                wasm_path, [{"fn": "step_xorshift32_heavy", "args": [s, i, 32]} for s, i in pairs[:16]]
            )
            self.assertEqual(
                heavy32, [oracle_step_xorshift32_heavy(s, i, 32) for s, i in pairs[:16]]
            )

            # Alternate function must match its own oracle and differ from xorshift32.
            alt = _run_wasm_cases(
                wasm_path, [{"fn": "step_mix_alt", "args": [s, i]} for s, i in pairs[:16]]
            )
            self.assertEqual(alt, [oracle_step_mix_alt(s, i) for s, i in pairs[:16]])
            self.assertNotEqual(alt, expected[:16])

            # Mutants must differ from primary xorshift32 on non-zero inputs.
            m1 = _run_wasm_cases(
                wasm_path, [{"fn": "step_xorshift32_mutant_shl12", "args": [0x12345678, 0x9ABCDEF0]}]
            )[0]
            m2 = _run_wasm_cases(
                wasm_path, [{"fn": "step_xorshift32_mutant_shr16", "args": [0x12345678, 0x9ABCDEF0]}]
            )[0]
            ref = oracle_step_xorshift32(0x12345678, 0x9ABCDEF0)
            self.assertNotEqual(m1, ref)
            self.assertNotEqual(m2, ref)
            self.assertNotEqual(m1, m2)


if __name__ == "__main__":
    unittest.main()
