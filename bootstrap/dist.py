"""Build the reproducible fool compiler distribution (Draft 11).

Usage (from the repository root)::

    python -m bootstrap.dist --out dist

One command produces a self-contained directory that needs only Node.js to
use:

    dist/compiler.wasm     Stage2 compiler = Stage1(S), ABI v2
    dist/compiler.fool     S, the exact UTF-8 source bytes that produced it
    dist/launcher.mjs      the minimal launcher (host10.mjs, Node built-ins only)
    dist/README.md         exact commands, no repository or network needed
    dist/manifest.json     SHA-256 and sizes of every file, stage sizes/hashes
    dist/SHA256SUMS        sha256sum-compatible checksums of the files above

Building is deterministic: the same S, C0 and compiler source yield the same
Stage1/Stage2 bytes.  Stage2/Stage3 bytes are not fixed constants; the
manifest records what was produced.  Stage2 is verified by rebuilding S with
it (Stage3) and comparing raw bytes, and by compiling and executing a small
unseen program through the distributed launcher before anything is written.

Only the build (this module, ``bootstrap.stage`` and Seed C0) needs the
development tree, MoonBit and Python.  The produced directory is never
consulted by the build; ``bootstrap/tests/test_distribution.py`` copies it to
a fresh temporary directory and runs it with Node only.
"""
from __future__ import annotations

import argparse
import base64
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
from bootstrap import stage as bootstrap_stage  # noqa: E402

SCHEMA = "fool-dist-manifest/1"
DEFAULT_OUT = "dist"
HOST10 = Path(bootstrap.__file__).resolve().parent / "host10.mjs"
LAUNCHER_NAME = "launcher.mjs"
WASM_NAME = "compiler.wasm"
SOURCE_NAME = "compiler.fool"
README_NAME = "README.md"
MANIFEST_NAME = "manifest.json"
SUMS_NAME = "SHA256SUMS"

# The small program compiled and executed through the distributed launcher to
# prove the artifact works.  It is deliberately not part of S.
UNSEEN_NAME = "unseen_probe.fool"
UNSEEN_SOURCE = "fn unseen_probe(x: u32) -> u32 {\n  let acc: u32 = 0\n  for i in 1..x {\n    acc = acc + i * 3\n  }\n  return acc + 7\n}\n"
UNSEEN_EXPORT = "unseen_probe"
UNSEEN_CALLS = [{"args": [0], "expected": 7}, {"args": [1], "expected": 7}, {"args": [4], "expected": 25}, {"args": [10], "expected": 142}]


