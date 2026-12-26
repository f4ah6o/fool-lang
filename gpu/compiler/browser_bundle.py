#!/usr/bin/env python3
"""Draft 18: Static SSOT WGSL browser bundle exporter & 3-binding storage-pool packer.

Exports all WebGPU compute shaders required for full in-browser compilation
directly from the repository's Single Source of Truth modules:
  - gpu/compiler/wgsl.py          (Phase 1: tokenize, scan, scatter, brace, fn placement)
  - gpu/compiler/program_ir.py    (Phase 2: cap, ptok, decl, dup, call_scan, graph, closure, front, fixup)
  - gpu/compiler/program_wasm.py  (Phase 3: ops, offsets, totals, bytes, body/export entries, frame layout/funcs/bodies)

No shader is hand-copied or manually rewritten. For shaders whose storage buffer
count exceeds WebGPU's baseline ``maxStorageBuffersPerShaderStage = 8`` (such as
Chromium/Dawn SwiftShader), this module applies a mechanical, deterministic
3-binding storage-pool transform:
  - @group(0) @binding(0) var<storage, read>       fool_ro_pool: array<u32>;
  - @group(0) @binding(1) var<storage, read_write> fool_rw_pool: array<u32>;
  - @group(0) @binding(2) var<storage, read>       fool_pool_meta: array<u32>;

where ``fool_pool_meta[slot * 2u]`` is the u32 word offset into its pool and
``fool_pool_meta[slot * 2u + 1u]`` is the u32 word length for original binding
index ``slot``.

This bundle contains ONLY input-independent compiler shaders, binding metadata,
and language rule tables. It NEVER embeds per-input tokens, IR, Wasm, or answers.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

program_wasm = importlib.import_module("gpu.compiler.program_wasm")
wgsl = importlib.import_module("gpu.compiler.wgsl")

SCHEMA_VERSION = "fool-draft18-wgsl-bundle/1"
MAX_SCAN_LOG2 = 20  # offsets 1 .. 524288 (covers up to 1,048,576 elements)
DEFAULT_MAX_STORAGE_BINDINGS = 8

# Canonical language/v1.fool rule rows (flat u32):
#   ops   : '+' (43, prec=10, left=0, sem=1), '*' (42, prec=20, left=0, sem=2)
#   types : sem 1 (u32, u32 -> u32), sem 2 (u32, u32 -> u32)
V1_RULES_OPS = [43, 10, 0, 1, 42, 20, 0, 2]
V1_RULES_TYPES = [1, 1, 1, 1, 2, 1, 1, 1]

_BINDING_LINE_RE = re.compile(
    r"^(\s*)@group\(0\)\s+@binding\((\d+)\)\s+var<storage,\s*(read|read_write)>\s+"
    r"([A-Za-z_][A-Za-z0-9_]*)\s*:\s*array<([A-Za-z_][A-Za-z0-9_]*)>\s*;(.*)$"
)

_IDENT_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_"
)

_POOL_HEADER = (
    "@group(0) @binding(0) var<storage, read> fool_ro_pool: array<u32>;\n"
    "@group(0) @binding(1) var<storage, read_write> fool_rw_pool: array<u32>;\n"
    "@group(0) @binding(2) var<storage, read> fool_pool_meta: array<u32>;"
)


@dataclass(frozen=True)
class StorageBinding:
    slot: int
    name: str
    access: str  # "read" or "read_write"
    elem_type: str  # "u32" or "i32"

    @property
    def short_access(self) -> str:
        return "ro" if self.access == "read" else "rw"

    @property
    def pool_name(self) -> str:
        return "fool_ro_pool" if self.access == "read" else "fool_rw_pool"


def _is_ident_char(ch: str) -> bool:
    return ch in _IDENT_CHARS


def _find_matching_bracket(text: str, open_pos: int) -> int:
    """Find matching ']' for '[' at open_pos, skipping // line comments."""
    depth = 0
    i = open_pos
    n = len(text)
    while i < n:
        if text[i] == "/" and i + 1 < n and text[i + 1] == "/":
            nl = text.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        ch = text[i]
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError(f"Unmatched '[' at position {open_pos}")


