"""Draft 10 tests for GPU-written Wasm module framing.

The GPU already emitted the expression instruction bytes.  These tests cover
the remaining module frame that is now also written by WGSL kernels:

* magic/version, type/memory sections, section ids and their ULEB payload
  lengths and vector counts;
* per-function function-section entries, export names (ULEB length + raw UTF-8
  bytes + kind + ULEB index), the ``memory``/``$memory`` export entry;
* per-function code body length ULEB, locals declaration ``0x00`` and ``end``
  opcode ``0x0B``;
* ULEB length boundaries 127/128 for body lengths, code-section payloads,
  export-section payloads, export-name lengths, function-section payloads and
  export indices;
* non-4-aligned source/name lengths and whitespace padding;
* u32 literal boundaries carried through the framed module;
* compound-error rejection and documented CPU/GPU diagnostic differences.

Expected modules are built independently from ``targets.wasm`` LEB encoders /
the CPU frontend IR (``independent_module`` and
``wasm_wgsl.reference_module_from_ir``), never from the GPU implementation.
Every framed module is validated and executed by Node/V8 where practical.
"""

from __future__ import annotations

import hashlib
import unittest
from unittest import mock

from gpu.compiler import analyze, wasm_wgsl
from gpu.compiler.engine import get_engine, wasm_module, wasm_plan
from .common import RULES, fn
from .test_wasm_bytes import cpu_ir, independent_module, run_module

from targets.ir import eval_ir
from targets.wasm import uleb

try:
    from frontend import analyze as cpu_analyze
except Exception:  # pragma: no cover - frontend may be unavailable
    cpu_analyze = None

MASK = 2**32 - 1
# 2147483647 = 0x7FFFFFFF needs a 5-byte SLEB128 immediate, so its i32.const
# instruction is 6 bytes.  (4294967295 is -1 and needs only one SLEB byte.)
BIG = "2147483647"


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


def _sections(module: bytes) -> dict[int, tuple[int, int, bytes]]:
    """Parse a module into {section id: (payload start, payload len, payload)}."""
    assert module[:8] == b"\x00asm\x01\x00\x00\x00", module[:8]
    out: dict[int, tuple[int, int, bytes]] = {}
    pos = 8
    while pos < len(module):
        sid = module[pos]
        pos += 1
        size, payload_start = _uleb_at(module, pos)
        payload = module[payload_start:payload_start + size]
        assert len(payload) == size
        out[sid] = (payload_start, size, payload)
        pos = payload_start + size
    assert pos == len(module), (pos, len(module))
    return out


