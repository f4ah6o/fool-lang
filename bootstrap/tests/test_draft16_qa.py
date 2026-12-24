#!/usr/bin/env python3
"""Unit and integration tests for Draft 16 QA, equivalence, differential, and GPU evidence."""
from __future__ import annotations

import argparse
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gpu.compiler.context import (
    ExecutionMode,
    classify_execution_mode,
    validate_evidence_dict,
)
from qa import differential, wasm_equivalence

HARNESS = ROOT / "qa" / "draft16_independent.py"
SELECTED_GROUPS: list[str] = [
    "model",
    "qa-negative",
    "mutation",
    "struct",
    "replay",
    "equivalence",
    "differential",
    "browser",
]


def _build_1fn_wasm(locals_decl: bytes, body: bytes) -> bytes:
    t_sec = bytes([1, 0x60, 2, 0x7F, 0x7F, 1, 0x7F])
    f_sec = bytes([1, 0])
    e_sec = bytes([1, 1, ord("f"), 0x00, 0])
    fn_body = locals_decl + body + bytes([0x0B])
    c_sec = bytes([1, len(fn_body)]) + fn_body

    def _sec(sid: int, payload: bytes) -> bytes:
        return bytes([sid, len(payload)]) + payload

    return b"\x00asm\x01\x00\x00\x00" + _sec(1, t_sec) + _sec(3, f_sec) + _sec(7, e_sec) + _sec(10, c_sec)


class Draft16UnitTests(unittest.TestCase):
    def test_wasm_equivalence_all_classifications(self) -> None:
        w_a = _build_1fn_wasm(bytes([1, 2, 0x7F]), bytes([0x20, 0, 0x21, 2, 0x20, 1, 0x21, 3, 0x20, 2, 0x20, 3, 0x6A]))
        w_b = _build_1fn_wasm(bytes([1, 2, 0x7F]), bytes([0x20, 0, 0x21, 3, 0x20, 1, 0x21, 2, 0x20, 3, 0x20, 2, 0x6A]))
        w_c = _build_1fn_wasm(bytes([1, 2, 0x7F]), bytes([0x20, 0, 0x21, 2, 0x20, 1, 0x21, 3, 0x20, 2, 0x20, 3, 0x6B]))
        # Unsupported opcode (0xFE atomic prefix)
        w_u = _build_1fn_wasm(bytes([0]), bytes([0xFE, 0x00]))

        self.assertEqual(wasm_equivalence.compare_wasm_modules(w_a, w_a)["counts"].get("IDENTICAL"), 1)
        self.assertEqual(wasm_equivalence.compare_wasm_modules(w_a, w_b)["counts"].get("LOCAL_RENAMING_EQUIVALENT"), 1)
        self.assertEqual(wasm_equivalence.compare_wasm_modules(w_a, w_c)["counts"].get("STRUCTURALLY_DIFFERENT"), 1)
        self.assertGreaterEqual(wasm_equivalence.compare_wasm_modules(w_a, w_u)["counts"].get("UNSUPPORTED", 0), 1)
        with self.assertRaises(wasm_equivalence.WasmDecodeError):
            wasm_equivalence.compare_wasm_modules(b"bad", w_a)

    def test_execution_mode_classification_and_evidence_validation(self) -> None:
        self.assertEqual(
            classify_execution_mode({"adapter_type": "CPU", "device": "llvmpipe (LLVM 15.0.6)"}),
            ExecutionMode.WEBGPU_SOFTWARE,
        )
        self.assertEqual(
            classify_execution_mode({"adapter_type": "discrete-gpu", "device": "Google SwiftShader"}),
            ExecutionMode.WEBGPU_SOFTWARE,
        )
        self.assertEqual(
            classify_execution_mode({"adapter_type": "discrete-gpu", "device": "AMD Radeon RX 7900"}),
            ExecutionMode.WEBGPU_HARDWARE,
        )
        self.assertEqual(
            classify_execution_mode({"adapter_type": "integrated-gpu", "device": "Apple M3 Max"}),
            ExecutionMode.WEBGPU_HARDWARE,
        )
        self.assertGreater(len(validate_evidence_dict({"schemaVersion": "bad"})), 0)

    def test_differential_shrinker_reduces_program(self) -> None:
        src = (
            "fn main(a: i32) -> i32 {\n"
            "  let x = a + 1;\n"
            "  let y = x + 2;\n"
            "  let z = y * 3;\n"
            "  return z;\n"
            "}\n"
        )
        shrunk = differential.shrink_program(src, lambda s: "let y" in s)
        self.assertLess(len(shrunk), len(src))
        self.assertIn("let y", shrunk)

    def test_draft16_independent_selected_groups(self) -> None:
        cmd = [sys.executable, str(HARNESS)]
        for g in SELECTED_GROUPS:
            cmd.extend(["--group", g])
        proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, timeout=600)
        if proc.returncode != 0:
            self.fail(
                f"draft16_independent.py exited {proc.returncode}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--group", action="append", default=None)
    args, remaining = parser.parse_known_args()
    if args.group:
        SELECTED_GROUPS = args.group
    unittest.main(argv=[sys.argv[0], *remaining])