class DistError(RuntimeError):
    """The distribution could not be built or failed its self-checks."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _entry(name: str, data: bytes) -> dict[str, Any]:
    return {"path": name, "bytes": len(data), "sha256": _sha256(data)}


def _resolve_out(out: str | os.PathLike[str] | None) -> Path:
    path = Path(DEFAULT_OUT if out is None else out).expanduser().resolve()
    if path == REPO_ROOT or REPO_ROOT in path.parents:
        raise DistError("output directory must be outside the repository: %s" % path)
    if path.exists():
        if not path.is_dir():
            raise DistError("output path exists and is not a directory: %s" % path)
        if any(path.iterdir()):
            raise DistError("output directory must be absent or empty: %s" % path)
    return path


def _node_executable() -> str:
    return bootstrap_stage._node_executable()


def _readme(manifest: dict[str, Any]) -> str:
    files = manifest["files"]
    wasm = files[WASM_NAME]
    src = files[SOURCE_NAME]
    lines = [
        "# fool compiler distribution (Draft 11)",
        "",
        "A self-contained build of the fool compiler.  It needs only **Node.js**",
        "(a recent version with WebAssembly; developed with Node 26) and the files in",
        "this directory.  No MoonBit, Python, network access or repository checkout is",
        "needed to compile programs or to rebuild the compiler source.",
        "",
        "| File | Bytes | SHA-256 |",
        "|---|---:|---|",
        f"| `{WASM_NAME}` | {wasm['bytes']} | `{wasm['sha256']}` |",
        f"| `{SOURCE_NAME}` | {src['bytes']} | `{src['sha256']}` |",
        f"| `{LAUNCHER_NAME}` | {files[LAUNCHER_NAME]['bytes']} | `{files[LAUNCHER_NAME]['sha256']}` |",
        f"| `{README_NAME}` | see `{MANIFEST_NAME}` | see `{MANIFEST_NAME}` |",
        "",
        f"- `{WASM_NAME}` is Stage2 = Stage1(S), a compiler speaking ABI v2",
        "  (`compile_v2`, `scratch_required`, `workspace_required`; see",
        "  `docs/DRAFT11-ABI.md` in the fool-lang repository).",
        f"- `{SOURCE_NAME}` is S (rules + lexer + parser + wasm + module + driver),",
        "  the source that produced Stage2 and that Stage2 compiles back to itself.",
        f"- `{LAUNCHER_NAME}` is the minimal launcher: bytes in, bytes out.  It lays",
        "  out input, workspace and caller-provided scratch in disjoint regions of the",
        "  compiler's linear memory, grows memory before a call only when the",
        "  high-water mark is not covered, and copies status, diagnostics and output.",
        f"- `{MANIFEST_NAME}` and `{SUMS_NAME}` record sizes and SHA-256 of the files.",
        "",
        "## Compile a program",
        "",
        "Write a source file (UTF-8 bytes are passed through unchanged) and run:",
        "",
        "```sh",
        "cat > hello.fool <<'EOF'",
        "fn hello(x: u32) -> u32 { return x + 1 }",
        "EOF",
        f"node {LAUNCHER_NAME} --wasm {WASM_NAME} --source hello.fool --out hello.wasm",
        "```",
        "",
        "The launcher prints the JSON result (status, sizes, region layout, base64",
        "binary).  Without `--out` the raw binary goes to stdout; `--json` prints the",
        "result without writing.  Exit codes: 0 success, 1 compiler failure",
        "(status 1 capacity, 2 source rejected, 3 invalid request) or per-case host",
        "error, 2 usage/environment error.  `--capacity N` overrides",
        "`workspace_required(input_len)` to exercise the capacity path.",
        "",
        "The emitted module is ordinary WebAssembly.  For example, with Node:",
        "",
        "```sh",
        "node -e 'const m=new WebAssembly.Instance(new WebAssembly.Module(require(\"node:fs\").readFileSync(\"hello.wasm\"))).exports; console.log(m.hello(41))'",
        "# -> 42",
        "```",
        "",
        "The protocol also accepts one JSON request on stdin and returns one JSON",
        "array with one result per case (cases share one compiler instance, so",
        "memory stays at its high-water mark):",
        "",
        "```sh",
        "node -e 'process.stdout.write(JSON.stringify({wasm: require(\"node:fs\").readFileSync(\"compiler.wasm\").toString(\"base64\"), cases: [{source: \"fn f(x: u32) -> u32 { return x * 2 }\"}, {source: \"\"}]}))' \\",
        "  | node launcher.mjs",
        "```",
        "",
        "## Rebuild the compiler from its own source",
        "",
        "Stage2 compiles S to itself.  From this directory:",
        "",
        "```sh",
        f"node {LAUNCHER_NAME} --wasm {WASM_NAME} --source {SOURCE_NAME} --out rebuilt.wasm",
        "```",
        "",
        "`rebuilt.wasm` is byte-for-byte identical to `compiler.wasm` (raw-byte",
        "comparison, not merely equivalent behaviour):",
        "",
        "```sh",
        f"cmp {WASM_NAME} rebuilt.wasm && echo 'Stage2 == Stage3: identical bytes'",
        "# or, with only Node:",
        "node -e 'const fs=require(\"node:fs\"); const a=fs.readFileSync(\"compiler.wasm\"), b=fs.readFileSync(\"rebuilt.wasm\"); if(!a.equals(b)) { console.error(\"mismatch\"); process.exit(1) } console.log(\"identical\", a.length, \"bytes\")'",
        "```",
        "",
        "`rebuilt.wasm` is then itself a compiler (Stage3): compile with it the same",
        "way, using `--wasm rebuilt.wasm`.",
        "",
        "## Check the files",
        "",
        "```sh",
        "sha256sum -c SHA256SUMS            # or: shasum -a 256 -c SHA256SUMS",
        "node -e 'const m=require(\"./manifest.json\"); console.log(m.stage2.bytes, m.stage2.sha256)'",
        "```",
        "",
        "## Provenance",
        "",
        f"- Built by `python -m bootstrap.dist --out <dir>` from fool-lang commit `{manifest['source']['commit']}`",
        f"  (source S: {manifest['source']['S']['bytes']} bytes, {manifest['source']['S_lines']} lines).",
        f"- Stage1 = C0(S): {manifest['stages']['stage1']['bytes']} bytes, SHA-256 `{manifest['stages']['stage1']['sha256']}`.",
        f"- Stage2 = Stage1(S): {manifest['stages']['stage2']['bytes']} bytes, SHA-256 `{manifest['stages']['stage2']['sha256']}`.",
        f"- Stage3 = Stage2(S): {manifest['stages']['stage3']['bytes']} bytes, SHA-256 `{manifest['stages']['stage3']['sha256']}`; raw-byte identical to Stage2: {str(manifest['fixed_point']).lower()}.",
        f"- Built with Node {manifest['environment']['node']['version']} on {manifest['environment']['platform']}.",
        "- Stage2/Stage3 bytes are a property of this source and are not fixed",
        "  constants across versions; the manifest of each build is authoritative.",
        "",
        "The compiler is written in fool and compiled by fool; the launcher only",
        "transfers bytes and never tokenizes, parses, type-checks or generates code.",
        "",
    ]
    return "\n".join(lines)


def _unseen_check(launcher: Path, wasm: Path, tmp: Path, node: str) -> dict[str, Any]:
    """Compile and run the unseen program with the distributed launcher only."""
    source_path = tmp / UNSEEN_NAME
    source_path.write_bytes(UNSEEN_SOURCE.encode("utf-8"))
    out = tmp / "unseen_probe.wasm"
    proc = subprocess.run(
        [node, str(launcher), "--wasm", str(wasm), "--source", str(source_path), "--out", str(out)],
        cwd=str(tmp),
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    if proc.returncode != 0:
        raise DistError("unseen probe did not compile (exit %d): %s" % (proc.returncode, proc.stderr.strip()[:600]))
    try:
        answer = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise DistError("unseen probe printed malformed JSON: %r" % proc.stdout[:200]) from exc
    if answer.get("status") != 0 or not out.is_file():
        raise DistError("unseen probe compile failed: %r" % answer)
    binary = out.read_bytes()
    if binary != base64.b64decode(answer["binary"]):
        raise DistError("unseen probe output file differs from the reported binary")
    if not binary.startswith(b"\x00asm\x01\x00\x00\x00"):
        raise DistError("unseen probe output is not a Wasm module")
    values = []
    for call in UNSEEN_CALLS:
        value = bootstrap_stage.run_wasm_function(binary, UNSEEN_EXPORT, call["args"])
        if value != call["expected"]:
            raise DistError(
                "unseen probe %s(%s) returned %d, expected %d"
                % (UNSEEN_EXPORT, call["args"], value, call["expected"])
            )
        values.append(value)
    return {
        "source_sha256": _sha256(UNSEEN_SOURCE.encode("utf-8")),
        "bytes": len(binary),
        "sha256": _sha256(binary),
        "calls": [{"args": c["args"], "expected": c["expected"]} for c in UNSEEN_CALLS],
        "values": values,
        "ok": True,
    }


def build(out: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Build the distribution into ``out`` and return its manifest."""
    out_dir = _resolve_out(out)
    node = _node_executable()
    source = bootstrap.compiler_source()
    source_bytes = source.encode("utf-8")
    source_sha = _sha256(source_bytes)

    with tempfile.TemporaryDirectory(prefix="fool-dist-build-") as tmp_name:
        tmp = Path(tmp_name)
        try:
            manifest = bootstrap_stage.run_stages(tmp / "stage")
        except RuntimeError as exc:
            raise DistError(str(exc)) from exc
        stages = manifest["stages"]
        if manifest.get("overall_status") != "success":
            raise DistError(
                "bootstrap stages did not reach a fixed point (overall_status=%s, first_failure=%r)"
                % (manifest.get("overall_status"), manifest.get("first_failure"))
            )
        paths = {name: tmp / "stage" / stages[name]["artifact"]["path"] for name in ("stage1", "stage2", "stage3")}
        stage1, stage2, stage3 = (paths[name].read_bytes() for name in ("stage1", "stage2", "stage3"))
        if stage2 != stage3:
            raise DistError("Stage2 and Stage3 differ; refusing to package a non-fixed-point compiler")
        if manifest["source"]["S"]["sha256"] != source_sha:
            raise DistError("stage source hash does not match the current S")

        # 1. The distributed launcher with Stage2 rebuilds S to the same raw bytes.
        shutil.copyfile(HOST10, tmp / LAUNCHER_NAME)
        (tmp / SOURCE_NAME).write_bytes(source_bytes)
        shutil.copyfile(paths["stage2"], tmp / WASM_NAME)
        rebuilt = tmp / "rebuilt.wasm"
        proc = subprocess.run(
            [node, str(tmp / LAUNCHER_NAME), "--wasm", str(tmp / WASM_NAME), "--source", str(tmp / SOURCE_NAME), "--out", str(rebuilt)],
            cwd=str(tmp),
            capture_output=True,
            text=True,
            check=False,
            timeout=1800,
        )
        if proc.returncode != 0:
            raise DistError("Stage2 could not rebuild S through the launcher (exit %d): %s" % (proc.returncode, proc.stderr.strip()[:600]))
        rebuilt_bytes = rebuilt.read_bytes()
        if rebuilt_bytes != stage2:
            raise DistError("rebuilt S is not byte-identical to compiler.wasm (Stage2)")
        if rebuilt_bytes != stage3:
            raise DistError("rebuilt S differs from the stage runner's Stage3")

        # 2. An unseen program compiles and executes through the distributed launcher.
        unseen = _unseen_check(tmp / LAUNCHER_NAME, tmp / WASM_NAME, tmp, node)

        # 3. Assemble the files and hashes.
        files_bytes: dict[str, bytes] = {
            WASM_NAME: stage2,
            SOURCE_NAME: source_bytes,
            LAUNCHER_NAME: HOST10.read_bytes(),
        }
        stage_info = {
            name: {
                "bytes": len(data),
                "sha256": _sha256(data),
                "wasm_validate": manifest["stages"][name]["artifact"]["wasm_validate"]["status"],
            }
            for name, data in (("stage1", stage1), ("stage2", stage2), ("stage3", stage3))
        }
        result_manifest: dict[str, Any] = {
            "schema": SCHEMA,
            "generated_at_utc": bootstrap_stage._now(),
            "reproduce_command": "python -m bootstrap.dist --out <new-empty-dir>",
            "abi": {"version": bootstrap_abi.ABI_VERSION, "exports": ["compile_v2", "scratch_required", "workspace_required", "result_len", "result_error", "result_position"]},
            "source": {
                "S": _entry(SOURCE_NAME, source_bytes),
                "S_lines": len(source.splitlines()),
                "components": manifest["source"]["components"],
                "rules": manifest["source"]["rules"],
                "commit": _git_commit(),
                "dirty": _git_dirty(),
            },
            "stages": stage_info,
            "stage2": {"file": WASM_NAME, **stage_info["stage2"]},
            "fixed_point": True,
            "rebuild": {
                "command": "node %s --wasm %s --source %s --out rebuilt.wasm" % (LAUNCHER_NAME, WASM_NAME, SOURCE_NAME),
                "stage3_sha256": _sha256(rebuilt_bytes),
                "stage3_bytes": len(rebuilt_bytes),
                "identical": True,
            },
            "unseen_probe": unseen,
            "environment": {
                "node": {"version": manifest["environment"]["node"].get("version")},
                "python": {"version": platform.python_version()},
                "platform": platform.platform(),
            },
            "files": {},
        }
        # README.md describes the artifact files; the manifest covers README.md
        # itself (a file cannot contain its own SHA-256).  Every hash in the
        # manifest is computed from the exact bytes written.
        files_bytes[README_NAME] = _readme(
            {**result_manifest, "files": {name: _entry(name, data) for name, data in files_bytes.items()}}
        ).encode("utf-8")
        result_manifest["files"] = {name: _entry(name, data) for name, data in files_bytes.items()}
        # manifest.json is listed in SHA256SUMS, but it cannot contain its own
        # size/hash; its own entry describes the document without manifest.json.
        result_manifest["files"] = {name: _entry(name, data) for name, data in files_bytes.items()}
        manifest_bytes = (json.dumps(result_manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        files_bytes[MANIFEST_NAME] = manifest_bytes
        sums_lines = [
            "%s  %s" % (_sha256(files_bytes[name]), name)
            for name in (WASM_NAME, SOURCE_NAME, LAUNCHER_NAME, README_NAME, MANIFEST_NAME)
        ]
        files_bytes[SUMS_NAME] = ("\n".join(sums_lines) + "\n").encode("utf-8")

    # Write only after every self-check passed.  The output directory is
    # created on success; files are written in a fixed order.
    out_dir.mkdir(parents=True, exist_ok=True)
    for name in (WASM_NAME, SOURCE_NAME, LAUNCHER_NAME, README_NAME, MANIFEST_NAME, SUMS_NAME):
        (out_dir / name).write_bytes(files_bytes[name])
    return result_manifest


def _git_commit() -> str | None:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(REPO_ROOT), capture_output=True, text=True, check=False
        )
    except OSError:
        return None
    text = proc.stdout.strip()
    return text if proc.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", text) else None


def _git_dirty() -> bool | None:
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"], cwd=str(REPO_ROOT), capture_output=True, text=True, check=False
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    return bool(proc.stdout.strip())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the fool compiler distribution (Draft 11).")
    parser.add_argument("--out", default=DEFAULT_OUT, help="absent or empty output directory outside the repository (default: dist)")
    parser.add_argument("--json", action="store_true", help="print the manifest JSON instead of a short summary")
    args = parser.parse_args(argv)
    try:
        manifest = build(args.out)
    except (DistError, ValueError, RuntimeError, OSError) as exc:
        print("bootstrap.dist error: %s" % exc, file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
    else:
        print("distribution written to %s" % Path(args.out).resolve())
        print("  %s  %d bytes  sha256 %s" % (WASM_NAME, manifest["stage2"]["bytes"], manifest["stage2"]["sha256"]))
        print("  %s  %d bytes  sha256 %s" % (SOURCE_NAME, manifest["source"]["S"]["bytes"], manifest["source"]["S"]["sha256"]))
        print("  %s, %s, %s" % (LAUNCHER_NAME, README_NAME, MANIFEST_NAME))
        print("  Stage2 == Stage3 raw bytes: %s" % manifest["fixed_point"])
        print("  unseen probe: %s" % manifest["unseen_probe"]["values"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