class TestGpuModuleFraming(unittest.TestCase):
    def _assert_plan_module(self, src: str, *, execute: bool = True, xs=(0, 1, 7, 2**31, MASK)):
        cpu = cpu_ir(src)
        plan = wasm_plan(src, RULES)
        self.assertEqual(plan["status"], "ok")
        self.assertIs(plan["bytes_emitted"], True)
        self.assertIs(plan["module_framed"], True)
        expected = independent_module(cpu)
        self.assertEqual(plan["module"], expected)
        self.assertEqual(plan["module"], wasm_wgsl.reference_module_from_ir(cpu))
        self.assertEqual(plan["module_size"], len(expected))
        self.assertEqual(plan["module_sha256"], hashlib.sha256(expected).hexdigest())
        if execute:
            calls = {fn_ir["name"]: list(xs) for fn_ir in cpu}
            got = run_module(plan["module"], calls)
            for fn_ir in cpu:
                self.assertEqual(got[fn_ir["name"]], [eval_ir(fn_ir, x) for x in xs], fn_ir["name"])
        return plan, expected, cpu

    # ------------------------------------------------------------------
    # Split of work, GPU-only assembly and reverse-invocation audit
    # ------------------------------------------------------------------
    def test_F01_complete_module_is_written_on_gpu_without_cpu_assembler(self):
        src = " ".join([
            fn("1+x*2", "a"),
            fn("4294967295+x", "b"),
            fn("(x+1)*(x+2)", "memory"),
        ])
        cpu = cpu_ir(src)
        # The GPU path must not call the CPU framing helper at all.
        with mock.patch.object(
            wasm_wgsl, "assemble_module", side_effect=AssertionError("CPU framing must not run on the GPU path")
        ) as patched:
            plan = wasm_plan(src, RULES)
            self.assertEqual(patched.call_count, 0)
        self.assertEqual(plan["status"], "ok")
        self.assertEqual(plan["module"], independent_module(cpu))
        self.assertEqual(plan["module"], wasm_wgsl.reference_module_from_ir(cpu))
        self.assertEqual(plan["module_size"], len(plan["module"]))
        self.assertEqual(plan["module_sha256"], hashlib.sha256(plan["module"]).hexdigest())
        self.assertIn(b"$memory", plan["module"])
        got = run_module(plan["module"], {"a": [3], "b": [4], "memory": [5]})
        self.assertEqual(got["a"], [(1 + 3 * 2) & MASK])
        self.assertEqual(got["b"], [(MASK + 4) & MASK])
        self.assertEqual(got["memory"], [((5 + 1) * (5 + 2)) & MASK])

        gpu = " ".join(plan["gpu_computed"])
        cpu_text = " ".join(plan["cpu_computed"]).lower()
        for needle in (
            "wasm_frame_sizes", "wasm_frame_plan", "wasm_frame_function_section",
            "wasm_frame_exports", "wasm_frame_bodies", "ULEB", "locals 0x00", "end 0x0B",
        ):
            self.assertIn(needle.lower(), gpu.lower(), needle)
        self.assertIn("no cpu module framing", cpu_text)
        self.assertIn("readback", cpu_text)
        # F=3 -> scan steps 1,2 for both the body and export scans:
        # 5 framing kernels + 2 * 2 scan dispatches = 9.
        self.assertEqual(plan["frame_dispatches"], 5 + 2 * 2)
        self.assertEqual(plan["total_dispatches"], plan["dispatches"] + plan["frame_dispatches"])

        rev = wasm_plan(src, RULES, reverse_functions=True)
        for key in (
            "status", "functions", "total_bytes", "module", "module_size", "module_sha256",
            "bytes_emitted", "module_framed", "dispatches", "frame_dispatches",
            "total_dispatches", "gpu_computed", "cpu_computed",
        ):
            self.assertEqual(rev[key], plan[key], key)
        self.assertIs(rev["reverse_functions"], True)
        engine = get_engine(RULES)
        for key in (
            "wasm_frame_sizes", "wasm_frame_plan", "wasm_frame_function_section",
            "wasm_frame_exports", "wasm_frame_bodies",
            "wasm_frame_sizes_rev", "wasm_frame_plan_rev", "wasm_frame_function_section_rev",
            "wasm_frame_exports_rev", "wasm_frame_bodies_rev",
        ):
            self.assertIn(key, engine._pipelines)

    # ------------------------------------------------------------------
    # 127/128 boundaries: code body length and code-section payload
    # ------------------------------------------------------------------
    def test_F02_body_length_and_code_payload_uleb_127_128_boundaries(self):
        # A flat left-associated sum of n terms with b copies of 2147483647
        # (i32.const + 5 SLEB bytes = 6 bytes) and n-b ones (2 bytes) has
        # expression size 6b + 2(n-b) + (n-1) = 3n - 1 + 4b.
        # body_len = expr + locals 0x00 + end 0x0B = expr + 2.
        # code payload = uleb(F=1) + uleb(body_len) + body_len.
        cases = [
            # n, b, expr, body_len, code_payload, uleb(code_payload) width
            (40, 1, 123, 125, 127, 1),  # code payload 127: largest 1-byte section length
            (39, 2, 124, 126, 128, 2),  # code payload 128: first 2-byte section length
            (42, 0, 125, 127, 129, 2),  # body length 127: largest 1-byte body length
            (41, 1, 126, 128, 131, 2),  # body length 128: first 2-byte body length
            (40, 2, 127, 129, 132, 2),  # body length 129 stays 2 bytes
        ]
        for n, b, expr, body_len, code_payload, code_width in cases:
            with self.subTest(n=n, b=b, expr=expr, body_len=body_len):
                terms = [BIG] * b + ["1"] * (n - b)
                src = fn("+".join(terms))
                cpu = cpu_ir(src)
                plan = wasm_plan(src, RULES)
                self.assertEqual(plan["status"], "ok")
                self.assertEqual(plan["total_bytes"], expr)
                self.assertEqual(plan["functions"][0]["body_size"], expr)
                self.assertEqual(plan["module"], independent_module(cpu))
                self.assertEqual(plan["module"], wasm_wgsl.reference_module_from_ir(cpu))
                secs = _sections(plan["module"])
                self.assertEqual(secs[10][1], code_payload)
                self.assertEqual(len(uleb(code_payload)), code_width)
                code = secs[10][2]
                count, pos = _uleb_at(code, 0)
                self.assertEqual(count, 1)
                bsize, pos = _uleb_at(code, pos)
                self.assertEqual(bsize, body_len)
                self.assertEqual(len(uleb(body_len)), 1 if body_len < 128 else 2)
                self.assertEqual(pos + bsize, len(code))
                body = code[pos:pos + bsize]
                self.assertEqual(body[0], 0x00)  # locals declaration
                self.assertEqual(body[-1], 0x0B)  # end opcode
                self.assertEqual(body[1:-1], b"".join(ins["bytes"] for ins in plan["functions"][0]["instructions"]))
                got = run_module(plan["module"], {"f": [0, 7, MASK]})
                self.assertEqual(got["f"], [eval_ir(cpu[0], x) for x in (0, 7, MASK)])

    # ------------------------------------------------------------------
    # 127/128 boundaries: export name length, export payload, function count
    # ------------------------------------------------------------------
    def test_F03_export_name_length_uleb_and_export_payload_boundaries(self):
        # F=1, name length N<128:
        # export payload = uleb(F+1)=1 + (uleb(N) + N + kind 1 + uleb(0) 1)
        #                  + memory entry (uleb(6)+6+kind 1+uleb(0) 1 = 9)
        #                = N + 13 for N < 128.
        cases = [
            # name_len, export payload, uleb(name_len) width
            (1, 14, 1),
            (2, 15, 1),
            (3, 16, 1),
            (4, 17, 1),
            (5, 18, 1),
            (7, 20, 1),
            (8, 21, 1),
            (9, 22, 1),
            (113, 126, 1),
            (114, 127, 1),  # export payload 127: largest 1-byte section length
            (115, 128, 1),  # export payload 128: first 2-byte section length
            (116, 129, 1),
            (126, 139, 1),  # export name length 126
            (127, 140, 1),  # export name length 127: largest 1-byte name length
            (128, 142, 2),  # export name length 128: first 2-byte name length
            (129, 143, 2),
        ]
        for name_len, export_payload, name_width in cases:
            with self.subTest(name_len=name_len):
                name = "f" * name_len
                src = fn("x+1", name)
                cpu = cpu_ir(src)
                plan = wasm_plan(src, RULES)
                self.assertEqual(plan["status"], "ok")
                self.assertEqual(plan["frame_dispatches"], 5)  # F=1 -> no scan step
                self.assertEqual(plan["module"], independent_module(cpu))
                self.assertEqual(plan["module"], wasm_wgsl.reference_module_from_ir(cpu))
                secs = _sections(plan["module"])
                self.assertEqual(secs[7][1], export_payload)
                self.assertEqual(len(uleb(export_payload)), 1 if export_payload < 128 else 2)
                payload = secs[7][2]
                count, pos = _uleb_at(payload, 0)
                self.assertEqual(count, 2)  # one function + memory
                nlen, pos = _uleb_at(payload, pos)
                self.assertEqual(nlen, name_len)
                self.assertEqual(len(uleb(name_len)), name_width)
                self.assertEqual(payload[pos:pos + nlen], name.encode("utf-8"))
                pos += nlen
                self.assertEqual(payload[pos], 0x00)  # export kind function
                index, pos = _uleb_at(payload, pos + 1)
                self.assertEqual(index, 0)
                mlen, pos = _uleb_at(payload, pos)
                self.assertEqual(mlen, 6)
                self.assertEqual(payload[pos:pos + mlen], b"memory")
                pos += mlen
                self.assertEqual(payload[pos], 0x02)  # export kind memory
                midx, pos = _uleb_at(payload, pos + 1)
                self.assertEqual(midx, 0)
                self.assertEqual(pos, len(payload))
                if name_len in (1, 7, 114, 127, 128):
                    got = run_module(plan["module"], {name: [0, 5, MASK]})
                    self.assertEqual(got[name], [(x + 1) & MASK for x in (0, 5, MASK)])

    def test_F04_function_section_and_export_index_boundaries_126_to_129(self):
        # F functions named f0..f{F-1} with body x+1 (expr 5 bytes, body 7):
        # function payload = uleb(F) + F
        #   F=126 -> 127 (1-byte section length)
        #   F=127 -> 128 (2-byte section length)
        #   F=128 -> 2 + 128 = 130 (2-byte vector count, first 2-byte export index)
        # code payload = uleb(F) + F * (uleb(7) + 7) = uleb(F) + 8F.
        for F in (126, 127, 128, 129):
            with self.subTest(F=F):
                src = " ".join(fn("x+1", f"f{i}") for i in range(F))
                cpu = cpu_ir(src)
                self.assertEqual(len(cpu), F)
                plan = wasm_plan(src, RULES)
                self.assertEqual(plan["status"], "ok")
                self.assertEqual(len(plan["functions"]), F)
                self.assertEqual(plan["module"], independent_module(cpu))
                self.assertEqual(plan["module"], wasm_wgsl.reference_module_from_ir(cpu))
                secs = _sections(plan["module"])
                func_payload = len(uleb(F)) + F
                self.assertEqual(secs[3][1], func_payload)
                self.assertEqual(len(uleb(func_payload)), 1 if F == 126 else 2)
                code_payload = len(uleb(F)) + 8 * F
                self.assertEqual(secs[10][1], code_payload)
                # Function section: vec count F followed by F one-byte type 0.
                count, pos = _uleb_at(secs[3][2], 0)
                self.assertEqual(count, F)
                self.assertEqual(secs[3][2][pos:], bytes(F))
                # Export section: F function exports then memory.  Check the
                # ULEB width of every export index around the 127/128 boundary.
                payload = secs[7][2]
                count, pos = _uleb_at(payload, 0)
                self.assertEqual(count, F + 1)
                for i in range(F):
                    nlen, pos = _uleb_at(payload, pos)
                    self.assertEqual(payload[pos:pos + nlen], f"f{i}".encode())
                    pos += nlen
                    self.assertEqual(payload[pos], 0x00)
                    idx_start = pos + 1
                    index, pos = _uleb_at(payload, idx_start)
                    self.assertEqual(index, i)
                    self.assertEqual(pos - idx_start, len(uleb(i)))
                    if i in (126, 127, 128):
                        self.assertEqual(len(uleb(i)), 1 if i < 128 else 2)
                mlen, pos = _uleb_at(payload, pos)
                self.assertEqual(payload[pos:pos + mlen], b"memory")
                self.assertEqual(payload[pos + mlen], 0x02)
                self.assertEqual(payload[pos + mlen + 1:], b"\x00")
                self.assertEqual(pos + mlen + 2, len(payload))
                # GPU framing dispatch count: 5 + 2 * ceil(log2(F)).
                steps = (F - 1).bit_length()
                self.assertEqual(plan["frame_dispatches"], 5 + 2 * steps)
                self.assertEqual(plan["total_dispatches"], plan["dispatches"] + plan["frame_dispatches"])
                sample = sorted({0, 1, 63, 64, 125, 126, 127, F - 1} & set(range(F)))
                calls = {f"f{i}": [0, 5, MASK] for i in sample}
                got = run_module(plan["module"], calls)
                for i in sample:
                    self.assertEqual(got[f"f{i}"], [(x + 1) & MASK for x in (0, 5, MASK)])
                if F == 129:
                    rev = wasm_plan(src, RULES, reverse_functions=True)
                    self.assertEqual(rev["module"], plan["module"])
                    self.assertEqual(rev["functions"], plan["functions"])
                    self.assertEqual(rev["frame_dispatches"], plan["frame_dispatches"])
                    self.assertEqual(rev["total_dispatches"], plan["total_dispatches"])

    # ------------------------------------------------------------------
    # Memory export name, unaligned lengths/padding and long names
    # ------------------------------------------------------------------
    def test_F05_memory_export_detection_any_position_and_unaligned_names(self):
        for memory_pos in (0, 1, 2):
            with self.subTest(memory_pos=memory_pos):
                names = ["a", "b", "c"]
                names[memory_pos] = "memory"
                src = " ".join(fn(f"x+{i + 1}", n) for i, n in enumerate(names))
                plan, _expected, cpu = self._assert_plan_module(src)
                self.assertIn(b"\x07$memory", plan["module"])
                # The memory export entry is last and exports memory index 0.
                payload = _sections(plan["module"])[7][2]
                self.assertTrue(payload.endswith(b"\x07$memory\x02\x00"))
                got = run_module(plan["module"], {names[memory_pos]: [4]})
                self.assertEqual(got["memory"], [(4 + memory_pos + 1) & MASK])
        # Varying name lengths and whitespace make source, name, export and
        # body lengths non-4-aligned; the GPU still writes the same bytes as
        # the independent reference.
        for pad_before in (0, 1, 2, 3, 5, 7):
            for name_len in (1, 2, 3, 4, 5, 7, 8, 9, 17):
                with self.subTest(pad_before=pad_before, name_len=name_len):
                    src = " " * pad_before + fn("x+1", "f" * name_len) + " " * ((pad_before * 3) % 7)
                    plan, _expected, _cpu = self._assert_plan_module(src, execute=False)
                    self.assertEqual(plan["total_bytes"], 5)
        # A 1000-byte export name with only 13 tokens proves the module buffer
        # capacity accounts for source/name bytes, not only token count.
        long_name = "f" * 1000
        src = fn("x+1", long_name)
        plan, _expected, _cpu = self._assert_plan_module(src)
        self.assertEqual(plan["total_bytes"], 5)
        self.assertIn(long_name.encode("utf-8"), plan["module"])
        got = run_module(plan["module"], {long_name: [MASK]})
        self.assertEqual(got[long_name], [0])

    # ------------------------------------------------------------------
    # u32 literal boundaries through GPU framing
    # ------------------------------------------------------------------
    def test_F06_u32_literal_boundaries_through_framed_module(self):
        values = [
            0, 1, 63, 64, 127, 128, 255, 256,
            16383, 16384, 2**31 - 1, 2**31, 2**31 + 1, MASK - 1, MASK,
        ]
        src = " ".join(fn(str(v), f"v{i}") for i, v in enumerate(values))
        plan, _expected, cpu = self._assert_plan_module(src, execute=False)
        self.assertEqual(len(cpu), len(values))
        calls = {f"v{i}": [0, 12345, MASK] for i in range(len(values))}
        got = run_module(plan["module"], calls)
        for i, value in enumerate(values):
            self.assertEqual(got[f"v{i}"], [value & MASK] * 3)
            self.assertEqual(plan["functions"][i]["body_size"], len(wasm_wgsl.sleb32(value)) + 1)
        # Every per-instruction GPU byte chunk is the reference encoding and
        # the GPU-written module carries those exact chunks.
        for i, value in enumerate(values):
            ins = plan["functions"][i]["instructions"]
            self.assertEqual(len(ins), 1)
            self.assertEqual(ins[0]["bytes"], wasm_wgsl.encode_instruction(0x41, value))
        for value in values:
            self.assertIn(wasm_wgsl.encode_instruction(0x41, value), plan["module"])


