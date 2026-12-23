#!/usr/bin/env python3
"""Independent QA runner for fool (task F).

Usage (from repository root):
    .venv/bin/python qa/run_conformance.py
    .venv/bin/python qa/run_conformance.py --root /tmp/mutant --suite placement --json /tmp/out.json

Exit codes: 0 all executed tests passed; 1 at least one FAIL; 77 no FAIL but at
least one required check was UNAVAILABLE (environment or implementation missing).
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib
import importlib.util
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

QA_DIR = Path(__file__).resolve().parent
REPO_FOOL = QA_DIR.parent
CONFORMANCE = REPO_FOOL / "conformance"
sys.path.insert(0, str(CONFORMANCE))
import reference  # noqa: E402  (independent oracle, imports no implementation)

RULES_FIXTURE = {
    "ops": [[43, 10, 0, 1], [42, 20, 0, 2]],
    "types": [[1, 1, 1, 1], [2, 1, 1, 1]],
}


def load_json(name):
    return json.loads((CONFORMANCE / name).read_text(encoding="utf-8"))


V1 = load_json("expected_v1.json")
EDGES = load_json("expected_edges.json")
V0 = load_json("expected_v0.json")
PLACE = load_json("placement_cases.json")


class Report:
    def __init__(self):
        self.results = []

    def add(self, test_id, status, detail="", suite=None):
        if status not in ("PASS", "FAIL", "UNAVAILABLE"):
            raise ValueError(status)
        entry = {"id": test_id, "status": status, "detail": str(detail)[:2000]}
        if suite:
            entry["suite"] = suite
        self.results.append(entry)

    def check(self, test_id, fn, suite=None):
        """Run fn(); PASS if it returns without assertion, FAIL otherwise."""
        try:
            detail = fn()
        except AssertionError as exc:
            self.add(test_id, "FAIL", str(exc) or "assertion failed", suite)
            return False
        except Exception as exc:  # noqa: BLE001 - report every unexpected error
            self.add(test_id, "FAIL", "%s: %s\n%s" % (type(exc).__name__, exc, traceback.format_exc(limit=4)), suite)
            return False
        self.add(test_id, "PASS", "" if detail is None else detail, suite)
        return True


def short(value, limit=700):
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return text if len(text) <= limit else text[:limit] + "…"


def eq(actual, expected, label="value"):
    if actual != expected:
        raise AssertionError("%s mismatch\n  expected: %s\n  actual:   %s" % (label, short(expected), short(actual)))


# ---------------------------------------------------------------------------
# freeze + oracle self-test (no implementation needed)
# ---------------------------------------------------------------------------

def suite_freeze(rep):
    def hashes():
        manifest = (CONFORMANCE / "FREEZE.sha256").read_text(encoding="utf-8")
        seen = {}
        for line in manifest.splitlines():
            if not line.strip():
                continue
            digest, name = line.split(None, 1)
            seen[name.strip()] = digest
        for name, digest in seen.items():
            actual = hashlib.sha256((CONFORMANCE / name).read_bytes()).hexdigest()
            if actual != digest:
                raise AssertionError("frozen file changed: %s (expected %s, got %s)" % (name, digest, actual))
        return "%d frozen files match FREEZE.sha256" % len(seen)

    rep.check("freeze.manifest", hashes, "freeze")

    def section11_literals():
        eq(V1["source"], "fn f(x:u32)->u32{return 1+x*2}", "source")
        fmt = V1["format"]["expected"]
        eq(fmt, "fn f(x: u32) -> u32 {\n  return 1 + x * 2\n}\n", "format")
        assert fmt.endswith("\n") and not fmt.endswith("\n\n")
        eq(fmt.count("\n"), 3, "format line count")
        eq(V1["eval"]["xs"], [3, 2147483648], "section11 xs")
        eq(V1["eval"]["expected"], [7, 1], "section11 results")
        eq(V1["eval"]["paren_expected"], [8], "section11 paren result")
        return "section 11 handwritten constants present"

    rep.check("freeze.section11_constants", section11_literals, "freeze")

    def oracle_eval():
        eq(reference.eval_funcs(V1["ir"], V1["base_eval_full"]["xs"]), V1["base_eval_full"]["expected"], "base")
        eq(reference.eval_funcs(V1["eval"]["paren_ir"], V1["paren_eval_full"]["xs"]), V1["paren_eval_full"]["expected"], "paren")
        for case in V1["generalization"]:
            eq(reference.eval_funcs(case["ir"], case["xs"]), case["expected"], case["id"])
        return "independent evaluator agrees with every handwritten v1 evaluation table"

    rep.check("oracle.eval_vs_frozen", oracle_eval, "oracle")

    def oracle_parse():
        eq(reference.parse_v1(V1["source"]), V1["ir"], "base parse")
        eq(reference.parse_v1(V1["eval"]["paren_source"]), V1["eval"]["paren_ir"], "paren parse")
        for case in V1["generalization"]:
            eq(reference.parse_v1(case["source"]), case["ir"], case["id"])
        eq(reference.parse_v1(EDGES["multi_function_case"]["source"]), EDGES["multi_function_case"]["ir"], "multi")
        return "independent Pratt parser agrees with every handwritten v1 IR"

    rep.check("oracle.parse_vs_frozen", oracle_parse, "oracle")

    def oracle_placement():
        for case in PLACE["cases"]:
            counts = case["counts"]
            if "layout_raises" in case:
                try:
                    reference.layout_oracle(counts)
                except OverflowError:
                    pass
                else:
                    raise AssertionError("oracle did not overflow for %r" % (counts,))
                try:
                    reference.owners_oracle(counts)
                except OverflowError:
                    pass
                else:
                    raise AssertionError("oracle owners did not overflow for %r" % (counts,))
                continue
            offsets, total = reference.layout_oracle(counts)
            eq(offsets, case["offsets"], "offsets")
            eq(total, case["total"], "total")
            eq(reference.owners_oracle(counts), [tuple(x) for x in case["owners"]], "owners")
        for case in PLACE["overflow_only_cases"]:
            for fn in (reference.layout_oracle, reference.owners_oracle):
                try:
                    fn(case["counts"])
                except OverflowError:
                    pass
                else:
                    raise AssertionError("oracle did not overflow: %s" % case["id"])
        for case in PLACE["max_total_fits_layout_only"]:
            offsets, total = reference.layout_oracle(case["counts"])
            eq(offsets, case["offsets"], case["id"] + " offsets")
            eq(total, case["total"], case["id"] + " total")
        return "independent prefix-sum oracle agrees with every handwritten placement case"

    rep.check("oracle.placement_vs_frozen", oracle_placement, "oracle")


# ---------------------------------------------------------------------------
# section 13: placement
# ---------------------------------------------------------------------------

def import_optional(name):
    try:
        return importlib.import_module(name), None
    except Exception as exc:  # noqa: BLE001
        return None, "%s: %s" % (type(exc).__name__, exc)


def subprocess_overflow_probe(root, func_name, counts, timeout=20):
    """Run placement.<func_name>(counts) in a memory/time limited child and
    report the exception class it raised.  Returns (kind, detail)."""
    code = "\n".join([
        "import sys, json, resource",
        "try:",
        "    resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024, 768 * 1024 * 1024))",
        "except Exception:",
        "    pass",
        "sys.path.insert(0, sys.argv[1])",
        "import placement",
        "counts = json.loads(sys.argv[2])",
        "try:",
        "    result = getattr(placement, sys.argv[3])(counts)",
        "except BaseException as exc:",
        "    print('EXC:' + type(exc).__name__ + ':' + str(exc)[:200])",
        "    raise SystemExit(0)",
        "print('RETURNED:' + type(result).__name__)",
    ])
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code, str(root), json.dumps(counts), func_name],
            cwd=str(root), capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return "TIMEOUT", "no OverflowError within %ss (possible allocation before overflow check)" % timeout
    out = proc.stdout.strip().splitlines()
    last = out[-1] if out else ""
    if last.startswith("EXC:"):
        return last.split(":", 2)[1], last
    if last.startswith("RETURNED:"):
        return "RETURNED", last
    return "CRASH", "rc=%s stdout=%r stderr=%r" % (proc.returncode, proc.stdout[-300:], proc.stderr[-300:])


def suite_placement(rep, root):
    placement, err = import_optional("placement")
    if placement is None:
        rep.add("placement.import", "UNAVAILABLE", err, "placement")
        return
    rep.add("placement.import", "PASS", "placement imported from %s" % getattr(placement, "__file__", "?"), "placement")

    for case in PLACE["cases"]:
        cid = case["id"]
        counts_original = list(case["counts"])
        if "layout_raises" in case:
            def layout_overflow(case=case):
                counts = list(case["counts"])
                try:
                    result = placement.layout(counts)
                except OverflowError:
                    eq(counts, case["counts"], "layout mutated input")
                    return "OverflowError"
                raise AssertionError("layout returned %s instead of raising OverflowError" % short(result))

            rep.check("placement.layout.%s.overflow" % cid, layout_overflow, "placement")

            def owners_overflow(case=case):
                kind, detail = subprocess_overflow_probe(root, "owners", case["counts"])
                if kind != "OverflowError":
                    raise AssertionError("owners must raise OverflowError before allocating; got %s (%s)" % (kind, detail))
                return "OverflowError"

            rep.check("placement.owners.%s.overflow" % cid, owners_overflow, "placement")
            continue

        def layout_case(case=case):
            counts = list(case["counts"])
            result = placement.layout(counts)
            assert isinstance(result, tuple) and len(result) == 2, "layout must return (offsets, total), got %r" % (result,)
            offsets, total = result
            assert isinstance(offsets, list), "offsets must be a list, got %s" % type(offsets).__name__
            assert all(isinstance(v, int) and not isinstance(v, bool) for v in offsets), "offsets must be ints"
            assert isinstance(total, int) and not isinstance(total, bool), "total must be int"
            eq(offsets, case["offsets"], "offsets")
            eq(total, case["total"], "total")
            eq(counts, case["counts"], "layout mutated its input")
            return "offsets=%s total=%s" % (offsets, total)

        rep.check("placement.layout.%s" % cid, layout_case, "placement")

        def owners_case(case=case):
            counts = list(case["counts"])
            result = placement.owners(counts)
            assert isinstance(result, list), "owners must return a list, got %s" % type(result).__name__
            assert all(isinstance(item, tuple) and len(item) == 2 for item in result), "owners entries must be 2-tuples"
            eq([list(item) for item in result], case["owners"], "owners")
            eq(counts, case["counts"], "owners mutated its input")
            return "%d owners" % len(result)

        rep.check("placement.owners.%s" % cid, owners_case, "placement")

    for case in PLACE["overflow_only_cases"]:
        cid = case["id"]

        def layout_overflow(case=case):
            try:
                result = placement.layout(list(case["counts"]))
            except OverflowError:
                return "OverflowError"
            raise AssertionError("layout returned %s instead of raising OverflowError" % short(result))

        rep.check("placement.layout.overflow.%s" % cid, layout_overflow, "placement")

        def owners_overflow(case=case):
            kind, detail = subprocess_overflow_probe(root, "owners", case["counts"])
            if kind != "OverflowError":
                raise AssertionError("owners must raise OverflowError before allocating; got %s (%s)" % (kind, detail))
            return "OverflowError"

        rep.check("placement.owners.overflow.%s" % cid, owners_overflow, "placement")

    for case in PLACE_MAX:
        cid = case["id"]

        def max_layout(case=case):
            counts = list(case["counts"])
            offsets, total = placement.layout(counts)
            eq(offsets, case["offsets"], "offsets")
            eq(total, case["total"], "total")
            eq(counts, case["counts"], "layout mutated its input")
            return "total=4294967295 fits"

        rep.check("placement.layout.max_total.%s" % cid, max_layout, "placement")

    def randomized_property():
        import random
        rng = random.Random(0xF001)
        checked = 0
        for _ in range(180):
            length = rng.randint(0, 8)
            counts = [rng.choice([0, 0, 1, 1, 2, 3, 5, 9]) for _ in range(length)]
            want_offsets, want_total = reference.layout_oracle(counts)
            got_offsets, got_total = placement.layout(list(counts))
            eq(got_offsets, want_offsets, "offsets for %r" % (counts,))
            eq(got_total, want_total, "total for %r" % (counts,))
            want_owners = [tuple(item) for item in reference.owners_oracle(counts)]
            got_owners = placement.owners(list(counts))
            eq([list(item) for item in got_owners], [list(item) for item in want_owners], "owners for %r" % (counts,))
            # determinism / repeated calls
            eq(placement.layout(list(counts)), (got_offsets, got_total), "repeat layout for %r" % (counts,))
            eq(placement.owners(list(counts)), got_owners, "repeat owners for %r" % (counts,))
            checked += 1
        return "%d deterministic random count sequences agree with independent oracle" % checked

    rep.check("placement.randomized_property", randomized_property, "placement")


PLACE_MAX = PLACE["max_total_fits_layout_only"]


# ---------------------------------------------------------------------------
# Seed and rules (B)
# ---------------------------------------------------------------------------

def rules_are_frozen(rules):
    eq(rules, RULES_FIXTURE, "load_rules() exchange table")


def run_independent_wasm(wasm_bytes, function_name, calls, timeout=30):
    """Execute a Wasm module with Node's built-in V8 WebAssembly engine only."""
    node = os.environ.get("FOOL_NODE") or shutil.which("node")
    if not node:
        raise Unavailable("Node.js not found for independent Wasm execution")
    with tempfile.TemporaryDirectory(prefix="fool-qa-wasm-") as tmp:
        path = Path(tmp) / "module.wasm"
        path.write_bytes(wasm_bytes)
        proc = subprocess.run(
            [node, str(QA_DIR / "wasm_probe.mjs"), str(path), function_name, json.dumps(calls)],
            cwd=tmp, capture_output=True, text=True, timeout=timeout,
        )
    assert proc.returncode == 0, "independent Wasm execution failed rc=%s stderr=%r" % (proc.returncode, proc.stderr[-500:])
    return json.loads(proc.stdout)