def _rewrite_wgsl_body(body: str, by_name: dict[str, StorageBinding]) -> str:
    """Mechanically rewrite storage buffer accesses to pool accesses.

    Preserves // line comments verbatim, rewrites ``arrayLength(&name)`` to
    ``fool_pool_meta[slot*2+1]``, and recursively rewrites ``name[expr]`` to
    ``fool_ro_pool[fool_pool_meta[slot*2] + (expr)]`` or ``fool_rw_pool[...]``.
    """
    out: list[str] = []
    i = 0
    n = len(body)
    while i < n:
        # Preserve // line comments verbatim
        if body[i] == "/" and i + 1 < n and body[i + 1] == "/":
            nl = body.find("\n", i + 2)
            end = n if nl == -1 else nl + 1
            out.append(body[i:end])
            i = end
            continue

        ch = body[i]
        if (ch.isalpha() or ch == "_") and (i == 0 or not _is_ident_char(body[i - 1])):
            j = i + 1
            while j < n and _is_ident_char(body[j]):
                j += 1
            ident = body[i:j]

            # Handle arrayLength(&name)
            if ident == "arrayLength" and j < n and body[j] == "(":
                k = j + 1
                while k < n and body[k].isspace():
                    k += 1
                if k < n and body[k] == "&":
                    k += 1
                    while k < n and body[k].isspace():
                        k += 1
                    m = k
                    while m < n and _is_ident_char(body[m]):
                        m += 1
                    target = body[k:m]
                    p = m
                    while p < n and body[p].isspace():
                        p += 1
                    if target in by_name and p < n and body[p] == ")":
                        b = by_name[target]
                        out.append(f"fool_pool_meta[{b.slot * 2 + 1}u]")
                        i = p + 1
                        continue

            # Handle name[index_expr]
            if ident in by_name and j < n and body[j] == "[":
                b = by_name[ident]
                close_pos = _find_matching_bracket(body, j)
                inner_raw = body[j + 1 : close_pos]
                inner_rw = _rewrite_wgsl_body(inner_raw, by_name)
                access_expr = f"{b.pool_name}[fool_pool_meta[{b.slot * 2}u] + ({inner_rw})]"

                if b.elem_type == "i32":
                    # Check if this is a direct assignment `name[idx] = rhs;`
                    k = close_pos + 1
                    while k < n and body[k] in " \t":
                        k += 1
                    if k < n and body[k] == "=" and (k + 1 >= n or body[k + 1] != "="):
                        semi = body.find(";", k + 1)
                        if semi == -1:
                            raise ValueError(f"Expected ';' after assignment to i32 binding {ident}")
                        rhs_raw = body[k + 1 : semi].strip()
                        rhs_rw = _rewrite_wgsl_body(rhs_raw, by_name)
                        out.append(f"{access_expr} = bitcast<u32>({rhs_rw});")
                        i = semi + 1
                        continue
                    out.append(f"bitcast<i32>({access_expr})")
                    i = close_pos + 1
                    continue

                out.append(access_expr)
                i = close_pos + 1
                continue

            out.append(ident)
            i = j
            continue

        out.append(ch)
        i += 1
    return "".join(out)


