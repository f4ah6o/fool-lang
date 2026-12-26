# Draft 19: ブラウザページ内 `WebAssembly.instantiate` 実行・差分試験・ページ内固定点・GPU 同期最適化

## 1. 概要と実行主体の明示的分離

Draft 19 は、Draft 18（PR #16・PR #17）で確立したオフライン隔離ブラウザ内 WebGPU フルコンパイル（203 関数 `G0`, `56,423` B）を土台に、以下の 4 項目を実装・検証した記録である。

1. **ページ内 `WebAssembly.instantiate` による `G0` 直接実行（ABI v2 全検査）**: Node.js 別プロセス実行（`bootstrap/host10.mjs`, `execution_host: "node_host10"`）とは明確に分離し、隔離済みオフラインページ内で `WebAssembly.instantiate` を直接用いてブラウザ生成 `G0` を実行（`execution_host: "browser_inpage_webassembly"`）。
2. **ページ内差分テストスイート（vs fresh CPU `Stage2`）**: 固定シード（`20261226`）＋実行時生成入力による 14 ケース（定数・分岐・ループ・配列・関数呼出・整数境界・シフト `0/1/31/32/33`・診断 `1..7`）をページ内 `G0` でコンパイル・実行し、fresh CPU `Stage2` と全件照合（不一致時は `minimal_failing_input` を出力）。
3. **ページ内自己コンパイル固定点連鎖（`G0 → G1 → G2 → G3`）**: 隔離ページ内で `G0(S) → G1`, `G1(S) → G2`, `G2(S) → G3` を連続実行し、生バイト列を fresh CPU `Stage2 / Stage3`（`C2 / C3`）と照合。
4. **GPU 同期ボトルネックの計測と意味保存最適化**: `queue_submits` を含むカウンタを計測し、`pir_front` の収束ループを WGSL 無改変のまま複数ステップ一括エンコード（`batched_pir_front_command_encoding`）へ最適化し、同一マシン・同一入力で最適化前後のバイト一致と同期削減・壁時計トレードオフを実測。

