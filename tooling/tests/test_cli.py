"""CLI tests over real stdin/stdout using production Seed rules by default."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from tooling import cli
from tooling.rules_loader import RulesUnavailable

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "frontend" / "fixtures" / "v1_rules.json"
BASE = "fn f(x:u32)->u32{return 1+x*2}"
BASE_FORMATTED = "fn f(x: u32) -> u32 {\n  return 1 + x * 2\n}\n"


def run_cli(args, data: bytes, cwd=ROOT):
    return subprocess.run(
        [sys.executable, "-m", "tooling.cli", *args],
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(cwd),
        timeout=30,
    )


class CliTests(unittest.TestCase):
    def test_check_default_rules_real_seed(self):
        proc = run_cli(["check"], BASE.encode("utf-8"))
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertEqual(proc.stderr, b"")
        result = json.loads(proc.stdout.decode("utf-8"))
        expected = json.loads((ROOT / "conformance" / "expected_v1.json").read_text(encoding="utf-8"))
        self.assertEqual(result["tokens"], expected["tokens"])
        self.assertEqual(result["ir"], expected["ir"])
        self.assertEqual(result["diagnostics"], [])
        self.assertEqual(result["tree"]["functions"][0]["name"], "f")
        self.assertIn("trivia", result)
        self.assertIn("missing", result)

    def test_check_explicit_fixture_matches_production_rules(self):
        real = run_cli(["check"], BASE.encode("utf-8"))
        fixture = run_cli(["check", "--rules", str(FIXTURE)], BASE.encode("utf-8"))
        self.assertEqual(real.returncode, 0)
        self.assertEqual(fixture.returncode, 0)
        self.assertEqual(real.stdout, fixture.stdout)

    def test_check_type_mismatch_range(self):
        source = "fn f(x:u32)->u32{return x*true}"
        proc = run_cli(["check"], source.encode("utf-8"))
        self.assertEqual(proc.returncode, 0)
        result = json.loads(proc.stdout)
        self.assertEqual(result["diagnostics"], [{"code": "E0002", "severity": "error", "start": 26, "end": 30, "args": []}])
        self.assertEqual(result["ir"], [])

    def test_check_utf8_source_and_emoji_offsets(self):
        source = "fn f(x:u32)->u32{return /*😀*/ x*true} // 日本語"
        proc = run_cli(["check"], source.encode("utf-8"))
        self.assertEqual(proc.returncode, 0)
        result = json.loads(proc.stdout.decode("utf-8"))
        diag = result["diagnostics"][0]
        self.assertEqual(diag["code"], "E0002")
        prefix = source[: source.index("true")]
        self.assertEqual(diag["start"], len(prefix.encode("utf-8")))
        self.assertEqual(diag["end"], len((prefix + "true").encode("utf-8")))
        self.assertEqual([t["text"] for t in result["trivia"] if t["kind"] != "whitespace"], ["/*😀*/", "// 日本語"])

    def test_format_command(self):
        proc = run_cli(["format"], BASE.encode("utf-8"))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.decode("utf-8"), BASE_FORMATTED)
        # Syntax error: exact original bytes, non-destructive.
        broken = "fn f(x:u32)->u32{return 1+x*}  \r\n"
        proc = run_cli(["format"], broken.encode("utf-8"))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.decode("utf-8"), broken)

    def test_lint_command(self):
        proc = run_cli(["lint"], "fn f(x:u32)->u32{return x*1}".encode("utf-8"))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout), [{"code": "W0001", "severity": "warning", "start": 24, "end": 27, "args": []}])
        proc = run_cli(["lint"], "fn f(x:u32)->u32{return x*true}".encode("utf-8"))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout), [{"code": "E0002", "severity": "error", "start": 26, "end": 30, "args": []}])

    def test_reverse_flag_same_result(self):
        source = "fn f(x:u32)->u32{return 1+x*}\nfn g(y:u32)->u32{return y*true}"
        forward = run_cli(["check"], source.encode("utf-8"))
        backward = run_cli(["check", "--reverse"], source.encode("utf-8"))
        self.assertEqual(forward.returncode, 0)
        self.assertEqual(backward.returncode, 0)
        self.assertEqual(json.loads(forward.stdout), json.loads(backward.stdout))

    def test_invalid_utf8_stdin_fails_cleanly(self):
        proc = run_cli(["check"], b"\xff\xfe")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("UTF-8", proc.stderr.decode("utf-8"))

    def test_missing_seed_returns_77_not_fixture_fallback(self):
        with mock.patch.object(cli, "load_default_rules", side_effect=RulesUnavailable("simulated missing seed")):
            with mock.patch("sys.stderr"):
                code = cli.main(["check"])
        self.assertEqual(code, 77)

    def test_missing_seed_in_real_subprocess_returns_77(self):
        # Run from repository root with a meta path finder that blocks seed imports, and
        # a stub stdin carrying valid source: the CLI must not fall back to a
        # fixture rule table when the Seed is missing.
        launcher = (
            "import sys, io, types\n"
            "class Block:\n"
            "    def find_spec(self, name, path=None, target=None):\n"
            "        if name == 'seed' or name.startswith('seed.'):\n"
            "            raise ImportError('seed hidden for test')\n"
            "        return None\n"
            "sys.meta_path.insert(0, Block())\n"
            "from tooling.cli import main\n"
            "fake = types.SimpleNamespace(buffer=io.BytesIO(b'fn f(x:u32)->u32{return 1+x*2}'))\n"
            "sys.stdin = fake\n"
            "sys.exit(main(['check']))\n"
        )
        proc = subprocess.run([sys.executable, "-c", launcher], cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        self.assertEqual(proc.returncode, 77, proc.stderr.decode("utf-8", "replace"))
        self.assertEqual(proc.stdout, b"")
        self.assertIn("unavailable", proc.stderr.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
