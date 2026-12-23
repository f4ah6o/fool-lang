"""Tests for the GPU Wasm plan: deterministic postorder, lengths, bytes, modules.

The GPU computes the postorder placement, opcode/imm/length per postorder
slot, the exclusive byte offsets, function body sizes / global byte bases and
the actual instruction bytes (opcode + SLEB/ULEB continuation bytes).  The
GPU also writes the module frame (sections, export names, locals ``0x00``,
``end``); the host only reads the GPU buffers back.  ``dispatches`` keeps its
historical lowering-only meaning; ``total_dispatches`` adds the framing
dispatches.

Expected values come from an independent CPU reference built from
``targets.wasm`` (``uleb``, ``sleb``, ``emit_wasm``) and the CPU contract
frontend's IR; no expected value is derived from the GPU implementation.
Large flat expressions are checked against closed-form lengths and byte
layouts that follow from the reference LEB rules.
"""

import unittest

from gpu.compiler import analyze, analyze_detailed, get_engine
from gpu.compiler.engine import wasm_plan
from .common import RULES, RULES_SWAPPED, fn, lit, arg

from targets.wasm import OP_ADD, OP_MUL, OP_END, emit_wasm, sleb, uleb

try:
    from frontend import analyze as cpu_analyze
except Exception:  # pragma: no cover - frontend may be unavailable
    cpu_analyze = None

I32_CONST = 0x41
LOCAL_GET = 0x20
STATE_LOWERED = 1


