"""Reproduce the fool bootstrap stages and save auditable evidence.

For one fixed compiler source S = ``bootstrap.compiler_source()``:

* Stage1 = C0(S): the MoonBit Seed C0 compiles S to Wasm.
* Stage2 = Stage1(S): the Stage1 Wasm compiles the same S.
* Stage3 = Stage2(S): the Stage2 Wasm compiles the same S.

Stage1 is produced by C0.  Every later stage is produced by feeding the
previous stage's Wasm directly to the existing ``bootstrap/host.mjs`` stdin
protocol.  The CPU frontend and its nested IR are never used as input.

Each stage owns a fresh, empty subdirectory of the output directory.  The
default output directory is a new temporary directory outside the repository;
tracked logs are never written.  A missing artifact is reported as ``failed``
or ``not_run``, never as success, and the CLI exits non-zero unless Stage2 and
Stage3 were both produced, byte-identical, and validated.
"""
from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import json
import os
import platform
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
from seed.api import (  # noqa: E402
    C0_EXECUTABLE,
    DEFAULT_RULES,
    compile_v0,
    load_rules,
    rules_source,
)

SCHEMA = "fool-stage-manifest/1"
HOST = Path(bootstrap.__file__).resolve().parent / "host.mjs"
ERROR_NAMES = {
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


def run_host(wasm: bytes, cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Run an arbitrary compiler Wasm through ``bootstrap/host.mjs``.

    The JSON request contains only the Wasm bytes, the source text and input
    values.  No CPU IR is serialized into the request.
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


def _compile_failure(source: str, result: dict[str, Any]) -> dict[str, Any]:
    failure: dict[str, Any] = {
        "kind": "compile_error",
        "error": result["error"],
        "error_name": ERROR_NAMES.get(result["error"], "unknown"),
        "position": result["position"],
        **_line_info(source, result["position"]),
    }
    function = _enclosing_function(source, result["position"])
    if function:
        failure["enclosing_function"] = function
    return failure


def _host_command(document: bool, source_sha256: str) -> dict[str, Any]:
    return {
        "argv": ["node", "bootstrap/host.mjs"],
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
            "bootstrap/host.mjs instantiates the supplied Wasm directly. "
            "Only the source text and input values are passed; no CPU IR is used."
        ),
    }


def _smoke(wasm: bytes) -> dict[str, Any]:
    record: dict[str, Any] = {
        "source": SMOKE_SOURCE,
        "xs": SMOKE_XS,
        "expected": SMOKE_EXPECTED,
        "command": _host_command(False, _sha256(SMOKE_SOURCE.encode("utf-8"))),
    }
    try:
        answer, = run_host(wasm, [{"source": SMOKE_SOURCE, "xs": SMOKE_XS}])
    except Exception as exc:
        record.update({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        return record
    if "error" in answer:
        record.update({"ok": False, "error": {"error": answer["error"], "position": answer.get("position")}})
        return record
    record.update({"ok": answer.get("values") == SMOKE_EXPECTED, "values": answer.get("values"), "ir": answer.get("ir")})
    return record


def _attempt_host(
    compiler_wasm: bytes,
    source: str,
    document: bool,
    stage_dir: Path,
    out_dir: Path,
    save_partials: bool,
) -> dict[str, Any]:
    mode = "document" if document else "single_module"
    source_sha = _sha256(source.encode("utf-8"))
    attempt: dict[str, Any] = {
        "mode": mode,
        "command": _host_command(document, source_sha),
        "input": {"source_sha256": source_sha, "bytes": len(source.encode("utf-8"))},
    }
    try:
        answer, = run_host(compiler_wasm, [{"source": source, "xs": [], "document": document}])
    except Exception as exc:
        attempt.update(
            {"status": "failed", "failure": {"kind": "host_error", "message": f"{type(exc).__name__}: {exc}"}}
        )
        return attempt

    if "error" in answer:
        attempt.update({"status": "failed", "failure": _compile_failure(source, answer)})
        if document and save_partials and answer.get("modules"):
            partial_dir = stage_dir / "partial_document"
            partial_dir.mkdir(parents=True, exist_ok=True)
            partial = []
            for name, data in answer["modules"].items():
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

    if document:
        modules = answer.get("modules", {})
        records = []
        if save_partials and modules:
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
                    "Host document mode compiled each declaration into an independent module. "
                    "This is not a single compiler Wasm and is not used as the Stage artifact."
                ),
            }
        )
        return attempt

    binary = answer.get("binary")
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
    attempt.update({"status": "ok", "artifact": artifact})
    return attempt


