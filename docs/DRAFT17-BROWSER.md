# Draft 17 — Browser WebGPU Verification

## 1. Execution Subject and Scope

This specification defines the browser WebGPU verification path implemented in:

- [qa/draft17_browser/index.html](../qa/draft17_browser/index.html)
- [qa/draft17_browser/harness.mjs](../qa/draft17_browser/harness.mjs)
- [qa/draft17_browser_verify.py](../qa/draft17_browser_verify.py)
- [qa/browser_smoke.mjs](../qa/browser_smoke.mjs) (existing static WGSL audit, preserved intact)

## 2. Responsibility Inventory (Python Host vs Browser)

| Stage | Python Host (`gpu/compiler/`) | Browser (`qa/draft17_browser/harness.mjs`) |
| --- | --- | --- |
| WGSL shader source | SSOT generator (`gpu/compiler/wgsl.py`) served via `/api/wgsl` | Fetches exact WGSL strings, compiles via `device.createShaderModule()` + `getCompilationInfo()` |
| Adapter & device | `wgpu` native backend | `navigator.gpu.requestAdapter()` -> `adapter.requestDevice()` (records `isFallbackAdapter`, `adapter.info`, `device.limits`) |
| Compute dispatch | Full multi-pass compiler pipeline (lexer -> parser -> IR -> typecheck -> control_flow -> program_wasm) | Live `tokenize` compute pipeline creation, buffer upload, dispatch, and `mapAsync` readback from 1 fn up to 203 fn (`324,257` bytes) |
| Full Wasm emission | `bootstrap.compile_source` (Seed C0) or `bootstrap/host10.mjs` (G0 Wasm) via `/api/compile` | Receives generated Wasm bytes, runs `WebAssembly.validate()`, instantiates, and verifies execution results + input-mutation sensitivity |
| Saved artifact replay | Serves `gpu/compiler/results/draft15-gpu-compiler.wasm.json` via `/api/saved-g0` | Validates & hashes saved G0 in an explicitly separated `saved_replay` mode |

> [!NOTE]
> Full browser-side multi-pass Wasm emission (replacing the Python host orchestrator entirely in JS) is explicitly marked `full_browser_compile_implemented: false` in the report. Saved Wasm replay, host-compiled Wasm, and static WGSL audits are never counted as full browser WebGPU compilation.

## 3. Execution Mode Separation

Every run of `python3 qa/draft17_browser_verify.py` reports 5 independent rows:

1. `browser_webgpu_live`: Real browser `navigator.gpu` shader compilation (`11` WGSL shaders) and compute dispatch/readback (`1` fn to `203` fn).
2. `physical_gpu`: Hardware (non-fallback) WebGPU adapter in the browser (`UNAVAILABLE` when only software/SwiftShader is present).
3. `software_webgpu`: Software/fallback WebGPU adapter in the browser (e.g. Chrome SwiftShader).
4. `saved_replay`: Validation and SHA-256 verification of the saved G0 artifact (`draft15-gpu-compiler.wasm.json`), never counted as live compilation.
5. `static_audit`: Existing `node qa/browser_smoke.mjs` 8,192-byte `var<private>` Dawn/Tint budget audit.

## 4. Verification Conditions

- All 11 WGSL shaders from `gpu/compiler/wgsl.py` must compile with `0` errors in `getCompilationInfo()`.
- Compute dispatch + readback must succeed across `small_1fn`, `small_2fn`, `medium_8fn`, `medium_16fn`, and `compiler_203fn` (`324,257` bytes, `203` functions).
- Cold vs warm metrics (multiple runs, median, dispatch count, readback count & bytes, pipeline creations) are recorded on identical input.
- Input-mutation test (`x + 1` vs `x + 2`) must produce different Wasm bytes (`wasm_changed: true`) and different execution results (`result_changed: true`), both passing `WebAssembly.validate()`.
- If `navigator.gpu` or a hardware adapter is absent, only that row is marked `UNAVAILABLE` with diagnostics; results are never fabricated.

## 5. Reproduction

```sh
python3 qa/draft17_browser_verify.py --json /tmp/draft17-browser.json
python3 -m unittest -v bootstrap/tests/test_draft17_browser.py
node qa/browser_smoke.mjs
```
