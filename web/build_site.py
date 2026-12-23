"""Build assets (or full static site) for the fool-lang GitHub Pages demo.

Generates:
  - <assets>/stage2.wasm           (self-hosted Draft 10 compiler Wasm)
  - <assets>/compiler-source.fool  (concatenated compiler source S)
  - <assets>/stage-manifest.json   (build-time Stage1/2/3 verification summary)
  - <assets>/gpu-shaders.json      (WGSL compute shaders exported from gpu/compiler/)

No WebGPU adapter or wgpu/numpy package is required to build the assets; the WGSL
shader strings are pure Python constants in ``gpu.compiler.wgsl`` and
``gpu.compiler.wasm_wgsl``.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import bootstrap  # noqa: E402
from bootstrap import stage as bootstrap_stage  # noqa: E402
from gpu.compiler import wasm_wgsl, wgsl  # noqa: E402

WEB_STATIC_FILES = (
    "style.css",
    "app.js",
    "fool-wasm.js",
    "fool-gpu.js",
    "wasm-disasm.js",
    "samples.js",
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git_commit() -> str | None:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except OSError:
        pass
    return None


def _export_gpu_shaders() -> dict[str, Any]:
    rules_path = REPO_ROOT / "frontend" / "fixtures" / "v1_rules.json"
    rules = json.loads(rules_path.read_text(encoding="utf-8"))
    return {
        "workgroup_size": wgsl.WORKGROUP_SIZE,
        "constants": {
            "NODE_FIELDS": wgsl.NODE_FIELDS,
            "NODE_SIZE": wgsl.NODE_SIZE,
            "DIAG_FIELDS": wgsl.DIAG_FIELDS,
            "DIAG_SIZE": wgsl.DIAG_SIZE,
            "IRNODE_FIELDS": wgsl.IRNODE_FIELDS,
            "IRNODE_SIZE": wgsl.IRNODE_SIZE,
            "STATE_FIELDS": wgsl.STATE_FIELDS,
            "FRESULT_FIELDS": wgsl.FRESULT_FIELDS,
            "SENTINEL": wgsl.SENTINEL,
            "WASM_OP_FIELDS": wasm_wgsl.WASM_OP_FIELDS,
            "WASM_OP_SIZE": wasm_wgsl.WASM_OP_SIZE,
            "STATE_NONE": wasm_wgsl.STATE_NONE,
            "STATE_LOWERED": wasm_wgsl.STATE_LOWERED,
            "STATE_UNSUPPORTED": wasm_wgsl.STATE_UNSUPPORTED,
            "FRAME_INFO_FIELDS": wasm_wgsl.FRAME_INFO_FIELDS,
            "FRAME_MODULE_SIZE": wasm_wgsl.FRAME_MODULE_SIZE,
        },
        "rules": rules,
        "opcode_table": [int(v) for pair in wasm_wgsl.OPCODE_TABLE for v in pair],
        "shaders": {
            "tokenize": wgsl.tokenize_shader(),
            "scatter_tokens": wgsl.scatter_tokens_shader(),
            "depth_finalize": wgsl.depth_finalize_shader(),
            "init_brace": wgsl.init_brace_shader(),
            "mark_fn": wgsl.mark_fn_shader(),
            "scatter_fn": wgsl.scatter_fn_shader(),
            "parse": wgsl.parser_shader(False),
            "emit_ir": wgsl.emit_ir_shader(False),
            "typecheck": wgsl.typecheck_shader(False),
            "wasm_place": wasm_wgsl.place_shader(False),
            "wasm_lower": wasm_wgsl.lower_shader(False),
            "wasm_offsets": wasm_wgsl.offsets_shader(False),
            "wasm_totals": wasm_wgsl.totals_shader(False),
            "wasm_bytes": wasm_wgsl.bytes_shader(False),
            "wasm_frame_sizes": wasm_wgsl.frame_sizes_shader(False),
            "wasm_frame_plan": wasm_wgsl.frame_plan_shader(False),
            "wasm_frame_function_section": wasm_wgsl.frame_function_section_shader(False),
            "wasm_frame_exports": wasm_wgsl.frame_exports_shader(False),
            "wasm_frame_bodies": wasm_wgsl.frame_bodies_shader(False),
        },
    }


def _compact_manifest(manifest: dict[str, Any], commit: str | None) -> dict[str, Any]:
    stages_summary: dict[str, Any] = {}
    for name in ("stage1", "stage2", "stage3"):
        st = manifest["stages"][name]
        art = st.get("artifact") or {}
        stages_summary[name] = {
            "status": st.get("status"),
            "formula": st.get("formula"),
            "bytes": art.get("bytes"),
            "sha256": art.get("sha256"),
            "wasm_validate": (art.get("wasm_validate") or {}).get("status"),
        }
    return {
        "schema": "fool-pages-manifest/1",
        "built_at_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git_commit": commit,
        "overall_status": manifest["overall_status"],
        "self_hosted": manifest["self_hosted"],
        "source": manifest["source"]["S"],
        "stages": stages_summary,
        "comparison": manifest["comparison"],
        "verdicts": {
            key: manifest[key]["status"]
            for key in ("fixed_point", "seed_free", "semantic_host_free", "stage_conformance")
        },
    }


def build_assets(assets_dir: Path, *, skip_wasm: bool = False) -> None:
    assets_dir = assets_dir.resolve()
    assets_dir.mkdir(parents=True, exist_ok=True)

    # 1. Export concatenated compiler source S.
    source_text = bootstrap.compiler_source()
    source_bytes = source_text.encode("utf-8")
    (assets_dir / "compiler-source.fool").write_bytes(source_bytes)

    # 2. Export WGSL compute shaders directly from gpu/compiler/.
    shaders_bundle = _export_gpu_shaders()
    (assets_dir / "gpu-shaders.json").write_text(
        json.dumps(shaders_bundle, ensure_ascii=False),
        encoding="utf-8",
    )

    commit = _git_commit()

    # 3. Build and verify Stage1/2/3 outside the repository, then copy Stage2 Wasm.
    if skip_wasm:
        placeholder = {
            "schema": "fool-pages-manifest/1",
            "built_at_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "git_commit": commit,
            "overall_status": "skipped",
            "self_hosted": False,
            "source": {
                "bytes": len(source_bytes),
                "lines": len(source_text.splitlines()),
                "sha256": _sha256(source_bytes),
            },
            "stages": {},
            "comparison": {"status": "not_run"},
            "verdicts": {},
        }
        (assets_dir / "stage-manifest.json").write_text(
            json.dumps(placeholder, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"built assets (without stage2.wasm) -> {assets_dir}")
        return

    with tempfile.TemporaryDirectory(prefix="fool-pages-stage-") as tmp:
        stage_out = Path(tmp) / "stages"
        manifest = bootstrap_stage.run_stages(stage_out)
        if manifest.get("overall_status") != "success" or not manifest.get("self_hosted"):
            raise RuntimeError(
                f"bootstrap stage verification failed: overall_status={manifest.get('overall_status')!r}, "
                f"self_hosted={manifest.get('self_hosted')!r}"
            )
        stage2_path = stage_out / "stage2" / "stage2.wasm"
        shutil.copyfile(stage2_path, assets_dir / "stage2.wasm")
        compact = _compact_manifest(manifest, commit)
        (assets_dir / "stage-manifest.json").write_text(
            json.dumps(compact, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(
            f"built fool-lang assets -> {assets_dir} "
            f"(stage2.wasm={stage2_path.stat().st_size} bytes, "
            f"sha256={compact['stages']['stage2']['sha256'][:16]}...)"
        )


def build_site(out_dir: Path, *, skip_wasm: bool = False) -> None:
    out_dir = out_dir.resolve()
    out_web = out_dir / "web"
    out_web.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(REPO_ROOT / "index.html", out_dir / "index.html")
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")
    for filename in WEB_STATIC_FILES:
        src = WEB_DIR / filename
        if not src.is_file():
            raise FileNotFoundError(f"missing static file: {src}")
        shutil.copyfile(src, out_web / filename)
    build_assets(out_dir / "assets", skip_wasm=skip_wasm)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the fool-lang GitHub Pages demo assets.")
    parser.add_argument(
        "--out",
        default="assets",
        help="output directory (default: assets when --assets-only, else site root)",
    )
    parser.add_argument(
        "--assets-only",
        action="store_true",
        help="generate only assets (stage2.wasm, compiler-source.fool, gpu-shaders.json, stage-manifest.json)",
    )
    parser.add_argument(
        "--skip-wasm",
        action="store_true",
        help="skip building Stage1/2/3 Wasm (UI/shader preview only)",
    )
    args = parser.parse_args(argv)
    if args.assets_only:
        build_assets(Path(args.out), skip_wasm=args.skip_wasm)
    else:
        build_site(Path(args.out), skip_wasm=args.skip_wasm)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
