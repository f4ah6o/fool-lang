"""Real-GPU tests for the Draft 11 control-flow frontend and mul32 target.

The public path is ``gpu.compiler.control_ir`` for the typed instruction
plan and ``gpu.compiler.control_wasm.wasm_module_control`` for the complete
Wasm module.  Expected values below are independent hand-written arithmetic,
never produced by the compiler under test.

Supported subset for Draft 11: ``//`` line comments, ``fn name(p: u32, ...)
-> u32``, typed u32 ``let``, assignment, ``if``/``else``, bounded ``for``,
``return`` and binary ``+ * << >> & == != < <= > >=`` over u32/bool
conditions.  Calls, arrays, ``|``, ``%`` and boolean locals are outside the
GPU control subset (see docs/DRAFT11-GPU-CONTROL-IR.md).
"""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from gpu.compiler import control_ir
from gpu.compiler.control_wasm import wasm_module_control
from seed import wasm as seed_wasm
from seed.api import load_rules

ROOT = Path(__file__).resolve().parents[3]
V1 = (ROOT / "language" / "v1.fool").read_text(encoding="utf-8")


def mul32_source() -> str:
    start = V1.index("fn mul32")
    depth = 0
    seen = False
    i = start
    while i < len(V1):
        if V1[i] == "{":
            depth += 1
            seen = True
        elif V1[i] == "}":
            depth -= 1
            if seen and depth == 0:
                return V1[start:i + 1]
        i += 1
    raise AssertionError("mul32 not found in language/v1.fool")


def call(binary: bytes, export: str, rows: list[list[int]]) -> list[int]:
    return seed_wasm.run_calls(binary, [{"export": export, "args": args} for args in rows])


def validate(binary: bytes) -> None:
    with tempfile.NamedTemporaryFile(suffix=".wasm") as handle:
        handle.write(binary)
        handle.flush()
        proc = subprocess.run(["wasm-validate", handle.name], capture_output=True, check=False)
    if proc.returncode != 0:
        raise AssertionError(proc.stderr.decode("utf-8", "replace"))


class GpuControlFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = load_rules()

    def compile_and_run(self, source: str, export: str, rows: list[list[int]], expected: list[int]) -> bytes:
        plan = control_ir(source, self.rules)
        self.assertEqual(plan["status"], "ok", plan.get("diagnostics"))
        self.assertEqual(plan["functions"][0]["name"], export)
        binary = wasm_module_control(source, self.rules)
        validate(binary)
        self.assertEqual(call(binary, export, rows), expected)
        return binary

    def test_line_comment_is_skipped_on_gpu_and_utf8_ranges_kept(self) -> None:
        source = "// leading comment\nfn f(x:u32)->u32{return x+1} // trailing\n"
        self.compile_and_run(source, "f", [[3], [4294967295]], [4, 0])
        tokens = control_ir(source, self.rules)["tokens"]
        self.assertTrue(all(isinstance(t, list) and len(t) == 3 for t in tokens))
        self.assertEqual(tokens[0][1], source.index("fn"))

    def test_two_parameters_and_local_variables(self) -> None:
        source = "fn add(a:u32,b:u32)->u32{let s:u32=a+b s = s + 1 return s}"
        self.compile_and_run(source, "add", [[0, 0], [3, 7], [4294967295, 1]], [1, 11, 1])

    def test_if_else_and_early_returns(self) -> None:
        source = "fn f(x:u32)->u32{if x==0 { return 7 } else { return 9 }}"
        self.compile_and_run(source, "f", [[0], [1], [4294967295]], [7, 9, 9])
        source = "fn f(x:u32)->u32{if x==0 { return 7 } return 9}"
        self.compile_and_run(source, "f", [[0], [1]], [7, 9])

    def test_bounded_for_zero_and_full_iterations(self) -> None:
        source = "fn f(n:u32)->u32{let s:u32=0 for i in 0..n { s = s + i } return s}"
        self.compile_and_run(source, "f", [[0], [1], [10], [100]], [0, 0, 45, 4950])

    def test_for_upper_bound_is_evaluated_once(self) -> None:
        source = (
            "fn f(n:u32)->u32{let h:u32=n let s:u32=0 "
            "for i in 0..h { h = h + 4294967295 s = s + 1 } return s}"
        )
        self.compile_and_run(source, "f", [[0], [1], [3], [10]], [0, 1, 3, 10])

    def test_all_supported_binary_operators(self) -> None:
        source = "fn f(a:u32,b:u32,c:u32)->u32{return ((a << c) >> 1) & b}"
        self.compile_and_run(source, "f", [[3, 255, 1], [4294967295, 255, 31], [305419896, 15, 4]], [3, 0, 0])
        source = (
            "fn f(a:u32,b:u32)->u32{let n:u32=0 if a==b { n = n + 1 } "
            "if a!=b { n = n + 1 } if a<b { n = n + 1 } if a>b { n = n + 1 } "
            "if a<=b { n = n + 1 } if a>=b { n = n + 1 } return n}"
        )
        self.compile_and_run(source, "f", [[1, 1], [1, 2], [2, 1], [0, 4294967295]], [3, 3, 3, 3])

    def test_unmodified_mul32_from_language_v1(self) -> None:
        source = mul32_source()
        pairs = [
            [0, 0], [0, 4294967295], [1, 4294967295], [3, 7],
            [4294967295, 4294967295], [2147483648, 2], [65536, 65536],
            [123456789, 987654321], [4294967294, 4294967293],
        ]
        expected = [(a * b) & 0xFFFFFFFF for a, b in pairs]
        binary = self.compile_and_run(source, "mul32", pairs, expected)
        self.assertGreater(len(binary), 0)

    def test_undefined_name_and_unsupported_construct_are_reported(self) -> None:
        missing = control_ir("fn f(x:u32)->u32{return y}", self.rules)
        self.assertNotEqual(missing["status"], "ok")
        self.assertTrue(missing["diagnostics"])
        unsupported = control_ir("fn f(x:u32)->u32{while x==0 { return 1 } return 0}", self.rules)
        self.assertNotEqual(unsupported["status"], "ok")
        self.assertTrue(unsupported["diagnostics"])

    def test_gpu_plan_marks_cpu_work_as_host_only(self) -> None:
        plan = control_ir(mul32_source(), self.rules)
        self.assertEqual(plan["status"], "ok")
        self.assertTrue(any("tokenize" in item for item in plan["gpu_computed"]))
        self.assertTrue(all("WebGPU host" in item for item in plan["cpu_computed"]))
        ins = plan["functions"][0]["instructions"]
        self.assertIn({"op": 0x4F, "imm": 0}, ins)  # unsigned >=, not signed 0x4E
        self.assertEqual(ins[-1], {"op": 0x0B, "imm": 0})
        self.assertEqual(ins[-2], {"op": 0x00, "imm": 0})  # unreachable fall-through marker


if __name__ == "__main__":
    unittest.main(verbosity=2)
