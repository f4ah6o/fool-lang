"""End-to-end tests for the GPU Wasm backend: postorder -> bytes -> module.

Covered here (on the real wgpu/Metal adapter of this machine):

* instruction byte emission on the GPU: i32.const opcode + SLEB128
  continuation bytes at every width boundary, local.get + ULEB128 index 0,
  i32.add / i32.mul single opcode bytes;
* operand order: add/mul commute in value, so order is verified structurally
  (postorder prefix slots and exact byte streams) and by module bytes for
  operand-swapped and differently-parenthesised sources;
* module bytes written entirely by the GPU (instructions + frame) and only
  read back by the host, compared with
  (a) ``targets.wasm.emit_wasm`` for single functions and (b) an independent
  test-local multi-function module builder using ``targets.wasm`` LEB
  encoders and section framing; every module is validated and executed by
  Node's V8 WebAssembly engine;
* deterministic postorder agreement with ``targets.flat_ir.lower_function``;
* many functions crossing the 64-invocation workgroup boundary and the
  reverse-invocation audit for all new kernels;
* the GPU-free CPU reference path (``wasm_wgsl.reference_module`` and
  ``python -m gpu.compiler.wasm_wgsl``) including an import-blocking check
  that wgpu/numpy are not needed for it.

Expected values are independent of the GPU implementation: LEB encoders and
module framing come from ``targets.wasm`` / the test-local builder and the
CPU frontend is the reference IR.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from gpu.compiler import analyze, wasm_wgsl
from gpu.compiler.engine import wasm_module, wasm_plan
from .common import RULES, RULES_SWAPPED, arg, fn, lit

from targets import flat_ir as flat
from targets.ir import ADD, MUL, U32, eval_ir
from targets.wasm import OP_ADD, OP_END, OP_MUL, emit_wasm, sleb, uleb

ROOT = Path(__file__).resolve().parents[3]
MASK = 2**32 - 1
I32_CONST = 0x41
LOCAL_GET = 0x20
STATE_LOWERED = 1

try:
    from frontend import analyze as cpu_analyze
except Exception:  # pragma: no cover - frontend may be unavailable
    cpu_analyze = None


# ---------------------------------------------------------------------------
# Independent helpers (Node execution, CPU reference module builder)
# ---------------------------------------------------------------------------


def _node() -> str:
    found = os.environ.get("FOOL_NODE") or shutil.which("node")
    if not found:  # pragma: no cover - environment dependent
        raise unittest.SkipTest("Node.js is required for module execution tests")
    return found


_NODE_RUNNER = """
const fs = require('fs');
const [wasmPath, callsJson] = process.argv.slice(1);
try {
  const bytes = fs.readFileSync(wasmPath);
  if (!WebAssembly.validate(bytes)) { throw new Error('WebAssembly.validate rejected the module'); }
  const inst = new WebAssembly.Instance(new WebAssembly.Module(bytes));
  const calls = JSON.parse(callsJson);
  const out = {};
  for (const [name, xs] of Object.entries(calls)) {
    const f = inst.exports[name];
    if (typeof f !== 'function') { throw new Error('export ' + name + ' is not a function'); }
    out[name] = xs.map((x) => f(x) >>> 0);
  }
  process.stdout.write(JSON.stringify({ ok: true, results: out }));
} catch (err) {
  process.stdout.write(JSON.stringify({ ok: false, error: String(err && err.message ? err.message : err) }));
  process.exitCode = 1;
}
"""


def run_module(module: bytes, calls: dict[str, list[int]]) -> dict[str, list[int]]:
    """Validate and execute a Wasm module with Node/V8; returns export results."""
    node = _node()
    with tempfile.TemporaryDirectory(prefix="fool-gpu-wasm-") as tmp:
        path = Path(tmp) / "module.wasm"
        path.write_bytes(module)
        proc = subprocess.run(
            [node, "-e", _NODE_RUNNER, str(path), json.dumps(calls)],
            capture_output=True, text=True, timeout=120,
        )
    if proc.returncode != 0:
        raise AssertionError(f"node failed: {proc.stderr or proc.stdout}")
    reply = json.loads(proc.stdout)
    if not reply.get("ok"):
        raise AssertionError(f"module rejected or trapped: {reply.get('error')}")
    return {name: [int(v) for v in values] for name, values in reply["results"].items()}


def independent_module(functions_ir: list[dict]) -> bytes:
    """Test-local CPU reference module builder using targets.wasm LEB encoders.

    Independent of both ``targets.wasm.emit_wasm`` (single-function only) and
    ``wasm_wgsl.assemble_module`` (the CPU reference framing; the real-GPU
    path writes the module with the ``wasm_frame_*`` kernels).
    """
    def section(sid: int, payload: bytes) -> bytes:
        return bytes([sid]) + uleb(len(payload)) + payload

    def vec(items: list[bytes]) -> bytes:
        return uleb(len(items)) + b"".join(items)

    def name(text: str) -> bytes:
        raw = text.encode("utf-8")
        return uleb(len(raw)) + raw

    bodies: list[bytes] = []
    names: list[str] = []
    for fn_ir in functions_ir:
        names.append(fn_ir["name"])
        body = bytearray([0x00])  # no locals beyond the parameter
        stack = [(fn_ir["body"], False)]
        while stack:
            e, expanded = stack.pop()
            if isinstance(e, list) and e and isinstance(e[0], str):
                if e[0] == "lit":
                    v = e[2]
                    body.append(I32_CONST)
                    body += sleb(v if v < 2**31 else v - 2**32)
                elif e[0] == "arg":
                    body.append(LOCAL_GET)
                    body += uleb(e[2])
                else:  # pragma: no cover
                    raise AssertionError(e)
            else:
                if not expanded:
                    stack.append((e, True))
                    stack.append((e[3], False))
                    stack.append((e[2], False))
                    continue
                body.append(OP_ADD if e[0] == 1 else OP_MUL)
        body.append(OP_END)
        bodies.append(uleb(len(body)) + bytes(body))
    type_sec = section(1, vec([b"\x60" + vec([bytes([0x7F])]) + vec([bytes([0x7F])])]))
    func_sec = section(3, vec([uleb(0) for _ in names]))
    mem_sec = section(5, vec([b"\x00" + uleb(1)]))
    mem_name = "$memory" if "memory" in names else "memory"
    exports = [name(n) + b"\x00" + uleb(i) for i, n in enumerate(names)]
    exports.append(name(mem_name) + b"\x02" + uleb(0))
    export_sec = section(7, vec(exports))
    code_sec = section(10, vec(bodies))
    return b"\x00asm\x01\x00\x00\x00" + type_sec + func_sec + mem_sec + export_sec + code_sec


def cpu_ir(src: str, rules=RULES) -> list[dict]:
    if cpu_analyze is None:  # pragma: no cover - environment dependent
        raise unittest.SkipTest("CPU frontend not ready")
    result = cpu_analyze(src, rules)
    errors = [d for d in result["diagnostics"] if d.get("severity") == "error"]
    if errors:
        raise AssertionError(f"CPU frontend rejected test source: {errors} for {src!r}")
    return result["ir"]


def random_source(rng: random.Random, name: str = "f") -> str:
    def expr(depth: int) -> str:
        if depth <= 0 or rng.random() < 0.3:
            if rng.random() < 0.5:
                return "x"
            edge = rng.random() < 0.65
            if edge:
                return str(rng.choice([0, 1, 63, 64, 127, 128, 255, 256, 16383, 16384, 2**21 - 1, 2**21,
                                       2**28 - 1, 2**28, 2**31 - 1, 2**31, 2**32 - 2, MASK]))
            return str(rng.randrange(2**32))
        op = rng.choice(["+", "*"])
        left, right = expr(depth - 1), expr(depth - 1)
        return f"({left}{op}{right})"

    return fn(expr(rng.randint(1, 5)), name)


def instr_bytes(plan: dict, f: int = 0) -> bytes:
    return b"".join(ins["bytes"] for ins in plan["functions"][f]["instructions"])


def cpu_prefix(body) -> list[tuple]:
    """Prefix-order node descriptors (kind, sem, type, value) of a CPU IR body."""
    out: list[tuple] = []
    stack = [body]
    while stack:
        e = stack.pop()
        if e[0] == "lit":
            out.append(("lit", 0, e[1], e[2]))
        elif e[0] == "arg":
            out.append(("arg", 0, e[1], e[2]))
        else:
            out.append(("op", e[0], e[1], 0))
            stack.append(e[3])
            stack.append(e[2])
    return out


# ---------------------------------------------------------------------------
# GPU byte emission: SLEB / ULEB / opcode bytes
# ---------------------------------------------------------------------------


class TestGpuByteEmission(unittest.TestCase):
    def test_B01_sleb_continuation_bytes_at_every_width_boundary(self):
        values = [
            0, 1, 63, 64, 127, 128, 255, 256, 16383, 16384,
            2**21 - 1, 2**21, 2**28 - 1, 2**28,
            2**31 - 1, 2**31, 2**31 + 1, 2**32 - 2, MASK,
        ]
        inputs = [0, 1, 12345, 2**31, MASK]
        for v in values:
            with self.subTest(value=v):
                plan = wasm_plan(fn(str(v)), RULES)
                self.assertEqual(plan["status"], "ok")
                signed = v if v < 2**31 else v - 2**32
                expected = bytes([I32_CONST]) + sleb(signed)
                self.assertEqual(instr_bytes(plan), expected)
                ins = plan["functions"][0]["instructions"]
                self.assertEqual(ins[0]["bytes"], expected)
                self.assertEqual(ins[0]["length"], len(expected))
                self.assertEqual(ins[0]["offset"], 0)
                self.assertEqual(plan["total_bytes"], len(expected))
                ref = {"name": "f", "param": "x", "body": lit(v)}
                self.assertEqual(plan["module"], emit_wasm(ref))
                self.assertEqual(plan["module"], independent_module([ref]))
                self.assertEqual(plan["module_sha256"], hashlib.sha256(plan["module"]).hexdigest())
                # Node/V8 validates and runs the GPU-built module.
                got = run_module(plan["module"], {"f": inputs})["f"]
                self.assertEqual(got, [v] * len(inputs))

    def test_B02_uleb_reference_boundaries_and_gpu_local_get_index_zero(self):
        values = [0, 1, 63, 64, 127, 128, 255, 256, 16383, 16384, 2**21 - 1, 2**21,
                  2**28 - 1, 2**28, 2**31 - 1, 2**31, 2**32 - 2, MASK]
        for v in values:
            signed = v if v < 2**31 else v - 2**32
            self.assertEqual(wasm_wgsl.sleb32(v), sleb(signed), v)
            self.assertEqual(wasm_wgsl.uleb32(v), uleb(v), v)
            self.assertEqual(wasm_wgsl.encode_instruction(OP_ADD), bytes([OP_ADD]))
            self.assertEqual(wasm_wgsl.encode_instruction(OP_MUL), bytes([OP_MUL]))
            self.assertEqual(wasm_wgsl.encode_instruction(I32_CONST, v), bytes([I32_CONST]) + sleb(signed))
            self.assertEqual(wasm_wgsl.encode_instruction(LOCAL_GET, v), bytes([LOCAL_GET]) + uleb(v))
        for bad in (-1, 2**32, True, 1.0, "1"):
            with self.assertRaises(ValueError):
                wasm_wgsl.uleb32(bad)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                wasm_wgsl.sleb32(bad)  # type: ignore[arg-type]
        # GPU local.get: the contract-1.0 subset has exactly one parameter, so
        # argument index 0 is the only ULEB index reachable from source.  Its
        # continuation bytes beyond the first byte are therefore exercised by
        # the CPU reference above, not by a GPU source test.
        plan = wasm_plan(fn("x"), RULES)
        self.assertEqual(instr_bytes(plan), bytes([LOCAL_GET, 0x00]))
        self.assertEqual(plan["functions"][0]["instructions"][0]["bytes"], b"\x20\x00")
        self.assertEqual(plan["module"], emit_wasm({"name": "f", "param": "x", "body": arg(0)}))
        self.assertEqual(run_module(plan["module"], {"f": [0, 7, MASK]})["f"], [0, 7, MASK])


# ---------------------------------------------------------------------------
# Operand order: structural, exact bytes, module bytes, execution
# ---------------------------------------------------------------------------


class TestGpuOperandOrder(unittest.TestCase):
    def test_B03_non_commutative_layout_and_exact_byte_streams(self):
        # 4294967295 + x vs x + 4294967295: same value, different byte order.
        left_lit = wasm_plan(fn("4294967295+x"), RULES)
        right_lit = wasm_plan(fn("x+4294967295"), RULES)
        self.assertEqual(instr_bytes(left_lit), bytes([I32_CONST, 0x7F, LOCAL_GET, 0x00, OP_ADD]))
        self.assertEqual(instr_bytes(right_lit), bytes([LOCAL_GET, 0x00, I32_CONST, 0x7F, OP_ADD]))
        self.assertEqual(left_lit["functions"][0]["postorder_slots"], [1, 2, 0])
        self.assertEqual(right_lit["functions"][0]["postorder_slots"], [1, 2, 0])
        # The prefix slots are the same, but the node kinds at those slots are
        # swapped; the GPU byte streams and modules differ accordingly.
        self.assertEqual([i["opcode"] for i in left_lit["functions"][0]["instructions"]], [I32_CONST, LOCAL_GET, OP_ADD])
        self.assertEqual([i["opcode"] for i in right_lit["functions"][0]["instructions"]], [LOCAL_GET, I32_CONST, OP_ADD])
        self.assertNotEqual(left_lit["module"], right_lit["module"])
        xs = [0, 1, 5, 2**31, MASK]
        want = [(x + MASK) & MASK for x in xs]
        self.assertEqual(run_module(left_lit["module"], {"f": xs})["f"], want)
        self.assertEqual(run_module(right_lit["module"], {"f": xs})["f"], want)
        self.assertEqual(left_lit["module"], independent_module(cpu_ir(fn("4294967295+x"))))
        self.assertEqual(right_lit["module"], independent_module(cpu_ir(fn("x+4294967295"))))

        # Precedence and parentheses produce different postorder byte streams.
        a = wasm_plan(fn("1+x*2"), RULES)
        b = wasm_plan(fn("(1+x)*2"), RULES)
        self.assertEqual(instr_bytes(a), bytes([I32_CONST, 0x01, LOCAL_GET, 0x00, I32_CONST, 0x02, OP_MUL, OP_ADD]))
        self.assertEqual(instr_bytes(b), bytes([I32_CONST, 0x01, LOCAL_GET, 0x00, OP_ADD, I32_CONST, 0x02, OP_MUL]))
        self.assertNotEqual(a["module"], b["module"])
        self.assertEqual(run_module(a["module"], {"f": [0, 3, 10]})["f"], [1, 7, 21])
        self.assertEqual(run_module(b["module"], {"f": [0, 3, 10]})["f"], [2, 8, 22])

        # Left-deep x*2+1 vs right-deep 1+2*x: operands are reordered in bytes.
        c = wasm_plan(fn("x*2+1"), RULES)
        d = wasm_plan(fn("1+2*x"), RULES)
        self.assertEqual(instr_bytes(c), bytes([LOCAL_GET, 0x00, I32_CONST, 0x02, OP_MUL, I32_CONST, 0x01, OP_ADD]))
        self.assertEqual(instr_bytes(d), bytes([I32_CONST, 0x01, I32_CONST, 0x02, LOCAL_GET, 0x00, OP_MUL, OP_ADD]))
        self.assertNotEqual(c["module"], d["module"])
        for x in (0, 1, 9, MASK):
            self.assertEqual(run_module(c["module"], {"f": [x]})["f"], [(x * 2 + 1) & MASK])
            self.assertEqual(run_module(d["module"], {"f": [x]})["f"], [(x * 2 + 1) & MASK])

    def test_B04_rules_drive_opcode_bytes_and_semantic_swap(self):
        # RULES_SWAPPED: '*' -> semantic 1 (i32.add 0x6A), '+' -> semantic 2
        # (i32.mul 0x6C).  Bytes must follow semantic IDs, not source symbols.
        add_sem = wasm_plan(fn("x*2"), RULES_SWAPPED)
        self.assertEqual(instr_bytes(add_sem), bytes([LOCAL_GET, 0x00, I32_CONST, 0x02, OP_ADD]))
        mul_sem = wasm_plan(fn("x+2"), RULES_SWAPPED)
        self.assertEqual(instr_bytes(mul_sem), bytes([LOCAL_GET, 0x00, I32_CONST, 0x02, OP_MUL]))
        self.assertEqual(add_sem["module"], emit_wasm({"name": "f", "param": "x", "body": [1, 1, arg(0), lit(2)]}))
        self.assertEqual(mul_sem["module"], emit_wasm({"name": "f", "param": "x", "body": [2, 1, arg(0), lit(2)]}))
        self.assertEqual(run_module(add_sem["module"], {"f": [3, 5]})["f"], [5, 7])
        self.assertEqual(run_module(mul_sem["module"], {"f": [3, 5]})["f"], [6, 10])


# ---------------------------------------------------------------------------
# CPU reference agreement, random expressions, multi-function modules
# ---------------------------------------------------------------------------


class TestGpuModuleAgreement(unittest.TestCase):
    def test_B05_random_expressions_match_cpu_module_and_node_execution(self):
        rng = random.Random(20261223)
        xs = [0, 1, 2, 3, 7, 255, 65536, 2**31, MASK, 0xDEADBEEF]
        for index in range(18):
            src = random_source(rng)
            with self.subTest(index=index, src=src):
                cpu = cpu_ir(src)
                self.assertEqual(len(cpu), 1)
                plan = wasm_plan(src, RULES)
                self.assertEqual(plan["status"], "ok")
                self.assertIs(plan["bytes_emitted"], True)
                self.assertIs(plan["module_framed"], True)
                ref_module = emit_wasm(cpu[0])
                self.assertEqual(plan["module"], ref_module)
                self.assertEqual(plan["module"], independent_module(cpu))
                self.assertEqual(plan["module"], wasm_wgsl.reference_module_from_ir(cpu))
                self.assertEqual(plan["module_size"], len(ref_module))
                self.assertEqual(plan["module_sha256"], hashlib.sha256(ref_module).hexdigest())
                want = [eval_ir(cpu[0], x) for x in xs]
                self.assertEqual(run_module(plan["module"], {"f": xs})["f"], want)
                # The CPU-only runner produces the same bytes from source.
                self.assertEqual(wasm_wgsl.reference_module(src, RULES), ref_module)

    def test_B06_multi_function_module_bytes_and_execution(self):
        src = " ".join([
            fn("1+x*2", "a"),
            fn("4294967295", "b"),
            fn("(x+1)*(x+2)", "c"),
            fn("x*x+3*x+7", "poly"),
            fn("0", "zero"),
            fn("x", "id"),
        ])
        cpu = cpu_ir(src)
        plan = wasm_plan(src, RULES)
        self.assertEqual(plan["status"], "ok")
        expected = independent_module(cpu)
        self.assertEqual(plan["module"], expected)
        self.assertEqual(plan["module"], wasm_wgsl.reference_module_from_ir(cpu))
        self.assertEqual(plan["module_size"], len(expected))
        xs = [0, 1, 3, 7, 2**31, MASK, 0xDEADBEEF]
        calls = {fn_ir["name"]: xs for fn_ir in cpu}
        got = run_module(plan["module"], calls)
        for fn_ir in cpu:
            self.assertEqual(got[fn_ir["name"]], [eval_ir(fn_ir, x) for x in xs], fn_ir["name"])
        # Exports include every function plus the linear memory object.
        node = _node()
        with tempfile.TemporaryDirectory(prefix="fool-gpu-exports-") as tmp:
            path = Path(tmp) / "module.wasm"
            path.write_bytes(plan["module"])
            script = (
                "const fs=require('fs');const b=fs.readFileSync(process.argv[1]);"
                "const i=new WebAssembly.Instance(new WebAssembly.Module(b));"
                "console.log(JSON.stringify(Object.keys(i.exports).map(k=>[k,typeof i.exports[k]])));"
            )
            proc = subprocess.run([node, "-e", script, str(path)], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        exports = dict(json.loads(proc.stdout))
        for fn_ir in cpu:
            self.assertEqual(exports[fn_ir["name"]], "function")
        self.assertEqual(exports["memory"], "object")
        # Independent module builder and the GPU framing agree on memory
        # export naming when a function is called "memory".
        src_mem = fn("x+1", "memory") + " " + fn("x*3", "f")
        cpu_mem = cpu_ir(src_mem)
        plan_mem = wasm_plan(src_mem, RULES)
        self.assertEqual(plan_mem["module"], independent_module(cpu_mem))
        node = _node()
        with tempfile.TemporaryDirectory(prefix="fool-gpu-exports-") as tmp:
            path = Path(tmp) / "module.wasm"
            path.write_bytes(plan_mem["module"])
            script = (
                "const fs=require('fs');const b=fs.readFileSync(process.argv[1]);"
                "const i=new WebAssembly.Instance(new WebAssembly.Module(b));"
                "console.log(JSON.stringify(Object.keys(i.exports).map(k=>[k,typeof i.exports[k]])));"
            )
            proc = subprocess.run([node, "-e", script, str(path)], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        exports_mem = dict(json.loads(proc.stdout))
        self.assertEqual(exports_mem, {"memory": "function", "$memory": "object", "f": "function"})
        got_mem = run_module(plan_mem["module"], {"memory": [0, 4, MASK], "f": [0, 4, MASK]})
        self.assertEqual(got_mem["memory"], [1, 5, 0])
        self.assertEqual(got_mem["f"], [0, 12, (MASK * 3) & MASK])

    def test_B07_many_functions_crossing_workgroup_boundary_and_reverse(self):
        # 65 functions: function-level kernels (place/totals) have one surplus
        # invocation past the 64-invocation workgroup; slot-level kernels see
        # a token count far beyond 64.
        bodies = []
        for i in range(65):
            if i % 5 == 0:
                body = f"{i}+x*{i + 1}"
            elif i % 5 == 1:
                body = f"(x+{i})*({i + 2})"
            elif i % 5 == 2:
                body = "4294967295" if i % 2 else str(2**31 + i)
            elif i % 5 == 3:
                body = "x"
            else:
                body = f"x*x+{i}*x+{i + 7}"
            bodies.append(fn(body, f"f{i}"))
        src = " ".join(bodies)
        cpu = cpu_ir(src)
        self.assertEqual(len(cpu), 65)
        plan = wasm_plan(src, RULES)
        self.assertEqual(plan["status"], "ok")
        self.assertEqual(len(plan["functions"]), 65)
        self.assertEqual(plan["functions"][64]["name"], "f64")
        expected = independent_module(cpu)
        self.assertEqual(plan["module"], expected)
        self.assertEqual(plan["module"], wasm_wgsl.reference_module_from_ir(cpu))
        self.assertEqual(sum(f["body_size"] for f in plan["functions"]), plan["total_bytes"])
        running = 0
        for f in plan["functions"]:
            self.assertEqual(f["byte_base"], running)
            running += f["body_size"]
            for ins in f["instructions"]:
                self.assertEqual(ins["state"], STATE_LOWERED)
        xs = [0, 1, 5, 2**31, MASK]
        calls = {fn_ir["name"]: xs for fn_ir in cpu}
        got = run_module(plan["module"], calls)
        for fn_ir in cpu:
            self.assertEqual(got[fn_ir["name"]], [eval_ir(fn_ir, x) for x in xs], fn_ir["name"])
        # Reverse invocation mapping for every new kernel: equal output.
        rev = wasm_plan(src, RULES, reverse_functions=True)
        for key in ("status", "functions", "total_bytes", "module", "module_size", "module_sha256",
                    "bytes_emitted", "module_framed", "lowering_order", "order"):
            self.assertEqual(rev[key], plan[key], key)
        self.assertIs(rev["reverse_functions"], True)


# ---------------------------------------------------------------------------
# Determinism, Flat IR agreement, honest CPU/GPU split
# ---------------------------------------------------------------------------


class TestGpuPostorderAndFlatIr(unittest.TestCase):
    def test_B08_gpu_postorder_equals_flat_ir_and_is_deterministic(self):
        sources = [
            fn("1+x*2"),
            fn("(1+x)*2"),
            fn("4294967295+x"),
            fn("x+4294967295"),
            fn("x*2+1"),
            fn("1+2*x"),
            fn("((x+1)*(x+2))+((x*3)+7)"),
            fn("+".join(["x"] * 40)),
        ]
        for src in sources:
            with self.subTest(src=src[:50]):
                cpu = cpu_ir(src)
                self.assertEqual(len(cpu), 1)
                flat_fn = flat.lower_function(cpu[0])
                plan = wasm_plan(src, RULES)
                self.assertEqual(plan["status"], "ok")
                self.assertEqual(plan["lowering_order"], "postorder")
                self.assertEqual(plan["order"], "left-right-root")
                prefix = cpu_prefix(cpu[0]["body"])
                self.assertEqual(len(prefix), len(flat_fn.nodes))
                postorder = plan["functions"][0]["postorder_slots"]
                self.assertEqual(sorted(postorder), list(range(len(prefix))))
                # GPU postorder node sequence (prefix slots resolved against the
                # CPU prefix IR) equals the canonical flat IR node table.
                gpu_nodes = [
                    (prefix[slot][0], prefix[slot][1], prefix[slot][2], prefix[slot][3])
                    for slot in postorder
                ]
                flat_nodes = [(n.kind, n.sem, n.type, n.value) for n in flat_fn.nodes]
                self.assertEqual(gpu_nodes, flat_nodes)
                # The root is the last postorder instruction (prefix slot 0).
                self.assertEqual(postorder[-1], 0)
                # Deterministic: a second run gives identical plan and bytes.
                again = wasm_plan(src, RULES)
                self.assertEqual(again["functions"], plan["functions"])
                self.assertEqual(again["module"], plan["module"])
                self.assertEqual(again["module_sha256"], plan["module_sha256"])
                # Every instruction's GPU bytes are the reference encoding of
                # its opcode/imm, and the module executes to the flat IR value.
                expected_expr = b"".join(
                    wasm_wgsl.encode_instruction(ins["opcode"], ins["imm"])
                    for ins in plan["functions"][0]["instructions"]
                )
                self.assertEqual(instr_bytes(plan), expected_expr)
                xs = [0, 1, 3, 2**31, MASK]
                got = run_module(plan["module"], {"f": xs})["f"]
                self.assertEqual(got, [flat.eval_flat(flat_fn, x) for x in xs])

    def test_B09_plan_reports_gpu_and_cpu_split_honestly(self):
        plan = wasm_plan(fn("1+x*2"), RULES)
        self.assertEqual(plan["status"], "ok")
        self.assertIs(plan["bytes_emitted"], True)
        self.assertIs(plan["module_framed"], True)
        self.assertIsInstance(plan["module"], bytes)
        gpu = " ".join(plan["gpu_computed"])
        cpu = " ".join(plan["cpu_computed"])
        for needle in ("postorder placement", "wasm_lower", "wasm_offsets", "wasm_totals", "wasm_bytes", "SLEB/ULEB"):
            self.assertIn(needle, gpu, needle)
        for needle in ("readback", "framing", "section", "locals", "end"):
            self.assertIn(needle.lower(), cpu.lower(), needle)
        self.assertEqual(plan["adapter"]["backend_type"], "Metal")
        self.assertEqual(plan["adapter"]["device"], "Apple M4")
        self.assertEqual(plan["dispatches"], 5 + 5)  # lowering only: T=17 -> scan steps 1,2,4,8,16 = 5
        # Module bytes contain the GPU framing around GPU instruction bytes.
        expr = instr_bytes(plan)
        self.assertEqual(expr, b"\x41\x01\x20\x00\x41\x02\x6c\x6a")
        self.assertTrue(plan["module"].endswith(b"\x00" + expr + b"\x0b"))
        self.assertEqual(wasm_module(fn("1+x*2"), RULES), plan["module"])
        for bad_src, rules in ((fn("x-1"), {"ops": [[43, 10, 0, 1], [42, 20, 0, 2], [45, 5, 0, 3]],
                                           "types": [[1, 1, 1, 1], [2, 1, 1, 1], [3, 1, 1, 1]]}),
                               ("fn f(x:u32)->u32{return y}", RULES),
                               ("   ", RULES)):
            with self.assertRaises(ValueError):
                wasm_module(bad_src, rules)


# ---------------------------------------------------------------------------
# GPU-free CPU reference path and reproducible runner
# ---------------------------------------------------------------------------


class TestCpuReferenceRunner(unittest.TestCase):
    def test_B10_runner_module_bytes_and_gpu_free_import(self):
        src = fn("(x+1)*(x+2)+4294967295")
        expected = wasm_plan(src, RULES)["module"]
        # 1. python -m gpu.compiler.wasm_wgsl SOURCE -> module bytes on stdout.
        proc = subprocess.run(
            [sys.executable, "-m", "gpu.compiler.wasm_wgsl", src],
            cwd=ROOT, capture_output=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertEqual(proc.stdout, expected)
        self.assertIn(b"cpu-reference module", proc.stderr)
        # 2. --out writes the same bytes to a file and leaves stdout empty.
        with tempfile.TemporaryDirectory(prefix="fool-runner-") as tmp:
            out = Path(tmp) / "out.wasm"
            proc = subprocess.run(
                [sys.executable, "-m", "gpu.compiler.wasm_wgsl", "--out", str(out), src],
                cwd=ROOT, capture_output=True, timeout=120,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
            self.assertEqual(proc.stdout, b"")
            self.assertEqual(out.read_bytes(), expected)
        # 3. Source from stdin is also accepted.
        proc = subprocess.run(
            [sys.executable, "-m", "gpu.compiler.wasm_wgsl"],
            cwd=ROOT, input=src.encode("utf-8"), capture_output=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertEqual(proc.stdout, expected)
        # 4. Invalid source: non-zero exit and a diagnostic on stderr, no bytes.
        proc = subprocess.run(
            [sys.executable, "-m", "gpu.compiler.wasm_wgsl", "fn f(x:u32)->u32{return y}"],
            cwd=ROOT, capture_output=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, b"")
        self.assertIn(b"error:", proc.stderr)
        # 5. The CPU path imports and runs with wgpu and numpy blocked: the
        # package import must not require the GPU engine.
        script = "\n".join([
            "import sys",
            "class _Block:",
            "    def find_spec(self, fullname, path=None, target=None):",
            "        if fullname.split('.')[0] in ('wgpu', 'numpy'):",
            "            raise ImportError('blocked ' + fullname)",
            "sys.meta_path.insert(0, _Block())",
            "from gpu.compiler import wasm_wgsl, GPUUnavailableError",
            "m = wasm_wgsl.reference_module(%r)" % src,
            "import hashlib",
            "print(hashlib.sha256(m).hexdigest())",
            "try:",
            "    wasm_wgsl  # CPU reference imported without engine",
            "except Exception as exc:",
            "    raise SystemExit('unexpected ' + str(exc))",
        ])
        proc = subprocess.run([sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.strip(), hashlib.sha256(expected).hexdigest())
        # 6. The package's guarded GPU API raises GPUUnavailableError when the
        # engine cannot be imported, instead of failing at import time.
        script2 = "\n".join([
            "import sys",
            "class _Block:",
            "    def find_spec(self, fullname, path=None, target=None):",
            "        if fullname.split('.')[0] in ('wgpu', 'numpy'):",
            "            raise ImportError('blocked ' + fullname)",
            "sys.meta_path.insert(0, _Block())",
            "import gpu.compiler as gc",
            "try:",
            "    gc.wasm_plan('fn f(x:u32)->u32{return x}', {'ops': [[43, 10, 0, 1]], 'types': [[1, 1, 1, 1]]})",
            "except gc.GPUUnavailableError:",
            "    print('GPUUnavailableError')",
        ])
        proc = subprocess.run([sys.executable, "-c", script2], cwd=ROOT, capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.strip(), "GPUUnavailableError")


if __name__ == "__main__":
    unittest.main()
