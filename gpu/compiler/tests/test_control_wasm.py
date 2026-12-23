"""Draft 11 tests: GPU control-flow Wasm encoder.

Two clearly separated levels:

* **Injected-plan tests** (``TestInjectedPlanEncoder``): a hand-written
  instruction plan is injected into ``control_wasm.encode_plan_gpu`` to test
  the GPU encoder kernels (lengths, offsets, bytes, locals, framing) without
  the GPU frontend.  These are NOT end-to-end source compilation.
* **End-to-end tests** (``TestControlEndToEnd``): unmodified ``mul32``
  extracted from ``language/v1.fool`` is compiled from raw source by
  ``gpu.compiler.control_ir`` (GPU tokenizer/parser/typecheck) and encoded by
  the GPU encoder; the module is compared byte-for-byte with the CPU
  reference, validated with ``wasm-validate`` and executed with Node.

The expected bytes come from the independent CPU reference
(``wasm_wgsl.ctrl_reference_module``), never from the GPU encoder.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

from gpu.compiler import control_wasm, wasm_wgsl
from gpu.compiler.engine import GPUUnavailableError, get_engine
from .common import RULES

ROOT = Path(__file__).resolve().parents[3]
MASK = 0xFFFFFFFF
NODE = shutil.which("node")
WASM_VALIDATE = shutil.which("wasm-validate")


def _has_gpu() -> bool:
    try:
        get_engine(RULES)
        return True
    except Exception:
        return False


HAS_GPU = _has_gpu()


def v1_source() -> str:
    return (ROOT / "language" / "v1.fool").read_text(encoding="utf-8")


def extract_mul32() -> str:
    """Exact unmodified text of the mul32 declaration in language/v1.fool."""
    src = v1_source()
    start = src.index("fn mul32(a: u32, b: u32) -> u32 {")
    end = src.index("\n}\n", start) + 3
    return src[start:end]


# ---------------------------------------------------------------------------
# Helpers: run modules in Node and validate with wasm-validate
# ---------------------------------------------------------------------------

def run_node(module: bytes, name: str, pairs: list[list[int]]) -> list[int]:
    """Execute ``module[name](a, b)`` for each pair in Node/V8."""
    if NODE is None:
        raise RuntimeError("node is not available")
    script = (
        "const fs=require('fs');"
        "const [modPath,name,pairsPath]=process.argv.slice(2);"
        "const mod=new WebAssembly.Module(fs.readFileSync(modPath));"
        "const inst=new WebAssembly.Instance(mod,{});"
        "const f=inst.exports[name];"
        "if(typeof f!=='function')throw new Error('missing export '+name);"
        "const pairs=JSON.parse(fs.readFileSync(pairsPath,'utf8'));"
        "const out=pairs.map(p=>f(...p)>>>0);"
        "process.stdout.write(JSON.stringify(out));"
    )
    import tempfile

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


def validate_wasm(module: bytes) -> tuple[bool, str]:
    if WASM_VALIDATE is None:
        raise RuntimeError("wasm-validate is not available")
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        mp = Path(td) / "m.wasm"
        mp.write_bytes(module)
        res = subprocess.run([WASM_VALIDATE, str(mp)], capture_output=True, text=True)
        return res.returncode == 0, res.stdout + res.stderr


def mul32_pairs() -> list[list[int]]:
    import random

    fixed = [0, 1, 2, 3, 7, 0x7FFFFFFF, 0x80000000, 0xFFFFFFFE, 0xFFFFFFFF, 0x12345678, 0xDEADBEEF, 0xCAFEBABE]
    pairs: list[list[int]] = []
    for a in fixed:
        for b in fixed:
            pairs.append([a, b])
    rng = random.Random(0x11_F00D_11)
    while len(pairs) < 1200:
        pairs.append([rng.getrandbits(32), rng.getrandbits(32)])
    return pairs


# ---------------------------------------------------------------------------
# Injected instruction plans (test-only; NOT from the GPU frontend)
# ---------------------------------------------------------------------------

def _I(op, imm=0):
    return {"op": op, "imm": imm}


def injected_plans() -> dict[str, dict]:
    """Hand-written plans covering every encoder feature."""
    W = wasm_wgsl
    return {
        "add_two_params": {"functions": [{
            "name": "add", "param_count": 2, "param_names": ["a", "b"], "local_count": 2,
            "instructions": [_I(0x20, 0), _I(0x20, 1), _I(0x6A), _I(0x0B)],
        }]},
        # Each constant is encoded as i32.const then dropped, except the last
        # which is returned: exercises SLEB lengths 1..5 for both signs.
        "const_boundary": {"functions": [{
            "name": "consts", "param_count": 1, "param_names": ["x"], "local_count": 1,
            "instructions": [
                _I(0x41, 0), _I(0x21, 0),
                _I(0x41, 1), _I(0x21, 0),
                _I(0x41, 63), _I(0x21, 0),
                _I(0x41, 64), _I(0x21, 0),
                _I(0x41, 65), _I(0x21, 0),
                _I(0x41, 0x7FFFFFFF), _I(0x21, 0),
                _I(0x41, 0x80000000), _I(0x21, 0),
                _I(0x41, 0xFFFFFFC0), _I(0x21, 0),
                _I(0x41, 0xFFFFFFBF), _I(0x21, 0),
                _I(0x41, 0xFFFFFFFF),
                _I(0x0B),
            ],
        }]},
        "if_else_with_locals": {"functions": [{
            "name": "pick", "param_count": 2, "param_names": ["a", "b"], "local_count": 4,
            "instructions": [
                _I(0x20, 0), _I(0x04, 0x40),                 # if (a)
                _I(0x20, 1), _I(0x21, 2), _I(0x20, 2), _I(0x0F),   # local 2 = b; return local 2
                _I(0x05),                                    # else
                _I(0x41, 7), _I(0x21, 3), _I(0x20, 3), _I(0x0F),   # local 3 = 7; return local 3
                _I(0x0B),                                    # end if
                _I(0x41, 0),                                 # unreachable dummy result
                _I(0x0B),                                    # end function
            ],
        }]},
        "loop_with_br_if": {"functions": [{
            "name": "loopy", "param_count": 1, "param_names": ["x"], "local_count": 2,
            "instructions": [
                _I(0x41, 0), _I(0x21, 1),                 # local 1 = 0
                _I(0x02, 0x40),                           # block
                _I(0x03, 0x40),                           # loop
                _I(0x20, 1), _I(0x41, 10), _I(0x4F),      # local1 >= 10 (ge_u)
                _I(0x0D, 1),                              # br_if 1 (exit block)
                _I(0x20, 1), _I(0x41, 1), _I(0x6A), _I(0x21, 1),
                _I(0x0C, 0),                              # br 0 (repeat loop)
                _I(0x0B),                                 # end loop
                _I(0x0B),                                 # end block
                _I(0x20, 1), _I(0x0B),
            ],
        }]},
        "single_byte_ops": {"functions": [{
            "name": "ops", "param_count": 3, "param_names": ["a", "b", "c"], "local_count": 3,
            "instructions": [
                _I(0x20, 0), _I(0x20, 1), _I(0x6C), _I(0x20, 2), _I(0x74),  # (a*b) << c
                _I(0x20, 0), _I(0x20, 1), _I(0x6B),                         # a-b
                _I(0x6A),                                                    # +
                _I(0x41, 0xFF), _I(0x71),                                    # & 255
                _I(0x0B),
            ],
        }]},
        "comparisons": {"functions": [{
            "name": "cmp", "param_count": 2, "param_names": ["a", "b"], "local_count": 2,
            "instructions": [
                _I(0x20, 0), _I(0x20, 1), _I(0x46),  # eq
                _I(0x20, 0), _I(0x20, 1), _I(0x47), _I(0x6A),  # + ne
                _I(0x20, 0), _I(0x20, 1), _I(0x49), _I(0x6A),  # + lt_u
                _I(0x20, 0), _I(0x20, 1), _I(0x4B), _I(0x6A),  # + gt_u
                _I(0x20, 0), _I(0x20, 1), _I(0x4D), _I(0x6A),  # + le_u
                _I(0x20, 0), _I(0x20, 1), _I(0x4F), _I(0x6A),  # + ge_u
                _I(0x0B),
            ],
        }]},
        "two_functions": {"functions": [
            {"name": "f", "param_count": 1, "param_names": ["x"], "local_count": 2,
             "instructions": [_I(0x20, 0), _I(0x41, 3), _I(0x6C), _I(0x0B)]},
            {"name": "memory", "param_count": 1, "param_names": ["x"], "local_count": 1,
             "instructions": [_I(0x20, 0), _I(0x0B)]},
        ]},
    }


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

@unittest.skipUnless(HAS_GPU, "real GPU adapter is required")
class TestInjectedPlanEncoder(unittest.TestCase):
    """Test-only injected plans; validates the encoder, not the frontend."""

    def _encode(self, name: str):
        plan = injected_plans()[name]
        eng = get_engine(RULES)
        result = control_wasm.encode_plan_gpu(plan, engine=eng)
        self.assertEqual(result["status"], "ok", result.get("unsupported_instructions"))
        expected = wasm_wgsl_ref(plan)
        self.assertEqual(result["module"], expected, name)
        self.assertEqual(result["module_size"], len(expected))
        self.assertEqual(result["module_sha256"], hashlib.sha256(expected).hexdigest())
        ok, msg = validate_wasm(result["module"])
        self.assertTrue(ok, f"{name}: wasm-validate failed: {msg}")
        return result, expected

    def test_injected_add(self):
        result, _ = self._encode("add_two_params")
        got = run_node(result["module"], "add", [[1, 2], [0xFFFFFFFF, 1], [7, 9]])
        self.assertEqual(got, [3, 0, 16])

    def test_injected_const_boundaries(self):
        result, _ = self._encode("const_boundary")
        got = run_node(result["module"], "consts", [[0]])
        self.assertEqual(got, [0xFFFFFFFF])

    def test_injected_if_else_locals(self):
        result, _ = self._encode("if_else_with_locals")
        got = run_node(result["module"], "pick", [[1, 5], [0, 5], [7, 0]])
        self.assertEqual(got, [5, 7, 0])

    def test_injected_loop_br_if(self):
        result, _ = self._encode("loop_with_br_if")
        got = run_node(result["module"], "loopy", [[0], [5], [100]])
        self.assertEqual(got, [10, 10, 10])

    def test_injected_single_byte_ops(self):
        result, _ = self._encode("single_byte_ops")
        cases = [[3, 4, 1], [0xFFFFFFFF, 1, 0], [0x80000000, 2, 0]]
        got = run_node(result["module"], "ops", cases)
        for (a, b, c), v in zip(cases, got):
            # program: (((a*b) << c) + (a-b)) & 0xFF with i32 wrapping
            exp = (((((a * b) & MASK) << c) & MASK) + ((a - b) & MASK)) & 0xFF
            self.assertEqual(v, exp)

    def test_injected_comparisons(self):
        result, _ = self._encode("comparisons")
        cases = [[1, 1], [1, 2], [2, 1], [0, 0xFFFFFFFF]]
        got = run_node(result["module"], "cmp", cases)
        for (a, b), v in zip(cases, got):
            # unsigned comparisons over u32 bit patterns (0xFFFFFFFF > 0)
            ua, ub = a & MASK, b & MASK
            exp = (int(ua == ub) + int(ua != ub) + int(ua < ub) + int(ua > ub) + int(ua <= ub) + int(ua >= ub)) & MASK
            self.assertEqual(v, exp)

    def test_injected_two_functions_memory_export(self):
        result, _ = self._encode("two_functions")
        got_f = run_node(result["module"], "f", [[5]])
        got_m = run_node(result["module"], "memory", [[5]])
        self.assertEqual(got_f, [15])
        self.assertEqual(got_m, [5])
        self.assertIn(b"$memory", result["module"])
        self.assertEqual(result["n_funcs"], 2)


    def test_injected_local_count_uleb_boundary(self):
        # 127/128 additional locals: locals group count ULEB boundary.
        for extra in (0, 1, 126, 127, 128, 300):
            plan = {"functions": [{
                "name": "loc", "param_count": 1, "param_names": ["x"], "local_count": 1 + extra,
                "instructions": [_I(0x20, 0), _I(0x0B)],
            }]}
            result = control_wasm.encode_plan_gpu(plan, engine=get_engine(RULES))
            self.assertEqual(result["status"], "ok")
            expected = wasm_wgsl.ctrl_reference_module(plan)
            self.assertEqual(result["module"], expected, f"extra={extra}")
            ok, msg = validate_wasm(result["module"])
            self.assertTrue(ok, msg)
            self.assertEqual(run_node(result["module"], "loc", [[9]]), [9])

    def test_injected_long_body_and_export_boundaries(self):
        # A long body (>127 bytes -> 2-byte ULEB body length, code payload ULEB
        # and large offsets) plus a long export name (>127 bytes).
        n = 300
        instrs = [_I(0x41, 0)] + [_I(0x41, 1), _I(0x6A)] * n + [_I(0x0B)]
        name = "f_" + "a" * 130
        plan = {"functions": [{
            "name": name, "param_count": 1, "param_names": ["x"], "local_count": 1,
            "instructions": instrs,
        }]}
        result = control_wasm.encode_plan_gpu(plan, engine=get_engine(RULES))
        self.assertEqual(result["status"], "ok")
        expected = wasm_wgsl.ctrl_reference_module(plan)
        self.assertEqual(result["module"], expected)
        ok, msg = validate_wasm(result["module"])
        self.assertTrue(ok, msg)
        self.assertEqual(run_node(result["module"], name, [[0]]), [n])

    def test_injected_many_functions_memory_export(self):
        funcs = []
        for f in range(70):
            name = "memory" if f == 3 else f"g{f}"
            funcs.append({
                "name": name, "param_count": 1, "param_names": ["x"], "local_count": 1,
                "instructions": [_I(0x20, 0), _I(0x41, f), _I(0x6A), _I(0x0B)],
            })
        plan = {"functions": funcs}
        result = control_wasm.encode_plan_gpu(plan, engine=get_engine(RULES))
        self.assertEqual(result["status"], "ok")
        expected = wasm_wgsl.ctrl_reference_module(plan)
        self.assertEqual(result["module"], expected)
        ok, msg = validate_wasm(result["module"])
        self.assertTrue(ok, msg)
        self.assertEqual(run_node(result["module"], "g69", [[1]]), [70])
        self.assertEqual(run_node(result["module"], "memory", [[1]]), [4])


def wasm_wgsl_ref(plan: dict) -> bytes:
    return wasm_wgsl.ctrl_reference_module(plan)


def _frontend_available() -> bool:
    try:
        from gpu.compiler.engine import control_ir  # noqa: F401
        return True
    except Exception:
        return False


HAS_FRONTEND = _frontend_available()


@unittest.skipUnless(HAS_GPU and HAS_FRONTEND, "real GPU adapter and GPU control frontend are required")
class TestControlEndToEnd(unittest.TestCase):
    """Real unmodified mul32 from language/v1.fool, raw source -> Wasm."""

    def test_mul32_unmodified_end_to_end(self):
        src = extract_mul32()
        plan = control_wasm.wasm_plan_control(src, RULES)
        self.assertEqual(plan["status"], "ok")
        module = plan["module"]
        # independent CPU reference bytes
        ref_plan = control_wasm.control_ir(src, RULES)
        expected = wasm_wgsl.ctrl_reference_module(ref_plan)
        self.assertEqual(module, expected)
        self.assertEqual(plan["module_sha256"], hashlib.sha256(expected).hexdigest())
        ok, msg = validate_wasm(module)
        self.assertTrue(ok, msg)
        pairs = mul32_pairs()
        got = run_node(module, "mul32", pairs)
        for (a, b), v in zip(pairs, got):
            self.assertEqual(v, (a * b) & MASK, (a, b))
        # work split
        self.assertTrue(plan["gpu_computed_work"])
        self.assertFalse(plan["cpu_computed_work"])
        self.assertGreater(plan["dispatches"], 0)
        self.assertEqual(module, control_wasm.wasm_module_control(src, RULES))


if __name__ == "__main__":
    unittest.main()
