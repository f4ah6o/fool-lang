"""Draft 12 task E: next real source (bootstrap/lexer.fool) + parallelism measurements.

Run from the repository root with the project venv:

    export PATH="$PWD/.cache/lean/bin:$PWD/.venv/bin:$PATH"
    .venv/bin/python gpu/compiler/results/draft12-e-measure.py            # full run
    .venv/bin/python gpu/compiler/results/draft12-e-measure.py --quick    # fewer warm reps

Outputs (new files only):
    gpu/compiler/results/draft12-e-next-source.json
    gpu/compiler/results/draft12-e-next-source.md

What is measured
----------------
* Real GPU (wgpu Metal, adapter reported in the JSON) wall clock of the
  Draft 12 program path `gpu.compiler.program_ir.program_ir(source, rules)`
  (GPU frontend) + `gpu.compiler.program_wasm.encode_program_gpu(plan, engine)`
  (GPU encoder), if those modules exist at run time.  The frontend is profiled
  by instrumenting the `engine._read` method on the single engine instance
  (readback wait vs. numpy shaping) and the `wgpu` queue.submit (dispatch
  submission vs. readback wait); no implementation file is modified.
* Draft 11 control path (`gpu.compiler.control_wasm.control_ir` +
  `encode_plan_gpu`) for comparison and to show the Draft 11 limits
  (single shared param count, fixed 5-byte LEB, 8 local slots in the old
  frontend).
* The unmodified `bootstrap/lexer.fool` through the GPU program path, plus
  every unmodified top-level declaration it needs (dependency closure in
  source order: the v1 rules table `op_rows`/`op_at`, which are themselves
  top-level declarations of `language/v1.fool`).
* CPU baseline: Stage1 compiler wasm built by Seed C0 from
  `bootstrap.compiler_source()` run via `bootstrap.abi` / `host10.mjs` on the
  same sources (to report the real compiler's verdict and to compare with the
  GPU result; the CPU path is never used by the GPU path).

Times are host wall-clock (time.perf_counter_ns) on the real GPU; there are no
GPU hardware timestamps and no speedup claims.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

RESULTS = ROOT / "gpu" / "compiler" / "results"
STAMP = datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def ms(ns: int) -> float:
    return round(ns / 1e6, 4)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def summarize(samples: list[float]) -> dict:
    if not samples:
        return {}
    return {
        "n": len(samples),
        "min": round(min(samples), 4),
        "median": round(statistics.median(samples), 4),
        "max": round(max(samples), 4),
        "samples": [round(x, 4) for x in samples],
    }


# ---------------------------------------------------------------------------
# small readers for unmodified bootstrap sources (inventory only, not a compiler)
# ---------------------------------------------------------------------------
def lexer_inventory(src: str) -> dict:
    lines = src.splitlines()
    code = re.sub(r"//[^\n]*", "", src)
    per_fn: dict[str, dict] = {}
    cur = None
    fn_lines: dict[str, int] = {}
    for i, l in enumerate(lines, 1):
        c = re.sub(r"//.*", "", l)
        m = re.match(r"fn (\w+)", c)
        if m:
            cur = m.group(1)
            fn_lines[cur] = i
            per_fn[cur] = {"line": i, "if": 0, "else": 0, "for": 0, "let": 0, "return": 0,
                           "len": 0, "index": 0, "calls": [], "bool_ret": 0, "bool_param": 0,
                           "array_param": 0, "true": 0, "false": 0}
        if cur is None:
            continue
        d = per_fn[cur]
        for kw in ("if", "else", "for", "let", "return"):
            d[kw] += len(re.findall(r"\b" + kw + r"\b", c))
        d["true"] += len(re.findall(r"\btrue\b", c))
        d["false"] += len(re.findall(r"\bfalse\b", c))
        d["len"] += len(re.findall(r"\blen\s*\(", c))
        d["index"] += len(re.findall(r"\w\s*\[", c))
        d["bool_ret"] += c.count("-> bool")
        d["bool_param"] += c.count(": bool")
        d["array_param"] += c.count(": [u32]")
        c_calls = re.sub(r"//.*", "", c)
        if re.match(r"fn\s+\w+", c_calls):
            c_calls = re.sub(r"^fn\s+\w+", "", c_calls)
        c_calls = re.sub(r"\b(if|for|while)\s+[a-z_]\w*\s+in\b", r"\1 ", c_calls)
        for m2 in re.finditer(r"\b([a-z_]\w*)\s*\(", c_calls):
            if m2.group(1) not in d["calls"]:
                d["calls"].append(m2.group(1))
    ops = {}
    for m in re.finditer(r"<<|>>|<=|>=|==|!=|[+\-*/%&|^<>]", code):
        ops[m.group()] = ops.get(m.group(), 0) + 1
    return {
        "file": "bootstrap/lexer.fool",
        "bytes": len(src.encode("utf-8")),
        "sha256": sha(src.encode("utf-8")),
        "lines": len(lines),
        "functions": per_fn,
        "operator_token_counts": ops,
        "keywords": {k: len(re.findall(r"\b" + k + r"\b", code)) for k in
                     ("fn", "if", "else", "for", "while", "let", "return", "true", "false", "bool")},
        "len_calls": len(re.findall(r"\blen\s*\(", code)),
        "index_sites": len(re.findall(r"\w\s*\[", code)),
        "array_params": len(re.findall(r":\s*\[u32\]", code)),
        "bool_return_fns": [n for n, d in per_fn.items() if d["bool_ret"]],
        "array_fns": [n for n, d in per_fn.items() if d["array_param"]],
        "comment_lines": sum(1 for l in lines if l.strip().startswith("//")),
    }


def decl_spans(src: str) -> list[dict]:
    """Top-level `fn` declarations with UTF-8 byte spans (inventory only)."""
    spans = []
    for m in re.finditer(r"(?m)^fn\s+(\w+)\s*\(", src):
        name = m.group(1)
        i = src.index("{", m.end())
        depth = 0
        j = i
        while j < len(src):
            if src[j] == "{":
                depth += 1
            elif src[j] == "}":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        start_b = len(src[:m.start()].encode("utf-8"))
        end_b = len(src[:j + 1].encode("utf-8"))
        spans.append({"name": name, "start": m.start(), "end": j + 1, "start_byte": start_b,
                      "end_byte": end_b, "text": src[m.start():j + 1]})
    return spans


def dependency_closure(src: str, wanted: list[str]) -> list[str]:
    """Names of top-level declarations reachable from `wanted` (call sites)."""
    spans = decl_spans(src)
    by_name = {s["name"]: s for s in spans}
    seen: list[str] = []

    def visit(n: str):
        if n in seen or n not in by_name:
            return
        seen.append(n)
        body = by_name[n]["text"]
        body_wo_name = re.sub(r"^fn\s+" + re.escape(n) + r"\b", "", body)
        for m in re.finditer(r"\b([a-z_]\w*)\s*\(", body_wo_name):
            if m.group(1) in by_name:
                visit(m.group(1))

    for w in wanted:
        visit(w)
    return [s["name"] for s in spans if s["name"] in seen]


# ---------------------------------------------------------------------------
# GPU program path instrumentation (read-only wrappers around public modules)
# ---------------------------------------------------------------------------
def load_program_modules():
    """Load the Draft 12 program modules as namespaces.

    `gpu.compiler.__init__` re-exports `program_ir`/`program_wasm` as functions,
    which shadows the same-named submodules on the package object, so the
    modules are loaded from their files directly (read-only).
    """
    import importlib.util

    def load(name: str):
        path = ROOT / "gpu" / "compiler" / f"{name}.py"
        if not path.exists():
            return None, "missing: gpu/compiler/%s.py" % name
        try:
            modname = f"gpu.compiler._d12e_{name}"
            spec = importlib.util.spec_from_file_location(modname, path)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[modname] = mod  # required for relative imports inside the module
            spec.loader.exec_module(mod)
            return mod, None
        except Exception as exc:  # pragma: no cover
            return None, repr(exc)

    pir, pir_err = load("program_ir")
    pwasm, pwasm_err = load("program_wasm")
    return pir, pir_err, pwasm, pwasm_err


def time_program_run(pir, pwasm, engine, source: str, rules: dict, profile: bool = True) -> dict:
    """One full program_ir -> encode_program_gpu run with split timings."""
    import numpy as np

    device = engine.device
    queue = device.queue
    stats = {"submit": 0, "submit_ns": 0, "read": 0, "read_ns": 0, "np_shape_ns": 0}

    orig_submit = queue.submit
    orig_read = engine._read

    def submit(cbs):
        t0 = time.perf_counter_ns()
        r = orig_submit(cbs)
        stats["submit"] += 1
        stats["submit_ns"] += time.perf_counter_ns() - t0
        return r

    def _read(buf, offset=0, size=None):
        t0 = time.perf_counter_ns()
        r = orig_read(buf, offset, size) if size is not None else orig_read(buf, offset)
        stats["read"] += 1
        stats["read_ns"] += time.perf_counter_ns() - t0
        return r

    # numpy conversion inside the encoder read helpers (framebuffer -> bytes)
    orig_fb = np.frombuffer
    state = {"in_read": 0}

    def frombuffer(*a, **k):
        if state["in_read"]:
            t0 = time.perf_counter_ns()
            r = orig_fb(*a, **k)
            stats["np_shape_ns"] += time.perf_counter_ns() - t0
            return r
        return orig_fb(*a, **k)

    queue.submit = submit
    engine._read = _read
    np.frombuffer = frombuffer
    try:
        # ---- frontend ----
        t0 = time.perf_counter_ns()
        plan = pir.program_ir_engine(engine, source, profile=profile) if profile else pir.program_ir_engine(engine, source)
        t1 = time.perf_counter_ns()
        fe_wall = t1 - t0
        fe_submit, fe_submit_ns = stats["submit"], stats["submit_ns"]
        fe_read, fe_read_ns = stats["read"], stats["read_ns"]
        stats.update({"submit": 0, "submit_ns": 0, "read": 0, "read_ns": 0, "np_shape_ns": 0})
        fe_np = 0
        out = {
            "frontend_status": plan.get("status"),
            "frontend_wall_ms": ms(fe_wall),
            "frontend_dispatches_submitted": fe_submit,
            "frontend_dispatches_reported": plan.get("dispatches"),
            "frontend_upload_init_encode_submit_ms": ms(fe_submit_ns),
            "frontend_readback_wait_transfer_ms": ms(fe_read_ns),
            "frontend_read_calls": fe_read,
            "frontend_timings_ms": plan.get("timings_ms"),
            "adapter": plan.get("adapter"),
        }
        out["frontend_unaccounted_ms"] = round(out["frontend_wall_ms"] - out["frontend_upload_init_encode_submit_ms"] - out["frontend_readback_wait_transfer_ms"], 4)
        if plan.get("status") != "ok":
            out["diagnostics"] = plan.get("diagnostics")
            out["functions"] = []
            out["plan_keys"] = sorted(plan.keys())
            out["plan"] = plan
            out["encoder"] = None
            return out
        # ---- encoder ----
        state["in_read"] = 1
        try:
            res = pwasm.encode_program_gpu(plan, engine)
        finally:
            state["in_read"] = 0
        t2 = time.perf_counter_ns()
        enc_wall = t2 - t1
        out["encoder"] = {
            "status": res.get("status"),
            "module_size": res.get("module_size"),
            "module_sha256": res.get("module_sha256"),
            "module": res.get("module"),
            "dispatches": res.get("dispatches"),
            "stage_dispatches": res.get("stage_dispatches"),
            "stage_ms": res.get("stage_ms"),
            "encoder_wall_ms": ms(enc_wall),
            "encoder_encode_submit_ms": ms(stats["submit_ns"]),
            "encoder_readback_wait_transfer_ms": ms(stats["read_ns"] - stats["np_shape_ns"]),
            "encoder_numpy_shaping_ms": ms(stats["np_shape_ns"]),
            "encoder_submit_calls": stats["submit"],
            "encoder_read_calls": stats["read"],
            "resources": res.get("resources"),
            "unsupported_instructions": res.get("unsupported_instructions"),
            "gpu_computed": res.get("gpu_computed"),
            "cpu_computed": res.get("cpu_computed"),
        }
        out["encoder_wall_ms"] = ms(enc_wall)
        out["total_wall_ms"] = ms(t1 - t0 + enc_wall)
        out["functions"] = [
            {"name": f.get("name"), "param_count": f.get("param_count"), "local_count": f.get("local_count"),
             "instruction_count": f.get("instruction_count") or len(f.get("instructions", []))}
            for f in plan.get("functions", [])
        ]
        out["plan_keys"] = sorted(plan.keys())
        out["total_instructions"] = sum(f["instruction_count"] for f in out["functions"])
        return out
    finally:
        queue.submit = orig_submit
        engine._read = orig_read
        np.frombuffer = orig_fb


def time_draft11_run(engine, source: str, rules: dict) -> dict:
    from gpu.compiler import control_wasm

    t0 = time.perf_counter_ns()
    # profile=True makes Engine.control_ir pass through analyze_detailed's
    # timings_ms in the 'details' key (phase1/phase2 marks, host wall clock).
    plan = engine.control_ir(source, profile=True)
    t1 = time.perf_counter_ns()
    out = {"frontend_status": plan.get("status"), "frontend_wall_ms": ms(t1 - t0),
           "frontend_timings_ms": (plan.get("details") or {}).get("timings_ms"),
           "frontend_dispatches": plan.get("dispatches"),
           "diagnostics": plan.get("diagnostics")}
    if plan.get("status") != "ok":
        out["encoder"] = None
        return out
    t2 = time.perf_counter_ns()
    res = control_wasm.encode_plan_gpu(plan, engine=engine)
    t3 = time.perf_counter_ns()
    out["encoder"] = {"status": res.get("status"), "module_size": res.get("module_size"),
                      "module_sha256": res.get("module_sha256"), "dispatches": res.get("dispatches"),
                      "stage_ms": res.get("stage_ms"), "encoder_wall_ms": ms(t3 - t2)}
    out["total_wall_ms"] = ms(t3 - t0)
    return out


# ---------------------------------------------------------------------------
# CPU baseline via the real Stage1 compiler (host10.mjs, ABI v2)
# ---------------------------------------------------------------------------
def stage1_cpu_baseline(sources: dict[str, str], c0_cache: Path) -> dict:
    from seed.api import compile_v0
    from bootstrap import compiler_source
    import bootstrap.abi as abi

    t0 = time.perf_counter_ns()
    S = compiler_source()
    if not c0_cache.exists():
        c0_cache.write_bytes(compile_v0(S))
    w = c0_cache.read_bytes()
    out = {"stage1_wasm_bytes": len(w), "stage1_sha256": sha(w),
           "S_bytes": len(S.encode("utf-8")), "S_sha256": sha(S.encode("utf-8")),
           "stage1_build_and_load_ms": ms(time.perf_counter_ns() - t0), "cases": {}}
    for name, src in sources.items():
        t = time.perf_counter_ns()
        try:
            r = abi.compile(w, src)
            rec = {k: v for k, v in r.items() if k != "binary"}
            if "binary" in r:
                rec["binary_bytes"] = len(r["binary"])
                rec["binary_sha256"] = sha(r["binary"])
            rec["wall_ms"] = ms(time.perf_counter_ns() - t)
        except Exception as exc:
            rec = {"error": repr(exc)}
        out["cases"][name] = rec
    return out


def node_validate(binary: bytes | None, exports: list[str] | None = None, calls: list[dict] | None = None) -> dict:
    if not binary:
        return {"validated": False, "reason": "no module bytes"}
    node = shutil.which("node") or "node"
    # Validate, then (optionally) instantiate and call exported functions on
    # fixed u32 arguments, comparing against a Python expectation when one is given.
    script = r"""
