"""Regression tests for the bootstrap Stage1/2/3 reproduction runner.

Run from the repository root:

    python3 bootstrap/tests/test_stage.py -v
    python3 -m unittest discover -s bootstrap/tests -p 'test_stage.py' -v

The real-compiler tests do not freeze historical stop bytes as expectations.
They check what the current compiler actually achieved (source hashes, smoke
values, produced artifacts, genuine failures) and compare it against the
explicit progress floor ``REQUIRED_PROGRESS`` below: reaching less than the
floor is a test failure.  When the compiler advances, raise the floor; never
lower it to make a run pass.

The runner's failure handling (Stage3 not run after a Stage2 failure, overall
status, report text, CLI exit codes, byte mismatch, success) is additionally
exercised against fixed inputs and test doubles, so that behaviour stays
covered independently of how far the real compiler currently gets.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bootstrap  # noqa: E402
from bootstrap import stage  # noqa: E402

# ---------------------------------------------------------------------------
# Progress floor for the real compiler
# ---------------------------------------------------------------------------
#
# Progress is ranked as a tuple (reached, failure_position):
#   (0, 0)  Stage1 was not produced or its smoke compilation failed
#   (1, p)  Stage1 ok; Stage2 failed with a compile error at byte p
#   (2, p)  Stage1 and Stage2 ok; Stage3 failed with a compile error at byte p
#   (3, 0)  Stage2 and Stage3 both produced, but not a validated, byte-identical
#           self-hosted success (byte mismatch, failed/incomplete validation,
#           or an inconsistent overall/self_hosted status)
#   (4, 0)  Stage1/2/3 all ok and validated, Stage2 == Stage3 byte-for-byte,
#           overall_status == "success", self_hosted == true
#
# Lexicographic comparison means a larger reached stage is progress, and within
# a failing stage a later failure byte is progress.  A host error / missing
# binary ranks (1, 0) or (2, 0), so it is always a regression.  A Stage2 or
# Stage3 failure, a byte mismatch, or an unvalidated artifact all rank below
# the success floor.
#
# Draft 09 final baseline (2026-12-23, main 800ca95): the fool-compiled
# compiler is self-hosted.  Stage1 = C0(S) compiles S; Stage2 = Stage1(S) and
# Stage3 = Stage2(S) both produce the same 29910-byte compiler Wasm
# (sha256 5ef455c0cf1797192ab0f1b6afec815e6e45a2d17f834803f33434061cacae4c),
# overall_status "success", self_hosted true, exit code 0.  The document probe
# still fails (host document mode compiles each declaration separately) while
# the single-module artifact succeeds; that is recorded, not counted as a
# Stage2 failure.  The historical stops at bytes 632 / 592 / 1117 / 1131 are no
# longer the expectation: any regression below this floor must fail.
REQUIRED_PROGRESS = (4, 0)
# Human-readable note recorded next to the floor; update together with it.
REQUIRED_PROGRESS_NOTE = (
    "Stage1/2/3 ok and validated; Stage2 == Stage3 byte-for-byte; "
    "overall success and self_hosted true"
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _progress(manifest: dict) -> tuple[int, int]:
    s1 = manifest["stages"]["stage1"]
    if s1["status"] != "ok":
        return (0, 0)
    s2 = manifest["stages"]["stage2"]
    if s2["status"] != "ok":
        failure = s2.get("first_failure") or {}
        position = failure.get("position")
        return (1, position if isinstance(position, int) and not isinstance(position, bool) else 0)
    s3 = manifest["stages"]["stage3"]
    if s3["status"] != "ok":
        failure = s3.get("first_failure") or {}
        position = failure.get("position")
        return (2, position if isinstance(position, int) and not isinstance(position, bool) else 0)
    comparison = manifest.get("comparison") or {}
    validations = [
        (st.get("artifact") or {}).get("wasm_validate", {}).get("status")
        for st in (s1, s2, s3)
    ]
    if (
        comparison.get("status") == "identical"
        and manifest.get("overall_status") == "success"
        and manifest.get("self_hosted") is True
        and len(validations) == 3
        and all(status == "ok" for status in validations)
    ):
        return (4, 0)
    return (3, 0)


def _describe_progress(manifest: dict) -> str:
    parts = []
    for name in ("stage1", "stage2", "stage3"):
        st = manifest["stages"][name]
        text = st["status"]
        failure = st.get("first_failure")
        if failure and "position" in failure:
            text += " at byte %s (`%s`)" % (failure["position"], failure.get("snippet", ""))
        elif failure:
            text += " (%s)" % failure.get("kind", "unknown")
        parts.append("%s=%s" % (name, text))
    return "; ".join(parts)


class StageRunner(unittest.TestCase):
    """The real compiler, run once through the reproduction runner."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="fool-stage-test-")
        cls.out = Path(cls._tmp.name) / "run"
        cls.manifest = stage.run_stages(cls.out)
        cls.on_disk = json.loads((cls.out / "manifest.json").read_text(encoding="utf-8"))
        cls.source = bootstrap.compiler_source()
        cls.source_bytes = cls.source.encode("utf-8")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    # -- shared consistency checks -------------------------------------
    def _assert_genuine_compile_failure(self, failure: dict, source: str) -> None:
        self.assertIsInstance(failure, dict)
        self.assertEqual(failure.get("kind"), "compile_error", failure)
        error = failure["error"]
        self.assertIn(error, stage.ERROR_NAMES)
        self.assertEqual(failure["error_name"], stage.ERROR_NAMES[error])
        position = failure["position"]
        self.assertIsInstance(position, int)
        self.assertNotIsInstance(position, bool)
        self.assertGreaterEqual(position, 0)
        self.assertLessEqual(position, len(source.encode("utf-8")))
        info = stage._line_info(source, position)
        for key, value in info.items():
            self.assertEqual(failure[key], value, key)
        self.assertTrue(failure["snippet"])
        function = stage._enclosing_function(source, position)
        if function is not None:
            self.assertEqual(failure.get("enclosing_function"), function)

    # -- source metadata and environment --------------------------------
    def test_manifest_matches_disk_and_records_commands_hashes(self) -> None:
        manifest = self.manifest
        self.assertEqual(self.on_disk, manifest)
        self.assertEqual(manifest["schema"], "fool-stage-manifest/1")
        self.assertTrue((self.out / "report.md").is_file())
        self.assertEqual(manifest["output_dir"], str(self.out.resolve()))

        source_bytes = self.source_bytes
        self.assertEqual(manifest["source"]["S"]["sha256"], _sha256(source_bytes))
        self.assertEqual(manifest["source"]["S"]["bytes"], len(source_bytes))
        self.assertEqual(manifest["source"]["S"]["lines"], len(self.source.splitlines()))
        rules_bytes = (ROOT / "language" / "v1.fool").read_bytes()
        self.assertEqual(manifest["source"]["rules"]["path"], "language/v1.fool")
        self.assertEqual(manifest["source"]["rules"]["sha256"], _sha256(rules_bytes))
        for name in ("lexer.fool", "parser.fool", "wasm.fool"):
            info = manifest["source"]["components"][name]
            self.assertEqual(info["sha256"], _sha256((ROOT / "bootstrap" / name).read_bytes()))
            self.assertEqual(info["bytes"], len((ROOT / "bootstrap" / name).read_bytes()))

        env = manifest["environment"]
        self.assertEqual(env["host_mjs"]["sha256"], _sha256((ROOT / "bootstrap" / "host.mjs").read_bytes()))
        self.assertTrue(env["node"]["version"])
        self.assertTrue(env["wasm_validate"]["version"])
        self.assertTrue(env["moon"]["version"])
        self.assertIsNotNone(env["c0_executable"])
        self.assertEqual(len(env["c0_executable"]["sha256"]), 64)

    def test_stage1_is_produced_and_its_smoke_compiles(self) -> None:
        s1 = self.manifest["stages"]["stage1"]
        self.assertEqual(s1["status"], "ok", s1.get("first_failure"))
        self.assertEqual(s1["formula"], "C0(S)")
        self.assertEqual(s1["command"]["argv_template"][1], "<S>")
        self.assertEqual(s1["command"]["placeholder"]["<S>"]["sha256"], _sha256(self.source_bytes))
        self.assertEqual(s1["input"]["sha256"], _sha256(self.source_bytes))
        self.assertIsNone(s1["first_failure"])
        self.assertEqual(s1["artifact"]["path"], "stage1/stage1.wasm")
        artifact = (self.out / "stage1" / "stage1.wasm").read_bytes()
        self.assertEqual(s1["artifact"]["sha256"], _sha256(artifact))
        self.assertEqual(s1["artifact"]["bytes"], len(artifact))
        self.assertEqual(s1["artifact"]["wasm_validate"]["status"], "ok")
        self.assertEqual(s1["smoke"]["ok"], True)
        self.assertEqual(s1["smoke"]["values"], [4])

    def test_stage2_attempts_are_real_and_manifest_is_consistent(self) -> None:
        s1 = self.manifest["stages"]["stage1"]
        s2 = self.manifest["stages"]["stage2"]
        self.assertEqual(s1["status"], "ok")
        self.assertEqual(s2["formula"], "Stage1(S)")
        self.assertEqual(s2["producer"], "stage1")
        self.assertEqual(s2["compiler_wasm"]["path"], "stage1/stage1.wasm")
        self.assertEqual(s2["compiler_wasm"]["sha256"], s1["artifact"]["sha256"])
        self.assertEqual(s2["input"]["sha256"], _sha256(self.source_bytes))
        self.assertEqual([a["mode"] for a in s2["attempts"]], ["document", "single_module"])

        for attempt, document in zip(s2["attempts"], (True, False), strict=True):
            command = attempt["command"]
            self.assertEqual(command["argv"], ["node", "bootstrap/host.mjs"])
            self.assertEqual(command["cwd"], ".")
            self.assertEqual(command["stdin"]["cases"][0]["document"], document)
            self.assertEqual(command["stdin"]["cases"][0]["xs"], [])
            self.assertIn("no CPU IR", command["note"])
            self.assertEqual(attempt["input"]["source_sha256"], _sha256(self.source_bytes))
            self.assertNotIn("ir", command["stdin"])
            self.assertIn(attempt["status"], ("ok", "failed"))
            if attempt["status"] == "failed":
                self._assert_genuine_compile_failure(attempt["failure"], self.source)

        document_attempt, single_attempt = s2["attempts"]

        # The document attempt never yields the single compiler artifact.
        if document_attempt["status"] == "ok":
            self.assertIn("modules", document_attempt)
            self.assertNotIn("artifact", document_attempt)
            self.assertIn("not used as the Stage artifact", document_attempt["note"])
        if single_attempt["status"] == "ok":
            artifact = single_attempt["artifact"]
            self.assertEqual(artifact["path"], "stage2/stage2.wasm")
            on_disk = (self.out / "stage2" / "stage2.wasm").read_bytes()
            self.assertEqual(artifact["sha256"], _sha256(on_disk))
            self.assertEqual(artifact["bytes"], len(on_disk))
            self.assertEqual(artifact["wasm_validate"]["status"], "ok")

        # Status and first_failure follow from the two attempts.
        if single_attempt["status"] == "ok":
            if s2["status"] == "ok":
                self.assertIsNone(s2["first_failure"])
                self.assertEqual(s2["artifact"], single_attempt["artifact"])
            else:
                self.assertEqual(s2["status"], "failed")
                self.assertIsNone(s2["artifact"])
                self.assertEqual(s2["first_failure"]["kind"], "smoke_mismatch")
                self.assertFalse(s2["first_failure"]["smoke"]["ok"])
        else:
            self.assertEqual(s2["status"], "failed")
            expected = (
                document_attempt["failure"]
                if document_attempt["status"] == "failed"
                else single_attempt["failure"]
            )
            self.assertEqual(s2["first_failure"], expected)
            self.assertIsNone(s2["artifact"])
            self.assertFalse((self.out / "stage2" / "stage2.wasm").exists())

        # Partial document modules recorded before a failure match disk.
        for partial in s2.get("partial_modules", []):
            path = self.out / partial["path"]
            self.assertTrue(path.is_file(), partial["path"])
            self.assertEqual(_sha256(path.read_bytes()), partial["sha256"])
            self.assertEqual(len(path.read_bytes()), partial["bytes"])
            self.assertEqual(partial["wasm_validate"]["status"], "ok")

    def test_stage3_and_comparison_never_claim_unearned_success(self) -> None:
        manifest = self.manifest
        s1, s2, s3 = (manifest["stages"][name] for name in ("stage1", "stage2", "stage3"))
        comparison = manifest["comparison"]
        self.assertIn(s3["status"], ("ok", "failed", "not_run"))
        self.assertIn(comparison["status"], ("identical", "different", "not_run"))

        if s1["status"] != "ok":
            self.assertEqual(manifest["overall_status"], "failed_at_stage1")
            self.assertEqual(s2["status"], "not_run")
            self.assertEqual(s3["status"], "not_run")
            self.assertEqual(comparison["status"], "not_run")
        elif s2["status"] != "ok":
            self.assertEqual(manifest["overall_status"], "failed_at_stage2")
            # A known Stage2 failure is never reported as success.
            self.assertEqual(s3["status"], "not_run")
            self.assertIsNone(s3["artifact"])
            self.assertIsNone(s3["first_failure"])
            self.assertIsNone(s2["artifact"])
            self.assertEqual(list((self.out / "stage3").iterdir()), [])
            failure = s2["first_failure"]
            self.assertIsNotNone(failure)
            self.assertEqual(manifest["first_failure"], failure)
            self.assertEqual(comparison["status"], "not_run")
            self.assertIsNone(manifest["first_byte_mismatch"])
            if "position" in failure:
                self.assertIn("byte %d" % failure["position"], s3["reason"])
                self.assertIn("Stage2 failed", s3["reason"])
                self.assertIn(failure["snippet"], s3["reason"])
        elif s3["status"] != "ok":
            self.assertEqual(manifest["overall_status"], "failed_at_stage3")
            self.assertIsNone(s3["artifact"])
            self.assertFalse((self.out / "stage3" / "stage3.wasm").exists())
            self.assertIsNotNone(s3["first_failure"])
            self.assertEqual(manifest["first_failure"], s3["first_failure"])
            self.assertEqual(comparison["status"], "not_run")
            self.assertIsNone(manifest["first_byte_mismatch"])
        else:
            # Both compiler artifacts exist: the comparison is real.
            self.assertIn(comparison["status"], ("identical", "different"))
            self.assertIn(manifest["overall_status"], ("success", "stage2_stage3_mismatch", "validation_failed", "validation_incomplete"))
            if comparison["status"] == "identical":
                self.assertEqual(manifest["first_byte_mismatch"], None)
                self.assertEqual(comparison["sha256"], s3["artifact"]["sha256"])
            else:
                self.assertEqual(manifest["overall_status"], "stage2_stage3_mismatch")
                self.assertEqual(manifest["first_byte_mismatch"], comparison["first_difference"])

        self.assertEqual(manifest["self_hosted"], manifest["overall_status"] == "success")
        if any(st["status"] == "failed" for st in (s1, s2, s3)):
            self.assertNotEqual(manifest["overall_status"], "success")
            self.assertIs(manifest["self_hosted"], False)

        report = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertIn("overall_status: **%s**" % manifest["overall_status"], report)
        self.assertIn("self_hosted: **%s**" % str(manifest["self_hosted"]).lower(), report)
        self.assertIn("Stage3 = Stage2(S)", report)
        if s3["status"] == "not_run":
            self.assertIn("status: **not_run**", report)
            self.assertIn(s3["reason"], report)
        failure = manifest.get("first_failure")
        if failure and "position" in failure:
            self.assertIn("position=%d" % failure["position"], report)
            self.assertIn("`%s`" % failure["snippet"], report)

    def test_real_compiler_meets_or_exceeds_progress_floor(self) -> None:
        manifest = self.manifest
        progress = _progress(manifest)
        self.assertGreaterEqual(
            progress,
            REQUIRED_PROGRESS,
            "real compiler regressed below the recorded floor %r (%s): %s"
            % (REQUIRED_PROGRESS, REQUIRED_PROGRESS_NOTE, _describe_progress(manifest)),
        )
        # The floor is full self-hosted success: a Stage2/Stage3 regression, a
        # byte mismatch, a failed validation or a false self_hosted claim all
        # rank below it and fail above.
        s1, s2, s3 = (manifest["stages"][name] for name in ("stage1", "stage2", "stage3"))
        self.assertEqual(progress, (4, 0))
        self.assertEqual(s1["status"], "ok")
        self.assertEqual(s2["status"], "ok", _describe_progress(manifest))
        self.assertEqual(s3["status"], "ok", _describe_progress(manifest))
        self.assertIsNone(manifest["first_failure"])
        self.assertEqual(manifest["overall_status"], "success")
        self.assertIs(manifest["self_hosted"], True)
        self.assertEqual(manifest["comparison"]["status"], "identical")
        self.assertIsNone(manifest["first_byte_mismatch"])
        for name in ("stage1", "stage2", "stage3"):
            st = manifest["stages"][name]
            self.assertEqual(st["artifact"]["wasm_validate"]["status"], "ok", name)
            on_disk = (self.out / st["artifact"]["path"]).read_bytes()
            self.assertEqual(st["artifact"]["sha256"], _sha256(on_disk), name)
        stage2_bytes = (self.out / "stage2" / "stage2.wasm").read_bytes()
        stage3_bytes = (self.out / "stage3" / "stage3.wasm").read_bytes()
        self.assertEqual(stage2_bytes, stage3_bytes, "Stage2 and Stage3 compiler artifacts must be byte-identical")
        self.assertEqual(manifest["comparison"]["bytes"], len(stage2_bytes))
        self.assertEqual(manifest["comparison"]["sha256"], _sha256(stage2_bytes))
        self.assertEqual(s2["artifact"]["sha256"], s3["artifact"]["sha256"])
        self.assertEqual(s2["artifact"]["bytes"], s3["artifact"]["bytes"])
        report = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertIn("overall_status: **success**", report)
        self.assertIn("self_hosted: **true**", report)
        self.assertIn("status: **identical**", report)
        # Independent of the tuple: if a later compiler regresses into a failed
        # Stage2/Stage3, the failure must at least be a genuine compile error
        # with a position, not a host crash or missing binary.
        for name, rank in (("stage2", 1), ("stage3", 2)):
            st = manifest["stages"][name]
            if st["status"] == "failed" and progress[0] == rank:
                self._assert_genuine_compile_failure(st["first_failure"], self.source)

    def test_stage_directories_are_separate_and_output_is_outside_repo(self) -> None:
        s2 = self.manifest["stages"]["stage2"]
        s3 = self.manifest["stages"]["stage3"]
        for name in ("stage1", "stage2", "stage3"):
            self.assertTrue((self.out / name).is_dir())
        self.assertEqual(sorted(p.name for p in (self.out / "stage1").iterdir()), ["stage1.wasm"])
        # The directory content follows each attempt, independently of whether
        # the single-module attempt made the stage ok: when Stage2/3 succeed
        # while the document probe fails, both `stageN.wasm` and the probe's
        # `partial_document` evidence are present.
        expected_stage2 = set()
        if s2["status"] == "ok":
            expected_stage2.add("stage2.wasm")
        doc2 = s2["attempts"][0]
        if doc2["status"] == "ok":
            expected_stage2.add("document_modules")
        elif doc2.get("partial_modules"):
            expected_stage2.add("partial_document")
        self.assertEqual({p.name for p in (self.out / "stage2").iterdir()}, expected_stage2)
        if s3["status"] == "not_run":
            self.assertEqual(list((self.out / "stage3").iterdir()), [])
        else:
            expected_stage3 = set()
            if s3["status"] == "ok":
                expected_stage3.add("stage3.wasm")
            doc3 = s3["attempts"][0]
            if doc3["status"] == "ok":
                expected_stage3.add("document_modules")
            elif doc3.get("partial_modules"):
                expected_stage3.add("partial_document")
            self.assertEqual({p.name for p in (self.out / "stage3").iterdir()}, expected_stage3)
        # Every partial module recorded for a failed document probe is on disk
        # under the stage that produced it (Stage2 and, when reached, Stage3).
        for stage_name in ("stage2", "stage3"):
            st = self.manifest["stages"][stage_name]
            if st["status"] == "not_run":
                continue
            doc_attempt = st["attempts"][0]
            recorded = st.get("partial_modules") or doc_attempt.get("partial_modules") or []
            for partial in recorded:
                path = self.out / partial["path"]
                self.assertTrue(path.is_file(), partial["path"])
                self.assertEqual(path.parent.relative_to(self.out), Path(stage_name) / "partial_document")
                self.assertEqual(_sha256(path.read_bytes()), partial["sha256"])
                self.assertEqual(len(path.read_bytes()), partial["bytes"])
                self.assertEqual(partial["wasm_validate"]["status"], "ok")

        resolved_out = self.out.resolve()
        resolved_root = ROOT.resolve()
        self.assertNotEqual(resolved_out, resolved_root)
        self.assertNotIn(resolved_root, resolved_out.parents)
        with self.assertRaises(ValueError):
            stage.run_stages(self.out)
        with self.assertRaises(ValueError):
            stage.run_stages(ROOT / "logs" / "stage-runner-must-not-write-here")
        self.assertFalse((ROOT / "logs" / "stage-runner-must-not-write-here").exists())

    def test_cli_default_temp_output_and_exit_code_follows_overall_status(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "bootstrap.stage", "--json"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        # The CLI contract is: 0 only for overall success, 1 for a recorded
        # failure, 2 for a runner error.  It is not pinned to any one value.
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        manifest = json.loads(proc.stdout)
        out = Path(manifest["output_dir"])
        self.addCleanup(shutil.rmtree, out, ignore_errors=True)
        resolved_out = out.resolve()
        resolved_root = ROOT.resolve()
        self.assertNotIn(resolved_root, resolved_out.parents)
        self.assertTrue(resolved_out.is_relative_to(Path(tempfile.gettempdir()).resolve()))
        self.assertTrue((out / "manifest.json").is_file())
        self.assertTrue((out / "report.md").is_file())
        self.assertEqual(json.loads((out / "manifest.json").read_text(encoding="utf-8")), manifest)
        # The contract stays "0 iff success, 1 for a recorded failure"; the
        # achieved baseline is full success, so the real CLI must exit 0.
        self.assertEqual(proc.returncode, 0 if manifest["overall_status"] == "success" else 1)
        self.assertEqual(manifest["self_hosted"], manifest["overall_status"] == "success")
        self.assertGreaterEqual(_progress(manifest), REQUIRED_PROGRESS, _describe_progress(manifest))
        self.assertEqual(manifest["overall_status"], "success")
        self.assertIs(manifest["self_hosted"], True)
        self.assertEqual(manifest["comparison"]["status"], "identical")
        self.assertEqual(proc.returncode, 0, proc.stderr)


# ---------------------------------------------------------------------------
# Runner behaviour on fixed inputs and test doubles
# ---------------------------------------------------------------------------

# A small fixed compiler source so failure positions and snippets are stable
# and independent of the evolving real S.
FIXED_SOURCE = "fn f(x: u32) -> u32 {\n  return x + 1\n}\n"
FIXED_STAGE2_POS = FIXED_SOURCE.index("return")  # line 2, column 3
FIXED_STAGE3_POS = FIXED_SOURCE.index("x + 1")   # line 2, column 10
FIXED_STAGE1 = b"\x00asm\x01\x00\x00\x00-fixed-stage1"
FIXED_COMPILER_A = b"\x00asm\x01\x00\x00\x00-fixed-compiler-A"
FIXED_COMPILER_B = b"\x00asm\x01\x00\x00\x00-fixed-compiler-B"
FIXED_PARTIAL = b"\x00asm\x01\x00\x00\x00-fixed-partial"
VALIDATE_OK = {"tool": "wasm-validate", "status": "ok", "exit_code": 0}


def _run_stages_with_double(out: Path, answers: dict, source: str = FIXED_SOURCE) -> dict:
    """Run ``stage.run_stages`` with a scripted host and fixed compiler inputs.

    ``answers`` maps ``(wasm_bytes, mode)`` to the single answer dict the fake
    host returns for that compiler Wasm, where mode is ``smoke``, ``document``
    or ``single_module``.  An unexpected host call fails the test.
    """

    def fake_run_host(wasm: bytes, cases: list) -> list:
        case = cases[0]
        if "document" not in case:
            mode = "smoke"
        else:
            mode = "document" if case["document"] else "single_module"
        key = (bytes(wasm), mode)
        if key not in answers:
            raise AssertionError("unexpected host call: mode=%s wasm=%r" % (mode, bytes(wasm)))
        answer = answers[key]
        if isinstance(answer, Exception):
            raise answer
        return [answer]

    with mock.patch.object(stage, "run_host", fake_run_host), \
            mock.patch.object(stage, "_node_executable", lambda: "/bin/true"), \
            mock.patch.object(stage, "load_rules", lambda rules=None: None), \
            mock.patch.object(stage, "compile_v0", lambda text: FIXED_STAGE1), \
            mock.patch.object(stage, "_validate_wasm", lambda path: dict(VALIDATE_OK)), \
            mock.patch.object(stage.bootstrap, "compiler_source", lambda rules=None: source):
        return stage.run_stages(out)


class StageRunnerDoubles(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="fool-stage-double-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def _out(self, name: str) -> Path:
        return self.base / name

    def _stage2_failure_answers(self) -> dict:
        return {
            (FIXED_STAGE1, "smoke"): {"values": [4]},
            (FIXED_STAGE1, "document"): {
                "error": 1,
                "position": FIXED_STAGE2_POS,
                "modules": {"op_rows": FIXED_PARTIAL},
            },
            (FIXED_STAGE1, "single_module"): {"error": 1, "position": FIXED_STAGE3_POS},
        }

    def test_double_stage2_failure_is_reported_and_stage3_not_run(self) -> None:
        out = self._out("stage2-failure")
        manifest = _run_stages_with_double(out, self._stage2_failure_answers())

        self.assertEqual(manifest["overall_status"], "failed_at_stage2")
        self.assertIs(manifest["self_hosted"], False)
        self.assertEqual(manifest["source"]["S"]["sha256"], _sha256(FIXED_SOURCE.encode("utf-8")))
        s1, s2, s3 = (manifest["stages"][name] for name in ("stage1", "stage2", "stage3"))
        self.assertEqual(s1["status"], "ok")
        self.assertEqual(s1["smoke"]["values"], [4])

        # Document failure wins for first_failure; the single-module failure is kept too.
        self.assertEqual(s2["status"], "failed")
        document, single = s2["attempts"]
        self.assertEqual(document["status"], "failed")
        self.assertEqual(single["status"], "failed")
        failure = s2["first_failure"]
        self.assertEqual(failure["kind"], "compile_error")
        self.assertEqual(failure["error_name"], "syntax")
        self.assertEqual(failure["position"], FIXED_STAGE2_POS)
        self.assertEqual(failure["line"], 2)
        self.assertEqual(failure["column"], 3)
        self.assertEqual(failure["byte_column"], 2)
        self.assertEqual(failure["snippet"], "return x + 1")
        self.assertEqual(failure["enclosing_function"], "f")
        self.assertEqual(manifest["first_failure"], failure)
        self.assertEqual(single["failure"]["position"], FIXED_STAGE3_POS)
        self.assertEqual(single["failure"]["line"], 2)
        self.assertEqual(single["failure"]["column"], 10)
        self.assertIsNone(s2["artifact"])
        self.assertFalse((out / "stage2" / "stage2.wasm").exists())

        # The partial document module is recorded as evidence and matches disk.
        partials = s2["partial_modules"]
        self.assertEqual([p["name"] for p in partials], ["op_rows"])
        partial = partials[0]
        self.assertEqual(partial["bytes"], len(FIXED_PARTIAL))
        self.assertEqual(partial["sha256"], _sha256(FIXED_PARTIAL))
        self.assertEqual(partial["wasm_validate"]["status"], "ok")
        path = out / partial["path"]
        self.assertEqual(path.relative_to(out), Path("stage2/partial_document/op_rows.wasm"))
        self.assertEqual(path.read_bytes(), FIXED_PARTIAL)

        # Stage3 is not run and the failure is never counted as success.
        self.assertEqual(s3["status"], "not_run")
        self.assertIsNone(s3["artifact"])
        self.assertIsNone(s3["first_failure"])
        self.assertIn("Stage2 compiler artifact was not produced", s3["reason"])
        self.assertIn("byte %d" % FIXED_STAGE2_POS, s3["reason"])
        self.assertIn("`return x + 1`", s3["reason"])
        self.assertEqual(manifest["comparison"]["status"], "not_run")
        self.assertIsNone(manifest["first_byte_mismatch"])
        self.assertEqual(list((out / "stage3").iterdir()), [])

        report = (out / "report.md").read_text(encoding="utf-8")
        self.assertIn("overall_status: **failed_at_stage2**", report)
        self.assertIn("self_hosted: **false**", report)
        self.assertIn("position=%d" % FIXED_STAGE2_POS, report)
        self.assertIn("`return x + 1`", report)
        self.assertIn("Stage3 = Stage2(S)", report)
        self.assertIn("status: **not_run**", report)
        self.assertIn("Stage2 failed at byte %d (`return x + 1`)" % FIXED_STAGE2_POS, report)
        self.assertEqual(json.loads((out / "manifest.json").read_text(encoding="utf-8")), manifest)
        # A Stage2 regression ranks below the self-hosted success floor.
        self.assertEqual(_progress(manifest), (1, FIXED_STAGE2_POS))
        self.assertLess(_progress(manifest), REQUIRED_PROGRESS)

    def test_double_stage3_failure_reports_failed_at_stage3(self) -> None:
        answers = {
            (FIXED_STAGE1, "smoke"): {"values": [4]},
            (FIXED_STAGE1, "document"): {"modules": {"f": FIXED_PARTIAL}},
            (FIXED_STAGE1, "single_module"): {"binary": FIXED_COMPILER_A},
            (FIXED_COMPILER_A, "smoke"): {"values": [4]},
            (FIXED_COMPILER_A, "document"): {"modules": {"f": FIXED_PARTIAL}},
            (FIXED_COMPILER_A, "single_module"): {"error": 2, "position": FIXED_STAGE3_POS},
        }
        out = self._out("stage3-failure")
        manifest = _run_stages_with_double(out, answers)
        s2, s3 = manifest["stages"]["stage2"], manifest["stages"]["stage3"]
        self.assertEqual(s2["status"], "ok")
        self.assertIsNone(s2["first_failure"])
        self.assertEqual(s2["attempts"][1]["artifact"]["sha256"], _sha256(FIXED_COMPILER_A))
        self.assertEqual(s3["status"], "failed")
        self.assertIsNone(s3["artifact"])
        failure = s3["first_failure"]
        self.assertEqual(failure["kind"], "compile_error")
        self.assertEqual(failure["error_name"], "type")
        self.assertEqual(failure["position"], FIXED_STAGE3_POS)
        self.assertEqual(failure["snippet"], "return x + 1")
        self.assertEqual(manifest["overall_status"], "failed_at_stage3")
        self.assertIs(manifest["self_hosted"], False)
        self.assertEqual(manifest["first_failure"], failure)
        self.assertEqual(manifest["comparison"]["status"], "not_run")
        self.assertIsNone(manifest["first_byte_mismatch"])
        self.assertFalse((out / "stage3" / "stage3.wasm").exists())
        report = (out / "report.md").read_text(encoding="utf-8")
        self.assertIn("overall_status: **failed_at_stage3**", report)
        self.assertIn("self_hosted: **false**", report)
        # A Stage3 regression ranks below the self-hosted success floor.
        self.assertEqual(_progress(manifest), (2, FIXED_STAGE3_POS))
        self.assertLess(_progress(manifest), REQUIRED_PROGRESS)

    def test_double_stage2_document_probe_failure_still_allows_single_module_artifact(self) -> None:
        # Mirrors the real Draft 09 state: the document probe fails (and leaves
        # partial modules) while the single-module artifact succeeds for both
        # Stage2 and Stage3.
        answers = {
            (FIXED_STAGE1, "smoke"): {"values": [4]},
            (FIXED_STAGE1, "document"): {
                "error": 1,
                "position": FIXED_STAGE2_POS,
                "modules": {"op_rows": FIXED_PARTIAL, "op_at": FIXED_PARTIAL},
            },
            (FIXED_STAGE1, "single_module"): {"binary": FIXED_COMPILER_A},
            (FIXED_COMPILER_A, "document"): {
                "error": 1,
                "position": FIXED_STAGE2_POS,
                "modules": {"op_rows": FIXED_PARTIAL, "op_at": FIXED_PARTIAL},
            },
            (FIXED_COMPILER_A, "single_module"): {"binary": FIXED_COMPILER_A},
            (FIXED_COMPILER_A, "smoke"): {"values": [4]},
        }
        out = self._out("document-probe-fails")
        manifest = _run_stages_with_double(out, answers)
        s2 = manifest["stages"]["stage2"]
        s3 = manifest["stages"]["stage3"]
        self.assertEqual(s2["status"], "ok")
        self.assertIsNone(s2["first_failure"])
        self.assertIn("document probe failed", s2["note"])
        self.assertEqual(s2["attempts"][0]["status"], "failed")
        self.assertEqual(s2["attempts"][1]["status"], "ok")
        self.assertEqual([p["name"] for p in s2["partial_modules"]], ["op_rows", "op_at"])
        self.assertEqual(s3["status"], "ok")
        self.assertIn("document probe failed", s3["note"])
        self.assertEqual([p["name"] for p in s3["attempts"][0]["partial_modules"]], ["op_rows", "op_at"])
        self.assertEqual(manifest["overall_status"], "success")
        self.assertIs(manifest["self_hosted"], True)
        self.assertEqual(manifest["comparison"]["status"], "identical")
        # The stage directories hold both the single-module artifact and the
        # document probe's partial evidence; the old expectation only allowed
        # partial_document when the stage itself failed.
        for name in ("stage2", "stage3"):
            self.assertEqual({p.name for p in (out / name).iterdir()}, {f"{name}.wasm", "partial_document"})
            self.assertEqual(
                sorted(p.name for p in (out / name / "partial_document").iterdir()),
                ["op_at.wasm", "op_rows.wasm"],
            )
        self.assertEqual(_progress(manifest), (4, 0))
        self.assertGreaterEqual(_progress(manifest), REQUIRED_PROGRESS)

    def test_double_byte_mismatch_is_not_self_hosted(self) -> None:
        answers = {
            (FIXED_STAGE1, "smoke"): {"values": [4]},
            (FIXED_STAGE1, "document"): {"modules": {"f": FIXED_PARTIAL}},
            (FIXED_STAGE1, "single_module"): {"binary": FIXED_COMPILER_A},
            (FIXED_COMPILER_A, "smoke"): {"values": [4]},
            (FIXED_COMPILER_A, "document"): {"modules": {"f": FIXED_PARTIAL}},
            (FIXED_COMPILER_A, "single_module"): {"binary": FIXED_COMPILER_B},
            (FIXED_COMPILER_B, "smoke"): {"values": [4]},
        }
        out = self._out("mismatch")
        manifest = _run_stages_with_double(out, answers)
        self.assertEqual(manifest["overall_status"], "stage2_stage3_mismatch")
        self.assertIs(manifest["self_hosted"], False)
        comparison = manifest["comparison"]
        self.assertEqual(comparison["status"], "different")
        offset = next(i for i in range(len(FIXED_COMPILER_A)) if FIXED_COMPILER_A[i] != FIXED_COMPILER_B[i])
        self.assertEqual(comparison["first_difference"], {
            "offset": offset,
            "stage2_byte": FIXED_COMPILER_A[offset],
            "stage3_byte": FIXED_COMPILER_B[offset],
        })
        self.assertEqual(manifest["first_byte_mismatch"], comparison["first_difference"])
        self.assertIsNone(manifest["first_failure"])
        # Both stages produced an artifact, but a byte mismatch is not success:
        # rank (3, 0) is below the (4, 0) self-hosted floor.
        self.assertEqual(_progress(manifest), (3, 0))
        self.assertLess(_progress(manifest), REQUIRED_PROGRESS)

    def test_double_success_only_when_stage2_and_stage3_are_identical(self) -> None:
        answers = {
            (FIXED_STAGE1, "smoke"): {"values": [4]},
            (FIXED_STAGE1, "document"): {"modules": {"f": FIXED_PARTIAL}},
            (FIXED_STAGE1, "single_module"): {"binary": FIXED_COMPILER_A},
            (FIXED_COMPILER_A, "document"): {"modules": {"f": FIXED_PARTIAL}},
            (FIXED_COMPILER_A, "single_module"): {"binary": FIXED_COMPILER_A},
            (FIXED_COMPILER_A, "smoke"): {"values": [4]},
        }
        out = self._out("success")
        manifest = _run_stages_with_double(out, answers)
        self.assertEqual(manifest["overall_status"], "success")
        self.assertIs(manifest["self_hosted"], True)
        self.assertIsNone(manifest["first_failure"])
        self.assertIsNone(manifest["first_byte_mismatch"])
        comparison = manifest["comparison"]
        self.assertEqual(comparison["status"], "identical")
        self.assertEqual(comparison["sha256"], _sha256(FIXED_COMPILER_A))
        self.assertEqual(comparison["bytes"], len(FIXED_COMPILER_A))
        for name in ("stage2", "stage3"):
            artifact = manifest["stages"][name]["artifact"]
            self.assertEqual(artifact["sha256"], _sha256(FIXED_COMPILER_A))
            self.assertEqual((out / artifact["path"]).read_bytes(), FIXED_COMPILER_A)
        report = (out / "report.md").read_text(encoding="utf-8")
        self.assertIn("overall_status: **success**", report)
        self.assertIn("self_hosted: **true**", report)
        self.assertEqual(_progress(manifest), (4, 0))
        self.assertGreaterEqual(_progress(manifest), REQUIRED_PROGRESS)

    def test_progress_floor_rejects_stage2_stage3_regressions_and_byte_mismatch(self) -> None:
        """The floor is the achieved self-hosted success; anything less is below it."""

        def artifact(name: str, validate: str = "ok") -> dict:
            return {"path": f"{name}/{name}.wasm", "wasm_validate": {"status": validate}}

        def success_manifest() -> dict:
            return {
                "overall_status": "success",
                "self_hosted": True,
                "stages": {
                    "stage1": {"status": "ok", "artifact": artifact("stage1"), "first_failure": None},
                    "stage2": {"status": "ok", "artifact": artifact("stage2"), "first_failure": None},
                    "stage3": {"status": "ok", "artifact": artifact("stage3"), "first_failure": None},
                },
                "comparison": {"status": "identical"},
            }

        baseline = success_manifest()
        self.assertEqual(_progress(baseline), (4, 0))
        self.assertGreaterEqual(_progress(baseline), REQUIRED_PROGRESS)
        self.assertEqual(REQUIRED_PROGRESS, (4, 0))

        regressions = {}
        # Stage2 regressed to a compile error (even the old byte 1131 stop).
        m = success_manifest()
        m["overall_status"] = "failed_at_stage2"
        m["self_hosted"] = False
        m["stages"]["stage2"] = {"status": "failed", "artifact": None, "first_failure": {"position": 1131}}
        m["stages"]["stage3"] = {"status": "not_run", "artifact": None, "first_failure": None}
        m["comparison"] = {"status": "not_run"}
        regressions["stage2_failed_at_1131"] = (m, (1, 1131))
        # Stage2 not produced because Stage1 regressed.
        m = success_manifest()
        m["overall_status"] = "failed_at_stage1"
        m["self_hosted"] = False
        m["stages"]["stage1"] = {"status": "failed", "artifact": None, "first_failure": {"kind": "c0_compile_error"}}
        m["stages"]["stage2"] = {"status": "not_run", "artifact": None, "first_failure": None}
        m["stages"]["stage3"] = {"status": "not_run", "artifact": None, "first_failure": None}
        m["comparison"] = {"status": "not_run"}
        regressions["stage1_failed"] = (m, (0, 0))
        # Stage3 regressed to a compile error after Stage2 succeeded.
        m = success_manifest()
        m["overall_status"] = "failed_at_stage3"
        m["self_hosted"] = False
        m["stages"]["stage3"] = {"status": "failed", "artifact": None, "first_failure": {"position": 2000}}
        m["comparison"] = {"status": "not_run"}
        regressions["stage3_failed_at_2000"] = (m, (2, 2000))
        # Both artifacts exist but differ: not self-hosted.
        m = success_manifest()
        m["overall_status"] = "stage2_stage3_mismatch"
        m["self_hosted"] = False
        m["comparison"] = {"status": "different", "first_difference": {"offset": 0}}
        regressions["byte_mismatch"] = (m, (3, 0))
        # Validation failed / incomplete on any artifact.
        m = success_manifest()
        m["overall_status"] = "validation_failed"
        m["self_hosted"] = False
        m["stages"]["stage3"]["artifact"] = artifact("stage3", "failed")
        regressions["validation_failed"] = (m, (3, 0))
        m = success_manifest()
        m["overall_status"] = "validation_incomplete"
        m["self_hosted"] = False
        m["stages"]["stage2"]["artifact"] = artifact("stage2", "not_run")
        regressions["validation_incomplete"] = (m, (3, 0))
        # A false self_hosted claim over a non-success overall status.
        m = success_manifest()
        m["overall_status"] = "validation_incomplete"
        regressions["false_self_hosted"] = (m, (3, 0))
        # Stage3 silently not run although Stage2 succeeded.
        m = success_manifest()
        m["overall_status"] = "failed_at_stage3"
        m["self_hosted"] = False
        m["stages"]["stage3"] = {"status": "not_run", "artifact": None, "first_failure": None}
        m["comparison"] = {"status": "not_run"}
        regressions["stage3_not_run"] = (m, (2, 0))

        for label, (manifest, expected_rank) in regressions.items():
            with self.subTest(regression=label):
                self.assertEqual(_progress(manifest), expected_rank)
                self.assertLess(
                    _progress(manifest),
                    REQUIRED_PROGRESS,
                    "%s must fail the self-hosted success floor" % label,
                )

    def test_double_stage1_smoke_failure_blocks_later_stages(self) -> None:
        answers = {
            (FIXED_STAGE1, "smoke"): {"values": [99]},
        }
        out = self._out("stage1-smoke")
        manifest = _run_stages_with_double(out, answers)
        s1 = manifest["stages"]["stage1"]
        self.assertEqual(s1["status"], "failed")
        self.assertEqual(s1["first_failure"]["kind"], "stage1_smoke_mismatch")
        self.assertEqual(s1["smoke"]["values"], [99])
        self.assertEqual(manifest["overall_status"], "failed_at_stage1")
        self.assertIs(manifest["self_hosted"], False)
        for name in ("stage2", "stage3"):
            self.assertEqual(manifest["stages"][name]["status"], "not_run")
            self.assertIsNone(manifest["stages"][name]["artifact"])
        self.assertEqual(manifest["comparison"]["status"], "not_run")
        self.assertEqual(list((out / "stage2").iterdir()), [])
        self.assertEqual(list((out / "stage3").iterdir()), [])
        self.assertEqual(_progress(manifest), (0, 0))

    def test_double_host_error_and_missing_binary_rank_below_any_compile_failure(self) -> None:
        answers = {
            (FIXED_STAGE1, "smoke"): {"values": [4]},
            (FIXED_STAGE1, "document"): {"modules": {"f": FIXED_PARTIAL}},
            (FIXED_STAGE1, "single_module"): {"binary": b""},
        }
        out = self._out("missing-binary")
        manifest = _run_stages_with_double(out, answers)
        s2 = manifest["stages"]["stage2"]
        self.assertEqual(s2["status"], "failed")
        self.assertEqual(s2["first_failure"]["kind"], "missing_binary")
        self.assertEqual(manifest["overall_status"], "failed_at_stage2")
        self.assertEqual(manifest["stages"]["stage3"]["status"], "not_run")
        self.assertEqual(_progress(manifest), (1, 0))
        self.assertLess(_progress(manifest), REQUIRED_PROGRESS)

    def test_cli_exit_codes_follow_the_manifest_contract(self) -> None:
        cases = [
            ("success", 0, {"overall_status": "success", "self_hosted": True}),
            ("failed_at_stage2", 1, {"overall_status": "failed_at_stage2", "self_hosted": False}),
            ("failed_at_stage3", 1, {"overall_status": "failed_at_stage3", "self_hosted": False}),
            ("stage2_stage3_mismatch", 1, {"overall_status": "stage2_stage3_mismatch", "self_hosted": False}),
            ("validation_incomplete", 1, {"overall_status": "validation_incomplete", "self_hosted": False}),
        ]
        for name, expected_rc, fields in cases:
            with self.subTest(overall_status=name):
                manifest = {"schema": "fool-stage-manifest/1", "output_dir": "/tmp/fool-fixed", **fields}
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(stage, "run_stages", lambda out=None, rules=None, m=manifest: m):
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        rc = stage.main(["--json"])
                self.assertEqual(rc, expected_rc, err.getvalue())
                self.assertEqual(json.loads(out.getvalue()), manifest)

        # A runner error (not a recorded compile failure) is exit 2.
        def boom(out=None, rules=None):
            raise RuntimeError("fixed runner error")

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(stage, "run_stages", boom):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = stage.main(["--json"])
        self.assertEqual(rc, 2)
        self.assertIn("fixed runner error", err.getvalue())


if __name__ == "__main__":
    unittest.main()