def message_has_reason(message, keywords):
    lowered = message.lower()
    return any(keyword.lower() in lowered for keyword in keywords)


def suite_seed(rep, root):
    seed_api, err = import_optional("seed.api")
    if seed_api is None:
        rep.add("seed.import", "UNAVAILABLE", err, "seed")
        return
    rep.add("seed.import", "PASS", "seed.api imported from %s" % getattr(seed_api, "__file__", "?"), "seed")

    loaded = {}

    def load_rules():
        rules = seed_api.load_rules()
        loaded["rules"] = rules
        rules_are_frozen(rules)
        return short(rules)

    rep.check("seed.load_rules.default_equals_contract", load_rules, "seed")

    def default_file_compiles():
        source_path = root / "language" / "v1.fool"
        assert source_path.is_file(), "language/v1.fool not found at %s" % source_path
        source = source_path.read_text(encoding="utf-8")
        wasm = seed_api.compile_v0(source)
        assert isinstance(wasm, (bytes, bytearray)), "compile_v0 must return bytes"
        assert bytes(wasm[:4]) == b"\x00asm", "Wasm magic missing: %r" % bytes(wasm[:8])
        return "%d bytes of Wasm from %d-byte v0 source" % (len(wasm), len(source.encode("utf-8")))

    rep.check("seed.compile_v0.accepts_next_version_source", default_file_compiles, "seed")

    for label, source, pos in [
        ("base", V1["source"], "27"),
        ("parenthesized", V1["eval"]["paren_source"], "29"),
    ]:
        def reject(source=source, pos=pos):
            try:
                result = seed_api.compile_v0(source)
            except ValueError as exc:
                message = str(exc)
                assert pos in message, "ValueError message must contain UTF-8 start position %s: %r" % (pos, message)
                assert len(message.replace(pos, "", 1).strip()) >= 2, "ValueError message lacks a reason: %r" % message
                return "ValueError: %s" % message
            raise AssertionError("compile_v0 accepted v1 multiplication (%s): returned %r" % (label, type(result).__name__))

        rep.check("seed.compile_v0.rejects_v1_multiplication.%s" % label, reject, "seed")

    for case in EDGES["v0_seed_rejections"]["cases"]:
        def v0_reject(case=case):
            try:
                result = seed_api.compile_v0(case["source"])
            except ValueError as exc:
                message = str(exc)
                assert message_has_reason(message, case["reason_keywords_any"]), (
                    "ValueError must state the real reason %s, got: %r" % (case["reason_keywords_any"], message))
                assert re.search(r"\d", message), "ValueError message must contain a byte position: %r" % message
                return "ValueError: %s" % message
            raise AssertionError("compile_v0 accepted %s: returned %r" % (case["id"], type(result).__name__))

        rep.check("seed.compile_v0.rejects.%s" % case["id"], v0_reject, "seed")

    def positive_control():
        source = EDGES["v0_seed_rejections"]["positive_control"]["source"]
        wasm = seed_api.compile_v0(source)
        assert bytes(wasm[:4]) == b"\x00asm", "positive control did not compile to Wasm"
        return "%d bytes" % len(wasm)

    rep.check("seed.compile_v0.accepts_nonrecursive_call", positive_control, "seed")

    def evaluate_case(cid, func, xs, expected):
        got = [seed_api.evaluate(func, x) for x in xs]
        eq(got, expected, "evaluate %s" % cid)
        # cross-check with independent oracle
        eq(got, reference.eval_funcs([func], xs), "evaluate vs oracle %s" % cid)
        return "xs=%s -> %s" % (xs, got)

    rep.check("seed.evaluate.section11_base", lambda: evaluate_case(
        "section11_base", V1["ir"][0], V1["base_eval_full"]["xs"], V1["base_eval_full"]["expected"]), "seed")
    rep.check("seed.evaluate.section11_paren", lambda: evaluate_case(
        "section11_paren", V1["eval"]["paren_ir"][0], V1["paren_eval_full"]["xs"], V1["paren_eval_full"]["expected"]), "seed")
    for case in V1["generalization"]:
        rep.check("seed.evaluate.%s" % case["id"], lambda case=case: evaluate_case(
            case["id"], case["ir"][0], case["xs"], case["expected"]), "seed")
    for case in EDGES["valid_arithmetic_cases"]:
        rep.check("seed.evaluate.%s" % case["id"], lambda case=case: evaluate_case(
            case["id"], case["ir"][0], case["xs"], case["expected"]), "seed")

    def v0_wasm_case(case):
        wasm = seed_api.compile_v0(case["source"])
        assert isinstance(wasm, (bytes, bytearray)) and bytes(wasm[:4]) == b"\x00asm", "compile_v0 did not return Wasm"
        got = run_independent_wasm(bytes(wasm), case["function"], case["args"])
        eq(got, case["expected"], "independent V8 Wasm execution for %s" % case["function"])
        return "%d calls -> %s" % (len(got), got)

    for label in ("shift_left", "shift_right_logical", "add_wrap"):
        run_target_case(rep, "seed.compile_v0.independent_wasm.%s" % label,
                        lambda case=V0[label]: v0_wasm_case(case), "seed")


