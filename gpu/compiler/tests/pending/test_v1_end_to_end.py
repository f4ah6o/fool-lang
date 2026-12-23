"""Draft 12 M2/M3 end-to-end test kept as pending evidence (not discovered).

The GPU frontend `program_ir` is blocked by a Metal shader miscompile in the
split frontend (see docs/STATUS.md).  This file preserves the intended
end-to-end check; run it explicitly once the frontend is fixed:

    .venv/bin/python -m unittest gpu.compiler.tests.pending.test_v1_end_to_end -v
"""
from __future__ import annotations
import hashlib
import unittest
from pathlib import Path

from gpu.compiler import program_wasm as pw
from gpu.compiler.engine import get_engine
from seed.api import load_rules
from seed.wasm import run_calls

ROOT = Path(__file__).resolve().parents[4]
RULES = load_rules()


def validate_wasm(module: bytes) -> tuple[bool, str]:
    import subprocess, tempfile
    with tempfile.TemporaryDirectory() as td:
        mp = Path(td) / "m.wasm"
        mp.write_bytes(module)
        res = subprocess.run(["wasm-validate", str(mp)], capture_output=True, text=True)
        return res.returncode == 0, res.stdout + res.stderr


class TestProgramEndToEnd(unittest.TestCase):
    """Raw language/v1.fool -> GPU frontend program_ir -> GPU encoder."""

    def test_v1_fool_end_to_end(self):
        from gpu.compiler import program_ir

        source = (ROOT / "language" / "v1.fool").read_text(encoding="utf-8")
        plan = program_ir(source, RULES)
        self.assertEqual(plan["status"], "ok", plan.get("diagnostics"))
        result = pw.encode_program_gpu(plan, engine=get_engine(RULES))
        self.assertEqual(result["status"], "ok", result.get("unsupported_instructions"))
        expected = pw.program_reference_module(plan)
        self.assertEqual(result["module"], expected)
        self.assertEqual(result["module_sha256"], hashlib.sha256(expected).hexdigest())
        ok, msg = validate_wasm(result["module"])
        self.assertTrue(ok, msg)
        # mul32 semantics from the original v1.fool
        pairs = [[0, 0], [3, 4], [7, 9], [0xFFFFFFFF, 1], [0x80000000, 2], [123456789, 987654321]]
        got = run_calls(result["module"], [{"export": "mul32", "args": p} for p in pairs])
        for (a, b), v in zip(pairs, got):
            self.assertEqual(v, (a * b) & 0xFFFFFFFF, (a, b))



if __name__ == "__main__":
    unittest.main()