def pack_wgsl_storage_pools(
    wgsl_code: str,
    max_storage_bindings: int = DEFAULT_MAX_STORAGE_BINDINGS,
) -> dict[str, Any]:
    """Mechanically pack >max_storage_bindings storage buffers into 3 bindings."""
    lines = wgsl_code.splitlines()
    bindings: list[StorageBinding] = []
    binding_line_indices: set[int] = set()

    for idx, line in enumerate(lines):
        m = _BINDING_LINE_RE.match(line)
        if m:
            slot = int(m.group(2))
            access = m.group(3)
            name = m.group(4)
            elem_type = m.group(5)
            bindings.append(StorageBinding(slot=slot, name=name, access=access, elem_type=elem_type))
            binding_line_indices.add(idx)

    bindings_sorted = sorted(bindings, key=lambda b: b.slot)
    binding_meta = [
        {
            "slot": b.slot,
            "name": b.name,
            "access": b.short_access,
            "elem_type": b.elem_type,
        }
        for b in bindings_sorted
    ]

    if len(bindings_sorted) <= max_storage_bindings:
        return {
            "packed": False,
            "original_binding_count": len(bindings_sorted),
            "binding_count": len(bindings_sorted),
            "bindings": binding_meta,
            "code": wgsl_code,
        }

    expected_slots = list(range(len(bindings_sorted)))
    actual_slots = [b.slot for b in bindings_sorted]
    if actual_slots != expected_slots:
        raise ValueError(f"Non-contiguous storage binding slots: {actual_slots}")

    by_name = {b.name: b for b in bindings_sorted}
    first_idx = min(binding_line_indices)
    rebuilt_lines: list[str] = []
    for idx, line in enumerate(lines):
        if idx in binding_line_indices:
            if idx == first_idx:
                rebuilt_lines.append(_POOL_HEADER)
            continue
        rebuilt_lines.append(line)

    stripped_body = "\n".join(rebuilt_lines) + ("\n" if wgsl_code.endswith("\n") else "")
    packed_code = _rewrite_wgsl_body(stripped_body, by_name)

    return {
        "packed": True,
        "original_binding_count": len(bindings_sorted),
        "binding_count": 3,
        "bindings": binding_meta,
        "code": packed_code,
    }


def _extract_program_ir_constants() -> dict[str, Any]:
    """Extract WGSL strings and constants from gpu/compiler/program_ir.py via AST.

    Avoids importing numpy/wgpu so the exporter runs identically in CPU-only
    and browser-integration environments while preserving 100% SSOT fidelity.
    """
    ir_path = ROOT / "gpu" / "compiler" / "program_ir.py"
    tree = ast.parse(ir_path.read_text(encoding="utf-8"), filename=str(ir_path))
    env: dict[str, Any] = {}

    def _eval(node: ast.AST) -> Any:
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name) and node.id in env:
            return env[node.id]
        if isinstance(node, ast.BinOp):
            left = _eval(node.left)
            right = _eval(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.FloorDiv):
                return left // right
        if isinstance(node, ast.Dict):
            return {_eval(k): _eval(v) for k, v in zip(node.keys, node.values) if k is not None}
        raise KeyError("unsupported expr")

    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            name = stmt.targets[0].id
            try:
                env[name] = _eval(stmt.value)
            except KeyError:
                pass
    return env