def _stage_failure(
    document_attempt: dict[str, Any], single_attempt: dict[str, Any], smoke: dict[str, Any] | None
) -> dict[str, Any] | None:
    if single_attempt["status"] == "ok":
        if smoke is not None and not smoke.get("ok"):
            return {
                "kind": "smoke_mismatch",
                "message": "the produced compiler artifact did not compile the smoke input to the expected value",
                "smoke": smoke,
            }
        return None
    if document_attempt["status"] == "failed":
        return document_attempt["failure"]
    return single_attempt["failure"]


def _run_later_stage(
    name: str, producer_wasm: bytes, source: str, out_dir: Path
) -> dict[str, Any]:
    stage_dir = out_dir / name
    document_attempt = _attempt_host(producer_wasm, source, True, stage_dir, out_dir, save_partials=True)
    single_attempt = _attempt_host(producer_wasm, source, False, stage_dir, out_dir, save_partials=False)
    smoke = None
    if single_attempt["status"] == "ok":
        smoke = _smoke((stage_dir / f"{name}.wasm").read_bytes())
    failure = _stage_failure(document_attempt, single_attempt, smoke)
    record: dict[str, Any] = {
        "status": "ok" if failure is None else "failed",
        "producer": "previous stage",
        "attempts": [document_attempt, single_attempt],
        "artifact": single_attempt.get("artifact") if single_attempt["status"] == "ok" else None,
        "first_failure": failure,
    }
    if failure is None and document_attempt["status"] == "failed":
        record["note"] = (
            "The single-module artifact succeeded; the document probe failed because host "
            "document mode compiles each declaration separately."
        )
    return record


