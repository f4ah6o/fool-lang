"""Locals, assignment and block-scope tests for the v0 compiler (Draft 09 B).

Every case is compiled by the C0-built v0 compiler (bootstrap.compiler) and
executed through the legacy host oracle (``bootstrap.run_legacy``).  The
normal ABI v2 path is covered by ``bootstrap/tests/test_draft12_api.py``.
Generated modules are validated with wasm-validate and their raw code bodies
are decoded to check the Wasm locals vector, local numbering and
local.get/local.set bytes.

Run from the repository root:

    python3 bootstrap/tests/test_locals.py -v
    python3 -m unittest discover -s bootstrap/tests -p 'test_locals.py' -v
"""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bootstrap  # noqa: E402

U32 = [0, 1, 2, 5, 2147483647, 2147483648, 4294967294, 4294967295]
# Historical single-function module for `fn f(x: u32) -> u32 { return x + 1 }`.
# It must not change when no locals are declared.
NO_LOCALS_HEX = (
    "0061736d0100000001060160017f017f03020100078980808000018180808000"
    "6600000a9180808000018b808080000020004181808080006a0b"
)
U32_LOCAL_GET_SET = "20 00 41 81 80 80 80 00 6a 21 01 20 01 0f 00 0b"


def validate(binary: bytes) -> None:
    subprocess.run(["wasm-validate", "-"], input=binary, check=True)


def run_one(source: str, xs: list) -> dict:
    result, = bootstrap.run_legacy([dict(source=source, xs=xs)])
    if "binary" in result:
        validate(result["binary"])
    return result


def one(source: str, xs: list) -> dict:
    result = run_one(source, xs)
    if "error" in result:
        raise AssertionError(
            "unexpected compile error %s at byte %s: %r"
            % (result["error"], result["position"], source[result["position"]:])
        )
    return result


def error_of(source: str) -> tuple[int, int]:
    result = run_one(source, [])
    if "error" not in result:
        raise AssertionError("expected a compile error: %r" % source)
    return result["error"], result["position"]


