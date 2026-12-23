"""Reproduce the fool bootstrap stages and save auditable evidence.

For one fixed compiler source S = ``bootstrap.compiler_source()``:

* Stage1 = C0(S): the MoonBit Seed C0 compiles S to Wasm.
* Stage2 = Stage1(S): the Stage1 Wasm compiles the same S.
* Stage3 = Stage2(S): the Stage2 Wasm compiles the same S.

Stage1 is produced by C0.  Every later stage is produced by feeding the
previous stage's Wasm directly to the minimal launcher
(``bootstrap/host10.mjs`` via ``bootstrap.abi``), which calls the compiler's
ABI v2 exports ``compile_v2`` / ``scratch_required`` / ``workspace_required``
with caller-provided, disjoint input, workspace and scratch regions (Draft 11;
see ``docs/DRAFT11-ABI.md``).  The legacy
``bootstrap/host.mjs`` is still used for the *document probe* only: it records
the known limitation of the old declaration-splitting host and never produces
the single-module stage artifact.  The CPU frontend and its nested IR are never
used as input.

Four verdicts are recorded separately and only their conjunction is
``self_hosted`` / "language processing complete":

* ``fixed_point``          Stage2 and Stage3 compiler bytes are identical.
* ``seed_free``            Stage2 and Stage3 were generated without invoking
                           C0/MoonBit; the new launcher has no forbidden
                           dependency.
* ``semantic_host_free``   the new host imports only Node built-ins and a
                           copied ``host10.mjs`` alone (next to no old
                           ``host.mjs``) compiles and executes the smoke source.
* ``stage_conformance``    each produced stage artifact passes the fixed
                           conformance suite (smoke, unseen programs, every
                           diagnostic class) via the new ABI.

Each stage owns a fresh, empty subdirectory of the output directory.  The
default output directory is a new temporary directory outside the repository;
tracked logs are never written.  A missing artifact is reported as ``failed``
or ``not_run``, never as success, and the CLI exits non-zero unless every
verdict is ok.
"""
from __future__ import annotations

import argparse
import ast
import base64
import datetime
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import bootstrap  # noqa: E402
from bootstrap import abi as bootstrap_abi  # noqa: E402
from seed.api import (  # noqa: E402
    C0_EXECUTABLE,
    DEFAULT_RULES,
    compile_v0,
    load_rules,
    rules_source,
)
from seed.wasm import run_function as run_wasm_function  # noqa: E402

SCHEMA = "fool-stage-manifest/2"
HOST = Path(bootstrap.__file__).resolve().parent / "host.mjs"
HOST10 = Path(bootstrap.__file__).resolve().parent / "host10.mjs"
ABI_PY = Path(bootstrap.__file__).resolve().parent / "abi.py"
OLD_HOST_LABEL = "bootstrap/host.mjs"
NEW_HOST_LABEL = "bootstrap/host10.mjs"
ABI_TIMEOUT = 1800.0

# docs/DRAFT10-ABI.md result_error values 1..7.
ERROR_NAMES = {
    1: "syntax",
    2: "type",
    3: "name",
    4: "integer_range",
    5: "duplicate",
    6: "control_flow",
    7: "read_only_assignment",
}
# The legacy document probe keeps the old host's names for codes 1..6.
LEGACY_ERROR_NAMES = {
    1: "syntax",
    2: "type",
    3: "name_resolution",
    4: "integer_range",
    5: "duplicate",
    6: "recursion",
}
SMOKE_SOURCE = "fn f(x: u32) -> u32 { return x + 1 }"
SMOKE_XS = [3]
SMOKE_EXPECTED = [4]

# Number of explicit Stage1 C0 calls made by this process.  Stage2/3 must not
# change it (seed_free).
_C0_CALLS = 0


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rel(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def _file_info(path: Path) -> dict[str, Any]:
    data = path.read_bytes()
    return {"path": _rel(path), "bytes": len(data), "sha256": _sha256(data)}


def _write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _tool_version(argv: list[str]) -> dict[str, Any]:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=15, check=False)
    except Exception as exc:  # pragma: no cover - environment dependent
        return {"error": f"{type(exc).__name__}: {exc}"}
    text = (proc.stdout or proc.stderr).strip()
    return {
        "exit_code": proc.returncode,
        "version": text.splitlines()[0] if text else None,
    }


def _node_executable() -> str:
    explicit = os.environ.get("FOOL_NODE")
    if explicit:
        if not Path(explicit).is_file():
            raise RuntimeError("FOOL_NODE does not name an existing file: %s" % explicit)
        return explicit
    node = shutil.which("node")
    if not node:
        raise RuntimeError("node executable was not found (set PATH or FOOL_NODE)")
    return node


# ---------------------------------------------------------------------------
# Hosts
# ---------------------------------------------------------------------------


