"""Draft 12 task D: normal single-module API on ABI v2, compatibility paths
and the experimental capability profile (docs/DRAFT12-ABI.md).

Covers:

* ``bootstrap.run`` / ``compile_source`` / ``compile_many`` use the C0-built
  Stage1 compiler through ``bootstrap.abi`` (``host10.mjs``, ``compile_v2``)
  and return the documented ABI v2 shape (``status``/``ok``/``error``/
  ``error_name``/``position``/``binary``/``values``) without the legacy-only
  ``ir``/``post``/``tokens`` fields.
* The normal path works when ``bootstrap/host.mjs`` is physically absent: an
  isolated copy of the bootstrap package without ``host.mjs`` is imported in
  a subprocess whose cwd has no legacy host.
* ``document=True`` is refused by ``run`` and served only by the explicit
  ``run_document`` compatibility path; S still fails there with error 3 at
  byte 1131 because declarations are compiled independently.
* ``run_legacy`` keeps the old tokens/ir/post contract for explicit callers.
* ``compile_pure`` / ``check_purity`` (experimental, opt-in ``program``
  profile): direct and transitive memory access, same-named user functions
  (shadowing), unreachable functions, and S itself (which needs the
  ``compiler`` construction profile to rebuild).
* The default public ABI is unchanged: ``compile_v2`` accepts primitive use.

Run from the repository root:

    python3 -m unittest -v bootstrap.tests.test_draft12_api
    python3 bootstrap/tests/test_draft12_api.py -v
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bootstrap  # noqa: E402

PURE = "fn f(x:u32)->u32{return x+1}"
FLIP = ROOT / "language" / "v1_precedence_flipped.fool"
LAYOUT_KEYS = ("input_ptr", "input_bytes", "workspace_ptr", "capacity", "workspace_required",
               "scratch_ptr", "scratch_len", "scratch_required", "memory_before", "memory_after")


def validate(binary: bytes) -> None:
    subprocess.run(["wasm-validate", "-"], input=binary, check=True)


def copy_bootstrap_without_legacy(dest: Path) -> Path:
    """Copy the bootstrap package and its inputs to ``dest`` minus host.mjs."""
    pkg = dest / "bootstrap"
    pkg.mkdir(parents=True)
    for name in ("__init__.py", "abi.py", "host10.mjs", "driver.fool", "lexer.fool",
                 "module.fool", "parser.fool", "wasm.fool"):
        shutil.copy2(ROOT / "bootstrap" / name, pkg / name)
    shutil.copytree(ROOT / "seed", dest / "seed",
                    ignore=shutil.ignore_patterns("__pycache__", "tests", "*.pyc", "runtime.mjs"))
    shutil.copy2(ROOT / "seed" / "runtime.mjs", dest / "seed" / "runtime.mjs")
    shutil.copytree(ROOT / "language", dest / "language")
    assert not (pkg / "host.mjs").exists()
    return dest


class NormalApiShape(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.wasm = bootstrap.compiler()

    def test_run_compiles_and_executes_through_v2(self) -> None:
        (result,) = bootstrap.run([dict(source="fn f(x:u32)->u32{return 1+x*2}", xs=[3, [2147483648]])],
                                  compiler_wasm=self.wasm)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], 0)
        self.assertEqual(result["abi_version"], 2)
        self.assertEqual((result["error"], result["error_name"], result["position"]), (0, None, 0))
        self.assertIsInstance(result["binary"], bytes)
        self.assertEqual(result["bytes"], len(result["binary"]))
        self.assertEqual(result["values"], [7, 1])
        # Region layout reported by host10.mjs (caller-owned workspace/scratch).
        for key in LAYOUT_KEYS:
            self.assertIn(key, result)
        self.assertEqual(result["workspace_ptr"], 32)
        self.assertGreaterEqual(result["scratch_ptr"], result["workspace_ptr"] + result["capacity"])
        self.assertEqual(result["memory_before"], result["memory_after"])
        validate(result["binary"])
        # The generated module is independent of the legacy host: Node runs it.
        node = ("const fs=require('node:fs');"
                "const m=new WebAssembly.Instance(new WebAssembly.Module(fs.readFileSync(0))).exports;"
                "process.stdout.write(JSON.stringify([m.f(3),m.f(2147483648)]))")
        proc = subprocess.run(["node", "-e", node], input=result["binary"], capture_output=True, check=True)
        self.assertEqual(json.loads(proc.stdout), [7, 1])

    def test_legacy_only_fields_are_not_required_or_produced(self) -> None:
        (result,) = bootstrap.run([dict(source=PURE, xs=[5])], compiler_wasm=self.wasm)
        for field in ("ir", "post", "tokens", "functions", "exports"):
            self.assertNotIn(field, result)
        self.assertEqual(result["values"], [6])

    def test_compile_only_forms_do_not_execute(self) -> None:
        result = bootstrap.compile_source(PURE, compiler_wasm=self.wasm)
        self.assertEqual((result["status"], result["ok"]), (0, True))
        self.assertNotIn("values", result)
        many = bootstrap.compile_many([
            dict(source=PURE),
            dict(source="fn f(x:u32)->u32{return y}"),
            dict(source=PURE, capacity=31),
            dict(source="fn f(x:u32)->u32{return x+1}", capacity=32),
        ], compiler_wasm=self.wasm)
        self.assertEqual([r["status"] for r in many], [0, 2, 1, 1])
        self.assertEqual((many[1]["error"], many[1]["error_name"], many[1]["position"]), (3, "name", 24))
        self.assertNotIn("binary", many[1])
        # capacity < 32: the header is not written, so the launcher cannot
        # report a required length; the error name is then "invalid_request".
        self.assertEqual((many[2]["error"], many[2]["error_name"], many[2]["required_bytes"]),
                         (0xFFFFFFFF, "invalid_request", None))
        self.assertEqual((many[3]["error_name"], many[3]["error"]), ("capacity", 0xFFFFFFFF))
        self.assertEqual(many[3]["required_bytes"], many[0]["bytes"])

    def test_error_names_cover_the_abi_codes(self) -> None:
        cases = [
            ("fn f(x:u32)->u32{return x+}", 1, "syntax"),
            ("fn f(x:u32)->u32{return true}", 2, "type"),
            ("fn f(x:u32)->u32{return y}", 3, "name"),
            ("fn f(x:u32)->u32{return 4294967296}", 4, "integer_range"),
            ("fn f(x:u32,x:u32)->u32{return x}", 5, "duplicate"),
            ("fn f(x:u32)->u32{if x == 0 { return 1 }}", 6, "control_flow"),
            ("fn f(x:u32)->u32{x = 1 return x}", 7, "read_only_assignment"),
        ]
        rows = bootstrap.run([dict(source=src) for src, _, _ in cases], compiler_wasm=self.wasm)
        for (src, code, name), row in zip(cases, rows, strict=True):
            with self.subTest(name=name):
                self.assertFalse(row["ok"])
                self.assertEqual((row["status"], row["error"], row["error_name"]), (2, code, name))
                self.assertIsInstance(row["position"], int)
                self.assertNotIn("binary", row)
                self.assertNotIn("values", row)

    def test_rules_are_loaded_into_the_v2_compiler(self) -> None:
        source = "fn f(x:u32)->u32{return 1+x*2}"
        default, = bootstrap.run([dict(source=source, xs=[3])], compiler_wasm=self.wasm)
        flipped, = bootstrap.run([dict(source=source, xs=[3])], rules=FLIP)
        flipped_case, = bootstrap.run([dict(source=source, xs=[3], rules=FLIP)], compiler_wasm=self.wasm)
        self.assertEqual(default["values"], [7])
        self.assertEqual(flipped["values"], [8])
        self.assertEqual(flipped_case["values"], [8])
        self.assertNotEqual(default["binary"], flipped["binary"])
        # Mixed rule sets in one call.
        a, b = bootstrap.run([dict(source=source, xs=[3], rules=FLIP), dict(source=source, xs=[3])],
                             compiler_wasm=self.wasm)
        self.assertEqual((a["values"], b["values"]), ([8], [7]))

    def test_multi_function_calls_and_buffers_execute(self) -> None:
        source = ("fn main(x: u32) -> u32 { return twice(x) + 1 }\n"
                  "fn twice(y: u32) -> u32 { return y + y }")
        (result,) = bootstrap.run(
            [dict(source=source, xs=[{"fn": "main", "args": [5]}, {"fn": "twice", "args": [21]}])],
            compiler_wasm=self.wasm)
        self.assertEqual(result["values"], [11, 42])
        (buf,) = bootstrap.run([dict(
            source="fn sum(s: [u32]) -> u32 { let t: u32 = 0 for i in 0..len(s) { t = t + s[i] } return t }",
            xs=[{"fn": "sum", "args": [[1, 2, 3]]}, [[4, 5]]])], compiler_wasm=self.wasm)
        self.assertEqual(buf["values"], [6, 9])

    def test_document_and_legacy_fields_are_refused_by_normal_run(self) -> None:
        with self.assertRaisesRegex(ValueError, "run_document"):
            bootstrap.run([dict(source=PURE, document=True)], compiler_wasm=self.wasm)
        with self.assertRaisesRegex(ValueError, "run_legacy"):
            bootstrap.run([dict(source=PURE, ir=True)], compiler_wasm=self.wasm)
        with self.assertRaises(ValueError):
            bootstrap.run([dict(source=PURE, post=True)], compiler_wasm=self.wasm)

    def test_default_abi_still_accepts_primitives(self) -> None:
        wasm = bootstrap.compile_source("fn f(x:u32)->u32{return mload8(x)}", compiler_wasm=self.wasm)
        self.assertEqual((wasm["status"], wasm["ok"], wasm["error_name"]), (0, True, None))
        self.assertIn(b"\x2d\x00", wasm["binary"])


class LegacyHostAbsent(unittest.TestCase):
    """The normal API must work when bootstrap/host.mjs is physically absent."""

    def _run_isolated(self, script: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory(prefix="fool-d12-api-") as tmp:
            root = Path(tmp) / "isolated"
            copy_bootstrap_without_legacy(root)
            self.assertFalse((root / "bootstrap" / "host.mjs").exists())
            empty = Path(tmp) / "empty-cwd"
            empty.mkdir()
            env = dict(os.environ, PYTHONPATH=str(root))
            return subprocess.run([sys.executable, "-c", textwrap.dedent(script)],
                                  cwd=empty, env=env, capture_output=True, text=True, timeout=600)

    def test_run_works_without_host_mjs_and_legacy_paths_fail_cleanly(self) -> None:
        script = """
            import os, subprocess
            from pathlib import Path
            import bootstrap
            here = Path(bootstrap.__file__).resolve()
            assert 'isolated' in here.parts, here
            assert not (bootstrap.HERE / 'host.mjs').exists(), bootstrap.HERE
            assert not Path('bootstrap/host.mjs').exists()
            (r,) = bootstrap.run([{'source': 'fn f(x:u32)->u32{return x+1}', 'xs': [41]}])
            assert r['status'] == 0 and r['values'] == [42], r
            assert r['abi_version'] == 2 and r['ok'] is True
            (m,) = bootstrap.compile_many([{'source': 'fn f(x:u32)->u32{return x+1}'}])
            assert m['status'] == 0 and m['binary'][:4] == bytes([0, 0x61, 0x73, 0x6d]), m
            assert 'ir' not in r and 'post' not in r and 'tokens' not in r
            try:
                bootstrap.run([{'source': 'fn f(x:u32)->u32{return x}', 'document': True}])
            except ValueError as exc:
                assert 'run_document' in str(exc)
            else:
                raise AssertionError('document=True must be refused by run')
            try:
                bootstrap.run_legacy([{'source': 'fn f(x:u32)->u32{return x}'}])
            except subprocess.CalledProcessError as exc:
                # The declared legacy tool is really absent: node fails.
                assert 'host.mjs' in str(exc) and exc.returncode != 0, exc
            else:
                raise AssertionError('run_legacy must need host.mjs explicitly')
            print('ISOLATED-OK', here)
        """
        proc = self._run_isolated(script)
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        self.assertIn("ISOLATED-OK", proc.stdout)
        self.assertIn("isolated/bootstrap/__init__.py", proc.stdout)

    def test_normal_run_does_not_reference_the_legacy_host(self) -> None:
        # White-box: the normal path is built on bootstrap.abi only.
        source = Path(bootstrap.__file__).read_text(encoding="utf-8")
        normal = source[source.index("def run(cases"):source.index("Explicit compatibility paths (legacy host")]
        self.assertNotIn("host.mjs", normal)
        self.assertNotIn("LEGACY_HOST", normal)
        self.assertNotIn("_legacy_run", normal)
        self.assertIn("_compile_groups", normal)


class DocumentAndLegacyCompat(unittest.TestCase):
    def test_document_true_is_refused_on_normal_run(self) -> None:
        with self.assertRaises(ValueError):
            bootstrap.run([dict(source=PURE, document=True)])

    def test_document_path_keeps_independent_declarations(self) -> None:
        first = "fn a()->u32{return 9}"
        second = "fn b(a:u32,b:u32)->u32{return b+a*2}"
        caller = "fn c(x:u32)->u32{return a()+x}"
        multi, dup, cross = bootstrap.run_document([
            dict(source="// test\n" + first + "\n" + second, document=True),
            dict(source=first + "\n" + first, document=True),
            dict(source=first + "\n" + caller, document=True),
        ])
        self.assertEqual(list(multi["modules"]), ["a", "b"])
        self.assertNotIn("error", multi)
        for binary in multi["modules"].values():
            validate(binary)
        self.assertEqual((dup["error"], dup["position"]), (5, len(first) + 1 + first.index("a()")))
        self.assertEqual(cross["error"], 3)
        self.assertEqual(list(cross["modules"]), ["a"])
        self.assertEqual(cross["position"], len(first) + 1 + caller.index("a()"))
        with self.assertRaises(ValueError):
            bootstrap.run_document([dict(source=first)])  # document must be explicit

    def test_document_s_fails_with_error_3_byte_1131(self) -> None:
        full = bootstrap.compiler_source()
        (result,) = bootstrap.run_document([dict(source=full, document=True)])
        self.assertEqual((result["error"], result["position"]), (3, 1131))
        self.assertEqual(list(result["modules"]), ["op_rows", "op_at"])
        for binary in result["modules"].values():
            validate(binary)

    def test_legacy_oracle_keeps_tokens_ir_post(self) -> None:
        source = "fn f(x: u32) -> u32 { return 1 + x * 2 }"
        # A single-return-expression body: the legacy oracle adds the v0
        # token list and the expression-tree `ir` (the Python side rebuilds
        # `ir` from the `post` entries the old host sent).
        (result,) = bootstrap.run_legacy([dict(source=source, xs=[[3], [2147483648]])])
        self.assertEqual(result["values"], [7, 1])
        self.assertTrue(len(result["tokens"]) > 0)
        self.assertEqual(result["ir"], [{"name": "f", "param": "x",
                                         "body": [1, 1, ["lit", 1, 1], [2, 1, ["arg", 1, 0], ["lit", 1, 2]]]}])
        self.assertNotIn("post", result)  # consumed into `ir`
        self.assertNotIn("name", result)
        # The raw legacy host still emits `post`/`name`/`params` itself (and
        # `functions` for multi-declaration sources); run_legacy turns that
        # into `ir`/`binary`.
        request = {"wasm": base64.b64encode(bootstrap.compiler()).decode(),
                   "cases": [dict(source=source, xs=[])]}
        raw = json.loads(subprocess.run(["node", str(bootstrap.LEGACY_HOST)], input=json.dumps(request),
                                        capture_output=True, text=True, check=True).stdout)[0]
        self.assertEqual(raw["name"], "f")
        self.assertEqual(raw["params"], ["x"])
        self.assertEqual(raw["post"], [[0, 1], [0xFFFFFFFF, 0], [0, 2], [2, 0], [1, 0]])
        self.assertIsInstance(raw["binary"], str)
        request["cases"] = [dict(source="fn a()->u32{return 1} fn b()->u32{return 2}", xs=[])]
        raw = json.loads(subprocess.run(["node", str(bootstrap.LEGACY_HOST)], input=json.dumps(request),
                                        capture_output=True, text=True, check=True).stdout)[0]
        self.assertEqual([f["name"] for f in raw["functions"]], ["a", "b"])
        self.assertEqual(raw["functions"][0]["post"], [[0, 1]])
        # A control-flow body has tokens/functions/post but no expression tree.
        (flow,) = bootstrap.run_legacy([dict(source="fn f(x: u32) -> u32 { if x == 0 { return 1 } return 2 }",
                                             xs=[[0], [1]])])
        self.assertEqual(flow["values"], [1, 2])
        self.assertTrue(len(flow["tokens"]) > 0)
        self.assertNotIn("ir", flow)
        # document=True through the legacy oracle is the same compatibility path.
        (doc,) = bootstrap.run_legacy([dict(source="fn a()->u32{return 1}", document=True)])
        self.assertEqual(list(doc["modules"]), ["a"])
        # The same source on the normal ABI v2 path gives the same values; the
        # binary encoding differs (legacy host: short LEB sections and no
        # memory section; v2 generator: padded LEB and an exported memory).
        (new,) = bootstrap.run([dict(source=source, xs=[[3], [2147483648]])])
        self.assertEqual(new["values"], [7, 1])
        validate(new["binary"])
        self.assertNotEqual(new["binary"], result["binary"])


class ExperimentalPurity(unittest.TestCase):
    """ADR 13 program/compiler separation as an explicitly selected mode."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.wasm = bootstrap.compiler()

    def program(self, source: str, **kw):
        return bootstrap.compile_pure(source, compiler_wasm=self.wasm, **kw)

    def assertRefused(self, source: str, functions: set[str] | None = None) -> dict:
        result = self.program(source)
        self.assertEqual((result["status"], result["ok"]), (2, False), result.get("message"))
        self.assertEqual((result["error"], result["error_name"], result["position"]), (8, "purity", 0))
        self.assertNotIn("binary", result)
        if functions is not None:
            self.assertEqual({v["function"] for v in result["purity"]["violations"]}, functions)
        return result

    def test_pure_program_is_accepted_in_both_profiles(self) -> None:
        source = "fn f(x:u32)->u32{return x+1} fn g(x:u32)->u32{return f(x)+f(x*2)}"
        result = self.program(source)
        self.assertEqual((result["status"], result["purity"]["violations"]), (0, []))
        self.assertEqual(result["purity"]["tainted"], [])
        self.assertEqual(result["binary"], bootstrap.compile_source(source, compiler_wasm=self.wasm)["binary"])

    def test_direct_primitive_use_is_refused(self) -> None:
        for name, body in {
            "mload8": "mload8(x)", "mload32": "mload32(x)", "mstore8": "mstore8(x,7)",
            "mstore32": "mstore32(x,7)", "memgrow": "memgrow(x)",
        }.items():
            with self.subTest(primitive=name):
                source = f"fn f(x:u32)->u32{{return {body}}}"
                result = self.assertRefused(source, {"f"})
                self.assertEqual(result["purity"]["violations"][0]["path"], [0])
                self.assertEqual(result["purity"]["primitives"], {"f": "memory_op"})
                # Default public ABI still accepts the same source.
                default = bootstrap.compile_source(source, compiler_wasm=self.wasm)
                self.assertEqual((default["status"], default["ok"]), (0, True))

    def test_indirect_use_through_helpers_is_refused(self) -> None:
        source = ("fn store(x:u32)->u32{return mstore8(x,7)} "
                  "fn helper(x:u32)->u32{return store(x)} "
                  "fn pure(x:u32)->u32{return x+1} "
                  "fn f(x:u32)->u32{return helper(x)+pure(x)}")
        result = self.assertRefused(source, {"store", "helper", "f"})
        by_name = {v["function"]: v for v in result["purity"]["violations"]}
        self.assertEqual(by_name["f"]["path"], [3, 1, 0])
        self.assertEqual(by_name["helper"]["path"], [1, 0])
        self.assertEqual(by_name["store"]["primitive"], "memory_op")
        self.assertNotIn("pure", result["purity"]["tainted"])
        # A pure caller of a tainted helper is itself refused, with the path
        # through the helper; a pure function that is never on such a path is
        # not tainted.
        caller = ("fn store(x:u32)->u32{return mstore8(x,7)} fn helper(x:u32)->u32{return store(x)} "
                  "fn caller(x:u32)->u32{return helper(x)+1}")
        bare = self.assertRefused(caller, {"store", "helper", "caller"})
        by_name = {v["function"]: v for v in bare["purity"]["violations"]}
        self.assertEqual(by_name["caller"]["path"], [2, 1, 0])
        self.assertEqual(by_name["store"]["primitive"], "memory_op")

    def test_resolved_target_not_name_decides_shadowing(self) -> None:
        # Current resolution rule (ADR 13): a declaration named mload8 is
        # emitted and exported, but a call spelled mload8 resolves to the
        # primitive, so f is refused even though mload8(x)=x+1 is pure.  The
        # checker follows the resolved target (the i32.load8_u in f's body),
        # not the spelling.
        shadow = "fn mload8(x:u32)->u32{return x+1} fn f(x:u32)->u32{return mload8(0)}"
        refused = self.assertRefused(shadow, {"f"})
        self.assertEqual(refused["purity"]["violations"][0]["primitive"], "memory_op")
        self.assertEqual(refused["purity"]["violations"][0]["path"], [1])
        self.assertEqual(refused["purity"]["tainted"], ["f"])
        self.assertEqual(refused["purity"]["primitives"], {"f": "memory_op"})
        # The same declaration plus a real primitive call.
        mixed = "fn mload8(x:u32)->u32{return x+1} fn f(x:u32)->u32{return mload8(0)+mload32(0)}"
        bad = self.assertRefused(mixed, {"f"})
        self.assertEqual(bad["purity"]["tainted"], ["f"])
        self.assertEqual(bad["purity"]["primitives"], {"f": "memory_op"})
        # A declaration named mload8 does not hide other primitive calls.
        mixed2 = "fn mload8(x:u32)->u32{return x+1} fn f(x:u32)->u32{return memgrow(x)}"
        self.assertRefused(mixed2, {"f"})
        # A user function named like a primitive is itself pure (no memory
        # opcode in its body); a call spelled like a primitive resolves to the
        # primitive, not to that declaration, and is refused.
        decl = "fn memgrow(x:u32)->u32{return x+1} "
        self.assertRefused(decl + "fn f(x:u32)->u32{return memgrow(x)}", {"f"})
        root_only = bootstrap.compile_pure(decl + "fn f(x:u32)->u32{return memgrow(x)}",
                                           compiler_wasm=self.wasm, roots=["memgrow"])
        self.assertEqual((root_only["status"], root_only["purity"]["violations"]), (0, []))
        self.assertEqual(root_only["purity"]["unreachable"], ["f"])

    def test_unreachable_functions_policy(self) -> None:
        # The generator exports every declaration, so every declaration is
        # reachable from an export and checked.  A user helper that is never
        # called stays pure; a primitive user is refused.
        source = ("fn pure(x:u32)->u32{return x} fn bad(x:u32)->u32{return mstore8(x,7)} "
                  "fn good(x:u32)->u32{return pure(x)}")
        result = self.assertRefused(source, {"bad"})
        self.assertEqual(result["purity"]["unreachable"], [])
        self.assertEqual(result["purity"]["tainted"], ["bad"])
        self.assertEqual(result["purity"]["checked"], ["pure", "bad", "good"])
        binary = bootstrap.compile_source(source, compiler_wasm=self.wasm)["binary"]
        # A root-restricted check looks only at what the named exports reach.
        by_root = bootstrap.check_purity(binary, roots=["pure", "good"])
        self.assertEqual(by_root["violations"], [])
        self.assertIn("bad", by_root["unreachable"])
        self.assertEqual(by_root["checked"], ["pure", "good"])
        # A tainted helper reachable only from an unchecked root is not reported.
        src2 = "fn bad(x:u32)->u32{return mload8(x)} fn good(x:u32)->u32{return x}"
        r2 = bootstrap.compile_pure(src2, compiler_wasm=self.wasm, roots=["good"])
        self.assertEqual((r2["status"], r2["purity"]["violations"]), (0, []))
        self.assertEqual(r2["purity"]["unreachable"], ["bad"])

    def test_compiler_profile_rebuilds_s_but_program_profile_refuses_it(self) -> None:
        s = bootstrap.compiler_source()
        refused = self.program(s)
        self.assertEqual((refused["status"], refused["error"], refused["error_name"]), (2, 8, "purity"))
        self.assertNotIn("binary", refused)
        self.assertGreater(len(refused["purity"]["violations"]), 0)
        self.assertIn("compile_v2", {v["function"] for v in refused["purity"]["violations"]})
        built = self.program(s, profile="compiler")
        self.assertEqual((built["status"], built["ok"]), (0, True), built.get("message"))
        self.assertEqual(built["purity"]["profile"], "compiler")
        self.assertEqual(built["purity"]["violations"], [])
        self.assertGreater(len(built["purity"]["primitives"]), 0)
        # S's default ABI output is byte-identical to the compiler profile.
        plain = bootstrap.compile_source(s, compiler_wasm=self.wasm)
        self.assertEqual(plain["binary"], built["binary"])
        # Stage2 (from the compiler profile) rebuilds itself with the compiler
        # profile: the fixed point is unchanged by the experimental mode.
        stage2 = built["binary"]
        stage3 = bootstrap.compile_pure(s, compiler_wasm=stage2, profile="compiler")["binary"]
        self.assertEqual(stage2, stage3)

    def test_bad_profile_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            bootstrap.compile_pure(PURE, compiler_wasm=self.wasm, profile="whatever")


if __name__ == "__main__":
    unittest.main(verbosity=2)