def _environment() -> dict[str, Any]:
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
        f"{name}.fool": _file_info(here / f"{name}.fool") for name in ("lexer", "parser", "wasm", "module")
    }
    data = source.encode("utf-8")
    return {
        "S": {
            "description": "bootstrap.compiler_source(rules): rules + lexer.fool + parser.fool + wasm.fool",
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
    add(f"- host.mjs: sha256 `{env['host_mjs']['sha256']}`")
    add(f"- C0 executable: `{(env.get('c0_executable') or {}).get('sha256')}`")
    add("")
    add("## Stage1 = C0(S)")
    add("")
    s1 = manifest["stages"]["stage1"]
    add(f"- status: **{s1['status']}**")
    add(f"- command: `{s1['command']['argv_template']}` (C0 receives S as argv[1])")
    art = s1.get("artifact")
    if art:
        add(f"- artifact: `{art['path']}`, {art['bytes']} bytes, sha256 `{art['sha256']}`")
        add(f"- wasm-validate: {art['wasm_validate']['status']}")
    if s1.get("smoke"):
        add(f"- smoke: ok={s1['smoke']['ok']} values={s1['smoke'].get('values')} expected={SMOKE_EXPECTED}")
    if s1.get("first_failure"):
        add(f"- first_failure: `{json.dumps(s1['first_failure'], ensure_ascii=False)}`")
    add("")
    add("## Stage2 = Stage1(S)")
    add("")
    s2 = manifest["stages"]["stage2"]
    add(f"- status: **{s2['status']}**")
    if s2.get("compiler_wasm"):
        add(f"- compiler wasm: `{s2['compiler_wasm']['path']}`, sha256 `{s2['compiler_wasm']['sha256']}`")
    for attempt in s2.get("attempts", []):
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
    for partial in s2.get("partial_modules", []):
        add(
            f"- partial module before failure: `{partial['name']}` {partial['bytes']} bytes "
            f"sha256 `{partial['sha256']}` wasm-validate={partial['wasm_validate']['status']}"
        )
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
    for attempt in s3.get("attempts", []):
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
                    f"position={f['position']} line={f['line']} column={f['column']} snippet=`{f['snippet']}`"
                )
            else:
                add(f"- `{attempt['mode']}`: FAILED {f.get('message')}")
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
    add("## First failure")
    add("")
    if manifest.get("first_failure"):
        add(f"`{json.dumps(manifest['first_failure'], ensure_ascii=False)}`")
    else:
        add("none")
    add("")
    return "\n".join(lines)


def run_stages(out: str | os.PathLike[str] | None = None, rules: Any = None) -> dict[str, Any]:
    """Generate Stage1/2/3 into separate empty output directories.

    ``out`` must be absent or an empty directory outside the repository.  When
    omitted, a new temporary directory is created with ``tempfile.mkdtemp``.
    """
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
        "argv_template": [str(C0_EXECUTABLE), "<S>"],
        "cwd": ".",
        "transport": "C0 executable receives the UTF-8 S text as argv[1] (via seed.api.compile_v0)",
        "placeholder": {"<S>": {"sha256": source_sha, "bytes": source_meta["S"]["bytes"]}},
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
    try:
        load_rules(rules)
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
        smoke = _smoke(wasm1)
        s1.update({"artifact": artifact, "smoke": smoke})
        if smoke["ok"]:
            s1["status"] = "ok"
        else:
            s1["first_failure"] = {
                "kind": "stage1_smoke_mismatch",
                "message": "Stage1 wasm did not compile the smoke input to the expected value",
                "smoke": smoke,
            }
    stages["stage1"] = s1

    # Stage2 = Stage1(S).  The document probe records the first language gap
    # under the host's declaration-splitting mode.  The single-module attempt
    # is the one that can yield a single compiler artifact for Stage3.
    if s1["status"] == "ok":
        wasm1 = (out_dir / "stage1/stage1.wasm").read_bytes()
        s2 = _run_later_stage("stage2", wasm1, source, out_dir)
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
        s3 = _run_later_stage("stage3", wasm2, source, out_dir)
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

    if stages["stage1"]["status"] != "ok":
        overall = "failed_at_stage1"
    elif stages["stage2"]["status"] != "ok":
        overall = "failed_at_stage2"
    elif stages["stage3"]["status"] != "ok":
        overall = "failed_at_stage3"
    elif comparison["status"] != "identical":
        overall = "stage2_stage3_mismatch"
    else:
        validations = [
            stages[name]["artifact"]["wasm_validate"]["status"]
            for name in ("stage1", "stage2", "stage3")
            if stages[name].get("artifact")
        ]
        if any(status == "failed" for status in validations):
            overall = "validation_failed"
        elif any(status != "ok" for status in validations) or len(validations) != 3:
            overall = "validation_incomplete"
        else:
            overall = "success"

    first_failure = None
    for name in ("stage1", "stage2", "stage3"):
        stage = stages[name]
        if stage["status"] == "failed" and stage.get("first_failure"):
            first_failure = stage["first_failure"]
            break
    first_byte_mismatch = comparison.get("first_difference") if comparison["status"] == "different" else None

    manifest: dict[str, Any] = {
        "schema": SCHEMA,
        "generated_at_utc": _now(),
        "output_dir": str(out_dir),
        "reproduce_command": reproduce,
        "overall_status": overall,
        "self_hosted": overall == "success",
        "source": source_meta,
        "environment": _environment(),
        "stages": stages,
        "comparison": comparison,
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