def build_browser_bundle(
    max_storage_bindings: int = DEFAULT_MAX_STORAGE_BINDINGS,
) -> dict[str, Any]:
    """Build the complete, deterministic, input-independent browser WGSL bundle."""
    pir = _extract_program_ir_constants()

    raw_shaders: list[tuple[str, str, str]] = [
        # Phase 1: gpu/compiler/wgsl.py
        ("tokenize", "gpu/compiler/wgsl.py", wgsl.tokenize_shader()),
        ("scatter_tokens", "gpu/compiler/wgsl.py", wgsl.scatter_tokens_shader()),
        ("init_brace", "gpu/compiler/wgsl.py", wgsl.init_brace_shader()),
        ("mark_fn", "gpu/compiler/wgsl.py", wgsl.mark_fn_shader()),
        ("scatter_fn", "gpu/compiler/wgsl.py", wgsl.scatter_fn_shader()),
    ]
    for k in range(MAX_SCAN_LOG2):
        off = 1 << k
        raw_shaders.append((f"scan_u32_{off}", "gpu/compiler/wgsl.py", wgsl.scan_u32_shader(off)))
        raw_shaders.append((f"scan_i32_{off}", "gpu/compiler/wgsl.py", wgsl.scan_i32_shader(off)))

    # Phase 2: gpu/compiler/program_ir.py
    pir_shader_names = (
        ("pir_cap", "_WGSL_CAP"),
        ("pir_ptok", "_WGSL_PTOK"),
        ("pir_decl", "_WGSL_DECL"),
        ("pir_dup", "_WGSL_DUP"),
        ("pir_call_scan", "_WGSL_CALL_SCAN"),
        ("pir_graph", "_WGSL_GRAPH"),
        ("pir_clo_init", "_WGSL_CLOSURE_INIT"),
        ("pir_clo_step", "_WGSL_CLOSURE_STEP"),
        ("pir_clo_finish", "_WGSL_CLOSURE_FINISH"),
        ("pir_front", "_WGSL_FRONT"),
        ("pir_fixup", "_WGSL_FIXUP"),
    )
    for key, var_name in pir_shader_names:
        if var_name not in pir or not isinstance(pir[var_name], str):
            raise RuntimeError(f"Missing SSOT WGSL constant {var_name} in gpu/compiler/program_ir.py")
        raw_shaders.append((key, "gpu/compiler/program_ir.py", pir[var_name]))

    # Phase 3: gpu/compiler/program_wasm.py
    pw_shader_fns = (
        ("program_ops", program_wasm.program_ops_shader),
        ("program_offsets", program_wasm.program_offsets_shader),
        ("program_totals", program_wasm.program_totals_shader),
        ("program_bytes", program_wasm.program_bytes_shader),
        ("program_body_entries", program_wasm.program_body_entries_shader),
        ("program_body_lens", program_wasm.program_body_lens_shader),
        ("program_frame_sizes", program_wasm.program_frame_sizes_shader),
        ("program_export_entries", program_wasm.program_export_entries_shader),
        ("program_frame_bodies", program_wasm.program_frame_bodies_shader),
        ("program_frame_funcs", program_wasm.program_frame_funcs_shader),
        ("program_frame_layout", program_wasm.program_frame_layout_shader),
    )
    for key, fn in pw_shader_fns:
        raw_shaders.append((key, "gpu/compiler/program_wasm.py", fn()))

    shaders: dict[str, Any] = {}
    packed_shader_names: list[str] = []
    for name, src_mod, raw_code in raw_shaders:
        packed_info = pack_wgsl_storage_pools(raw_code, max_storage_bindings=max_storage_bindings)
        final_code = packed_info["code"]
        raw_bytes = raw_code.encode("utf-8")
        final_bytes = final_code.encode("utf-8")
        if packed_info["packed"]:
            packed_shader_names.append(name)
        shaders[name] = {
            "source_module": src_mod,
            "packed": packed_info["packed"],
            "original_binding_count": packed_info["original_binding_count"],
            "binding_count": packed_info["binding_count"],
            "bindings": packed_info["bindings"],
            "original_sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "sha256": hashlib.sha256(final_bytes).hexdigest(),
            "bytes": len(final_bytes),
            "code": final_code,
        }

    bundle: dict[str, Any] = {
        "schemaVersion": SCHEMA_VERSION,
        "source_modules": [
            "gpu/compiler/wgsl.py",
            "gpu/compiler/program_ir.py",
            "gpu/compiler/program_wasm.py",
        ],
        "max_storage_bindings": max_storage_bindings,
        "max_scan_log2": MAX_SCAN_LOG2,
        "shader_count": len(shaders),
        "packed_shader_count": len(packed_shader_names),
        "packed_shaders": packed_shader_names,
        "constants": {
            "WORKGROUP_SIZE": wgsl.WORKGROUP_SIZE,
            "MAX_FUNCTIONS": int(pir["MAX_FUNCTIONS"]),
            "MAX_PARAMS": int(pir["MAX_PARAMS"]),
            "MAX_NAME_BYTES": int(pir["MAX_NAME_BYTES"]),
            "ROW_WORDS": int(pir["_ROW_WORDS"]),
            "DECL_FIELDS": int(pir["_DECL_FIELDS"]),
            "BOUND_FIELDS": int(pir["_BOUND_FIELDS"]),
            "CALL_FIELDS": int(pir["_CALL_FIELDS"]),
            "RES_FIELDS": int(pir["_RES_FIELDS"]),
            "INSTR_FIELDS": program_wasm.INSTR_FIELDS,
            "FUNC_FIELDS": program_wasm.FUNC_FIELDS,
            "INSTR_BYTES_MAX": program_wasm.INSTR_BYTES_MAX,
            "FRAME_SLACK": program_wasm.FRAME_SLACK,
            "FI_COUNT": program_wasm.FI_COUNT,
            "DIAG_CODES": {str(k): v for k, v in pir["_DIAG_CODES"].items()},
            "CAP_CAUSES": {str(k): v for k, v in pir["_CAP_CAUSES"].items()},
            "TYPE_NAMES": {str(k): v for k, v in pir["_TYPE_NAMES"].items()},
        },
        "rules": {
            "source": "language/v1.fool",
            "ops": list(V1_RULES_OPS),
            "types": list(V1_RULES_TYPES),
        },
        "shaders": shaders,
    }
    return bundle


