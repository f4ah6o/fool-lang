"""Draft 12 task A: all-paths return analysis in the GPU control-flow frontend.

The GPU frontend (``gpu.compiler.control_ir``) must mirror the CPU driver's
``d_compile_body`` / ``d_compile_decl`` definite-return analysis:

* ``fn f(x:u32)->u32 { if x == 1 { return 7 } }``
    -> rejected, E0006 at the final ``}`` (byte 42)
* ``fn f(x:u32)->u32 { for i in 0..x { return i } }``
    -> rejected, E0006 at the final ``}`` (byte 46)
* ``fn f(x:u32)->u32 { return x return 1 }``
    -> rejected, E0006 at the second ``return`` (byte 28)
* ``fn f(x:u32)->u32 { if x == 1 { return 7 } else { return 8 } }`` -> accepted
* ``fn f(x:u32)->u32 { if x == 1 { return 7 } return 8 }`` -> accepted

Rejected sources never produce a module; accepted modules are encoded by the
GPU encoder, validated with ``wasm-validate`` and executed with Node for
x = 0 and x = 1.  Expected values are hand-written, never produced by the
compiler under test.

The byte positions in the rejection cases are UTF-8 byte offsets verified
against the baseline CPU Stage2 compiler (``compile_v2``), which reports
``control_flow`` (code 6) at the same positions.
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from gpu.compiler import control_ir, control_wasm
from gpu.compiler.control_wasm import (
    encode_plan_gpu,
    wasm_module_control,
    wasm_plan_control,
)
from gpu.compiler.engine import get_engine
from seed import wasm as seed_wasm
from seed.api import load_rules

WASM_VALIDATE = shutil.which("wasm-validate")
NODE = shutil.which("node")


def _has_gpu() -> bool:
    try:
        get_engine(load_rules())
        return True
    except Exception:
        return False


HAS_GPU = _has_gpu()


def _byte_offset(source: str, text: str, occurrence: int = 0) -> int:
    """UTF-8 byte offset of the n-th non-overlapping occurrence of ``text``."""
    raw = source.encode("utf-8")
    needle = text.encode("utf-8")
    pos = -1
    for _ in range(occurrence + 1):
        pos = raw.index(needle, pos + len(needle))
    return pos


def _call(binary: bytes, export: str, rows: list[list[int]]) -> list[int]:
    return seed_wasm.run_calls(binary, [{"export": export, "args": args} for args in rows])


def _validate(binary: bytes) -> None:
    if not WASM_VALIDATE:
        raise unittest.SkipTest("wasm-validate not found")
    with tempfile.NamedTemporaryFile(suffix=".wasm") as handle:
        handle.write(binary)
        handle.flush()
        proc = subprocess.run([WASM_VALIDATE, handle.name], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise AssertionError(proc.stderr.strip())


# The five required cases (verbatim from the Draft 12 instruction document).
CASE_IF_NO_ELSE = "fn f(x:u32)->u32 { if x == 1 { return 7 } }"
CASE_FOR_RETURN = "fn f(x:u32)->u32 { for i in 0..x { return i } }"
CASE_DEAD_RETURN = "fn f(x:u32)->u32 { return x return 1 }"
CASE_IF_ELSE = "fn f(x:u32)->u32 { if x == 1 { return 7 } else { return 8 } }"
CASE_IF_THEN_RETURN = "fn f(x:u32)->u32 { if x == 1 { return 7 } return 8 }"


@unittest.skipUnless(HAS_GPU, "real GPU (wgpu) is not available")
@unittest.skipUnless(NODE, "node executable not found")
class ReturnAnalysisD12(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = load_rules()

    # ---------------------------------------------------------------- helpers
    def compile_ok(self, source: str) -> bytes:
        plan = control_ir(source, self.rules)
        self.assertEqual(plan["status"], "ok", plan.get("diagnostics"))
        self.assertEqual(len(plan["functions"]), 1)
        binary = wasm_module_control(source, self.rules)
        self.assertTrue(binary)
        _validate(binary)
        return binary

    def assert_rejected(self, source: str, start: int, code: str = "E0006") -> dict:
        """Rejected: status, diagnostic code and UTF-8 byte start; no module."""
        plan = control_ir(source, self.rules)
        self.assertNotEqual(plan["status"], "ok", plan)
        self.assertIn(plan["status"], ("rejected", "unsupported"))
        self.assertEqual(plan["functions"], [])
        diags = plan["diagnostics"]
        self.assertEqual(len(diags), 1, diags)
        diag = diags[0]
        self.assertEqual(diag["code"], code, diag)
        self.assertEqual(diag["severity"], "error", diag)
        self.assertEqual(diag["start"], start, diag)
        # The GPU frontend keeps the parser error class (6 -> E0006); the
        # coarse state stays rejected (the engine reports E0006, not E0001).
        self.assertEqual(diag["args"], [])
        # No module may be produced from a rejected frontend result.
        with self.assertRaises(ValueError):
            wasm_module_control(source, self.rules)
        with self.assertRaises(ValueError):
            wasm_plan_control(source, self.rules)
        with self.assertRaises(ValueError):
            encode_plan_gpu(plan)
        return plan

    # ------------------------------------------------- the five required cases
    def test_1_if_without_else_is_rejected_at_closing_brace(self) -> None:
        start = _byte_offset(CASE_IF_NO_ELSE, "}", occurrence=1)
        self.assertEqual(start, 42)
        self.assertEqual(len(CASE_IF_NO_ELSE.encode("utf-8")), 43)
        plan = self.assert_rejected(CASE_IF_NO_ELSE, start)
        self.assertEqual(plan["status"], "rejected")
        self.assertEqual(plan["diagnostics"][0]["end"], start)

    def test_2_for_with_return_only_is_rejected_at_closing_brace(self) -> None:
        start = _byte_offset(CASE_FOR_RETURN, "}", occurrence=1)
        self.assertEqual(start, 46)
        plan = self.assert_rejected(CASE_FOR_RETURN, start)
        self.assertEqual(plan["status"], "rejected")
        self.assertEqual(plan["diagnostics"][0]["end"], start)

    def test_3_statement_after_return_is_rejected_at_second_return(self) -> None:
        start = _byte_offset(CASE_DEAD_RETURN, "return", occurrence=1)
        self.assertEqual(start, 28)
        plan = self.assert_rejected(CASE_DEAD_RETURN, start)
        self.assertEqual(plan["status"], "rejected")
        self.assertEqual(plan["diagnostics"][0]["end"], start)

    def test_4_if_else_both_return_is_accepted_and_executes(self) -> None:
        binary = self.compile_ok(CASE_IF_ELSE)
        self.assertEqual(_call(binary, "f", [[0], [1], [2], [4294967295]]), [8, 7, 8, 8])

    def test_5_if_then_return_with_trailing_return_is_accepted_and_executes(self) -> None:
        binary = self.compile_ok(CASE_IF_THEN_RETURN)
        self.assertEqual(_call(binary, "f", [[0], [1], [2], [4294967295]]), [8, 7, 8, 8])

    # --------------------------------------------------- unreachable statements
    def test_statement_after_if_else_definite_return_is_unreachable(self) -> None:
        src = "fn f(x:u32)->u32 { if x == 1 { return 7 } else { return 8 } return 9 }"
        start = _byte_offset(src, "return", occurrence=2)
        self.assert_rejected(src, start)
        # Same rule for let / assignment / if / for after a definite return.
        head = "fn f(x:u32)->u32 { if x == 1 { return 7 } else { return 8 } "
        for tail, token in (("let y:u32 = 1 }", "let"), ("x = 2 }", "x ="), ("if x == 2 { return 3 } }", "if"),
                            ("for i in 0..x { return 3 } }", "for")):
            src = head + tail
            # The offending statement starts right after the head.
            self.assert_rejected(src, len(head.encode("utf-8")))
            self.assertTrue(tail.startswith(token))

    def test_statement_after_return_inside_arm_is_unreachable(self) -> None:
        for src, token, occ in (
            ("fn f(x:u32)->u32 { if x == 1 { return 7 return 8 } else { return 9 } }", "return", 1),
            ("fn f(x:u32)->u32 { if x == 1 { return 7 } else { return 8 return 9 } }", "return", 2),
            ("fn f(x:u32)->u32 { for i in 0..x { return i return 1 } return 9 }", "return", 1),
            ("fn f(x:u32)->u32 { if x == 1 { if x == 2 { return 1 } else { return 2 } return 3 } return 9 }", "return", 2),
        ):
            self.assert_rejected(src, _byte_offset(src, token, occurrence=occ))

    def test_unreachable_return_with_unknown_name_reports_control_flow_first(self) -> None:
        # CPU Stage2 reports the unreachable statement (E0006), not the
        # undefined name inside it: the analysis runs before the statement.
        src = "fn f(x:u32)->u32 { return 1 return y }"
        self.assert_rejected(src, _byte_offset(src, "return", occurrence=1))
        src = "fn f(x:u32)->u32 { return 1 if x == 1 { return 2 } return 3 }"
        self.assert_rejected(src, _byte_offset(src, "if"))
        src = "fn f(x:u32)->u32 { return 1 for i in 0..x { return 2 } }"
        self.assert_rejected(src, _byte_offset(src, "for"))

    # ------------------------------------------------------ missing return paths
    def test_if_else_with_one_assigning_arm_is_missing_return_at_final_brace(self) -> None:
        for src in (
            "fn f(x:u32)->u32 { if x == 1 { return 7 } else { let y:u32 = 2 } }",
            "fn f(x:u32)->u32 { if x == 1 { let y:u32 = 2 } else { return 7 } }",
            "fn f(x:u32)->u32 { if x == 1 { return 7 } else { } }",
            "fn f(x:u32)->u32 { if x == 1 { } else { return 7 } }",
        ):
            start = _byte_offset(src, "}", occurrence=src.count("}") - 1)
            self.assert_rejected(src, start)
            self.assertEqual(start, len(src.encode("utf-8")) - 1)

    def test_empty_or_assigning_body_is_missing_return(self) -> None:
        for src in ("fn f(x:u32)->u32 { }", "fn f(x:u32)->u32 { let y:u32 = 1 }"):
            self.assert_rejected(src, len(src.encode("utf-8")) - 1)

    def test_for_never_definitely_returns_even_if_body_does(self) -> None:
        for src in (
            "fn f(x:u32)->u32 { for i in 0..x { return i } }",
            "fn f(x:u32)->u32 { if x == 0 { return 1 } else { for i in 0..x { return 2 } } }",
            "fn f(x:u32)->u32 { if x == 0 { for i in 0..x { return 1 } } else { return 2 } }",
        ):
            self.assert_rejected(src, _byte_offset(src, "}", occurrence=src.count("}") - 1))

    def test_if_without_else_in_both_arms_does_not_propagate_return(self) -> None:
        src = "fn f(x:u32)->u32 { if x == 0 { if x == 1 { return 1 } } else { return 2 } }"
        self.assert_rejected(src, _byte_offset(src, "}", occurrence=src.count("}") - 1))

    # --------------------------------------------------------- nested positives
    def test_nested_if_else_both_returning_is_accepted(self) -> None:
        src = "fn f(x:u32)->u32 { if x == 0 { if x == 1 { return 1 } else { return 2 } } else { return 3 } }"
        binary = self.compile_ok(src)
        self.assertEqual(_call(binary, "f", [[0], [1]]), [2, 3])
        src = "fn f(x:u32)->u32 { if x == 0 { return 1 } else { if x == 1 { return 2 } else { return 3 } } }"
        binary = self.compile_ok(src)
        self.assertEqual(_call(binary, "f", [[0], [1], [2]]), [1, 2, 3])

    def test_nested_if_without_else_inside_else_falls_through(self) -> None:
        src = "fn f(x:u32)->u32 { if x == 0 { return 1 } else { if x == 1 { return 2 } } return 4 }"
        binary = self.compile_ok(src)
        self.assertEqual(_call(binary, "f", [[0], [1], [2]]), [1, 2, 4])

    def test_for_with_return_then_return_is_accepted(self) -> None:
        src = "fn f(x:u32)->u32 { for i in 0..x { return i } return 9 }"
        binary = self.compile_ok(src)
        self.assertEqual(_call(binary, "f", [[0], [1], [3]]), [9, 0, 0])
        src = "fn f(x:u32)->u32 { if x == 0 { for i in 0..x { return 1 } return 2 } else { return 3 } }"
        binary = self.compile_ok(src)
        self.assertEqual(_call(binary, "f", [[0], [1]]), [2, 3])
        src = "fn f(x:u32)->u32 { if x == 0 { return 1 } else { for i in 0..x { return 2 } return 3 } }"
        binary = self.compile_ok(src)
        self.assertEqual(_call(binary, "f", [[0], [1]]), [1, 2])

    def test_trailing_unreachable_is_still_emitted_for_type_checking(self) -> None:
        for src in (CASE_IF_ELSE, CASE_IF_THEN_RETURN):
            plan = control_ir(src, self.rules)
            ins = plan["functions"][0]["instructions"]
            self.assertEqual(ins[-1], {"op": 0x0B, "imm": 0})
            self.assertEqual(ins[-2], {"op": 0x00, "imm": 0})
            self.assertEqual(sum(1 for i in ins if i["op"] == 0x0F), 2)  # two source returns

    def test_while_is_unsupported_unchanged(self) -> None:
        src = "fn f(x:u32)->u32 { while x == 0 { return 1 } return 0 }"
        plan = control_ir(src, self.rules)
        self.assertEqual(plan["status"], "unsupported")
        self.assertEqual(plan["functions"], [])
        self.assertTrue(plan["diagnostics"])
        with self.assertRaises(ValueError):
            wasm_module_control(src, self.rules)

    def test_utf8_byte_offsets_after_multibyte_comment(self) -> None:
        # The comment contains 3-byte UTF-8 characters: positions are UTF-8
        # byte offsets, not character offsets.
        src = "// あいう\n" + CASE_IF_NO_ELSE
        prefix = len("// あいう\n".encode("utf-8"))
        self.assertEqual(prefix, 13)
        start = prefix + _byte_offset(CASE_IF_NO_ELSE, "}", occurrence=1)
        self.assert_rejected(src, start)
        # Same for the unreachable-statement position.
        src = "// あいう\n" + CASE_DEAD_RETURN
        self.assert_rejected(src, prefix + _byte_offset(CASE_DEAD_RETURN, "return", occurrence=1))

    def test_diagnostic_shape_matches_contract(self) -> None:
        plan = control_ir(CASE_IF_NO_ELSE, self.rules)
        self.assertEqual(plan["status"], "rejected")
        self.assertEqual(
            plan["diagnostics"],
            [{"code": "E0006", "severity": "error", "start": 42, "end": 42, "args": []}],
        )
        self.assertEqual(plan["functions"], [])

    def test_accepted_plan_dispatch_metadata_is_present(self) -> None:
        plan = control_ir(CASE_IF_ELSE, self.rules)
        self.assertEqual(plan["status"], "ok")
        self.assertTrue(any("control_flow" in item for item in plan["gpu_computed"]))
        self.assertEqual(plan["functions"][0]["name"], "f")
        self.assertEqual(plan["functions"][0]["param_names"], ["x"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
