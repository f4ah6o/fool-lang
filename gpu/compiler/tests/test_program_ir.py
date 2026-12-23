"""Real-GPU tests for the Draft 12 GPU program IR frontend (``program_ir``).

Every test drives the public GPU path: raw source text + rules -> GPU
shaders -> typed multi-function plan.  Expected values are hand-written from
the language rules in docs/DRAFT12-GPU-CONTROL-IR.md (and, where practical,
compared against the CPU Stage2 baseline compiler at
/tmp/fool-stage-baseline/stage2/stage2.wasm).

Run with::

    .venv/bin/python -m unittest gpu.compiler.tests.test_program_ir -v
"""
from __future__ import annotations

import os
import unittest
from pathlib import Path

import importlib
program_ir = importlib.import_module('gpu.compiler.program_ir')
MAX_FUNCTIONS = program_ir.MAX_FUNCTIONS
program_ir_engine = program_ir.program_ir_engine
get_program_engine = program_ir.get_program_engine
program_ir = program_ir.program_ir
from seed.api import load_rules

ROOT = Path(__file__).resolve().parents[3]
V1 = (ROOT / "language" / "v1.fool").read_text(encoding="utf-8")
STAGE2 = Path("/tmp/fool-d12-baseline/stage2/stage2.wasm")


def ops(instructions: list[dict]) -> list[int]:
    return [i["op"] for i in instructions]


def imms(instructions: list[dict]) -> list[int]:
    return [i["imm"] for i in instructions]


def calls(instructions: list[dict]) -> list[int]:
    return [i["imm"] for i in instructions if i["op"] == 0x10]


def diag_codes(plan: dict) -> list[str]:
    return [d["code"] for d in plan["diagnostics"]]


def stage2(source: str) -> dict | None:
    """Compile with the CPU Stage2 baseline when the wasm is available."""
    if not STAGE2.exists():
        return None
    from bootstrap import abi

    return abi.compile(STAGE2.read_bytes(), source)