const fs = require('fs');
const b = fs.readFileSync(0);
const req = JSON.parse(process.argv[1] || '{}');
const out = {valid: WebAssembly.validate(b), results: []};
if (out.valid && req.calls && req.calls.length) {
  const mod = new WebAssembly.Module(b);
  const inst = new WebAssembly.Instance(mod, {});
  for (const c of req.calls) {
    const fn = inst.exports[c.fn];
    if (typeof fn !== 'function') { out.results.push({fn: c.fn, error: 'not exported'}); continue; }
    try { out.results.push({fn: c.fn, args: c.args, value: fn(...c.args) >>> 0}); }
    catch (e) { out.results.push({fn: c.fn, args: c.args, trap: String(e).slice(0, 120)}); }
  }
}
console.log(JSON.stringify(out));
"""
    req = {"calls": calls or []}
    p = subprocess.run([node, "-e", script, json.dumps(req)], input=binary, capture_output=True)
    try:
        got = json.loads(p.stdout.decode() or "{}")
    except Exception:
        got = {}
    return {"valid": bool(got.get("valid", False)), "node": node, "results": got.get("results", []),
            "returncode": p.returncode, "stderr": p.stderr.decode().strip()[:400]}


# ---------------------------------------------------------------------------
# sources
# ---------------------------------------------------------------------------
def synthetic_large_function(n_adds: int) -> str:
    """One u32 function with n_adds sequential `let` statements and one return."""
    lines = ["fn big(x: u32) -> u32 {"]
    lines.append("  let a0: u32 = x + 1")
    for i in range(1, n_adds):
        lines.append(f"  let a{i}: u32 = a{i - 1} + {i % 7 + 1}")
    lines.append(f"  return a{n_adds - 1}")
    lines.append("}")
    return "\n".join(lines) + "\n"


def synthetic_many_functions(n_funcs: int, *, call_chain: bool) -> str:
    """n_funcs functions: independent f_k(x)=x*const or a call chain f_k->f_{k-1}."""
    parts = []
    for k in range(n_funcs):
        name = f"f{k}"
        if k == 0:
            parts.append(f"fn {name}(x: u32) -> u32 {{\n  return x + 1\n}}")
        elif call_chain:
            parts.append(f"fn {name}(x: u32) -> u32 {{\n  return f{k - 1}(x) + {k % 5 + 1}\n}}")
        else:
            parts.append(f"fn {name}(x: u32) -> u32 {{\n  let t: u32 = x * {k % 9 + 2}\n  return t + {k % 11}\n}}")
    return "\n\n".join(parts) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="fewer warm repetitions")
    ap.add_argument("--warm", type=int, default=9)
    ap.add_argument("--no-cpu", action="store_true")
    ap.add_argument("--out-json", default=str(RESULTS / "draft12-e-next-source.json"))
    ap.add_argument("--out-md", default=str(RESULTS / "draft12-e-next-source.md"))
    ap.add_argument("--no-program", action="store_true", help="skip the Draft 12 program path (measure Draft 11 only)")
    args = ap.parse_args()
    warm_n = 3 if args.quick else args.warm

    from seed.api import load_rules
    rules = load_rules()
    t_rules = time.perf_counter_ns()
    rules_ms = ms(time.perf_counter_ns() - t_rules)

    from gpu.compiler.engine import get_engine
    t_eng = time.perf_counter_ns()
    engine = get_engine(rules)
    engine_init_ms = ms(time.perf_counter_ns() - t_eng)
    adapter = dict(engine.adapter_info)

    # ---------------- inventory ----------------
    lexer_src = (ROOT / "bootstrap" / "lexer.fool").read_text(encoding="utf-8")
    v1_src = (ROOT / "language" / "v1.fool").read_text(encoding="utf-8")
    inv = lexer_inventory(lexer_src)

    # ---------------- sources to try ----------------
    v1_spans = decl_spans(v1_src)
    # unmodified v1.fool bytes 0..982: the header comment, op_rows and the full
    # op_at (with its trailing comment) = 982 bytes, ending in a newline.
    rules_prefix = v1_src[:v1_src.index("// Meaning ID", v1_src.index("fn op_at"))].rstrip() + "\n"
    assert len(rules_prefix.encode("utf-8")) == 982, len(rules_prefix.encode("utf-8"))
    needed_lexer = dependency_closure(lexer_src, [f["name"] for f in decl_spans(lexer_src)])
    needed_rules = dependency_closure(v1_src, ["op_rows", "op_at"])
    all_lexer_decls = [s for s in decl_spans(lexer_src)]
    # lexer + rules only (the dependency closure)
    lexer_with_rules = rules_prefix + "\n" + lexer_src
    # lexer with the rules closure stripped of the two helpers it needs (minimal)
    sources = {
        "v1_fool_full": {"text": v1_src, "file": "language/v1.fool", "kind": "real unmodified"},
        "lexer_fool_unmodified": {"text": lexer_src, "file": "bootstrap/lexer.fool", "kind": "real unmodified"},
        "lexer_plus_v1_rules_closure": {"text": lexer_with_rules,
                                         "file": "language/v1.fool[:982] + '\\n' + bootstrap/lexer.fool",
                                         "kind": "real unmodified declarations, dependency closure in source order"},
    }
    for name, s in sources.items():
        s["bytes"] = len(s["text"].encode("utf-8"))
        s["sha256"] = sha(s["text"].encode("utf-8"))

    pir, pir_err, pwasm, pwasm_err = load_program_modules()
    if args.no_program:
        pir = None
        pir_err = "skipped (--no-program)"
    program_results = {}
    if pir is not None and pwasm is not None and hasattr(pir, "program_ir_engine"):
        for name, s in sources.items():
            try:
                program_results[name] = time_program_run(pir, pwasm, engine, s["text"], rules)
            except Exception as exc:
                import traceback
                program_results[name] = {"error": repr(exc), "traceback": traceback.format_exc()[-2000:]}
    else:
        program_results = {"unavailable": {"program_ir_error": pir_err, "program_wasm_error": pwasm_err}}

    # ---------------- draft 11 control path for comparison ----------------
    draft11 = {}
    for name, s in sources.items():
        try:
            draft11[name] = time_draft11_run(engine, s["text"], rules)
        except Exception as exc:
            draft11[name] = {"error": repr(exc)}

    # ---------------- minimal counterexamples (for the next extension) ----------------
    counterexamples = {}
    ce_sources = {
        "c1_array_param": "fn f(s: [u32], i: u32) -> u32 { return s[i] }",
        "c2_len": "fn f(s: [u32]) -> u32 { return len(s) }",
        "c3_index_only": "fn f(s: u32, i: u32) -> u32 { return s[i] }",
        "c4_bool_param": "fn f(x: bool) -> u32 { return 1 }",
        "c5_call_u32": "fn g(x: u32) -> u32 { return x + 1 } fn f(x: u32) -> u32 { return g(x) }",
        "c6_for_len": "fn f(s: [u32]) -> u32 { let n: u32 = 0 for j in 0..len(s) { n = n + 1 } return n }",
        "c7_bool_return": "fn f(x: u32) -> bool { return x == 1 }",
        "c8_lexer_digit_only": "fn digit(c: u32) -> bool { if c < 48 { return false } return c <= 57 }",
        "c9_lexer_resume_at": "fn resume_at(s: [u32], i: u32) -> u32 { if s[i] != 47 { return i } return i }",
    }
    for name, text in ce_sources.items():
        rec = {"text": text}
        if pir is not None and hasattr(pir, "program_ir"):
            try:
                plan = pir.program_ir(text, rules)
                rec["program_status"] = plan.get("status")
                rec["diagnostics"] = [
                    {**d, "text": text.encode("utf-8")[d["start"]:d["end"]].decode("utf-8", "replace")}
                    for d in plan.get("diagnostics", [])
                ]
            except Exception as exc:
                rec["program_error"] = repr(exc)
        try:
            d11 = engine.control_ir(text)
            rec["draft11_status"] = d11.get("status")
            rec["draft11_diagnostics"] = [
                {**d, "text": text.encode("utf-8")[d["start"]:d["end"]].decode("utf-8", "replace")}
                for d in d11.get("diagnostics", [])
            ]
        except Exception as exc:
            rec["draft11_error"] = repr(exc)
        counterexamples[name] = rec

    # ---------------- CPU baseline ----------------
    cpu = None
    if not args.no_cpu:
        try:
            cpu = stage1_cpu_baseline({k: v["text"] for k, v in sources.items()}, Path(tempfile.gettempdir()) / "fool_stage1_d12e.wasm")
        except Exception as exc:
            cpu = {"error": repr(exc)}

    # ---------------- real-GPU Draft 11 control path vs CPU Stage1 on the same sources ----------------
    # (Draft 11 keeps the Draft 11 subset; compare verdicts and report the first
    # point where the two paths differ.  Draft 11 module bytes use fixed 5-byte
    # LEB and one shared type, so they are compared through execution, not bytes.)
    d11_vs_cpu = None
    if cpu and "cases" in cpu:
        try:
            import bootstrap.abi as abi
            stage1 = Path(tempfile.gettempdir()) / "fool_stage1_d12e.wasm"
            w = stage1.read_bytes()
            d11_vs_cpu = {}
            for name, s in sources.items():
                c = abi.compile(w, s["text"])
                rec = {"cpu_status": c.get("status"), "cpu_error_name": c.get("error_name"),
                       "cpu_position": c.get("position"),
                       "cpu_position_text": None, "cpu_binary_bytes": len(c.get("binary", b""))}
                if c.get("position") is not None and c.get("status") != 0:
                    pos = int(c["position"])
                    raw = s["text"].encode("utf-8")
                    rec["cpu_position_text"] = raw[pos:pos + 24].decode("utf-8", "replace")
                    rec["cpu_position_line"] = raw[:pos].count(b"\n") + 1
                try:
                    g = engine.control_ir(s["text"])
                    rec["draft11_status"] = g.get("status")
                    rec["draft11_dispatches"] = g.get("dispatches")
                    rec["draft11_diagnostics"] = [
                        {**d, "text": s["text"].encode("utf-8")[d["start"]:d["end"]].decode("utf-8", "replace"),
                         "line": s["text"].encode("utf-8")[:d["start"]].count(b"\n") + 1}
                        for d in g.get("diagnostics", [])]
                except Exception as exc:
                    rec["draft11_error"] = repr(exc)[:500]
                d11_vs_cpu[name] = rec
        except Exception as exc:
            d11_vs_cpu = {"error": repr(exc)}

    # ---------------- timing workloads ----------------
    workloads = {
        "one_large_function_64_lets": synthetic_large_function(64),
        "one_large_function_512_lets": synthetic_large_function(512),
        "one_large_function_2048_lets": synthetic_large_function(2048),
        "many_functions_8_v1_style": None,  # filled below with the real v1.fool
        "many_functions_64_independent": synthetic_many_functions(64, call_chain=False),
        "many_functions_128_independent": synthetic_many_functions(128, call_chain=False),
        "many_functions_64_call_chain": synthetic_many_functions(64, call_chain=True),
        "many_functions_128_call_chain": synthetic_many_functions(128, call_chain=True),
    }
    timing_results = {}
    if pir is not None and pwasm is not None and hasattr(pir, "program_ir_engine"):
        for name, text in workloads.items():
            if text is None:
                # real v1.fool only if the program frontend accepts it
                if program_results.get("v1_fool_full", {}).get("frontend_status") != "ok":
                    timing_results[name] = {"skipped": "program frontend rejected language/v1.fool",
                                            "frontend_status": program_results.get("v1_fool_full", {}).get("frontend_status")}
                    continue
                text = v1_src
            rec = {"source_bytes": len(text.encode("utf-8")), "functions": len(decl_spans(text))}
            try:
                first = time_program_run(pir, pwasm, engine, text, rules)
                rec["cold"] = first
                warm = []
                for _ in range(warm_n):
                    w = time_program_run(pir, pwasm, engine, text, rules, profile=False)
                    warm.append({"frontend": w["frontend_wall_ms"], "encoder": w.get("encoder_wall_ms", 0),
                                 "total": w["total_wall_ms"],
                                 "frontend_submit": w["frontend_upload_init_encode_submit_ms"],
                                 "frontend_read": w["frontend_readback_wait_transfer_ms"],
                                 "encoder_submit": (w.get("encoder") or {}).get("encoder_encode_submit_ms", 0),
                                 "encoder_read": (w.get("encoder") or {}).get("encoder_readback_wait_transfer_ms", 0),
                                 "encoder_shape": (w.get("encoder") or {}).get("encoder_numpy_shaping_ms", 0)})
                rec["warm"] = {k: summarize([x[k] for x in warm]) for k in warm[0]}
                rec["status"] = first.get("encoder", {}).get("status") if first.get("encoder") else first.get("frontend_status", first.get("frontend_status"))
                rec["module_size"] = (first.get("encoder") or {}).get("module_size")
                rec["module_sha256"] = (first.get("encoder") or {}).get("module_sha256")
                rec["total_instructions"] = first.get("total_instructions")
                rec["functions_meta"] = first.get("functions")
                mod = (first.get("encoder") or {}).get("module")
                calls = None
                if name.startswith("one_large_function_64"):
                    calls = [{"fn": "big", "args": [5]}]  # expected 5 + 64
                elif name == "many_functions_8_v1_style":
                    calls = [{"fn": "f0", "args": [10]}, {"fn": "f7", "args": [10]}]
                elif name == "many_functions_8_v1_real":
                    calls = [{"fn": "op_at", "args": [0, 0]}, {"fn": "op_at", "args": [1, 3]},
                             {"fn": "mul32", "args": [123456789, 1000003]}, {"fn": "eval_ref", "args": [2, 7, 9]}]
                elif name.startswith("many_functions_64_independent") or name.startswith("many_functions_128_independent"):
                    calls = [{"fn": "f0", "args": [10]}, {"fn": "f7", "args": [10]}]
                elif name.startswith("many_functions_64_call_chain") or name.startswith("many_functions_128_call_chain"):
                    calls = [{"fn": "f7", "args": [10]}, {"fn": "f63", "args": [10]}]
                v = node_validate(mod, calls=calls)
                if calls:
                    # Python expectations for the fixed u32 arguments above.
                    def _ind(k, x):
                        t = (x * (k % 9 + 2)) & 0xFFFFFFFF
                        return (t + k % 11) & 0xFFFFFFFF
                    def _chain(k, x):
                        v = (x + 1) & 0xFFFFFFFF
                        for j in range(1, k + 1):
                            v = (v + j % 5 + 1) & 0xFFFFFFFF
                        return v
                    exp = []
                    for c in calls:
                        if c["fn"] == "big":
                            exp.append((5 + 64) & 0xFFFFFFFF)
                        elif c["fn"] == "op_at":
                            r, col = c["args"]
                            table = {0: [43, 10, 0, 1], 1: [42, 20, 0, 2]}
                            exp.append(table[r][col] if col < 4 else 0xFFFFFFFF)
                        elif c["fn"] == "mul32":
                            exp.append((c["args"][0] * c["args"][1]) & 0xFFFFFFFF)
                        elif c["fn"] == "eval_ref":
                            m, a, b = c["args"]
                            exp.append(((a + b) if m == 1 else ((a * b) & 0xFFFFFFFF) if m == 2 else 0) & 0xFFFFFFFF)
                        elif c["fn"].startswith("f") and ("_independent" in name or "_v1_style" in name):
                            exp.append(_ind(int(c["fn"][1:]), c["args"][0]))
                        else:
                            exp.append(_chain(int(c["fn"][1:]), c["args"][0]))
                    v["expected"] = exp
                    v["all_match"] = all(("value" in r and r["value"] == e) for r, e in zip(v["results"], exp)) and len(v["results"]) == len(exp)
                rec["validate_node"] = v
            except Exception as exc:
                import traceback
                rec["error"] = repr(exc)
                rec["traceback"] = traceback.format_exc()[-1500:]
            timing_results[name] = rec

    # ---------------- draft 11 timing comparison on supported inputs ----------------
    d11_timing = {}
    if program_results.get("v1_fool_full", {}).get("frontend_status") == "ok":
        d11_cases = {"many_functions_8_v1_real": v1_src}
    else:
        d11_cases = {"many_functions_8_v1_style_synthetic": "\n\n".join(
            [f"fn f{k}(x: u32) -> u32 {{\n  let a: u32 = x + {k + 1}\n  return a * 3\n}}" for k in range(8)]) + "\n"}
    d11_cases["one_large_function_64_lets"] = workloads["one_large_function_64_lets"]
    d11_cases["many_functions_64_independent"] = workloads["many_functions_64_independent"]
    d11_cases["many_functions_128_independent"] = workloads["many_functions_128_independent"]
    for name, text in d11_cases.items():
        try:
            first = time_draft11_run(engine, text, rules)
            samples = []
            for _ in range(max(3, warm_n)):
                t0 = time.perf_counter_ns()
                r = time_draft11_run(engine, text, rules)
                samples.append(r.get("total_wall_ms", 0))
            d11_timing[name] = {"cold": first, "warm_total_ms": summarize(samples),
                                "frontend_status": first.get("frontend_status")}
        except Exception as exc:
            d11_timing[name] = {"error": repr(exc)}

    # ---------------- assemble report ----------------
    report = {
        "generated": STAMP,
        "task": "Draft 12 task E: next real source (bootstrap/lexer.fool) and parallelism/wall-clock measurements",
        "environment": {
            "platform": platform.platform(), "machine": platform.machine(),
            "python": platform.python_version(),
            "wgpu": getattr(__import__("wgpu"), "__version__", None),
            "numpy": __import__("numpy").__version__,
            "node": subprocess.run([shutil.which("node") or "node", "--version"], capture_output=True, text=True).stdout.strip(),
            "wasm_validate": (subprocess.run([shutil.which("wasm-validate") or "wasm-validate", "--version"], capture_output=True, text=True).stdout or "").strip() or None,
        },
        "adapter": adapter,
        "real_gpu": adapter.get("adapter_type") not in ("Cpu", "CPU") and adapter.get("backend_type") == "Metal",
        "engine_init_ms": engine_init_ms,
        "rules_load_ms": rules_ms,
        "rules": rules,
        "measurement_note": (
            "Host wall-clock via time.perf_counter_ns on a real integrated GPU (wgpu Metal). No GPU hardware timestamps. "
            "'upload_init_encode_submit' is the time of queue.submit calls (encode + submission, not GPU completion); "
            "'readback' is the time of engine._read calls (GPU wait + map/transfer, including wait for completion). "
            "The frontend was split by wrapping queue.submit / engine._read on the single Engine instance; the encoder uses "
            "its own stage_ms (per-stage dispatch encode) plus the same wrappers. Warm = repeats after the first call, pipelines cached. "
            "No speedup is claimed."
        ),
        "program_modules": {"program_ir": pir is not None and not args.no_program, "program_wasm": pwasm is not None and not args.no_program,
                            "program_ir_error": pir_err, "program_wasm_error": pwasm_err,
                            "program_ir_bytes": len((ROOT / "gpu/compiler/program_ir.py").read_bytes()) if pir else None,
                            "program_ir_sha256": sha((ROOT / "gpu/compiler/program_ir.py").read_bytes()) if pir else None,
                            "program_wasm_bytes": len((ROOT / "gpu/compiler/program_wasm.py").read_bytes()) if pwasm else None,
                            "program_wasm_sha256": sha((ROOT / "gpu/compiler/program_wasm.py").read_bytes()) if pwasm else None},
        "lexer_inventory": inv,
        "dependency_closure": {"lexer_needed_lexer_decls": needed_lexer, "rules_needed_decls": needed_rules},
        "sources": {k: {"file": v["file"], "kind": v["kind"], "bytes": v["bytes"], "sha256": v["sha256"]} for k, v in sources.items()},
        "program_path_results": program_results,
        "draft11_control_path_results": draft11,
        "counterexamples": counterexamples,
        "timings_program_path": timing_results,
        "timings_draft11_control_path": d11_timing,
        "cpu_stage1_baseline": cpu,
        "draft11_vs_cpu_stage1": d11_vs_cpu,
        "parallelism_explanation": PARALLELISM,
        "unexecuted": UNEXECUTED,
    }
    out_json = Path(args.out_json)
    out_json.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")

    md = render_md(report)
    Path(args.out_md).write_text(md, encoding="utf-8")
    print(json.dumps({"json": str(out_json), "md": args.out_md,
                      "program_ir": pir is not None, "program_wasm": pwasm is not None,
                      "statuses": {k: (v.get("frontend_status") if isinstance(v, dict) else None) for k, v in program_results.items()},
                      "timing_cases": list(timing_results)}, indent=2, default=str))


PARALLELISM = [
    "Draft 11/12 GPU frontend: every kernel that parses/lowers functions dispatches one invocation per function; gid.x is the function ID in declaration order (reverse_functions audit maps gid.x -> F-1-gid.x).",
    "Inside one function all statements, expressions, control flow (if/else/for/return) and local numbering are executed sequentially by that single invocation; there is no parallel statement evaluation and no intra-function parallelism.",
    "Parallelism is inter-function (independent functions proceed concurrently across invocations/workgroups) and data-parallel over tokens/bytes/instructions in the scan, placement, length, offset, byte and frame kernels (gid.x = token, byte, instruction slot or function slot as labelled per kernel).",
    "One invocation per function means a single huge function gets exactly one invocation in the frontend: its wall time is dominated by that invocation's sequential work plus O(log N) Hillis-Steele scan dispatches; many functions fan out across invocations (workgroups of 64 invocations) but each still runs sequentially inside.",
    "Encoder: gid.x addresses instruction slots (P = next power of two of N instructions; padding slots are inert), function slots (F), or one frame-plan invocation; prefix scans over P and F use separate dispatches per step.",
]

UNEXECUTED = [
    "No GPU hardware timestamp queries: per-kernel GPU durations are not separated from queue wait/readback; only host wall clock and submit/read durations are reported.",
    "No execution of a GPU-compiled lexer.fool module: the program path rejects it (see first_unsupported); the Stage1 CPU compiler also rejects the unmodified file alone because the v1 rules table is not included (see cpu_stage1_baseline).",
    "No software-adapter comparison; no CPU-vs-GPU speedup claim.",
    "No test of arrays/len/indexing on GPU: not implemented in the Draft 12 program subset; only the minimal counterexamples are recorded.",
]


def render_md(r: dict) -> str:
    L = []
    a = L.append
    a("# Draft 12 task E evidence: next real source and parallelism\n")
    a(f"Generated: {r['generated']}\n")
    a(f"- Adapter: **{r['adapter'].get('device')}**, backend **{r['adapter'].get('backend_type')}**, adapter_type **{r['adapter'].get('adapter_type')}** (real GPU: {r['real_gpu']}). Engine init {r['engine_init_ms']} ms, rules load {r['rules_load_ms']} ms.")
    a(f"- Program modules present: program_ir={r['program_modules']['program_ir']}, program_wasm={r['program_modules']['program_wasm']}.")
    a("- " + r["measurement_note"])
    a("\n## 1. bootstrap/lexer.fool construct inventory\n")
    inv = r["lexer_inventory"]
    a(f"- {inv['file']}: {inv['bytes']} bytes, {inv['lines']} lines, sha256 `{inv['sha256']}`; {len(inv['functions'])} functions; {inv['comment_lines']} comment lines.")
    a(f"- Keywords: {inv['keywords']}; len() calls: {inv['len_calls']}; indexing sites: {inv['index_sites']}; `[u32]` params: {inv['array_params']}; bool-return functions: {inv['bool_return_fns']}; array functions: {inv['array_fns']}.")
    a("- Operator token counts: " + json.dumps(inv["operator_token_counts"], sort_keys=True))
    a("\n| fn | line | if | for | let | return | len | index | calls | bool ret | [u32] param |")
    a("|---|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|")
    for n, d in inv["functions"].items():
        a(f"| {n} | {d['line']} | {d['if']} | {d['for']} | {d['let']} | {d['return']} | {d['len']} | {d['index']} | {', '.join(d['calls'])} | {d['bool_ret']} | {d['array_param']} |")
    a("\nDependency closure (call sites among top-level declarations): " + json.dumps(r["dependency_closure"]))
    a("\nConstructs used in lexer.fool (source lines): functions with 1-3 u32 parameters and u32/bool results; `let x: u32 = expr` (L33, L38, L90, L115); assignment `n = expr` (L120); `if cond { ... }` without else (many, e.g. L3); nested single-line if (L41); `return expr` (L4, L17, L29 ...); `for i in lo..hi { ... }` with ranges `(i + 2)..len(s)`, `next..len(s)`, `0..op_rows()`, `i..end` (L25, L74, L83, L93, L116); parentheses and operator precedence (`(i + 2)`, `((n << 3) + (n << 1)) + d` L120); comparisons ==, !=, <, <=, >, >= returning bool (L3, L22, L39); `+`, `<<`; literals 0..4294967295 (u32 wraparound idioms `s[i + 4294967295]` L40, `s[j] + 4294967248` L117); `true`/`false` literals; `bool` return type (L2, L7, L15) and one `bool` parameter `check` (L114); `[u32]` array parameters (L21, L32, L89, L114); indexing `s[i]`, `s[next]`, `s[j]` (L22, L24, L26, L27, L33, L40, L54, L57, L60, L63, L64, L67, L68, L71, L75, L90, L93, L117); `len(s)` (L23, L25, L29, L54, L57, L60, L63, L64, L67, L68, L71, L74, L77); direct calls to earlier lexer functions `digit(c)`, `letter(c)`, `word(c)` (L16, L17, L41, L73, L75, L91-L93) and forward-to-table calls `op_rows()`, `op_at(row, 0)` (L83, L84) defined in the v1 rules table. No else, while, break, continue, match, struct, expression statements, comments beyond //, or non-ASCII.")
    a("\n## 2. Unmodified sources through the GPU program path\n")
    for name, s in r["sources"].items():
        p = r["program_path_results"].get(name, {})
        a(f"### {name} — {s['file']} ({s['kind']}, {s['bytes']} bytes, sha256 `{s['sha256']}`)")
        if "error" in p:
            a(f"- ERROR {p['error']}")
            continue
        if "unavailable" in p:
            a(f"- unavailable: {p['unavailable']}")
            continue
        a(f"- frontend status: **{p.get('frontend_status')}**, dispatches {p.get('frontend_dispatches_submitted')} (reported {p.get('frontend_dispatches_reported')}), frontend wall {p.get('frontend_wall_ms')} ms (submit {p.get('frontend_upload_init_encode_submit_ms')} ms, readback {p.get('frontend_readback_wait_transfer_ms')} ms)")
        if p.get("diagnostics"):
            a("- diagnostics: `" + json.dumps(p["diagnostics"], ensure_ascii=False) + "`")
        if p.get("functions"):
            a("- functions: " + json.dumps(p["functions"], ensure_ascii=False))
        if p.get("encoder"):
            e = p["encoder"]
            a(f"- encoder status: **{e['status']}**, module {e['module_size']} bytes sha256 `{e['module_sha256']}`, dispatches {e['dispatches']}, encoder wall {e['encoder_wall_ms']} ms")
            a(f"- total wall: {p['total_wall_ms']} ms; functions: {p['functions']}; instructions: {p.get('total_instructions')}")
            a(f"- encoder stage_ms: `{json.dumps(e['stage_ms'])}`")
            a(f"- encoder stage_dispatches: `{json.dumps(e['stage_dispatches'])}`")
    a("\n### Draft 11 control path on the same sources (for comparison)\n")
    a("```json")
    a(json.dumps(r["draft11_control_path_results"], indent=2, ensure_ascii=False))
    a("```")
    a("\n### Minimal counterexamples (diagnostic code, UTF-8 byte offsets, source text)\n")
    a("```json")
    a(json.dumps(r["counterexamples"], indent=2, ensure_ascii=False))
    a("```")
    a("\n### CPU baseline: real Stage1 compiler (Seed C0 build of S) via host10.mjs\n")
    a("```json")
    a(json.dumps(r["cpu_stage1_baseline"], indent=2, ensure_ascii=False))
    a("```")
    a("\n### Draft 11 control path (real GPU) vs CPU Stage1 (host10.mjs) on the same sources\n")
    a("```json")
    a(json.dumps(r.get("draft11_vs_cpu_stage1"), indent=2, ensure_ascii=False))
    a("```")
    a("\n## 3. Wall-clock timings (program path, real GPU)\n")
    for name, t in r["timings_program_path"].items():
        a(f"### {name}")
        if "skipped" in t or "error" in t:
            a(f"- {json.dumps(t)[:600]}")
            continue
        c = t["cold"]
        a(f"- source {t['source_bytes']} bytes, {t['functions']} functions, status **{t.get('status')}**, module {t.get('module_size')} bytes, instructions {t.get('total_instructions')}")
        a(f"- cold total {c['total_wall_ms']} ms = frontend {c['frontend_wall_ms']} (submit {c['frontend_upload_init_encode_submit_ms']} / readback {c['frontend_readback_wait_transfer_ms']}) + encoder {c.get('encoder_wall_ms')} ms")
        if c.get("frontend_timings_ms"):
            a(f"- frontend timings_ms (host marks): `{json.dumps(c['frontend_timings_ms'])}`")
        if c.get("encoder"):
            a(f"- encoder stage_ms: `{json.dumps(c['encoder']['stage_ms'])}`")
            a(f"- encoder stage_dispatches: `{json.dumps(c['encoder']['stage_dispatches'])}`")
            a(f"- frontend dispatches {c['frontend_dispatches_submitted']} + encoder dispatches {c['encoder']['dispatches']} = {c['frontend_dispatches_submitted'] + c['encoder']['dispatches']}")
            if c["encoder"].get("resources"):
                res = c["encoder"]["resources"]
                a(f"- encoder resources: instrs {res['n_instrs']} padded {res['instr_padded']}, funcs {res['n_funcs']}, module buffer {res['module_buffer_capacity_bytes']} B, total buffers {res['total_buffer_bytes']} B, private arrays {res['private_arrays']}")
        w = t["warm"]
        a(f"- warm (n={w['total']['n']}): total median {w['total']['median']} ms [min {w['total']['min']}, max {w['total']['max']}]; frontend median {w['frontend']['median']} (submit {w['frontend_submit']['median']}, readback {w['frontend_read']['median']}); encoder median {w['encoder']['median']} (submit {w['encoder_submit']['median']}, readback {w['encoder_read']['median']}, numpy shaping {w['encoder_shape']['median']})")
        a(f"- node WebAssembly.validate: {t.get('validate_node')}\n")
    a("\n### Draft 11 control path timings (for comparison)\n")
    a("```json")
    a(json.dumps(r["timings_draft11_control_path"], indent=2, ensure_ascii=False))
    a("```")
    a("\n## 4. Parallelism of the current control path\n")
    for x in r["parallelism_explanation"]:
        a(f"- {x}")
    a("\n## 5. Unexecuted / limits\n")
    for x in r["unexecuted"]:
        a(f"- {x}")
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    main()
