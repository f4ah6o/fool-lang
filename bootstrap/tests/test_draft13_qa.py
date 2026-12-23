"""Draft 13 independent QA entry point (task F).

Run from the repository root with the project interpreter::

    .venv/bin/python bootstrap/tests/test_draft13_qa.py -v
    .venv/bin/python bootstrap/tests/test_draft13_qa.py --group model --group struct
    .venv/bin/python bootstrap/tests/test_draft13_qa.py --group gpu --json logs/draft13-qa-report.json

The checks live in ``qa/draft13_independent.py``.  Every check becomes one
unittest case; the JSON report is the detailed data report from the harness.

Exit status: 0 when every selected check PASSed; 1 when any executed check
FAILed or timed out; 77 when nothing failed but at least one check was
UNAVAILABLE (missing GPU dependency, missing baseline or tool).  A skipped or
unavailable check is never counted as PASS, matching qa/README.md.

Expected values are independent: Python arithmetic, hand-written rule tables,
fresh CPU Stage2/Stage3 compilers and Node's WebAssembly engine.  The
implementation under test is only called through its public API.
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

from qa import draft13_independent as qa  # noqa: E402


TIMEOUT = float(os.environ.get("FOOL_D13_TIMEOUT", "600"))


class QaCheck(unittest.TestCase):
    def __init__(self, ch: dict):
        super().__init__("run_check")
        self.ch = ch
        self.observed: dict | None = None
        self.unavailable: str | None = None
        self.failure: str | None = None
        self.timed_out: bool = False

    def id(self) -> str:
        return f"{self.ch['group']}.{self.ch['name']}"

    def __str__(self) -> str:
        return self.id()

    def shortDescription(self) -> str:
        return self.id()

    def run_check(self) -> None:
        # Each check runs in its own subprocess with a timeout, so a hung
        # implementation is reported as FAIL (timeout) instead of hanging.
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


def build_suite(groups: list[str]) -> list[QaCheck]:
    return [QaCheck(ch) for ch in qa.CHECKS if not groups or ch["group"] in groups]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", action="append", default=[], choices=qa.GROUPS)
    parser.add_argument("--json", default=None, help="write the detailed JSON report here")
    parser.add_argument("--timeout", type=float, default=None, help="per-check timeout seconds (default FOOL_D13_TIMEOUT or 600)")
    parser.add_argument("-v", "--verbose", action="store_true")
    args, _rest = parser.parse_known_args(argv)
    if args.timeout is not None:
        global TIMEOUT
        TIMEOUT = args.timeout
    cases = build_suite(args.group)
    suite = unittest.TestSuite(cases)
    runner = unittest.TextTestRunner(verbosity=2 if args.verbose else 1)
    result = runner.run(suite)
    skipped = {str(case): reason for case, reason in result.skipped}
    failed = {str(case): tb for case, tb in result.failures}
    counts = {"PASS": 0, "FAIL": 0, "UNAVAILABLE": 0, "TIMEOUT": 0}
    rows = []
    for case in cases:
        key = str(case)
        if key in skipped:
            status, detail = "UNAVAILABLE", skipped[key]
            counts["UNAVAILABLE"] += 1
        elif key in failed:
            status, detail = "FAIL", case.failure or ""
            counts["FAIL"] += 1
            if case.timed_out:
                counts["TIMEOUT"] += 1
        else:
            status, detail = "PASS", None
            counts["PASS"] += 1
        print(f"[{status}] {key}" + (f" - {detail.splitlines()[0][:300]}" if detail and status != "PASS" else ""), flush=True)
        rows.append({"group": case.ch["group"], "name": case.ch["name"], "needs_gpu": case.ch["needs_gpu"], "status": status,
                     "timed_out": case.timed_out, "reason": detail[:1500] if status != "PASS" and detail else None, "data": case.observed})
    exit_code = 1 if counts["FAIL"] else 77 if counts["UNAVAILABLE"] else 0
    report = {
        "schema": "fool-draft13-qa/1",
        "source": "bootstrap/tests/test_draft13_qa.py",
        "environment": {"python": sys.version.split()[0], "node": qa.NODE, "wasm_validate": qa.shutil.which("wasm-validate")},
        "selected_groups": args.group or list(qa.GROUPS),
        "checks": rows,
        "counts": counts,
        "exit": exit_code,
        "unexecuted": [r["name"] for r in rows if r["status"] != "PASS"],
    }
    print(f"counts: {counts} exit {exit_code}", flush=True)
    if args.json:
        path = Path(args.json)
        if not path.is_absolute():
            path = ROOT / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
