"""Regression tests for the bootstrap Stage1/2/3 reproduction runner (Draft 10).

Run from the repository root:

    python3 bootstrap/tests/test_stage.py -v
    python3 -m unittest discover -s bootstrap/tests -p 'test_stage.py' -v

The real-compiler tests do not freeze historical compiler bytes as
expectations.  They check what the current compiler actually achieved (source
hashes, the smoke value, produced artifacts, genuine failures, separate
verdicts) and require the full Draft 10 result: Stage2 == Stage3 raw bytes,
Stage2/3 generated through the new ABI without C0/MoonBit, the new host free of
legacy JS language processing, and every stage artifact passing the fixed
conformance suite.  ``self_hosted`` may be true only when all four verdicts
are ok.

The runner's failure handling is additionally exercised against fixed inputs
and test doubles so that regression detection (Stage2/3 failures, byte
mismatch, smoke/conformance failure, C0 invocation during later stages,
forbidden host dependency, missing isolated launcher, validation failures,
exit codes) stays covered independently of how far the real compiler gets.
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

SCHEMA = "fool-stage-manifest/2"
VERDICT_KEYS = ("fixed_point", "seed_free", "semantic_host_free", "stage_conformance")
VERDICT_LINE = {
    "fixed_point": "fixed_point: **%s**",
    "seed_free": "seed_free: **%s**",
    "semantic_host_free": "semantic_host_free: **%s**",
    "stage_conformance": "stage_conformance: **%s**",
}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _assert_all_verdicts_ok(test: unittest.TestCase, manifest: dict) -> None:
    for key in VERDICT_KEYS:
        test.assertIn(key, manifest)
        test.assertEqual(manifest[key]["status"], "ok", "%s: %r" % (key, manifest[key]))


# ---------------------------------------------------------------------------
# Real compiler
# ---------------------------------------------------------------------------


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

    def _assert_genuine_compile_failure(
        self, failure: dict, source: str, names: dict[int, str] | None = None
    ) -> None:
        table = stage.ERROR_NAMES if names is None else names
        self.assertIsInstance(failure, dict)
        self.assertEqual(failure.get("kind"), "compile_error", failure)
        error = failure["error"]
        self.assertIn(error, table)
        self.assertEqual(failure["error_name"], table[error])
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

    # -- source metadata, environment, layout --------------------------------
    def test_manifest_matches_disk_and_records_commands_hashes(self) -> None:
        manifest = self.manifest
        self.assertEqual(self.on_disk, manifest)
        self.assertEqual(manifest["schema"], SCHEMA)
        self.assertTrue((self.out / "report.md").is_file())
        self.assertEqual(manifest["output_dir"], str(self.out.resolve()))

        source_bytes = self.source_bytes
        self.assertEqual(manifest["source"]["S"]["sha256"], _sha256(source_bytes))
        self.assertEqual(manifest["source"]["S"]["bytes"], len(source_bytes))
        self.assertEqual(manifest["source"]["S"]["lines"], len(self.source.splitlines()))
        rules_bytes = (ROOT / "language" / "v1.fool").read_bytes()
        self.assertEqual(manifest["source"]["rules"]["path"], "language/v1.fool")
        self.assertEqual(manifest["source"]["rules"]["sha256"], _sha256(rules_bytes))
        self.assertIn("driver.fool", manifest["source"]["components"])
        for name in ("lexer.fool", "parser.fool", "wasm.fool", "module.fool", "driver.fool"):
            info = manifest["source"]["components"][name]
            data = (ROOT / "bootstrap" / name).read_bytes()
            self.assertEqual(info["sha256"], _sha256(data), name)
            self.assertEqual(info["bytes"], len(data), name)
            self.assertIn("driver.fool", manifest["source"]["S"]["description"])

        env = manifest["environment"]
        self.assertEqual(env["host_mjs"]["sha256"], _sha256((ROOT / "bootstrap" / "host.mjs").read_bytes()))
        self.assertEqual(env["host10_mjs"]["sha256"], _sha256((ROOT / "bootstrap" / "host10.mjs").read_bytes()))
        self.assertEqual(env["abi_py"]["sha256"], _sha256((ROOT / "bootstrap" / "abi.py").read_bytes()))
        self.assertTrue(env["node"]["version"])
        self.assertTrue(env["wasm_validate"]["version"])
        self.assertTrue(env["moon"]["version"])
        self.assertIsNotNone(env["c0_executable"])
        self.assertEqual(len(env["c0_executable"]["sha256"]), 64)

        launcher = self.out / "launcher" / "host10.mjs"
        self.assertEqual([p.name for p in (self.out / "launcher").iterdir()], ["host10.mjs"])
        self.assertEqual(launcher.read_bytes(), (ROOT / "bootstrap" / "host10.mjs").read_bytes())
        self.assertEqual(env["launcher"]["sha256"], _sha256(launcher.read_bytes()))
        self.assertEqual(env["launcher"]["path"], "launcher/host10.mjs")

    def test_stage1_is_produced_and_smoke_uses_new_abi_and_node_execution(self) -> None:
        s1 = self.manifest["stages"]["stage1"]
        self.assertEqual(s1["status"], "ok", s1.get("first_failure"))
        self.assertEqual(s1["formula"], "C0(S)")
        self.assertEqual(s1["command"]["argv_template"][1], "--join")
        self.assertIn("128 KiB", s1["command"]["transport"])
        self.assertEqual(s1["command"]["placeholder"]["<S chunk 1..N>"]["sha256"], _sha256(self.source_bytes))
        self.assertEqual(s1["input"]["sha256"], _sha256(self.source_bytes))
        self.assertIsNone(s1["first_failure"])
        self.assertEqual(s1["artifact"]["path"], "stage1/stage1.wasm")
        artifact = (self.out / "stage1" / "stage1.wasm").read_bytes()
        self.assertEqual(s1["artifact"]["sha256"], _sha256(artifact))
        self.assertEqual(s1["artifact"]["bytes"], len(artifact))
        self.assertEqual(s1["artifact"]["wasm_validate"]["status"], "ok")

        smoke = s1["smoke"]
        self.assertIs(smoke["ok"], True)
        self.assertEqual(smoke["values"], [4])
        self.assertEqual(smoke["expected"], [4])
        self.assertEqual(smoke["source"], stage.SMOKE_SOURCE)
        self.assertEqual(smoke["command"]["argv"], ["node", "bootstrap/host10.mjs"])
        case = smoke["command"]["stdin"]["cases"][0]
        self.assertNotIn("xs", case)
        self.assertNotIn("document", case)
        self.assertNotIn("ir", smoke["command"]["stdin"])

    def test_stage2_attempts_split_document_probe_and_new_abi_single_module(self) -> None:
        s1 = self.manifest["stages"]["stage1"]
        s2 = self.manifest["stages"]["stage2"]
        self.assertEqual(s1["status"], "ok")
        self.assertEqual(s2["formula"], "Stage1(S)")
        self.assertEqual(s2["producer"], "stage1")
        self.assertEqual(s2["compiler_wasm"]["path"], "stage1/stage1.wasm")
        self.assertEqual(s2["compiler_wasm"]["sha256"], s1["artifact"]["sha256"])
        self.assertEqual(s2["input"]["sha256"], _sha256(self.source_bytes))
        self.assertEqual([a["mode"] for a in s2["attempts"]], ["document", "single_module"])

        document, single = s2["attempts"]
        # The document probe deliberately stays on the legacy host.
        self.assertEqual(document["host"], "bootstrap/host.mjs")
        command = document["command"]
        self.assertEqual(command["argv"], ["node", "bootstrap/host.mjs"])
        self.assertEqual(command["cwd"], ".")
        self.assertEqual(command["stdin"]["cases"][0]["document"], True)
        self.assertEqual(command["stdin"]["cases"][0]["xs"], [])
        self.assertNotIn("ir", command["stdin"])
        self.assertEqual(document["input"]["source_sha256"], _sha256(self.source_bytes))
        # Known limitation of the old declaration-splitting host: S (which now
        # includes driver.fool) still stops at byte 1131 in meaning_of.
        self.assertEqual(document["status"], "failed")
        self.assertEqual(document["failure"]["kind"], "compile_error")
        self.assertEqual(document["failure"]["error"], 3)
        self.assertEqual(document["failure"]["error_name"], "name_resolution")
        self.assertEqual(document["failure"]["position"], 1131)
        self._assert_genuine_compile_failure(document["failure"], self.source, stage.LEGACY_ERROR_NAMES)

        # The stage artifact comes from the ABI v2 (Draft 11) single-module path only.
        self.assertEqual(single["host"], "bootstrap/host10.mjs")
        command = single["command"]
        self.assertEqual(command["argv"], ["node", "bootstrap/host10.mjs"])
        self.assertEqual(command["cwd"], ".")
        self.assertEqual(list(command["stdin"]["cases"][0].keys()), ["source"])
        self.assertNotIn("ir", command["stdin"])
        self.assertEqual(single["input"]["source_sha256"], _sha256(self.source_bytes))
        self.assertEqual(single["status"], "ok", single.get("failure"))
        self.assertEqual(single["abi"]["status"], 0)
        self.assertEqual(single["abi"]["input_bytes"], len(self.source_bytes))
        self.assertEqual(single["abi"]["abi_version"], 2)
        self.assertEqual(single["abi"]["input_ptr"], 0)
        self.assertGreaterEqual(single["abi"]["workspace_ptr"], len(self.source_bytes))
        self.assertGreaterEqual(single["abi"]["scratch_ptr"], single["abi"]["workspace_ptr"] + single["abi"]["capacity"])
        self.assertGreaterEqual(single["abi"]["scratch_len"], single["abi"]["scratch_required"])
        self.assertEqual(single["abi"]["memory_before"], single["abi"]["memory_after"])
        self.assertIn("compile_v2", command["note"])
        artifact = single["artifact"]
        self.assertEqual(artifact["path"], "stage2/stage2.wasm")
        on_disk = (self.out / "stage2" / "stage2.wasm").read_bytes()
        self.assertEqual(artifact["sha256"], _sha256(on_disk))
        self.assertEqual(artifact["bytes"], len(on_disk))
        self.assertEqual(artifact["wasm_validate"]["status"], "ok")

        self.assertEqual(s2["status"], "ok")
        self.assertIsNone(s2["first_failure"])
        self.assertEqual(s2["artifact"], artifact)
        self.assertIn("document probe failed", s2["note"])
        self.assertIn("Draft 11 ABI v2", s2["note"])
        self.assertIs(s2["smoke"]["ok"], True)
        self.assertEqual(s2["smoke"]["values"], [4])
        for partial in s2.get("partial_modules", []):
            path = self.out / partial["path"]
            self.assertTrue(path.is_file(), partial["path"])
            self.assertEqual(_sha256(path.read_bytes()), partial["sha256"])
            self.assertEqual(len(path.read_bytes()), partial["bytes"])
            self.assertEqual(partial["wasm_validate"]["status"], "ok")

    def test_stage3_verdicts_and_fixed_point(self) -> None:
        manifest = self.manifest
        s1, s2, s3 = (manifest["stages"][name] for name in ("stage1", "stage2", "stage3"))
        self.assertEqual(s3["status"], "ok", s3.get("first_failure"))
        self.assertEqual(s3["formula"], "Stage2(S)")
        self.assertEqual(s3["producer"], "stage2")
        self.assertEqual(s3["compiler_wasm"]["sha256"], s2["artifact"]["sha256"])
        self.assertEqual(s3["artifact"]["path"], "stage3/stage3.wasm")
        self.assertEqual(s3["artifact"]["wasm_validate"]["status"], "ok")
        self.assertIs(s3["smoke"]["ok"], True)
        stage2_bytes = (self.out / "stage2" / "stage2.wasm").read_bytes()
        stage3_bytes = (self.out / "stage3" / "stage3.wasm").read_bytes()
        self.assertEqual(stage2_bytes, stage3_bytes, "Stage2 and Stage3 compiler artifacts must be byte-identical")
        self.assertEqual(manifest["comparison"]["status"], "identical")
        self.assertEqual(manifest["comparison"]["bytes"], len(stage2_bytes))
        self.assertEqual(manifest["comparison"]["sha256"], _sha256(stage2_bytes))
        self.assertIsNone(manifest["first_byte_mismatch"])

        self.assertEqual(manifest["overall_status"], "success")
        self.assertIs(manifest["self_hosted"], True)
        self.assertIsNone(manifest["first_failure"])
        _assert_all_verdicts_ok(self, manifest)
        self.assertEqual(manifest["fixed_point"]["status"], "ok")
        self.assertEqual(manifest["fixed_point"]["bytes"], len(stage2_bytes))
        self.assertEqual(manifest["fixed_point"]["sha256"], _sha256(stage2_bytes))
        self.assertIsNone(manifest["fixed_point"].get("first_difference"))

        # seed_free: Stage2/3 produced by the new launcher, no C0/MoonBit there.
        seed_free = manifest["seed_free"]
        self.assertEqual(seed_free["status"], "ok", seed_free)
        checks = seed_free["checks"]
        self.assertEqual(checks["stage2_single_module_host"], "bootstrap/host10.mjs")
        self.assertEqual(checks["stage3_single_module_host"], "bootstrap/host10.mjs")
        self.assertEqual(checks["c0_invocations_later_stages"], 0)
        self.assertEqual(checks["moon_invocations_later_stages"], 0)
        self.assertGreaterEqual(checks["c0_invocations_stage1"], 2)
        self.assertEqual(checks["host10_static"], "ok")

        # semantic_host_free: dependency/import checks and isolated launcher.
        semantic = manifest["semantic_host_free"]
        self.assertEqual(semantic["status"], "ok", semantic)
        host10 = semantic["checks"]["host10"]
        self.assertEqual(host10["status"], "ok")
        self.assertEqual(host10["imports"], ["node:fs"])
        self.assertEqual(host10["relative_imports"], [])
        self.assertEqual(host10["forbidden_imports"], [])
        self.assertEqual(host10["dynamic_imports"], [])
        self.assertEqual(host10["forbidden_tokens"], [])
        self.assertIs(host10["legacy_host_reference"], False)
        abi = semantic["checks"]["abi_py"]
        self.assertEqual(abi["status"], "ok")
        self.assertEqual(abi["relative_imports"], [])
        self.assertEqual(abi["forbidden_imports"], [])
        self.assertIs(abi["legacy_host_reference"], False)
        self.assertTrue(set(abi["imports"]) <= set(abi["allowed_imports"]))
        isolated = semantic["checks"]["isolated_run"]
        self.assertEqual(isolated["status"], "ok", isolated)
        self.assertEqual(isolated["launcher"]["path"], "launcher/host10.mjs")
        self.assertEqual(isolated["launcher"]["directory_files"], ["host10.mjs"])
        self.assertEqual(isolated["launcher"]["sha256"], manifest["environment"]["host10_mjs"]["sha256"])
        self.assertEqual(isolated["value"], 4)
        self.assertEqual(isolated["expected"], 4)

        # stage_conformance: all 16 fixed cases pass on all three artifacts.
        conformance = manifest["stage_conformance"]
        self.assertEqual(conformance["status"], "ok", conformance)
        self.assertEqual(len(stage.CONFORMANCE_CASES), 16)
        for name in ("stage1", "stage2", "stage3"):
            record = conformance["stages"][name]
            self.assertEqual(record["status"], "ok", name)
            self.assertEqual(record["artifact_sha256"], manifest["stages"][name]["artifact"]["sha256"], name)
            self.assertEqual(len(record["cases"]), len(stage.CONFORMANCE_CASES), name)
            for case in record["cases"]:
                self.assertEqual(case["status"], "ok", (name, case["name"], case))
            kinds = {case["name"]: case["kind"] for case in record["cases"]}
            self.assertEqual(kinds["smoke_add_one"], "accept")
            self.assertEqual(kinds["read_only_parameter_assignment"], "reject")

        report = (self.out / "report.md").read_text(encoding="utf-8")
        self.assertIn("overall_status: **success**", report)
        self.assertIn("self_hosted: **true**", report)
        self.assertIn("status: **identical**", report)
        self.assertIn("Stage3 = Stage2(S)", report)
        for key in VERDICT_KEYS:
            self.assertIn(VERDICT_LINE[key] % "ok", report)
        for name in ("stage1", "stage2", "stage3"):
            self.assertIn("%s conformance: **ok** (16/16 cases ok)" % name, report)

    def test_real_compiler_meets_full_success_floor(self) -> None:
        manifest = self.manifest
        self.assertEqual(manifest["overall_status"], "success")
        self.assertIs(manifest["self_hosted"], True)
        _assert_all_verdicts_ok(self, manifest)
        self.assertIsNone(manifest["first_failure"])
        self.assertEqual(manifest["comparison"]["status"], "identical")
        self.assertIsNone(manifest["first_byte_mismatch"])
        for name in ("stage1", "stage2", "stage3"):
            st = manifest["stages"][name]
            self.assertEqual(st["status"], "ok", name)
            self.assertEqual(st["artifact"]["wasm_validate"]["status"], "ok", name)
            on_disk = self.out / st["artifact"]["path"]
            self.assertEqual(st["artifact"]["sha256"], _sha256(on_disk.read_bytes()), name)
        self.assertEqual(
            (self.out / "stage2" / "stage2.wasm").read_bytes(),
            (self.out / "stage3" / "stage3.wasm").read_bytes(),
        )

    def test_stage_directories_are_separate_and_output_is_outside_repo(self) -> None:
        s2 = self.manifest["stages"]["stage2"]
        s3 = self.manifest["stages"]["stage3"]
        for name in ("stage1", "stage2", "stage3"):
            self.assertTrue((self.out / name).is_dir())
        self.assertEqual(sorted(p.name for p in (self.out / "stage1").iterdir()), ["stage1.wasm"])
        self.assertEqual(sorted(p.name for p in (self.out / "launcher").iterdir()), ["host10.mjs"])
        # The directory content follows each attempt, independently of the
        # legacy document probe: when the single-module artifact succeeds and
        # the probe fails, both stageN.wasm and the probe's partial evidence
        # are present.
        for name in ("stage2", "stage3"):
            st = self.manifest["stages"][name]
            expected = set()
            if st["status"] == "ok":
                expected.add(f"{name}.wasm")
            doc = st["attempts"][0]
            if doc["status"] == "ok":
                expected.add("document_modules")
            elif doc.get("partial_modules"):
                expected.add("partial_document")
            self.assertEqual({p.name for p in (self.out / name).iterdir()}, expected, name)

        for stage_name in ("stage2", "stage3"):
            st = self.manifest["stages"][stage_name]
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
        # failure, 2 for a runner error.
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
        self.assertEqual(proc.returncode, 0 if manifest["overall_status"] == "success" else 1)
        self.assertEqual(manifest["self_hosted"], manifest["overall_status"] == "success")
        # The achieved baseline is full Draft 10 success: the real CLI exits 0
        # and every separate verdict is ok.
        self.assertEqual(manifest["overall_status"], "success")
        self.assertIs(manifest["self_hosted"], True)
        self.assertEqual(manifest["comparison"]["status"], "identical")
        _assert_all_verdicts_ok(self, manifest)
        self.assertEqual(proc.returncode, 0, proc.stderr)


# ---------------------------------------------------------------------------
# Runner behaviour on fixed inputs and test doubles
# ---------------------------------------------------------------------------

FIXED_SOURCE = "fn f(x: u32) -> u32 {\n  return x + 1\n}\n"
FIXED_STAGE2_POS = FIXED_SOURCE.index("return")  # line 2, column 3
FIXED_STAGE3_POS = FIXED_SOURCE.index("x + 1")   # line 2, column 10
FIXED_STAGE1 = b"\x00asm\x01\x00\x00\x00-fixed-stage1"
FIXED_COMPILER_A = b"\x00asm\x01\x00\x00\x00-fixed-compiler-A"
FIXED_COMPILER_B = b"\x00asm\x01\x00\x00\x00-fixed-compiler-B"
FIXED_PARTIAL = b"\x00asm\x01\x00\x00\x00-fixed-partial"
VALIDATE_OK = {"tool": "wasm-validate", "status": "ok", "exit_code": 0}


def _ok_answer(binary: bytes) -> dict:
    return {
        "status": 0,
        "ok": True,
        "error": 0,
        "error_name": None,
        "position": 0,
        "binary": bytes(binary),
        "bytes": len(binary),
        "input_bytes": len(FIXED_SOURCE.encode("utf-8")),
        "capacity": 32 + len(binary),
        "workspace_required": 32 + len(binary),
        "workspace_ptr": 0,
    }


def _reject_answer(error: int, position: int, status: int = 2) -> dict:
    return {
        "status": status,
        "ok": False,
        "error": error,
        "error_name": stage.ERROR_NAMES.get(error, "unknown") if status == 2 else None,
        "position": position,
        "message": "fixed rejection",
    }


def _document_failure_for(*wasms: bytes, position: int = FIXED_STAGE2_POS, modules: dict | None = None) -> dict:
    payload = {"error": 1, "position": position, "modules": dict(modules or {"op_rows": FIXED_PARTIAL})}
    return {bytes(wasm): dict(payload) for wasm in wasms}


def _default_isolated(artifact_wasm: bytes | None, launcher, out_dir) -> dict:
    if artifact_wasm is None:
        return {"status": "not_run", "reason": "no stage artifact is available"}
    return {
        "status": "ok",
        "launcher": {"path": "launcher/host10.mjs", "sha256": "0" * 64, "directory_files": ["host10.mjs"]},
        "value": 4,
        "expected": 4,
    }


def _run_stages_with_double(
    out: Path,
    *,
    abi_answers: dict,
    document_answers: dict,
    source: str = FIXED_SOURCE,
    smoke_results: dict | None = None,
    conformance_failures: dict | None = None,
    isolated_result: dict | None = None,
    validate_failed_for: tuple[str, ...] = (),
    validate_not_run_for: tuple[str, ...] = (),
    host10_static: dict | None = None,
    abi_static: dict | None = None,
    c0_error: str | None = None,
) -> dict:
    """Run ``stage.run_stages`` with scripted legacy document and new-ABI answers.

    ``abi_answers`` maps ``(wasm_bytes, source_text)`` to the result dict that
    ``stage.run_abi`` returns for the single-module compile (an Exception is
    raised).  ``document_answers`` maps the producer Wasm bytes to the single
    legacy host answer.  Smoke, conformance and isolated-host execution are
    patched at their stage-level helpers so the failure paths can be scripted
    independently of the real compiler.
    """

    def fake_run_host(wasm: bytes, cases: list) -> list:
        case = cases[0]
        assert case.get("document") is True, case
        key = bytes(wasm)
        if key not in document_answers:
            raise AssertionError("unexpected legacy document call for wasm=%r" % key)
        answer = document_answers[key]
        if isinstance(answer, Exception):
            raise answer
        return [dict(answer)]

    def fake_run_abi(wasm: bytes, text: str, *, host=None, timeout=None) -> dict:
        key = (bytes(wasm), text)
        if key not in abi_answers:
            raise AssertionError("unexpected new-ABI call for wasm=%r source=%r" % key)
        answer = abi_answers[key]
        if isinstance(answer, Exception):
            raise answer
        return dict(answer)

    def fake_smoke(wasm: bytes, launcher=None) -> dict:
        if smoke_results and bytes(wasm) in smoke_results:
            return dict(smoke_results[bytes(wasm)])
        return {"ok": True, "values": [4], "expected": [4], "source": stage.SMOKE_SOURCE}

    def fake_conformance(stage_name: str, wasm: bytes, launcher=None) -> dict:
        if conformance_failures and stage_name in conformance_failures:
            failed_case = conformance_failures[stage_name]
            return {
                "status": "failed",
                "artifact_sha256": _sha256(bytes(wasm)),
                "cases": [{"name": failed_case, "kind": "accept", "status": "failed"}],
            }
        return {
            "status": "ok",
            "artifact_sha256": _sha256(bytes(wasm)),
            "cases": [{"name": "smoke_add_one", "kind": "accept", "status": "ok"}],
        }

    def fake_isolated(artifact_wasm, launcher, out_dir) -> dict:
        if isolated_result is not None:
            return dict(isolated_result)
        return _default_isolated(artifact_wasm, launcher, out_dir)

    def fake_validate(path: Path) -> dict:
        stage_name = Path(path).parent.name
        if stage_name in validate_failed_for:
            return {"tool": "wasm-validate", "status": "failed", "exit_code": 1}
        if stage_name in validate_not_run_for:
            return {"tool": "wasm-validate", "status": "not_run", "reason": "double"}
        return dict(VALIDATE_OK)

    def fake_compile_v0(text: str) -> bytes:
        if c0_error is not None:
            raise ValueError(c0_error)
        return FIXED_STAGE1

    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(stage, "run_host", fake_run_host))
        stack.enter_context(mock.patch.object(stage, "run_abi", fake_run_abi))
        stack.enter_context(mock.patch.object(stage, "_smoke", fake_smoke))
        stack.enter_context(mock.patch.object(stage, "_conformance_for_stage", fake_conformance))
        stack.enter_context(mock.patch.object(stage, "_isolated_host_run", fake_isolated))
        stack.enter_context(mock.patch.object(stage, "_validate_wasm", fake_validate))
        stack.enter_context(mock.patch.object(stage, "_node_executable", lambda: "/bin/true"))
        stack.enter_context(mock.patch.object(stage, "load_rules", lambda rules=None: None))
        stack.enter_context(mock.patch.object(stage, "compile_v0", fake_compile_v0))
        stack.enter_context(mock.patch.object(stage.bootstrap, "compiler_source", lambda rules=None: source))
        if host10_static is not None:
            stack.enter_context(mock.patch.object(stage, "_static_host10_check", lambda: dict(host10_static)))
        if abi_static is not None:
            stack.enter_context(mock.patch.object(stage, "_static_abi_check", lambda: dict(abi_static)))
        return stage.run_stages(out)


class StageRunnerDoubles(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="fool-stage-double-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def _out(self, name: str) -> Path:
        return self.base / name

    # -- shared answer tables ----------------------------------------------
    def _success_answers(self, final: bytes = FIXED_COMPILER_A) -> dict:
        return {
            (FIXED_STAGE1, FIXED_SOURCE): _ok_answer(FIXED_COMPILER_A),
            (FIXED_COMPILER_A, FIXED_SOURCE): _ok_answer(final),
        }

    # -- regression tests ---------------------------------------------------
    def test_double_stage2_failure_reports_single_failure_and_stops_stage3(self) -> None:
        abi = {(FIXED_STAGE1, FIXED_SOURCE): _reject_answer(1, FIXED_STAGE3_POS)}
        docs = _document_failure_for(FIXED_STAGE1, position=FIXED_STAGE2_POS)
        out = self._out("stage2-failure")
        manifest = _run_stages_with_double(out, abi_answers=abi, document_answers=docs)

        self.assertEqual(manifest["overall_status"], "failed_at_stage2")
        self.assertIs(manifest["self_hosted"], False)
        self.assertEqual(manifest["source"]["S"]["sha256"], _sha256(FIXED_SOURCE.encode("utf-8")))
        s1, s2, s3 = (manifest["stages"][name] for name in ("stage1", "stage2", "stage3"))
        self.assertEqual(s1["status"], "ok")
        self.assertEqual(s1["smoke"]["values"], [4])

        self.assertEqual(s2["status"], "failed")
        document, single = s2["attempts"]
        self.assertEqual(document["status"], "failed")
        self.assertEqual(single["status"], "failed")
        failure = s2["first_failure"]
        # The blocking failure is the new-ABI single-module rejection, not the
        # known legacy document probe failure at byte FIXED_STAGE2_POS.
        self.assertEqual(failure["kind"], "compile_error")
        self.assertEqual(failure["error"], 1)
        self.assertEqual(failure["error_name"], "syntax")
        self.assertEqual(failure["position"], FIXED_STAGE3_POS)
        self.assertEqual(failure["line"], 2)
        self.assertEqual(failure["column"], 10)
        self.assertEqual(failure["byte_column"], 9)
        self.assertEqual(failure["snippet"], "return x + 1")
        self.assertEqual(failure["enclosing_function"], "f")
        self.assertEqual(manifest["first_failure"], failure)
        self.assertEqual(single["failure"], failure)
        self.assertEqual(document["failure"]["position"], FIXED_STAGE2_POS)
        self.assertIsNone(s2["artifact"])
        self.assertFalse((out / "stage2" / "stage2.wasm").exists())

        partials = s2["partial_modules"]
        self.assertEqual([p["name"] for p in partials], ["op_rows"])
        partial = partials[0]
        self.assertEqual(partial["bytes"], len(FIXED_PARTIAL))
        self.assertEqual(partial["sha256"], _sha256(FIXED_PARTIAL))
        path = out / partial["path"]
        self.assertEqual(path.relative_to(out), Path("stage2/partial_document/op_rows.wasm"))
        self.assertEqual(path.read_bytes(), FIXED_PARTIAL)

        self.assertEqual(s3["status"], "not_run")
        self.assertIsNone(s3["artifact"])
        self.assertIsNone(s3["first_failure"])
        self.assertIn("Stage2 compiler artifact was not produced", s3["reason"])
        self.assertIn("byte %d" % FIXED_STAGE3_POS, s3["reason"])
        self.assertIn("`return x + 1`", s3["reason"])
        self.assertEqual(manifest["comparison"]["status"], "not_run")
        self.assertIsNone(manifest["first_byte_mismatch"])
        self.assertEqual(list((out / "stage3").iterdir()), [])

        self.assertEqual(manifest["fixed_point"]["status"], "not_run")
        self.assertEqual(manifest["seed_free"]["status"], "not_run")
        self.assertEqual(manifest["stage_conformance"]["status"], "not_run")
        self.assertEqual(manifest["stage_conformance"]["stages"]["stage2"]["status"], "not_run")
        self.assertEqual(manifest["semantic_host_free"]["status"], "ok")

        report = (out / "report.md").read_text(encoding="utf-8")
        self.assertIn("overall_status: **failed_at_stage2**", report)
        self.assertIn("self_hosted: **false**", report)
        self.assertIn("position=%d" % FIXED_STAGE3_POS, report)
        self.assertIn("`return x + 1`", report)
        self.assertIn("Stage3 = Stage2(S)", report)
        self.assertIn("status: **not_run**", report)
        self.assertIn("Stage2 failed at byte %d (`return x + 1`)" % FIXED_STAGE3_POS, report)
        self.assertIn(VERDICT_LINE["fixed_point"] % "not_run", report)
        self.assertIn(VERDICT_LINE["seed_free"] % "not_run", report)
        self.assertEqual(json.loads((out / "manifest.json").read_text(encoding="utf-8")), manifest)

    def test_double_stage3_failure_reports_failed_at_stage3(self) -> None:
        abi = {
            (FIXED_STAGE1, FIXED_SOURCE): _ok_answer(FIXED_COMPILER_A),
            (FIXED_COMPILER_A, FIXED_SOURCE): _reject_answer(2, FIXED_STAGE3_POS),
        }
        docs = _document_failure_for(FIXED_STAGE1, FIXED_COMPILER_A)
        out = self._out("stage3-failure")
        manifest = _run_stages_with_double(out, abi_answers=abi, document_answers=docs)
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
        self.assertEqual(manifest["fixed_point"]["status"], "not_run")
        self.assertEqual(manifest["stage_conformance"]["status"], "not_run")
        self.assertEqual(manifest["stage_conformance"]["stages"]["stage2"]["status"], "ok")
        self.assertEqual(manifest["stage_conformance"]["stages"]["stage3"]["status"], "not_run")
        report = (out / "report.md").read_text(encoding="utf-8")
        self.assertIn("overall_status: **failed_at_stage3**", report)
        self.assertIn("self_hosted: **false**", report)

    def test_double_document_probe_failure_still_allows_single_module_artifact(self) -> None:
        # Mirrors the real Draft 10 state: the legacy document probe fails (and
        # leaves partial modules) while the new-ABI single-module artifact
        # succeeds for Stage2 and Stage3.
        docs = _document_failure_for(
            FIXED_STAGE1,
            FIXED_COMPILER_A,
            modules={"op_rows": FIXED_PARTIAL, "op_at": FIXED_PARTIAL},
        )
        out = self._out("document-probe-fails")
        manifest = _run_stages_with_double(out, abi_answers=self._success_answers(), document_answers=docs)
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
        _assert_all_verdicts_ok(self, manifest)
        for name in ("stage2", "stage3"):
            self.assertEqual({p.name for p in (out / name).iterdir()}, {f"{name}.wasm", "partial_document"})
            self.assertEqual(
                sorted(p.name for p in (out / name / "partial_document").iterdir()),
                ["op_at.wasm", "op_rows.wasm"],
            )

    def test_double_document_probe_success_without_failure(self) -> None:
        docs = {
            FIXED_STAGE1: {"modules": {"f": FIXED_PARTIAL}},
            FIXED_COMPILER_A: {"modules": {"f": FIXED_PARTIAL}},
        }
        out = self._out("document-probe-ok")
        manifest = _run_stages_with_double(out, abi_answers=self._success_answers(), document_answers=docs)
        self.assertEqual(manifest["overall_status"], "success")
        self.assertIs(manifest["self_hosted"], True)
        for name in ("stage2", "stage3"):
            st = manifest["stages"][name]
            self.assertEqual(st["status"], "ok")
            self.assertNotIn("note", st)
            self.assertNotIn("partial_modules", st)
            self.assertEqual({p.name for p in (out / name).iterdir()}, {f"{name}.wasm", "document_modules"})
            self.assertEqual([p.name for p in (out / name / "document_modules").iterdir()], ["f.wasm"])

    def test_double_byte_mismatch_is_not_a_fixed_point(self) -> None:
        out = self._out("mismatch")
        manifest = _run_stages_with_double(
            out,
            abi_answers=self._success_answers(final=FIXED_COMPILER_B),
            document_answers=_document_failure_for(FIXED_STAGE1, FIXED_COMPILER_A),
        )
        self.assertEqual(manifest["overall_status"], "stage2_stage3_mismatch")
        self.assertIs(manifest["self_hosted"], False)
        comparison = manifest["comparison"]
        self.assertEqual(comparison["status"], "different")
        offset = next(i for i in range(len(FIXED_COMPILER_A)) if FIXED_COMPILER_A[i] != FIXED_COMPILER_B[i])
        self.assertEqual(
            comparison["first_difference"],
            {"offset": offset, "stage2_byte": FIXED_COMPILER_A[offset], "stage3_byte": FIXED_COMPILER_B[offset]},
        )
        self.assertEqual(manifest["first_byte_mismatch"], comparison["first_difference"])
        fixed = manifest["fixed_point"]
        self.assertEqual(fixed["status"], "failed")
        self.assertEqual(fixed["first_difference"], comparison["first_difference"])
        # Production, seed-freeness, host independence and conformance can all
        # be ok while the fixed-point verdict is failed: self_hosted stays false.
        self.assertEqual(manifest["seed_free"]["status"], "ok")
        self.assertEqual(manifest["semantic_host_free"]["status"], "ok")
        self.assertEqual(manifest["stage_conformance"]["status"], "ok")
        self.assertIsNone(manifest["first_failure"])
        report = (out / "report.md").read_text(encoding="utf-8")
        self.assertIn("overall_status: **stage2_stage3_mismatch**", report)
        self.assertIn("self_hosted: **false**", report)
        self.assertIn(VERDICT_LINE["fixed_point"] % "failed", report)

    def test_double_conformance_failure_blocks_self_hosted(self) -> None:
        out = self._out("conformance-failure")
        manifest = _run_stages_with_double(
            out,
            abi_answers=self._success_answers(),
            document_answers=_document_failure_for(FIXED_STAGE1, FIXED_COMPILER_A),
            conformance_failures={"stage3": "buffer_read_and_add"},
        )
        self.assertEqual(manifest["overall_status"], "stage_conformance_failed")
        self.assertIs(manifest["self_hosted"], False)
        self.assertEqual(manifest["fixed_point"]["status"], "ok")
        self.assertEqual(manifest["seed_free"]["status"], "ok")
        self.assertEqual(manifest["semantic_host_free"]["status"], "ok")
        conformance = manifest["stage_conformance"]
        self.assertEqual(conformance["status"], "failed")
        self.assertEqual(conformance["first_failure"], {"stage": "stage3", "case": "buffer_read_and_add"})
        self.assertEqual(conformance["stages"]["stage1"]["status"], "ok")
        self.assertEqual(conformance["stages"]["stage2"]["status"], "ok")
        self.assertEqual(conformance["stages"]["stage3"]["status"], "failed")
        self.assertEqual(
            manifest["first_failure"],
            {
                "kind": "stage_conformance_failure",
                "stage": "stage3",
                "case": "buffer_read_and_add",
                "message": "a stage artifact failed the fixed conformance suite",
            },
        )
        report = (out / "report.md").read_text(encoding="utf-8")
        self.assertIn("overall_status: **stage_conformance_failed**", report)
        self.assertIn("self_hosted: **false**", report)
        self.assertIn(VERDICT_LINE["stage_conformance"] % "failed", report)

    def test_double_smoke_mismatch_is_detected_by_conformance(self) -> None:
        out = self._out("smoke-mismatch")
        manifest = _run_stages_with_double(
            out,
            abi_answers=self._success_answers(),
            document_answers=_document_failure_for(FIXED_STAGE1, FIXED_COMPILER_A),
            smoke_results={FIXED_STAGE1: {"ok": False, "values": [99], "expected": [4]}},
            conformance_failures={"stage1": "smoke_add_one"},
        )
        s1 = manifest["stages"]["stage1"]
        self.assertEqual(s1["status"], "ok")  # the artifact was still produced
        self.assertIs(s1["smoke"]["ok"], False)
        self.assertEqual(s1["smoke"]["values"], [99])
        self.assertEqual(manifest["overall_status"], "stage_conformance_failed")
        self.assertIs(manifest["self_hosted"], False)
        self.assertEqual(manifest["stage_conformance"]["first_failure"]["stage"], "stage1")
        self.assertEqual(manifest["fixed_point"]["status"], "ok")
        self.assertEqual(manifest["seed_free"]["status"], "ok")

    def test_double_forbidden_dependency_fails_seed_free_and_semantic_host_free(self) -> None:
        bad_host10 = {
            "status": "failed",
            "path": "bootstrap/host10.mjs",
            "imports": ["./host.mjs"],
            "relative_imports": ["./host.mjs"],
            "forbidden_imports": ["./host.mjs"],
            "legacy_host_reference": True,
        }
        out = self._out("bad-host10")
        manifest = _run_stages_with_double(
            out,
            abi_answers=self._success_answers(),
            document_answers=_document_failure_for(FIXED_STAGE1, FIXED_COMPILER_A),
            host10_static=bad_host10,
        )
        self.assertEqual(manifest["seed_free"]["status"], "failed")
        self.assertEqual(manifest["semantic_host_free"]["status"], "failed")
        # seed_free is checked before semantic_host_free in overall_status.
        self.assertEqual(manifest["overall_status"], "seed_free_failed")
        self.assertIs(manifest["self_hosted"], False)
        self.assertEqual(manifest["fixed_point"]["status"], "ok")
        self.assertEqual(manifest["stage_conformance"]["status"], "ok")
        self.assertEqual(manifest["first_failure"]["kind"], "seed_free_failed")

    def test_double_bad_abi_dependency_fails_semantic_host_free_only(self) -> None:
        bad_abi = {
            "status": "failed",
            "path": "bootstrap/abi.py",
            "imports": ["bootstrap.host"],
            "relative_imports": [],
            "forbidden_imports": ["bootstrap.host"],
            "legacy_host_reference": False,
        }
        out = self._out("bad-abi")
        manifest = _run_stages_with_double(
            out,
            abi_answers=self._success_answers(),
            document_answers=_document_failure_for(FIXED_STAGE1, FIXED_COMPILER_A),
            abi_static=bad_abi,
        )
        self.assertEqual(manifest["seed_free"]["status"], "ok")
        self.assertEqual(manifest["semantic_host_free"]["status"], "failed")
        self.assertEqual(manifest["overall_status"], "semantic_host_free_failed")
        self.assertIs(manifest["self_hosted"], False)
        self.assertEqual(manifest["first_failure"]["kind"], "semantic_host_free_failed")

    def test_double_isolated_launcher_failure_and_not_run(self) -> None:
        for isolated_status, overall in (
            ("failed", "semantic_host_free_failed"),
            ("not_run", "semantic_host_free_incomplete"),
        ):
            with self.subTest(isolated_status=isolated_status):
                out = self._out("isolated-" + isolated_status)
                manifest = _run_stages_with_double(
                    out,
                    abi_answers=self._success_answers(),
                    document_answers=_document_failure_for(FIXED_STAGE1, FIXED_COMPILER_A),
                    isolated_result={"status": isolated_status, "reason": "fixed isolated failure"},
                )
                self.assertEqual(manifest["seed_free"]["status"], "ok")
                self.assertEqual(manifest["semantic_host_free"]["status"], isolated_status)
                self.assertEqual(manifest["overall_status"], overall)
                self.assertIs(manifest["self_hosted"], False)
                self.assertEqual(manifest["fixed_point"]["status"], "ok")
                self.assertEqual(manifest["stage_conformance"]["status"], "ok")

    def test_double_validation_failures_are_not_success(self) -> None:
        out = self._out("validation-failed")
        manifest = _run_stages_with_double(
            out,
            abi_answers=self._success_answers(),
            document_answers=_document_failure_for(FIXED_STAGE1, FIXED_COMPILER_A),
            validate_failed_for=("stage3",),
        )
        self.assertEqual(manifest["overall_status"], "validation_failed")
        self.assertIs(manifest["self_hosted"], False)
        self.assertEqual(manifest["stages"]["stage3"]["artifact"]["wasm_validate"]["status"], "failed")

        out = self._out("validation-not-run")
        manifest = _run_stages_with_double(
            out,
            abi_answers=self._success_answers(),
            document_answers=_document_failure_for(FIXED_STAGE1, FIXED_COMPILER_A),
            validate_not_run_for=("stage2",),
        )
        self.assertEqual(manifest["overall_status"], "validation_incomplete")
        self.assertIs(manifest["self_hosted"], False)
        self.assertEqual(manifest["stages"]["stage2"]["artifact"]["wasm_validate"]["status"], "not_run")

    def test_double_stage1_c0_failure_blocks_later_stages(self) -> None:
        out = self._out("stage1-failure")
        manifest = _run_stages_with_double(
            out,
            abi_answers={},
            document_answers={},
            c0_error="fixed C0 failure",
        )
        self.assertEqual(manifest["overall_status"], "failed_at_stage1")
        self.assertIs(manifest["self_hosted"], False)
        s1 = manifest["stages"]["stage1"]
        self.assertEqual(s1["status"], "failed")
        self.assertEqual(s1["first_failure"]["kind"], "c0_compile_error")
        self.assertIn("fixed C0 failure", s1["first_failure"]["message"])
        for name in ("stage2", "stage3"):
            self.assertEqual(manifest["stages"][name]["status"], "not_run")
            self.assertIsNone(manifest["stages"][name]["artifact"])
        self.assertEqual(manifest["comparison"]["status"], "not_run")
        self.assertEqual(list((out / "stage2").iterdir()), [])
        self.assertEqual(list((out / "stage3").iterdir()), [])
        self.assertEqual(manifest["fixed_point"]["status"], "not_run")
        self.assertEqual(manifest["seed_free"]["status"], "not_run")
        self.assertEqual(manifest["stage_conformance"]["status"], "not_run")
        self.assertEqual(manifest["semantic_host_free"]["status"], "not_run")
        self.assertEqual(manifest["first_failure"], s1["first_failure"])

    def test_double_host_error_from_new_abi_is_recorded_as_failure(self) -> None:
        abi = {(FIXED_STAGE1, FIXED_SOURCE): RuntimeError("host10 trapped")}
        out = self._out("abi-host-error")
        manifest = _run_stages_with_double(
            out,
            abi_answers=abi,
            document_answers=_document_failure_for(FIXED_STAGE1),
        )
        s2 = manifest["stages"]["stage2"]
        self.assertEqual(s2["status"], "failed")
        self.assertEqual(s2["first_failure"]["kind"], "host_error")
        self.assertIn("host10 trapped", s2["first_failure"]["message"])
        self.assertEqual(manifest["overall_status"], "failed_at_stage2")
        self.assertIs(manifest["self_hosted"], False)

    def test_double_capacity_and_invalid_request_failures_are_distinct(self) -> None:
        for answer, kind in (
            (
                {"status": 1, "ok": False, "error": 0xFFFFFFFF, "error_name": "capacity", "position": 0,
                 "required_bytes": 999, "capacity": 32, "message": "workspace capacity too small"},
                "capacity_failure",
            ),
            (
                {"status": 3, "ok": False, "error": 0xFFFFFFFF, "error_name": "invalid_request", "position": 0,
                 "message": "compiler rejected the request as invalid"},
                "invalid_request",
            ),
        ):
            with self.subTest(kind=kind):
                out = self._out(kind)
                manifest = _run_stages_with_double(
                    out,
                    abi_answers={(FIXED_STAGE1, FIXED_SOURCE): answer},
                    document_answers=_document_failure_for(FIXED_STAGE1),
                )
                failure = manifest["stages"]["stage2"]["first_failure"]
                self.assertEqual(failure["kind"], kind)
                self.assertEqual(manifest["overall_status"], "failed_at_stage2")
                self.assertIs(manifest["self_hosted"], False)

    def test_cli_exit_codes_follow_the_manifest_contract(self) -> None:
        cases = [
            ("success", 0, {"overall_status": "success", "self_hosted": True}),
            ("failed_at_stage2", 1, {"overall_status": "failed_at_stage2", "self_hosted": False}),
            ("failed_at_stage3", 1, {"overall_status": "failed_at_stage3", "self_hosted": False}),
            ("stage2_stage3_mismatch", 1, {"overall_status": "stage2_stage3_mismatch", "self_hosted": False}),
            ("stage_conformance_failed", 1, {"overall_status": "stage_conformance_failed", "self_hosted": False}),
            ("seed_free_failed", 1, {"overall_status": "seed_free_failed", "self_hosted": False}),
            ("semantic_host_free_failed", 1, {"overall_status": "semantic_host_free_failed", "self_hosted": False}),
            ("validation_incomplete", 1, {"overall_status": "validation_incomplete", "self_hosted": False}),
        ]
        for name, expected_rc, fields in cases:
            with self.subTest(overall_status=name):
                manifest = {"schema": SCHEMA, "output_dir": "/tmp/fool-fixed", **fields}
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(stage, "run_stages", lambda out=None, rules=None, m=manifest: m):
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        rc = stage.main(["--json"])
                self.assertEqual(rc, expected_rc, err.getvalue())
                self.assertEqual(json.loads(out.getvalue()), manifest)

        def boom(out=None, rules=None):
            raise RuntimeError("fixed runner error")

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(stage, "run_stages", boom):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = stage.main(["--json"])
        self.assertEqual(rc, 2)
        self.assertIn("fixed runner error", err.getvalue())


# ---------------------------------------------------------------------------
# Verdict helpers and static checks in isolation
# ---------------------------------------------------------------------------


def _fake_stage(status: str, host: str = "bootstrap/host10.mjs", artifact: bool = True) -> dict:
    record = {"status": status, "artifact": {"path": "x"} if artifact and status == "ok" else None}
    if status == "ok":
        record["attempts"] = [
            {"mode": "document", "host": "bootstrap/host.mjs", "status": "failed"},
            {"mode": "single_module", "host": host, "status": "ok"},
        ]
    return record


def _fake_verdicts(**overrides: str) -> dict:
    verdicts = {key: {"status": "ok"} for key in VERDICT_KEYS}
    for key, status in overrides.items():
        verdicts[key] = {"status": status}
    return verdicts


class VerdictUnitTests(unittest.TestCase):
    def test_static_checks_of_the_real_new_host_files(self) -> None:
        host10 = stage._static_host10_check()
        self.assertEqual(host10["status"], "ok", host10)
        self.assertEqual(host10["imports"], ["node:fs"])
        self.assertIs(host10["legacy_host_reference"], False)
        abi = stage._static_abi_check()
        self.assertEqual(abi["status"], "ok", abi)
        self.assertIs(abi["legacy_host_reference"], False)
        self.assertEqual(abi["relative_imports"], [])
        self.assertEqual(abi["forbidden_imports"], [])

    def test_fixed_point_verdict(self) -> None:
        ok = stage._fixed_point_verdict({"status": "identical", "bytes": 3, "sha256": "abc"})
        self.assertEqual(ok, {"status": "ok", "bytes": 3, "sha256": "abc"})
        diff = {"status": "different", "first_difference": {"offset": 1}, "stage2": {"bytes": 3}, "stage3": {"bytes": 4}}
        failed = stage._fixed_point_verdict(diff)
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["first_difference"], {"offset": 1})
        self.assertEqual(stage._fixed_point_verdict({"status": "not_run", "reason": "r"})["status"], "not_run")

    def test_seed_free_verdict(self) -> None:
        stages = {
            "stage2": _fake_stage("ok"),
            "stage3": _fake_stage("ok"),
        }
        good_static = {"status": "ok"}
        self.assertEqual(stage._seed_free_verdict(stages, 2, 0, good_static)["status"], "ok")
        # C0/MoonBit invoked while generating Stage2/3 is a regression.
        failed = stage._seed_free_verdict(stages, 2, 1, good_static)
        self.assertEqual(failed["status"], "failed")
        self.assertIn("C0 was invoked", failed["reason"])
        # Stage2/3 produced by another host (for example legacy host.mjs).
        wrong_host = {"stage2": _fake_stage("ok", host="bootstrap/host.mjs"), "stage3": _fake_stage("ok")}
        self.assertEqual(stage._seed_free_verdict(wrong_host, 2, 0, good_static)["status"], "failed")
        self.assertEqual(stage._seed_free_verdict(stages, 2, 0, {"status": "failed"})["status"], "failed")
        # Missing Stage3 artifact: not_run, never ok.
        missing = {"stage2": _fake_stage("ok"), "stage3": _fake_stage("failed", artifact=False)}
        self.assertEqual(stage._seed_free_verdict(missing, 2, 0, good_static)["status"], "not_run")

    def test_semantic_host_free_verdict(self) -> None:
        ok = {"status": "ok"}
        bad = {"status": "failed"}
        self.assertEqual(stage._semantic_host_free_verdict(ok, ok, ok)["status"], "ok")
        self.assertEqual(stage._semantic_host_free_verdict(bad, ok, ok)["status"], "failed")
        self.assertEqual(stage._semantic_host_free_verdict(ok, bad, ok)["status"], "failed")
        self.assertEqual(stage._semantic_host_free_verdict(ok, ok, {"status": "failed"})["status"], "failed")
        self.assertEqual(stage._semantic_host_free_verdict(ok, ok, {"status": "not_run"})["status"], "not_run")

    def test_stage_conformance_verdict(self) -> None:
        ok = {"status": "ok", "cases": [{"name": "c", "status": "ok"}]}
        self.assertEqual(
            stage._stage_conformance_verdict({"stage1": ok, "stage2": ok, "stage3": ok})["status"], "ok"
        )
        failed_case = {"status": "failed", "cases": [{"name": "bad_case", "status": "failed"}]}
        verdict = stage._stage_conformance_verdict({"stage1": ok, "stage2": failed_case, "stage3": ok})
        self.assertEqual(verdict["status"], "failed")
        self.assertEqual(verdict["first_failure"], {"stage": "stage2", "case": "bad_case"})
        missing = {"status": "not_run", "cases": []}
        self.assertEqual(
            stage._stage_conformance_verdict({"stage1": ok, "stage2": ok, "stage3": missing})["status"], "not_run"
        )

    def test_overall_status_requires_every_verdict(self) -> None:
        stages = {
            "stage1": {"status": "ok", "artifact": {"wasm_validate": {"status": "ok"}}},
            "stage2": {"status": "ok", "artifact": {"wasm_validate": {"status": "ok"}}},
            "stage3": {"status": "ok", "artifact": {"wasm_validate": {"status": "ok"}}},
        }
        identical = {"status": "identical"}
        self.assertEqual(stage._overall_status(stages, identical, _fake_verdicts()), "success")

        def mutated(**changes):
            copy = json.loads(json.dumps(stages))
            for path, value in changes.items():
                stage_name, _, field = path.partition("__")
                if field:
                    copy[stage_name][field] = value
                else:
                    copy[stage_name] = value
            return copy

        self.assertEqual(
            stage._overall_status(mutated(stage1__status="failed"), identical, _fake_verdicts()),
            "failed_at_stage1",
        )
        self.assertEqual(
            stage._overall_status(mutated(stage2__status="failed"), identical, _fake_verdicts()),
            "failed_at_stage2",
        )
        self.assertEqual(
            stage._overall_status(mutated(stage3__status="failed"), identical, _fake_verdicts()),
            "failed_at_stage3",
        )
        self.assertEqual(
            stage._overall_status(stages, {"status": "different"}, _fake_verdicts()),
            "stage2_stage3_mismatch",
        )
        self.assertEqual(
            stage._overall_status(
                mutated(stage3__artifact={"wasm_validate": {"status": "failed"}}), identical, _fake_verdicts()
            ),
            "validation_failed",
        )
        self.assertEqual(
            stage._overall_status(
                mutated(stage2__artifact={"wasm_validate": {"status": "not_run"}}), identical, _fake_verdicts()
            ),
            "validation_incomplete",
        )
        expected = {
            ("stage_conformance", "failed"): "stage_conformance_failed",
            ("stage_conformance", "not_run"): "stage_conformance_incomplete",
            ("seed_free", "failed"): "seed_free_failed",
            ("seed_free", "not_run"): "seed_free_incomplete",
            ("semantic_host_free", "failed"): "semantic_host_free_failed",
            ("semantic_host_free", "not_run"): "semantic_host_free_incomplete",
        }
        for (key, status), overall in expected.items():
            with self.subTest(key=key, status=status):
                self.assertEqual(
                    stage._overall_status(stages, identical, _fake_verdicts(**{key: status})), overall
                )


if __name__ == "__main__":
    unittest.main()
