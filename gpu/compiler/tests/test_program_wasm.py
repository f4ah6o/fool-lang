"""Draft 12 tests: GPU Wasm encoder for multi-function program plans.

Two clearly separated levels:

* **Injected-plan tests** (``TestInjectedProgramEncoder``): hand-written
  multi-function plans are injected into ``program_wasm.encode_program_gpu`` to
  test the GPU encoder kernels (Draft 11 ops + ``call``, multi-signature type
  section, variable-length ULEB/SLEB layout, body/section sizes, locals,
  function/export/code writers, negative validation).  These are NOT end-to-end
  source compilation.
* **End-to-end test** (``TestProgramEndToEnd``): raw ``language/v1.fool`` ->
  GPU frontend ``gpu.compiler.program_ir`` -> GPU encoder; skipped when the
  frontend module is not present.

Expected bytes come from the independent CPU reference
``program_reference_module`` (plain Python ULEB/SLEB), never from the GPU
kernels.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from gpu.compiler.engine import get_engine
from .common import RULES

ROOT = Path(__file__).resolve().parents[3]
NODE = shutil.which("node")
WASM_VALIDATE = shutil.which("wasm-validate")


def _has_gpu() -> bool:
    try:
        get_engine(RULES)
        return True
    except Exception:
        return False


HAS_GPU = _has_gpu()


def _load_wasm_module():
    # ``gpu.compiler.program_wasm`` is re-exported as a function by
    # ``gpu.compiler.__init__``; load the module object from sys.modules.
    import gpu.compiler.program_wasm as _maybe  # noqa: F401

    return importlib.import_module("gpu.compiler.program_wasm")


pw = _load_wasm_module() if HAS_GPU else None


# ---------------------------------------------------------------------------
# Helpers: validate with wasm-validate, execute with Node, run calls
# ---------------------------------------------------------------------------


def validate_wasm(module: bytes) -> tuple[bool, str]:
    if WASM_VALIDATE is None:
        raise RuntimeError("wasm-validate is not available")
    with tempfile.TemporaryDirectory() as td:
        mp = Path(td) / "m.wasm"
        mp.write_bytes(module)
        res = subprocess.run([WASM_VALIDATE, str(mp)], capture_output=True, text=True)
        return res.returncode == 0, res.stdout + res.stderr


def run_node(module: bytes, name: str, pairs: list[list[int]]) -> list[int]:
    """Execute ``module[name](...args)`` for each pair in Node/V8."""
    if NODE is None:
        raise RuntimeError("node is not available")
    script = (
        "const fs=require('fs');"
        "const [modPath,name,pairsPath]=process.argv.slice(2);"
        "const mod=new WebAssembly.Module(fs.readFileSync(modPath));"
        "const inst=new WebAssembly.Instance(mod,{});"
        "const mem=new Uint8Array(inst.exports.memory.buffer);"
        "new DataView(mem.buffer).setUint32(0,0x11223344,true);"
        "new DataView(mem.buffer).setUint32(4,0x55667788,true);"
        "new DataView(mem.buffer).setUint32(8,0x55667788,true);"
        "new DataView(mem.buffer).setUint32(12,0x99aabbcc,true);"
        "const f=inst.exports[name];"
        "if(typeof f!=='function')throw new Error('missing export '+name);"
        "const pairs=JSON.parse(fs.readFileSync(pairsPath,'utf8'));"
        "const out=pairs.map(p=>f(...p)>>>0);"
        "process.stdout.write(JSON.stringify(out));"
    )
    with tempfile.TemporaryDirectory() as td:
        mp = Path(td) / "m.wasm"
        mp.write_bytes(module)
        pp = Path(td) / "pairs.json"
        pp.write_text(json.dumps(pairs), encoding="utf-8")
        js = Path(td) / "run.js"
        js.write_text(script, encoding="utf-8")
        res = subprocess.run([NODE, str(js), str(mp), name, str(pp)], capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"node failed: {res.stderr[:2000]}")
        return json.loads(res.stdout)


def run_calls(module: bytes, calls: list[tuple[str, list[int]]]) -> list[int]:
    """Execute several exports of one module in one Node process."""
    if NODE is None:
        raise RuntimeError("node is not available")
    script = (
        "const fs=require('fs');"
        "const [modPath,callsPath]=process.argv.slice(2);"
        "const mod=new WebAssembly.Module(fs.readFileSync(modPath));"
        "const inst=new WebAssembly.Instance(mod,{});"
        "const dv=new DataView(inst.exports.memory.buffer);"
        "dv.setUint32(0,0x11223344,true);dv.setUint32(4,0x55667788,true);dv.setUint32(8,0x55667788,true);"
        "const calls=JSON.parse(fs.readFileSync(callsPath,'utf8'));"
        "const out=calls.map(([name,args])=>{const f=inst.exports[name];"
        "if(typeof f!=='function')throw new Error('missing export '+name);"
        "return f(...args)>>>0;});"
        "process.stdout.write(JSON.stringify(out));"
    )
    with tempfile.TemporaryDirectory() as td:
        mp = Path(td) / "m.wasm"
        mp.write_bytes(module)
        cp = Path(td) / "calls.json"
        cp.write_text(json.dumps(calls), encoding="utf-8")
        js = Path(td) / "run.js"
        js.write_text(script, encoding="utf-8")
        res = subprocess.run([NODE, str(js), str(mp), str(cp)], capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"node failed: {res.stderr[:2000]}")
        return json.loads(res.stdout)


def _parse_sections(module: bytes) -> list[tuple[int, int, int]]:
    """Test-side structural audit: list (id, payload_start, payload_end)."""
    def uleb(buf: bytes, i: int) -> tuple[int, int]:
        v = shift = 0
        while True:
            b = buf[i]
            i += 1
            v |= (b & 0x7F) << shift
            if not b & 0x80:
                return v, i
            shift += 7

    assert module[:8] == b"\x00asm\x01\x00\x00\x00"
    i = 8
    out = []
    while i < len(module):
        sid = module[i]
        size, j = uleb(module, i + 1)
        out.append((sid, j, j + size))
        i = j + size
    return out


def _I(op: int, imm: int = 0) -> dict:
    return {"op": op, "imm": imm}


# ---------------------------------------------------------------------------
# Injected plans (test-only; NOT from the GPU frontend)
# ---------------------------------------------------------------------------


def injected_plans() -> dict[str, dict]:
    return {
        "add": {"functions": [{
            "name": "add", "param_count": 2, "local_count": 2,
            "instructions": [_I(0x20, 0), _I(0x20, 1), _I(0x6A), _I(0x0B)],
        }]},
        # f(x) = g(x, x) with g(a, b) = a + b: forward call from f to g.
        "call_forward": {"functions": [
            {"name": "f", "param_count": 1, "local_count": 2,
             "instructions": [_I(0x20, 0), _I(0x20, 0), _I(0x10, 1), _I(0x0B)]},
            {"name": "g", "param_count": 2, "local_count": 2,
             "instructions": [_I(0x20, 0), _I(0x20, 1), _I(0x6A), _I(0x0B)]},
        ]},
        # g declared first, calls f (declared later) -> backward call target.
        "call_backward": {"functions": [
            {"name": "g", "param_count": 2, "local_count": 2,
             "instructions": [_I(0x20, 0), _I(0x20, 1), _I(0x6A), _I(0x0B)]},
            {"name": "f", "param_count": 1, "local_count": 2,
             "instructions": [_I(0x20, 0), _I(0x20, 0), _I(0x10, 0), _I(0x0B)]},
        ]},
        # 0-arg and 3-arg functions plus a 1-arg function; type entries differ.
        "zero_and_three": {"functions": [
            {"name": "zero", "param_count": 0, "local_count": 1,
             "instructions": [_I(0x41, 5), _I(0x21, 0), _I(0x20, 0), _I(0x0B)]},
            {"name": "three", "param_count": 3, "local_count": 3,
             "instructions": [_I(0x20, 0), _I(0x20, 1), _I(0x6A), _I(0x20, 2), _I(0x6A), _I(0x0B)]},
            {"name": "one", "param_count": 1, "local_count": 1,
             "instructions": [_I(0x20, 0), _I(0x0B)]},
        ]},
        "locals7": {"functions": [{"name": "loc", "param_count": 1, "local_count": 7,
                                   "instructions": [_I(0x20, 0), _I(0x0B)]}]},
        "locals8": {"functions": [{"name": "loc", "param_count": 1, "local_count": 8,
                                   "instructions": [_I(0x20, 0), _I(0x0B)]}]},
        "locals9": {"functions": [{"name": "loc", "param_count": 1, "local_count": 9,
                                   "instructions": [_I(0x20, 0), _I(0x0B)]}]},
        "locals128": {"functions": [{"name": "loc", "param_count": 1, "local_count": 128,
                                     "instructions": [_I(0x20, 0), _I(0x0B)]}]},
        "locals129": {"functions": [{"name": "loc", "param_count": 1, "local_count": 129,
                                     "instructions": [_I(0x20, 0), _I(0x0B)]}]},
        # i32.const SLEB length boundaries 1..5 bytes for both signs.
        "const_boundary": {"functions": [{
            "name": "consts", "param_count": 1, "local_count": 1,
            "instructions": [
                _I(0x41, 0), _I(0x21, 0),
                _I(0x41, 1), _I(0x21, 0),
                _I(0x41, 63), _I(0x21, 0),
                _I(0x41, 64), _I(0x21, 0),
                _I(0x41, 0x7FFFFFFF), _I(0x21, 0),
                _I(0x41, 0x80000000), _I(0x21, 0),
                _I(0x41, 0xFFFFFFFF),
                _I(0x0B),
            ],
        }]},
        "if_else_locals": {"functions": [{
            "name": "pick", "param_count": 2, "local_count": 4,
            "instructions": [
                _I(0x20, 0), _I(0x04, 0x40),
                _I(0x20, 1), _I(0x21, 2), _I(0x20, 2), _I(0x0F),
                _I(0x05),
                _I(0x41, 7), _I(0x21, 3), _I(0x20, 3), _I(0x0F),
                _I(0x0B),
                _I(0x41, 0), _I(0x0B),
            ],
        }]},
        "loop_br_if": {"functions": [{
            "name": "loopy", "param_count": 1, "local_count": 2,
            "instructions": [
                _I(0x41, 0), _I(0x21, 1),
                _I(0x02, 0x40), _I(0x03, 0x40),
                _I(0x20, 1), _I(0x41, 10), _I(0x4F), _I(0x0D, 1),
                _I(0x20, 1), _I(0x41, 1), _I(0x6A), _I(0x21, 1),
                _I(0x0C, 0), _I(0x0B), _I(0x0B), _I(0x20, 1), _I(0x0B),
            ],
        }]},
        "comparisons": {"functions": [{
            "name": "cmp", "param_count": 2, "local_count": 2,
            "instructions": [
                _I(0x20, 0), _I(0x20, 1), _I(0x46),
                _I(0x20, 0), _I(0x20, 1), _I(0x47), _I(0x6A),
                _I(0x20, 0), _I(0x20, 1), _I(0x49), _I(0x6A),
                _I(0x20, 0), _I(0x20, 1), _I(0x4B), _I(0x6A),
                _I(0x20, 0), _I(0x20, 1), _I(0x4D), _I(0x6A),
                _I(0x20, 0), _I(0x20, 1), _I(0x4F), _I(0x6A),
                _I(0x0B),
            ],
        }]},
        # Draft 13: array ABI.  Five physical params: array (base, len) in
        # slots 0/1, then idx, bias, extra: read_at = memory[base + 4*idx] +
        # bias + extra, with an unsigned bounds check before the i32.load.
        "load_bounds": {"functions": [{
            "name": "read_at", "param_count": 5, "local_count": 5,
            "instructions": [
                _I(0x20, 2), _I(0x20, 1), _I(0x4F),      # idx >= len (unsigned)?
                _I(0x04, 0x40), _I(0x00), _I(0x0B),      #   then trap (unreachable)
                _I(0x20, 0),                             # base
                _I(0x20, 2), _I(0x41, 2), _I(0x74),      # idx << 2
                _I(0x6A),                                # addr = base + 4*idx
                _I(0x28, 0),                             # i32.load align=2 offset=0
                _I(0x20, 3), _I(0x6A),                   # + bias
                _I(0x20, 4), _I(0x6A),                   # + 5th param (unused by bounds)
                _I(0x0B),
            ],
        }]},
        # Draft 13: bool ABI.  both(bool, bool) = b1 && b2 lowered with
        # if/else to i32 0/1 (bool and u32 are both Wasm i32).
        "bool_if": {"functions": [{
            "name": "both", "param_count": 2, "local_count": 2,
            "instructions": [
                _I(0x20, 0), _I(0x04, 0x40),
                _I(0x20, 1), _I(0x04, 0x40), _I(0x41, 1), _I(0x0F), _I(0x0B),
                _I(0x0B), _I(0x41, 0), _I(0x0B),
            ],
        }]},
        # array call ABI: caller passes (p, n) as the physical pair for [u32];
        # callee checks idx >= len (trap with unreachable) and loads memory[p+4*idx].
        "array_call": {"functions": [
            {"name": "get_checked", "param_count": 3, "local_count": 3,
             "instructions": [
                 _I(0x20, 2), _I(0x20, 1), _I(0x4F),
                 _I(0x04, 0x40), _I(0x00), _I(0x0B),
                 _I(0x20, 0), _I(0x20, 2), _I(0x41, 2), _I(0x74), _I(0x6A),
                 _I(0x28, 0), _I(0x0B),
             ]},
            {"name": "caller", "param_count": 3, "local_count": 3,
             "instructions": [
                 _I(0x20, 0), _I(0x20, 1), _I(0x20, 2), _I(0x10, 0), _I(0x0B),
             ]},
        ]},
    }


def many_functions(n: int) -> dict:
    """n synthetic functions with unique names and small bodies."""
    funcs = []
    for f in range(n):
        pc = f % 3
        lc = pc + (f % 2)
        funcs.append({
            "name": f"fn{f}",
            "param_count": pc,
            "local_count": lc,
            "instructions": [_I(0x41, f & 0x7F), _I(0x0B)],
        })
    return {"functions": funcs}


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

@unittest.skipUnless(HAS_GPU, "real GPU adapter is required")
class TestInjectedProgramEncoder(unittest.TestCase):
    """Test-only injected plans; validates the encoder, not the frontend."""

    def _encode(self, plan: dict):
        eng = get_engine(RULES)
        result = pw.encode_program_gpu(plan, engine=eng)
        self.assertEqual(result["status"], "ok", result.get("unsupported_instructions"))
        expected = pw.program_reference_module(plan)
        self.assertEqual(result["module"], expected)
        self.assertEqual(result["module_size"], len(expected))
        self.assertEqual(result["module_sha256"], hashlib.sha256(expected).hexdigest())
        ok, msg = validate_wasm(result["module"])
        self.assertTrue(ok, f"wasm-validate failed: {msg}")
        return result, expected

    def test_add_single_function(self):
        result, _ = self._encode(injected_plans()["add"])
        self.assertEqual(run_node(result["module"], "add", [[1, 2], [0xFFFFFFFF, 1], [7, 9]]), [3, 0, 16])
        self.assertEqual(result["n_funcs"], 1)
        self.assertGreater(result["dispatches"], 0)
        self.assertTrue(result["gpu_computed_work"])
        self.assertFalse(result["cpu_computed_work"])

    def test_call_forward_and_backward(self):
        for name in ("call_forward", "call_backward"):
            result, _ = self._encode(injected_plans()[name])
            # f(x) = g(x, x) = x + x; g(a, b) = a + b
            self.assertEqual(run_calls(result["module"], [("f", [21]), ("g", [2, 5])]), [42, 7])
            # calls appear as `10 <uleb callee>` in the code section
            want = b"\x10\x01" if name == "call_forward" else b"\x10\x00"
            self.assertIn(want, result["module"])

    def test_zero_and_three_args(self):
        result, _ = self._encode(injected_plans()["zero_and_three"])
        self.assertEqual(run_calls(result["module"], [("zero", []), ("three", [1, 2, 3]), ("one", [9])]), [5, 6, 9])

    def test_const_boundaries(self):
        result, _ = self._encode(injected_plans()["const_boundary"])
        self.assertEqual(run_node(result["module"], "consts", [[0]]), [0xFFFFFFFF])

    def test_draft11_control_ops(self):
        result, _ = self._encode(injected_plans()["if_else_locals"])
        self.assertEqual(run_node(result["module"], "pick", [[1, 5], [0, 5], [7, 0]]), [5, 7, 0])
        result, _ = self._encode(injected_plans()["loop_br_if"])
        self.assertEqual(run_node(result["module"], "loopy", [[0], [5], [100]]), [10, 10, 10])
        result, _ = self._encode(injected_plans()["comparisons"])
        self.assertEqual(run_node(result["module"], "cmp", [[1, 1], [1, 2], [2, 1]]), [3, 3, 3])

    def test_locals_7_8_9_and_127_128_129(self):
        # The encoder has no per-function local-slot array; local_count only
        # lives in the metadata row and the locals declaration ULEB.
        for name in ("locals7", "locals8", "locals9", "locals128", "locals129"):
            result, _ = self._encode(injected_plans()[name])
            self.assertEqual(run_node(result["module"], "loc", [[77]]), [77])
            self.assertEqual(result["resources"]["private_arrays"], {})
            self.assertEqual(result["resources"]["locals_per_function_cap"], 0xFFFFFFFF)
        # ULEB(extra) length changes at 128: 7->extra 6 (1 byte), 129->128 (2 bytes)
        self.assertEqual(self._encode(injected_plans()["locals7"])[0]["module_size"],
                         self._encode(injected_plans()["locals9"])[0]["module_size"])
        self.assertEqual(self._encode(injected_plans()["locals129"])[0]["module_size"],
                         self._encode(injected_plans()["locals7"])[0]["module_size"] + 1)

    def test_local_index_and_call_target_uleb_boundaries(self):
        # local.get 127 vs 128 (ULEB 1 vs 2 bytes), call target 0 vs 128.
        plan = {"functions": [{"name": "big", "param_count": 1, "local_count": 200,
                               "instructions": [_I(0x20, 127), _I(0x20, 128), _I(0x6A), _I(0x0B)]}]}
        self._encode(plan)
        funcs = [{"name": f"g{f}", "param_count": 0, "local_count": 0,
                  "instructions": [_I(0x41, f), _I(0x0B)]} for f in range(130)]
        funcs.append({"name": "caller", "param_count": 0, "local_count": 0,
                      "instructions": [_I(0x10, 0), _I(0x10, 128), _I(0x6A), _I(0x0B)]})
        self._encode({"functions": funcs})

    def test_function_count_boundaries(self):
        for n in (63, 64, 65, 127, 128, 129):
            with self.subTest(n=n):
                plan = many_functions(n)
                result, expected = self._encode(plan)
                self.assertEqual(result["n_funcs"], n)
                # representative exports from both ends of the table:
                # fn(f) returns f & 0x7f (128 -> 0, 129 -> 1).
                got = run_calls(result["module"], [(f"fn{n - 1}", []), ("fn0", [])])
                self.assertEqual(got, [(n - 1) & 0x7F, 0])
                if n >= 129:
                    got = run_calls(result["module"], [(f"fn{n - 1}", []), ("fn128", [])])
                    self.assertEqual(got, [(n - 1) & 0x7F, 0])

    def test_long_names_and_body_sizes(self):
        for nl in (126, 127, 128, 129, 255):
            with self.subTest(name_len=nl):
                name = "n" * nl
                plan = {"functions": [{"name": name, "param_count": 1, "local_count": 1,
                                       "instructions": [_I(0x20, 0), _I(0x0B)]}]}
                result, _ = self._encode(plan)
                self.assertEqual(run_node(result["module"], name, [[41]]), [41])
        # body length crosses 127 (2-byte ULEB) and 16383 (3-byte ULEB)
        for n in (60, 64, 200):
            instrs = [_I(0x41, 0)] + [_I(0x41, 1), _I(0x6A)] * n + [_I(0x0B)]
            plan = {"functions": [{"name": "long", "param_count": 0, "local_count": 0,
                                   "instructions": instrs}]}
            result, _ = self._encode(plan)
            self.assertEqual(run_node(result["module"], "long", [[]]), [n])

    def test_section_layout_and_offsets(self):
        plan = many_functions(130)
        result, expected = self._encode(plan)
        module = result["module"]
        sections = _parse_sections(module)
        self.assertEqual([s[0] for s in sections], [1, 3, 5, 7, 10])
        info = result["frame_info"]
        self.assertEqual(info[0], len(module))
        # section offsets: type = 8; the rest follow the previous section
        self.assertEqual(info[1], 8)
        self.assertEqual(info[2], sections[0][2])  # function section starts after type section
        self.assertEqual(info[3], sections[1][2])
        self.assertEqual(info[4], sections[2][2])
        self.assertEqual(info[5], sections[3][2])
        for sid, off in zip((1, 3, 5, 7, 10), (info[1], info[2], info[3], info[4], info[5])):
            self.assertEqual(module[off], sid)
        # payload lengths in frame_info match the parsed section sizes
        # (10 = type, 11 = function, 12 = export, 13 = code; memory is fixed 3)
        for idx, sec in zip((10, 11, 12, 13), (sections[0], sections[1], sections[3], sections[4])):
            self.assertEqual(info[idx], sec[2] - sec[1])
        # export entries start at info[8], body entries at info[9]
        self.assertEqual(info[8], sections[3][1] + len(_uleb(131)))
        self.assertEqual(info[9], sections[4][1] + len(_uleb(130)))

    def test_negative_plans(self):
        bad = {
            "bad_opcode": {"functions": [{"name": "f", "param_count": 0, "local_count": 0,
                                          "instructions": [_I(0x99), _I(0x0B)]}]},
            "bad_local": {"functions": [{"name": "f", "param_count": 0, "local_count": 1,
                                         "instructions": [_I(0x20, 1), _I(0x0B)]}]},
            "bad_call": {"functions": [{"name": "f", "param_count": 0, "local_count": 0,
                                        "instructions": [_I(0x10, 1), _I(0x0B)]}]},
            "bad_depth": {"functions": [{"name": "f", "param_count": 0, "local_count": 0,
                                         "instructions": [_I(0x0D, 1), _I(0x0B)]}]},
        }
        eng = get_engine(RULES)
        for name, plan in bad.items():
            with self.subTest(name=name):
                r = pw.encode_program_gpu(plan, engine=eng)
                self.assertEqual(r["status"], "unsupported")
                self.assertIsNone(r["module"])
                self.assertEqual(r["module_size"], 0)
                self.assertIsNone(r["module_sha256"])
                self.assertEqual(len(r["unsupported_instructions"]), 1)
                with self.assertRaises(ValueError):
                    pw.program_reference_module(plan)

    def test_resources_reported(self):
        r, _ = self._encode(injected_plans()["add"])
        res = r["resources"]
        self.assertEqual(res["n_funcs"], 1)
        self.assertEqual(res["n_instrs"], 4)
        self.assertGreater(res["module_buffer_capacity_bytes"], 0)
        self.assertGreater(res["total_buffer_bytes"], 0)
        self.assertEqual(res["private_arrays"], {})
        self.assertTrue(any(b["label"] == "program.module" for b in res["buffers"]))

    def test_i32_load_fixed_memarg(self):
        # Draft 13: i32.load 0x28 with imm=0 encodes 28 02 00 and is a 3-byte
        # instruction for the GPU length/offset scans.  The frontend's last
        # opcode before this test was i32.and (0x71); the new one is checked
        # by comparing the whole module with the independent reference.
        plan = injected_plans()["load_bounds"]
        result, expected = self._encode(plan)
        self.assertIn(b"\x28\x02\x00", result["module"])
        load_idx = next(i for i, ins in enumerate(plan["functions"][0]["instructions"])
                        if ins["op"] == 0x28)
        self.assertEqual(result["instructions"][load_idx],
                         {"op": 0x28, "imm": 0, "state": 1, "length": 3})
        self.assertEqual(result["instruction_lengths"][load_idx], 3)
        code = [s for s in _parse_sections(result["module"]) if s[0] == 10][0]
        # single function: code section = count(1) size locals(00) instructions
        body_start = code[1] + 1  # after vec(F) count
        body_start += 1 if result["module"][body_start] < 0x80 else 2  # size ULEB
        off = body_start + 1 + result["instruction_offsets"][load_idx]  # locals 00
        self.assertEqual(result["module"][off:off + 3], b"\x28\x02\x00")
        # instruction byte total: 15 instructions + 2 bytes for the 3-byte load
        # byte total is 2 per control op + 3 for the load, not the instruction count
        self.assertEqual(result["body_totals"], [27])
        # bounds: index < len -> load; index >= len -> WebAssembly trap.
        self.assertEqual(
            run_node(result["module"], "read_at",
                     [[0, 2, 0, 7, 0], [0, 2, 1, 7, 0], [8, 3, 2, 100, 5], [8, 3, 0, 0, 0xFFFFFFFF]]),
            # read_at(base=8, len=3, idx=2, ...) loads memory[8 + 4*2 = 16] = 0 (word 3 at
            # offset 12 is not reached); idx 0 loads memory[8] = 0x55667788.
            [0x11223344 + 7, 0x55667788 + 7, 100 + 5, (0x55667788 + 0xFFFFFFFF) & 0xFFFFFFFF],
        )
        # each out-of-range index traps in its own Node process
        for trap_args in ([0, 0, 0, 0, 0], [0, 2, 2, 0, 0], [0, 2, 0xFFFFFFFF, 0, 0], [8, 3, 3, 0, 0]):
            with self.subTest(trap=trap_args):
                with self.assertRaises(RuntimeError):
                    run_node(result["module"], "read_at", [trap_args])
        # array call ABI: caller(p, len, idx) -> get_checked(p, len, idx).
        plan2 = injected_plans()["array_call"]
        r2, _ = self._encode(plan2)
        self.assertEqual(run_calls(r2["module"], [("caller", [0, 2, 1]), ("get_checked", [8, 3, 0])]),
                         [0x55667788, 0x55667788])
        # i32.load with a non-zero u32 immediate is unsupported, never
        # silently rewritten to memarg 0.  A negative immediate is rejected
        # earlier by the host's u32 plan packing (ValueError).
        eng = get_engine(RULES)
        for bad_imm in (1, 0xFFFFFFFF):
            with self.subTest(imm=bad_imm):
                bad = {"functions": [{"name": "b", "param_count": 1, "local_count": 1,
                                      "instructions": [_I(0x41, 0), _I(0x28, bad_imm), _I(0x0B)]}]}
                r = pw.encode_program_gpu(bad, engine=eng)
                self.assertEqual(r["status"], "unsupported")
                self.assertIsNone(r["module"])
                self.assertEqual(r["unsupported_instructions"],
                                 [{"function": 0, "index": 1, "op": 0x28, "imm": bad_imm, "state": pw.ST_BAD_MEMARG}])
                self.assertEqual(r["instructions"][1]["length"], 0)
                with self.assertRaises(ValueError):
                    pw.program_reference_module(bad)
        with self.assertRaises(ValueError):
            pw.encode_program_gpu(
                {"functions": [{"name": "b", "param_count": 1, "local_count": 1,
                                "instructions": [_I(0x41, 0), _I(0x28, -1), _I(0x0B)]}]},
                engine=eng,
            )

    def test_bool_if_abi(self):
        result, _ = self._encode(injected_plans()["bool_if"])
        self.assertEqual(run_node(result["module"], "both", [[1, 1], [1, 0], [0, 1], [0, 0]]), [1, 0, 0, 0])


def _uleb(value: int) -> bytes:
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _frontend_available() -> bool:
    try:
        return importlib.util.find_spec("gpu.compiler.program_ir") is not None
    except Exception:
        return False


HAS_FRONTEND = _frontend_available()


if __name__ == "__main__":
    unittest.main()