def _uleb_at(data: bytes, pos: int):
    result = 0
    shift = 0
    while True:
        b = data[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7


def _code_body(module: bytes) -> bytes:
    """Extract the single function body from a targets.wasm module."""
    assert module[:8] == b"\x00asm\x01\x00\x00\x00"
    pos = 8
    body = None
    while pos < len(module):
        sid = module[pos]
        pos += 1
        size, pos = _uleb_at(module, pos)
        payload = module[pos:pos + size]
        pos += size
        if sid == 10:
            p = 0
            count, p = _uleb_at(payload, p)
            assert count == 1
            bsize, p = _uleb_at(payload, p)
            body = payload[p:p + bsize]
            assert len(body) == bsize and p + bsize == len(payload)
    assert body is not None
    return body


def _reference_plan_from_ir(fn_ir: dict):
    """Independent postorder plan derived from targets.wasm LEB encoders.

    The GPU IR is prefix order (root, left, right).  The reference first
    numbers the prefix slots, then emits a left-to-right postorder stream:
    operands before their operator.  Each instruction also carries its
    expected opcode byte + immediate bytes.  Sharing in the nested list is
    expanded per occurrence, matching targets.wasm._emit_expr.
    """
    prefix_index: dict[int, int] = {}
    preorder = []
    stack = [fn_ir["body"]]
    while stack:
        e = stack.pop()
        prefix_index[id(e)] = len(preorder)
        preorder.append(e)
        if not (isinstance(e, list) and e and isinstance(e[0], str)):
            stack.append(e[3])
            stack.append(e[2])
    # Explicit postorder with an expanded marker: operands before operator.
    out = []
    offset = 0
    stack = [(fn_ir["body"], False)]
    while stack:
        e, expanded = stack.pop()
        if isinstance(e, list) and e and isinstance(e[0], str):
            if e[0] == "lit":
                value = e[2]
                enc = sleb(value if value < 2 ** 31 else value - 2 ** 32)
                opcode, imm, length, data = I32_CONST, value, 1 + len(enc), bytes([I32_CONST]) + enc
            else:
                index = e[2]
                enc = uleb(index)
                opcode, imm, length, data = LOCAL_GET, index, 1 + len(enc), bytes([LOCAL_GET]) + enc
        else:
            sem = e[0]
            assert sem in (1, 2), sem
            if not expanded:
                stack.append((e, True))
                stack.append((e[3], False))
                stack.append((e[2], False))
                continue
            opcode = OP_ADD if sem == 1 else OP_MUL
            imm, length, data = 0, 1, bytes([opcode])
        out.append(
            {
                "opcode": opcode,
                "imm": imm,
                "length": length,
                "offset": offset,
                "state": STATE_LOWERED,
                "prefix_slot": prefix_index[id(e)],
                "bytes": data,
            }
        )
        offset += length
    return out, offset


class WasmPlanAssertions(unittest.TestCase):
    def assertPlanMatchesReference(self, src: str, rules=RULES):
        if cpu_analyze is None:
            self.skipTest("frontend not ready")
        cpu = cpu_analyze(src, rules)
        errors = [d for d in cpu["diagnostics"] if d["severity"] == "error"]
        self.assertEqual(errors, [], src[:80])
        plan = wasm_plan(src, rules)
        self.assertEqual(plan["status"], "ok", src[:80])
        self.assertIs(plan["bytes_emitted"], True)
        self.assertIs(plan["module_framed"], True)
        self.assertEqual(plan["lowering_order"], "postorder")
        self.assertEqual(plan["order"], "left-right-root")
        self.assertEqual(len(plan["functions"]), len(cpu["ir"]), src[:80])
        total = 0
        byte_base = 0
        expr_bytes = bytearray()
        for got_fn, ref_fn in zip(plan["functions"], cpu["ir"]):
            self.assertEqual(got_fn["name"], ref_fn["name"])
            self.assertEqual(got_fn["param"], ref_fn["param"])
            expected, body_size = _reference_plan_from_ir(ref_fn)
            got = [
                {k: ins[k] for k in ("opcode", "imm", "length", "offset", "state", "prefix_slot", "bytes")}
                for ins in got_fn["instructions"]
            ]
            self.assertEqual(got, expected, src[:80])
            self.assertEqual(got_fn["body_size"], body_size, src[:80])
            self.assertEqual(got_fn["byte_base"], byte_base, src[:80])
            self.assertEqual(got_fn["postorder_slots"], [ins["prefix_slot"] for ins in expected], src[:80])
            # The per-instruction GPU bytes concatenate to the function's
            # expression bytes, and offsets are contiguous in postorder.
            running = 0
            joined = bytearray()
            for ins in got_fn["instructions"]:
                self.assertEqual(ins["offset"], running)
                self.assertEqual(len(ins["bytes"]), ins["length"])
                joined += ins["bytes"]
                running += ins["length"]
            self.assertEqual(bytes(joined), b"".join(e["bytes"] for e in expected))
            self.assertEqual(running, body_size)
            expr_bytes += joined
            byte_base += body_size
            total += body_size
        self.assertEqual(plan["total_bytes"], total, src[:80])
        self.assertEqual(plan["unsupported"], [])
        self.assertEqual(len(plan["module"]), plan["module_size"])
        self.assertIsInstance(plan["module"], bytes)
        # Independent check through the real CPU Wasm module emitter for one
        # function; multi-function module framing is checked in test_wasm_bytes.
        if len(cpu["ir"]) == 1:
            body = _code_body(emit_wasm(cpu["ir"][0]))
            self.assertEqual(body[0], 0)  # locals declaration uleb(0)
            self.assertEqual(body[-1], OP_END)
            self.assertEqual(body[1:-1], bytes(expr_bytes), src[:80])
            self.assertEqual(plan["module"], emit_wasm(cpu["ir"][0]), src[:80])
        return plan

    def assertFlatPlusPlan(self, plan, n: int):
        """Closed-form postorder bytes of the left-deep sum of n ones.

        Postorder of ``((1+1)+1)+...``: literal 1, literal 1, add, then for
        every further term a literal 1 followed by an add.  Each literal is
        ``41 01`` (2 bytes), each add is ``6a`` (1 byte); total 3n - 1.
        """
        fn0 = plan["functions"][0]
        ins = fn0["instructions"]
        self.assertEqual(len(ins), 2 * n - 1)
        expected = []

        def add_lit(offset):
            expected.append({"opcode": I32_CONST, "imm": 1, "length": 2, "offset": offset,
                             "state": STATE_LOWERED, "bytes": b"\x41\x01"})

        def add_op(offset):
            expected.append({"opcode": OP_ADD, "imm": 0, "length": 1, "offset": offset,
                             "state": STATE_LOWERED, "bytes": b"\x6a"})

        if n == 1:
            add_lit(0)
        else:
            add_lit(0)
            add_lit(2)
            add_op(4)
            pos = 5
            for _ in range(n - 2):
                add_lit(pos)
                pos += 2
                add_op(pos)
                pos += 1
        got = [{k: i[k] for k in ("opcode", "imm", "length", "offset", "state", "bytes")} for i in ins]
        self.assertEqual(got, expected)
        self.assertEqual(fn0["body_size"], 3 * n - 1)
        self.assertEqual(plan["total_bytes"], 3 * n - 1)
        self.assertEqual(plan["functions"][0]["byte_base"], 0)
        self.assertEqual(fn0["postorder_slots"][-1], 0)  # root prefix slot is last
        # The framed module ends with the GPU expression bytes + end opcode.
        expr = b"".join(i["bytes"] for i in ins)
        self.assertEqual(len(expr), 3 * n - 1)
        self.assertTrue(plan["module"].endswith(b"\x00" + expr + b"\x0b"))


class TestWasmLiteralLengths(WasmPlanAssertions):
    def test_W01_sleb_length_boundaries_against_targets_wasm(self):
        # Values named by the task plus neighbouring boundaries of each width.
        values = [
            0, 1, 63, 64, 127, 128, 255, 256, 16383, 16384,
            2 ** 21 - 1, 2 ** 21, 2 ** 28 - 1, 2 ** 28,
            2 ** 31 - 1, 2 ** 31, 2 ** 32 - 2, 4294967295,
        ]
        for v in values:
            with self.subTest(value=v):
                src = fn(str(v))
                plan = wasm_plan(src, RULES)
                self.assertEqual(plan["status"], "ok")
                self.assertEqual(len(plan["functions"]), 1)
                ins = plan["functions"][0]["instructions"]
                signed = v if v < 2 ** 31 else v - 2 ** 32
                encoded = sleb(signed)
                self.assertEqual(
                    ins,
                    [
                        {
                            "opcode": I32_CONST,
                            "imm": v,
                            "length": 1 + len(encoded),
                            "offset": 0,
                            "state": STATE_LOWERED,
                            "prefix_slot": 0,
                            "bytes": bytes([I32_CONST]) + encoded,
                        }
                    ],
                )
                self.assertEqual(plan["functions"][0]["body_size"], 1 + len(encoded))
                self.assertEqual(plan["total_bytes"], 1 + len(encoded))
                # The real reference module's expression bytes are opcode + SLEB.
                ref = [{"name": "f", "param": "x", "body": lit(v)}]
                body = _code_body(emit_wasm(ref[0]))
                self.assertEqual(bytes(body[1:-1]), bytes([I32_CONST]) + encoded)
                self.assertEqual(plan["module"], emit_wasm(ref[0]))

    def test_W02_parameter_reference_local_get_uleb(self):
        plan = wasm_plan(fn("x"), RULES)
        self.assertEqual(plan["status"], "ok")
        self.assertEqual(
            plan["functions"][0]["instructions"],
            [
                {
                    "opcode": LOCAL_GET,
                    "imm": 0,
                    "length": 1 + len(uleb(0)),
                    "offset": 0,
                    "state": STATE_LOWERED,
                    "prefix_slot": 0,
                    "bytes": bytes([LOCAL_GET]) + uleb(0),
                }
            ],
        )
        self.assertEqual(plan["total_bytes"], 2)
        # The contract subset has one parameter, so index 0 is the only ULEB
        # index reachable from source; targets.wasm agrees on its encoding.
        body = _code_body(emit_wasm({"name": "f", "param": "x", "body": arg(0)}))
        self.assertEqual(bytes(body[1:-1]), bytes([LOCAL_GET]) + uleb(0))
        self.assertEqual(plan["module"], emit_wasm({"name": "f", "param": "x", "body": arg(0)}))


class TestWasmExpressions(WasmPlanAssertions):
    def test_W03_contract_and_mixed_expressions_match_reference(self):
        for body in (
            "1+x*2",
            "(1+x)*2",
            "x",
            "x*1",
            "4294967295+x*0",
            "1+2+3+4+5",
            "x+x+x",
            "(x+1)*(x+2)",
            "4294967295*4294967295+2147483648",
            "((((1))))+x",
        ):
            with self.subTest(body=body):
                self.assertPlanMatchesReference(fn(body))

    def test_W04_rules_drive_semantic_to_opcode_lowering(self):
        # RULES_SWAPPED assigns '*' -> semantic 1 (add) and '+' -> semantic 2
        # (mul).  The GPU must follow semantic IDs, not the source symbols.
        # Instruction streams are in postorder: operands first, operator last.
        add_semantic = wasm_plan(fn("x*2"), RULES_SWAPPED)
        self.assertEqual(
            [i["opcode"] for i in add_semantic["functions"][0]["instructions"]],
            [LOCAL_GET, I32_CONST, OP_ADD],
        )
        mul_semantic = wasm_plan(fn("x+2"), RULES_SWAPPED)
        self.assertEqual(
            [i["opcode"] for i in mul_semantic["functions"][0]["instructions"]],
            [LOCAL_GET, I32_CONST, OP_MUL],
        )
        # Independent reference: hand-built contract IR with the same semantics.
        ref = {"name": "f", "param": "x", "body": [1, 1, arg(0), lit(2)]}
        self.assertEqual(_code_body(emit_wasm(ref))[1:-1], bytes([LOCAL_GET, 0, I32_CONST, 2, OP_ADD]))
        self.assertEqual(add_semantic["total_bytes"], 5)
        self.assertEqual(add_semantic["module"], emit_wasm(ref))
        ref_mul = {"name": "f", "param": "x", "body": [2, 1, arg(0), lit(2)]}
        self.assertEqual(mul_semantic["module"], emit_wasm(ref_mul))

    def test_W05_multi_function_offsets_restart_per_function(self):
        src = " ".join(
            [
                fn("1+x*2", "a"),
                fn("4294967295", "b"),
                fn("(x+1)*(x+2)", "c"),
                fn("0", "d"),
                fn("x", "e"),
            ]
        )
        plan = self.assertPlanMatchesReference(src)
        self.assertEqual([f["name"] for f in plan["functions"]], ["a", "b", "c", "d", "e"])
        for f in plan["functions"]:
            self.assertEqual(f["instructions"][0]["offset"], 0, f["name"])
            self.assertEqual(f["body_size"], sum(i["length"] for i in f["instructions"]))
            # Offsets are exactly the exclusive prefix sums inside the function.
            running = 0
            for ins in f["instructions"]:
                self.assertEqual(ins["offset"], running, f["name"])
                running += ins["length"]
        self.assertEqual(plan["total_bytes"], sum(f["body_size"] for f in plan["functions"]))
        self.assertEqual([f["byte_base"] for f in plan["functions"]], [0, 8, 10, 21, 23])

    def test_W06_reverse_invocation_mapping_is_order_independent(self):
        src = " ".join(
            [
                fn("1+x*2", "a"),
                fn("4294967295+x", "b"),
                fn("(x+1)*(x+2)+0", "c"),
                fn("x", "d"),
            ]
        )
        fwd = wasm_plan(src, RULES)
        rev = wasm_plan(src, RULES, reverse_functions=True)
        self.assertEqual(fwd["status"], "ok")
        self.assertEqual(rev["status"], "ok")
        for key in (
            "functions", "total_bytes", "unsupported", "lowering_order", "order",
            "bytes_emitted", "module_framed", "module", "module_size", "module_sha256",
            "gpu_computed", "cpu_computed",
        ):
            self.assertEqual(rev[key], fwd[key], key)
        self.assertIs(fwd["reverse_functions"], False)
        self.assertIs(rev["reverse_functions"], True)
        engine = get_engine(RULES)
        for key in (
            "wasm_place", "wasm_lower", "wasm_offsets", "wasm_totals", "wasm_bytes",
            "wasm_place_rev", "wasm_lower_rev", "wasm_offsets_rev", "wasm_totals_rev", "wasm_bytes_rev",
        ):
            self.assertIn(key, engine._pipelines)
        self.assertPlanMatchesReference(src)


class TestWasmLargeAndBoundaries(WasmPlanAssertions):
    def test_W07_workgroup_surplus_and_token_count_boundaries(self):
        # Flat n-term sum has T = 2n + 11 tokens.  These n cross 64/128/256/512.
        for n in (1, 2, 26, 27, 58, 59, 90, 91, 122, 123, 186, 187, 250, 251):
            with self.subTest(terms=n):
                plan = wasm_plan(fn("+".join(["1"] * n)), RULES)
                self.assertEqual(plan["status"], "ok")
                self.assertEqual(plan["functions"][0]["region"][1], 2 * n + 11)
                self.assertFlatPlusPlan(plan, n)
                # The stage dispatches place + lower + scan steps + offsets +
                # totals + bytes.  Surplus invocations past T and F write
                # nothing; the byte stream contains exactly total_bytes bytes.
                steps = (n * 2 + 10).bit_length()  # ceil(log2(T)) for T>1
                self.assertEqual(plan["dispatches"], 5 + steps)

    def test_W08_multifunction_token_count_exact_multiple_of_workgroup(self):
        # 13 tokens + (12 + 39 expression tokens) = 64, then 13 + (12 + 103) = 128.
        for n in (20, 52):
            src = fn("0", "a") + " " + fn("+".join(["1"] * n), "b")
            plan = wasm_plan(src, RULES)
            self.assertEqual(plan["status"], "ok")
            total_tokens = plan["functions"][0]["region"][1] + (
                plan["functions"][1]["region"][1] - plan["functions"][1]["region"][0]
            )
            self.assertEqual(total_tokens, 13 + 12 + (2 * n - 1))
            self.assertIn(total_tokens, (64, 128))
            self.assertPlanMatchesReference(src)

    def test_W09_whitespace_padding_does_not_change_plan(self):
        base = fn("1+x*2")
        expected = wasm_plan(base, RULES)
        for target in (31, 63, 64, 65, 127, 128, 129, 255, 256, 257, 511, 512, 513, 1025):
            for where in ("before", "after"):
                pad = target - len(base)
                src = (" " * pad + base) if where == "before" else (base + " " * pad)
                with self.subTest(target=target, where=where):
                    self.assertEqual(len(src), target)
                    got = wasm_plan(src, RULES)
                    self.assertEqual(got["functions"], expected["functions"])
                    self.assertEqual(got["total_bytes"], expected["total_bytes"])
                    self.assertEqual(got["module"], expected["module"])

    def test_W10_flat_16384_terms_matches_closed_form(self):
        n = 16384
        src = fn("+".join(["1"] * n))
        plan = wasm_plan(src, RULES)
        self.assertEqual(plan["status"], "ok")
        self.assertEqual(len(plan["functions"]), 1)
        self.assertFlatPlusPlan(plan, n)
        self.assertEqual(plan["functions"][0]["region"][1], 2 * n + 11)
        self.assertEqual(plan["total_bytes"], 49151)

    def test_W11_balanced_16384_terms_matches_targets_wasm(self):
        n = 16384
        terms = ["1"] * n
        while len(terms) > 1:
            terms = [f"({terms[i]}+{terms[i + 1]})" for i in range(0, len(terms), 2)]
        src = fn(terms[0])
        plan = self.assertPlanMatchesReference(src)
        self.assertEqual(len(plan["functions"][0]["instructions"]), 2 * n - 1)
        self.assertEqual(plan["total_bytes"], 3 * n - 1)

    def test_W12_flat_257_terms_matches_targets_wasm(self):
        # Small enough for targets.wasm's recursive emitter; confirms the
        # closed form used by the 16384-term flat case.
        n = 257
        src = fn("+".join(["1"] * n))
        plan = self.assertPlanMatchesReference(src)
        self.assertFlatPlusPlan(plan, n)


class TestWasmNonLowerableInputs(WasmPlanAssertions):
    def test_W13_empty_documents(self):
        for src in ("", "   ", "\n\t\r\n", " " * 65, " " * 128, "\n" * 129):
            with self.subTest(src=repr(src)):
                plan = wasm_plan(src, RULES)
                self.assertEqual(plan["status"], "empty")
                self.assertEqual(plan["functions"], [])
                self.assertEqual(plan["total_bytes"], 0)
                self.assertEqual(plan["dispatches"], 0)
                self.assertIs(plan["bytes_emitted"], False)
                self.assertIs(plan["module_framed"], False)
                self.assertIsNone(plan["module"])
                self.assertEqual(plan["module_size"], 0)
                self.assertEqual(plan["lowering_order"], "postorder")
                rev = wasm_plan(src, RULES, reverse_functions=True)
                self.assertEqual(rev["status"], "empty")
                self.assertEqual(rev["functions"], [])

    def test_W14_error_documents_are_rejected_without_lowering(self):
        cases = [
            "fn f(x:u32)->u32{return 1+x*}}",
            "fn f(x:u32)->u32{return 1+x*}",
            "fn f(x:u32)->u32{return y}",
            "fn f(x:u32)->u32{return 4294967296}",
            "fn f(x:u32)->u32{return true}",
            "fn f(x:u32)->u32{return 1} fn f(y:u32)->u32{return y+1}",
        ]
        for src in cases:
            with self.subTest(src=src):
                expected = analyze(src, RULES)
                self.assertNotEqual(expected["diagnostics"], [])
                plan = wasm_plan(src, RULES)
                self.assertEqual(plan["status"], "rejected")
                self.assertEqual(plan["functions"], [])
                self.assertEqual(plan["total_bytes"], 0)
                self.assertEqual(plan["dispatches"], 0)
                self.assertEqual(plan["diagnostics"], expected["diagnostics"])
                self.assertIs(plan["bytes_emitted"], False)
                self.assertIs(plan["module_framed"], False)
                self.assertIsNone(plan["module"])
                self.assertIn("reason", plan)
                rev = wasm_plan(src, RULES, reverse_functions=True)
                self.assertEqual(rev["status"], "rejected")
                self.assertEqual(rev["diagnostics"], expected["diagnostics"])

    def test_W15_unsupported_semantic_is_reported_not_silently_lowered(self):
        rules_extra = {
            "ops": [[43, 10, 0, 1], [42, 20, 0, 2], [45, 5, 0, 3]],
            "types": [[1, 1, 1, 1], [2, 1, 1, 1], [3, 1, 1, 1]],
        }
        src = fn("x-1")
        self.assertEqual(analyze(src, rules_extra)["diagnostics"], [])
        plan = wasm_plan(src, rules_extra)
        self.assertEqual(plan["status"], "unsupported")
        self.assertEqual(plan["total_bytes"], 0)
        self.assertIs(plan["bytes_emitted"], False)
        self.assertIs(plan["module_framed"], False)
        self.assertIsNone(plan["module"])
        self.assertEqual(len(plan["unsupported"]), 1)
        self.assertEqual(plan["unsupported"][0]["state"], 2)
        # Prefix IR is root('-', slot 0), x (slot 1), 1 (slot 2); postorder is
        # x, 1, '-' so the unsupported operator is the last instruction.
        self.assertEqual(plan["unsupported"][0], {"function": 0, "rank": 2, "prefix_slot": 0, "state": 2})
        states = [i["state"] for i in plan["functions"][0]["instructions"]]
        self.assertEqual(states, [1, 1, 2])
        self.assertEqual(plan["functions"][0]["postorder_slots"], [1, 2, 0])
        self.assertEqual(plan["functions"][0]["instructions"][-1]["bytes"], b"")

    def test_W16_analyze_detailed_opt_in_keeps_default_shape(self):
        src = fn("1+x*2")
        default = analyze_detailed(src, RULES)
        self.assertNotIn("wasm_plan", default)
        detailed = analyze_detailed(src, RULES, include_wasm_plan=True)
        self.assertIn("wasm_plan", detailed)
        self.assertEqual(detailed["wasm_plan"]["status"], "ok")
        self.assertEqual(detailed["wasm_plan"]["module"], emit_wasm(
            {"name": "f", "param": "x", "body": [1, 1, ["lit", 1, 1], [2, 1, ["arg", 1, 0], ["lit", 1, 2]]]}
        ))
        self.assertEqual(detailed["ir"], default["ir"])
        self.assertEqual(detailed["tokens"], default["tokens"])
        self.assertEqual(detailed["diagnostics"], default["diagnostics"])
        # The contract API still returns exactly three keys.
        self.assertEqual(set(analyze(src, RULES)), {"tokens", "ir", "diagnostics"})


if __name__ == "__main__":
    unittest.main()
