# Draft 16: Correctness, Independent QA & Formal Verification

本書は Draft 16 で実施した QA 欠陥修正（M1: P1-01〜P1-04）、GPU 実行証跡（M2: P1-02）、構造化差分テスト（M4）、および Lean 4 形式検証拡張（M9）の設計と実測結果を記録する。

---

## 1. Draft 15 QA 欠陥の修正（M1: P1-01〜P1-04）

| ID | Draft 15 での課題 | Draft 16 での修正内容 | 検証結果 |
|---|---|---|---|
| **P1-01** | 変異テストが実検出器ではなく簡易条件に依存する箇所があった | `qa/draft16_independent.py --group mutation` に **12 種の独立変異（M01〜M12）** を実装。各変異を「実検出器有効（KILLED 必須）」と「検出器無効対照（SURVIVED 必須）」の両方で実行し、`KILLED / SURVIVED / INVALID / ERROR / UNAVAILABLE` を厳密判定する。`qa/draft15_independent.py` も実検出器呼び出しへ修正済み。 | **12/12 KILLED**（0 SURVIVED, 0 ERROR） |
| **P1-02** | アダプタ検出とコンパイル実行のデバイス所有権が分離していた | `gpu/compiler/context.py` に `GpuContext` と `fool-gpu-evidence/1` を導入し、アダプタ情報・デバイス上限・カウンタを同一デバイスから発行する構造に統一（詳細は §2）。 | `test_gpu_context.py` 4/4 OK |
| **P1-03** | `module.fool`（116 関数）の機能実行テストが不足していた | `qa/draft15_runner.mjs` に `--mode module116`（`symbol()` トークン化を用いた 9 件の実ソース検証ケース: `single_valid`, `multi_u32_valid`, `multi_forward_ref`, `duplicate_name`, `reserved_memory`, `undefined_call`, `direct_recursion`, `bad_header`, `empty_input`）および `--mode calln` を追加し、`G0` と CPU `Stage2` の全出力一致を検証。 | 9/9 ケースで `G0 == Stage2` 一致 |
| **P1-04** | `check_bootstrap()` が `G1 == C2` を必須判定に含めていなかった | `qa/draft15_independent.py` および `qa/draft16_independent.py` の双方で `G1 == C2` と `G2 == G3 == C3` を必須化し、`qa-negative` 群で `G1 != C2`・破損 Wasm・不正証跡の拒否を負例テスト化。 | `qa-negative` 4/4 PASS |

### 1.1 12 種の独立変異テスト一覧（`--group mutation`）

1. `M01_corrupt_magic`: Wasm マジックバイト 0 の反転 → `wasm-validate` で検出（KILLED）
2. `M02_truncate_wasm`: `G0` 末尾 32 バイト切り詰め → `wasm-validate` で検出（KILLED）
3. `M03_code_section_opcode_flip`: Code セクション内の 1 バイト反転 → `wasm_equivalence.compare_wasm_modules` で検出（KILLED）
4. `M04_export_name_mutation`: `compile` エクスポート名の改変 → Export セクション比較で検出（KILLED）
5. `M05_g1_ne_c2_mismatch`: `G1` と `C2` の 1 バイト乖離 → 固定点 SHA-256 比較で検出（KILLED）
6. `M06_evidence_schema_tamper`: `schemaVersion` 改竄 → `validate_evidence_dict` で検出（KILLED）
7. `M07_llvmpipe_as_hardware`: `llvmpipe` (`adapter_type="CPU"`) のハードウェア偽装 → `classify_execution_mode` で検出（KILLED）
8. `M08_swiftshader_as_hardware`: `Google SwiftShader` のハードウェア偽装 → `classify_execution_mode` で検出（KILLED）
9. `M09_invalid_syntax_rejected`: 構文エラーソースのコンパイル → Stage2 コンパイラが拒否（KILLED）
10. `M10_non_bijective_local_aliasing`: 非全単射なローカル変数縮約（local 3 → local 2） → `wasm_equivalence` が `STRUCTURALLY_DIFFERENT` として検出（KILLED）
11. `M11_missing_execution_mode`: `executionMode` 欠落証跡 → `validate_evidence_dict` で検出（KILLED）
12. `M12_c1_vs_g0_diff_detected`: `G0` vs `C1` の実構造差を 203 `IDENTICAL` と誤認しないこと → `wasm_equivalence` で検出（KILLED）

---

## 2. GPU デバイス所有権と実行証跡（M2: `fool-gpu-evidence/1`）

`gpu/compiler/context.py` で以下を定義し、`gpu/compiler/engine.py`・`program_ir.py`・`program_wasm.py` に統合した。

