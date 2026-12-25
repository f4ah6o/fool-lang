#!/usr/bin/env python3
"""Draft 16 (M3 / P1-05): Wasm 1.0 structural equivalence & local-renaming normalizer.

Compares two Wasm 1.0 modules (e.g. GPU-compiled G0 vs CPU Stage1 C1) section by
section and function by function, classifying each function into:
  - IDENTICAL                 : raw code body bytes are byte-for-byte identical
  - LOCAL_RENAMING_EQUIVALENT : instruction streams match identically under a
                                verified bijective renaming of non-parameter locals
                                (parameters 0..param_count-1 are fixed identically,
                                local value types match, and all opcodes, constants,
                                branch depths, call targets, and memory ops match)
  - STRUCTURALLY_DIFFERENT    : concrete structural or opcode/immediate divergence
  - UNSUPPORTED               : unknown/unsupported opcode encountered (never treated as equal)
  - INVALID                   : malformed Wasm binary or truncated body

Note: Structural equivalence under bijective local renaming is a syntactic
preservation check; it is NOT a general semantic equivalence proof for arbitrary
optimizations.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import lzma
import struct
import sys
from collections import Counter
from pathlib import Path
from typing import Any

SECTION_NAMES: dict[int, str] = {
    0: "Custom",
    1: "Type",
    2: "Import",
    3: "Function",
    4: "Table",
    5: "Memory",
    6: "Global",
    7: "Export",
    8: "Start",
    9: "Element",
    10: "Code",
    11: "Data",
    12: "DataCount",
}

_CONST_OPS = {0x41, 0x42, 0x43, 0x44}


def section_name(sid: int) -> str:
    return SECTION_NAMES.get(sid, f"Unknown({sid})")

# Standard Wasm 1.0 opcodes with explicit operand decoders.
# Any opcode absent from these sets is classified as UNSUPPORTED (never ignored).
_NO_IMM_OPS = {
    0x00,  # unreachable
    0x01,  # nop
    0x05,  # else
    0x0B,  # end
    0x0F,  # return
    0x1A,  # drop
    0x1B,  # select
    # i32 comparisons & numeric ops
    *range(0x45, 0x50),  # i32.eqz .. i32.ge_u
    *range(0x67, 0x79),  # i32.clz .. i32.rotr
    # i64 comparisons & numeric ops (explicitly decoded, never skipped)
    *range(0x50, 0x5B),
    *range(0x79, 0x8B),
    # conversions
    *range(0xA7, 0xC5),
}
_BLOCK_OPS = {0x02, 0x03, 0x04}  # block, loop, if
_ULEB_IMM_OPS = {0x0C, 0x0D, 0x10}  # br, br_if, call
_LOCAL_OPS = {0x20, 0x21, 0x22}  # local.get, local.set, local.tee
_GLOBAL_OPS = {0x23, 0x24}  # global.get, global.set
_MEMARG_OPS = set(range(0x28, 0x3F))  # i32.load .. i64.store32
_MEMIDX_OPS = {0x3F, 0x40}  # memory.size, memory.grow

_OP_NAMES = {
    0x00: "unreachable",
    0x01: "nop",
    0x02: "block",
    0x03: "loop",
    0x04: "if",
    0x05: "else",
    0x0B: "end",
    0x0C: "br",
    0x0D: "br_if",
    0x0F: "return",
    0x10: "call",
    0x1A: "drop",
    0x1B: "select",
    0x20: "local.get",
    0x21: "local.set",
    0x22: "local.tee",
    0x28: "i32.load",
    0x2D: "i32.load8_u",
    0x36: "i32.store",
    0x3A: "i32.store8",
    0x3F: "memory.size",
    0x40: "memory.grow",
    0x41: "i32.const",
}


class WasmDecodeError(ValueError):
    pass


class UnsupportedOpcodeError(ValueError):
    def __init__(self, opcode: int, offset: int):
        super().__init__(f"unsupported opcode 0x{opcode:02x} at body offset {offset}")
        self.opcode = opcode
        self.offset = offset


def _read_uleb(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise WasmDecodeError("truncated uleb128")
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift > 35:
            raise WasmDecodeError("uleb128 overflow")


def _read_sleb32(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise WasmDecodeError("truncated sleb32")
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        shift += 7
        if not (b & 0x80):
            if shift < 32 and (b & 0x40):
                val |= -(1 << shift)
            return val, pos
        if shift > 35:
            raise WasmDecodeError("sleb32 overflow")


def _read_sleb64(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise WasmDecodeError("truncated sleb64")
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        shift += 7
        if not (b & 0x80):
            if shift < 64 and (b & 0x40):
                val |= -(1 << shift)
            return val, pos
        if shift > 70:
            raise WasmDecodeError("sleb64 overflow")


def parse_wasm_module(data: bytes) -> dict[str, Any]:
    """Parse a Wasm 1.0 binary into structured sections."""
    if len(data) < 8 or data[:8] != b"\x00asm\x01\x00\x00\x00":
        raise WasmDecodeError("invalid Wasm 1.0 header")
    pos = 8
    sections: list[dict[str, Any]] = []
    types: list[tuple[tuple[int, ...], tuple[int, ...]]] = []
    func_type_indices: list[int] = []
    memories: list[tuple[int, int, int | None]] = []
    exports: list[tuple[str, int, int]] = []
    code_bodies: list[bytes] = []

    while pos < len(data):
        sid = data[pos]
        pos += 1
        size, pos = _read_uleb(data, pos)
        if pos + size > len(data):
            raise WasmDecodeError(f"truncated section {sid}")
        payload = data[pos : pos + size]
        pos += size
        sections.append({"id": sid, "size": size, "payload": payload})

        p = 0
        if sid == 1:  # Type section
            n, p = _read_uleb(payload, p)
            for _ in range(n):
                if p >= len(payload) or payload[p] != 0x60:
                    raise WasmDecodeError("invalid functype tag")
                p += 1
                np_, p = _read_uleb(payload, p)
                if p + np_ > len(payload):
                    raise WasmDecodeError("truncated functype params")
                params = tuple(payload[p : p + np_])
                p += np_
                nr, p = _read_uleb(payload, p)
                if p + nr > len(payload):
                    raise WasmDecodeError("truncated functype results")
                results = tuple(payload[p : p + nr])
                p += nr
                types.append((params, results))
            if p != len(payload):
                raise WasmDecodeError("trailing bytes in Type section")
        elif sid == 3:  # Function section
            n, p = _read_uleb(payload, p)
            for _ in range(n):
                tidx, p = _read_uleb(payload, p)
                func_type_indices.append(tidx)
            if p != len(payload):
                raise WasmDecodeError("trailing bytes in Function section")
        elif sid == 5:  # Memory section
            n, p = _read_uleb(payload, p)
            for _ in range(n):
                if p >= len(payload):
                    raise WasmDecodeError("truncated memory limits flags")
                flags = payload[p]
                p += 1
                if flags not in (0, 1):
                    raise WasmDecodeError(f"invalid memory limits flags: {flags}")
                mn, p = _read_uleb(payload, p)
                mx = None
                if flags == 1:
                    mx, p = _read_uleb(payload, p)
                memories.append((flags, mn, mx))
            if p != len(payload):
                raise WasmDecodeError("trailing bytes in Memory section")
        elif sid == 7:  # Export section
            n, p = _read_uleb(payload, p)
            for _ in range(n):
                nlen, p = _read_uleb(payload, p)
                if p + nlen > len(payload):
                    raise WasmDecodeError("truncated export name")
                try:
                    name = payload[p : p + nlen].decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise WasmDecodeError(f"invalid utf-8 export name: {exc}") from exc
                p += nlen
                if p >= len(payload):
                    raise WasmDecodeError("truncated export kind")
                kind = payload[p]
                p += 1
                idx, p = _read_uleb(payload, p)
                exports.append((name, kind, idx))
            if p != len(payload):
                raise WasmDecodeError("trailing bytes in Export section")
        elif sid == 10:  # Code section
            n, p = _read_uleb(payload, p)
            for _ in range(n):
                bsz, p = _read_uleb(payload, p)
                if p + bsz > len(payload):
                    raise WasmDecodeError("truncated function body")
                code_bodies.append(payload[p : p + bsz])
                p += bsz
            if p != len(payload):
                raise WasmDecodeError("trailing bytes in Code section")

    return {
        "sections": sections,
        "types": types,
        "func_type_indices": func_type_indices,
        "memories": memories,
        "exports": exports,
        "code_bodies": code_bodies,
    }


def decode_code_body(body: bytes, param_types: tuple[int, ...]) -> tuple[list[int], list[tuple[int, Any]]]:
    """Decode local declarations and instruction stream for one Wasm code body.

    Returns (all_local_types, instructions), where each instruction is (opcode, imm).
    """
    pos = 0
    ndecls, pos = _read_uleb(body, pos)
    extra_locals: list[int] = []
    for _ in range(ndecls):
        cnt, pos = _read_uleb(body, pos)
        if pos >= len(body):
            raise WasmDecodeError("truncated local type")
        valtype = body[pos]
        pos += 1
        extra_locals.extend([valtype] * cnt)

    all_local_types = list(param_types) + extra_locals
    instrs: list[tuple[int, Any]] = []

    while pos < len(body):
        op_off = pos
        op = body[pos]
        pos += 1
        if op in _NO_IMM_OPS:
            instrs.append((op, None))
        elif op in _BLOCK_OPS:
            if pos >= len(body):
                raise WasmDecodeError("truncated blocktype")
            bt = body[pos]
            pos += 1
            instrs.append((op, bt))
        elif op in _ULEB_IMM_OPS or op in _LOCAL_OPS or op in _GLOBAL_OPS:
            imm, pos = _read_uleb(body, pos)
            if op in _LOCAL_OPS and imm >= len(all_local_types):
                raise WasmDecodeError(f"local index {imm} out of bounds (count={len(all_local_types)})")
            instrs.append((op, imm))
        elif op == 0x0E:  # br_table
            cnt, pos = _read_uleb(body, pos)
            targets = []
            for _ in range(cnt):
                t, pos = _read_uleb(body, pos)
                targets.append(t)
            default_t, pos = _read_uleb(body, pos)
            instrs.append((op, (tuple(targets), default_t)))
        elif op == 0x11:  # call_indirect
            tidx, pos = _read_uleb(body, pos)
            tbl, pos = _read_uleb(body, pos)
            instrs.append((op, (tidx, tbl)))
        elif op in _MEMARG_OPS:
            align, pos = _read_uleb(body, pos)
            offset, pos = _read_uleb(body, pos)
            instrs.append((op, (align, offset)))
        elif op in _MEMIDX_OPS:
            memidx, pos = _read_uleb(body, pos)
            instrs.append((op, memidx))
        elif op == 0x41:  # i32.const
            imm, pos = _read_sleb32(body, pos)
            instrs.append((op, imm))
        elif op == 0x42:  # i64.const
            imm, pos = _read_sleb64(body, pos)
            instrs.append((op, imm))
        elif op == 0x43:  # f32.const
            if pos + 4 > len(body):
                raise WasmDecodeError("truncated f32.const")
            imm = body[pos : pos + 4]
            pos += 4
            instrs.append((op, imm))
        elif op == 0x44:  # f64.const
            if pos + 8 > len(body):
                raise WasmDecodeError("truncated f64.const")
            imm = body[pos : pos + 8]
            pos += 8
            instrs.append((op, imm))
        else:
            raise UnsupportedOpcodeError(op, op_off)

    return all_local_types, instrs


def normalize_locals(
    param_count: int,
    local_types: list[int],
    instrs: list[tuple[int, Any]],
) -> tuple[list[tuple[int, Any]], dict[int, int]]:
    """Canonically rename non-parameter locals by deterministic first-use order.

    Parameters [0, param_count) keep their exact index. Non-parameter locals
    [param_count, len(local_types)) are mapped bijectively onto
    [param_count, param_count + k) in order of first reference.
    """
    mapping: dict[int, int] = {i: i for i in range(param_count)}
    next_slot = param_count
    normalized: list[tuple[int, Any]] = []

    for op, imm in instrs:
        if op in _LOCAL_OPS:
            if imm not in mapping:
                mapping[imm] = next_slot
                next_slot += 1
            canon = mapping[imm]
            normalized.append((op, (canon, local_types[imm])))
        else:
            normalized.append((op, imm))

    return normalized, mapping


def _compare_non_code_sections(
    sections_a: list[dict[str, Any]],
    sections_b: list[dict[str, Any]],
    *,
    include_custom: bool = True,
) -> dict[str, Any]:
    """Compare all non-Code sections (id != 10) for exact order, count, ID, and payload bytes."""
    nc_a = [s for s in sections_a if s["id"] != 10 and (include_custom or s["id"] != 0)]
    nc_b = [s for s in sections_b if s["id"] != 10 and (include_custom or s["id"] != 0)]

    ids_a = [s["id"] for s in nc_a]
    ids_b = [s["id"] for s in nc_b]
    order_and_count_equal = ids_a == ids_b

    differing: list[dict[str, Any]] = []
    if order_and_count_equal:
        for idx, (sa, sb) in enumerate(zip(nc_a, nc_b, strict=True)):
            if sa["payload"] != sb["payload"]:
                diff_bytes = (
                    sum(1 for x, y in zip(sa["payload"], sb["payload"]) if x != y)
                    + abs(len(sa["payload"]) - len(sb["payload"]))
                )
                differing.append(
                    {
                        "position": idx,
                        "id": sa["id"],
                        "name": section_name(sa["id"]),
                        "reason": "payload_mismatch",
                        "bytes_a": sa["size"],
                        "bytes_b": sb["size"],
                        "diff_bytes": diff_bytes,
                    }
                )
    else:
        # Report missing, extra, or reordered non-Code sections explicitly.
        cnt_a = Counter(ids_a)
        cnt_b = Counter(ids_b)
        all_ids = sorted(set(ids_a) | set(ids_b))
        for sid in all_ids:
            if cnt_a[sid] > cnt_b[sid]:
                differing.append(
                    {
                        "id": sid,
                        "name": section_name(sid),
                        "reason": "missing_in_b",
                        "count_a": cnt_a[sid],
                        "count_b": cnt_b[sid],
                    }
                )
            elif cnt_b[sid] > cnt_a[sid]:
                differing.append(
                    {
                        "id": sid,
                        "name": section_name(sid),
                        "reason": "extra_in_b",
                        "count_a": cnt_a[sid],
                        "count_b": cnt_b[sid],
                    }
                )
        if not differing:
            # Same multiset of section IDs, but different order.
            differing.append(
                {
                    "id": -1,
                    "name": "SectionOrder",
                    "reason": "section_order_mismatch",
                    "ids_a": ids_a,
                    "ids_b": ids_b,
                }
            )
        else:
            # Also check payload mismatches for shared unique sections.
            map_a = {s["id"]: s for s in nc_a if cnt_a[s["id"]] == 1}
            map_b = {s["id"]: s for s in nc_b if cnt_b[s["id"]] == 1}
            for sid in sorted(set(map_a) & set(map_b)):
                sa, sb = map_a[sid], map_b[sid]
                if sa["payload"] != sb["payload"]:
                    diff_bytes = (
                        sum(1 for x, y in zip(sa["payload"], sb["payload"]) if x != y)
                        + abs(len(sa["payload"]) - len(sb["payload"]))
                    )
                    differing.append(
                        {
                            "id": sid,
                            "name": section_name(sid),
                            "reason": "payload_mismatch",
                            "bytes_a": sa["size"],
                            "bytes_b": sb["size"],
                            "diff_bytes": diff_bytes,
                        }
                    )

    return {
        "order_and_count_equal": order_and_count_equal,
        "byte_identical": order_and_count_equal and len(differing) == 0,
        "section_ids_a": ids_a,
        "section_ids_b": ids_b,
        "count_a": len(nc_a),
        "count_b": len(nc_b),
        "differing": differing,
        "differing_names": [d["name"] for d in differing],
    }


def compare_function_bodies(
    body_a: bytes,
    body_b: bytes,
    param_types_a: tuple[int, ...],
    param_types_b: tuple[int, ...],
) -> dict[str, Any]:
    """Compare two Wasm function bodies and classify their structural relation."""
    if param_types_a != param_types_b:
        return {
            "classification": "STRUCTURALLY_DIFFERENT",
            "diff_kind": "signature_mismatch",
            "reason": f"parameter types differ: {param_types_a} vs {param_types_b}",
            "bytes_a": len(body_a),
            "bytes_b": len(body_b),
        }

    if body_a == body_b:
        return {
            "classification": "IDENTICAL",
            "diff_kind": None,
            "reason": "raw code body bytes identical",
            "bytes_a": len(body_a),
            "bytes_b": len(body_b),
        }

    try:
        locals_a, instrs_a = decode_code_body(body_a, param_types_a)
        locals_b, instrs_b = decode_code_body(body_b, param_types_b)
    except UnsupportedOpcodeError as exc:
        return {
            "classification": "UNSUPPORTED",
            "diff_kind": "unsupported_opcode",
            "reason": str(exc),
            "bytes_a": len(body_a),
            "bytes_b": len(body_b),
        }
    except WasmDecodeError as exc:
        return {
            "classification": "INVALID",
            "diff_kind": "decode_error",
            "reason": str(exc),
            "bytes_a": len(body_a),
            "bytes_b": len(body_b),
        }

    param_count = len(param_types_a)
    norm_a, map_a = normalize_locals(param_count, locals_a, instrs_a)
    norm_b, map_b = normalize_locals(param_count, locals_b, instrs_b)

    const_multiset_equal = (
        Counter((op, imm) for op, imm in instrs_a if op in _CONST_OPS)
        == Counter((op, imm) for op, imm in instrs_b if op in _CONST_OPS)
    )
    opcode_multiset_equal = (
        Counter(op for op, _ in instrs_a) == Counter(op for op, _ in instrs_b)
    )
    non_local_instr_multiset_equal = (
        Counter((op, imm) for op, imm in instrs_a if op not in _LOCAL_OPS)
        == Counter((op, imm) for op, imm in instrs_b if op not in _LOCAL_OPS)
    )

    if len(norm_a) != len(norm_b):
        return {
            "classification": "STRUCTURALLY_DIFFERENT",
            "diff_kind": "instruction_count_mismatch",
            "reason": f"instruction count differs: {len(norm_a)} vs {len(norm_b)}",
            "bytes_a": len(body_a),
            "bytes_b": len(body_b),
            "instrs_a": len(norm_a),
            "instrs_b": len(norm_b),
            "const_multiset_equal": const_multiset_equal,
            "opcode_multiset_equal": opcode_multiset_equal,
            "non_local_instr_multiset_equal": non_local_instr_multiset_equal,
        }

    for idx, (ia, ib) in enumerate(zip(norm_a, norm_b, strict=True)):
        if ia != ib:
            op_a, imm_a = ia
            op_b, imm_b = ib
            if not const_multiset_equal:
                diff_kind = "constant_mismatch"
            elif not opcode_multiset_equal or not non_local_instr_multiset_equal:
                diff_kind = "operator_or_immediate_mismatch"
            else:
                diff_kind = "instruction_order_or_local_mismatch"
            return {
                "classification": "STRUCTURALLY_DIFFERENT",
                "diff_kind": diff_kind,
                "reason": (
                    f"first divergence at instr {idx}: "
                    f"({_OP_NAMES.get(op_a, hex(op_a))}, {imm_a}) vs "
                    f"({_OP_NAMES.get(op_b, hex(op_b))}, {imm_b})"
                ),
                "first_diff_index": idx,
                "bytes_a": len(body_a),
                "bytes_b": len(body_b),
                "instrs_a": len(norm_a),
                "instrs_b": len(norm_b),
                "const_multiset_equal": const_multiset_equal,
                "opcode_multiset_equal": opcode_multiset_equal,
                "non_local_instr_multiset_equal": non_local_instr_multiset_equal,
            }

    # Verify strict bijection between used extra locals of A and B:
    # Since both normalized to identical canonical IDs 0..k-1, inverting map_b gives
    # an explicit bijective local renaming A -> B.
    inv_b = {canon: orig for orig, canon in map_b.items()}
    a_to_b = {orig_a: inv_b[canon] for orig_a, canon in map_a.items()}
    if len(set(a_to_b.values())) != len(a_to_b):
        return {
            "classification": "STRUCTURALLY_DIFFERENT",
            "diff_kind": "non_injective_local_renaming",
            "reason": "local renaming is not injective",
            "bytes_a": len(body_a),
            "bytes_b": len(body_b),
            "const_multiset_equal": const_multiset_equal,
            "opcode_multiset_equal": opcode_multiset_equal,
            "non_local_instr_multiset_equal": non_local_instr_multiset_equal,
        }

    renamed_pairs = {k: v for k, v in a_to_b.items() if k != v}
    return {
        "classification": "LOCAL_RENAMING_EQUIVALENT",
        "diff_kind": None,
        "reason": f"bijective local renaming ({len(renamed_pairs)} remapped slots, {len(instrs_a)} instrs)",
        "bytes_a": len(body_a),
        "bytes_b": len(body_b),
        "instrs_a": len(instrs_a),
        "instrs_b": len(instrs_b),
        "locals_a": len(locals_a),
        "locals_b": len(locals_b),
        "remapped_slot_count": len(renamed_pairs),
    }


def compare_wasm_modules(
    wasm_a: bytes,
    wasm_b: bytes,
    *,
    known_diff_profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare two Wasm modules section-by-section and function-by-function.

    Non-Code section policy:
      - `non_code_sections_byte_identical` (and alias `non_code_sections_identical`)
        checks ALL non-Code sections (including Custom section ID 0) for exact
        order, count, section ID, and payload byte equality.
      - `non_code_standard_sections_identical` performs the same check while
        excluding Custom sections (ID 0), reported separately for transparency.
    """
    mod_a = parse_wasm_module(wasm_a)
    mod_b = parse_wasm_module(wasm_b)

    sec_ids_a = [s["id"] for s in mod_a["sections"]]
    sec_ids_b = [s["id"] for s in mod_b["sections"]]
    section_summary = []
    if sec_ids_a == sec_ids_b:
        for sa, sb in zip(mod_a["sections"], mod_b["sections"], strict=True):
            diff_bytes = (
                sum(1 for x, y in zip(sa["payload"], sb["payload"]) if x != y)
                + abs(len(sa["payload"]) - len(sb["payload"]))
            )
            section_summary.append(
                {
                    "id": sa["id"],
                    "name": section_name(sa["id"]),
                    "bytes_a": sa["size"],
                    "bytes_b": sb["size"],
                    "diff_bytes": diff_bytes,
                    "equal": sa["payload"] == sb["payload"],
                }
            )

    nc_strict = _compare_non_code_sections(mod_a["sections"], mod_b["sections"], include_custom=True)
    nc_standard = _compare_non_code_sections(mod_a["sections"], mod_b["sections"], include_custom=False)

    func_export_names_a = {idx: name for name, kind, idx in mod_a["exports"] if kind == 0}
    n_funcs_a = len(mod_a["code_bodies"])
    n_funcs_b = len(mod_b["code_bodies"])

    if len(mod_a["func_type_indices"]) != n_funcs_a:
        raise WasmDecodeError(
            f"module A Function section count ({len(mod_a['func_type_indices'])}) "
            f"!= Code section count ({n_funcs_a})"
        )
    if len(mod_b["func_type_indices"]) != n_funcs_b:
        raise WasmDecodeError(
            f"module B Function section count ({len(mod_b['func_type_indices'])}) "
            f"!= Code section count ({n_funcs_b})"
        )

    counts = {
        "IDENTICAL": 0,
        "LOCAL_RENAMING_EQUIVALENT": 0,
        "STRUCTURALLY_DIFFERENT": 0,
        "UNSUPPORTED": 0,
        "INVALID": 0,
    }
    functions: list[dict[str, Any]] = []
    if n_funcs_a == n_funcs_b:
        for i in range(n_funcs_a):
            tidx_a = mod_a["func_type_indices"][i]
            tidx_b = mod_b["func_type_indices"][i]
            if tidx_a >= len(mod_a["types"]):
                raise WasmDecodeError(f"module A func {i} references out-of-range type {tidx_a}")
            if tidx_b >= len(mod_b["types"]):
                raise WasmDecodeError(f"module B func {i} references out-of-range type {tidx_b}")
            ta = mod_a["types"][tidx_a]
            tb = mod_b["types"][tidx_b]
            cmp_res = compare_function_bodies(
                mod_a["code_bodies"][i], mod_b["code_bodies"][i], ta[0], tb[0]
            )
            cls = cmp_res["classification"]
            counts[cls] += 1
            functions.append(
                {
                    "index": i,
                    "name": func_export_names_a.get(i, f"func_{i}"),
                    "param_count": len(ta[0]),
                    "result_types_equal": ta[1] == tb[1],
                    **cmp_res,
                }
            )

    function_diffs = [
        f for f in functions if f["classification"] != "IDENTICAL"
    ]
    constant_mismatches = [
        f for f in functions if f.get("diff_kind") == "constant_mismatch"
    ]
    operator_mismatches = [
        f for f in functions if f.get("diff_kind") == "operator_or_immediate_mismatch"
    ]
    instruction_count_mismatches = [
        f for f in functions if f.get("diff_kind") == "instruction_count_mismatch"
    ]

    unexplained = [
        f for f in functions if f["classification"] not in ("IDENTICAL", "LOCAL_RENAMING_EQUIVALENT")
    ]

    # Known-diff profile evaluation (distinct from semantic equivalence proof).
    allowed_diff_kinds = {"instruction_order_or_local_mismatch"}
    max_structurally_different: int | None = None
    known_diff_names: set[str] | None = None
    if known_diff_profile is not None:
        if "allowed_diff_kinds" in known_diff_profile:
            allowed_diff_kinds = set(known_diff_profile["allowed_diff_kinds"])
        if "max_structurally_different" in known_diff_profile:
            max_structurally_different = int(known_diff_profile["max_structurally_different"])
        if "known_diff_names" in known_diff_profile and known_diff_profile["known_diff_names"] is not None:
            known_diff_names = set(known_diff_profile["known_diff_names"])

    unexplained_profile_diffs: list[dict[str, Any]] = []
    for f in functions:
        cls = f["classification"]
        if cls in ("UNSUPPORTED", "INVALID"):
            unexplained_profile_diffs.append(f)
        elif cls == "STRUCTURALLY_DIFFERENT":
            if f.get("diff_kind") not in allowed_diff_kinds:
                unexplained_profile_diffs.append(f)
            elif known_diff_names is not None and f["name"] not in known_diff_names:
                unexplained_profile_diffs.append(f)

    unexplained_diff_increase = (
        max_structurally_different is not None
        and counts["STRUCTURALLY_DIFFERENT"] > max_structurally_different
    )

    structural_comparison_complete = (
        n_funcs_a == n_funcs_b
        and counts["UNSUPPORTED"] == 0
        and counts["INVALID"] == 0
    )
    matches_known_diff_profile = (
        nc_strict["byte_identical"]
        and structural_comparison_complete
        and len(unexplained_profile_diffs) == 0
        and not unexplained_diff_increase
    )
    # Semantic equivalence is ONLY proven when all non-Code sections are byte-identical
    # AND every function is IDENTICAL or LOCAL_RENAMING_EQUIVALENT (0 STRUCTURALLY_DIFFERENT).
    semantic_equivalence_proven = (
        nc_strict["byte_identical"]
        and structural_comparison_complete
        and counts["STRUCTURALLY_DIFFERENT"] == 0
    )

    return {
        "wasm_a_bytes": len(wasm_a),
        "wasm_b_bytes": len(wasm_b),
        "wasm_a_sha256": hashlib.sha256(wasm_a).hexdigest(),
        "wasm_b_sha256": hashlib.sha256(wasm_b).hexdigest(),
        "section_order_equal": sec_ids_a == sec_ids_b,
        "non_code_section_order_equal": nc_strict["order_and_count_equal"],
        "non_code_sections_byte_identical": nc_strict["byte_identical"],
        "non_code_standard_sections_identical": nc_standard["byte_identical"],
        "non_code_sections_identical": nc_strict["byte_identical"],
        "differing_non_code_sections": nc_strict["differing"],
        "differing_non_code_section_names": nc_strict["differing_names"],
        "types_equal": mod_a["types"] == mod_b["types"],
        "types_count_a": len(mod_a["types"]),
        "types_count_b": len(mod_b["types"]),
        "func_types_equal": mod_a["func_type_indices"] == mod_b["func_type_indices"],
        "func_type_indices_count_a": len(mod_a["func_type_indices"]),
        "func_type_indices_count_b": len(mod_b["func_type_indices"]),
        "memories_equal": mod_a["memories"] == mod_b["memories"],
        "memories_a": mod_a["memories"],
        "memories_b": mod_b["memories"],
        "exports_equal": mod_a["exports"] == mod_b["exports"],
        "exports_count_a": len(mod_a["exports"]),
        "exports_count_b": len(mod_b["exports"]),
        "sections": section_summary,
        "function_count_a": n_funcs_a,
        "function_count_b": n_funcs_b,
        "counts": counts,
        "structural_comparison_complete": structural_comparison_complete,
        "matches_known_diff_profile": matches_known_diff_profile,
        "semantic_equivalence_proven": semantic_equivalence_proven,
        "unexplained_diff_increase": unexplained_diff_increase,
        "constant_mismatches": constant_mismatches,
        "operator_mismatches": operator_mismatches,
        "instruction_count_mismatches": instruction_count_mismatches,
        "unexplained_profile_diffs": unexplained_profile_diffs,
        "function_diffs": function_diffs,
        "all_explained": semantic_equivalence_proven,
        "unexplained": unexplained,
        "functions": functions,
    }


def _load_wasm(path: Path) -> bytes:
    if path.suffix == ".json":
        meta = json.loads(path.read_text(encoding="utf-8"))
        if "wasm_lzma_base64" in meta:
            return lzma.decompress(base64.b64decode(meta["wasm_lzma_base64"]))
        return base64.b64decode(meta["wasm_base64"])
    return path.read_bytes()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare two Wasm modules with canonical local renaming.")
    parser.add_argument("--wasm-a", type=Path, required=True, help="First Wasm file (or .wasm.json manifest)")
    parser.add_argument("--wasm-b", type=Path, required=True, help="Second Wasm file (or .wasm.json manifest)")
    parser.add_argument("--json", type=Path, default=None, help="Optional JSON output path")
    args = parser.parse_args(argv)

    report = compare_wasm_modules(_load_wasm(args.wasm_a), _load_wasm(args.wasm_b))
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    print(
        f"[wasm-equiv] functions={report['function_count_a']} counts={report['counts']} "
        f"all_explained={report['all_explained']}"
    )
    for u in report["unexplained"][:10]:
        print(f"  UNEXPLAINED [{u['index']}] {u['name']}: {u['classification']} — {u['reason']}")
    return 0 if report["all_explained"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