# ---------------------------------------------------------------------------
# frontend (D)
# ---------------------------------------------------------------------------

def suite_frontend(rep, root):
    frontend, err = import_optional("frontend")
    if frontend is None:
        rep.add("frontend.import", "UNAVAILABLE", err, "frontend")
        return
    rep.add("frontend.import", "PASS", "frontend imported from %s" % getattr(frontend, "__file__", "?"), "frontend")

    def analyze(source, reverse=False, rules=None):
        return frontend.analyze(source, copy.deepcopy(RULES_FIXTURE if rules is None else rules), reverse=reverse)

    # --- §11 base
    def base_analysis():
        result = analyze(V1["source"])
        eq(result.get("tokens"), V1["tokens"], "tokens")
        eq(result.get("ir"), V1["ir"], "ir")
        eq(result.get("diagnostics"), [], "diagnostics")
        return "tokens/IR/diagnostics match section 11 handwritten expectation"

    rep.check("frontend.analyze.section11_base", base_analysis, "frontend")

    def empty_doc():
        result = analyze(EDGES["empty_document"]["source"])
        eq(result.get("tokens"), EDGES["empty_document"]["tokens"], "tokens")
        eq(result.get("ir"), [], "ir")
        eq(result.get("diagnostics"), [], "diagnostics")
        return "empty document has zero tokens/functions/diagnostics"

    rep.check("frontend.analyze.empty_document", empty_doc, "frontend")

    def multi_doc():
        case = EDGES["multi_function_case"]
        result = analyze(case["source"])
        eq(result.get("ir"), case["ir"], "ir")
        eq(result.get("diagnostics"), [], "diagnostics")
        return "two functions kept in declaration order"

    rep.check("frontend.analyze.multi_function", multi_doc, "frontend")

    def multi_doc_swapped():
        case = EDGES["multi_function_reversed_order"]
        result = analyze(case["source"])
        eq(result.get("ir"), case["ir"], "ir in declaration order")
        eq(result.get("diagnostics"), [], "diagnostics")
        return "IR follows declaration order g then f; normalized bodies unchanged"

    rep.check("frontend.analyze.multi_function_reversed_declaration_order", multi_doc_swapped, "frontend")

    for case in EDGES["multi_function_diagnostic_order"]:
        def multi_errors(case=case):
            forward = analyze(case["source"])
            backward = analyze(case["source"], reverse=True)
            eq(forward.get("diagnostics"), case["diagnostics"], "diagnostics sorted by start")
            eq(forward.get("ir"), [], "ir for erroneous document")
            eq(backward.get("diagnostics"), forward.get("diagnostics"), "reverse diagnostics")
            eq(backward.get("ir"), [], "reverse ir")
            return short(forward.get("diagnostics"))

        rep.check("frontend.analyze.multi_function_diagnostic_order.%s" % case["id"], multi_errors, "frontend")

    for case in V1["generalization"]:
        def gen(case=case):
            result = analyze(case["source"])
            eq(result.get("ir"), case["ir"], "ir")
            eq(result.get("diagnostics"), [], "diagnostics")
            eq(result.get("ir"), reference.parse_v1(case["source"]), "independent parse")
            return case["source"]

        rep.check("frontend.analyze.generalization.%s" % case["id"], gen, "frontend")

    for case in EDGES["valid_arithmetic_cases"]:
        def arith(case=case):
            result = analyze(case["source"])
            eq(result.get("ir"), case["ir"], "ir")
            eq(result.get("diagnostics"), [], "diagnostics")
            return case["id"]

        rep.check("frontend.analyze.%s" % case["id"], arith, "frontend")

    for case in EDGES["diagnostic_cases"]:
        def diag(case=case):
            result = analyze(case["source"])
            eq(result.get("diagnostics"), case["diagnostics"], "diagnostics")
            eq(result.get("ir"), [], "ir for erroneous document")
            return short(result.get("diagnostics"))

        rep.check("frontend.analyze.diagnostic.%s" % case["id"], diag, "frontend")

    for case in V1["linter_cases"]:
        def lint(case=case):
            result = analyze(case["source"])
            eq(result.get("diagnostics"), case["diagnostics"], "diagnostics")
            eq(result.get("ir"), case["ir"], "ir (warning must not reject)")
            return short(result.get("diagnostics"))

        rep.check("frontend.analyze.linter.%s" % case["id"], lint, "frontend")

    # reverse=True only reverses body processing order; normalized IR and diagnostics stay stable
    stability_cases = [("section11_base", V1["source"], V1["ir"], [])]
    stability_cases.append(("multi_function", EDGES["multi_function_case"]["source"], EDGES["multi_function_case"]["ir"], []))
    stability_cases.append(("multi_function_reversed_order", EDGES["multi_function_reversed_order"]["source"],
                            EDGES["multi_function_reversed_order"]["ir"], []))
    for case in EDGES["multi_function_diagnostic_order"]:
        stability_cases.append((case["id"], case["source"], [], case["diagnostics"]))
    for case in EDGES["diagnostic_cases"]:
        stability_cases.append((case["id"], case["source"], [], case["diagnostics"]))
    for case in V1["linter_cases"]:
        stability_cases.append((case["id"], case["source"], case["ir"], case["diagnostics"]))
    for case in V1["generalization"]:
        stability_cases.append((case["id"], case["source"], case["ir"], []))

    for label, source, want_ir, want_diag in stability_cases:
        def stable(source=source, want_ir=want_ir, want_diag=want_diag):
            forward = analyze(source, reverse=False)
            backward = analyze(source, reverse=True)
            eq(forward.get("ir"), want_ir, "forward ir")
            eq(forward.get("diagnostics"), want_diag, "forward diagnostics")
            eq(backward.get("ir"), forward.get("ir"), "reverse ir")
            eq(backward.get("diagnostics"), forward.get("diagnostics"), "reverse diagnostics")
            return "IR and diagnostics identical with reverse=False/True"

        rep.check("frontend.analyze.reverse_stability.%s" % label, stable, "frontend")

    def loaded_rules_integration():
        seed_api, seed_err = import_optional("seed.api")
        if seed_api is None:
            raise Unavailable("seed.api unavailable: %s" % seed_err)
        rules = seed_api.load_rules()
        result = frontend.analyze(V1["source"], rules)
        eq(result.get("tokens"), V1["tokens"], "tokens")
        eq(result.get("ir"), V1["ir"], "ir")
        eq(result.get("diagnostics"), [], "diagnostics")
        return "analysis with rules actually loaded by seed.api matches frozen expectations"

    run_target_case(rep, "frontend.analyze.with_loaded_rules", loaded_rules_integration, "frontend")

    for case in EDGES.get("unsupported_v1_forms", {}).get("cases", []):
        def unsupported(case=case):
            result = analyze(case["source"])
            errors = [d for d in result.get("diagnostics", []) if d.get("severity") == "error"]
            assert errors, "unsupported v1 form was accepted without an error diagnostic: %r" % case["source"]
            eq(result.get("ir"), [], "ir for unsupported form")
            return short(errors)

        rep.check("frontend.rejects_unsupported.%s" % case["id"], unsupported, "frontend")

    # --- formatter
    for case in V1["formatter_cases"]:
        def fmt(case=case):
            out = frontend.format_source(case["input"], copy.deepcopy(RULES_FIXTURE))
            eq(out, case["expected"], "formatted text")
            assert out.endswith("\n") and not out.endswith("\n\n"), "formatted text must end with exactly one LF"
            again = frontend.format_source(out, copy.deepcopy(RULES_FIXTURE))
            eq(again, out, "second format must be a no-op")
            return repr(out)

        rep.check("frontend.format.%s" % case["id"], fmt, "frontend")

    def format_semantics():
        cases = [(V1["source"], V1["ir"])]
        cases += [(c["source"], c["ir"]) for c in V1["generalization"]]
        cases.append((V1["eval"]["paren_source"], V1["eval"]["paren_ir"]))
        for source, want_ir in cases:
            out = frontend.format_source(source, copy.deepcopy(RULES_FIXTURE))
            before = analyze(source)
            after = analyze(out)
            eq(before.get("ir"), want_ir, "source ir")
            eq(after.get("ir"), before.get("ir"), "IR preserved by formatting for %r" % source)
            eq(after.get("diagnostics"), [], "formatted document diagnostics")
            eq(frontend.format_source(out, copy.deepcopy(RULES_FIXTURE)), out, "idempotence")
        return "%d documents keep IR and are fixed points" % len(cases)

    rep.check("frontend.format.semantic_preservation_and_idempotence", format_semantics, "frontend")

    def format_syntax_error():
        sources = [c["source"] for c in EDGES["diagnostic_cases"] if any(d["code"] == "E0001" for d in c["diagnostics"])]
        assert sources, "no E0001 fixtures"
        for source in sources:
            eq(frontend.format_source(source, copy.deepcopy(RULES_FIXTURE)), source, "syntax-error source must be returned verbatim")
        return "%d syntax-error documents returned verbatim" % len(sources)

    rep.check("frontend.format.syntax_error_non_destructive", format_syntax_error, "frontend")