class TestGpuFramingDiagnosticsAndInputRange(unittest.TestCase):
    """Rejected documents and documented CPU/GPU diagnostic differences."""

    def _errors(self, result):
        return [(d["code"], d["start"], d["end"]) for d in result["diagnostics"] if d["severity"] == "error"]

    def test_F07_compound_errors_are_rejected_without_framing_and_documented(self):
        # (source, GPU errors, CPU errors).  GPU stops at the first syntax error
        # per function; CPU recovers and may report further errors in the same
        # function.  Both report one error per affected function.
        cases = [
            (
                "fn f(x:u32)->u32{return 1+x*}}",
                [("E0001", 28, 28)],
                [("E0001", 28, 28), ("E0001", 29, 30)],
            ),
            (
                "fn f(x:u32)->u32{return 1+x)}}",
                [("E0001", 27, 27)],
                [("E0001", 27, 27), ("E0001", 29, 30)],
            ),
            (
                "fn f(x:u32)->u32{return 1+x*} fn g(y:u32)->u32{return y*}",
                [("E0001", 28, 28), ("E0001", 56, 56)],
                [("E0001", 28, 28), ("E0001", 56, 56)],
            ),
            (
                "fn f(x:u32)->u32{return 1+x*} fn g(y:u32)->u32{return y*}}",
                [("E0001", 28, 28), ("E0001", 56, 56)],
                [("E0001", 28, 28), ("E0001", 56, 56), ("E0001", 57, 58)],
            ),
            (
                "fn f(x:u32)->u32{return 1++2}",
                [("E0001", 26, 27), ("E0001", 27, 27)],
                [("E0001", 26, 27), ("E0001", 27, 27)],
            ),
            (
                "fn f(x:u32)->u32{return 1+x*2} fn f(y:u32)->u32{return y}",
                [("E0005", 34, 35)],
                [("E0005", 34, 35)],
            ),
            (
                "fn f(x:u32)->u32{return true+1}",
                [("E0002", 24, 28)],
                [("E0002", 24, 28)],
            ),
            (
                "fn f(x:u32)->u32{return 1+x*4294967296}",
                [("E0004", 28, 38)],
                [("E0004", 28, 38)],
            ),
        ]
        for src, expected_gpu, expected_cpu in cases:
            with self.subTest(src=src):
                gpu = analyze(src, RULES)
                self.assertEqual(self._errors(gpu), expected_gpu)
                if cpu_analyze is not None:
                    cpu = cpu_analyze(src, RULES)
                    self.assertEqual(self._errors(cpu), expected_cpu)
                plan = wasm_plan(src, RULES)
                self.assertEqual(plan["status"], "rejected")
                self.assertEqual(plan["diagnostics"], gpu["diagnostics"])
                self.assertIn("reason", plan)
                self.assertEqual(plan["functions"], [])
                self.assertEqual(plan["total_bytes"], 0)
                self.assertEqual(plan["dispatches"], 0)
                self.assertEqual(plan["frame_dispatches"], 0)
                self.assertEqual(plan["total_dispatches"], 0)
                self.assertIs(plan["bytes_emitted"], False)
                self.assertIs(plan["module_framed"], False)
                self.assertIsNone(plan["module"])
                self.assertEqual(plan["module_size"], 0)
                self.assertIsNone(plan["module_sha256"])
                with self.assertRaises(ValueError):
                    wasm_module(src, RULES)
                with self.assertRaises(ValueError):
                    wasm_wgsl.reference_module(src, RULES)
                rev = wasm_plan(src, RULES, reverse_functions=True)
                self.assertEqual(rev["status"], "rejected")
                self.assertEqual(rev["diagnostics"], gpu["diagnostics"])
                self.assertIsNone(rev["module"])

    def test_F08_cpu_gpu_valid_input_range_and_diagnostic_differences(self):
        # 1. Comments: Draft 11 moved `//` line comments into the GPU
        #    tokenizer (skipped on the GPU, no CPU stripping); block comments
        #    `/* */` remain unsupported and are reported as E0001 tokens.
        for src in (
            "fn f(x:u32)->u32{return x} // tail",
            "fn f(x:u32)->u32{ // c\n return x }",
        ):
            with self.subTest(comment=src):
                gpu = analyze(src, RULES)
                self.assertEqual(self._errors(gpu), [])
                plan = wasm_plan(src, RULES)
                self.assertEqual(plan["status"], "ok")
                self.assertEqual(plan["module"][:4], b"\x00asm")
                if cpu_analyze is not None:
                    cpu = cpu_analyze(src, RULES)
                    self.assertEqual(self._errors(cpu), [])
                    self.assertTrue(wasm_wgsl.reference_module(src, RULES)[:4] == b"\x00asm")
        for src in (
            "fn f(x:u32)->u32{return x} /* tail */",
        ):
            with self.subTest(comment=src):
                gpu = analyze(src, RULES)
                self.assertEqual(self._errors(gpu), [("E0001", 27, 28)])
                plan = wasm_plan(src, RULES)
                self.assertEqual(plan["status"], "rejected")
                self.assertIsNone(plan["module"])
        # 2. W0001 is a CPU-only warning: the GPU accepts the same document
        #    and frames it, while the CPU diagnostics carry W0001.
        src = "fn f(x:u32)->u32{return x*1}"
        plan = wasm_plan(src, RULES)
        self.assertEqual(plan["status"], "ok")
        self.assertEqual(analyze(src, RULES)["diagnostics"], [])
        if cpu_analyze is not None:
            cpu = cpu_analyze(src, RULES)
            self.assertEqual(self._errors(cpu), [])
            self.assertEqual([(d["code"], d["severity"]) for d in cpu["diagnostics"]], [("W0001", "warning")])
        self.assertEqual(plan["module"], wasm_wgsl.reference_module_from_ir(cpu_ir(src)))
        # 3. Non-ASCII: GPU reports UTF-8 byte ranges, CPU reports code-point
        #    ranges.  Both reject; neither frames a module.
        src = "fn f(x:u32)->u32{return x} é"
        gpu = analyze(src, RULES)
        self.assertEqual(self._errors(gpu), [("E0001", 27, 28)])
        if cpu_analyze is not None:
            cpu = cpu_analyze(src, RULES)
            self.assertEqual(self._errors(cpu), [("E0001", 27, 29)])
        plan = wasm_plan(src, RULES)
        self.assertEqual(plan["status"], "rejected")
        self.assertIsNone(plan["module"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