class ProgramIrGpu(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rules = load_rules()
        cls.engine = get_program_engine(cls.rules)

    # ------------------------------------------------------------------ helpers
    def ok(self, source: str) -> dict:
        plan = program_ir(source, self.rules)
        self.assertEqual(plan["status"], "ok", plan.get("diagnostics"))
        self.assertEqual(plan["diagnostics"], [])
        return plan

    def rejected(self, source: str, code: str | None = None) -> dict:
        plan = program_ir(source, self.rules)
        self.assertEqual(plan["status"], "rejected", plan)
        self.assertEqual(plan["functions"], [])
        self.assertTrue(plan["diagnostics"])
        if code is not None:
            self.assertIn(code, diag_codes(plan), plan["diagnostics"])
        return plan

    def assert_stage2_agrees(self, source: str, plan: dict) -> None:
        ref = stage2(source)
        if ref is None:
            return
        if ref["status"] == 0:
            self.assertEqual(plan["status"], "ok", (source, ref, plan["diagnostics"]))
        elif ref["status"] == 2:
            self.assertEqual(plan["status"], "rejected", (source, ref))

    # ------------------------------------------------------------------ unmodified v1.fool
    def test_v1_fool_unmodified_accepted_in_declaration_order(self) -> None:
        plan = self.ok(V1)
        names = [f["name"] for f in plan["functions"]]
        self.assertEqual(names, ["op_rows", "op_at", "meaning_of", "type_rows",
                                 "type_at", "type_of", "mul32", "eval_ref"])
        self.assertEqual([f["param_count"] for f in plan["functions"]], [0, 2, 1, 0, 2, 3, 2, 3])
        self.assertEqual([f["param_names"] for f in plan["functions"]], [
            [], ["row", "col"], ["symbol"], [], ["row", "col"],
            ["meaning", "left", "right"], ["a", "b"], ["meaning", "a", "b"]])
        # call graph: direct callee IDs in declaration order
        by_name = {f["name"]: f for f in plan["functions"]}
        self.assertEqual(by_name["meaning_of"]["calls"], [0, 1, 1])
        self.assertEqual(by_name["type_of"]["calls"], [3, 4, 4, 4, 4])
        self.assertEqual(by_name["eval_ref"]["calls"], [6])
        self.assertEqual(by_name["op_rows"]["calls"], [])
        # call instructions: opcode 0x10 with callee function ID
        meaning_ops = by_name["meaning_of"]["instructions"]
        self.assertEqual(calls(meaning_ops), [0, 1, 1])
        type_ops = by_name["type_of"]["instructions"]
        self.assertEqual(calls(type_ops), [3, 4, 4, 4, 4])
        eval_ops = by_name["eval_ref"]["instructions"]
        self.assertEqual(calls(eval_ops), [6])
        # every function ends with unreachable,end
        for fn in plan["functions"]:
            self.assertEqual(fn["instructions"][-2:], [{"op": 0x00, "imm": 0}, {"op": 0x0B, "imm": 0}])
            self.assertEqual(fn["instruction_count"], len(fn["instructions"]))
            self.assertGreaterEqual(fn["local_count"], fn["param_count"])
        # mul32 uses a hidden bound temp after its user locals: params 0,1; acc=2; i=3; tmp=4
        mul = by_name["mul32"]
        self.assertEqual(mul["local_count"], 5)
        self.assertEqual(ops(mul["instructions"]).count(0x02), 1)
        self.assertEqual(ops(mul["instructions"]).count(0x03), 1)
        self.assertIn(0x4F, ops(mul["instructions"]))  # unsigned >=
        # name / param byte ranges are UTF-8 byte offsets into the raw text
        raw = V1.encode("utf-8")
        for fn in plan["functions"]:
            s, e = fn["name_range"]
            self.assertEqual(raw[s:e].decode("utf-8"), fn["name"])
            for k, (ps, pe) in enumerate(fn["param_ranges"]):
                self.assertEqual(raw[ps:pe].decode("utf-8"), fn["param_names"][k])
        # the plan is GPU computed and the host only shaped JSON
        self.assertTrue(plan["gpu_computed"])
        self.assertTrue(all("host" in item for item in plan["cpu_computed"]))
        self.assertGreater(plan["dispatches"], 10)
        self.assertEqual(plan["function_count_limit"], MAX_FUNCTIONS)
        # tokens include no comment text; offsets are UTF-8 bytes
        for kind, s, e in plan["tokens"]:
            self.assertTrue(0 <= s < e <= len(raw))
            self.assertNotEqual(raw[s:e].startswith(b"//"), True)

    # ------------------------------------------------------------------ calls
    def test_forward_reference_two_functions(self) -> None:
        src = "fn a(x: u32) -> u32 { return b(x) + 1 }\nfn b(y: u32) -> u32 { return y * 2 }\n"
        plan = self.ok(src)
        a, b = plan["functions"]
        self.assertEqual((a["name"], b["name"]), ("a", "b"))
        self.assertEqual(a["calls"], [1])
        self.assertEqual(b["calls"], [])
        # a: local.get 0; call 1; i32.const 1; i32.add; return; unreachable; end
        self.assertEqual([(i["op"], i["imm"]) for i in a["instructions"]], [
            (0x20, 0), (0x10, 1), (0x41, 1), (0x6A, 0), (0x0F, 0), (0x00, 0), (0x0B, 0)])
        self.assertEqual([(i["op"], i["imm"]) for i in b["instructions"]], [
            (0x20, 0), (0x41, 2), (0x6C, 0), (0x0F, 0), (0x00, 0), (0x0B, 0)])
        self.assert_stage2_agrees(src, plan)

    def test_zero_arg_and_multi_arg_calls(self) -> None:
        src = ("fn op_rows() -> u32 { return 2 }\n"
               "fn add3(a: u32, b: u32, c: u32) -> u32 { return a + b + c }\n"
               "fn f() -> u32 { return add3(op_rows(), 10, 20) + op_rows() }\n")
        plan = self.ok(src)
        self.assertEqual([f["param_count"] for f in plan["functions"]], [0, 3, 0])
        self.assertEqual([f["name"] for f in plan["functions"]], ["op_rows", "add3", "f"])
        f = plan["functions"][2]
        self.assertEqual(f["calls"], [1, 0, 0])  # per-call occurrences in emission order
        ins = f["instructions"]
        # arguments left-to-right before the call: op_rows() -> call 0, 10, 20, call 1
        self.assertEqual(calls(ins), [0, 1, 0])
        ci = [k for k, i in enumerate(ins) if i["op"] == 0x10]
        # the first call op_rows() has no arguments; the second call add3's
        # arguments (10, 20) precede it directly.
        self.assertEqual([ins[ci[0] + 1]["op"], ins[ci[0] + 1]["imm"],
                          ins[ci[0] + 2]["op"], ins[ci[0] + 2]["imm"]],
                         [0x41, 10, 0x41, 20])
        self.assert_stage2_agrees(src, plan)

    def test_nested_calls_in_expressions_conditions_and_bounds(self) -> None:
        src = ("fn inc(x: u32) -> u32 { return x + 1 }\n"
               "fn double(x: u32) -> u32 { return x * 2 }\n"
               "fn pick(c: u32, a: u32, b: u32) -> u32 { if c == 1 { return a } return b }\n"
               "fn f(n: u32) -> u32 {\n"
               "  let acc: u32 = 0\n"
               "  for i in 0..double(n) {\n"
               "    if pick(1, inc(i), 0) == double(inc(i)) { acc = acc + pick(1, i, 0) }\n"
               "  }\n"
               "  return pick(double(1), inc(acc), 0)\n"
               "}\n")
        plan = self.ok(src)
        f = plan["functions"][3]
        self.assertEqual(sorted(set(f["calls"])), [0, 1, 2])
        # nested f(g(x), h(y)) arguments are emitted before the outer call
        self.assertEqual(calls(f["instructions"]).count(2), 3)
        self.assertIn(0x02, ops(f["instructions"]))
        self.assertIn(0x03, ops(f["instructions"]))
        # the loop bound is a call: its instructions precede block/loop
        ins = f["instructions"]
        block_i = ops(ins).index(0x02)
        # prologue is: call double(n) -> local.set hidden temp -> block
        self.assertEqual(ins[block_i - 1]["op"], 0x21)
        self.assertEqual(ins[block_i - 2]["op"], 0x10)  # call double(...)
        self.assertEqual(ins[block_i - 2]["imm"], 1)
        # type errors: a call used as an if condition, bool as a call argument
        bad_cond = "fn g() -> u32 { return 1 }\nfn f() -> u32 { if g() { return 1 } return 0 }\n"
        self.rejected(bad_cond, "E0002")
        bad_arg = ("fn b(x: u32) -> u32 { return x }\n"
                   "fn f(a: u32) -> u32 { return b(a == 1) }\n")
        self.rejected(bad_arg, "E0002")

    def test_undefined_callee_and_wrong_arity(self) -> None:
        plan = self.rejected("fn f() -> u32 { return nope() }\n", "E0003")
        d = [d for d in plan["diagnostics"] if d["code"] == "E0003"][0]
        src = "fn f() -> u32 { return nope() }\n"
        self.assertEqual(d["start"], src.encode().index(b"nope"))
        self.assert_stage2_agrees(src, plan)
        for src in (
            "fn g(x: u32) -> u32 { return x }\nfn f() -> u32 { return g() }\n",
            "fn g() -> u32 { return 1 }\nfn f() -> u32 { return g(1) }\n",
            "fn g(x: u32, y: u32) -> u32 { return x + y }\nfn f() -> u32 { return g(1) }\n",
        ):
            plan = self.rejected(src, "E0002")
            self.assert_stage2_agrees(src, plan)

    def test_reserved_and_duplicate_function_names(self) -> None:
        src = "fn memory(x: u32) -> u32 { return x }\n"
        plan = self.rejected(src, "E0005")
        d = plan["diagnostics"][0]
        self.assertEqual(src.encode()[d["start"]:d["end"]], b"memory")
        self.assert_stage2_agrees(src, plan)
        src = "fn f() -> u32 { return 1 }\nfn f() -> u32 { return 2 }\n"
        plan = self.rejected(src, "E0005")
        d = plan["diagnostics"][0]
        self.assertEqual(src.encode()[d["start"]:d["end"]], b"f")
        self.assertEqual(d["start"], src.encode().rindex(b"f()"))
        self.assert_stage2_agrees(src, plan)

    # ------------------------------------------------------------------ else if / returns
    def test_else_if_chain_is_explicitly_unsupported(self) -> None:
        # Draft 12 current limitation: `else if` chains are rejected (E0001),
        # while `else { if ... }` works and v1.fool does not use `else if`.
        src = ("fn f(x: u32) -> u32 { if x == 1 { return 7 } else if x == 2 { return 8 } "
               "else if x == 3 { return 9 } return 10 }\n")
        plan = program_ir(src, self.rules)
        self.assertEqual(plan["status"], "rejected", plan.get("diagnostics"))
        self.assertEqual(plan["functions"], [])
        self.assertTrue(any(d["code"] == "E0001" for d in plan["diagnostics"]), plan["diagnostics"])
        # nested `else { if ... }` is accepted and executable
        src2 = ("fn f(x: u32) -> u32 { if x == 1 { return 7 } else { if x == 2 { return 8 } "
                "else { return 9 } } }\n")
        plan2 = self.ok(src2)
        self.assertEqual(ops(plan2["functions"][0]["instructions"]).count(0x04), 2)
        self.assert_stage2_agrees(src2, plan2)


    def test_all_paths_return_analysis_matches_cpu_driver(self) -> None:
        cases = [
            # (source, expected status, expected E0006 byte position or None)
            ("fn f(x:u32)->u32 { if x == 1 { return 7 } }", "rejected", 42),
            ("fn f(x:u32)->u32 { for i in 0..x { return i } }", "rejected", 46),
            ("fn f(x:u32)->u32 { return x return 1 }", "rejected", 28),
            ("fn f(x:u32)->u32 { if x == 1 { return 7 } else { return 8 } }", "ok", None),
            ("fn f(x:u32)->u32 { if x == 1 { return 7 } return 8 }", "ok", None),
            # `else if` chains are a documented current limitation (E0001, not E0006).
            ("fn f(x:u32)->u32 { if x == 1 { return 7 } else { return 8 } return 1 }", "rejected", 60),
            ("fn f(x:u32)->u32 { if x == 1 { if x == 2 { return 1 } else { return 2 } } else { return 3 } }", "ok", None),
            ("fn f(x:u32)->u32 { if x == 1 { if x == 2 { return 1 } } else { return 3 } }", "rejected", 74),
            ("fn f(x:u32)->u32 { for i in 0..x { if x == 2 { return 1 } else { return 2 } } return 3 }", "ok", None),
            ("fn f(x:u32)->u32 { return 1 if x == 2 { return 2 } }", "rejected", 28),
            ("fn f(x:u32)->u32 { if x == 1 { return 1 return 2 } return 3 }", "rejected", 40),
        ]
        for src, status, pos in cases:
            plan = program_ir(src, self.rules)
            self.assertEqual(plan["status"], status, (src, plan["diagnostics"]))
            ref = stage2(src)
            if status == "rejected":
                self.assertEqual(plan["functions"], [])
                d = [d for d in plan["diagnostics"] if d["code"] == "E0006"]
                self.assertTrue(d, (src, plan["diagnostics"]))
                self.assertEqual(d[0]["start"], pos, (src, plan["diagnostics"]))
                if ref is not None and ref["status"] == 2:
                    self.assertEqual(ref["error_name"], "control_flow", src)
                    self.assertEqual(ref["position"], d[0]["start"], src)
            else:
                self.assertEqual(plan["diagnostics"], [], src)
                if ref is not None:
                    self.assertEqual(ref["status"], 0, (src, ref))

    # ------------------------------------------------------------------ recursion
    def test_direct_mutual_indirect_recursion_rejected_with_e0006(self) -> None:
        cases = {
            "direct": "fn f(x: u32) -> u32 { return f(x) }\n",
            "mutual": "fn a(x: u32) -> u32 { return b(x) }\nfn b(x: u32) -> u32 { return a(x) }\n",
            "indirect": ("fn a(x: u32) -> u32 { return b(x) }\nfn b(x: u32) -> u32 { return c(x) }\n"
                         "fn c(x: u32) -> u32 { return a(x) }\n"),
        }
        for name, src in cases.items():
            with self.subTest(name=name):
                plan = self.rejected(src, "E0006")
                d = [d for d in plan["diagnostics"] if d["code"] == "E0006"]
                # one E0006 is reported per function on the cycle, at a call site
                self.assertGreaterEqual(len(d), 1, plan["diagnostics"])
                self.assertEqual(len(d), len({x["start"] for x in d}), plan["diagnostics"])
                for diag in d:
                    self.assertGreater(diag["start"], 0, plan["diagnostics"])
                ref = stage2(src)
                if ref is not None:
                    self.assertEqual(ref["status"], 2, (name, ref))
                    self.assertEqual(ref["error_name"], "control_flow", (name, ref))

    def test_non_recursive_shared_callees_accepted(self) -> None:
        src = ("fn leaf(x: u32) -> u32 { return x + 1 }\n"
               "fn left(x: u32) -> u32 { return leaf(x) + leaf(x) }\n"
               "fn right(x: u32) -> u32 { return leaf(x) * 2 }\n"
               "fn top(x: u32) -> u32 { return left(x) + right(x) }\n")
        plan = self.ok(src)
        by = {f["name"]: f for f in plan["functions"]}
        self.assertEqual(by["left"]["calls"], [0, 0])
        self.assertEqual(by["right"]["calls"], [0])
        self.assertEqual(by["top"]["calls"], [1, 2])
        self.assertEqual(by["leaf"]["calls"], [])
        # a shared callee used twice is listed once
        self.assertEqual(calls(by["left"]["instructions"]), [0, 0])

    # ------------------------------------------------------------------ comments / UTF-8
    def test_comments_skipped_and_utf8_byte_ranges(self) -> None:
        src = ("// 先頭コメント with // nested slashes\n"
               "fn f(x: u32) -> u32 { // 本体\n"
               "  return x + 1 // 末尾\n"
               "}\n")
        plan = self.ok(src)
        raw = src.encode("utf-8")
        f = plan["functions"][0]
        self.assertEqual(raw[f["name_range"][0]:f["name_range"][1]], b"f")
        self.assertEqual(raw[f["param_ranges"][0][0]:f["param_ranges"][0][1]], b"x")
        self.assertEqual(calls(f["instructions"]), [])
        self.assertEqual(f["instructions"][-2]["op"], 0x00)
        # byte offset of 'return' after multibyte comment text
        self.assertEqual(f["instructions"][0]["op"], 0x20)
        self.assertGreater(f["param_ranges"][0][0], len("// 先頭コメント with // nested slashes\n".encode("utf-8")))
        self.assert_stage2_agrees(src, plan)

    # ------------------------------------------------------------------ parameter and local limits
    def test_zero_and_thirty_two_parameters_and_parameter_diagnostics(self) -> None:
        params = ", ".join(f"p{k}: u32" for k in range(32))
        src = f"fn f({params}) -> u32 {{ return p0 + p31 }}\n"
        plan = self.ok(src)
        f = plan["functions"][0]
        self.assertEqual(f["param_count"], 32)
        self.assertEqual(f["param_names"], [f"p{k}" for k in range(32)])
        self.assertEqual(f["local_count"], 32)
        self.assertEqual(imms(f["instructions"]), [0, 31, 0, 0, 0, 0])  # get p0, get p31, add, ret, unreachable, end
        # 33 parameters is rejected explicitly
        params33 = ", ".join(f"p{k}: u32" for k in range(33))
        self.rejected(f"fn f({params33}) -> u32 {{ return p0 }}\n")
        # duplicate parameter name
        self.rejected("fn f(a: u32, a: u32) -> u32 { return a }\n", "E0005")

    def test_many_locals_including_boundary_slots(self) -> None:
        for n in (7, 8, 9, 64):
            with self.subTest(n=n):
                lets = " ".join(f"let v{k}: u32 = {k}" for k in range(n))
                src = f"fn f(x: u32) -> u32 {{ {lets} return v{n - 1} + x }}\n"
                plan = self.ok(src)
                f = plan["functions"][0]
                # x is slot 0, the lets are slots 1..n
                self.assertEqual(f["local_count"], n + 1)
                # return v{n-1} + x -> local.get n, local.get 0, i32.add, return, ...
                self.assertEqual(f["instructions"][-6:-2], [
                    {"op": 0x20, "imm": n}, {"op": 0x20, "imm": 0},
                    {"op": 0x6A, "imm": 0}, {"op": 0x0F, "imm": 0}])
                self.assert_stage2_agrees(src, plan)
        # a function with a for loop: hidden bound temp is numbered after user locals
        src = "fn f(n: u32) -> u32 { let s: u32 = 0 for i in 0..n { s = s + i } return s }\n"
        f = self.ok(src)["functions"][0]
        self.assertEqual(f["local_count"], 4)  # n=0, s=1, i=2, hidden temp=3
        self.assertIn({"op": 0x21, "imm": 3}, f["instructions"])
        self.assertIn({"op": 0x21, "imm": 2}, f["instructions"])
        # an `if` does not add a hidden temp
        src2 = "fn f(n: u32) -> u32 { if n == 1 { return 1 } else { return 2 } }\n"
        f2 = self.ok(src2)["functions"][0]
        self.assertEqual(f2["local_count"], 1)

    # ------------------------------------------------------------------ function-count boundaries
    def test_function_count_boundaries_63_64_65_127_128_129(self) -> None:
        for n in (63, 64, 65, 127, 128, 129):
            with self.subTest(functions=n):
                src = "".join(f"fn f{i}() -> u32 {{ return {i} }}\n" for i in range(n))
                plan = self.ok(src)
                fns = plan["functions"]
                self.assertEqual(len(fns), n)
                self.assertEqual(fns[0]["name"], "f0")
                self.assertEqual(fns[-1]["name"], f"f{n - 1}")
                for i in (0, n // 2, n - 1):
                    self.assertEqual(fns[i]["name"], f"f{i}")
                    self.assertEqual(fns[i]["instructions"][0], {"op": 0x41, "imm": i})
                    self.assertEqual(fns[i]["calls"], [])
                # a call across the boundary uses the declaration-order ID
                if n >= 65:
                    self.assertEqual(fns[64]["name"], "f64")

    def test_forward_call_across_64_functions_uses_declaration_order_id(self) -> None:
        n = 65
        defs = [f"fn f{i}() -> u32 {{ return {i} }}\n" for i in range(n)]
        # f0 (declared first) calls f64 (declared last); f64 calls back? no: f64 returns 64
        src = "fn head() -> u32 { return f64() }\n" + "".join(defs)
        plan = self.ok(src)
        self.assertEqual(len(plan["functions"]), n + 1)
        head = plan["functions"][0]
        self.assertEqual(head["calls"], [65])
        self.assertEqual(calls(head["instructions"]), [65])
        self.assertEqual(plan["functions"][65]["name"], "f64")

    def test_over_limit_function_count_is_explicit_diagnostic(self) -> None:
        n = MAX_FUNCTIONS + 1
        src = "".join(f"fn f{i}() -> u32 {{ return {i} }}\n" for i in range(n))
        plan = program_ir(src, self.rules)
        self.assertEqual(plan["status"], "rejected")
        self.assertEqual(plan["functions"], [])
        self.assertTrue(any(d["code"] == "E0005" for d in plan["diagnostics"]), plan["diagnostics"][:3])
        self.assertEqual(plan["function_count_limit"], MAX_FUNCTIONS)

    # ------------------------------------------------------------------ other diagnostics
    def test_syntax_type_and_unsupported_diagnostics(self) -> None:
        # type diagnostics are coarse in the GPU frontend (E0001/E0002)
        self.rejected("fn f() -> u32 { return true }\n")
        self.rejected("fn f() -> u32 { return 1 + true }\n")
        self.rejected("fn f() -> u32 { return 4294967296 }\n", "E0004")
        self.rejected("fn f() -> u32 { return x }\n", "E0003")
        self.rejected("fn f(x: u32) -> u32 { x = 1 return x }\n", "E0006")
        self.rejected("fn f() -> u32 { let x: u32 = 1 let x: u32 = 2 return x }\n", "E0005")
        self.rejected("fn f() -> u32 { }\n", "E0006")
        self.rejected("fn f() -> u32 { return }\n")
        self.rejected("fn f() -> u32 { return 1 } fn f() -> u32 { return 2 }\n", "E0005")
        # unsupported constructs are rejected, never accepted silently
        for src in ("fn f() -> u32 { while 1 == 1 { return 1 } return 0 }\n",
                    "fn f(x: [u32]) -> u32 { return x }\n",
                    "fn f() -> u32 { return 1 / 2 }\n"):
            plan = program_ir(src, self.rules)
            self.assertEqual(plan["status"], "rejected", (src, plan["status"]))
            self.assertEqual(plan["functions"], [])

    def test_empty_and_comment_only_sources(self) -> None:
        for src in ("", "   \n\t ", "// only a comment\n"):
            plan = program_ir(src, self.rules)
            self.assertEqual(plan["status"], "empty", src)
            self.assertEqual(plan["functions"], [])

    def test_engine_variant_and_profile_hook(self) -> None:
        src = "fn f() -> u32 { return 1 }\n"
        plan = program_ir_engine(self.engine, src, profile=True)
        self.assertEqual(plan["status"], "ok")
        self.assertIn("timings_ms", plan)
        self.assertIn("total", plan["timings_ms"])

    def test_binary_operators_and_rules_driven_precedence(self) -> None:
        src = "fn f(a: u32, b: u32, c: u32) -> u32 { return ((a << c) >> 1) & b }\n"
        plan = self.ok(src)
        ins = plan["functions"][0]["instructions"]
        self.assertEqual([i["op"] for i in ins][:6], [0x20, 0x20, 0x74, 0x41, 0x76, 0x20])
        self.assertIn(0x71, ops(ins))
        self.assert_stage2_agrees(src, plan)
        # precedence is taken from the rules table: flip '+' and '*'
        from gpu.compiler.tests.common import RULES, RULES_REVERSED

        src = "fn f() -> u32 { return 1 + 2 * 3 }\n"
        normal = program_ir(src, RULES)
        flipped = program_ir(src, RULES_REVERSED)
        self.assertEqual(normal["status"], "ok")
        self.assertEqual(flipped["status"], "ok")
        # v1: 1 + (2 * 3) -> const 1, const 2, const 3, mul, add
        self.assertEqual([i["op"] for i in normal["functions"][0]["instructions"][:5]],
                         [0x41, 0x41, 0x41, 0x6C, 0x6A])
        # reversed: (1 + 2) * 3 -> const 1, const 2, add, const 3, mul
        self.assertEqual([i["op"] for i in flipped["functions"][0]["instructions"][:5]],
                         [0x41, 0x41, 0x6A, 0x41, 0x6C])
        # v1.fool with the real rules still compiles
        self.assertEqual(program_ir(V1, self.rules)["status"], "ok")

    def test_fixed_per_function_instruction_regions(self) -> None:
        # Each function owns a fixed 4096-pair region (res[4] = f*4096), so
        # mixed-length functions never overlap and short functions are not
        # re-run or overwritten by longer ones.
        terms = " + ".join(["1"] * 100)
        src = (f"fn big() -> u32 {{ return {terms} }}\n"
               "fn tiny() -> u32 { return 7 }\n"
               "fn mid(x: u32) -> u32 { return big() + tiny() + x }\n")
        plan = self.ok(src)
        fns = plan["functions"]
        self.assertGreater(fns[0]["instruction_count"], 150)
        self.assertEqual(fns[1]["instruction_count"], 4)
        self.assertGreaterEqual(fns[2]["instruction_count"], 8)
        for i, f in enumerate(fns):
            self.assertEqual(f["instruction_count"], len(f["instructions"]))
            self.assertEqual(f["instructions"][-2:], [{"op": 0x00, "imm": 0}, {"op": 0x0B, "imm": 0}])
        self.assert_stage2_agrees(src, plan)


    # ------------------------------------------------------------------ Draft 13: scopes / binding stack
    def test_draft13_six_counterexamples(self) -> None:
        # (source, expected status, expected code/byte, expected value of f(0/1/4))
        cases = [
            ("fn f(x:u32)->u32 { if x == 1 { let y:u32 = 42 } return y }", "rejected", ("E0003", 55), None),
            ("fn f(x:u32)->u32 { let y:u32 = 10 if x == 1 { let y:u32 = 20 } return y }", "ok", None, (10, 10, 10)),
            ("fn f(x:u32)->u32 { for i in 0..x { } return i }", "rejected", ("E0003", 44), None),
            ("fn f(x:u32)->u32 { for i in 0..x { } for i in 0..x { } return x }", "ok", None, (0, 1, 4)),
            ("fn f(x:u32)->u32 { if x == 0 { let t:u32 = 1 } else { let t:u32 = 2 } return x }", "ok", None, (0, 1, 4)),
            ("fn f(x:u32)->u32 { let n:u32 = 0 for i in 0..x { let t:u32 = i n = n + t } return n }", "ok", None, (0, 0, 6)),
        ]
        import importlib as _il
        pw = _il.import_module("gpu.compiler.program_wasm")
        from seed.wasm import run_calls
        for src, status, err, values in cases:
            with self.subTest(src=src):
                plan = program_ir(src, self.rules)
                self.assertEqual(plan["status"], status, (src, plan.get("diagnostics")))
                ref = stage2(src)
                if ref is not None and ref["status"] == 2:
                    self.assertEqual(status, "rejected", src)
                if status == "rejected":
                    self.assertEqual(plan["functions"], [])
                    code, pos = err
                    d = [d for d in plan["diagnostics"] if d["code"] == code]
                    self.assertTrue(d, plan["diagnostics"])
                    self.assertEqual(d[0]["start"], pos, plan["diagnostics"])
                else:
                    self.assertEqual(plan["diagnostics"], [])
                    enc = pw.encode_program_gpu(plan, engine=self.engine)
                    self.assertEqual(enc["status"], "ok", enc.get("unsupported_instructions"))
                    got = run_calls(enc["module"], [{"export": "f", "args": [x]} for x in (0, 1, 4)])
                    self.assertEqual(tuple(got), values)

    def test_draft13_scope_lifetimes_and_duplicates(self) -> None:
        # inner let is dead after the arm; shadowing in the same scope is E0005;
        # consecutive loops and an outer variable in the loop bounds work.
        src = ("fn f(x:u32)->u32 { let n:u32 = 0 }" if False else
               "fn f(x:u32)->u32 { let y:u32 = 5 for i in 0..y { let t:u32 = i } "
               "for i in 0..y { let t:u32 = i } return y }")
        plan = self.ok(src)
        f = plan["functions"][0]
        # all emitted local indices stay below local_count
        for ins in f["instructions"]:
            if ins["op"] in (0x20, 0x21, 0x22):
                self.assertLess(ins["imm"], f["local_count"], ins)
        self.assertGreaterEqual(f["local_count"], 1 + 1 + 1 + 1)  # x, y, i, hidden temp
        # duplicate let in the same scope is E0005 at the second name
        dup = "fn f() -> u32 { let x: u32 = 1 let x: u32 = 2 return x }\n"
        p = self.rejected(dup, "E0005")
        d = [d for d in p["diagnostics"] if d["code"] == "E0005"][0]
        self.assertEqual(dup.encode()[d["start"]:d["end"]], b"x")
        # an inner for may shadow an outer loop variable (CPU Stage2 accepts it)
        self.ok("fn f(x:u32)->u32 { for i in 0..x { for i in 0..x { } } return 0 }\n")
        # a loop variable is not visible in the loop bounds (bounds evaluate in the enclosing env)
        p = program_ir("fn f(x:u32)->u32 { let i:u32 = 3 for i in 0..i { } return i }\n", self.rules)
        self.assertEqual(p["status"], "ok", p.get("diagnostics"))

    # ------------------------------------------------------------------ Draft 13: bool types / ABI
    def test_draft13_bool_params_returns_calls(self) -> None:
        src = ("fn g(c:u32)->bool{ return c<48 }\n"
               "fn h(b:bool, a:u32)->bool { return b == (a == 1) }\n"
               "fn f(x:u32)->u32 { if g(x) { return 1 } return 2 }\n")
        plan = self.ok(src)
        g, h, f = plan["functions"]
        self.assertEqual((g["return_type"], h["return_type"], f["return_type"]), ("bool", "bool", "u32"))
        self.assertEqual((g["param_count"], g["logical_param_count"], g["param_types"]), (1, 1, ["u32"]))
        self.assertEqual((h["param_count"], h["logical_param_count"], h["param_types"]), (2, 2, ["bool", "u32"]))
        self.assertEqual(f["calls"], [0])
        self.assertEqual(h["calls"], [])
        import importlib as _il
        pw = _il.import_module("gpu.compiler.program_wasm")
        from seed.wasm import run_calls
        enc = pw.encode_program_gpu(plan, engine=self.engine)
        self.assertEqual(enc["status"], "ok", enc.get("unsupported_instructions"))
        mod = enc["module"]
        self.assertEqual(run_calls(mod, [{"export": "g", "args": [47]}, {"export": "g", "args": [48]}]), [1, 0])
        self.assertEqual(run_calls(mod, [{"export": "f", "args": [0]}, {"export": "f", "args": [100]}]), [1, 2])
        self.assertEqual(run_calls(mod, [{"export": "h", "args": [1, 1]}, {"export": "h", "args": [0, 1]}]), [1, 0])
        # type mismatches: bool used as u32 and vice versa
        self.rejected("fn f(b:bool)->u32 { return b + 1 }\n", "E0002")
        self.rejected("fn f(x:u32)->bool { return x }\n", "E0002")
        self.rejected("fn g(c:u32)->bool{return c<48} fn f(x:u32)->u32{ return g(x) }\n", "E0002")
        self.rejected("fn f(x:u32)->bool{ if x { return true } return false }\n", "E0002")

    # ------------------------------------------------------------------ Draft 13: [u32] arrays, len, index
    def test_draft13_array_params_len_and_index(self) -> None:
        src = ("fn at(s:[u32], i:u32)->u32 { return s[i] }\n"
               "fn n(s:[u32])->u32 { return len(s) }\n"
               "fn pick(s:[u32], i:u32, f:bool)->u32 { if f { return s[i] } return len(s) }\n")
        plan = self.ok(src)
        at, n, pick = plan["functions"]
        self.assertEqual((at["param_count"], at["logical_param_count"], at["param_types"]),
                         (3, 2, ["[u32]", "u32"]))
        self.assertEqual((n["param_count"], n["logical_param_count"], n["param_types"]), (2, 1, ["[u32]"]))
        self.assertEqual((pick["param_count"], pick["logical_param_count"], pick["param_types"]),
                         (4, 3, ["[u32]", "u32", "bool"]))
        self.assertEqual(at["param_names"], ["s", "i"])
        self.assertEqual(pick["param_names"], ["s", "i", "f"])
        for fn in (at, n, pick):
            for ins in fn["instructions"]:
                if ins["op"] in (0x20, 0x21, 0x22):
                    self.assertLess(ins["imm"], fn["local_count"], ins)
        # at emits: bounds check (local.get i, local.get len, i32.ge_u, if, unreachable, end) then load
        ins = at["instructions"]
        ops_ = ops(ins)
        self.assertIn(0x4F, ops_)  # unsigned >=
        self.assertIn(0x04, ops_)
        self.assertIn(0x28, ops_)  # i32.load
        k = ops_.index(0x28)
        self.assertEqual((ins[k]["op"], ins[k]["imm"]), (0x28, 0))
        import importlib as _il
        pw = _il.import_module("gpu.compiler.program_wasm")
        from seed.wasm import run_calls
        enc = pw.encode_program_gpu(plan, engine=self.engine)
        self.assertEqual(enc["status"], "ok", enc.get("unsupported_instructions"))
        mod = enc["module"]
        data = [10, 20, 30, 40, 50]
        mem = {"offset": 256, "u32": data}
        self.assertEqual(run_calls(mod, [{"export": "at", "args": [256, 5, 0]}, {"export": "at", "args": [256, 5, 4]}], memory=mem), [10, 50])
        self.assertEqual(run_calls(mod, [{"export": "n", "args": [256, 5]}], memory=mem), [5])
        self.assertEqual(run_calls(mod, [{"export": "pick", "args": [256, 5, 1, 1]}], memory=mem), [20])
        self.assertEqual(run_calls(mod, [{"export": "pick", "args": [256, 5, 0, 0]}], memory=mem), [5])
        # out-of-bounds index traps (unreachable) in Node
        from seed.wasm import WasmTrap
        for bad in (5, 0xFFFFFFFF):
            with self.assertRaises(WasmTrap):
                run_calls(mod, [{"export": "at", "args": [256, 5, bad]}], memory=mem)
        # empty array: any index traps
        with self.assertRaises(WasmTrap):
            run_calls(mod, [{"export": "at", "args": [256, 0, 0]}], memory=mem)

    def test_draft13_mixed_calls_and_forward_refs(self) -> None:
        src = ("fn use(a:u32, s:[u32], b:bool, i:u32)->u32 { if b { return s[i] + a } return a }\n"
               "fn top(s:[u32], i:u32)->u32 { return use(7, s, i < len(s), i) }\n")
        plan = self.ok(src)
        use, top = plan["functions"]
        self.assertEqual((use["param_count"], use["logical_param_count"]), (5, 4))
        self.assertEqual(top["calls"], [0])
        import importlib as _il
        pw = _il.import_module("gpu.compiler.program_wasm") if False else _il.import_module("gpu.compiler.program_wasm")
        from seed.wasm import run_calls
        enc = pw.encode_program_gpu(plan, engine=self.engine)
        self.assertEqual(enc["status"], "ok", enc.get("unsupported_instructions"))
        mod = enc["module"]
        mem = {"offset": 512, "u32": [1, 2, 3]}
        self.assertEqual(run_calls(mod, [{"export": "top", "args": [512, 3, 0]}, {"export": "top", "args": [512, 3, 2]}], memory=mem), [8, 10])
        # array passed as scalar arg is rejected
        self.rejected("fn g(s:[u32])->u32 { return len(s) }\nfn f(s:[u32])->u32 { return g(1) }\n", "E0002")
        # u32 passed where [u32] is expected
        self.rejected("fn g(s:[u32])->u32 { return len(s) }\nfn f(x:u32)->u32 { return g(x) }\n", "E0002")

    def test_draft13_v1_lexer_concatenation(self) -> None:
        lex = (ROOT / "bootstrap" / "lexer.fool").read_text(encoding="utf-8")
        src = V1 + "\n" + lex
        plan = self.ok(src)
        names = [f["name"] for f in plan["functions"]]
        self.assertEqual(len(names), 16)
        self.assertEqual(names[:8], ["op_rows", "op_at", "meaning_of", "type_rows", "type_at", "type_of", "mul32", "eval_ref"])
        self.assertEqual(names[8:], ["digit", "letter", "word", "resume_at", "token_end", "op_index", "token_kind", "decimal"])
        by = {f["name"]: f for f in plan["functions"]}
        self.assertEqual(by["resume_at"]["param_count"], 3)
        self.assertEqual(by["resume_at"]["logical_param_count"], 2)
        self.assertEqual(by["resume_at"]["param_types"], ["[u32]", "u32"])
        self.assertEqual(by["resume_at"]["param_names"], ["s", "i"])
        self.assertEqual(by["decimal"]["param_types"], ["[u32]", "u32", "u32", "bool"])
        self.assertEqual(by["decimal"]["return_type"], "u32")
        self.assertEqual(by["digit"]["return_type"], "bool")
        self.assertEqual(by["op_index"]["calls"], [0, 1])
        # reserved words used as parameter names are rejected
        self.rejected("fn f(len:u32)->u32 { return len }\n", "E0001")


if __name__ == "__main__":
    unittest.main(verbosity=2)
