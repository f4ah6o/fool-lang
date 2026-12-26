# Draft 18: ブラウザ内 WebGPU フルコンパイル検証記録

## 1. 概要と到達範囲

Draft 18 は、ブラウザ内 WebGPU（`navigator.gpu`）のみで fool ソースの解析から WebAssembly バイナリ生成（Phase 1 `tokenize`/配置 → Phase 2 `program_ir` → Phase 3 `program_wasm`）までを完結させ、**ネットワーク完全遮断（Service Worker 無効 + 全ルート `abort`）** の状態で未改変 `bootstrap.compiler_source()`（203 関数 / 324,257 B）から単一 Wasm `G0`（56,423 B）を生成し、そのブラウザ生成 `G0` による未見子プログラム実行と自己コンパイル固定点 `G1 == G2 == G3 == C2 == C3`（85,233 B）までを検証した記録である。

- **検証済み（ソフトウェア WebGPU）**: GitHub Actions Linux ランナー上の Playwright + Chromium（`HeadlessChrome/159.0.0.0`, `SwiftShader`, `software_webgpu`）で、`static_audit`・`browser_tokenize`・`browser_full_compile`・`browser_g0_self_exec`・`browser_g0_fixed_point`・`software_webgpu`・`saved_replay`・`server_reference` の全 8 必須モードが `PASS`（exit `0`）。
- **未検証（物理 GPU）**: 本 CI 環境には物理 GPU が存在しないため、`physical_gpu` は `UNAVAILABLE`（`--require-hardware` 時は exit `77`）として明確に分離記録する。ソフトウェア WebGPU の結果を物理 GPU 実測と混同しない。
- **PR 構成**:
  - PR 1（[#16](https://github.com/f4ah6o/fool-lang/pull/16) 統合済み）: Draft 17 の判定欠陥修正、`--require-mode` と終了コード `0/1/77` 厳密化、例外・シェーダ・`device.lost`・ケース欠落の `FAIL` 化、`classifyAdapter` 3 値分類、`tokenize` 正しさ照合＋3 変異、`/api/compile` の `server_reference` 明記、`cpu-required` / `browser-integration` の CI 分離。
  - PR 2（[#17](https://github.com/f4ah6o/fool-lang/pull/17)）: SSOT 静的 WGSL バンドル出力器、ブラウザ内フル WebGPU コンパイラ、オフライン隔離・動的未見入力・`1→8→16→67→72→116→203` ラダー・ブラウザ生成 `G0` 自己実行・固定点検証および本文書群。

## 2. アーキテクチャと責務分離

### 2.1 SSOT 静的 WGSL バンドル出力器（`gpu/compiler/browser_bundle.py`）

[`gpu/compiler/browser_bundle.py`](../gpu/compiler/browser_bundle.py) は、リポジトリの正本（[`gpu/compiler/wgsl.py`](../gpu/compiler/wgsl.py)・[`gpu/compiler/program_ir.py`](../gpu/compiler/program_ir.py)・[`gpu/compiler/program_wasm.py`](../gpu/compiler/program_wasm.py)・`language/v1.fool` 規則表）から入力非依存の静的バンドル `wgsl_bundle.json` を決定的に生成する。入力ごとのトークン・IR・Wasm・期待値は一切埋め込まない。

- **バンドル実測**: `262,359` B、`67` シェーダ、SHA-256 `9b19961a948db4605dee1c9247696837241910849f7f5fc9d9309c286c75e9fe`（`--check-determinism` / `--check` PASS）。
- **8 バインディング上限対応（機械的 3 バインディング・プール化）**: ブラウザ WebGPU の既定 `maxStorageBuffersPerShaderStage = 8` を超える 6 シェーダを、`fool_ro_pool`（read-only storage）・`fool_rw_pool`（read-write storage）・`fool_pool_meta`（各元の binding の offset/len）の 3 バインディングへ機械的に変換する。

| シェーダ名 | 元の storage binding 数 | パッキング後 binding 数 |
|---|---:|---:|
| `scatter_tokens` | 9 | 3 |
| `pir_cap` | 10 | 3 |
| `pir_decl` | 13 | 3 |
| `pir_call_scan` | 11 | 3 |
| `pir_graph` | 14 | 3 |
| `pir_front` | 23 | 3 |

### 2.2 GPU とホスト JS の責務分担（`qa/draft17_browser/compiler_gpu.mjs`）

[`qa/draft17_browser/compiler_gpu.mjs`](../qa/draft17_browser/compiler_gpu.mjs) は、言語の字句・構文・型・IR・Wasm 符号化を JS へ逃がさず、全 3 フェーズを `navigator.gpu` コンピュートシェーダで実行する。

- **Phase 1（字句解析・配置）**:
  - **GPU**: `tokenize`（`//` 行コメントスキップ含む）、`scan_u32` / `scan_i32` Hillis-Steele プレフィクス和、`scatter_tokens`（3-binding パック）、`init_brace`、`mark_fn`、`scatter_fn`。
  - **Host JS**: UTF-8 の u32 配列化・バッファ確保・submit、`T`/`F_gpu`/`func_starts`/`tok_start`/`tok_end` の readback。
- **Phase 2（`program_ir`）**:
  - **GPU**: `pir_cap`・`pir_ptok`・`pir_decl`・`pir_dup`・`pir_call_scan`・`pir_graph`・`pir_clo_init`/`step`/`finish`・`pir_front`（文/式解析・型検査・ローカル番号付け・全経路 return 検査・IR 出力）・`pir_fixup`。
  - **Host JS**: GPU 推定容量の排他プレフィクス和、`pir_front` 収束ループ駆動（`gmeta[3]` と active mask 更新、`res`/`fstate` 状態確認）、GPU 出力診断・命令計画配列の readback。
- **Phase 3（`program_wasm`）**:
  - **GPU**: `program_ops`・`scan_u32`・`program_offsets`・`program_totals`・`program_bytes`（ULEB/SLEB 符号化）・`program_body_entries`・`program_body_lens`・`program_frame_sizes`・`program_export_entries`・`program_frame_bodies`・`program_frame_funcs`・`program_frame_layout`（Wasm モジュール全バイト生成）。
  - **Host JS**: GPU 出力計画と名前バイトのパック・Phase 3 submit・GPU 書込み済み `module_buf[0..info[0]]` の readback と `<= 255` 範囲検査。

## 3. 実測環境と検証結果（CI Run #121）

- **実行環境**: GitHub Actions `ubuntu-latest` / Chromium `HeadlessChrome/159.0.0.0` (`/usr/bin/google-chrome`)、起動フラグ `--enable-unsafe-webgpu --use-gl=angle --use-angle=swiftshader`。
- **アダプタ証跡**: `vendor="google"`, `architecture="swiftshader"`, `isFallbackAdapter=true`, `mode="software_webgpu"`。
- **実測デバイス上限**: `maxStorageBuffersPerShaderStage=8`, `maxStorageBufferBindingSize=134,217,728` (128 MiB), `maxBufferSize=268,435,456` (256 MiB), `maxComputeWorkgroupStorageSize=16,384`, `maxComputeWorkgroupsPerDimension=65,535`, `maxBindGroups=4`。
- **オフライン隔離証跡**: `service_workers="blocked"` に加え、`server_reference` / `saved_replay` とは別の隔離済み `BrowserContext`（Context 2）で静的資産 allowlist（`/`, `/index.html`, `/harness.mjs`, `/compiler_gpu.mjs`, `/wgsl_bundle.json`, `/favicon.ico`）のみを許可して読み込み、その後 `context.route("**/*", ...)` でコンテキスト全体（page / popup / worker / subresource）を遮断。隔離直後の注入プローブ `/api/offline-probe` が `blocked=true` かつ `recorded=true` であることを確認した上でコンパイルを実行し、`offline_network_requests=[]`（`None` は `[]` へ丸めず `FAIL`）、`disallowed_load_requests=[]`、`console_errors=[]`、`page_errors=[]`、`device_lost=null`、`uncaptured_errors=[]` を検証する。
- **独立 Wasm 1.0 / ABI v2 検証と段階別デバイス証跡**: `validate_offline_full_compile` はブラウザ申告値を盲信せず、デコード済み `G0` 生バイト列に対して独立の Wasm 1.0 パーサ（magic/version、0 import、`memory` export、203 関数 export、ABI v2 署名 `compile_v2`/`scratch_required`/`workspace_required`/`result_len`/`result_error`/`result_position`、および `wasm-validate`）を実行し、`bootstrap.compiler_source()` の入力 SHA-256 と `ladder_203fn == compiler_203_g0 == browser_g0_self_exec == browser_g0_fixed_point` の暗号学的結び付けを検査する。さらに `tokenize` と `offline_full_compile` の `dispatched_device_evidence` を段階別に照合し、上流 `browser_full_compile=FAIL` 時は下流の `browser_g0_self_exec`/`browser_g0_fixed_point` を `PASS` にしない。
- **シェーダ検証**: SSOT `browser_bundle.build_browser_bundle()` の必須コアシェーダ全本について、名前・`ok=true`・`error_count=0`・`sha256`・`bytes` の一致を検証する（`first_shader_error=null`）。

### 3.1 モード別合否

| モード | 結果 | 要旨 |
|---|---|---|
| `static_audit` | `PASS` | `program_ir.py` 28 B / `program_wasm.py` 0 B / `wgsl.py` 2,632 B（全件 Dawn 8,192 B 上限内） |
| `browser_tokenize` | `PASS` | 実 WGSL 11 本コンパイル、5 ケース（203 関数 44,117 トークン含む）独立参照完全一致、3/3 変異検出 |
| `browser_full_compile` | `PASS` | オフライン 0 通信、動的未見 6 ケース、入力編集変異、2 回決定性、GPU 破損負例、1→203 全 7 段 PASS |
| `browser_g0_self_exec` | `PASS` | ブラウザ生成 `G0`（56,423 B）が未見子プログラム `child_30d4c7` を 136 B Wasm へコンパイル（30.89 ms）し `child_30d4c7(8) == 213` 一致 |
| `browser_g0_fixed_point` | `PASS` | `G0 (56,423 B) → G1 → G2 → G3` が fresh CPU `C2/C3` と生バイト一致（85,233 B, SHA-256 `50af6458...`） |
| `software_webgpu` | `PASS` | `SwiftShader` ソフトウェア WebGPU デバイスで dispatch 証跡確認 |
| `physical_gpu` | `UNAVAILABLE` | 物理 GPU 不在（`--require-hardware` 時は exit `77`） |
| `saved_replay` | `PASS` | 保存済み `G0`（56,423 B）検証。ライブ生成には計上しない |
| `server_reference` | `PASS` | `/api/compile`（`seed_c0`）5 ケース＋入力変異。ブラウザ GPU 生成には計上しない |

### 3.2 オフライン動的未見入力・変異・決定性・負例

- **動的未見 6 ケース（全 PASS、実行ごとのランダム識別子・数値生成）**:
  - `dyn_const`: `calc_e3ca99(24) -> 837`（68 B, 155.3 ms）
  - `dyn_branch`: `choose_e3ca99(17) -> 66`, `(24) -> 168`（81 B, 228.5 ms）
  - `dyn_loop`: `sumloop_e3ca99(9) -> 280`（113 B, 255.7 ms）
  - `dyn_call`: `entry_e3ca99(24) -> 938`（106 B, 105.1 ms）
  - `dyn_array`: `pick_e3ca99(0, 4, 0) -> 663`（93 B, 110.7 ms）
  - `dyn_syntax_error`: `rejected`（`E0001` at `[47, 48)`, 0 B, 83.3 ms）
- **オフライン入力編集変異**: `mut_e3ca99(24)` の定数を変更し、`wasm_changed=true`（63 B: `cf4c9879...` → `072728f3...`）、`result_changed=true`（`50` → `63`）。
- **2 回同一入力決定性**: `byte_identical=true`（71 B, SHA-256 `ad0c77a0d02113699537f7295fd6bc5e015167f18052bef4f7736fa00ff81a53`）。
- **GPU 出力破損負例（`corruptGpuOutput: true`）**: GPU 側 `module_buf[0]` に `0xFF` を注入し、`WebAssembly.validate` 失敗（`wasm_valid_on_corrupted=false`, `detected=true`）を確認。
- **GPU IR 破損負例（`corruptGpuIr: true`）**: Phase 2 終了後の GPU 側 `planBuf[0]` に不正 opcode `0xFE` を注入し、Phase 3 `program_ops` が `compile_status="unsupported"`・`bad_ops_count >= 1`・`wasm_bytes=0` で拒否（`detected=true`）することを確認。

### 3.3 未改変スケーリングラダー（`1 → 8 → 16 → 67 → 72 → 116 → 203`）

| 段 | 関数数 | 入力 (B) | 入力 SHA-256 (先頭 12 桁) | 生成 Wasm (B) | Wasm SHA-256 (先頭 12 桁) | Export 数 | Dispatches | Readbacks | 合計 (ms) |
|---|---:|---:|---|---:|---|---:|---:|---:|---:|
| `ladder_1fn` | 1 | 63 | `338ba734e6ce` | 69 | `308a0e59e48a` | 2 | 77 | 22 | 109.3 |
| `ladder_8fn` (`v1.fool`) | 8 | 2,539 | `84b6d554c99c` | 681 | `d7526463232f` | 9 | 191 | 94 | 1,232.7 |
| `ladder_16fn` (`+lexer`) | 16 | 5,846 | `946710920fe2` | 2,345 | `bc28e6df0af0` | 17 | 453 | 282 | 4,398.3 |
| `ladder_67fn` (`+parser`) | 67 | 33,796 | `65bc18b695d7` | 12,660 | `86f750295cdf` | 68 | 739 | 398 | 8,437.4 |
| `ladder_72fn` (`+wasm`) | 72 | 36,489 | `82b5ced3d420` | 13,518 | `578e07be2ed5` | 73 | 741 | 398 | 8,444.0 |
| `ladder_116fn` (`+module`) | 116 | 236,424 | `f868db61df80` | 31,839 | `7a58b5a6a874` | 117 | 5,722 | 5,303 | 70,782.8 |
| `ladder_203fn` (`compiler_source()`) | 203 | 324,257 | `c7486bfebceb` | **56,423** | **`a571188fa28a`** | 204 | 6,214 | 5,303 | 86,719.1 |

全 7 段で `WebAssembly.validate === true`。203 関数の内訳は Phase 1 `312.6 ms` / Phase 2 `86,305.6 ms`（`6,074` front steps） / Phase 3 `100.2 ms`、転送量は upload `7,607,156` B・readback `174,381,340` B。ブラウザ生成 `G0` の SHA-256（`a571188fa28a12b2f8e22bf9494f752acba4bd08c11fdeacc9e4c2285835a05e`）はネイティブ GPU 生成 `G0` と完全一致した。

### 3.4 ブラウザ生成 `G0` 自己実行・固定点および Cold / Warm 計測

- **自己コンパイル固定点**:
  - ブラウザ生成 `G0`（56,423 B, `a571188fa28a12b2f8e22bf9494f752acba4bd08c11fdeacc9e4c2285835a05e`）→ `G1`（`9,169.4 ms`）→ `G2`（`9,308.2 ms`）→ `G3`（`9,216.7 ms`）。
  - Fresh CPU `C2 / C3`（`22,274.2 ms`）と照合し、**`G1 == G2 == G3 == C2 == C3`**（`85,233` B, SHA-256 `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72`、`G0 != G1`）を確認。
- **Cold / Warm（`ladder_1fn`, 63 B）**:
  - Cold: `119.5 ms`（`39` pipeline creations, `77` dispatches, `22` readbacks, `1,300` B upload, `2,996` B readback）。
  - Warm 中央値: `105.0 ms`（samples `[106.5, 105.0, 99.7]`, `0` pipeline creations）。

## 4. 再現コマンド（ソフトウェア / 実機物理 GPU）

```sh
# 静的 WGSL バンドルの決定性・整合性チェック
python3 gpu/compiler/browser_bundle.py --check-determinism

# ソフトウェア WebGPU（Playwright Chromium SwiftShader）でのフル検証
python3 qa/draft17_browser_verify.py \
  --require-mode static_audit \
  --require-mode browser_tokenize \
  --require-mode browser_full_compile \
  --require-mode browser_g0_self_exec \
  --require-mode browser_g0_fixed_point \
  --require-mode software_webgpu \
  --require-mode saved_replay \
  --require-mode server_reference \
  --json /tmp/draft18-browser-integration.json

# 物理 GPU 実機での再現（SwiftShader 禁止・物理 GPU 不在時は exit 77 UNAVAILABLE）
python3 qa/draft17_browser_verify.py \
  --require-hardware \
  --require-mode browser_full_compile \
  --require-mode physical_gpu \
  --json /tmp/fool-browser-hw.json
```

関連文書: [spec/CONTRACT.md](../spec/CONTRACT.md)、[spec/TRACE.md](../spec/TRACE.md)、[docs/DRAFT17-BROWSER.md](DRAFT17-BROWSER.md)、[docs/DRAFT16-BROWSER.md](DRAFT16-BROWSER.md)、[docs/STATUS.md](STATUS.md)、[.github/workflows/ci.yml](../.github/workflows/ci.yml)。