# ---------------------------------------------------------------------------
# CLI (D)
# ---------------------------------------------------------------------------

def run_cli_check(root, source, timeout=40):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "tooling.cli", "check"],
        input=source, cwd=str(root), capture_output=True, text=True, timeout=timeout, env=env,
    )
    return proc


def suite_cli(rep, root):
    if importlib.util.find_spec("tooling") is None:
        rep.add("cli.import", "UNAVAILABLE", "tooling package not found under %s" % root, "cli")
        return
    cases = [("section11_base", V1["source"], {"tokens": V1["tokens"], "ir": V1["ir"], "diagnostics": []})]
    cases.append(("empty_document", "", {"tokens": [], "ir": [], "diagnostics": []}))
    cases.append(("multi_function", EDGES["multi_function_case"]["source"],
                  {"ir": EDGES["multi_function_case"]["ir"], "diagnostics": []}))
    cases.append(("multi_function_reversed_order", EDGES["multi_function_reversed_order"]["source"],
                  {"ir": EDGES["multi_function_reversed_order"]["ir"], "diagnostics": []}))
    for case in EDGES["multi_function_diagnostic_order"]:
        cases.append((case["id"], case["source"], {"ir": [], "diagnostics": case["diagnostics"]}))
    for case in EDGES["diagnostic_cases"]:
        cases.append((case["id"], case["source"], {"ir": [], "diagnostics": case["diagnostics"]}))
    for case in V1["linter_cases"]:
        cases.append((case["id"], case["source"], {"ir": case["ir"], "diagnostics": case["diagnostics"]}))

    for cid, source, want in cases:
        def check(cid=cid, source=source, want=want):
            proc = run_cli_check(root, source)
            assert proc.stdout.strip(), "CLI produced no JSON (rc=%s stderr=%r)" % (proc.returncode, proc.stderr[-500:])
            try:
                got = json.loads(proc.stdout)
            except json.JSONDecodeError as exc:
                raise AssertionError("CLI stdout is not JSON: %s; stdout=%r stderr=%r" % (exc, proc.stdout[:300], proc.stderr[-300:]))
            assert isinstance(got, dict), "CLI output must be a JSON object"
            has_error = any(d.get("severity") == "error" for d in want["diagnostics"])
            if not has_error:
                eq(proc.returncode, 0, "CLI exit code for valid input (stderr=%r)" % proc.stderr[-300:])
            for key, value in want.items():
                eq(got.get(key), value, "CLI %s" % key)
            return "CLI JSON matches frozen expectation"

        rep.check("cli.check.%s" % cid, check, "cli")

    def cli_matches_frontend():
        frontend, err = import_optional("frontend")
        if frontend is None:
            raise AssertionError("frontend unavailable: %s" % err)
        for cid, source, want in cases:
            got = json.loads(run_cli_check(root, source).stdout)
            direct = frontend.analyze(source, copy.deepcopy(RULES_FIXTURE))
            for key in ("tokens", "ir", "diagnostics"):
                if key in want:
                    eq(got.get(key), direct.get(key), "CLI vs frontend %s for %s" % (key, cid))
        return "CLI and frontend agree on tokens/IR/diagnostics for %d inputs" % len(cases)

    rep.check("cli.matches_frontend", cli_matches_frontend, "cli")


