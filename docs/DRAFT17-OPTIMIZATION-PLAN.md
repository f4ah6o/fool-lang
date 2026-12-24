# Draft 17 Optimization Plan (Data-Driven from Draft 16 Profiling)

本計画書は、Draft 16 のベンチマーク実測（`docs/DRAFT16-BENCHMARK.md`）で特定された具体的なボトルネックに基づき、Draft 17 で実装すべき最適化施策を優先度順に定義する。

---

## 1. 実測ベースライン（`203_compiler`, `llvmpipe` Warm）

- **Total**: 24,253.6 ms
  - **Frontend (`program_ir.py`)**: **24,139.2 ms（99.5%）**
  - **Encoder (`program_wasm.py`)**: **114.4 ms（0.5%）**
- **Dispatches**: **6,237 回**
- **Allocated**: **59.95 MB**
- **GPU→CPU Readback**: **227.59 MB**

`72_wasm`（761 dispatches, 6.91 MB readback）から `116_module`（5,744 dispatches, 130.09 MB readback）で急増しており、最長関数の反復ループ長に比例した毎ステップ同期・全体読戻しが支配的である。

---

## 2. 最適化施策（優先度順）

### P0-OPT-1: 反復ステップのバッチ投入（Command Encoder 複数パス結合）
- **現状**: `program_ir.py` の状態機械ループが 1 ステップごとにコマンドを submit し、全関数の状態バッファを CPU へ readback して完了判定を行っている（6,237 dispatches / 227.59 MB readback）。
- **施策**: 1 回の `submit` 内に $K$ ステップ（例: $K = 8$ または $16$）の compute pass を連続エンコードし、$K$ ステップに 1 回だけ **1 ワード（4 バイト）の atomic `active_count` バッファ** を読戻して終了判定を行う。
- **期待効果**: Readback 量を **227.59 MB → < 5 MB（95% 以上削減）**、CPU-GPU 同期回数を **1/8〜1/16** に削減。

### P0-OPT-2: 関数完了ビットマスクによる早期離脱とアクティブリスト圧縮
- **現状**: 203 関数のうち大半の短い関数が序盤で `DONE` になった後も、最長関数（`module.fool` の大関数）が終わるまで全 203 関数分のワークグループと状態領域を毎回処理・読戻ししている。
- **施策**: `DONE` / `ERROR` に到達した関数はシェーダ冒頭で即 `return` し、完了済み関数をスキップ。可能であれば `dispatchWorkgroupsIndirect` またはアクティブ関数インデックス配列で実稼働スレッド数を縮小する。
- **期待効果**: `116_module`〜`203_compiler` での不要な計算・メモリ帯域消費を大幅削減。

### P0-OPT-3: 関数間共通バッファのプール再利用（`GpuContext` Buffer Pool）
- **現状**: 1 回のコンパイルで 169〜数百個の storage buffer を毎回確保・破棄している（`203_compiler` で 59.95 MB 確保）。
- **施策**: `GpuContext` 内にサイズバケット別の再利用可能ストレージバッファプールを追加（安全のため毎コンパイル開始時にゼロ初期化または上書き保証をテストで検証）。

### P1-OPT-4: Storage Buffer パッキング（Browser `maxStorageBuffersPerShaderStage = 8` 対応）
- **現状**: `program_ir.py` が最大 22 バインディングを使用しており、既定 8 バインディング制限のブラウザ WebGPU 環境で制約となり得る。
- **施策**: 複数の読み取り専用／状態配列を単一のパック済み `array<u32>` storage buffer + uniform オフセットテーブルへ統合し、バインディング数を 8 以下へ削減する。

---

## 3. 退行防止基準（Draft 17 受け入れ条件）

1. 未加工 `compiler_source()`（203 関数, 324,257 B）から生成した `G0` が `G1 == G2 == G3 == C2 == C3`（85,233 B, SHA-256 `50af6458...`）を完全維持すること。
2. `qa/differential.py --tier standard`（1,000 件）が 0 mismatch であること。
3. `qa/draft16_independent.py` 全群（CPU/replay 8 群 + ライブ WebGPU 6 群 + Lean 1 群）が PASS すること。
4. `qa/draft16_benchmark.py` の同一条件比較で、dispatch 数・readback バイト数・total 時間の実測改善を提示すること。
