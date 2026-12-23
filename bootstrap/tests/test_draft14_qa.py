"""Draft 14 independent QA unittest entry point.

Run from the repository root::

    python -m unittest -v bootstrap.tests.test_draft14_qa
    python bootstrap/tests/test_draft14_qa.py --group model --group struct --group replay -v
    python bootstrap/tests/test_draft14_qa.py --group gpu --json logs/draft14-qa-gpu.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from qa import draft14_independent as qa  # noqa: E402

TIMEOUT = float(os.environ.get("FOOL_D14_TIMEOUT", "600"))


class Draft14QaCheck(unittest.TestCase):
    def __init__(self, ch: dict):
        super().__init__("run_check")
        self.ch = ch
        self.observed: dict | None = None
        self.unavailable: str | None = None
        self.failure: str | None = None
        self.timed_out: bool = False

    def id(self) -> str:
        return self.ch["name"]

    def __str__(self) -> str:
        return self.id()

    def run_check(self) -> None:
        row = qa.run_one(self.ch["name"], TIMEOUT)
        status = row.get("status")
        if status == "UNAVAILABLE":
            self.unavailable = row.get("reason", "")
            self.skipTest(f"UNAVAILABLE (not-run, never PASS): {self.unavailable}")
        if status == "FAIL":
            self.failure = row.get("error", "failed")
            self.timed_out = bool(row.get("timed_out"))
            self.fail(self.failure)
        self.observed = row.get("data")


def load_tests(loader: unittest.TestLoader, tests: unittest.TestSuite, pattern: str | None) -> unittest.TestSuite:
    suite = unittest.TestSuite()
    for ch in qa.CHECKS:
        suite.addTest(Draft14QaCheck(ch))
    return suite


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", action="append", default=[], choices=qa.GROUPS)
    parser.add_argument("--json", default=None)
    parser.add_argument("--timeout", type=float, default=None)
    parser.add_argument("-v", "--verbose", action="store_true")
    args, _rest = parser.parse_known_args(argv)
    if args.timeout is not None:
        global TIMEOUT
        TIMEOUT = args.timeout
    cases = [Draft14QaCheck(ch) for ch in qa.CHECKS if not args.group or ch["group"] in args.group]
    runner = unittest.TextTestRunner(verbosity=2 if args.verbose else 1)
    result = runner.run(unittest.TestSuite(cases))
    skipped = {str(c): r for c, r in result.skipped}
    failed = {str(c): tb for c, tb in result.failures}
    counts = {"PASS": 0, "FAIL": 0, "UNAVAILABLE": 0, "TIMEOUT": 0}
    rows = []
    for c in cases:
        k = str(c)
        if k in skipped:
            st, detail = "UNAVAILABLE", skipped[k]
            counts["UNAVAILABLE"] += 1
        elif k in failed:
            st, detail = "FAIL", c.failure or ""
            counts["FAIL"] += 1
            if c.timed_out:
                counts["TIMEOUT"] += 1
        else:
            st, detail = "PASS", None
            counts["PASS"] += 1
        rows.append({"group": c.ch["group"], "name": c.ch["name"], "status": st, "reason": detail, "data": c.observed})
    exit_code = 1 if counts["FAIL"] else 77 if counts["UNAVAILABLE"] else 0
    if args.json:
        p = Path(args.json)
        if not p.is_absolute():
            p = ROOT / p
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"schema": "fool-draft14-qa/1", "counts": counts, "exit": exit_code, "checks": rows}, indent=2) + "\n", encoding="utf-8")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
