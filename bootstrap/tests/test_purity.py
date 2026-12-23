"""Characterisation tests for linear-memory primitives in ordinary source.

These tests measure today's behaviour; they are not an endorsement of it.
Draft 11 role C requires the direct/indirect effects, call-order dependence,
name collisions and builtin-shadowing rules to be observable before a
language profile is changed.  See docs/DRAFT11-PURITY.md.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bootstrap
from bootstrap import abi
from seed import wasm as seed_wasm


class PrimitivePurity(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.compiler = bootstrap.compiler()

    def compile_ok(self, source: str) -> bytes:
        result = abi.compile(self.compiler, source, timeout=300)
        self.assertEqual(result["status"], 0, result.get("message"))
        return result["binary"]

    def run_calls(self, binary: bytes, calls: list[dict]) -> list[int]:
        return seed_wasm.run_calls(binary, calls)

    def test_pure_expression_has_no_observable_effect(self) -> None:
        binary = self.compile_ok("fn f(x:u32)->u32{return x+1}")
        self.assertEqual(self.run_calls(binary, [{"export": "f", "args": [3]}]), [4])

    def test_direct_mload_primitives_are_accepted_in_ordinary_source(self) -> None:
        for name, source in {
            "mload8": "fn f(x:u32)->u32{return mload8(x)}",
            "mload32": "fn f(x:u32)->u32{return mload32(x)}",
            "mstore8": "fn f(x:u32)->u32{return mstore8(x,7)}",
            "mstore32": "fn f(x:u32)->u32{return mstore32(x,7)}",
            "memgrow": "fn f(x:u32)->u32{return memgrow(x)}",
        }.items():
            with self.subTest(primitive=name):
                result = abi.compile(self.compiler, source, timeout=300)
                self.assertEqual(result["status"], 0, f"{name} was rejected: {result.get('message')}")
                self.assertGreater(result["bytes"], 0)

    def test_store_is_observable_from_a_later_call(self) -> None:
        binary = self.compile_ok(
            "fn store(x:u32)->u32{return mstore8(x,7)}"
            "fn load(x:u32)->u32{return mload8(x)}"
            "fn f(x:u32)->u32{return load(x)}"
        )
        values = self.run_calls(
            binary,
            [
                {"export": "f", "args": [64]},
                {"export": "store", "args": [64]},
                {"export": "f", "args": [64]},
            ],
        )
        self.assertEqual(values, [0, 0, 7], "mstore8 must be observable as shared linear-memory state")

    def test_loads_depend_on_prior_external_store(self) -> None:
        binary = self.compile_ok(
            "fn store(x:u32)->u32{return mstore8(x,7)}"
            "fn f(x:u32)->u32{return mload8(0)+mload8(0)}"
        )
        values = self.run_calls(
            binary,
            [
                {"export": "f", "args": [0]},
                {"export": "store", "args": [0]},
                {"export": "f", "args": [0]},
            ],
        )
        self.assertEqual(values, [0, 0, 14], "same source and arguments must observe external state")

    def test_memgrow_changes_observable_memory_state(self) -> None:
        binary = self.compile_ok("fn f(x:u32)->u32{return memgrow(0)}")
        first, second = self.run_calls(
            binary,
            [{"export": "f", "args": [0]}, {"export": "f", "args": [0]}],
        )
        self.assertEqual(first, 1, "the compiler's generated module starts with one page")
        self.assertEqual(second, first, "memgrow(0) itself does not grow memory")
        grow = self.compile_ok("fn grow(x:u32)->u32{return memgrow(x)}fn pages(x:u32)->u32{return memgrow(0)}")
        values = self.run_calls(
            grow,
            [
                {"export": "pages", "args": [0]},
                {"export": "grow", "args": [1]},
                {"export": "pages", "args": [0]},
            ],
        )
        self.assertEqual(values, [1, 1, 2], "a grow call is observable through the next call")

    def test_indirect_effect_through_a_user_function(self) -> None:
        binary = self.compile_ok(
            "fn store(x:u32)->u32{return mstore8(x,7)}"
            "fn helper(x:u32)->u32{return store(x)}"
            "fn load(x:u32)->u32{return mload8(x)}"
            "fn f(x:u32)->u32{return load(x)}"
        )
        values = self.run_calls(
            binary,
            [
                {"export": "f", "args": [32]},
                {"export": "helper", "args": [32]},
                {"export": "f", "args": [32]},
            ],
        )
        self.assertEqual(values, [0, 0, 7], "effects through a helper are not isolated")

    def test_user_declaration_does_not_shadow_a_primitive(self) -> None:
        binary = self.compile_ok(
            "fn mload8(x:u32)->u32{return x+1}"
            "fn f(x:u32)->u32{return mload8(0)}"
        )
        # The declaration named mload8 is accepted, but every call resolves to
        # the builtin primitive: f reads memory byte 0 (zero) instead of 1.
        self.assertEqual(self.run_calls(binary, [{"export": "f", "args": [0]}]), [0])
        # The declaration is still emitted and exported as its own function.
        self.assertEqual(self.run_calls(binary, [{"export": "mload8", "args": [0]}]), [1])

    def test_compiler_source_uses_primitives(self) -> None:
        source = bootstrap.compiler_source()
        for name in ("mload8", "mstore8", "mload32", "mstore32", "memgrow"):
            self.assertIn(name + "(", source, f"compiler S no longer uses {name}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