# ---------------------------------------------------------------------------
# LSP (D): real stdio JSON-RPC
# ---------------------------------------------------------------------------

def utf16_len(text):
    return len(text.encode("utf-16-le")) // 2


def byte_offset_to_lsp(source, offset):
    raw = source.encode("utf-8")
    assert 0 <= offset <= len(raw), "byte offset out of range"
    prefix = raw[:offset].decode("utf-8")
    lines = prefix.split("\n")
    line = len(lines) - 1
    character = utf16_len(lines[-1])
    return {"line": line, "character": character}


def expected_lsp_diagnostics(source, expected):
    out = []
    for d in expected:
        out.append({
            "code": d["code"],
            "severity": 1 if d["severity"] == "error" else 2,
            "range": {
                "start": byte_offset_to_lsp(source, d["start"]),
                "end": byte_offset_to_lsp(source, d["end"]),
            },
        })
    return out


def lsp_diag_core(d):
    code = d.get("code")
    if isinstance(code, dict):
        code = code.get("value")
    if isinstance(code, int):
        code = str(code)
    return {
        "code": code,
        "severity": d.get("severity"),
        "range": d.get("range"),
    }


def lsp_diag_equal(actual, expected):
    core = lsp_diag_core(actual)
    return core["code"] == expected["code"] and core["severity"] == expected["severity"] and core["range"] == expected["range"]


def lsp_apply_edits(source, edits):
    raw = source.encode("utf-8")

    def pos_to_byte(pos):
        line = pos["line"]
        character = pos["character"]
        lines = raw.split(b"\n")
        if line < 0 or line >= len(lines):
            raise AssertionError("edit line out of range: %r" % (pos,))
        prefix = b"\n".join(lines[:line])
        base = len(prefix) + (1 if line > 0 else 0)
        text = lines[line].decode("utf-8")
        units = 0
        for index, ch in enumerate(text):
            if units == character:
                return base + len(text[:index].encode("utf-8"))
            units += utf16_len(ch)
            if units > character:
                raise AssertionError("edit position splits surrogate pair: %r" % (pos,))
        if units == character:
            return base + len(lines[line])
        raise AssertionError("edit character out of range: %r" % (pos,))

    decoded = raw.decode("utf-8")
    # Apply from the end so earlier offsets remain valid; edits are UTF-8 byte based.
    prepared = []
    for edit in edits:
        start = pos_to_byte(edit["range"]["start"])
        end = pos_to_byte(edit["range"]["end"])
        prepared.append((start, end, edit["newText"]))
    prepared.sort(key=lambda item: (item[0], item[1]), reverse=True)
    for start, end, new_text in prepared:
        raw = raw[:start] + new_text.encode("utf-8") + raw[end:]
    return raw.decode("utf-8")