- **検証済み環境（ソフトウェア WebGPU）**: GitHub Actions `ubuntu-latest` / Chromium `HeadlessChrome/159.0.0.0` (`/usr/bin/google-chrome`, `SwiftShader`, `software_webgpu`, CI Run #138 [`51916573362`](https://github.com/f4ah6o/fool-lang/actions/runs/51916573362))。全 11 必須モードが `PASS`（exit `0`）。
- **物理 GPU の誠実な分離**: GitHub Actions ランナーには物理 GPU が存在しないため、`physical_gpu` は `UNAVAILABLE`（`--require-hardware` 時は exit `77`）として維持する。

## 2. 実行主体とモード一覧

| モード | `execution_host` | 結果（Run #138） | 要旨 |
|---|---|---|---|
| `browser_g0_self_exec` | `node_host10` | `PASS` | 既存維持。別プロセス Node `host10.mjs` でブラウザ生成 `G0` が未見子プログラムを実行 |
| `browser_g0_fixed_point` | `node_host10` | `PASS` | 既存維持。別プロセス Node `host10.mjs` で `G1 == G2 == G3 == C2 == C3`（85,233 B） |
| `browser_g0_inpage_exec` | `browser_inpage_webassembly` | `PASS` | 隔離ページ内 `WebAssembly.instantiate` による ABI v2 7 検査＋差分 14/14 ケース（0 mismatch vs fresh CPU `Stage2`） |
| `browser_g0_inpage_fixed_point` | `browser_inpage_webassembly` | `PASS` | 隔離ページ内 `WebAssembly.instantiate` による `G0 → G1 → G2 → G3` が fresh CPU `C2 / C3` と生バイト一致（85,233 B） |
| `browser_gpu_optimization` | `software_webgpu` | `PASS` | `batched_pir_front_command_encoding`（WGSL 無改変）で `ladder_16fn` / `ladder_67fn` の SHA-256 バイト一致と `readbacks` / `queue_submits` 大幅削減を検証 |
| `physical_gpu` | — | `UNAVAILABLE` | 物理 GPU 不在（`--require-hardware` 時は exit `77`） |

## 3. ページ内 `WebAssembly.instantiate` ABI v2 検証（`qa/draft17_browser/inpage_g0_runner.mjs`）

[`qa/draft17_browser/inpage_g0_runner.mjs`](../qa/draft17_browser/inpage_g0_runner.mjs) は、隔離ページ内で `WebAssembly.validate`・`WebAssembly.instantiate` によりブラウザ生成 `G0`（56,423 B, SHA-256 `a571188fa28a12b2f8e22bf9494f752acba4bd08c11fdeacc9e4c2285835a05e`）をロードし、ABI v2 の全 7 項目を検査した（Run #138 実測: 7/7 PASS, `compile_count=11`, `initial_memory_bytes=65,536`, `high_water_memory_bytes=20,447,232`, `memory_grow_count=1`）。

| 検査項目 | 検証内容 | 実測結果 |
|---|---|---|
| `over_limit_sentinel` | `MAX_SOURCE_BYTES = 4,194,304` 境界と `+1` の番兵 `0xffffffff` | `ws_at_max=100,663,392`, `scr_at_max=1,619,002,016`, `ws_over_max=4,294,967,295`, `scr_over_max=4,294,967,295`（PASS） |
| `empty_input` | 空入力の拒否契約 | `compile_status=2`, `result_error=1` (`syntax`), `compiler_grew_memory=false`（PASS） |
| `capacity_lt_32` | ヘッダ長未満（`capacity=16`）の容量不足 | `compile_status=1`, `compiler_grew_memory=false`（PASS） |
| `capacity_ge_32_short` | ヘッダあり容量不足（`capacity=32`）での必要出力長通知 | `compile_status=1`, `reported_required_bytes=141`, `result_error=0xffffffff`, `result_position=0`（PASS） |
| `exact_capacity_retry` | `HEADER_BYTES + reported_required_bytes`（`32 + 141 = 173`）境界と `172` 拒否 | `capacity=172` で `status=1`、`capacity=173` で `status=0`・`141` B・`WebAssembly.validate=true`（PASS） |
| `memory_grow_view_refresh` | `49,661` B コメント付入力で `memory.grow` を強制発生させ、TypedArray ビュー再取得後に結果一致を確認 | `65,536 B → 20,447,232 B`（`memory_grows_triggered=1`）、出力 SHA-256 が非パディング版と一致、`compiler_grew_memory=false`（PASS） |
| `repeated_compile_reuse` | 同一インスタンスで 5 回連続コンパイル再利用 | 全 5 回 SHA-256 一致、`compiler_grew_memory=false`（PASS） |

## 4. ページ内差分テストスイート（vs Fresh CPU `Stage2`）

[`qa/draft17_browser_verify.py`](../qa/draft17_browser_verify.py) の `build_inpage_differential_cases(seed=20261226)` が固定シードと実行時ランダム識別子・定数から 14 ケースを構築し、ページ内 `G0` の出力・実行値・診断を fresh CPU `Stage2` と全件比較した（Run #138 実測: **14/14 PASS**, **0 mismatch**, `high_water_memory_bytes=131,072`, `minimal_failing_input=null`）。

- **正例 7 ケース**: `diff_const_arith`（定数・演算）、`diff_branch`（条件分岐）、`diff_loop`（有界 `for` 0/6 回）、`diff_array`（`[u32]`＋`len`）、`diff_calls`（関数呼出）、`diff_int_boundaries`（`0, 1, 2147483647, 2147483648, 4294967295` および `+`/`*` 32-bit 折り返し）、`diff_shifts`（`<<`/`>>` のシフト量 `0, 1, 31, 32, 33`）。
- **診断負例 7 ケース**: `1` (`syntax`), `2` (`type`), `3` (`name`), `4` (`integer_range`), `5` (`duplicate`), `6` (`control_flow`), `7` (`read_only_assignment`) の全 7 種で `compile_status=2`・`result_error`・`result_position` が fresh CPU `Stage2` と完全一致。
- **負例回帰**: [`bootstrap/tests/test_draft17_browser.py`](../bootstrap/tests/test_draft17_browser.py) の `TestDraft19InPageAndOptimization` で、オラクル不一致注入時に `status="FAIL"` かつ `minimal_failing_input`（ケース ID・不一致内容・ソース）が出力されることを単体検証済み。

## 5. ページ内自己コンパイル固定点（`G0 → G1 → G2 → G3`）

隔離ページ内で、Node `host10.mjs` を介さず `WebAssembly.instantiate` のみで `bootstrap.compiler_source()`（203 関数, `324,257` B, SHA-256 `c7486bfebcebc5dc0991d5ee094f7df97250da728ee416e177997b6cf9dbe446`）を 3 世代連続コンパイルした。全 3 世代が完走し（`last_completed_generation: "G3"`, `halted_at: null`）、fresh CPU `Stage2 / Stage3`（`C2 / C3`）と生バイト一致した。

| 世代 | 出力サイズ (B) | SHA-256 | コンパイル時間 (ms) | High-Water Memory (B) | `memory_grow_count` | `compiler_grew_memory` |
|---|---:|---|---:|---:|---:|---|
| `G0`（ブラウザ WebGPU 生成） | 56,423 | `a571188fa28a12b2f8e22bf9494f752acba4bd08c11fdeacc9e4c2285835a05e` | 98,520.3 | — | — | — |
| `G1 = G0(S)`（ページ内 Wasm） | **85,233** | **`50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72`** | 11,875.9 | 133,300,224 | 1 | `false` |
| `G2 = G1(S)`（ページ内 Wasm） | **85,233** | **`50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72`** | 11,906.6 | 133,300,224 | 1 | `false` |
| `G3 = G2(S)`（ページ内 Wasm） | **85,233** | **`50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72`** | 11,880.9 | 133,300,224 | 1 | `false` |
| `C2 = C3`（fresh CPU Stage2/3） | **85,233** | **`50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72`** | 27,640.3 | — | — | — |

## 6. GPU ボトルネック特定と意味保存最適化（`batched_pir_front_command_encoding`）

### 6.1 ボトルネック特定

Draft 18 時点（`batchFrontSteps=1`）の `203` 関数コンパイルでは、Phase 2 `pir_front` の収束ループが **1 ステップごとに `queue.submit` + `mapAsync` による `res`/`fstate` 全読み戻し** を行っており、`6,214` dispatches に対して `5,303` readbacks・`174.38 MB` の readback 転送が発生していた（Phase 2 が全体の >99%）。

### 6.2 実装した最適化（WGSL 無改変）

[`qa/draft17_browser/compiler_gpu.mjs`](../qa/draft17_browser/compiler_gpu.mjs) において、`pir_front` が完了済み・エラー済み関数および不整合な `pending` 状態を GPU 側で安全に no-op 処理する性質を利用し、複数の `(kind=2, kind=1)` ステップを **1 つの `GPUCommandEncoder` に一括エンコードして 1 回の `queue.submit` と 1 回の状態 `readback` に統合**する `batchFrontSteps: 'auto'`（`T <= 128 ? 4 : T <= 2048 ? 8 : 32`）を実装した（`wgsl_modified: false`）。

### 6.3 同一マシン・同一条件での前後実測（Run #138, `SwiftShader`, warm パイプライン）

| 対象 | 条件 (`batchFrontSteps`) | Wasm SHA-256 一致 | Dispatches | Readbacks | Readback (B) | Queue Submits | Phase 2 (ms) | Total (ms) | Total 速度比 |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|
| `ladder_16fn` (5,846 B) | Before (`1`) | 基準 (`bc28e6df0af0`, 2,345 B) | 453 | 282 | 781,496 | 631 | 4,055.0 | 4,068.8 | 1.000× |
| `ladder_16fn` (5,846 B) | After (`8`) | **`true`**（完全一致） | 494 | **41** (**6.88×** 削減) | **164,536** (**4.75×** 削減) | **47** (**13.43×** 削減) | 4,361.4 | 4,376.9 | 0.930× |
| `ladder_67fn` (33,796 B) | Before (`1`) | 基準 (`86f750295cdf`, 12,660 B) | 739 | 398 | 4,674,076 | 1,016 | 8,004.8 | 8,069.2 | 1.000× |
| `ladder_67fn` (33,796 B) | After (`32`) | **`true`**（完全一致） | 703 | **26** (**15.31×** 削減) | **686,236** (**6.81×** 削減) | **32** (**31.75×** 削減) | **7,141.2** | **7,207.0** | **1.120×** |

- **203 関数ラダー（参考: Draft 18 Run #133 `batch=1` vs Draft 19 Run #138 `batch=32`）**: 出力 `G0` は `56,423` B / SHA-256 `a571188f...` で完全一致。`readbacks` は `5,303 → 144`（**36.8× 削減**）、`readback_bytes` は `174,381,340 B → 6,817,020 B`（**25.6× 削減**）、`queue_submits` は `150` 回へ圧縮された。
- **SwiftShader 上のトレードオフ（誠実な注記）**: `SwiftShader` は CPU ソフトウェア実行であり 1 dispatch あたりの計算コストが高いため、バッチ境界のオーバーシュート dispatch（例: `ladder_16fn` の `+41` dispatch、`ladder_203fn` の `6,214 → 8,268` dispatch）が同期削減効果を上回る場合がある（`ladder_67fn` では `1.120×` 高速化、`ladder_16fn` では `0.930×`）。同期回数と readback 量を 1 桁以上削減した本最適化は、同期レイテンシが支配的な物理 GPU 実機（Metal / Vulkan / D3D12）でより大きな壁時計改善が期待されるが、物理 GPU 実測は未実施のため現時点では上記 `SwiftShader` 実測値のみを主張する。

## 7. 再現コマンド

```sh
# ソフトウェア WebGPU（Playwright Chromium SwiftShader）での Draft 19 全 11 モード検証
python3 qa/draft17_browser_verify.py \
  --require-mode static_audit \
  --require-mode browser_tokenize \
  --require-mode browser_full_compile \
  --require-mode browser_g0_self_exec \
  --require-mode browser_g0_fixed_point \
  --require-mode browser_g0_inpage_exec \
  --require-mode browser_g0_inpage_fixed_point \
  --require-mode browser_gpu_optimization \
  --require-mode software_webgpu \
  --require-mode saved_replay \
  --require-mode server_reference \
  --json /tmp/draft19-browser-integration.json

# 単体・負例テスト（CPU のみで実行可能）
python3 -m unittest -v bootstrap/tests/test_draft17_browser.py
```

関連文書: [docs/DRAFT18-BROWSER.md](DRAFT18-BROWSER.md)、[docs/STATUS.md](STATUS.md)、[spec/CONTRACT.md](../spec/CONTRACT.md)、[spec/TRACE.md](../spec/TRACE.md)、[.github/workflows/ci.yml](../.github/workflows/ci.yml)。
