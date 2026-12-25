# Draft 17: Native Real-GPU Verification Specification

本書は、Draft 17 Section 4.A（物理 GPU によるネイティブ WebGPU 再生成・段階検証・固定点検証・ベンチマーク）の実行主体、入力、出力、検証条件、非対応（`UNAVAILABLE`）条件、および再現手順を定義する仕様書である。

関連文書:
- [DRAFT16-HARDWARE.md](DRAFT16-HARDWARE.md)（実行モード分離と `--require-hardware` 契約）
- [DRAFT16-BENCHMARK.md](DRAFT16-BENCHMARK.md)（Draft 16 キャッシュ・計測基準）
- [DRAFT15-GPU-BOOTSTRAP.md](DRAFT15-GPU-BOOTSTRAP.md)（GPU 自己コンパイル G0→G1→G2→G3）

---

## 1. 実行主体とモード分離（Execution Subject）

ネイティブ実機検証は Python WebGPU ホスト（`wgpu-py` + [`GpuContext`](../gpu/compiler/context.py)）を通じて物理 GPU 上で compute shader を実行する経路を対象とする。

すべての実行結果には明示的な `executionMode` を付与し、以下を厳格に分離する。

| `executionMode` | 実行主体 | 物理 GPU 実証としての扱い |
|---|---|---|
| `webgpu_hardware` | 物理 GPU（`discrete-gpu` / `integrated-gpu`、かつソフトウェアトークン非該当） | **物理 GPU 実証対象** |
| `webgpu_software` | ソフトウェア WebGPU（`llvmpipe`, `SwiftShader`, `lavapipe`, `WARP` 等） | ソフトウェア WebGPU（物理 GPU ではない） |
| `saved_replay` | 保存済み `draft15-gpu-compiler.wasm.json` の Node.js 再生 | 独立した回帰群（ライブ GPU ではない） |
| `cpu` | CPU コンパイラ（Stage1/2/3） | 非 GPU |
| `unknown` | アダプタ情報欠落または識別不能 | **受理しない（`webgpu_hardware` へ絶対に昇格させない）** |

### アダプタ帰属不変条件（Adapter Ownership Invariant）

- 記録する `adapter`、`backend`、`adapterType`、`deviceLimits`、`deviceFeatures` は、**実際に compute shader を dispatch した `GpuContext` / `wgpu.GPUDevice` 自身から取得したもの**でなければならない。
- 別途取得したアダプタ情報で生成主体を代用してはならない。
- 識別不能（`unknown`）なアダプタを `webgpu_hardware` に昇格させてはならない。

---

## 2. 入力と単一真実源（SSOT）

入力の単一真実源（SSOT）は [`bootstrap.compiler_source()`](../bootstrap/__init__.py) とする。

- 現行基準サイズ: **324,257 bytes**（203 関数）
- 現行基準 SHA-256: `c7486bfebcebc5dc0991d5ee094f7df97250da728ee416e177997b6cf9dbe446`

### 段階検証ラダー（Staging Ladder）

`compiler_source()` の累積モジュール構成に対応する以下の 6 段階を、同一の WebGPU コンパイル経路（`gpu.compiler.program_wasm.program_compile`）へ順に通す。

| Rung（関数数） | 累積モジュール構成 | 目的 |
|---:|---|---|
| `8` | `rules_source` | 最小構成の宣言・演算テーブル |
| `16` | `+ lexer.fool` | 字句解析器追加 |
| `67` | `+ parser.fool` | 構文解析器追加 |
| `72` | `+ wasm.fool` | Wasm エンコーダ補助追加 |
| `116` | `+ module.fool` | モジュール IR・命令生成追加 |
| `203` | `+ driver.fool` | 完全自己ホストコンパイラ全文 |

---

## 3. 出力と実行証跡（Outputs & Evidence）

ハーネス [`qa/draft17_native_gpu.py`](../qa/draft17_native_gpu.py) は `schemaVersion: "fool-draft17-native-gpu/1"` の JSON レポートを出力し、各ライブ GPU 実行に [`fool-gpu-evidence/1`](../gpu/compiler/context.py) と以下の項目を記録する。

1. **入力証跡**: `input_bytes`、`input_sha256`、`function_count`
2. **実行主体証跡**: 実際に dispatch した device の `adapter`、`backend`、`adapterType`、`executionMode`、`deviceLimits`、`deviceFeatures`
3. **シェーダ証跡**: `shader_hashes`（各 WGSL シェーダ文字列の SHA-256 辞書）
4. **処理段階内訳**: `stage_breakdown`（`frontend`、`encoder`、`total`、`frontend_stages`）
5. **CPU 担当部分の明示**: `cpu_owned_parts`
   - WebGPU バッファ確保と入力配列アップロード
   - compute pass / dispatch エンコードと queue submit
   - GPU 出力バッファの readback と GPU 報告サイズによるスライス
   - `wasm-validate` 検証および Node.js / Wasm 実行（G1/G2/G3・module116・子プログラム）

---

## 4. 検証条件（Verification Conditions）

### 4.1 段階検証ラダー（`hardware-ladder`）