- **`ExecutionMode`**: `cpu` / `saved_replay` / `webgpu_software` / `webgpu_hardware` / `unknown` の 5 種を明示分離。
- **`classify_execution_mode(adapter_info)`**: `adapter_type == "CPU"` またはデバイス名・説明に `llvmpipe` / `swiftshader` / `lavapipe` / `software` / `microsoft basic render` / `warp` を含む場合は必ず `webgpu_software` に分類し、物理ハードウェア GPU と誤認しない。
- **`GpuContext`**: アダプタ取得、上限検査（`GPULimitError`、`wgpu-py` 0.33 のハイフン区切りキーを正規化対応）、デバイス喪失検査（`GPUDeviceLostError`）、`require_hardware=True` によるソフトウェアアダプタ拒否（`GPUHardwareRequiredError`）、シェーダ／パイプラインキャッシュ（WGSL SHA-256 キー）、コンパイル単位カウンタ（`dispatch_count`, `allocated_bytes`, `upload_bytes`, `readback_bytes`, `pipeline_creations`, `shader_compilations`, `buffer_allocations`）を一元所有する。
- **`GpuExecutionEvidence` (`fool-gpu-evidence/1`)**: `commit`, `sourceSha256`, `artifactSha256`, `executionMode`, `adapter`, `backend`, `deviceLimits`, `deviceFeatures`, `inputBytes`, `functionCount`, `irCount`, `dispatchCount`, `allocatedBytes`, `uploadBytes`, `readbackBytes`, `timings`, `status`, `contextId` を記録する。
- **CPU 専用環境での互換性**: `wgpu` は任意インポートとし、`wgpu` 未導入の CPU CI 環境でも `ExecutionMode`・`classify_execution_mode`・`validate_evidence_dict` を安全に利用可能とした。

---

## 3. 構造化差分テストと Shrinker（M4: `qa/differential.py`）

決定論的シード（既定 `20261224`）に基づき、有効な FOOL プログラム（80%）と意図的に不正なプログラム（20%）を生成し、保存済み `G0`（および `--live-gpu` 時はライブ GPU コンパイラ）と CPU `Stage2` の間でコンパイル成否・`wasm-validate`・Node.js 実行結果をバッチ照合する `qa/differential.py` を実装した。不一致検出時は構文ベースの `shrink_program()` で最小再現ケースを自動縮小する。

| Tier | Seed | 生成件数 | 有効 / 無効 | 実行コンパイル数 | 不一致数 | 所要時間 | 判定 |
|---|---:|---:|---:|---:|---:|---:|---|
| `smoke` | `20261224` | 100 | 80 / 20 | 52 | **0** | 8.812 s | **PASS** |
| `standard` | `20261224` | 1,000 | 800 / 200 | 520 | **0** | 88.991 s | **PASS** |
| `extended` | `20261224` | 10,000 | — | — | — | — | 未実行（長時間バッチ用） |

---

## 4. Lean 4 形式検証の拡張（M9: `proofs/LocalRenaming.lean`）

既存の `proofs/CapacityBounds.lean`（排他的 prefix-sum の非重複・境界定理）を維持したうえで、`qa/wasm_equivalence.py` が行う **パラメータ固定・全単射ローカル変数リネーミング** の意味保存を形式化した `proofs/LocalRenaming.lean` を追加した。

- `sorry`、`admit`、根拠のない `axiom` は一切含まない（`qa/draft16_independent.py --group lean` でも静的禁止検査を実施）。
- ローカル環境には `lean` バイナリが未導入のためローカル実行結果は `UNAVAILABLE`（exit 77）として誠実に扱い、GitHub Actions `CPU required (no GPU)` ジョブ（Lean 4.24.0）で全証明ファイルを検証する。

---

## 5. Draft 16 独立 QA 実行結果サマリ（`qa/draft16_independent.py`）

### 5.1 CPU / 保存再生群（ローカル実測・exit 0）

- `bootstrap/tests/test_draft16_qa.py -v`: **4/4 OK**（40.026 s）
  - 内包される `qa/draft16_independent.py` 8 群: `model`, `qa-negative`, `mutation` (12/12 KILLED), `struct`, `replay` (`executionMode="saved_replay"`), `equivalence`, `differential` (`smoke`, 100 件 0 mismatch), `browser` — **8/8 PASS**。

### 5.2 ライブ WebGPU 群（ローカル `llvmpipe` Vulkan ソフトウェアアダプタ・`executionMode="webgpu_software"`・exit 0）

| Group | 判定 | 所要時間 | 確認内容 |
|---|---|---:|---|
| `capacity` | **PASS** | 15.304 s | 可変容量 storage buffer + `GPULimitError` 境界検査 |
| `memory` | **PASS** | 0.225 s | 線形メモリ 5 プリミティブ（`memgrow`/`mstore32`/`mstore8`/`mload32`/`mload8`）ライブコンパイル＋Node 実行 |
| `gpu` | **PASS** | 23.114 s | 203 関数 `G0`（56,423 B, SHA-256 `a571188f...`）ライブ WebGPU コンパイル + `fool-gpu-evidence/1` + `wasm-validate` |
| `bootstrap` | **PASS** | 28.714 s | ライブ `G0 -> G1 -> G2 -> G3` 連鎖で `G1 == C2` および `G2 == G3 == C3`（85,233 B, SHA-256 `50af6458...`） |
| `fixedpoint` | **PASS** | 0.285 s | ライブ `G0` の `module116` 9 ケース出力が CPU `Stage2` と完全一致 |
| `benchmark` | **PASS** | 0.547 s | `GpuContext` 再利用時のバイト一致（cold == warm）確認 |