class LspSession:
    def __init__(self, root, timeout=30):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "tooling.lsp"], cwd=str(root), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        self.queue = queue.Queue()
        self.stderr_chunks = []
        self.reader = threading.Thread(target=self._read_stdout, daemon=True)
        self.reader.start()
        self.stderr_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self.stderr_reader.start()
        self.next_id = 0

    def _read_stderr(self):
        try:
            for chunk in iter(lambda: self.proc.stderr.read(4096), b""):
                self.stderr_chunks.append(chunk)
        except Exception:  # noqa: BLE001
            pass

    def _read_stdout(self):
        stream = self.proc.stdout
        try:
            while True:
                headers = {}
                while True:
                    line = stream.readline()
                    if not line:
                        self.queue.put(("eof", None))
                        return
                    if line in (b"\r\n", b"\n"):
                        break
                    key, _, value = line.decode("ascii", "replace").partition(":")
                    headers[key.strip().lower()] = value.strip()
                length = int(headers.get("content-length", "-1"))
                if length < 0:
                    self.queue.put(("protocol-error", "missing Content-Length: %r" % headers))
                    return
                body = stream.read(length)
                try:
                    message = json.loads(body.decode("utf-8"))
                except Exception as exc:  # noqa: BLE001
                    self.queue.put(("protocol-error", "bad JSON body: %s" % exc))
                    return
                self.queue.put(("message", message))
        except Exception as exc:  # noqa: BLE001
            self.queue.put(("protocol-error", repr(exc)))

    def stderr_text(self):
        return b"".join(self.stderr_chunks).decode("utf-8", "replace")

    def send(self, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        header = ("Content-Length: %d\r\n\r\n" % len(body)).encode("ascii")
        self.proc.stdin.write(header + body)
        self.proc.stdin.flush()

    def notify(self, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self.send(msg)

    def request(self, method, params=None, timeout=30):
        self.next_id += 1
        rid = self.next_id
        msg = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        self.send(msg)
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise TimeoutError("no response to %s within %ss; stderr=%r" % (method, timeout, self.stderr_text()[-600:]))
            try:
                kind, payload = self.queue.get(timeout=remaining)
            except queue.Empty:
                continue
            if kind == "eof":
                raise AssertionError("LSP server closed stdout while waiting for %s (rc=%s, stderr=%r)" % (
                    method, self.proc.poll(), self.stderr_text()[-600:]))
            if kind == "protocol-error":
                raise AssertionError("LSP protocol error: %s" % payload)
            message = payload
            if message.get("id") == rid and ("result" in message or "error" in message):
                if "error" in message:
                    raise AssertionError("LSP %s returned error: %s" % (method, short(message["error"])))
                return message.get("result")
            # otherwise a server notification or unrelated message; ignore for request matching

    def wait_diagnostics(self, uri, expected, timeout=30):
        """Wait until a publishDiagnostics for uri matches expected; return actual."""
        deadline = time.time() + timeout
        seen = []
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise AssertionError("no matching publishDiagnostics within %ss; expected=%s; seen=%s; stderr=%r" % (
                    timeout, short(expected), short(seen[-4:]), self.stderr_text()[-500:]))
            try:
                kind, payload = self.queue.get(timeout=remaining)
            except queue.Empty:
                continue
            if kind == "eof":
                raise AssertionError("LSP server exited before publishing diagnostics (rc=%s stderr=%r)" % (
                    self.proc.poll(), self.stderr_text()[-600:]))
            if kind == "protocol-error":
                raise AssertionError("LSP protocol error: %s" % payload)
            message = payload
            if message.get("method") == "textDocument/publishDiagnostics":
                params = message.get("params", {})
                if params.get("uri") == uri:
                    diagnostics = params.get("diagnostics", [])
                    seen.append(diagnostics)
                    if len(diagnostics) == len(expected) and all(
                            lsp_diag_equal(a, e) for a, e in zip(diagnostics, expected)):
                        return diagnostics
                    # Not matching: keep waiting for the authoritative update.

    def close(self):
        try:
            if self.proc.poll() is None:
                self.proc.kill()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass


def suite_lsp(rep, root):
    tooling_spec = importlib.util.find_spec("tooling")
    if tooling_spec is None or not (root / "tooling" / "lsp.py").exists() and not (root / "tooling" / "lsp" / "__init__.py").exists():
        rep.add("lsp.import", "UNAVAILABLE", "tooling.lsp module not found under %s" % root, "lsp")
        return
    uri = "file:///qa/fool-section11.fool"
    session = None
    try:
        try:
            session = LspSession(root, timeout=30)
            init = session.request("initialize", {"processId": None, "rootUri": None, "capabilities": {}}, timeout=40)
            assert isinstance(init, dict) and "capabilities" in init, "initialize result must contain capabilities: %r" % (init,)
            session.notify("initialized", {})
            rep.add("lsp.initialize", "PASS", "capabilities keys: %s" % sorted(init["capabilities"].keys()), "lsp")
        except Exception as exc:  # noqa: BLE001
            stderr = session.stderr_text() if session else ""
            if "ModuleNotFoundError" in stderr or "No module named" in stderr:
                rep.add("lsp.initialize", "UNAVAILABLE", "%s: %s" % (type(exc).__name__, exc), "lsp")
            else:
                rep.add("lsp.initialize", "FAIL", "%s: %s\n%s" % (type(exc).__name__, exc, traceback.format_exc(limit=3)), "lsp")
            return

        def open_doc(text, version=1):
            session.notify("textDocument/didOpen", {"textDocument": {
                "uri": uri, "languageId": "fool", "version": version, "text": text}})

        def change_doc(text, version):
            session.notify("textDocument/didChange", {
                "textDocument": {"uri": uri, "version": version},
                "contentChanges": [{"text": text}],
            })

        def diag_step(test_id, text, expected, version):
            def step():
                actual = session.wait_diagnostics(uri, expected_lsp_diagnostics(text, expected))
                return short([lsp_diag_core(d) for d in actual])

            rep.check(test_id, step, "lsp")

        # 1. didOpen base -> no diagnostics
        open_doc(V1["source"], 1)
        diag_step("lsp.diagnostics.base_no_errors", V1["source"], [], 1)

        # 2. hover on the multiplication operator reports u32
        def hover():
            result = session.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 0, "character": 27}})
            assert result is not None, "hover on `*` returned null"
            text = json.dumps(result, ensure_ascii=False)
            assert "u32" in text, "hover on `*` must contain u32: %s" % short(result)
            return short(result)

        rep.check("lsp.hover.multiplication_has_type_u32", hover, "lsp")

        # 3. formatting returns the section 11 shape
        def formatting():
            edits = session.request("textDocument/formatting", {
                "textDocument": {"uri": uri}, "options": {"tabSize": 2, "insertSpaces": True}})
            assert isinstance(edits, list), "formatting must return a TextEdit list, got %r" % (edits,)
            out = lsp_apply_edits_safe(V1["source"], edits)
            eq(out, V1["format"]["expected"], "formatted text via LSP")
            return repr(out)

        rep.check("lsp.formatting.section11", formatting, "lsp")

        # 4. didChange to formatted text: clean diagnostics, second format is a no-op
        formatted = V1["format"]["expected"]
        change_doc(formatted, 2)
        diag_step("lsp.diagnostics.formatted_document_clean", formatted, [], 2)

        def second_format():
            edits = session.request("textDocument/formatting", {
                "textDocument": {"uri": uri}, "options": {"tabSize": 2, "insertSpaces": True}})
            assert isinstance(edits, list), "formatting must return a TextEdit list"
            out = lsp_apply_edits(formatted, edits)
            eq(out, formatted, "second format must make zero changes")
            return "zero changes on second format"

        rep.check("lsp.formatting.second_pass_no_change", second_format, "lsp")

        # 5. didChange removes the trailing `2`: missing RHS reported, old state cleared
        missing = "fn f(x:u32)->u32{return 1+x*}"
        change_doc(missing, 3)
        diag_step("lsp.diagnostics.missing_rhs_after_change", missing,
                  [{"code": "E0001", "severity": "error", "start": 28, "end": 28}], 3)

        # 6. x*true: type mismatch points at `true` (same as CLI/frontend)
        mismatch = "fn f(x:u32)->u32{return x*true}"
        change_doc(mismatch, 4)
        diag_step("lsp.diagnostics.type_mismatch_true_span", mismatch,
                  [{"code": "E0002", "severity": "error", "start": 26, "end": 30}], 4)

        # 7. x*1: W0001 warning on whole multiplication expression
        lint_source = "fn f(x:u32)->u32{return x*1}"
        change_doc(lint_source, 5)
        diag_step("lsp.diagnostics.linter_warning_x_times_1", lint_source,
                  [{"code": "W0001", "severity": "warning", "start": 24, "end": 27}], 5)

        # 8. restore the original text: warnings disappear
        change_doc(V1["source"], 6)
        diag_step("lsp.diagnostics.cleared_after_restore", V1["source"], [], 6)

        # 9. shutdown/exit
        def shutdown():
            result = session.request("shutdown", None, timeout=20)
            assert result is None, "shutdown result must be null, got %r" % (result,)
            session.notify("exit")
            try:
                rc = session.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                raise AssertionError("server did not exit after exit notification")
            assert rc == 0, "server exit code after shutdown must be 0, got %s; stderr=%r" % (rc, session.stderr_text()[-400:])
            return "shutdown -> null, exit -> rc 0"

        rep.check("lsp.shutdown_exit", shutdown, "lsp")
    finally:
        if session is not None:
            session.close()