def serialize_bundle(bundle: dict[str, Any]) -> str:
    return json.dumps(bundle, sort_keys=True, indent=2) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Static SSOT WGSL browser bundle exporter (Draft 18)"
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Write the deterministic WGSL bundle JSON to this path.",
    )
    parser.add_argument(
        "--check",
        type=Path,
        default=None,
        help="Verify that the given JSON file matches a fresh SSOT export byte-for-byte.",
    )
    parser.add_argument(
        "--check-determinism",
        action="store_true",
        help="Export twice in memory and verify byte-identical SHA-256.",
    )
    parser.add_argument(
        "--max-storage-bindings",
        type=int,
        default=DEFAULT_MAX_STORAGE_BINDINGS,
        help="Storage buffer binding limit before mechanical 3-binding pool packing (default: 8).",
    )
    args = parser.parse_args(argv)

    bundle = build_browser_bundle(max_storage_bindings=args.max_storage_bindings)
    text = serialize_bundle(bundle)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()

    if args.check_determinism:
        text2 = serialize_bundle(build_browser_bundle(max_storage_bindings=args.max_storage_bindings))
        if text != text2:
            print("ERROR: browser WGSL bundle export is non-deterministic", file=sys.stderr)
            return 1
        print(
            json.dumps(
                {
                    "status": "PASS",
                    "deterministic": True,
                    "shader_count": bundle["shader_count"],
                    "packed_shader_count": bundle["packed_shader_count"],
                    "packed_shaders": bundle["packed_shaders"],
                    "bytes": len(text.encode("utf-8")),
                    "sha256": digest,
                },
                indent=2,
            )
        )
        return 0

    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
        print(
            f"[browser_bundle] wrote {args.out} ({len(text.encode('utf-8'))} bytes, "
            f"{bundle['shader_count']} shaders, {bundle['packed_shader_count']} packed, sha256={digest})"
        )

    if args.check is not None:
        if not args.check.is_file():
            print(f"ERROR: bundle file not found: {args.check}", file=sys.stderr)
            return 1
        existing = args.check.read_text(encoding="utf-8")
        if existing != text:
            existing_sha = hashlib.sha256(existing.encode("utf-8")).hexdigest()
            print(
                f"ERROR: bundle mismatch for {args.check}: "
                f"expected sha256={digest}, found sha256={existing_sha}",
                file=sys.stderr,
            )
            return 1
        print(
            f"[browser_bundle] check PASS: {args.check} matches fresh SSOT export "
            f"({bundle['shader_count']} shaders, sha256={digest})"
        )

    if args.out is None and args.check is None:
        print(
            json.dumps(
                {
                    "schemaVersion": bundle["schemaVersion"],
                    "shader_count": bundle["shader_count"],
                    "packed_shader_count": bundle["packed_shader_count"],
                    "packed_shaders": bundle["packed_shaders"],
                    "bytes": len(text.encode("utf-8")),
                    "sha256": digest,
                },
                indent=2,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
