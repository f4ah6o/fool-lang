"""Negative & regression tests for Draft 14 QA harness (M0: P1-01 .. P1-04).

Verifies:
- P1-01: ensure_baseline() classifies missing dependency/env shortage as
         UnavailableError, while compile errors, internal exceptions, invalid
         artifacts, timeouts, and unknown non-zero exits FAIL (never UNAVAILABLE).
- P1-02: run_one() rejects non-zero exit + PASS, missing marker, signal exit,
         invalid JSON, duplicate markers, invalid status, mismatched test name,
         and timeout; accepts rc=0 with valid PASS/FAIL/UNAVAILABLE.
- P1-03: run_full_suite_against_wasm() / compare_case_outputs() rejects tail
         truncation, middle omission, duplicates, reordering, and extra cases.
- P1-04: Mutation evaluation requires the expected semantic detector to fire
         (no unconditional error -> KILLED), classifies KILLED/SURVIVED/ERROR/
         INVALID/UNAVAILABLE, and proves disabling a detector yields SURVIVED.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from qa import draft14_independent as d14  # noqa: E402


class TestP101EnsureBaseline(unittest.TestCase):
    def _run_ensure(self, side_effect=None, returncode=1, stdout="", stderr=""):
        fake_proc = subprocess.CompletedProcess(
            args=["python3", "-m", "bootstrap.stage"],
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
        )
        with mock.patch.dict("os.environ", {}, clear=False) as env:
            for k in ("FOOL_D14_BASELINE", "FOOL_D13_BASELINE", "FOOL_D12_BASELINE"):
                env.pop(k, None)
            with mock.patch.object(subprocess, "run", side_effect=side_effect, return_value=fake_proc):
                return d14.ensure_baseline()

    def test_missing_tool_is_unavailable(self):
        with self.assertRaises(d14.UnavailableError):
            self._run_ensure(returncode=1, stderr="FileNotFoundError: [Errno 2] No such file or directory: 'moon'")

    def test_explicit_env_shortage_is_unavailable(self):
        with self.assertRaises(d14.UnavailableError):
            self._run_ensure(returncode=77, stderr="UNAVAILABLE: moonc missing")

    def test_compile_error_is_fail_not_unavailable(self):
        with self.assertRaises(AssertionError):
            self._run_ensure(returncode=1, stderr="Stage2 compile error: status=1")

    def test_internal_exception_is_fail_not_unavailable(self):
        with self.assertRaises(AssertionError):
            self._run_ensure(returncode=1, stderr="Traceback (most recent call last):\nRuntimeError: boom")

    def test_unknown_nonzero_is_fail_not_unavailable(self):
        with self.assertRaises(AssertionError):
            self._run_ensure(returncode=2, stderr="unexpected failure")

    def test_timeout_is_fail_with_timeout_error(self):
        with self.assertRaises(d14.BaselineTimeoutError if hasattr(d14, "BaselineTimeoutError") else AssertionError):
            self._run_ensure(side_effect=subprocess.TimeoutExpired(cmd="stage", timeout=10))

    def test_invalid_env_baseline_dir_is_fail(self):
        with tempfile.TemporaryDirectory() as td:
            # Corrupt/invalid wasm files in env baseline must fail rather than silently pass.
            (Path(td) / "stage2").mkdir()
            (Path(td) / "stage3").mkdir()
            (Path(td) / "stage2" / "stage2.wasm").write_bytes(b"not-wasm")
            (Path(td) / "stage3" / "stage3.wasm").write_bytes(b"not-wasm")
            with mock.patch.dict("os.environ", {"FOOL_D14_BASELINE": td}):
                with self.assertRaises(AssertionError):
                    d14.ensure_baseline()


class TestP102RunOneSubprocessContract(unittest.TestCase):
    NAME = "model.m1_golden_and_abi"

    def _run_with_proc(self, rc: int, stdout: str, stderr: str = ""):
        proc = subprocess.CompletedProcess(args=["python3"], returncode=rc, stdout=stdout, stderr=stderr)
        with mock.patch.object(subprocess, "run", return_value=proc):
            return d14.run_one(self.NAME, timeout=5.0)

    def _marker(self, payload: dict) -> str:
        return d14.RESULT_MARKER + json.dumps(payload)

    def test_rc0_pass(self):
        row = self._run_with_proc(0, self._marker({"name": self.NAME, "group": "model", "status": "PASS", "seconds": 0.1}))
        self.assertEqual(row["status"], "PASS")

    def test_rc0_fail(self):
        row = self._run_with_proc(0, self._marker({"name": self.NAME, "group": "model", "status": "FAIL", "error": "bad", "seconds": 0.1}))
        self.assertEqual(row["status"], "FAIL")

    def test_rc0_unavailable(self):
        row = self._run_with_proc(0, self._marker({"name": self.NAME, "group": "model", "status": "UNAVAILABLE", "reason": "no gpu", "seconds": 0.1}))
        self.assertEqual(row["status"], "UNAVAILABLE")

    def test_rc1_with_pass_must_fail(self):
        row = self._run_with_proc(1, self._marker({"name": self.NAME, "group": "model", "status": "PASS", "seconds": 0.1}))
        self.assertEqual(row["status"], "FAIL")

    def test_rc1_no_marker_must_fail(self):
        row = self._run_with_proc(1, "", "crash")
        self.assertEqual(row["status"], "FAIL")

    def test_signal_exit_with_pass_must_fail(self):
        row = self._run_with_proc(-9, self._marker({"name": self.NAME, "group": "model", "status": "PASS", "seconds": 0.1}))
        self.assertEqual(row["status"], "FAIL")

    def test_invalid_json_must_fail(self):
        row = self._run_with_proc(0, d14.RESULT_MARKER + "{bad json")
        self.assertEqual(row["status"], "FAIL")

    def test_duplicate_markers_must_fail(self):
        m = self._marker({"name": self.NAME, "group": "model", "status": "PASS", "seconds": 0.1})
        row = self._run_with_proc(0, m + "\n" + m)
        self.assertEqual(row["status"], "FAIL")

    def test_invalid_status_must_fail(self):
        row = self._run_with_proc(0, self._marker({"name": self.NAME, "group": "model", "status": "OK", "seconds": 0.1}))
        self.assertEqual(row["status"], "FAIL")

    def test_mismatched_name_must_fail(self):
        row = self._run_with_proc(0, self._marker({"name": "other.check", "group": "model", "status": "PASS", "seconds": 0.1}))
        self.assertEqual(row["status"], "FAIL")

    def test_timeout_must_fail_with_timed_out_true(self):
        with mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd="x", timeout=5.0)):
            row = d14.run_one(self.NAME, timeout=5.0)
        self.assertEqual(row["status"], "FAIL")
        self.assertTrue(row.get("timed_out"))


class TestP103DifferentialCompleteness(unittest.TestCase):
    def _case(self, name: str) -> dict:
        return {
            "name": name, "ok": True, "tokens": [[1, 0, 1]], "symbols": [2],
            "declaration_count": 1, "consumed_tokens": 1, "unconsumed_tokens": 0,
            "accepted": True, "first_diag": None, "declarations": [],
        }

    def setUp(self):
        self.req = [{"name": "a"}, {"name": "b"}, {"name": "c"}]
        self.good = [self._case("a"), self._case("b"), self._case("c")]

    def test_exact_match_passes(self):
        d14.verify_differential_cases(self.req, self.good, list(self.good), list(self.good))

    def test_tail_omission_fails(self):
        with self.assertRaises(AssertionError):
            d14.verify_differential_cases(self.req, self.good[:2], self.good, self.good)

    def test_middle_omission_fails(self):
        with self.assertRaises(AssertionError):
            d14.verify_differential_cases(self.req, [self.good[0], self.good[2]], self.good, self.good)

    def test_duplicate_case_fails(self):
        with self.assertRaises(AssertionError):
            d14.verify_differential_cases(self.req, [self.good[0], self.good[0], self.good[2]], self.good, self.good)

    def test_reordered_cases_fail(self):
        with self.assertRaises(AssertionError):
            d14.verify_differential_cases(self.req, [self.good[1], self.good[0], self.good[2]], self.good, self.good)

    def test_extra_case_fails(self):
        with self.assertRaises(AssertionError):
            d14.verify_differential_cases(self.req, self.good + [self._case("d")], self.good, self.good)


class TestP104MutationEvaluation(unittest.TestCase):
    def test_runtime_error_is_error_not_killed(self):
        ref = {
            "name": "m1_space_sep", "ok": True,
            "tokens": [[1, 0, 1], [1, 2, 3]], "symbols": [2, 2],
            "accepted": True, "first_diag": None, "declarations": [],
        }
        mut_case = {
            "name": "m1_space_sep", "ok": False, "error": "wasm trap",
            "tokens": [], "symbols": [], "accepted": False, "first_diag": None, "declarations": [],
        }
        res = d14.evaluate_mutation(
            mutation_id="leak_whitespace",
            case_name="m1_space_sep",
            expected_detector="m1_golden_lex",
            target_field="tokens",
            ref_case=ref,
            mut_case=mut_case,
        )
        self.assertEqual(res["status"], "ERROR")
        self.assertNotEqual(res["status"], "KILLED")

    def test_disabled_detector_yields_survived(self):
        ref = {
            "name": "m1_space_sep", "ok": True,
            "tokens": [[1, 0, 1], [1, 2, 3]], "symbols": [2, 2],
            "accepted": True, "first_diag": None, "declarations": [],
        }
        mut_case = {
            "name": "m1_space_sep", "ok": True,
            "tokens": [[1, 0, 1], [4, 1, 2], [1, 2, 3]], "symbols": [2, 0, 2],
            "accepted": True, "first_diag": None, "declarations": [],
        }
        res_enabled = d14.evaluate_mutation(
            mutation_id="leak_whitespace",
            case_name="m1_space_sep",
            expected_detector="m1_golden_lex",
            target_field="tokens",
            ref_case=ref,
            mut_case=mut_case,
            detector_enabled=True,
        )
        self.assertEqual(res_enabled["status"], "KILLED")
        self.assertEqual(res_enabled["actual_detector"], "m1_golden_lex")

        res_disabled = d14.evaluate_mutation(
            mutation_id="leak_whitespace",
            case_name="m1_space_sep",
            expected_detector="m1_golden_lex",
            target_field="tokens",
            ref_case=ref,
            mut_case=mut_case,
            detector_enabled=False,
        )
        self.assertEqual(res_disabled["status"], "SURVIVED")


if __name__ == "__main__":
    unittest.main()