def lsp_apply_edits_safe(source, edits):
    try:
        return lsp_apply_edits(source, edits)
    except Exception as exc:  # noqa: BLE001
        raise AssertionError("invalid TextEdit from formatting: %s; edits=%s" % (exc, short(edits)))


# ---------------------------------------------------------------------------
# GPU compiler (C)
# ---------------------------------------------------------------------------

def suite_gpu(rep, root):
    spec = importlib.util.find_spec("gpu")
    if spec is None:
        rep.add("gpu.import", "UNAVAILABLE", "gpu package not found under %s" % root, "gpu")
        return
    try:
        gpu_compiler = importlib.import_module("gpu.compiler")
    except Exception as exc:  # noqa: BLE001
        rep.add("gpu.import", "UNAVAILABLE", "%s: %s" % (type(exc).__name__, exc), "gpu")
        return
    rep.add("gpu.import", "PASS", "gpu.compiler imported from %s" % getattr(gpu_compiler, "__file__", "?"), "gpu")

    def gpu_analyze(source):
        return gpu_compiler.analyze(source, copy.deepcopy(RULES_FIXTURE))

    cases = []
    cases.append(("section11_base", V1["source"], {"tokens": V1["tokens"], "ir": V1["ir"], "diagnostics": []}))
    cases.append(("section11_parenthesized", V1["eval"]["paren_source"], {"ir": V1["eval"]["paren_ir"], "diagnostics": []}))
    for case in V1["generalization"]:
        cases.append((case["id"], case["source"], {"ir": case["ir"], "diagnostics": []}))
    for case in EDGES["diagnostic_cases"]:
        if case["id"] in ("undefined_name_alone", "undefined_name_in_expr", "duplicate_function_name_reports_later_name",
                          "missing_rhs_before_brace", "missing_rhs_at_eof", "missing_rhs_of_plus", "number_above_u32_max"):
            # Contract's GPU comparison subset covers bool type mismatch; keep the
            # full diagnostic corpus on CPU and only supported cases on GPU.
            continue
        cases.append((case["id"], case["source"], {"ir": [], "diagnostics": case["diagnostics"]}))
    cases.append(("empty_document", "", {"tokens": [], "ir": [], "diagnostics": []}))
    cases.append(("multi_function", EDGES["multi_function_case"]["source"], {
        "ir": EDGES["multi_function_case"]["ir"], "diagnostics": []}))
    cases.append(("multi_function_reversed_order", EDGES["multi_function_reversed_order"]["source"], {
        "ir": EDGES["multi_function_reversed_order"]["ir"], "diagnostics": []}))

    for cid, source, want in cases:
        def check(cid=cid, source=source, want=want):
            try:
                got = gpu_analyze(source)
            except (ModuleNotFoundError, FileNotFoundError) as exc:
                return ("UNAVAILABLE", "%s: %s" % (type(exc).__name__, exc))
            assert isinstance(got, dict), "GPU analyze must return a dict, got %r" % (type(got),)
            for key, value in want.items():
                eq(got.get(key), value, "GPU %s" % key)
            return "GPU normalized result matches frozen expectation"

        try:
            detail = check()
        except AssertionError as exc:
            rep.add("gpu.analyze.%s" % cid, "FAIL", str(exc), "gpu")
        except Exception as exc:  # noqa: BLE001
            rep.add("gpu.analyze.%s" % cid, "FAIL", "%s: %s\n%s" % (type(exc).__name__, exc, traceback.format_exc(limit=3)), "gpu")
        else:
            if isinstance(detail, tuple):
                rep.add("gpu.analyze.%s" % cid, "UNAVAILABLE", detail[1], "gpu")
            else:
                rep.add("gpu.analyze.%s" % cid, "PASS", detail, "gpu")

    def cpu_gpu_equality():
        frontend, err = import_optional("frontend")
        if frontend is None:
            raise AssertionError("frontend unavailable for comparison: %s" % err)
        compared = 0
        for cid, source, want in cases:
            cpu = frontend.analyze(source, copy.deepcopy(RULES_FIXTURE))
            gpu = gpu_analyze(source)
            for key in want:
                eq(gpu.get(key), cpu.get(key), "GPU vs CPU %s for %s" % (key, cid))
            compared += 1
        return "CPU and GPU analyses agree on %d supported inputs" % compared

    rep.check("gpu.analyze.matches_cpu", cpu_gpu_equality, "gpu")


# ---------------------------------------------------------------------------
# targets (E)
# ---------------------------------------------------------------------------

