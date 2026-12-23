#!/usr/bin/env python3
"""Mutation checks for the independent QA suite (task F).

Each mutation is applied to a fresh temporary copy of the implementation; the
real working tree is never edited.  The QA runner is then executed against the
isolated copy.  A mutation is "killed" only when the runner exits 1 and at
least one test in the expected failure area fails.

Usage (from repository root):
    .venv/bin/python qa/mutation_check.py
    .venv/bin/python qa/mutation_check.py --only M01 --only M03
    .venv/bin/python qa/mutation_check.py --json qa/reports/mutation_report.json
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

QA_DIR = Path(__file__).resolve().parent
REAL_FOOL = QA_DIR.parent
RUNNER = QA_DIR / "run_conformance.py"

IGNORE = shutil.ignore_patterns(
    ".venv", ".cache", ".git", "qa", "conformance", "logs", "research", "spec",
    "original", "__pycache__", ".pytest_cache", "*.pyc", "_build",
)

# Each entry: id, title, file, old, new, expected_fail_prefixes
MUTATIONS = [
    {
        "id": "M01",
        "title": "rules: reverse precedence of + and * in language/v1.fool",
        "file": "language/v1.fool",
        "old": "  if col == 1 {\n    if row == 0 { return 10 }\n    if row == 1 { return 20 }\n  }\n",
        "new": "  if col == 1 {\n    if row == 0 { return 20 }\n    if row == 1 { return 10 }\n  }\n",
        "expected_fail_prefixes": [
            "seed.load_rules.default_equals_contract",
            "frontend.analyze.with_loaded_rules",
            "cli.check.section11_base",
            "lsp.formatting.section11",
        ],
    },
    {
        "id": "M02",
        "title": "rules: swap Add/Mul meaning IDs for + and * in language/v1.fool",
        "file": "language/v1.fool",
        "old": "  if col == 3 {\n    if row == 0 { return 1 }\n    if row == 1 { return 2 }\n  }\n",
        "new": "  if col == 3 {\n    if row == 0 { return 2 }\n    if row == 1 { return 1 }\n  }\n",
        "expected_fail_prefixes": [
            "seed.load_rules.default_equals_contract",
            "frontend.analyze.with_loaded_rules",
            "cli.check.section11_base",
            "lsp.hover.multiplication_has_type_u32",
            "lsp.diagnostics.linter_warning_x_times_1",
        ],
    },
    {
        "id": "M03",
        "title": "placement: overflow boundary > becomes >= (rejects total == u32 max)",
        "file": "placement.py",
        "old": "        if total > U32_MAX:\n",
        "new": "        if total >= U32_MAX:\n",
        "expected_fail_prefixes": ["placement.layout.max_total."],
    },
    {
        "id": "M04",
        "title": "placement: owners bisect boundary shifts j to j-1",
        "file": "placement.py",
        "old": "        i = bisect_right(offsets, j) - 1\n",
        "new": "        i = bisect_right(offsets, j - 1) - 1\n",
        "expected_fail_prefixes": ["placement.owners.section13_mixed_lengths"],
    },
    {
        "id": "M05",
        "title": "linter: W0001 literal boundary changes right.value == 1 to == 2",
        "file": "frontend/analyzer.py",
        "old": "                and right.value == 1\n",
        "new": "                and right.value == 2\n",
        "expected_fail_prefixes": [
            "frontend.analyze.linter.x_times_1_warns_once",
            "frontend.analyze.linter.x_times_2_no_warning",
            "lsp.diagnostics.linter_warning_x_times_1",
        ],
    },
    {
        "id": "M06",
        "title": "numeric boundary: E0004 check > U32_MAX becomes >= U32_MAX",
        "file": "frontend/analyzer.py",
        "old": "            if expr.value > U32_MAX or expr.value < 0:\n",
        "new": "            if expr.value >= U32_MAX or expr.value < 0:\n",
        "expected_fail_prefixes": ["frontend.analyze.generalization.maximum_u32_literal"],
    },
    {
        "id": "M07",
        "title": "diagnostic range: E0002 for bool literal ends one byte early",
        "file": "frontend/analyzer.py",
        "old": "        actual = TYPE_BOOL\n        ok = True\n        if expected not in (0, TYPE_BOOL):\n            self._error(\"E0002\", expr.start, expr.end)\n",
        "new": "        actual = TYPE_BOOL\n        ok = True\n        if expected not in (0, TYPE_BOOL):\n            self._error(\"E0002\", expr.start, expr.end - 1)\n",
        "expected_fail_prefixes": [
            "frontend.analyze.diagnostic.mul_type_mismatch_true",
            "cli.check.mul_type_mismatch_true",
            "lsp.diagnostics.type_mismatch_true_span",
        ],
    },
    {
        "id": "M08",
        "title": "diagnostic range: missing RHS points at next token end instead of its start",
        "file": "frontend/parser.py",
        "old": "            return self._missing_expr(tok.start)\n",
        "new": "            return self._missing_expr(tok.end)\n",
        "expected_fail_prefixes": [
            "frontend.analyze.diagnostic.missing_rhs_before_brace",
            "frontend.analyze.diagnostic.missing_rhs_of_plus",
            "lsp.diagnostics.missing_rhs_after_change",
        ],
    },
    {
        "id": "M09",
        "title": "formatter: remove spaces around binary operators",
        "file": "frontend/formatter.py",
        "old": "            self.sep[expr.op_tok] = \" \"\n",
        "new": "            self.sep[expr.op_tok] = \"\"\n",
        "expected_fail_prefixes": [
            "frontend.format.section11_base",
            "lsp.formatting.section11",
        ],
    },
    {
        "id": "M10",
        "title": "Wasm target: multiplication emitted as addition",
        "file": "targets/wasm.py",
        "old": "        out.append(OP_ADD if node.sem == ADD else OP_MUL)\n",
        "new": "        out.append(OP_ADD if node.sem == ADD else OP_ADD)\n",
        "expected_fail_prefixes": ["targets.wasm.section11_base"],
    },
    {
        "id": "M11",
        "title": "WGSL target: swap + and * operators",
        "file": "targets/wgsl.py",
        "old": "            op = \"+\" if item.sem == ADD else \"*\"\n",
        "new": "            op = \"*\" if item.sem == ADD else \"+\"\n",
        "expected_fail_prefixes": ["targets.wgsl.section11_base"],
    },
    {
        "id": "M12",
        "title": "Lean target: swap + and * operators",
        "file": "targets/lean.py",
        "old": "            op = \"+\" if item.sem == ADD else \"*\"\n",
        "new": "            op = \"*\" if item.sem == ADD else \"+\"\n",
        "expected_fail_prefixes": ["targets.lean.kernel_eval"],
    },
    {
        "id": "M13",
        "title": "v1 rule source: mul32 uses right shift instead of left shift",
        "file": "language/v1.fool",
        "old": "      acc = acc + (a << i)\n",
        "new": "      acc = acc + (a >> i)\n",
        "expected_fail_prefixes": ["seed.evaluate.section11_base"],
    },
]


def run_mutation(mutation, timeout):
    temp = Path(tempfile.mkdtemp(prefix="fool-mutant-%s-" % mutation["id"]))
    report_path = temp / "_qa_report.json"
    root = temp / "fool"
    started = time.time()
    try:
        shutil.copytree(REAL_FOOL, root, ignore=IGNORE)
        target = root / mutation["file"]
        if not target.is_file():
            return {"id": mutation["id"], "title": mutation["title"], "file": mutation["file"],
                    "status": "NOT_APPLICABLE", "detail": "target file missing", "elapsed": 0.0}
        original = target.read_text(encoding="utf-8")
        occurrences = original.count(mutation["old"])
        if occurrences != 1:
            return {"id": mutation["id"], "title": mutation["title"], "file": mutation["file"],
                    "status": "NOT_APPLICABLE",
                    "detail": "expected mutation text exactly once, found %d occurrences" % occurrences,
                    "elapsed": time.time() - started}
        target.write_text(original.replace(mutation["old"], mutation["new"], 1), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(RUNNER), "--root", str(root), "--json", str(report_path)],
            cwd=str(root), capture_output=True, text=True, timeout=timeout,
        )
        report = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else None
        failed = [item["id"] for item in report["results"] if item["status"] == "FAIL"] if report else []
        unavailable = [item["id"] for item in report["results"] if item["status"] == "UNAVAILABLE"] if report else []
        matched = sorted({prefix for prefix in mutation["expected_fail_prefixes"]
                          for test_id in failed if test_id.startswith(prefix)})
        killed = proc.returncode == 1 and bool(failed) and bool(matched)
        status = "KILLED" if killed else ("SURVIVED" if proc.returncode in (0, 77) else "KILLED_UNEXPECTED")
        result = {
            "id": mutation["id"], "title": mutation["title"], "file": mutation["file"],
            "old": mutation["old"], "new": mutation["new"],
            "status": status, "runner_exit_code": proc.returncode,
            "failed_count": len(failed), "failed_tests": failed[:80],
            "unavailable_count": len(unavailable),
            "expected_failure_prefixes": mutation["expected_fail_prefixes"],
            "matched_expected_prefixes": matched,
            "elapsed": round(time.time() - started, 2),
        }
        if status == "KILLED_UNEXPECTED":
            result["detail"] = "runner failed but no expected test prefix failed; stdout tail: %s" % proc.stdout[-500:]
        elif status == "SURVIVED":
            result["detail"] = "runner did not detect mutation (exit %s); stdout tail: %s" % (proc.returncode, proc.stdout[-500:])
        return result
    except subprocess.TimeoutExpired:
        return {"id": mutation["id"], "title": mutation["title"], "file": mutation["file"],
                "status": "SURVIVED", "detail": "runner timed out after %ss" % timeout, "elapsed": round(time.time() - started, 2)}
    finally:
        shutil.rmtree(temp, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", default=str(QA_DIR / "reports" / "mutation_report.json"))
    parser.add_argument("--only", action="append", help="mutation id to run (repeatable)")
    parser.add_argument("--timeout", type=int, default=300, help="per-mutant runner timeout seconds")
    args = parser.parse_args(argv)
    selected = [m for m in MUTATIONS if not args.only or m["id"] in args.only]
    if args.only:
        unknown = set(args.only) - {m["id"] for m in MUTATIONS}
        if unknown:
            print("unknown mutation ids: %s" % ", ".join(sorted(unknown)), file=sys.stderr)
            return 2
    results = []
    for mutation in selected:
        result = run_mutation(mutation, args.timeout)
        results.append(result)
        line = "[%s] %s %s" % (result["status"], result["id"], result["title"])
        if result.get("failed_tests"):
            line += " :: failed=%d first=%s" % (result["failed_count"], ", ".join(result["failed_tests"][:5]))
        if result.get("detail"):
            line += " :: " + result["detail"].splitlines()[0][:240]
        print(line, flush=True)
    counts = {}
    for result in results:
        counts[result["status"]] = counts.get(result["status"], 0) + 1
    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "source_root": str(REAL_FOOL), "runner": str(RUNNER),
        "summary": {"total": len(results), **counts},
        "mutations": results,
    }
    out = Path(args.json)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("MUTATION SUMMARY " + " ".join("%s=%d" % (key, counts[key]) for key in sorted(counts)) + " report=%s" % out)
    return 0 if all(result["status"] == "KILLED" for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