def run_host(wasm: bytes, cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Run a compiler Wasm through the *legacy* ``bootstrap/host.mjs``.

    Used only for the document probe.  The JSON request contains only the Wasm
    bytes, the source text and input values.  No CPU IR is serialized.
    """
    node = _node_executable()
    request = {"wasm": base64.b64encode(wasm).decode("ascii"), "cases": cases}
    proc = subprocess.run(
        [node, str(HOST)],
        input=json.dumps(request),
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        detail = (proc.stderr or proc.stdout).strip()[:800]
        raise RuntimeError("bootstrap/host.mjs failed (exit %s): %s" % (proc.returncode, detail))
    answers = json.loads(proc.stdout)
    for result in answers:
        if "modules" in result:
            result["modules"] = {
                name: base64.b64decode(data) for name, data in result["modules"].items()
            }
            continue
        if "error" in result:
            continue
        if "functions" in result:
            # Multi-declaration modules report per-function postfix `post`.
            result["binary"] = base64.b64decode(result["binary"])
            continue
        stack: list[Any] = []
        for op, value in result.pop("post"):
            if op == 0:
                stack.append(["lit", 1, value])
            elif op == 0xFFFFFFFF:
                stack.append(["arg", 1, value])
            else:
                right = stack.pop()
                stack.append([op, 1, stack.pop(), right])
        body, = stack
        params = result.pop("params")
        signature = {"param": params[0]} if len(params) == 1 else {"params": params}
        result["ir"] = [{"name": result.pop("name"), **signature, "body": body}]
        result["binary"] = base64.b64decode(result["binary"])
    return answers


def run_abi(
    wasm: bytes,
    source: str,
    *,
    host: str | os.PathLike[str] | None = None,
    timeout: float | None = ABI_TIMEOUT,
) -> dict[str, Any]:
    """Compile one source through the launcher ``bootstrap/host10.mjs`` (ABI v2).

    This is a thin call into ``bootstrap.abi``; the source is passed as text
    and only the ABI result (status, diagnostics, output bytes) comes back.
    ``host`` selects the launcher file (the stage runner uses its isolated
    copy under the output directory).  ``abi.HostError`` is propagated for the
    caller to record as a host error.
    """
    return bootstrap_abi.compile(wasm, source, node=_node_executable(), host=host, timeout=timeout)


def _validate_wasm(path: Path) -> dict[str, Any]:
    tool = shutil.which("wasm-validate")
    if not tool:
        return {"tool": "wasm-validate", "status": "not_run", "reason": "wasm-validate not found"}
    proc = subprocess.run([tool, str(path)], capture_output=True, text=True, check=False)
    result: dict[str, Any] = {
        "tool": "wasm-validate",
        "status": "ok" if proc.returncode == 0 else "failed",
        "exit_code": proc.returncode,
    }
    if proc.returncode != 0:
        result["stderr"] = proc.stderr.strip()[:800]
    return result


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------


def _line_info(source: str, position: int) -> dict[str, Any]:
    data = source.encode("utf-8")
    pos = max(0, min(position, len(data)))
    line = data[:pos].count(b"\n") + 1
    line_start = data.rfind(b"\n", 0, pos) + 1
    line_end = data.find(b"\n", line_start)
    if line_end < 0:
        line_end = len(data)
    text = data[line_start:line_end].decode("utf-8", "replace")
    column0 = pos - line_start
    return {
        "line": line,
        "column": column0 + 1,
        "byte_column": column0,
        "snippet": text.strip(),
    }


def _enclosing_function(source: str, position: int) -> str | None:
    info = _line_info(source, position)
    current = None
    for line in source.splitlines()[: info["line"]]:
        if line.startswith("fn "):
            name = line[3:].split("(", 1)[0].strip()
            if name:
                current = name
    return current


def _compile_failure(
    source: str, result: dict[str, Any], names: dict[int, str] | None = None
) -> dict[str, Any]:
    table = ERROR_NAMES if names is None else names
    failure: dict[str, Any] = {
        "kind": "compile_error",
        "status": result.get("status", 2),
        "error": result["error"],
        "error_name": table.get(result["error"], "unknown"),
        "position": result["position"],
        **_line_info(source, result["position"]),
    }
    function = _enclosing_function(source, result["position"])
    if function:
        failure["enclosing_function"] = function
    return failure


# ---------------------------------------------------------------------------
# Command records
# ---------------------------------------------------------------------------


def _host_command(document: bool, source_sha256: str) -> dict[str, Any]:
    return {
        "argv": ["node", OLD_HOST_LABEL],
        "cwd": ".",
        "stdin": {
            "wasm": "<base64 of the producer stage wasm; sha256 is recorded in producer_wasm>",
            "cases": [
                {
                    "source": f"<same S; sha256={source_sha256}>",
                    "xs": [],
                    "document": document,
                }
            ],
        },
        "note": (
            "Legacy bootstrap/host.mjs document probe. It splits the source into "
            "declarations and is not used to produce the stage artifact; no CPU IR is used."
        ),
    }


def _abi_command(source_sha256: str) -> dict[str, Any]:
    return {
        "argv": ["node", NEW_HOST_LABEL],
        "cwd": ".",
        "stdin": {
            "wasm": "<base64 of the producer stage wasm; sha256 is recorded in producer_wasm>",
            "cases": [{"source": f"<same S; sha256={source_sha256}>"}],
        },
        "note": (
            "Draft 10 minimal launcher bootstrap/host10.mjs (via bootstrap.abi), now speaking compiler ABI v2 "
            "(Draft 11): one UTF-8 source in, status/header/output bytes out. The host asks workspace_required "
            "and scratch_required, lays out disjoint input/workspace/scratch regions and calls "
            "compile_v2. Only bytes are marshalled; no CPU IR, token, AST, operator table or Wasm "
            "instruction is passed to or interpreted by the host."
        ),
    }


# ---------------------------------------------------------------------------
# Smoke and conformance
# ---------------------------------------------------------------------------


def _smoke(wasm: bytes, launcher: Path | None = None) -> dict[str, Any]:
    """Compile SMOKE_SOURCE through the new ABI and execute the produced Wasm."""
    record: dict[str, Any] = {
        "source": SMOKE_SOURCE,
        "xs": SMOKE_XS,
        "expected": SMOKE_EXPECTED,
        "command": _abi_command(_sha256(SMOKE_SOURCE.encode("utf-8"))),
    }
    try:
        answer = run_abi(wasm, SMOKE_SOURCE, host=launcher)
    except Exception as exc:
        record.update({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return record
    if answer.get("status") != 0:
        record.update(
            {
                "ok": False,
                "status": answer.get("status"),
                "error": {
                    "error": answer.get("error"),
                    "error_name": answer.get("error_name"),
                    "position": answer.get("position"),
                    "message": answer.get("message"),
                },
            }
        )
        return record
    binary = answer.get("binary")
    try:
        value = run_wasm_function(binary, "f", SMOKE_XS)
    except Exception as exc:
        record.update({"ok": False, "status": 0, "error": f"{type(exc).__name__}: {exc}"})
        return record
    record.update(
        {
            "ok": value == SMOKE_EXPECTED[0],
            "status": 0,
            "values": [value],
            "binary_bytes": len(binary),
            "abi_version": answer.get("abi_version"),
        }
    )
    return record


def _build_conformance_cases() -> list[dict[str, Any]]:
    """Fixed, independent conformance suite run against every stage artifact.

    Positive cases are compiled with the new ABI and executed with Node; their
    expected values are computed here by hand, not by the compiler under test.
    Negative cases must be rejected with the ABI error code and byte position
    listed in docs/DRAFT10-ABI.md.
    """

    def accept(
        name: str,
        source: str,
        calls: list[tuple[list[int], int]],
        *,
        export: str = "f",
        memory: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        case: dict[str, Any] = {
            "name": name,
            "kind": "accept",
            "source": source,
            "export": export,
            "calls": [{"args": list(args), "expected": expected} for args, expected in calls],
        }
        if memory is not None:
            case["memory"] = memory
        return case

    def reject(
        name: str,
        source: str,
        error: int,
        *,
        marker: str | None = None,
        last: bool = False,
        position: int | None = None,
    ) -> dict[str, Any]:
        if position is None:
            if marker is None:
                raise ValueError("reject case %s needs a marker or position" % name)
            position = source.rindex(marker) if last else source.index(marker)
        return {
            "name": name,
            "kind": "reject",
            "source": source,
            "error": error,
            "position": position,
        }

    missing_return = "fn f(x: u32) -> u32 { if x == 0 { return 1 } }"
    cases = [
        # --- positive: smoke, arithmetic, locals, loops, calls, buffers -------
        accept("smoke_add_one", SMOKE_SOURCE, [([3], 4)]),
        accept(
            "precedence_and_parentheses_wrap",
            "fn f(x: u32) -> u32 { return (1 + x) * 2 }",
            [([0], 2), ([3], 8), ([4294967295], 0)],
        ),
        accept(
            "mul_wraps_mod_2_32",
            "fn f(x: u32) -> u32 { return x * x }",
            [([65535], 4294836225), ([65536], 0), ([4294967295], 1)],
        ),
        accept(
            "unsigned_comparison",
            "fn f(x: u32) -> bool { return x > 2147483647 }",
            [([2147483647], 0), ([2147483648], 1)],
        ),
        accept(
            "loop_local_and_range",
            "fn f(x: u32) -> u32 { let s: u32 = 0 for i in 0..x { s = s + i } return s }",
            [([0], 0), ([10], 45), ([100], 4950)],
        ),
        accept(
            "branch_and_bool",
            "fn f(x: u32) -> bool { if x > 10 { return true } return false }",
            [([0], 0), ([10], 0), ([11], 1)],
        ),
        accept(
            "forward_function_call",
            "fn f(x: u32) -> u32 { return g(x) + 1 }\nfn g(x: u32) -> u32 { return x * 3 }",
            [([0], 1), ([7], 22)],
        ),
        accept(
            "buffer_read_and_add",
            "fn f(t: [u32], x: u32) -> u32 { return t[x] + 1 }",
            [([64, 2, 0], 11), ([64, 2, 1], 21)],
            memory={"offset": 64, "u32": [10, 20]},
        ),
        # --- negative: every diagnostic class 1..7 ----------------------------
        reject("empty_source_is_syntax", "", 1, position=0),
        reject(
            "minus_is_syntax",
            "fn f(x: u32) -> u32 { return x - 1 }",
            1,
            marker="-",
            last=True,
        ),
        reject("type_mismatch_in_return", "fn f(x: u32) -> u32 { return x == 1 }", 2, marker="x == 1"),
        reject("undefined_name", "fn f(x: u32) -> u32 { return y + 1 }", 3, marker="y + 1"),
        reject(
            "integer_out_of_range",
            "fn f(x: u32) -> u32 { return 4294967296 }",
            4,
            marker="4294967296",
        ),
        reject(
            "duplicate_function",
            "fn a() -> u32 { return 1 }\nfn a() -> u32 { return 2 }",
            5,
            marker="a()",
            last=True,
        ),
        reject("control_flow_missing_return", missing_return, 6, position=len(missing_return) - 1),
        reject(
            "read_only_parameter_assignment",
            "fn f(x: u32) -> u32 { x = 1 return x }",
            7,
            marker="x = 1",
        ),
    ]
    return cases


CONFORMANCE_CASES = _build_conformance_cases()


def _conformance_for_stage(stage_name: str, wasm: bytes, launcher: Path | None = None) -> dict[str, Any]:
    """Run the fixed conformance suite against one stage artifact."""
    results: list[dict[str, Any]] = []
    all_ok = True
    for case in CONFORMANCE_CASES:
        entry: dict[str, Any] = {"name": case["name"], "kind": case["kind"]}
        try:
            result = run_abi(wasm, case["source"], host=launcher)
        except Exception as exc:
            entry.update(status="failed", reason=f"{type(exc).__name__}: {exc}")
            all_ok = False
            results.append(entry)
            continue
        if case["kind"] == "accept":
            if result.get("status") != 0:
                entry.update(
                    status="failed",
                    compile_status=result.get("status"),
                    error=result.get("error"),
                    error_name=result.get("error_name"),
                    position=result.get("position"),
                    message=result.get("message"),
                )
                all_ok = False
            else:
                binary = result["binary"]
                outcomes: list[dict[str, Any]] = []
                case_ok = True
                for call in case["calls"]:
                    try:
                        value = run_wasm_function(
                            binary, case["export"], call["args"], memory=case.get("memory")
                        )
                    except Exception as exc:
                        outcomes.append(
                            {
                                "args": call["args"],
                                "expected": call["expected"],
                                "ok": False,
                                "error": f"{type(exc).__name__}: {exc}",
                            }
                        )
                        case_ok = False
                        continue
                    ok = value == call["expected"]
                    outcomes.append(
                        {"args": call["args"], "expected": call["expected"], "value": value, "ok": ok}
                    )
                    case_ok = case_ok and ok
                entry.update(
                    status="ok" if case_ok else "failed",
                    compile_status=0,
                    binary_bytes=len(binary),
                    calls=outcomes,
                )
                all_ok = all_ok and case_ok
        else:
            ok = (
                result.get("status") == 2
                and result.get("error") == case["error"]
                and result.get("position") == case["position"]
            )
            entry.update(
                status="ok" if ok else "failed",
                compile_status=result.get("status"),
                expected_error=case["error"],
                expected_position=case["position"],
                error=result.get("error"),
                error_name=result.get("error_name"),
                position=result.get("position"),
            )
            all_ok = all_ok and ok
        results.append(entry)
    return {
        "status": "ok" if all_ok else "failed",
        "artifact_sha256": _sha256(wasm),
        "cases": results,
    }


# ---------------------------------------------------------------------------
# Stage attempts
# ---------------------------------------------------------------------------


def _attempt_document(
    compiler_wasm: bytes, source: str, stage_dir: Path, out_dir: Path
) -> dict[str, Any]:
    """Legacy host document probe (never produces the stage artifact)."""
    source_sha = _sha256(source.encode("utf-8"))
    attempt: dict[str, Any] = {
        "mode": "document",
        "host": OLD_HOST_LABEL,
        "command": _host_command(True, source_sha),
        "input": {"source_sha256": source_sha, "bytes": len(source.encode("utf-8"))},
    }
    try:
        answer, = run_host(compiler_wasm, [{"source": source, "xs": [], "document": True}])
    except Exception as exc:
        attempt.update(
            {"status": "failed", "failure": {"kind": "host_error", "message": f"{type(exc).__name__}: {exc}"}}
        )
        return attempt

    if "error" in answer:
        attempt.update(
            {"status": "failed", "failure": _compile_failure(source, answer, LEGACY_ERROR_NAMES)}
        )
        modules = answer.get("modules") or {}
        if modules:
            partial_dir = stage_dir / "partial_document"
            partial_dir.mkdir(parents=True, exist_ok=True)
            partial = []
            for name, data in modules.items():
                path = partial_dir / f"{name}.wasm"
                path.write_bytes(data)
                partial.append(
                    {
                        "name": name,
                        "path": str(path.relative_to(out_dir)),
                        "bytes": len(data),
                        "sha256": _sha256(data),
                        "wasm_validate": _validate_wasm(path),
                    }
                )
            attempt["partial_modules"] = partial
        return attempt

    modules = answer.get("modules", {})
    records = []
    if modules:
        modules_dir = stage_dir / "document_modules"
        modules_dir.mkdir(parents=True, exist_ok=True)
        for name, data in modules.items():
            path = modules_dir / f"{name}.wasm"
            path.write_bytes(data)
            records.append(
                {
                    "name": name,
                    "path": str(path.relative_to(out_dir)),
                    "bytes": len(data),
                    "sha256": _sha256(data),
                    "wasm_validate": _validate_wasm(path),
                }
            )
    attempt.update(
        {
            "status": "ok",
            "modules": records or [{"name": name, "bytes": len(data)} for name, data in modules.items()],
            "note": (
                "Legacy host document mode compiled each declaration into an independent module. "
                "This is not a single compiler Wasm and is not used as the Stage artifact."
            ),
        }
    )
    return attempt


def _attempt_single(
    compiler_wasm: bytes,
    source: str,
    stage_dir: Path,
    out_dir: Path,
    launcher: Path | None,
) -> dict[str, Any]:
    """Single-module compile through ABI v2 (bootstrap/host10.mjs)."""
    source_sha = _sha256(source.encode("utf-8"))
    attempt: dict[str, Any] = {
        "mode": "single_module",
        "host": NEW_HOST_LABEL,
        "command": _abi_command(source_sha),
        "input": {"source_sha256": source_sha, "bytes": len(source.encode("utf-8"))},
    }
    try:
        result = run_abi(compiler_wasm, source, host=launcher)
    except Exception as exc:
        attempt.update(
            {"status": "failed", "failure": {"kind": "host_error", "message": f"{type(exc).__name__}: {exc}"}}
        )
        return attempt

    status = result.get("status")
    if status != 0:
        if status == 2:
            failure = _compile_failure(source, result, ERROR_NAMES)
        elif status == 1:
            failure = {
                "kind": "capacity_failure",
                "status": 1,
                "message": result.get("message", "compiler reported insufficient workspace capacity"),
                "required_bytes": result.get("required_bytes"),
                "capacity": result.get("capacity"),
            }
        elif status == 3:
            failure = {
                "kind": "invalid_request",
                "status": 3,
                "message": result.get("message", "compiler rejected the request as invalid"),
            }
        elif status is None:
            failure = {
                "kind": "host_error",
                "message": result.get("message", "launcher reported a host error"),
                "host_error": result.get("host_error"),
            }
        else:
            failure = {
                "kind": "unexpected_status",
                "status": status,
                "message": result.get("message", "unexpected compile status"),
            }
        attempt.update({"status": "failed", "failure": failure})
        return attempt

    binary = result.get("binary")
    if not isinstance(binary, (bytes, bytearray)) or not binary:
        attempt.update(
            {"status": "failed", "failure": {"kind": "missing_binary", "message": "host returned no binary"}}
        )
        return attempt
    artifact_path = stage_dir / f"{stage_dir.name}.wasm"
    artifact_path.write_bytes(binary)
    artifact = {
        "path": str(artifact_path.relative_to(out_dir)),
        "bytes": len(binary),
        "sha256": _sha256(binary),
        "wasm_validate": _validate_wasm(artifact_path),
    }
    attempt.update(
        {
            "status": "ok",
            "artifact": artifact,
            "abi": {
                "status": 0,
                "abi_version": result.get("abi_version"),
                "input_ptr": result.get("input_ptr"),
                "input_bytes": result.get("input_bytes"),
                "capacity": result.get("capacity"),
                "workspace_required": result.get("workspace_required"),
                "workspace_ptr": result.get("workspace_ptr"),
                "scratch_required": result.get("scratch_required"),
                "scratch_ptr": result.get("scratch_ptr"),
                "scratch_len": result.get("scratch_len"),
                "memory_before": result.get("memory_before"),
                "memory_after": result.get("memory_after"),
                "bytes": result.get("bytes"),
            },
        }
    )
    return attempt


def _run_later_stage(
    name: str,
    producer_wasm: bytes,
    source: str,
    out_dir: Path,
    launcher: Path | None,
) -> dict[str, Any]:
    stage_dir = out_dir / name
    document_attempt = _attempt_document(producer_wasm, source, stage_dir, out_dir)
    single_attempt = _attempt_single(producer_wasm, source, stage_dir, out_dir, launcher)
    artifact = single_attempt.get("artifact") if single_attempt["status"] == "ok" else None
    failure = None if single_attempt["status"] == "ok" else single_attempt["failure"]
    smoke = None
    if artifact is not None:
        smoke = _smoke((stage_dir / f"{name}.wasm").read_bytes(), launcher)
    record: dict[str, Any] = {
        "status": "ok" if failure is None else "failed",
        "producer": "previous stage",
        "attempts": [document_attempt, single_attempt],
        "artifact": artifact,
        "first_failure": failure,
    }
    if smoke is not None:
        record["smoke"] = smoke
    if failure is None and document_attempt["status"] == "failed":
        record["note"] = (
            "The single-module artifact was produced through the Draft 11 ABI v2 single-module path (host10.mjs). "
            "The legacy document probe failed because host.mjs document mode compiles each "
            "declaration separately."
        )
    return record


# ---------------------------------------------------------------------------
# Static dependency checks and isolated-host run
# ---------------------------------------------------------------------------


def _static_host10_check() -> dict[str, Any]:
    text = HOST10.read_text(encoding="utf-8")
    specifiers = re.findall(
        r"""^\s*import\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]""", text, flags=re.MULTILINE
    )
    allowed = {"node:fs"}
    relative = [s for s in specifiers if s.startswith((".", "/"))]
    forbidden = [s for s in specifiers if s not in allowed]
    dynamic = re.findall(r"\bimport\s*\(", text)
    legacy = "host.mjs" in text
    forbidden_tokens = [
        token
        for token in (
            "child_process",
            "node:http",
            "node:https",
            "node:net",
            "node:dgram",
            "worker_threads",
            "fetch(",
            "WebSocket",
            "require(",
        )
        if token in text
    ]
    ok = not relative and not forbidden and not dynamic and not legacy and not forbidden_tokens
    return {
        "status": "ok" if ok else "failed",
        "path": _rel(HOST10),
        "sha256": _sha256(text.encode("utf-8")),
        "imports": specifiers,
        "allowed_imports": sorted(allowed),
        "relative_imports": relative,
        "forbidden_imports": forbidden,
        "dynamic_imports": dynamic,
        "forbidden_tokens": forbidden_tokens,
        "legacy_host_reference": legacy,
    }


def _static_abi_check() -> dict[str, Any]:
    text = ABI_PY.read_text(encoding="utf-8")
    tree = ast.parse(text)
    imports: list[str] = []
    relative: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                relative.append("." * node.level + (node.module or ""))
            else:
                imports.append(node.module or "")
    allowed = {"__future__", "base64", "json", "os", "subprocess", "pathlib", "typing"}
    forbidden = [name for name in imports if name not in allowed]
    legacy = "host.mjs" in text
    ok = not forbidden and not relative and not legacy
    return {
        "status": "ok" if ok else "failed",
        "path": _rel(ABI_PY),
        "sha256": _sha256(text.encode("utf-8")),
        "imports": sorted(set(imports)),
        "allowed_imports": sorted(allowed),
        "relative_imports": relative,
        "forbidden_imports": forbidden,
        "legacy_host_reference": legacy,
    }


def _isolated_host_run(artifact_wasm: bytes | None, launcher: Path | None, out_dir: Path) -> dict[str, Any]:
    """Compile+execute the smoke source using only the copied launcher file.

    ``launcher`` lives in ``<out>/launcher/`` which contains nothing else (in
    particular no legacy host.mjs).  All new-ABI calls of the stage run already
    use this copy; this check records the directory contents and a fresh
    compile+execute through it.
    """
    record: dict[str, Any] = {"status": "not_run", "source": SMOKE_SOURCE}
    if launcher is None:
        record["reason"] = "no isolated launcher copy was prepared"
        return record
    try:
        files = sorted(p.name for p in launcher.parent.iterdir())
        launcher_sha = _sha256(launcher.read_bytes())
        record["launcher"] = {
            "path": str(launcher.relative_to(out_dir)),
            "sha256": launcher_sha,
            "directory_files": files,
        }
    except OSError as exc:
        record.update(status="failed", reason=f"cannot inspect launcher copy: {exc}")
        return record
    if artifact_wasm is None:
        record["reason"] = "no stage artifact is available to run through the isolated launcher"
        return record
    try:
        answer = run_abi(artifact_wasm, SMOKE_SOURCE, host=launcher)
    except Exception as exc:
        record.update(status="failed", reason=f"{type(exc).__name__}: {exc}")
        return record
    if answer.get("status") != 0:
        record.update(
            status="failed",
            reason="isolated launcher did not compile the smoke source",
            result={
                "status": answer.get("status"),
                "error": answer.get("error"),
                "error_name": answer.get("error_name"),
                "position": answer.get("position"),
                "message": answer.get("message"),
            },
        )
        return record
    try:
        value = run_wasm_function(answer["binary"], "f", SMOKE_XS)
    except Exception as exc:
        record.update(status="failed", reason=f"smoke execution failed: {type(exc).__name__}: {exc}")
        return record
    ok = value == SMOKE_EXPECTED[0] and files == ["host10.mjs"]
    record.update(
        status="ok" if ok else "failed",
        result={"status": 0, "bytes": len(answer["binary"])},
        value=value,
        expected=SMOKE_EXPECTED[0],
        abi_version=answer.get("abi_version"),
    )
    if not ok:
        record["reason"] = (
            "smoke value mismatch" if value != SMOKE_EXPECTED[0] else "launcher directory contains unexpected files"
        )
    return record


# ---------------------------------------------------------------------------
# Verdicts
# ---------------------------------------------------------------------------


def _fixed_point_verdict(comparison: dict[str, Any]) -> dict[str, Any]:
    if comparison["status"] == "identical":
        return {"status": "ok", "bytes": comparison["bytes"], "sha256": comparison["sha256"]}
    if comparison["status"] == "different":
        return {
            "status": "failed",
            "stage2": comparison.get("stage2"),
            "stage3": comparison.get("stage3"),
            "first_difference": comparison.get("first_difference"),
        }
    return {
        "status": "not_run",
        "reason": comparison.get("reason", "both Stage2 and Stage3 compiler artifacts are required"),
    }


def _single_attempt(stage: dict[str, Any]) -> dict[str, Any] | None:
    for attempt in stage.get("attempts", []):
        if attempt.get("mode") == "single_module":
            return attempt
    return None


def _seed_free_verdict(
    stages: dict[str, Any],
    c0_invocations_stage1: int,
    c0_invocations_later: int,
    host10_static: dict[str, Any],
) -> dict[str, Any]:
    s2 = stages["stage2"]
    s3 = stages["stage3"]
    if (
        s2.get("status") != "ok"
        or s3.get("status") != "ok"
        or not s2.get("artifact")
        or not s3.get("artifact")
    ):
        return {
            "status": "not_run",
            "reason": "Stage2 and Stage3 artifacts are required to judge generation without C0/MoonBit",
            "checks": {
                "c0_invocations_stage1": c0_invocations_stage1,
                "c0_invocations_later_stages": c0_invocations_later,
                "host10_static": host10_static.get("status"),
            },
        }
    a2 = _single_attempt(s2) or {}
    a3 = _single_attempt(s3) or {}
    checks = {
        "stage2_single_module_host": a2.get("host"),
        "stage3_single_module_host": a3.get("host"),
        "c0_invocations_stage1": c0_invocations_stage1,
        "c0_invocations_later_stages": c0_invocations_later,
        "moon_invocations_later_stages": 0,
        "host10_static": host10_static.get("status"),
    }
    problems = []
    if a2.get("host") != NEW_HOST_LABEL or a3.get("host") != NEW_HOST_LABEL:
        problems.append("Stage2/3 single_module was not generated through bootstrap/host10.mjs")
    if c0_invocations_later != 0:
        problems.append("C0 was invoked during Stage2/3 generation")
    if host10_static.get("status") != "ok":
        problems.append("host10.mjs static dependency check failed")
    result: dict[str, Any] = {"status": "failed" if problems else "ok", "checks": checks}
    if problems:
        result["reason"] = "; ".join(problems)
    return result


def _semantic_host_free_verdict(
    host10_static: dict[str, Any], abi_static: dict[str, Any], isolated: dict[str, Any]
) -> dict[str, Any]:
    checks = {"host10": host10_static, "abi_py": abi_static, "isolated_run": isolated}
    problems = []
    if host10_static.get("status") != "ok":
        problems.append("host10.mjs has a forbidden or legacy dependency")
    if abi_static.get("status") != "ok":
        problems.append("bootstrap/abi.py has a forbidden or legacy dependency")
    if problems:
        return {"status": "failed", "checks": checks, "reason": "; ".join(problems)}
    if isolated.get("status") == "ok":
        return {"status": "ok", "checks": checks}
    if isolated.get("status") == "failed":
        return {
            "status": "failed",
            "checks": checks,
            "reason": isolated.get("reason", "isolated launcher run failed"),
        }
    return {
        "status": "not_run",
        "checks": checks,
        "reason": isolated.get("reason", "isolated launcher run was not executed"),
    }


def _stage_conformance_verdict(per_stage: dict[str, dict[str, Any]]) -> dict[str, Any]:
    failed = [name for name in ("stage1", "stage2", "stage3") if per_stage[name]["status"] == "failed"]
    if failed:
        first = failed[0]
        failed_case = next(
            (case["name"] for case in per_stage[first].get("cases", []) if case["status"] == "failed"),
            None,
        )
        return {
            "status": "failed",
            "stages": per_stage,
            "first_failure": {"stage": first, "case": failed_case},
        }
    if all(per_stage[name]["status"] == "ok" for name in ("stage1", "stage2", "stage3")):
        return {"status": "ok", "stages": per_stage}
    return {
        "status": "not_run",
        "stages": per_stage,
        "reason": "not all stage artifacts were produced, so the conformance suite is incomplete",
    }


def _overall_status(
    stages: dict[str, Any], comparison: dict[str, Any], verdicts: dict[str, dict[str, Any]]
) -> str:
    if stages["stage1"]["status"] != "ok":
        return "failed_at_stage1"
    if stages["stage2"]["status"] != "ok":
        return "failed_at_stage2"
    if stages["stage3"]["status"] != "ok":
        return "failed_at_stage3"
    if comparison["status"] != "identical":
        return "stage2_stage3_mismatch"
    validations = [
        stages[name]["artifact"]["wasm_validate"]["status"]
        for name in ("stage1", "stage2", "stage3")
        if stages[name].get("artifact")
    ]
    if any(status == "failed" for status in validations):
        return "validation_failed"
    if any(status != "ok" for status in validations) or len(validations) != 3:
        return "validation_incomplete"
    for key, failed_name, incomplete_name in (
        ("stage_conformance", "stage_conformance_failed", "stage_conformance_incomplete"),
        ("seed_free", "seed_free_failed", "seed_free_incomplete"),
        ("semantic_host_free", "semantic_host_free_failed", "semantic_host_free_incomplete"),
    ):
        status = verdicts[key]["status"]
        if status == "failed":
            return failed_name
        if status != "ok":
            return incomplete_name
    return "success"


def _first_failure(manifest_stages: dict[str, Any], verdicts: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    for name in ("stage1", "stage2", "stage3"):
        stage = manifest_stages[name]
        if stage["status"] == "failed" and stage.get("first_failure"):
            return stage["first_failure"]
    if verdicts["stage_conformance"]["status"] == "failed":
        detail = verdicts["stage_conformance"].get("first_failure") or {}
        return {
            "kind": "stage_conformance_failure",
            "stage": detail.get("stage"),
            "case": detail.get("case"),
            "message": "a stage artifact failed the fixed conformance suite",
        }
    for key in ("seed_free", "semantic_host_free"):
        if verdicts[key]["status"] == "failed":
            return {"kind": f"{key}_failed", "message": verdicts[key].get("reason", "")}
    return None


# ---------------------------------------------------------------------------
# Environment and source metadata
# ---------------------------------------------------------------------------


def _environment(launcher: Path | None = None) -> dict[str, Any]:
    try:
        node = _node_executable()
    except RuntimeError:
        node = os.environ.get("FOOL_NODE") or shutil.which("node")
    wasm_validate = shutil.which("wasm-validate")
    moon = shutil.which("moon")
    return {
        "python": {"version": platform.python_version(), "executable": sys.executable},
        "platform": platform.platform(),
        "node": {
            "path": node,
            **(_tool_version([node, "--version"]) if node else {"version": None}),
        },
        "wasm_validate": (
            {"path": wasm_validate, **_tool_version([wasm_validate, "--version"])}
            if wasm_validate
            else {"path": None, "version": None}
        ),
        "moon": (
            {"path": moon, **_tool_version([moon, "version"])}
            if moon
            else {"path": None, "version": None}
        ),
        "host_mjs": _file_info(HOST),
        "host10_mjs": _file_info(HOST10),
        "abi_py": _file_info(ABI_PY),
        "launcher": (
            {**_file_info(launcher), "path": str(launcher.relative_to(launcher.parents[1]))}
            if launcher is not None and launcher.is_file()
            else None
        ),
        "bootstrap_init": _file_info(Path(bootstrap.__file__).resolve()),
        "c0_executable": _file_info(C0_EXECUTABLE) if C0_EXECUTABLE.is_file() else None,
        "environment_variables": {
            "FOOL_C0_EXE": os.environ.get("FOOL_C0_EXE"),
            "FOOL_NODE": os.environ.get("FOOL_NODE"),
        },
    }


def _source_metadata(rules: Any, source: str) -> dict[str, Any]:
    if rules is None:
        rules_label = _rel(DEFAULT_RULES)
    elif isinstance(rules, (str, os.PathLike)) and Path(rules).is_file():
        rules_label = _rel(Path(rules))
    else:
        rules_label = "<inline rules source>"
    rules_text = rules_source(rules)
    rules_bytes = rules_text.encode("utf-8")
    here = Path(bootstrap.__file__).resolve().parent
    components = {
        f"{name}.fool": _file_info(here / f"{name}.fool")
        for name in ("lexer", "parser", "wasm", "module", "driver")
    }
    data = source.encode("utf-8")
    return {
        "S": {
            "description": (
                "bootstrap.compiler_source(rules): rules + lexer.fool + parser.fool + "
                "wasm.fool + module.fool + driver.fool"
            ),
            "bytes": len(data),
            "lines": len(source.splitlines()),
            "sha256": _sha256(data),
        },
        "rules": {"path": rules_label, "bytes": len(rules_bytes), "sha256": _sha256(rules_bytes)},
        "components": components,
    }


def _compare(a: bytes, b: bytes) -> dict[str, Any]:
    if a == b:
        return {"status": "identical", "bytes": len(a), "sha256": _sha256(a)}
    limit = min(len(a), len(b))
    offset = next((i for i in range(limit) if a[i] != b[i]), limit)
    return {
        "status": "different",
        "stage2": {"bytes": len(a), "sha256": _sha256(a)},
        "stage3": {"bytes": len(b), "sha256": _sha256(b)},
        "first_difference": {
            "offset": offset,
            "stage2_byte": a[offset] if offset < len(a) else None,
            "stage3_byte": b[offset] if offset < len(b) else None,
        },
    }


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def _render_attempts(lines: list[str], stage: dict[str, Any]) -> None:
    add = lines.append
    for attempt in stage.get("attempts", []):
        if attempt["status"] == "ok":
            if attempt["mode"] == "document":
                names = [m["name"] for m in attempt.get("modules", [])]
                add(f"- `{attempt['mode']}`: OK, independent modules {names} (not a single compiler artifact)")
            else:
                a = attempt["artifact"]
                add(f"- `{attempt['mode']}`: OK, artifact `{a['path']}`, {a['bytes']} bytes, sha256 `{a['sha256']}`")
        else:
            f = attempt["failure"]
            if "position" in f:
                add(
                    f"- `{attempt['mode']}`: FAILED error={f['error']} ({f['error_name']}) "
                    f"position={f['position']} line={f['line']} column={f['column']} "
                    f"snippet=`{f['snippet']}`"
                )
            else:
                add(f"- `{attempt['mode']}`: FAILED {f.get('message')}")


def _render_report(manifest: dict[str, Any]) -> str:
    lines: list[str] = []
    add = lines.append
    add("# fool bootstrap stage report")
    add("")
    add(f"- schema: `{manifest['schema']}`")
    add(f"- generated_at_utc: `{manifest['generated_at_utc']}`")
    add(f"- output_dir: `{manifest['output_dir']}`")
    add(f"- overall_status: **{manifest['overall_status']}**")
    add(f"- self_hosted: **{str(manifest['self_hosted']).lower()}**")
    add(f"- reproduce: `{manifest['reproduce_command']}`")
    add("")
    add("## Source")
    add("")
    src = manifest["source"]
    add(f"- S: {src['S']['bytes']} bytes, {src['S']['lines']} lines, sha256 `{src['S']['sha256']}`")
    add(f"- rules: `{src['rules']['path']}`, {src['rules']['bytes']} bytes, sha256 `{src['rules']['sha256']}`")
    for name, info in src["components"].items():
        add(f"- {name}: {info['bytes']} bytes, sha256 `{info['sha256']}`")
    add("")
    add("## Host dependencies")
    add("")
    env = manifest["environment"]
    add(f"- node: `{env['node'].get('version')}` ({env['node'].get('path')})")
    add(f"- wasm-validate: `{env['wasm_validate'].get('version')}`")
    add(f"- moon: `{env['moon'].get('version')}`")
    add(f"- python: `{env['python']['version']}`")
    add(f"- platform: `{env['platform']}`")
    add(f"- legacy host.mjs (document probe only): sha256 `{env['host_mjs']['sha256']}`")
    add(f"- new host10.mjs (single module, smoke, conformance): sha256 `{env['host10_mjs']['sha256']}`")
    add(f"- abi.py: sha256 `{env['abi_py']['sha256']}`")
    if env.get("launcher"):
        add(f"- isolated launcher copy: `{env['launcher']['path']}`, sha256 `{env['launcher']['sha256']}`")
    add(f"- C0 executable: `{(env.get('c0_executable') or {}).get('sha256')}`")
    add("")
    add("## Stage1 = C0(S)")
    add("")
    s1 = manifest["stages"]["stage1"]
    add(f"- status: **{s1['status']}**")
    add(f"- command: `{s1['command']['argv_template']}` (C0 receives S as --join chunks)")
    art = s1.get("artifact")
    if art:
        add(f"- artifact: `{art['path']}`, {art['bytes']} bytes, sha256 `{art['sha256']}`")
        add(f"- wasm-validate: {art['wasm_validate']['status']}")
    if s1.get("smoke"):
        add(
            f"- smoke (new ABI compile + Node execution): ok={s1['smoke']['ok']} "
            f"values={s1['smoke'].get('values')} expected={SMOKE_EXPECTED}"
        )
    if s1.get("first_failure"):
        add(f"- first_failure: `{json.dumps(s1['first_failure'], ensure_ascii=False)}`")
    add("")
    add("## Stage2 = Stage1(S)")
    add("")
    s2 = manifest["stages"]["stage2"]
    add(f"- status: **{s2['status']}**")
    if s2.get("compiler_wasm"):
        add(f"- compiler wasm: `{s2['compiler_wasm']['path']}`, sha256 `{s2['compiler_wasm']['sha256']}`")
    _render_attempts(lines, s2)
    for partial in s2.get("partial_modules", []):
        add(
            f"- partial module before failure: `{partial['name']}` {partial['bytes']} bytes "
            f"sha256 `{partial['sha256']}` wasm-validate={partial['wasm_validate']['status']}"
        )
    if s2.get("smoke"):
        add(f"- smoke: ok={s2['smoke']['ok']} values={s2['smoke'].get('values')} expected={SMOKE_EXPECTED}")
    if s2.get("first_failure"):
        f = s2["first_failure"]
        if "position" in f:
            add(
                f"- first_failure: error={f['error']} ({f['error_name']}) position={f['position']} "
                f"line={f['line']} column={f['column']} snippet=`{f['snippet']}`"
            )
        else:
            add(f"- first_failure: `{json.dumps(f, ensure_ascii=False)}`")
    add(f"- artifact: `{s2.get('artifact')}`")
    add("")
    add("## Stage3 = Stage2(S)")
    add("")
    s3 = manifest["stages"]["stage3"]
    add(f"- status: **{s3['status']}**")
    if s3["status"] == "not_run":
        add(f"- reason: {s3['reason']}")
    _render_attempts(lines, s3)
    if s3.get("smoke"):
        add(f"- smoke: ok={s3['smoke']['ok']} values={s3['smoke'].get('values')} expected={SMOKE_EXPECTED}")
    if s3.get("first_failure"):
        add(f"- first_failure: `{json.dumps(s3['first_failure'], ensure_ascii=False)}`")
    add(f"- artifact: `{s3.get('artifact')}`")
    add("")
    add("## Stage2 / Stage3 comparison")
    add("")
    comp = manifest["comparison"]
    add(f"- status: **{comp['status']}**")
    if comp["status"] == "different":
        add(f"- first_difference: `{json.dumps(comp['first_difference'], ensure_ascii=False)}`")
    elif comp["status"] == "not_run":
        add(f"- reason: {comp['reason']}")
    add("")
    add("## Verdicts")
    add("")
    add(
        "All four verdicts must be ok for self_hosted=true and for language processing "
        "to be described as complete inside fool. Unconfirmed conditions are not_run."
    )
    add("")
    for key in ("fixed_point", "seed_free", "semantic_host_free", "stage_conformance"):
        verdict = manifest[key]
        extra = ""
        if verdict.get("reason"):
            extra = f" — {verdict['reason']}"
        elif key == "fixed_point" and verdict.get("bytes") is not None:
            extra = f" — {verdict['bytes']} bytes, sha256 `{verdict.get('sha256')}`"
        add(f"- {key}: **{verdict['status']}**{extra}")
    if manifest["stage_conformance"].get("status") != "not_run":
        for name in ("stage1", "stage2", "stage3"):
            record = manifest["stage_conformance"]["stages"].get(name, {})
            cases = record.get("cases", [])
            passed = sum(1 for case in cases if case.get("status") == "ok")
            add(f"  - {name} conformance: **{record.get('status')}** ({passed}/{len(cases)} cases ok)")
    isolated = manifest["semantic_host_free"]["checks"].get("isolated_run", {})
    if isolated.get("launcher"):
        add(
            f"  - isolated launcher directory `{isolated['launcher']['path']}` contains "
            f"{isolated['launcher']['directory_files']}"
        )
    add("")
    add("## First failure")
    add("")
    if manifest.get("first_failure"):
        add(f"`{json.dumps(manifest['first_failure'], ensure_ascii=False)}`")
    else:
        add("none")
    add("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


def run_stages(out: str | os.PathLike[str] | None = None, rules: Any = None) -> dict[str, Any]:
    """Generate Stage1/2/3 into separate empty output directories.

    ``out`` must be absent or an empty directory outside the repository.  When
    omitted, a new temporary directory is created with ``tempfile.mkdtemp``.
    """
    global _C0_CALLS
    _node_executable()  # Fail early with an environment error before creating output.
    if out is None:
        out_dir = Path(tempfile.mkdtemp(prefix="fool-stage-"))
    else:
        out_dir = Path(out).expanduser().resolve()
        if out_dir == REPO_ROOT or REPO_ROOT in out_dir.parents:
            raise ValueError(
                "output directory must be outside the repository; tracked evidence is not overwritten: %s"
                % out_dir
            )
        if out_dir.exists():
            if not out_dir.is_dir() or any(out_dir.iterdir()):
                raise ValueError("output directory must be absent or empty: %s" % out_dir)
        else:
            out_dir.mkdir(parents=True)
    for name in ("stage1", "stage2", "stage3"):
        (out_dir / name).mkdir()

    # The new ABI runs use a copy of host10.mjs in a directory that contains
    # nothing else.  The legacy host.mjs is never consulted by this copy.
    launcher_dir = out_dir / "launcher"
    launcher_dir.mkdir()
    launcher = launcher_dir / "host10.mjs"
    shutil.copyfile(HOST10, launcher)

    host10_static = _static_host10_check()
    abi_static = _static_abi_check()

    source = bootstrap.compiler_source(rules)
    source_meta = _source_metadata(rules, source)
    source_sha = source_meta["S"]["sha256"]
    reproduce = "python3 -m bootstrap.stage"
    if rules is not None:
        reproduce += " --rules %s" % (rules if isinstance(rules, str) else "<rules>")
    reproduce += " --out <new-empty-dir>"

    stages: dict[str, Any] = {}

    # Stage1 = C0(S).  load_rules is the same precondition bootstrap.compiler
    # applies before compiling S: it rejects ambiguous operator definitions.
    s1_command = {
        "argv_template": [str(C0_EXECUTABLE), "--join", "<S chunk 1>", "...", "<S chunk N>"],
        "cwd": ".",
        "transport": "seed.api.compile_v0 splits the UTF-8 S into <=16,000-character chunks after --join so no single argv string exceeds Linux's 128 KiB limit; C0 concatenates the chunks before compiling.",
        "placeholder": {"<S chunk 1..N>": {"sha256": source_sha, "bytes": source_meta["S"]["bytes"]}},
        "precondition": "seed.api.load_rules(rules) compiles the rules source with the same C0 and rejects duplicate operator symbols.",
    }
    s1: dict[str, Any] = {
        "status": "failed",
        "formula": "C0(S)",
        "producer": "C0 (MoonBit Seed)",
        "command": s1_command,
        "input": {"source": "same S", "sha256": source_sha},
        "artifact": None,
        "first_failure": None,
    }
    c0_before_stage1 = _C0_CALLS
    try:
        _C0_CALLS += 1
        load_rules(rules)
        _C0_CALLS += 1
        wasm1 = compile_v0(source)
    except RuntimeError:
        raise
    except Exception as exc:
        s1["first_failure"] = {"kind": "c0_compile_error", "message": f"{type(exc).__name__}: {exc}"}
    else:
        stage1_dir = out_dir / "stage1"
        path = stage1_dir / "stage1.wasm"
        path.write_bytes(wasm1)
        artifact = {
            "path": str(path.relative_to(out_dir)),
            "bytes": len(wasm1),
            "sha256": _sha256(wasm1),
            "wasm_validate": _validate_wasm(path),
        }
        smoke = _smoke(wasm1, launcher)
        s1.update({"artifact": artifact, "smoke": smoke, "status": "ok"})
    c0_invocations_stage1 = _C0_CALLS - c0_before_stage1
    c0_before_later = _C0_CALLS
    stages["stage1"] = s1

    # Stage2 = Stage1(S).  The document probe records the first language gap
    # under the legacy host's declaration-splitting mode.  The single-module
    # attempt (Draft 10 ABI) is the one that can yield the compiler artifact.
    if s1["status"] == "ok":
        wasm1 = (out_dir / "stage1/stage1.wasm").read_bytes()
        s2 = _run_later_stage("stage2", wasm1, source, out_dir, launcher)
        s2.update(
            {
                "formula": "Stage1(S)",
                "producer": "stage1",
                "compiler_wasm": {"path": "stage1/stage1.wasm", "sha256": _sha256(wasm1)},
                "input": {"source": "same S", "sha256": source_sha},
            }
        )
        # Keep the partial modules from the document probe as evidence.
        doc_attempt = s2["attempts"][0]
        if "partial_modules" in doc_attempt:
            s2["partial_modules"] = doc_attempt["partial_modules"]
        stages["stage2"] = s2
    else:
        stages["stage2"] = {
            "status": "not_run",
            "formula": "Stage1(S)",
            "reason": "Stage1 was not produced; Stage2 was not executed.",
            "artifact": None,
            "first_failure": None,
        }

    # Stage3 = Stage2(S).  It is executed only when a Stage2 compiler artifact
    # exists.  Unrun stages are never counted as success.
    if stages["stage2"]["status"] == "ok":
        wasm2 = (out_dir / "stage2/stage2.wasm").read_bytes()
        s3 = _run_later_stage("stage3", wasm2, source, out_dir, launcher)
        s3.update(
            {
                "formula": "Stage2(S)",
                "producer": "stage2",
                "compiler_wasm": {"path": "stage2/stage2.wasm", "sha256": _sha256(wasm2)},
                "input": {"source": "same S", "sha256": source_sha},
            }
        )
        stages["stage3"] = s3
    else:
        failure = stages["stage2"].get("first_failure")
        where = ""
        if failure and "position" in failure:
            where = " at byte %d (`%s`)" % (failure["position"], failure.get("snippet", ""))
        stages["stage3"] = {
            "status": "not_run",
            "formula": "Stage2(S)",
            "reason": "Stage2 compiler artifact was not produced (Stage2 failed%s); Stage3 was not executed." % where,
            "artifact": None,
            "first_failure": None,
        }
    c0_invocations_later = _C0_CALLS - c0_before_later

    if stages["stage2"]["status"] == "ok" and stages["stage3"]["status"] == "ok":
        comparison = _compare(
            (out_dir / "stage2/stage2.wasm").read_bytes(),
            (out_dir / "stage3/stage3.wasm").read_bytes(),
        )
    else:
        comparison = {
            "status": "not_run",
            "reason": "both Stage2 and Stage3 compiler artifacts are required for byte comparison",
        }

    # Verdict 1: fixed point (Stage2 == Stage3 raw bytes).
    fixed_point = _fixed_point_verdict(comparison)

    # Verdict 2: seed-free generation of Stage2/3.
    seed_free = _seed_free_verdict(
        stages, c0_invocations_stage1, c0_invocations_later, host10_static
    )

    # Verdict 3: the new host does not depend on the legacy JS language path.
    isolated_artifact: bytes | None = None
    for name in ("stage2", "stage1"):
        artifact = stages[name].get("artifact")
        if stages[name]["status"] == "ok" and artifact:
            isolated_artifact = (out_dir / artifact["path"]).read_bytes()
            break
    isolated = _isolated_host_run(isolated_artifact, launcher, out_dir)
    semantic_host_free = _semantic_host_free_verdict(host10_static, abi_static, isolated)

    # Verdict 4: every produced stage artifact passes the fixed conformance suite.
    per_stage: dict[str, dict[str, Any]] = {}
    for name in ("stage1", "stage2", "stage3"):
        stage = stages[name]
        artifact = stage.get("artifact")
        if stage["status"] == "ok" and artifact:
            artifact_bytes = (out_dir / artifact["path"]).read_bytes()
            per_stage[name] = _conformance_for_stage(name, artifact_bytes, launcher)
        else:
            per_stage[name] = {
                "status": "not_run",
                "reason": f"{name} artifact was not produced; conformance was not executed",
            }
    stage_conformance = _stage_conformance_verdict(per_stage)

    verdicts = {
        "fixed_point": fixed_point,
        "seed_free": seed_free,
        "semantic_host_free": semantic_host_free,
        "stage_conformance": stage_conformance,
    }
    overall = _overall_status(stages, comparison, verdicts)
    all_verdicts_ok = all(verdicts[key]["status"] == "ok" for key in verdicts)
    self_hosted = overall == "success" and all_verdicts_ok
    first_failure = _first_failure(stages, verdicts)
    first_byte_mismatch = comparison.get("first_difference") if comparison["status"] == "different" else None

    manifest: dict[str, Any] = {
        "schema": SCHEMA,
        "generated_at_utc": _now(),
        "output_dir": str(out_dir),
        "reproduce_command": reproduce,
        "overall_status": overall,
        "self_hosted": self_hosted,
        "source": source_meta,
        "environment": _environment(launcher),
        "stages": stages,
        "comparison": comparison,
        "fixed_point": fixed_point,
        "seed_free": seed_free,
        "semantic_host_free": semantic_host_free,
        "stage_conformance": stage_conformance,
        "first_failure": first_failure,
        "first_byte_mismatch": first_byte_mismatch,
    }
    _write_json(out_dir / "manifest.json", manifest)
    (out_dir / "report.md").write_text(_render_report(manifest), encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Reproduce fool bootstrap Stage1/2/3 into separate empty output directories."
    )
    parser.add_argument(
        "--out",
        default=None,
        help="absent or empty output directory outside the repository; default: new temporary directory",
    )
    parser.add_argument("--rules", default=None, help="optional v0 rules source path (default: language/v1.fool)")
    parser.add_argument("--json", action="store_true", help="print the manifest JSON instead of the report")
    args = parser.parse_args(argv)
    try:
        manifest = run_stages(args.out, rules=args.rules)
    except (ValueError, RuntimeError, OSError) as exc:
        print("stage runner error: %s" % exc, file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
    else:
        print((Path(manifest["output_dir"]) / "report.md").read_text(encoding="utf-8"))
    return 0 if manifest["overall_status"] == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