def suite_targets(rep, root):
    spec = importlib.util.find_spec("targets")
    if spec is None:
        rep.add("targets.import", "UNAVAILABLE", "targets package/module not found under %s" % root, "targets")
        return
    try:
        targets = importlib.import_module("targets")
    except Exception as exc:  # noqa: BLE001
        rep.add("targets.import", "UNAVAILABLE", "%s: %s" % (type(exc).__name__, exc), "targets")
        return
    rep.add("targets.import", "PASS", "targets imported from %s" % getattr(targets, "__file__", "?"), "targets")

    eval_cases = [("section11_base", V1["ir"][0], V1["base_eval_full"]["xs"], V1["base_eval_full"]["expected"]),
                  ("section11_paren", V1["eval"]["paren_ir"][0], V1["paren_eval_full"]["xs"], V1["paren_eval_full"]["expected"])]
    eval_cases += [(c["id"], c["ir"][0], c["xs"], c["expected"]) for c in V1["generalization"]]
    eval_cases += [(c["id"], c["ir"][0], c["xs"], c["expected"]) for c in EDGES["valid_arithmetic_cases"]]

    for backend, attr in [("wasm", "run_wasm"), ("wgsl", "run_wgsl")]:
        fn = getattr(targets, attr, None)
        if fn is None:
            rep.add("targets.%s.api" % backend, "FAIL", "targets.%s is missing" % attr, "targets")
            continue
        for cid, func, xs, expected in eval_cases:
            def run(func=func, xs=xs, expected=expected, fn=fn):
                try:
                    got = fn(copy.deepcopy(func), list(xs))
                except (ModuleNotFoundError, FileNotFoundError) as exc:
                    raise Unavailable("%s: %s" % (type(exc).__name__, exc))
                eq(list(got), expected, "%s results" % attr)
                return "xs=%s -> %s" % (xs, list(got))

            run_target_case(rep, "targets.%s.%s" % (backend, cid), run, "targets")

    emit = getattr(targets, "emit_lean", None)
    if emit is None:
        rep.add("targets.lean.api", "FAIL", "targets.emit_lean is missing", "targets")
        return
    forbidden = re.compile(r"\b(sorry|admit|axiom)\b")
    lean_texts = {}

    def emit_case(cid, func):
        text = emit(copy.deepcopy(func))
        assert isinstance(text, str) and text.strip(), "emit_lean must return non-empty Lean source"
        match = forbidden.search(text)
        assert match is None, "Lean output contains forbidden token %r" % (match.group(0) if match else "")
        assert func["name"] in text, "Lean output does not mention function %r" % func["name"]
        lean_texts[cid] = text
        return "%d characters, no sorry/admit/axiom" % len(text)

    for cid, func, _xs, _expected in eval_cases:
        rep.check("targets.lean.emit.%s" % cid, lambda cid=cid, func=func: emit_case(cid, func), "targets")

    def lean_kernel():
        lean = os.environ.get("FOOL_LEAN") or shutil.which("lean")
        if not lean:
            bundled = REPO_FOOL / ".cache" / "lean" / "bin" / "lean"
            if bundled.is_file():
                lean = str(bundled)
        if not lean:
            raise Unavailable("lean executable not found on PATH, FOOL_LEAN or .cache/lean/bin/lean; Lean kernel checks not executed")
        checked = 0
        values = 0
        for cid, func, xs, expected in eval_cases:
            text = lean_texts.get(cid)
            if text is None:
                raise AssertionError("Lean output missing for %s" % cid)
            match = re.search(r"^def\s+([A-Za-z_][A-Za-z0-9_']*)", text, re.M)
            assert match, "cannot find Lean definition name in output for %s" % cid
            def_name = match.group(1)
            harness = text + "\n" + "".join("#eval %s %d#32\n" % (def_name, x) for x in xs)
            with tempfile.TemporaryDirectory(prefix="fool-qa-lean-") as tmp:
                path = Path(tmp) / ("%s.lean" % cid)
                path.write_text(harness, encoding="utf-8")
                proc = subprocess.run([lean, str(path)], cwd=tmp, capture_output=True, text=True, timeout=120)
                assert proc.returncode == 0, "lean rejected %s: %s" % (cid, (proc.stdout + proc.stderr)[-800:])
            value_lines = []
            for raw_line in proc.stdout.splitlines():
                candidate = raw_line.strip()
                if re.fullmatch(r"(?:0x[0-9a-fA-F]+|\d+)#32", candidate):
                    value_lines.append(candidate)
            assert len(value_lines) == len(xs), "Lean #eval output count for %s: expected %d values, got %r (stdout=%r)" % (
                cid, len(xs), value_lines, proc.stdout[-500:])
            got = []
            for line in value_lines:
                m = re.fullmatch(r"(?:0x([0-9a-fA-F]+)|(\d+))#32", line)
                got.append(int(m.group(1), 16) if m.group(1) is not None else int(m.group(2)))
            eq(got, expected, "Lean 32-bit results for %s (xs=%s)" % (cid, xs))
            checked += 1
            values += len(xs)
        return "lean kernel accepted %d emitted definitions and #eval produced %d expected u32 values" % (checked, values)

    run_target_case(rep, "targets.lean.kernel_eval", lean_kernel, "targets")


class Unavailable(Exception):
    pass


def run_target_case(rep, test_id, fn, suite):
    try:
        detail = fn()
    except Unavailable as exc:
        rep.add(test_id, "UNAVAILABLE", str(exc), suite)
    except AssertionError as exc:
        rep.add(test_id, "FAIL", str(exc), suite)
    except Exception as exc:  # noqa: BLE001
        rep.add(test_id, "FAIL", "%s: %s\n%s" % (type(exc).__name__, exc, traceback.format_exc(limit=4)), suite)
    else:
        rep.add(test_id, "PASS", "" if detail is None else detail, suite)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

SUITES = [
    ("freeze", lambda rep, root: suite_freeze(rep)),
    ("placement", lambda rep, root: suite_placement(rep, root)),
    ("seed", lambda rep, root: suite_seed(rep, root)),
    ("frontend", lambda rep, root: suite_frontend(rep, root)),
    ("cli", lambda rep, root: suite_cli(rep, root)),
    ("lsp", lambda rep, root: suite_lsp(rep, root)),
    ("gpu", lambda rep, root: suite_gpu(rep, root)),
    ("targets", lambda rep, root: suite_targets(rep, root)),
]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(REPO_FOOL), help="directory that contains the implementation packages (default: repository root)")
    parser.add_argument("--suite", action="append", choices=[name for name, _ in SUITES], help="run only this suite (repeatable)")
    parser.add_argument("--json", dest="json_path", help="write machine-readable report to this path")
    parser.add_argument("--list", action="store_true", help="list suites and exit")
    parser.add_argument("--freeze-check-only", action="store_true", help="only verify frozen expectation hashes and oracle self-test")
    args = parser.parse_args(argv)

    if args.list:
        print("\n".join(name for name, _ in SUITES))
        return 0
    root = Path(args.root).resolve()
    if not root.is_dir():
        print("root directory not found: %s" % root, file=sys.stderr)
        return 1
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    selected = ["freeze"] if args.freeze_check_only else (args.suite or [name for name, _ in SUITES])
    rep = Report()
    started = time.time()
    for name, runner in SUITES:
        if name not in selected:
            continue
        try:
            runner(rep, root)
        except Exception as exc:  # noqa: BLE001 - a broken suite must be visible as failure
            rep.add("%s.suite_crashed" % name, "FAIL", "%s: %s\n%s" % (type(exc).__name__, exc, traceback.format_exc(limit=6)), name)

    counts = {"PASS": 0, "FAIL": 0, "UNAVAILABLE": 0}
    for item in rep.results:
        counts[item["status"]] += 1
    exit_code = 1 if counts["FAIL"] else (77 if counts["UNAVAILABLE"] else 0)
    for item in rep.results:
        line = "[%s] %s" % (item["status"], item["id"])
        if item["status"] != "PASS" and item["detail"]:
            line += " :: " + item["detail"].splitlines()[0][:240]
        print(line)
    print("SUMMARY PASS=%d FAIL=%d UNAVAILABLE=%d exit=%d root=%s elapsed=%.2fs" % (
        counts["PASS"], counts["FAIL"], counts["UNAVAILABLE"], exit_code, root, time.time() - started))
    report = {
        "root": str(root), "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "selected_suites": selected, "summary": counts, "exit_code": exit_code, "results": rep.results,
    }
    if args.json_path:
        path = Path(args.json_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
