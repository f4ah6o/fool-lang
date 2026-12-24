# Draft 16: Browser WebGPU Self-Hosting Readiness

本書は、M8（Browser Self-Hosting への準備）として実施した WGSL シェーダの Dawn 8KB private memory 監査および `qa/browser_smoke.mjs` の検証結果を記録する。本 PR では `gh-pages` ブランチへの直接 push や公開デモの書き換えは行わない。

---

## 1. Dawn 8KB Private Memory 制限監査（`qa/browser_smoke.mjs`）

Chrome / Dawn の WebGPU バックエンドはシェーダの `var<private>` 使用量に対して 8,192 B（8 KiB）の上限を課す。`qa/browser_smoke.mjs` はリポジトリ内の全 WGSL 生成元ファイルを静的走査し、`var<private>` 配列・スカラーの推定バイト数、最大 `@binding` 番号、最大 `@workgroup_size` を監査する。

| ファイル | `var<private>` 推定バイト数 | Dawn 8KB 制限内 (`<= 8192 B`) | 最大 `@binding` | 最大 `@workgroup_size` |
|---|---:|---|---:|---:|
| `gpu/compiler/program_ir.py` | **28 B** | **PASS** | 22 | 64 |
| `gpu/compiler/program_wasm.py` | **0 B** | **PASS** | 7 | 64 |
| `gpu/compiler/wgsl.py` | **2,632 B** | **PASS** | 14 | 64 |

全 3 ファイルが Dawn 8KB private memory 制限を大幅に下回っており、プライベートメモリ超過によるブラウザ WebGPU パイプライン生成失敗のリスクはない。

---

## 2. Node.js 実行とブラウザ WebGPU 実行の分離

`qa/browser_smoke.mjs` を Node.js（v18 / v26）上で実行した場合、JSON レポートは以下を明示する。

- `all_private_limits_ok: true`
- `browser_webgpu_runtime: { available: false, executionMode: "unavailable", reason: "navigator.gpu not exposed in this JS runtime (Node.js without browser WebGPU)" }`

Node.js 上での静的 WGSL 監査通過を「ブラウザ WebGPU 実行成功」と偽って報告しない設計としている。

---

## 3. Draft 19（Browser Self-Hosting）へ向けた残課題

1. **バインディング数上限**: `program_ir.py` の最大 `@binding` は 22 であり、WebGPU 既定下限（`maxStorageBuffersPerShaderStage = 8`）を超えるパスが存在する。ブラウザ実行前に `adapter.limits.maxStorageBuffersPerShaderStage` を確認し、既定 8 の環境向けに storage buffer をパック（統合）する作業が必要である（Draft 17/19 で対応）。
2. **Web Worker 分離**: 203 関数のコンパイル（現状 `llvmpipe` で 24.25 s、実 GPU でも数百 ms〜数秒見込み）をブラウザ UI スレッドから分離するため、Dedicated Worker 上での `navigator.gpu` + `WebAssembly.instantiate` 構成を Draft 19 で実装する。
3. **証跡表示**: ブラウザデモ上で `executionMode`（`webgpu_hardware` / `webgpu_software`）と `G0`/`G1`/`G2` の SHA-256 を可視化する。