- 8 → 16 → 67 → 72 → 116 → 203 関数の順に同一 WebGPU 経路を通す。
- 各 rung で `wasm-validate`、関数数一致、証跡スキーマ妥当性を確認する。
- 途中で失敗した場合は `last_successful_rung` と `first_failure`（失敗 rung、段階、エラー内容、要求量と実 `deviceLimits`）を記録して `FAIL` とする。

### 4.2 203 関数二重生成・機能検証（`hardware-full`）

1. **決定性（Double Fresh Generation）**: 同一条件で 203 関数 `compiler_source()` を 2 回新規生成し、生バイト列の完全一致（`run1 == run2`）を要求する。
2. **Wasm 妥当性**: `wasm-validate` が成功すること。
3. **ABI・メモリアクセス検証**: エクスポート ABI（`compile`、`memory`）および線形メモリ操作（`memgrow` / `mstore32` / `mstore8` / `mload32` / `mload8`）のライブ実行結果を照合する。
4. **116 関数実行例（`module116`）**: 生成した G0 上で `qa/draft15_runner.mjs --mode module116` を実行し、CPU Stage2 の出力と一致すること。
5. **子プログラムと診断**: 正常な子プログラムを実行して期待結果を得ること、および不正な子プログラムに対して診断エラーが返ることを確認する。

### 4.3 固定点検証（`hardware-fixedpoint`）

- ライブ生成した `G0` に同一ソース `S = compiler_source()` を渡し、Node/Wasm で `G1` → `G2` → `G3` を生成する。
- 新規生成した CPU Stage2（`C2`）および Stage3（`C3`）と**生バイト比較**し、以下をすべて要求する:
  - `G1 == G2 == G3 == C2 == C3`（生バイト列一致、かつ非空）
- **`G0 == G1` は要求しない**（GPU コンパイラと CPU Stage1/2 はローカル割当等の構造差がありうるため）。
- **固定ハッシュ値の一致だけで合格させない**。既知の参考値（`G1`: 85,233 bytes、SHA-256 `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72`）は観測情報として併記するのみであり、必ず新鮮な `C2`/`C3` との生バイト一致を判定条件とする。

### 4.4 保存済み G0 再生（`saved-replay`）

- `gpu/compiler/results/draft15-gpu-compiler.wasm.json` の再生検証は独立した `saved-replay` 群（`executionMode = "saved_replay"`）に分離し、ライブ GPU 群の合格条件に含めない。

### 4.5 Cold vs Warm ベンチマーク（`hardware-benchmark`）

- 同一機器・同一入力に対して **cold**（新規 `GpuContext`）と **warm**（パイプラインキャッシュ済み `GpuContext` 再利用）を分離し、複数回の実測を行う。
- 報告項目:
  - 各回の実測時間および中央値（`median_ms`）
  - `dispatch_count`
  - `readback_count` および転送バイト数（`readback_bytes`, `upload_bytes`）
  - `pipeline_creations` および `pipeline_cache_hits`
- 正しさの条件: cold で `pipeline_creations > 0`、warm で `pipeline_creations == 0`、カウンタ欠落なし、出力 Wasm のバイト一致と `wasm-validate` 成功。速度の大小（`warm_ms < cold_ms`）は合否条件にしない。

---

## 5. 非対応条件（`UNAVAILABLE`）と終了コード

| 終了コード | 条件 |
|---:|---|
| `0` | 選択されたすべてのグループが `PASS` |
| `1` | 1 つ以上のグループが `FAIL`（`UNAVAILABLE` と混在しても `FAIL` 優先） |
| `77` | `FAIL` が 0 件かつ 1 つ以上のグループが `UNAVAILABLE` |

`UNAVAILABLE` として分類してよいのは以下の 3 条件のみとする。

1. 任意の GPU 依存パッケージ（`wgpu` / `numpy`）が未導入（`ImportError`）
2. 利用可能な WebGPU アダプタが存在しない（`GPUUnavailableError`）
3. `--require-hardware` 指定時に検出されたアダプタがソフトウェアまたは識別不能（`GPUHardwareRequiredError`）

プログラムの不具合（`TypeError` / `AttributeError` / 内部 `ImportError`）、実行中の `GPUDeviceLostError`、`GPULimitError`、証跡不整合、検証失敗はすべて **`FAIL`**（終了コード `1`）とする。

---

## 6. 再現コマンドと現在の実機ステータス

### GPU 不要の契約・ユニット試験

```bash
python3 -m unittest -v bootstrap/tests/test_draft17_native_gpu.py
python3 qa/draft17_native_gpu.py --group contract --group saved-replay
```

### 物理 GPU 実機検証（`--require-hardware`）

```bash
python3 qa/draft17_native_gpu.py \
  --require-hardware \
  --group hardware-ladder \
  --group hardware-full \
  --group hardware-fixedpoint \
  --group hardware-benchmark \
  --json logs/draft17-native-gpu.json
```

### 現在の実機実測ステータス

本開発環境（Linux VM、`wgpu` 未導入、物理 GPU 非搭載）では、物理 GPU 実機検証（`hardware-ladder` / `hardware-full` / `hardware-fixedpoint` / `hardware-benchmark`）は **未測定（`UNAVAILABLE`、終了コード `77`）** である。実機結果を捏造せず、物理 GPU 搭載マシンまたは許可済み `[self-hosted, gpu]` ランナー上で上記コマンドを実行して実測を完了させる。
