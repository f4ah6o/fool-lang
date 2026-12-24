#!/usr/bin/env python3
"""unittest wrapper for Draft 15 independent QA."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
HARNESS = ROOT / "qa" / "draft15_independent.py"
SELECTED_GROUPS: list[str] = ["model", "struct", "replay", "mutation"]


class Draft15QATest(unittest.TestCase):
    def test_selected_groups(self) -> None:
        cmd = [sys.executable, str(HARNESS)]
        for g in SELECTED_GROUPS:
            cmd.extend(["--group", g])
        proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, timeout=600)
        if proc.returncode != 0:
            self.fail(
                f"draft15_independent.py exited {proc.returncode}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--group", action="append", default=None)
    args, remaining = parser.parse_known_args()
    if args.group:
        SELECTED_GROUPS = args.group
    unittest.main(argv=[sys.argv[0], *remaining])
