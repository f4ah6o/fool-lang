"""Build Draft 15 assets (or full static site) for the fool-lang GitHub Pages demo.

Generates:
  - <assets>/stage2.wasm           (self-hosted Draft 15 compiler Wasm, ABI v2)
  - <assets>/compiler-source.fool  (concatenated 203-function compiler source S)
  - <assets>/v1.fool               (unmodified language/v1.fool for GPU demo)
  - <assets>/launcher.mjs          (standalone Node.js ABI v2 launcher from host10.mjs)
  - <assets>/stage-manifest.json   (build-time Stage1/2/3 verification summary)
  - <assets>/gpu-shaders.json      (WGSL expression + Draft 11 control-flow + Draft 15 program shaders)

No WebGPU adapter or wgpu/numpy package is required to build the assets; the WGSL
shader strings are pure Python constants in ``gpu.compiler.*``.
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
import types
from pathlib import Path
from typing import Any

WEB_DIR = Path(__file__).resolve().parent
DEFAULT_SOURCE_REPO = WEB_DIR.parent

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


def _git_commit(repo_root: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except OSError:
        pass
    return None


def _ensure_numpy_stub() -> None:
    """Provide a lightweight numpy stub if numpy is absent (only WGSL strings are read)."""
    if "numpy" in sys.modules:
        return
    try:
        import numpy  # noqa: F401
    except ImportError:
        stub = types.ModuleType("numpy")
        stub.uint32 = int  # type: ignore[attr-defined]
        sys.modules["numpy"] = stub


def _load_modules(source_repo: Path) -> tuple[Any, Any, Any, Any, Any, Any]:
    resolved = str(source_repo.resolve())
    if resolved not in sys.path:
        sys.path.insert(0, resolved)
    import bootstrap  # type: ignore[import-not-found]
    from bootstrap import stage as bootstrap_stage  # type: ignore[import-not-found]
    from gpu.compiler import wasm_wgsl, wgsl  # type: ignore[import-not-found]

    program_ir = None
    program_wasm = None
    try:
        _ensure_numpy_stub()
        from gpu.compiler import program_ir as _pir  # type: ignore[import-not-found]
        from gpu.compiler import program_wasm as _pw  # type: ignore[import-not-found]

        program_ir = _pir
        program_wasm = _pw
    except ImportError:
        pass

    return bootstrap, bootstrap_stage, wgsl, wasm_wgsl, program_ir, program_wasm


def _export_gpu_shaders(
    source_repo: Path,
    wgsl: Any,
    wasm_wgsl: Any,
    program_ir: Any,
    program_wasm: Any,
) -> dict[str, Any]:
    rules_path = source_repo / "frontend" / "fixtures" / "v1_rules.json"
    rules = json.loads(rules_path.read_text(encoding="utf-8"))

    constants: dict[str, Any] = {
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
    }

    shaders: dict[str, str] = {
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
    }

    # Draft 11 control-flow frontend & control Wasm encoder shaders.
    has_control_flow = hasattr(wgsl, "control_flow_shader") and hasattr(
        wasm_wgsl, "control_ops_shader"
    )
    if has_control_flow:
        constants.update(
            {
                "PLAN_FIELDS": wgsl.PLAN_FIELDS,
                "CF_RESULT_FIELDS": wgsl.CF_RESULT_FIELDS,
                "CF_DIAG_FIELDS": wgsl.CF_DIAG_FIELDS,
                "CF_STATE_OK": wgsl.CF_STATE_OK,
                "CF_STATE_SYNTAX": wgsl.CF_STATE_SYNTAX,
                "CF_STATE_UNSUPPORTED": wgsl.CF_STATE_UNSUPPORTED,
                "CF_STATE_TYPE": wgsl.CF_STATE_TYPE,
                "CTRL_FUNCTION_FIELDS": wasm_wgsl.CTRL_FUNCTION_FIELDS,
                "CTRL_INSTRUCTION_FIELDS": wasm_wgsl.CTRL_INSTRUCTION_FIELDS,
                "CTRL_MAX_PARAMS": wasm_wgsl.CTRL_MAX_PARAMS,
                "CTRL_STATE_OK": wasm_wgsl.CTRL_STATE_OK,
                "CFI_MODULE_SIZE": wasm_wgsl.CFI_MODULE_SIZE,
                "CFI_FIELDS": wasm_wgsl.CFI_FIELDS,
            }
        )
        shaders.update(
            {
                "control_flow": wgsl.control_flow_shader(),
                "control_ops": wasm_wgsl.control_ops_shader(),
                "control_offsets": wasm_wgsl.control_offsets_shader(),
                "control_totals": wasm_wgsl.control_totals_shader(),
                "control_bytes": wasm_wgsl.control_bytes_shader(),
                "control_frame_plan": wasm_wgsl.control_frame_plan_shader(),
                "control_frame_functions": wasm_wgsl.control_frame_functions_shader(),
                "control_frame_bodies": wasm_wgsl.control_frame_bodies_shader(),
            }
        )

    # Draft 15 multi-function program IR (variable-capacity + [u32]/bool + linear memory) & Wasm encoder shaders.
    has_program_ir = (
        program_ir is not None
        and program_wasm is not None
        and hasattr(program_ir, "_WGSL_FRONT")
        and hasattr(program_wasm, "program_ops_shader")
    )
    has_program_ir_v15 = has_program_ir and hasattr(program_ir, "_WGSL_CAP") and hasattr(program_ir, "_WGSL_CALL_SCAN")
    if has_program_ir:
        constants.update(
            {
                "PIR_MAX_FUNCTIONS": program_ir.MAX_FUNCTIONS,
                "PIR_MAX_PARAMS": program_ir.MAX_PARAMS,
                "PIR_ROW_WORDS": program_ir._ROW_WORDS,
                "PIR_DECL_FIELDS": program_ir._DECL_FIELDS,
                "PIR_RES_FIELDS": program_ir._RES_FIELDS,
                "PIR_CALL_FIELDS": program_ir._CALL_FIELDS,
                "PIR_MAX_OUT": program_ir._MAX_OUT,
            }
        )
        pir_shaders: dict[str, str] = {
            "pir_decl": program_ir._WGSL_DECL,
            "pir_dup": program_ir._WGSL_DUP,
            "pir_graph": program_ir._WGSL_GRAPH,
            "pir_clo_init": program_ir._WGSL_CLOSURE_INIT,
            "pir_clo_step": program_ir._WGSL_CLOSURE_STEP,
            "pir_clo_finish": program_ir._WGSL_CLOSURE_FINISH,
            "pir_front": program_ir._WGSL_FRONT,
            "pir_fixup": program_ir._WGSL_FIXUP,
            "program_ops": program_wasm.program_ops_shader(),
            "program_offsets": program_wasm.program_offsets_shader(),
            "program_totals": program_wasm.program_totals_shader(),
            "program_bytes": program_wasm.program_bytes_shader(),
            "program_body_entries": program_wasm.program_body_entries_shader(),
            "program_body_lens": program_wasm.program_body_lens_shader(),
            "program_frame_sizes": program_wasm.program_frame_sizes_shader(),
            "program_export_entries": program_wasm.program_export_entries_shader(),
            "program_frame_bodies": program_wasm.program_frame_bodies_shader(),
            "program_frame_funcs": program_wasm.program_frame_funcs_shader(),
            "program_frame_layout": program_wasm.program_frame_layout_shader(),
        }
        if hasattr(program_ir, "_WGSL_CAP"):
            pir_shaders["pir_cap"] = program_ir._WGSL_CAP
        if hasattr(program_ir, "_WGSL_PTOK"):
            pir_shaders["pir_ptok"] = program_ir._WGSL_PTOK
        if hasattr(program_ir, "_WGSL_CALL_SCAN"):
            pir_shaders["pir_call_scan"] = program_ir._WGSL_CALL_SCAN
        shaders.update(pir_shaders)

    return {
        "schema": "fool-gpu-shaders/4",
        "has_control_flow": has_control_flow,
        "has_program_ir": has_program_ir,
        "has_program_ir_v15": has_program_ir_v15,
        "workgroup_size": wgsl.WORKGROUP_SIZE,
        "constants": constants,
        "rules": rules,
        "opcode_table": [int(v) for pair in wasm_wgsl.OPCODE_TABLE for v in pair],
        "shaders": shaders,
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
        "schema": "fool-pages-manifest/4",
        "draft": "Draft 15",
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
            if key in manifest
        },
    }


def build_assets(
    assets_dir: Path,
    *,
    source_repo: Path = DEFAULT_SOURCE_REPO,
    skip_wasm: bool = False,
) -> None:
    source_repo = source_repo.resolve()
    assets_dir = assets_dir.resolve()
    assets_dir.mkdir(parents=True, exist_ok=True)

    bootstrap, bootstrap_stage, wgsl, wasm_wgsl, program_ir, program_wasm = _load_modules(
        source_repo
    )

    # 1. Export concatenated compiler source S and unmodified language/v1.fool.
    source_text = bootstrap.compiler_source()
    source_bytes = source_text.encode("utf-8")
    (assets_dir / "compiler-source.fool").write_bytes(source_bytes)

    v1_path = source_repo / "language" / "v1.fool"
    if v1_path.is_file():
        shutil.copyfile(v1_path, assets_dir / "v1.fool")

    # 2. Export standalone Node.js ABI v2 launcher (host10.mjs -> launcher.mjs).
    host10_path = source_repo / "bootstrap" / "host10.mjs"
    if host10_path.is_file():
        shutil.copyfile(host10_path, assets_dir / "launcher.mjs")

    # 3. Export WGSL compute shaders directly from gpu/compiler/.
    shaders_bundle = _export_gpu_shaders(
        source_repo, wgsl, wasm_wgsl, program_ir, program_wasm
    )
    (assets_dir / "gpu-shaders.json").write_text(
        json.dumps(shaders_bundle, ensure_ascii=False),
        encoding="utf-8",
    )

    commit = _git_commit(source_repo)

    # 4. Build and verify Stage1/2/3 outside the repository, then copy Stage2 Wasm.
    if skip_wasm:
        placeholder = {
            "schema": "fool-pages-manifest/4",
            "draft": "Draft 15",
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
        print(f"built Draft 15 assets (without stage2.wasm) -> {assets_dir}")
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
            f"built fool-lang Draft 15 assets -> {assets_dir} "
            f"(stage2.wasm={stage2_path.stat().st_size} bytes, "
            f"sha256={compact['stages']['stage2']['sha256'][:16]}..., "
            f"control_flow={shaders_bundle['has_control_flow']}, "
            f"program_ir={shaders_bundle['has_program_ir']}, "
            f"program_ir_v15={shaders_bundle['has_program_ir_v15']})"
        )


def build_site(
    out_dir: Path,
    *,
    source_repo: Path = DEFAULT_SOURCE_REPO,
    skip_wasm: bool = False,
) -> None:
    out_dir = out_dir.resolve()
    out_web = out_dir / "web"
    out_web.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(WEB_DIR.parent / "index.html", out_dir / "index.html")
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")
    for filename in WEB_STATIC_FILES:
        src = WEB_DIR / filename
        if not src.is_file():
            raise FileNotFoundError(f"missing static file: {src}")
        shutil.copyfile(src, out_web / filename)
    build_assets(out_dir / "assets", source_repo=source_repo, skip_wasm=skip_wasm)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the fool-lang Draft 15 GitHub Pages demo assets.")
    parser.add_argument(
        "--out",
        default="assets",
        help="output directory (default: assets when --assets-only, else site root)",
    )
    parser.add_argument(
        "--source-repo",
        default=str(DEFAULT_SOURCE_REPO),
        help="path to the fool-lang source checkout (e.g. main branch checkout)",
    )
    parser.add_argument(
        "--assets-only",
        action="store_true",
        help="generate only assets (stage2.wasm, compiler-source.fool, v1.fool, launcher.mjs, gpu-shaders.json, stage-manifest.json)",
    )
    parser.add_argument(
        "--skip-wasm",
        action="store_true",
        help="skip building Stage1/2/3 Wasm (UI/shader preview only)",
    )
    args = parser.parse_args(argv)
    source_repo = Path(args.source_repo)
    if args.assets_only:
        build_assets(Path(args.out), source_repo=source_repo, skip_wasm=args.skip_wasm)
    else:
        build_site(Path(args.out), source_repo=source_repo, skip_wasm=args.skip_wasm)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