def read_uleb(data: bytes, i: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        byte = data[i]
        i += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, i
        shift += 7


def code_bodies(binary: bytes) -> list[dict]:
    """Decode the code section: locals groups and instruction bytes per function."""
    assert binary[:4] == b"\x00asm"
    i, sections = 8, {}
    while i < len(binary):
        sid = binary[i]
        i += 1
        size, i = read_uleb(binary, i)
        sections.setdefault(sid, []).append(binary[i:i + size])
        assert len(binary[i:i + size]) == size
        i += size
    payload = sections[10][-1]
    count, i = read_uleb(payload, 0)
    out = []
    for _ in range(count):
        size, i = read_uleb(payload, i)
        body = payload[i:i + size]
        i += size
        ngroups, j = read_uleb(body, 0)
        groups = []
        for _ in range(ngroups):
            n, j = read_uleb(body, j)
            groups.append((n, body[j]))
            j += 1
        out.append({"locals": groups, "code": body[j:]})
    return out


def exported_names(binary: bytes) -> list[str]:
    assert binary[:4] == b"\x00asm"
    i, sections = 8, {}
    while i < len(binary):
        sid = binary[i]
        i += 1
        size, i = read_uleb(binary, i)
        sections.setdefault(sid, []).append(binary[i:i + size])
        i += size
    payload = sections[7][-1]
    count, i = read_uleb(payload, 0)
    names = []
    for _ in range(count):
        length, i = read_uleb(payload, i)
        names.append(payload[i:i + length].decode("utf-8"))
        i += length + 1
        _, i = read_uleb(payload, i)
    return names


class LetAndAssignment(unittest.TestCase):
    def test_let_u32_initializer_and_read(self) -> None:
        source = "fn f(x: u32) -> u32 { let y: u32 = x + 1 return y + 2 }"
        result = one(source, [[x] for x in U32])
        self.assertEqual(result["values"], [(x + 3) & 0xFFFFFFFF for x in U32])
        # The historical single-function path exports only "f"; a unified
        # scope-aware lowering (D) may also export linear "memory".
        self.assertIn("f", exported_names(result["binary"]))

    def test_let_bool_and_bool_assignment(self) -> None:
        source = (
            "fn f(x: u32) -> bool { let b: bool = x == 0 if x > 5 { b = x < 10 } return b }"
        )
        result = one(source, [[x] for x in (0, 1, 5, 6, 9, 10, 4294967295)])
        self.assertEqual(result["values"], [1, 0, 0, 1, 1, 0, 0])

    def test_assignment_updates_outer_local_from_branches(self) -> None:
        source = (
            "fn f(x: u32) -> u32 { let y: u32 = x "
            "if x < 5 { y = 1 } else if x < 10 { y = 2 } else { y = 3 } return y }"
        )
        result = one(source, [[x] for x in (0, 4, 5, 9, 10, 4294967295)])
        self.assertEqual(result["values"], [1, 1, 2, 2, 3, 3])

    def test_assignment_reads_and_writes_the_same_local(self) -> None:
        source = "fn f(x: u32) -> u32 { let y: u32 = 1 if true { y = y + x } return y }"
        result = one(source, [[x] for x in (0, 1, 4, 4294967295)])
        self.assertEqual(result["values"], [1, 2, 5, 0])

    def test_early_return_keeps_local_updates(self) -> None:
        source = (
            "fn f(x: u32) -> u32 { let y: u32 = x if x == 0 { return 9 } "
            "y = y + 1 return y }"
        )
        result = one(source, [[x] for x in (0, 1, 4294967295)])
        self.assertEqual(result["values"], [9, 2, 0])

    def test_u32_wraparound_through_a_local(self) -> None:
        source = "fn f(x: u32) -> u32 { let y: u32 = 4294967295 y = y + x return y }"
        result = one(source, [[x] for x in (0, 1, 2)])
        self.assertEqual(result["values"], [4294967295, 0, 1])

    def test_multiple_locals_in_source_order(self) -> None:
        source = (
            "fn f(x: u32) -> u32 { let a: u32 = x + 1 let b: u32 = a + 1 "
            "let c: u32 = b + a return c }"
        )
        result = one(source, [[1], [10]])
        self.assertEqual(result["values"], [5, 23])
        bodies = code_bodies(result["binary"])
        self.assertEqual(bodies[0]["locals"], [(3, 0x7F)])

    def test_local_initializer_sees_outer_binding_not_itself(self) -> None:
        # A body let may shadow a parameter; the initializer still reads the parameter.
        source = "fn f(x: u32) -> u32 { let x: u32 = x + 1 return x }"
        self.assertEqual(one(source, [[3], [4294967295]])["values"], [4, 0])
        # Without an outer binding the same shape is an undefined read.
        source = "fn f(x: u32) -> u32 { let y: u32 = y + 1 return y }"
        self.assertEqual(error_of(source), (3, source.index("y + 1")))


class BlockScopes(unittest.TestCase):
    def test_inner_block_shadowing_does_not_modify_outer_local(self) -> None:
        source = (
            "fn f(x: u32) -> u32 { let y: u32 = 1 if true { let y: u32 = 5 "
            "y = y + 1 } return y }"
        )
        result = one(source, [[0]])
        self.assertEqual(result["values"], [1])
        bodies = code_bodies(result["binary"])
        self.assertEqual(bodies[0]["locals"], [(2, 0x7F)])
        # Outer slot 1 is initialised to 1, inner slot 2 to 5; the inner
        # increment is local.set 2 and the final read is local.get 1.
        code = bodies[0]["code"].hex(" ")
        self.assertIn("21 01", code)
        self.assertIn("21 02", code)
        self.assertTrue(code.endswith("20 01 0f 00 0b"))

    def test_inner_binding_restored_after_branch(self) -> None:
        source = (
            "fn f(x: u32) -> u32 { let y: u32 = 1 if x == 0 { let y: u32 = 2 "
            "return y } return y }"
        )
        self.assertEqual(one(source, [[0], [1]])["values"], [2, 1])

    def test_shadowing_with_a_different_type(self) -> None:
        source = (
            "fn f(x: u32) -> u32 { let y: u32 = 1 if x == 0 { let y: bool = true "
            "if y { return 7 } } return y }"
        )
        self.assertEqual(one(source, [[0], [1]])["values"], [7, 1])

    def test_sibling_blocks_reuse_nothing_and_keep_distinct_slots(self) -> None:
        source = (
            "fn f(x: u32) -> u32 { let y: u32 = 1 "
            "if x == 0 { let y: u32 = 2 } else if x == 1 { let y: u32 = 3 } "
            "else { let y: u32 = 4 } return y }"
        )
        result = one(source, [[0], [1], [2]])
        self.assertEqual(result["values"], [1, 1, 1])
        bodies = code_bodies(result["binary"])
        self.assertEqual(bodies[0]["locals"], [(4, 0x7F)])

    def test_else_if_chain_assigns_outer_local_without_leaking_inner(self) -> None:
        source = (
            "fn f(x: u32) -> u32 { let y: u32 = 1 if x == 0 { y = 2 } "
            "else if x == 1 { y = 3 } else { let y: u32 = 9 y = y + 1 } return y }"
        )
        self.assertEqual(one(source, [[0], [1], [2]])["values"], [2, 3, 1])

    def test_local_shadowing_parameter_is_mutable_inside_block(self) -> None:
        source = (
            "fn f(x: u32) -> u32 { let r: u32 = 0 if true { let x: u32 = x + 1 "
            "x = x + 10 r = x } return r + x }"
        )
        self.assertEqual(one(source, [[1]])["values"], [13])

    def test_assignment_inside_nested_block_updates_outer_bool_local(self) -> None:
        source = (
            "fn f(x: u32) -> bool { let b: bool = x == 0 "
            "if x < 5 { b = x == 2 } return b }"
        )
        self.assertEqual(one(source, [[0], [2], [4], [5]])["values"], [0, 1, 0, 0])


class WasmLocals(unittest.TestCase):
    def test_no_locals_keeps_the_historical_bytes(self) -> None:
        result = one("fn f(x: u32) -> u32 { return x + 1 }", [[3]])
        self.assertEqual(result["binary"].hex(), NO_LOCALS_HEX)
        self.assertEqual(code_bodies(result["binary"]), [
            {"locals": [], "code": bytes.fromhex("20 00 41 81 80 80 80 00 6a 0b")}
        ])

    def test_let_declares_one_i32_local_and_emits_get_set(self) -> None:
        source = "fn f(x: u32) -> u32 { let y: u32 = x + 1 return y }"
        result = one(source, [[3], [4294967295]])
        self.assertEqual(result["values"], [4, 0])
        bodies = code_bodies(result["binary"])
        self.assertEqual(len(bodies), 1)
        self.assertEqual(bodies[0]["locals"], [(1, 0x7F)])
        self.assertEqual(bodies[0]["code"].hex(" "), U32_LOCAL_GET_SET)

    def test_bool_local_uses_the_same_i32_slot_and_set(self) -> None:
        source = "fn f(x: u32) -> bool { let b: bool = x == 0 b = x < 5 return b }"
        result = one(source, [[0], [1], [5]])
        self.assertEqual(result["values"], [1, 1, 0])
        bodies = code_bodies(result["binary"])
        self.assertEqual(bodies[0]["locals"], [(1, 0x7F)])
        code = bodies[0]["code"].hex(" ")
        self.assertEqual(
            code,
            "20 00 41 80 80 80 80 00 46 21 01 20 00 41 85 80 80 80 00 49 "
            "21 01 20 01 0f 00 0b",
        )

    def test_parameter_and_local_slots_are_numbered_after_all_parameters(self) -> None:
        source = (
            "fn f(a: u32, b: bool) -> u32 { let y: u32 = a + 1 let z: bool = b "
            "if z { y = y + a } return y }"
        )
        result = one(source, [[3, 1], [3, 0], [4294967295, 1]])
        self.assertEqual(result["values"], [7, 4, 4294967295])
        bodies = code_bodies(result["binary"])
        self.assertEqual(bodies[0]["locals"], [(2, 0x7F)])
        code = bodies[0]["code"].hex(" ")
        # y is slot 2 (after params a=0, b=1); z is slot 3.
        self.assertIn("21 02", code)
        self.assertIn("21 03", code)
        self.assertIn("20 03", code)
        self.assertIn("20 02", code)

    def test_local_index_uses_uleb_above_127(self) -> None:
        params = ",".join("p%d: u32" % i for i in range(120))
        lets = "".join(" let v%d: u32 = p0 + %d" % (i, i) for i in range(10))
        source = "fn f(%s) -> u32 { %s return v9 + p119 }" % (params, lets)
        result = one(source, [list(range(120))])
        self.assertEqual(result["values"], [9 + 119])
        bodies = code_bodies(result["binary"])
        self.assertEqual(bodies[0]["locals"], [(10, 0x7F)])
        code = bodies[0]["code"].hex(" ")
        # v9 is local 120 + 9 = 129, encoded as ULEB 81 01.
        self.assertIn("21 81 01", code)
        self.assertIn("20 81 01", code)

    def test_many_locals_are_one_i32_group(self) -> None:
        lets = " ".join("let v%d: u32 = x + %d" % (i, i) for i in range(40))
        source = "fn f(x: u32) -> u32 { %s return v39 }" % lets
        result = one(source, [[1]])
        self.assertEqual(result["values"], [40])
        self.assertEqual(code_bodies(result["binary"])[0]["locals"], [(40, 0x7F)])


class MultiDeclarationLocals(unittest.TestCase):
    def test_caller_and_callee_both_use_locals(self) -> None:
        source = (
            "fn g(a: u32) -> u32 { let t: u32 = a + 1 return t * 2 } "
            "fn f(x: u32) -> u32 { let y: u32 = g(x) return y + 1 }"
        )
        result = one(source, [{"fn": "f", "args": [3]}, {"fn": "f", "args": [0]},
                              {"fn": "g", "args": [5]}])
        self.assertEqual(result["values"], [9, 3, 12])
        self.assertEqual(exported_names(result["binary"]), ["g", "f", "memory"])
        bodies = code_bodies(result["binary"])
        self.assertEqual([b["locals"] for b in bodies], [[(1, 0x7F)], [(1, 0x7F)]])

    def test_local_passed_as_call_argument(self) -> None:
        source = (
            "fn g(a: u32) -> u32 { return a + 1 } "
            "fn f(x: u32) -> u32 { let y: u32 = x + 2 return g(y) }"
        )
        result = one(source, [{"fn": "f", "args": [3]}, {"fn": "f", "args": [10]}])
        self.assertEqual(result["values"], [6, 13])
        bodies = code_bodies(result["binary"])
        self.assertEqual(bodies[1]["locals"], [(1, 0x7F)])
        self.assertIn("20 01", bodies[1]["code"].hex(" "))

    def test_locals_in_call_arguments_and_operands(self) -> None:
        source = (
            "fn g(a: u32) -> u32 { let t: u32 = a + 1 return t } "
            "fn f(x: u32) -> u32 { let y: u32 = x + 2 return g(y) + y }"
        )
        result = one(source, [{"fn": "f", "args": [3]}])
        self.assertEqual(result["values"], [11])

    def test_callee_shadowing_and_assignments(self) -> None:
        source = (
            "fn g(a: u32, b: bool) -> u32 { let t: u32 = a + 1 "
            "if b { let t: u32 = a + 100 return t } return t } "
            "fn f(x: u32) -> u32 { let y: u32 = x + 1 y = y + 2 "
            "return g(y, x == 0) + y }"
        )
        result = one(source, [
            {"fn": "f", "args": [0]}, {"fn": "f", "args": [4]},
            {"fn": "g", "args": [5, 1]}, {"fn": "g", "args": [5, 0]},
        ])
        self.assertEqual(result["values"], [106, 15, 105, 6])
        bodies = code_bodies(result["binary"])
        self.assertEqual([b["locals"] for b in bodies], [[(2, 0x7F)], [(1, 0x7F)]])

    def test_multiple_declarations_without_calls_still_use_the_linked_path(self) -> None:
        source = (
            "fn a(x: u32) -> u32 { let y: u32 = x + 1 return y } "
            "fn b(x: u32) -> u32 { let y: u32 = x + 2 y = y + 1 return y }"
        )
        result = one(source, [{"fn": "a", "args": [3]}, {"fn": "b", "args": [3]}])
        self.assertEqual(result["values"], [4, 6])
        bodies = code_bodies(result["binary"])
        self.assertEqual([b["locals"] for b in bodies], [[(1, 0x7F)], [(1, 0x7F)]])

    def test_linked_output_is_deterministic(self) -> None:
        source = (
            "fn g(a: u32) -> u32 { let t: u32 = a + 1 return t } "
            "fn f(x: u32) -> u32 { let y: u32 = g(x) return y + 2 }"
        )
        first = one(source, [{"fn": "f", "args": [3]}])
        second = one(source, [{"fn": "f", "args": [3]}])
        self.assertEqual(first["binary"], second["binary"])
        self.assertEqual(first["values"], second["values"])


class Rejections(unittest.TestCase):
    def test_duplicate_let_in_the_same_block(self) -> None:
        for source, marker in [
            ("fn f(x: u32) -> u32 { let y: u32 = 1 let y: u32 = 2 return y }",
             "y: u32 = 2"),
            ("fn f(x: u32) -> u32 { let y: u32 = 1 if x == 0 { let y: u32 = 2 } "
             "let y: u32 = 3 return y }", "y: u32 = 3"),
            ("fn f(x: u32) -> u32 { let y: u32 = 1 let y: bool = true return 0 }",
             "y: bool"),
            ("fn f(x: u32) -> u32 { let y: u32 = 1 if x == 0 { let y: u32 = 2 "
             "let y: u32 = 3 } return y }", "y: u32 = 3"),
        ]:
            with self.subTest(source=source):
                self.assertEqual(error_of(source), (5, source.index(marker)))

    def test_shadowing_an_outer_block_or_parameter_is_allowed(self) -> None:
        for source in [
            "fn f(x: u32) -> u32 { let y: u32 = 1 if x == 0 { let y: u32 = 2 return y } return y }",
            "fn f(x: u32) -> u32 { let x: u32 = x + 1 return x }",
            "fn f(x: u32) -> u32 { if x == 0 { let x: u32 = 5 return x } return x }",
        ]:
            with self.subTest(source=source):
                result = run_one(source, [[0], [1]])
                self.assertNotIn("error", result)

    def test_undefined_reads_and_assignment_targets(self) -> None:
        for source, marker in [
            ("fn f(x: u32) -> u32 { return y }", "y }"),
            ("fn f(x: u32) -> u32 { y = 1 return x }", "y = 1"),
            ("fn f(x: u32) -> u32 { let y: u32 = y return y }", "y return y"),
            ("fn f(x: u32) -> u32 { if x == 0 { let z: u32 = 1 } return z }", "z }"),
            ("fn f(x: u32) -> u32 { if x == 0 { let z: u32 = 1 } else { return z } return 0 }",
             "z } return 0"),
            ("fn f(x: u32) -> u32 { if x == 0 { let z: u32 = 1 } z = 2 return x }", "z = 2"),
            ("fn f(x: u32) -> u32 { let y: u32 = 1 if x == 0 { let y: u32 = 2 } "
             "y = y + z return y }", "z return y"),
        ]:
            with self.subTest(source=source):
                self.assertEqual(error_of(source), (3, source.index(marker)))

    def test_assignment_to_read_only_parameter(self) -> None:
        for source, marker in [
            ("fn f(x: u32) -> u32 { x = 1 return x }", "x = 1"),
            ("fn f(x: u32) -> u32 { if x == 0 { x = 1 } return x }", "x = 1"),
            ("fn f(a: u32, b: bool) -> u32 { if b { a = a + 1 } return a }", "a = a + 1"),
            ("fn f(x: u32) -> u32 { let y: u32 = 1 x = y return x }", "x = y"),
        ]:
            with self.subTest(source=source):
                self.assertEqual(error_of(source), (7, source.index(marker)))

    def test_assignment_to_inner_shadow_is_allowed(self) -> None:
        source = (
            "fn f(x: u32) -> u32 { let r: u32 = 0 if true { let x: u32 = x + 1 "
            "x = x + 10 r = x } return r + x }"
        )
        self.assertEqual(one(source, [[1]])["values"], [13])

    def test_let_type_mismatch_reports_the_initializer(self) -> None:
        for source, marker in [
            ("fn f(x: u32) -> u32 { let y: bool = 1 return 0 }", "1 return 0"),
            ("fn f(x: u32) -> u32 { let y: u32 = true return 0 }", "true return 0"),
            ("fn f(x: u32) -> bool { let y: bool = x return false }", "x return false"),
            ("fn f(x: u32) -> u32 { let y: u32 = x == 1 return 0 }", "x == 1 return 0"),
        ]:
            with self.subTest(source=source):
                self.assertEqual(error_of(source), (2, source.index(marker)))

    def test_assignment_type_mismatch_reports_the_value(self) -> None:
        for source, marker in [
            ("fn f(x: u32) -> u32 { let y: u32 = 1 y = true return y }", "true return y"),
            ("fn f(x: u32) -> bool { let y: bool = true y = 1 return y }", "1 return y"),
            ("fn f(x: u32) -> u32 { let y: u32 = 1 y = x == 0 return y }", "x == 0 return y"),
            ("fn f(x: u32) -> u32 { let y: u32 = 1 if x == 0 { y = 2 } "
             "else { y = true } return y }", "true } return y"),
        ]:
            with self.subTest(source=source):
                self.assertEqual(error_of(source), (2, source.index(marker)))

    def test_local_types_flow_into_returns_conditions_and_operators(self) -> None:
        for source, marker in [
            ("fn f(x: u32) -> bool { let y: u32 = 1 return y }", "y }"),
            ("fn f(x: u32) -> u32 { let y: bool = true return y }", "y }"),
            ("fn f(x: u32) -> u32 { let y: u32 = 1 if y { return 1 } return 0 }", "y {"),
            ("fn f(x: u32) -> u32 { let y: bool = true if x == 0 { return y + 1 } return 0 }",
             "y + 1"),
            ("fn f(x: u32) -> u32 { let y: bool = true return y == 1 }", "=="),
        ]:
            with self.subTest(source=source):
                self.assertEqual(error_of(source), (2, source.index(marker)))

    def test_local_buffer_type_is_rejected(self) -> None:
        source = "fn f(x: u32) -> u32 { let y: [u32] = x return 1 }"
        self.assertEqual(error_of(source), (1, source.index("[u32]")))

    def test_malformed_let_and_assignment_syntax(self) -> None:
        for source, marker in [
            ("fn f(x: u32) -> u32 { let y = 1 return y }", "= 1 return y"),
            ("fn f(x: u32) -> u32 { let y: u32 1 return y }", "1 return y"),
            ("fn f(x: u32) -> u32 { let y: u32 = return y }", "return y"),
            ("fn f(x: u32) -> u32 { let = 1 return 0 }", "= 1 return 0"),
            ("fn f(x: u32) -> u32 { let 1: u32 = 1 return 0 }", "1: u32"),
            ("fn f(x: u32) -> u32 { let y: 1 = 1 return y }", "1 = 1 return y"),
            ("fn f(x: u32) -> u32 { let y: u32 = 1 y return y }", "y return y"),
            ("fn f(x: u32) -> u32 { y = return 0 }", "return 0"),
            ("fn f(x: u32) -> u32 { let y: u32 = 1 return y = 2 }", "= 2 }"),
            ("fn f(x: u32) -> u32 { let y: u32 = 1 let return y }", "return y"),
            ("fn f(x: u32) -> u32 { y + 1 return x }", "y + 1 return x"),
        ]:
            with self.subTest(source=source):
                self.assertEqual(error_of(source), (1, source.index(marker)))

    def test_missing_return_and_unreachable_statements_after_let(self) -> None:
        for source in [
            "fn f(x: u32) -> u32 { let y: u32 = 1 }",
            "fn f(x: u32) -> u32 { let y: u32 = 1 if x == 0 { return y } }",
            "fn f(x: u32) -> u32 { let y: u32 = 1 y = 2 }",
        ]:
            with self.subTest(source=source):
                error, position = error_of(source)
                self.assertEqual(error, 6)
                self.assertEqual(position, source.rindex("}"))
        for source, marker in [
            ("fn f(x: u32) -> u32 { let y: u32 = 1 return y return 2 }", "return 2"),
            ("fn f(x: u32) -> u32 { return 1 let y: u32 = 2 return y }", "let y"),
            ("fn f(x: u32) -> u32 { let y: u32 = 0 if x == 0 { return 1 } "
             "else { return 2 } y = 3 return 0 }", "y = 3"),
        ]:
            with self.subTest(source=source):
                self.assertEqual(error_of(source), (6, source.index(marker)))

    def test_multi_path_rejects_with_global_positions(self) -> None:
        prefix = "fn g(a: u32) -> u32 { let t: u32 = a + 1 return t } "
        cases = [
            ("fn f(x: u32) -> u32 { let y: u32 = 1 let y: u32 = 2 return y }",
             5, "y: u32 = 2"),
            ("fn f(x: u32) -> u32 { x = 1 return x }", 7, "x = 1"),
            ("fn f(x: u32) -> u32 { y = 1 return x }", 3, "y = 1"),
            ("fn f(x: u32) -> u32 { return y }", 3, "y }"),
            ("fn f(x: u32) -> u32 { let y: bool = 1 return 0 }", 2, "1 return 0"),
            ("fn f(x: u32) -> u32 { let y: u32 = 1 y = true return y }", 2, "true return y"),
            ("fn f(x: u32) -> u32 { let y: u32 = g(y) return y }", 3, "y) return y"),
            ("fn f(x: u32) -> u32 { let y: u32 = x return g(z) }", 3, "z) }"),
            ("fn f(x: u32) -> u32 { let y: u32 = x return g(true) }", 2, "true) }"),
            ("fn f(x: u32) -> u32 { if x == 0 { let z: u32 = 1 } return g(z) }", 3, "z) }"),
            ("fn f(x: u32) -> u32 { let y: u32 = 1 }", 6, None),
        ]
        for body, error, marker in cases:
            source = prefix + body
            with self.subTest(body=body):
                position = len(source) - 1 if marker is None else source.index(marker)
                self.assertEqual(error_of(source), (error, position))


if __name__ == "__main__":
    unittest.main()
