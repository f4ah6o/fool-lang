#!/usr/bin/env python3
"""Draft 16 equivalence & non-Code section verification tests.

Tests qa/wasm_equivalence.py and qa/draft16_independent.group_equivalence
against real restored G0 mutations and synthetic Wasm 1.0 modules.
Never mutates tracked files; all mutated binaries live in temporary directories.
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from qa import draft16_independent as d16
from qa import wasm_equivalence as we


def _encode_uleb(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _rebuild_wasm(sections: list[tuple[int, bytes]]) -> bytes:
    out = bytearray(b"\x00asm\x01\x00\x00\x00")
    for sid, payload in sections:
        out.append(sid)
        out.extend(_encode_uleb(len(payload)))
        out.extend(payload)
    return bytes(out)


def _build_1fn_wasm(
    locals_decl: bytes,
    body: bytes,
    *,
    param_types: tuple[int, ...] = (0x7F, 0x7F),
    result_types: tuple[int, ...] = (0x7F,),
    memory_pages: int | None = 1,
    export_name: str = "f",
    extra_sections: list[tuple[int, bytes]] | None = None,
) -> bytes:
    t_sec = bytes([1, 0x60, len(param_types), *param_types, len(result_types), *result_types])
    f_sec = bytes([1, 0])
    e_name = export_name.encode("utf-8")
    e_sec = bytes([1, len(e_name)]) + e_name + bytes([0x00, 0])
    fn_body = locals_decl + body + bytes([0x0B])
    c_sec = bytes([1]) + _encode_uleb(len(fn_body)) + fn_body

    sections: list[tuple[int, bytes]] = [(1, t_sec), (3, f_sec)]
    if memory_pages is not None:
        sections.append((5, bytes([1, 0]) + _encode_uleb(memory_pages)))
    sections.append((7, e_sec))
    sections.append((10, c_sec))
    if extra_sections:
        sections.extend(extra_sections)
    return _rebuild_wasm(sections)


def _run_group_equivalence_with_stage1(stage1_bytes: bytes) -> dict:
    with tempfile.TemporaryDirectory(prefix="fool-d16-equiv-test-") as td:
        stage1_dir = Path(td) / "stage1"
        stage1_dir.mkdir(parents=True)
        (stage1_dir / "stage1.wasm").write_bytes(stage1_bytes)
        return d16.group_equivalence(Path(td))


class TestDraft16Equivalence(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.g0 = d16._load_saved_g0()
        cls.g0_mod = we.parse_wasm_module(cls.g0)

    def _g0_sections(self) -> list[tuple[int, bytes]]:
        return [(s["id"], s["payload"]) for s in self.g0_mod["sections"]]

    def test_g0_vs_g0_passes_group_equivalence(self) -> None:
        res = _run_group_equivalence_with_stage1(self.g0)
        self.assertEqual(res["status"], "PASS")
        self.assertTrue(res["non_code_sections_identical"])
        self.assertTrue(res["non_code_sections_byte_identical"])
        self.assertTrue(res["non_code_standard_sections_identical"])
        self.assertEqual(res["differing_non_code_section_names"], [])
        self.assertTrue(res["types_equal"])
        self.assertTrue(res["func_types_equal"])
        self.assertTrue(res["memories_equal"])
        self.assertTrue(res["exports_equal"])
        self.assertEqual(res["function_count_a"], 203)
        self.assertEqual(res["function_count_b"], 203)
        self.assertEqual(res["counts"]["IDENTICAL"], 203)
        self.assertTrue(res["structural_comparison_complete"])
        self.assertTrue(res["matches_known_diff_profile"])
        self.assertTrue(res["semantic_equivalence_proven"])

    def test_memory_mutation_1_to_2_fails_group_equivalence(self) -> None:
        """Counterexample: mutating ONLY Memory initial pages 1 -> 2 must FAIL."""
        sections = []
        for sid, payload in self._g0_sections():
            if sid == 5:
                self.assertEqual(payload, b"\x01\x00\x01")
                payload = b"\x01\x00\x02"
            sections.append((sid, payload))
        mutated = _rebuild_wasm(sections)

        if shutil.which("node"):
            with tempfile.TemporaryDirectory() as td:
                p1 = Path(td) / "g0.wasm"
                p2 = Path(td) / "mut.wasm"
                p1.write_bytes(self.g0)
                p2.write_bytes(mutated)
                proc = subprocess.run(
                    [
                        "node",
                        "-e",
                        (
                            f"const fs=require('fs');"
                            f"if(!WebAssembly.validate(fs.readFileSync({str(p1)!r}))) process.exit(2);"
                            f"if(!WebAssembly.validate(fs.readFileSync({str(p2)!r}))) process.exit(3);"
                        ),
                    ],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)

        rep = we.compare_wasm_modules(self.g0, mutated)
        self.assertTrue(rep["exports_equal"])
        self.assertFalse(rep["memories_equal"])
        self.assertFalse(rep["non_code_sections_byte_identical"])
        self.assertEqual(rep["differing_non_code_section_names"], ["Memory"])

        res = _run_group_equivalence_with_stage1(mutated)
        self.assertEqual(res["status"], "FAIL")
        self.assertFalse(res["non_code_sections_identical"])
        self.assertFalse(res["memories_equal"])
        self.assertTrue(res["exports_equal"])
        self.assertIn("Memory", res["differing_non_code_section_names"])
        self.assertEqual(res["memories_a"], [(0, 1, None)])
        self.assertEqual(res["memories_b"], [(0, 2, None)])

    def test_type_section_mutation_fails(self) -> None:
        sections = []
        for sid, payload in self._g0_sections():
            if sid == 1:
                # Flip last result/param valtype byte (0x7F i32 -> 0x7E i64)
                ba = bytearray(payload)
                self.assertEqual(ba[-1], 0x7F)
                ba[-1] = 0x7E
                payload = bytes(ba)
            sections.append((sid, payload))
        mutated = _rebuild_wasm(sections)

        res = _run_group_equivalence_with_stage1(mutated)
        self.assertEqual(res["status"], "FAIL")
        self.assertFalse(res["non_code_sections_identical"])
        self.assertFalse(res["types_equal"])
        self.assertIn("Type", res["differing_non_code_section_names"])

    def test_function_type_ref_mutation_fails(self) -> None:
        sections = []
        for sid, payload in self._g0_sections():
            if sid == 3:
                # Swap the first two distinct type indices in Function section
                n, pos = we._read_uleb(payload, 0)
                indices = []
                for _ in range(n):
                    tidx, pos = we._read_uleb(payload, pos)
                    indices.append(tidx)
                # Find two entries with different type indices and swap them
                swap_j = next(j for j in range(1, len(indices)) if indices[j] != indices[0])
                indices[0], indices[swap_j] = indices[swap_j], indices[0]
                new_payload = bytearray(_encode_uleb(n))
                for tidx in indices:
                    new_payload.extend(_encode_uleb(tidx))
                payload = bytes(new_payload)
            sections.append((sid, payload))
        mutated = _rebuild_wasm(sections)

        res = _run_group_equivalence_with_stage1(mutated)
        self.assertEqual(res["status"], "FAIL")
        self.assertFalse(res["non_code_sections_identical"])
        self.assertFalse(res["func_types_equal"])
        self.assertIn("Function", res["differing_non_code_section_names"])

    def test_export_section_mutation_fails(self) -> None:
        sections = []
        for sid, payload in self._g0_sections():
            if sid == 7:
                idx = payload.find(b"compile")
                self.assertGreater(idx, 0)
                ba = bytearray(payload)
                ba[idx] ^= 0x01
                payload = bytes(ba)
            sections.append((sid, payload))
        mutated = _rebuild_wasm(sections)

        res = _run_group_equivalence_with_stage1(mutated)
        self.assertEqual(res["status"], "FAIL")
        self.assertFalse(res["non_code_sections_identical"])
        self.assertFalse(res["exports_equal"])
        self.assertIn("Export", res["differing_non_code_section_names"])

    def test_missing_section_fails(self) -> None:
        sections = [(sid, payload) for sid, payload in self._g0_sections() if sid != 5]
        mutated = _rebuild_wasm(sections)

        res = _run_group_equivalence_with_stage1(mutated)
        self.assertEqual(res["status"], "FAIL")
        self.assertFalse(res["non_code_section_order_equal"])
        self.assertFalse(res["non_code_sections_identical"])
        self.assertIn("Memory", res["differing_non_code_section_names"])
        self.assertTrue(
            any(d["name"] == "Memory" and d["reason"] == "missing_in_b" for d in res["differing_non_code_sections"])
        )

    def test_extra_custom_section_distinguished_from_standard(self) -> None:
        custom_payload = bytes([4]) + b"name" + b"\x00\x00"
        sections = self._g0_sections() + [(0, custom_payload)]
        mutated = _rebuild_wasm(sections)

        res = _run_group_equivalence_with_stage1(mutated)
        self.assertEqual(res["status"], "FAIL")
        self.assertFalse(res["non_code_sections_byte_identical"])
        self.assertFalse(res["non_code_sections_identical"])
        self.assertTrue(res["non_code_standard_sections_identical"])
        self.assertIn("Custom", res["differing_non_code_section_names"])

    def test_extra_standard_section_fails(self) -> None:
        # Empty Data section (id=11, count=0)
        sections = self._g0_sections() + [(11, b"\x00")]
        mutated = _rebuild_wasm(sections)

        res = _run_group_equivalence_with_stage1(mutated)
        self.assertEqual(res["status"], "FAIL")
        self.assertFalse(res["non_code_sections_byte_identical"])
        self.assertFalse(res["non_code_standard_sections_identical"])
        self.assertIn("Data", res["differing_non_code_section_names"])

    def test_malformed_wasm_rejected(self) -> None:
        for bad in (
            b"not-wasm",
            b"\x00asm\x01\x00\x00\x00\x05\x05\x01\x00",  # truncated Memory section
            self.g0[:-16],  # truncated G0
        ):
            with self.assertRaises(we.WasmDecodeError):
                we.compare_wasm_modules(self.g0, bad)
            res = _run_group_equivalence_with_stage1(bad)
            self.assertEqual(res["status"], "FAIL")
            self.assertFalse(res["structural_comparison_complete"])

    def test_instruction_constant_mutation_detected(self) -> None:
        # local.get 0; i32.const 1; i32.add  vs  local.get 0; i32.const 2; i32.add
        w_a = _build_1fn_wasm(b"\x00", bytes([0x20, 0, 0x41, 1, 0x6A]))
        w_b = _build_1fn_wasm(b"\x00", bytes([0x20, 0, 0x41, 2, 0x6A]))
        rep = we.compare_wasm_modules(
            w_a,
            w_b,
            known_diff_profile={"max_structurally_different": 1, "allowed_diff_kinds": ["instruction_order_or_local_mismatch"]},
        )
        self.assertTrue(rep["non_code_sections_byte_identical"])
        self.assertTrue(rep["structural_comparison_complete"])
        self.assertEqual(len(rep["constant_mismatches"]), 1)
        self.assertEqual(rep["constant_mismatches"][0]["diff_kind"], "constant_mismatch")
        self.assertFalse(rep["matches_known_diff_profile"])
        self.assertFalse(rep["semantic_equivalence_proven"])

    def test_operator_mutation_detected(self) -> None:
        # local.get 0; local.get 1; i32.add  vs  local.get 0; local.get 1; i32.sub
        w_a = _build_1fn_wasm(b"\x00", bytes([0x20, 0, 0x20, 1, 0x6A]))
        w_b = _build_1fn_wasm(b"\x00", bytes([0x20, 0, 0x20, 1, 0x6B]))
        rep = we.compare_wasm_modules(
            w_a,
            w_b,
            known_diff_profile={"max_structurally_different": 1, "allowed_diff_kinds": ["instruction_order_or_local_mismatch"]},
        )
        self.assertTrue(rep["structural_comparison_complete"])
        self.assertEqual(len(rep["operator_mismatches"]), 1)
        self.assertEqual(rep["operator_mismatches"][0]["diff_kind"], "operator_or_immediate_mismatch")
        self.assertFalse(rep["matches_known_diff_profile"])
        self.assertFalse(rep["semantic_equivalence_proven"])

    def test_unexplained_diff_increase_and_unproven_semantics(self) -> None:
        # Pure instruction reordering (same ops, same constants, same count):
        # A: local.get 0; local.set 2; local.get 1; local.set 3; local.get 2; local.get 3; i32.add
        # B: local.get 0; local.get 1; local.set 3; local.set 2; local.get 2; local.get 3; i32.add
        w_a = _build_1fn_wasm(
            bytes([1, 2, 0x7F]),
            bytes([0x20, 0, 0x21, 2, 0x20, 1, 0x21, 3, 0x20, 2, 0x20, 3, 0x6A]),
        )
        w_b = _build_1fn_wasm(
            bytes([1, 2, 0x7F]),
            bytes([0x20, 0, 0x20, 1, 0x21, 3, 0x21, 2, 0x20, 2, 0x20, 3, 0x6A]),
        )

        # Within known profile (max_structurally_different=1): matches profile, but NOT proven semantically equivalent
        rep_ok = we.compare_wasm_modules(
            w_a,
            w_b,
            known_diff_profile={"max_structurally_different": 1, "allowed_diff_kinds": ["instruction_order_or_local_mismatch"]},
        )
        self.assertTrue(rep_ok["structural_comparison_complete"])
        self.assertTrue(rep_ok["matches_known_diff_profile"])
        self.assertFalse(rep_ok["semantic_equivalence_proven"])
        self.assertFalse(rep_ok["unexplained_diff_increase"])
        self.assertEqual(rep_ok["function_diffs"][0]["diff_kind"], "instruction_order_or_local_mismatch")

        # Exceeding known profile (max_structurally_different=0): unexplained diff increase detected
        rep_inc = we.compare_wasm_modules(
            w_a,
            w_b,
            known_diff_profile={"max_structurally_different": 0, "allowed_diff_kinds": ["instruction_order_or_local_mismatch"]},
        )
        self.assertTrue(rep_inc["unexplained_diff_increase"])
        self.assertFalse(rep_inc["matches_known_diff_profile"])
        self.assertFalse(rep_inc["semantic_equivalence_proven"])


if __name__ == "__main__":
    unittest.main()
