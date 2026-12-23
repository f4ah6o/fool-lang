"""Focused real-Wasm tests for the Draft 11 ABI v2 (docs/DRAFT11-ABI.md).

The tests instantiate the real compiler Wasm built by Seed C0 from the
current driver and call its exported functions directly through Node's
WebAssembly engine (the Node script below only allocates, copies bytes and
reads memory; it performs no language processing).  Nothing here allocates a
source as large as ``MAX_SOURCE_BYTES``: over-limit and sentinel cases pass
lengths only.

Run from the repository root:

    python3 -m unittest bootstrap.tests.test_draft11_abi -v
    python3 bootstrap/tests/test_draft11_abi.py -v

Set ``FOOL_ABI11_WASM`` to a prebuilt compiler Wasm to skip the C0 build.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bootstrap  # noqa: E402
from bootstrap import abi  # noqa: E402
from seed import wasm as seed_wasm  # noqa: E402

MAX = 4194304
SENTINEL = 0xFFFFFFFF
U32 = 0xFFFFFFFF
PROBE = "fn f(x:u32)->u32{return 1+x*2}"
ZERO_CALLEE = "fn one()->u32{return 1} fn main(x:u32)->u32{return x+one()}"
ARRAY_PROBE = "fn f(t: [u32], x: u32) -> u32 { return t[x] }"
IF_PROBE = "fn f(x: u32) -> u32 { if x == 0 { return 1 } else { return 2 } }"
LOOP_PROBE = "fn f(x: u32) -> u32 { let s: u32 = 0 for i in 0..x { s = s + i } return s }"
MULTI = "fn f(x: u32) -> u32 { return x + 1 }\nfn g(x: u32) -> u32 { return x + 2 }"

# The generic real-Wasm driver (no compiler logic).  Reads one JSON request on
# stdin and prints one JSON response.
_NODE_DRIVER = r"""
const fs = require('node:fs');
function hex(b){return Buffer.from(b).toString('hex')}
function main(){
  const req = JSON.parse(fs.readFileSync(0,'utf8'));
  const inst = new WebAssembly.Instance(new WebAssembly.Module(Buffer.from(req.wasm,'base64')), {});
  const ex = inst.exports, mem = ex.memory;
  const u32 = (v)=>v>>>0;
  const view = ()=>new Uint8Array(mem.buffer);
  const dv = ()=>new DataView(mem.buffer);
  const pages = ()=>mem.buffer.byteLength/65536;
  function ensure(n){const need=Math.ceil(n/65536); if(need>pages()) mem.grow(need-pages());}
  function srcBytes(s){ if(s.b64!==undefined) return Buffer.from(s.b64,'base64'); return Buffer.from(s.text,'utf8'); }
  function call(name,args){ try{ return {ok:true,value:u32(ex[name](...args.map(u32)))} }catch(e){ return {ok:false,error:String(e&&e.message?e.message:e)} } }
  const out = [];
  for(const st of req.steps){
    const r = {};
    try{
      if(st.op==='size'){ r.values=st.calls.map(c=>{const x=call(c[0],c.slice(1)); if(!x.ok) throw new Error(x.error); return x.value;}); }
      else if(st.op==='call'){ r.result=call(st.name, st.args||[]); }
      else if(st.op==='pages'){ r.pages=pages(); r.bytes=mem.buffer.byteLength; }
      else if(st.op==='load'){ const d=srcBytes(st.source); if(st.minPages) ensure(st.minPages*65536); if(st.addr+d.length>mem.buffer.byteLength) ensure(st.addr+d.length); view().set(d, st.addr); r.length=d.length; r.pages=pages(); }
      else if(st.op==='fill'){ ensure(st.addr+st.length); view().fill(st.byte, st.addr, st.addr+st.length); }
      else if(st.op==='read'){ r.hex=hex(view().slice(st.addr,st.addr+st.length)); }
      else if(st.op==='v2' || st.op==='v1'){
        if(st.minPages) ensure(st.minPages*65536);
        const before={pages:pages(),bytes:mem.buffer.byteLength};
        const res = st.op==='v2'
          ? call('compile_v2',[st.input_ptr,st.input_len,st.workspace_ptr,st.capacity,st.scratch_ptr,st.scratch_len])
          : call('compile',[st.input_ptr,st.input_len,st.workspace_ptr,st.capacity]);
        r.result=res; r.before=before; r.after={pages:pages(),bytes:mem.buffer.byteLength};
        if(res.ok && st.readHeader && st.capacity>=32){
          r.header={len:u32(ex.result_len(st.workspace_ptr)),error:u32(ex.result_error(st.workspace_ptr)),position:u32(ex.result_position(st.workspace_ptr)),status:dv().getUint32(st.workspace_ptr+12,true)};
        }
        if(res.ok && res.value===0){
          const length=u32(ex.result_len(st.workspace_ptr));
          if(length>st.capacity-32) throw new Error('result length exceeds capacity');
          r.binary=hex(view().slice(st.workspace_ptr+32,st.workspace_ptr+32+length));
        }
        if(st.readWorkspace && st.workspace_ptr < 0xFFFF0000) r.workspace=hex(view().slice(st.workspace_ptr,st.workspace_ptr+st.readWorkspace));
        if(st.readScratch && st.scratch_ptr < 0xFFFF0000) r.scratch=hex(view().slice(st.scratch_ptr,st.scratch_ptr+st.readScratch));
      } else throw new Error('unknown op '+st.op);
    }catch(e){ r.hostError=String(e&&e.stack?e.stack:e); }
    out.push(r);
  }
  process.stdout.write(JSON.stringify({ok:true,results:out}));
}
try{ main(); }catch(e){ process.stdout.write(JSON.stringify({ok:false,error:String(e&&e.stack?e.stack:e)})); }
"""


def _run(wasm: bytes, steps: list[dict], timeout: float = 600) -> list[dict]:
    """Run steps against one fresh instance of ``wasm`` and return results."""
    request = {"wasm": base64.b64encode(wasm).decode("ascii"), "steps": steps}
    proc = subprocess.run(
        ["node", "-e", _NODE_DRIVER],
        input=json.dumps(request),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError("node driver failed: %s" % proc.stderr[:800])
    response = json.loads(proc.stdout)
    if not response.get("ok"):
        raise AssertionError("node driver error: %s" % response.get("error"))
    results = response["results"]
    for index, item in enumerate(results):
        if item.get("hostError"):
            raise AssertionError("step %d host error: %s" % (index, item["hostError"]))
        if "result" in item and not item["result"].get("ok"):
            raise AssertionError("step %d trapped: %s" % (index, item["result"].get("error")))
    return results


def _v2_args(src: str, *, scratch: int = 2048, workspace: int = 65536, capacity: int | None = None,
             input_ptr: int = 1024, scratch_len: int | None = None) -> dict:
    data = src.encode("utf-8")
    if capacity is None:
        capacity = 96 + 24 * len(data)
    if scratch_len is None:
        scratch_len = 672 + 386 * len(data)
    return {
        "input_ptr": input_ptr,
        "input_len": len(data),
        "workspace_ptr": workspace,
        "capacity": capacity,
        "scratch_ptr": scratch,
        "scratch_len": scratch_len,
    }


def _v2(wasm: bytes, src: str, **kwargs) -> tuple[dict, dict]:
    args = _v2_args(src, **kwargs)
    steps = [
        {"op": "load", "addr": args["input_ptr"], "source": {"text": src}, "minPages": 3},
        {"op": "v2", "readHeader": True, **args},
    ]
    result = _run(wasm, steps)[1]
    return result, args


class _CompilerCase(unittest.TestCase):
    wasm: bytes

    @classmethod
    def setUpClass(cls) -> None:
        override = os.environ.get("FOOL_ABI11_WASM")
        if override:
            cls.wasm = Path(override).read_bytes()
        else:
            cls.wasm = bootstrap.compiler()

    def test_exports_present_and_no_imports(self) -> None:
        script = (
            "const fs=require('node:fs');const m=new WebAssembly.Module(fs.readFileSync(0));"
            "process.stdout.write(JSON.stringify({imports:WebAssembly.Module.imports(m),"
            "exports:WebAssembly.Module.exports(m)}))"
        )
        proc = subprocess.run(["node", "-e", script], input=self.wasm, capture_output=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        info = json.loads(proc.stdout)
        self.assertEqual(info["imports"], [])
        names = {entry["name"]: entry["kind"] for entry in info["exports"]}
        for name in ("compile", "compile_v2", "scratch_required", "workspace_required",
                     "result_len", "result_error", "result_position", "memory"):
            self.assertEqual(names.get(name), "memory" if name == "memory" else "function", name)

    def test_workspace_and_scratch_required_boundaries(self) -> None:
        lengths = [0, 1, 2, 178956966, 178956967, 178956968, U32, MAX, MAX + 1]
        calls = []
        for n in lengths:
            calls.append(["workspace_required", n])
            calls.append(["scratch_required", n])
        results = _run(self.wasm, [{"op": "size", "calls": calls}])
        values = results[0]["values"]
        for i, n in enumerate(lengths):
            ws, sc = values[2 * i], values[2 * i + 1]
            with self.subTest(length=n):
                if n > MAX:
                    self.assertEqual(ws, SENTINEL)
                    self.assertEqual(sc, SENTINEL)
                    continue
                self.assertEqual(ws, 96 + 24 * n)  # fits u32 for n <= MAX
                need = 672 + 386 * n
                if need <= U32:
                    self.assertEqual(sc, need)
                else:
                    self.assertEqual(sc, SENTINEL)
        # The old u32 wrap-around: 96 + 24*178956967 == 8 mod 2^32; the v2
        # export must never return that wrapped value.
        # 96 + 24*178956967 wraps to 8 in u32; both exports report the
        # sentinel instead.  At 178956966 the scratch bound already exceeds
        # u32, so the u32 export cannot return it exactly and reports the
        # sentinel as well (never a wrapped number).
        self.assertEqual(values[2 * 3], SENTINEL)  # 96+24*178956966 = 0xfffffff0 (overflow sentinel)
        self.assertGreater(672 + 386 * 178956966, U32)
        self.assertEqual(values[2 * 3 + 1], SENTINEL)
        self.assertEqual(values[2 * 4], SENTINEL)  # old wrap value 8 is not returned
        self.assertEqual(values[2 * 4 + 1], SENTINEL)
        self.assertEqual(values[2 * 7], 96 + 24 * MAX)
        self.assertEqual(96 + 24 * MAX, 100663392)
        # 672 + 386*MAX = 1619002016 fits u32 and is returned exactly.
        self.assertEqual(values[2 * 7 + 1], 672 + 386 * MAX)
        self.assertEqual(672 + 386 * MAX, 1619002016)

    def test_legacy_v1_behavior_is_kept(self) -> None:
        data = PROBE.encode("utf-8")
        capacity = 96 + 24 * len(data)
        steps = [
            {"op": "load", "addr": 1024, "source": {"text": PROBE}, "minPages": 2},
            {"op": "v1", "input_ptr": 1024, "input_len": len(data), "workspace_ptr": 8192,
             "capacity": capacity, "readHeader": True},
            {"op": "fill", "addr": 8192, "length": 64, "byte": 0xAA},
            {"op": "v1", "input_ptr": 1024, "input_len": len(data), "workspace_ptr": 8192,
             "capacity": 31, "readHeader": True, "readWorkspace": 32},
            {"op": "v1", "input_ptr": 1024, "input_len": len(data), "workspace_ptr": 8192,
             "capacity": 32, "readHeader": True},
            {"op": "v1", "input_ptr": 1024, "input_len": 0, "workspace_ptr": 8192,
             "capacity": 32, "readHeader": True},
            {"op": "v1", "input_ptr": 0xFFFFFFF0, "input_len": 0x20, "workspace_ptr": 8192,
             "capacity": capacity},
            {"op": "v1", "input_ptr": 1024, "input_len": MAX + 1, "workspace_ptr": 8192,
             "capacity": capacity},
            {"op": "v1", "input_ptr": 1024, "input_len": len(data), "workspace_ptr": 8192,
             "capacity": capacity, "readHeader": True},
        ]
        res = _run(self.wasm, steps)
        ok = res[1]
        self.assertEqual(ok["result"]["value"], 0)
        self.assertEqual(ok["header"], {"len": len(ok["binary"]) // 2, "error": 0, "position": 0, "status": 0})
        self.assertGreater(ok["after"]["pages"], ok["before"]["pages"])  # v1 memgrow per call
        self.assertEqual(res[3]["result"]["value"], 1)
        self.assertEqual(res[3]["workspace"], "aa" * 32)  # capacity < 32: no header write
        self.assertEqual(res[4]["result"]["value"], 1)
        self.assertEqual(res[4]["header"], {"len": len(ok["binary"]) // 2, "error": SENTINEL, "position": 0, "status": 1})
        self.assertEqual(res[5]["result"]["value"], 2)
        self.assertEqual((res[5]["header"]["error"], res[5]["header"]["position"]), (1, 0))
        self.assertEqual(res[6]["result"]["value"], 3)
        self.assertEqual(res[7]["result"]["value"], 3)  # over-limit length is an invalid v1 request
        self.assertEqual(res[8]["result"]["value"], 0)
        self.assertEqual(res[8]["binary"], ok["binary"])

    def test_v2_over_limit_rejected_before_memory_access(self) -> None:
        steps = [
            {"op": "load", "addr": 1024, "source": {"text": PROBE}, "minPages": 3},
            {"op": "fill", "addr": 65536, "length": 256, "byte": 0xAA},
            {"op": "v2", "input_ptr": 1024, "input_len": MAX + 1, "workspace_ptr": 65536,
             "capacity": U32, "scratch_ptr": 0, "scratch_len": U32, "readWorkspace": 32},
            {"op": "v2", "input_ptr": 1024, "input_len": U32, "workspace_ptr": 65536,
             "capacity": U32, "scratch_ptr": 0, "scratch_len": U32, "readWorkspace": 32},
            {"op": "v2", "input_ptr": 0xFFFFF000, "input_len": 0x2000, "workspace_ptr": 65536,
             "capacity": 1024, "scratch_ptr": 0, "scratch_len": 1024 * 386, "readWorkspace": 32},
            {"op": "v2", "input_ptr": 1024, "input_len": 36, "workspace_ptr": 0xFFFFFFF0,
             "capacity": 0x20, "scratch_ptr": 0, "scratch_len": 672 + 386 * 36},
            {"op": "v2", "input_ptr": 1024, "input_len": 36, "workspace_ptr": 65536,
             "capacity": 1024, "scratch_ptr": 0xFFFFFFF0, "scratch_len": 0x20},
            {"op": "v2", "input_ptr": 1024, "input_len": 36, "workspace_ptr": 65536,
             "capacity": 1024, "scratch_ptr": 2048, "scratch_len": 672 + 386 * 36 - 1,
             "readWorkspace": 32},
            {"op": "pages"},
        ]
        res = _run(self.wasm, steps)
        for index in range(2, 8):
            with self.subTest(step=index):
                self.assertEqual(res[index]["result"]["value"], 3)
                self.assertEqual(res[index]["after"]["pages"], res[index]["before"]["pages"])
        self.assertEqual(res[2]["workspace"], "aa" * 32)
        self.assertEqual(res[3]["workspace"], "aa" * 32)
        self.assertEqual(res[7]["workspace"], "aa" * 32)

    def test_v2_capacity_and_error_semantics(self) -> None:
        data = PROBE.encode("utf-8")
        capacity = 96 + 24 * len(data)
        steps = [
            {"op": "load", "addr": 1024, "source": {"text": PROBE}, "minPages": 3},
            {"op": "fill", "addr": 65536, "length": 256, "byte": 0xAA},
            {"op": "v2", **_v2_args(PROBE, capacity=capacity, scratch=2048), "readHeader": True, "readWorkspace": 256},
            {"op": "fill", "addr": 65536, "length": 256, "byte": 0xAA},
            {"op": "v2", **_v2_args(PROBE, capacity=31, scratch=2048), "readHeader": True, "readWorkspace": 64},
            {"op": "fill", "addr": 65536, "length": 256, "byte": 0xAA},
            {"op": "v2", **_v2_args(PROBE, capacity=32, scratch=2048), "readHeader": True},
            {"op": "fill", "addr": 65536, "length": 256, "byte": 0xAA},
            {"op": "v2", **_v2_args(PROBE, capacity=149, scratch=2048), "readHeader": True},
            {"op": "fill", "addr": 65536, "length": 256, "byte": 0xAA},
            {"op": "v2", **_v2_args(PROBE, capacity=capacity, scratch=2048), "readHeader": True},
            {"op": "v2", **_v2_args("", capacity=32, scratch=2048), "readHeader": True},
            {"op": "fill", "addr": 65536, "length": 256, "byte": 0xAA},
            {"op": "v2", **_v2_args("", capacity=31, scratch=2048), "readHeader": True, "readWorkspace": 64},
            {"op": "v2", **_v2_args("", capacity=32, scratch=2048, input_ptr=1024, scratch_len=672), "readHeader": True},
        ]
        res = _run(self.wasm, steps)
        full = res[2]
        self.assertEqual(full["result"]["value"], 0)
        self.assertEqual(full["after"]["pages"], full["before"]["pages"])  # no memgrow
        self.assertEqual(full["header"], {"len": len(full["binary"]) // 2, "error": 0, "position": 0, "status": 0})
        self.assertEqual(res[4]["result"]["value"], 1)
        self.assertEqual(res[4]["workspace"], "aa" * 64)  # capacity < 32: header not written
        self.assertEqual(res[6]["result"]["value"], 1)
        self.assertEqual(res[6]["header"], {"len": len(full["binary"]) // 2, "error": SENTINEL, "position": 0, "status": 1})
        self.assertEqual(res[8]["result"]["value"], 1)
        self.assertEqual(res[8]["header"]["len"], len(full["binary"]) // 2)
        self.assertEqual(res[10]["result"]["value"], 0)
        self.assertEqual(res[10]["binary"], full["binary"])
        self.assertEqual(res[10]["after"]["pages"], res[10]["before"]["pages"])
        self.assertEqual(res[11]["result"]["value"], 2)
        self.assertEqual((res[11]["header"]["error"], res[11]["header"]["position"]), (1, 0))
        self.assertEqual(res[13]["result"]["value"], 1)
        self.assertEqual(res[13]["workspace"], "aa" * 64)

    def test_v2_invalid_request_writes_nothing(self) -> None:
        data = PROBE.encode("utf-8")
        capacity = 96 + 24 * len(data)
        scratch_len = 672 + 386 * len(data)
        invalid = [
            {"input_len": MAX + 1, "capacity": U32, "scratch_len": U32},
            {"input_len": U32, "capacity": U32, "scratch_len": U32},
            {"input_ptr": 0xFFFFFFF0, "input_len": 0x20},
            {"workspace_ptr": 0xFFFFFFF0, "capacity": 0x20},
            {"scratch_ptr": 0xFFFFFFF0, "scratch_len": 0x20},
            {"scratch_len": scratch_len - 1},
            {"scratch_len": 0},
        ]
        steps = [{"op": "load", "addr": 1024, "source": {"text": PROBE}, "minPages": 3}]
        for patch in invalid:
            args = {"input_ptr": 1024, "input_len": len(data), "workspace_ptr": 65536,
                    "capacity": capacity, "scratch_ptr": 2048, "scratch_len": scratch_len}
            args.update(patch)
            mapped_ws = not (patch.get("workspace_ptr", 0) > 0xFFFF0000)
            mapped_sc = not (patch.get("scratch_ptr", 0) > 0xFFFF0000)
            read_ws = 96 if mapped_ws else 0
            read_sc = scratch_len if mapped_sc else 0
            steps += [
                {"op": "fill", "addr": 65536, "length": 96, "byte": 0xAA},
                {"op": "fill", "addr": 2048, "length": scratch_len, "byte": 0xAA},
                {"op": "v2", **args, "readHeader": mapped_ws, "readWorkspace": read_ws, "readScratch": read_sc},
            ]
        res = _run(self.wasm, steps)
        for i, patch in enumerate(invalid):
            r = res[1 + 3 * i + 2]
            with self.subTest(patch=patch):
                self.assertEqual(r["result"]["value"], 3)
                mapped_ws = not (patch.get("workspace_ptr", 0) > 0xFFFF0000)
                mapped_sc = not (patch.get("scratch_ptr", 0) > 0xFFFF0000)
                if mapped_ws:
                    self.assertEqual(r["workspace"], "aa" * 96)
                if mapped_sc:
                    self.assertEqual(r["scratch"], "aa" * scratch_len)

    def test_v2_source_rejections_report_error_and_position(self) -> None:
        cases = [
            ("fn f(x:u32)->u32{return y}", 3, 24),
            ("fn f(x: u32) -> u32 { return x == 1 }", 2, None),
            ("fn f(x: u32) -> u32 { return 4294967296 }", 4, None),
            ("fn f(x: u32) -> u32 { if x == 0 { return 1 } }", 6, None),
        ]
        for src, code, pos in cases:
            with self.subTest(src=src):
                result, _ = _v2(self.wasm, src)
                self.assertEqual(result["result"]["value"], 2)
                self.assertEqual(result["header"]["error"], code)
                self.assertEqual(result["header"]["status"], 2)
                if pos is not None:
                    self.assertEqual(result["header"]["position"], pos)
                self.assertEqual(result["header"]["len"], 0)

    def test_v2_dirty_scratch_and_reuse_without_growth(self) -> None:
        srcs = [PROBE, ZERO_CALLEE, ARRAY_PROBE, IF_PROBE, LOOP_PROBE]
        fresh = {}
        for src in srcs:
            r, _ = _v2(self.wasm, src)
            self.assertEqual(r["result"]["value"], 0, src)
            fresh[src] = r["binary"]
        self.assertEqual(len(set(fresh.values())), len(srcs))
        scratch_len = 672 + 386 * max(len(s.encode()) for s in srcs)
        steps = [{"op": "pages"}]
        for poison in (0xA5, 0xFF, 0x00):
            steps.append({"op": "fill", "addr": 2048, "length": scratch_len, "byte": poison})
            for src in srcs:
                steps += [
                    {"op": "load", "addr": 1024, "source": {"text": src}, "minPages": 3},
                    {"op": "v2", **_v2_args(src, scratch=2048, scratch_len=scratch_len), "readHeader": True},
                    {"op": "pages"},
                ]
        res = _run(self.wasm, steps, timeout=1200)
        baseline_pages = res[2]["pages"]  # after the first load (minPages 3)
        index = 1
        for poison in (0xA5, 0xFF, 0x00):
            index += 1  # skip fill step
            for src in srcs:
                index += 1  # skip load step
                r = res[index]
                pages = res[index + 1]
                with self.subTest(poison=hex(poison), src=src):
                    self.assertEqual(r["result"]["value"], 0)
                    self.assertEqual(r["binary"], fresh[src])
                    self.assertEqual(pages["pages"], baseline_pages)
                    self.assertEqual(r["after"]["pages"], r["before"]["pages"])
                index += 2

    def test_v2_repeated_small_large_small_same_instance(self) -> None:
        small = "fn f(x: u32) -> u32 { return x + 1 }"
        large = "fn big(x: u32) -> u32 { let s: u32 = 0 for i in 0..x { s = s + i * 3 } return s }"
        fresh_small, _ = _v2(self.wasm, small)
        fresh_large, _ = _v2(self.wasm, large)
        self.assertEqual(fresh_small["result"]["value"], 0)
        self.assertEqual(fresh_large["result"]["value"], 0)
        scratch_len = 672 + 386 * max(len(small), len(large))
        steps = []
        for src in (small, large, small, large, small, PROBE):
            steps += [
                {"op": "load", "addr": 1024, "source": {"text": src}, "minPages": 3},
                {"op": "v2", **_v2_args(src, scratch=2048, scratch_len=scratch_len), "readHeader": True},
                {"op": "pages"},
            ]
        res = _run(self.wasm, steps)
        pages = [r["pages"] for r in res if "pages" in r]
        self.assertEqual(len(set(pages)), 1, pages)
        for i, src in enumerate((small, large, small, large, small, PROBE)):
            r = res[3 * i + 1]
            with self.subTest(src=src):
                self.assertEqual(r["result"]["value"], 0)
                if src == small:
                    self.assertEqual(r["binary"], fresh_small["binary"])
                if src == large:
                    self.assertEqual(r["binary"], fresh_large["binary"])

    def test_v2_capacity_shortfall_does_not_write_past_capacity(self) -> None:
        data = PROBE.encode("utf-8")
        full, _ = _v2(self.wasm, PROBE)
        self.assertEqual(full["result"]["value"], 0)
        fresh_bytes = len(full["binary"]) // 2
        for capacity in (0, 1, 31, 32, 33, 64, 95, 96, 149, 156):
            with self.subTest(capacity=capacity):
                steps = [
                    {"op": "load", "addr": 1024, "source": {"text": PROBE}, "minPages": 3},
                    {"op": "fill", "addr": 65536, "length": 512, "byte": 0xAA},
                    {"op": "v2", **_v2_args(PROBE, capacity=capacity, scratch=2048),
                     "readHeader": True, "readWorkspace": 512},
                ]
                res = _run(self.wasm, steps)
                r = res[2]
                self.assertEqual(r["result"]["value"], 1)
                written = bytes.fromhex(r["workspace"])
                self.assertEqual(written[capacity:], b"\xaa" * (512 - capacity))
                if capacity >= 32:
                    self.assertEqual(r["header"]["error"], SENTINEL)
                    self.assertEqual(r["header"]["status"], 1)
                    self.assertEqual(r["header"]["len"], fresh_bytes)

    def test_v2_d_prepare_guard_rejects_short_scratch_without_oob(self) -> None:
        src = PROBE
        data = src.encode()
        scratch_len = 672 + 386 * len(data)
        steps = [
            {"op": "load", "addr": 1024, "source": {"text": src}, "minPages": 2},
            {"op": "fill", "addr": 2048, "length": scratch_len, "byte": 0xAA},
            {"op": "call", "name": "cset", "args": [2048, 0, 1024]},
            {"op": "call", "name": "cset", "args": [2048, 1, len(data)]},
            {"op": "call", "name": "d_prepare", "args": [2048, 1000]},
            {"op": "read", "addr": 2048, "length": scratch_len},
        ]
        res = _run(self.wasm, steps)
        self.assertEqual(res[4]["result"]["value"], SENTINEL)
        written = bytes.fromhex(res[5]["hex"])
        changed = [i for i, b in enumerate(written) if b != 0xAA]
        self.assertTrue(changed)
        self.assertLess(max(changed), 1000)

    def test_v2_scratch_overlapping_input_is_caller_obligation(self) -> None:
        # The contract forbids overlapping input and scratch.  A
        # non-overlapping scratch base compiles the same source correctly.
        src = LOOP_PROBE
        scratch_len = 672 + 386 * len(src.encode())
        steps = [
            {"op": "load", "addr": 1024, "source": {"text": src}, "minPages": 3},
            {"op": "v2", **_v2_args(src, scratch=1100, scratch_len=scratch_len)},
            {"op": "v2", **_v2_args(src, scratch=4096, scratch_len=scratch_len)},
        ]
        res = _run(self.wasm, steps)
        self.assertEqual(res[2]["result"]["value"], 0)
        # Overlapping input/scratch is outside the caller obligations; the
        # compiler must still not trap.
        self.assertIn(res[1]["result"]["value"], (0, 1, 2, 3))

    def test_host10_basic_still_works_with_new_driver(self) -> None:
        result = abi.compile(self.wasm, PROBE)
        self.assertEqual(result["status"], 0, result)
        self.assertEqual(result["error"], 0)
        self.assertEqual(seed_wasm.run_function(result["binary"], "f", [41]), 83)


if __name__ == "__main__":
    unittest.main()
