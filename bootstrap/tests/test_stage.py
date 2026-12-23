"""Regression tests for the bootstrap Stage1/2/3 reproduction runner.

Run from the repository root:

    python3 bootstrap/tests/test_stage.py -v
    python3 -m unittest discover -s bootstrap/tests -p 'test_stage.py' -v
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bootstrap  # noqa: E402
from bootstrap import stage  # noqa: E402

STAGE1_SHA256 = "79e6dee8356dfa06db746e9e6b517d8b7ec902f152c01d15f9e42eb04c2f3616"
OP_ROWS_SHA256 = "94b5ef8c98b720a3318abeef4aabf629c8108d80e07180a3ccaa99e4e45f5aa6"
SHA256_S = "f21cbc9ab19315c4a91d70082e693d061739f2513b11d7dd9ef45b4800922870"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class StageRunner(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="fool-stage-test-")
        cls.out = Path(cls._tmp.name) / "run"
        cls.manifest = stage.run_stages(cls.out)
        cls.on_disk = json.loads((cls.out / "manifest.json").read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_manifest_matches_disk_and_records_commands_hashes(self) -> None:
        manifest = self.manifest
        self.assertEqual(self.on_disk, manifest)
        self.assertEqual(manifest["schema"], "fool-stage-manifest/1")
        self.assertTrue((self.out / "report.md").is_file())

        source = bootstrap.compiler_source()
        source_bytes = source.encode("utf-8")
        self.assertEqual(manifest["source"]["S"]["sha256"], SHA256_S)
        self.assertEqual(manifest["source"]["S"]["sha256"], _sha256(source_bytes))
        self.assertEqual(manifest["source"]["S"]["bytes"], len(source_bytes))
        self.assertEqual(manifest["source"]["S"]["lines"], len(source.splitlines()))
        rules_bytes = (ROOT / "language" / "v1.fool").read_bytes()
        self.assertEqual(manifest["source"]["rules"]["path"], "language/v1.fool")
        self.assertEqual(manifest["source"]["rules"]["sha256"], _sha256(rules_bytes))
        for name in ("lexer.fool", "parser.fool", "wasm.fool"):
            info = manifest["source"]["components"][name]
            self.assertEqual(info["sha256"], _sha256((ROOT / "bootstrap" / name).read_bytes()))

        env = manifest["environment"]
        self.assertEqual(env["host_mjs"]["sha256"], _sha256((ROOT / "bootstrap" / "host.mjs").read_bytes()))
        self.assertTrue(env["node"]["version"])
        self.assertTrue(env["wasm_validate"]["version"])
        self.assertTrue(env["moon"]["version"])
        self.assertIsNotNone(env["c0_executable"])
        self.assertEqual(len(env["c0_executable"]["sha256"]), 64)

        s1 = manifest["stages"]["stage1"]
        self.assertEqual(s1["status"], "ok")
        self.assertEqual(s1["command"]["argv_template"][1], "<S>")
        self.assertEqual(s1["command"]["placeholder"]["<S>"]["sha256"], SHA256_S)
        self.assertEqual(s1["input"]["sha256"], SHA256_S)
        self.assertEqual(s1["artifact"]["path"], "stage1/stage1.wasm")
        artifact = (self.out / "stage1" / "stage1.wasm").read_bytes()
        self.assertEqual(s1["artifact"]["sha256"], _sha256(artifact))
        self.assertEqual(s1["artifact"]["sha256"], STAGE1_SHA256)
        self.assertEqual(s1["artifact"]["bytes"], 5596)
        self.assertEqual(s1["artifact"]["wasm_validate"]["status"], "ok")
        self.assertEqual(s1["smoke"]["ok"], True)
        self.assertEqual(s1["smoke"]["values"], [4])

        s2 = manifest["stages"]["stage2"]
        self.assertEqual(s2["compiler_wasm"]["path"], "stage1/stage1.wasm")
        self.assertEqual(s2["compiler_wasm"]["sha256"], STAGE1_SHA256)
        self.assertEqual(s2["input"]["sha256"], SHA256_S)
        self.assertEqual([a["mode"] for a in s2["attempts"]], ["document", "single_module"])
        for attempt, document in zip(s2["attempts"], (True, False), strict=True):
            command = attempt["command"]
            self.assertEqual(command["argv"], ["node", "bootstrap/host.mjs"])
            self.assertEqual(command["cwd"], ".")
            self.assertEqual(command["stdin"]["cases"][0]["document"], document)
            self.assertEqual(command["stdin"]["cases"][0]["xs"], [])
            self.assertIn("no CPU IR", command["note"])
            self.assertEqual(attempt["input"]["source_sha256"], SHA256_S)
            self.assertNotIn("ir", command["stdin"])

    def test_stage2_current_first_failure_is_if_at_byte_632(self) -> None:
        s2 = self.manifest["stages"]["stage2"]
        self.assertEqual(s2["status"], "failed")
        self.assertIsNone(s2["artifact"])
        self.assertFalse((self.out / "stage2" / "stage2.wasm").exists())

        document, single = s2["attempts"]
        self.assertEqual(document["status"], "failed")
        failure = document["failure"]
        self.assertEqual(failure["kind"], "compile_error")
        self.assertEqual((failure["error"], failure["error_name"]), (1, "syntax"))
        self.assertEqual(failure["position"], 632)
        self.assertEqual(failure["line"], 18)
        self.assertEqual(failure["column"], 3)
        self.assertEqual(failure["byte_column"], 2)
        self.assertEqual(failure["snippet"], "if col == 0 {")
        self.assertEqual(failure["enclosing_function"], "op_at")
        self.assertEqual(s2["first_failure"], failure)
        self.assertEqual(self.manifest["first_failure"], failure)

        # Without the document driver, the expression-only parser stops at the
        # boundary between the first and second declarations (byte 592).
        self.assertEqual(single["status"], "failed")
        single_failure = single["failure"]
        self.assertEqual((single_failure["error"], single_failure["position"]), (1, 592))
        self.assertEqual(single_failure["line"], 17)
        self.assertEqual(single_failure["column"], 1)
        self.assertEqual(single_failure["snippet"], "fn op_at(row: u32, col: u32) -> u32 {")
        self.assertEqual(single_failure["enclosing_function"], "op_at")

        partials = s2["partial_modules"]
        self.assertEqual([p["name"] for p in partials], ["op_rows"])
        partial = partials[0]
        self.assertEqual(partial["bytes"], 60)
        self.assertEqual(partial["sha256"], OP_ROWS_SHA256)
        self.assertEqual(partial["wasm_validate"]["status"], "ok")
        path = self.out / partial["path"]
        self.assertEqual(path.relative_to(self.out), Path("stage2/partial_document/op_rows.wasm"))
        self.assertEqual(_sha256(path.read_bytes()), OP_ROWS_SHA256)

    def test_stage3_not_run_and_never_counted_as_success(self) -> None:
        manifest = self.manifest
        self.assertEqual(manifest["overall_status"], "failed_at_stage2")
        self.assertIs(manifest["self_hosted"], False)
        self.assertIsNone(manifest["first_byte_mismatch"])
        s3 = manifest["stages"]["stage3"]
        self.assertEqual(s3["status"], "not_run")
        self.assertIsNone(s3["artifact"])
        self.assertIn("Stage2 compiler artifact was not produced", s3["reason"])
        self.assertIn("byte 632", s3["reason"])
        self.assertEqual(manifest["comparison"]["status"], "not_run")
        self.assertEqual(list((self.out / "stage3").iterdir()), [])
        self.assertFalse((self.out / "stage3" / "stage3.wasm").exists())
        report = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertIn("overall_status: **failed_at_stage2**", report)
        self.assertIn("self_hosted: **false**", report)
        self.assertIn("position=632", report)
        self.assertIn("`if col == 0 {`", report)
        self.assertIn("Stage3 = Stage2(S)", report)
        self.assertIn("status: **not_run**", report)

    def test_stage_directories_are_separate_and_output_is_outside_repo(self) -> None:
        for name in ("stage1", "stage2", "stage3"):
            self.assertTrue((self.out / name).is_dir())
        self.assertEqual(sorted(p.name for p in (self.out / "stage1").iterdir()), ["stage1.wasm"])
        self.assertEqual(sorted(p.name for p in (self.out / "stage2").iterdir()), ["partial_document"])
        self.assertEqual(list((self.out / "stage3").iterdir()), [])
        resolved_out = self.out.resolve()
        resolved_root = ROOT.resolve()
        self.assertNotEqual(resolved_out, resolved_root)
        self.assertNotIn(resolved_root, resolved_out.parents)
        with self.assertRaises(ValueError):
            stage.run_stages(self.out)
        with self.assertRaises(ValueError):
            stage.run_stages(ROOT / "logs" / "stage-runner-must-not-write-here")
        self.assertFalse((ROOT / "logs" / "stage-runner-must-not-write-here").exists())

    def test_cli_default_temp_output_and_nonzero_exit(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "bootstrap.stage", "--json"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        manifest = json.loads(proc.stdout)
        out = Path(manifest["output_dir"])
        self.addCleanup(shutil.rmtree, out, ignore_errors=True)
        resolved_out = out.resolve()
        resolved_root = ROOT.resolve()
        self.assertNotIn(resolved_root, resolved_out.parents)
        self.assertTrue(resolved_out.is_relative_to(Path(tempfile.gettempdir()).resolve()))
        self.assertTrue((out / "manifest.json").is_file())
        self.assertTrue((out / "report.md").is_file())
        self.assertEqual(manifest["overall_status"], "failed_at_stage2")
        self.assertEqual(manifest["stages"]["stage2"]["first_failure"]["position"], 632)
        self.assertEqual(manifest["stages"]["stage3"]["status"], "not_run")
        self.assertIs(manifest["self_hosted"], False)


if __name__ == "__main__":
    unittest.main()
