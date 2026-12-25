# Draft 16: Reproducible Performance Benchmark & Cache Analysis

本書は、M6/M7 として実装した `qa/draft16_benchmark.py` および `GpuContext`（デバイス・シェーダ・パイプラインキャッシュ）による 6 スケール（8〜203 関数）の実測結果を記録する。

---

## 1. 計測環境と条件

- **実行モード**: `webgpu_software`（**物理ハードウェア GPU ではない**）
- **アダプタ**: `llvmpipe (LLVM 15.0.6, 256 bits)` / `Mesa 22.3.6` / `Vulkan` / `adapter_type='CPU'`
- **WebGPU バインディング**: `wgpu-py 0.33.0`, `numpy 2.1.3`
- **時間計測ソース**: `cpu_wall_clock_with_sync`（`timestamp-query` 非対応のため GPU ハードウェアタイムスタンプは `null`）
- **ベンチマーク設定**: `--targets 8_v1 16_lexer 67_parser 72_wasm 116_module 203_compiler --iters 1 --warmup 1`（`MESA_SHADER_CACHE_DIR=/tmp/mesa-cache`）

---

## 2. Cold vs Warm 比較（`8_v1`, 8 関数, 2,468 B → 681 B Wasm）

`GpuContext` によるデバイス・WGSL シェーダモジュール・ComputePipeline キャッシュ（SHA-256 キー）の直接効果を測定した。

| 指標 | Cold（初回・新規 `GpuContext`） | Warm（`GpuContext` 再利用） | 改善倍率 |
|---|---:|---:|---:|
| Adapter 初期化 | 345.350 ms | 0.000 ms（再利用） | — |
| Device 初期化 | 163.661 ms | 0.000 ms（再利用） | — |
| Frontend (`program_ir.py`) | 15,257.359 ms | 264.378 ms | **57.7×** |
| Encoder (`program_wasm.py`) | 48.963 ms | 4.501 ms | **10.9×** |
| **Total コンパイル時間** | **15,306.322 ms** | **268.879 ms** | **56.9×** |
| `shader_compilations` | 55 | **0** | −100% |
| `pipeline_creations` | 55 | **0** | −100% |
| 出力 Wasm SHA-256 | `d7526463...6a` | `d7526463...6a` | **バイト一致** |

キャッシュ再利用による出力の非決定性や状態汚染は一切なく、`qa/draft16_independent.py --group benchmark` でも cold/warm の完全バイト一致を確認済みである。

---

## 3. スケーリング計測（Warm, 8 関数 → 203 関数）

| Target | 関数数 | Wasm 出力 | Total (ms) | Frontend (ms) | Encoder (ms) | Dispatches | Allocated | Readback | New Pipelines |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `8_v1` | 8 | 681 B | 268.9 ms | 264.4 ms (98.3%) | 4.5 ms (1.7%) | 207 | 17.58 MB | 0.44 MB | 0 |
| `16_lexer` | 16 | 2,345 B | 964.5 ms | 955.9 ms (99.1%) | 8.6 ms (0.9%) | 470 | 18.21 MB | 1.32 MB | 2 |
| `67_parser` | 67 | 12,660 B | 1,949.0 ms | 1,924.2 ms (98.7%) | 24.8 ms (1.3%) | 759 | 23.20 MB | 6.46 MB | 6 |
| `72_wasm` | 72 | 13,518 B | 1,948.2 ms | 1,913.8 ms (98.2%) | 34.4 ms (1.8%) | 761 | 23.53 MB | 6.91 MB | 0 |
| `116_module` | 116 | 31,839 B | 15,834.0 ms | 15,764.8 ms (99.6%) | 69.2 ms (0.4%) | 5,744 | 42.42 MB | 130.09 MB | 4 |
| `203_compiler` | 203 | 56,423 B | **24,253.6 ms** | **24,139.2 ms (99.5%)** | **114.4 ms (0.5%)** | **6,237** | **59.95 MB** | **227.59 MB** | 2 |

---

## 4. ボトルネック分析（Draft 17 最適化の根拠）

1. **フロントエンド支配（99.5%）**: 203 関数全体（24.25 s）のうち、Wasm バイナリエンコーダ（`program_wasm.py`）はわずか **114.4 ms（0.47%）** に過ぎず、ボトルネックは完全に `program_ir.py` 側にある。
2. **反復同期・Readback 爆発**: `72_wasm`（761 dispatches, 6.91 MB readback）から `116_module`（5,744 dispatches, 130.09 MB readback）へ移行する時点で dispatch 数が **7.5×**、readback 量が **18.8×** に跳ね上がっている。これは `module.fool` に含まれる長い関数本体が反復状態機械のステップ数を増やし、毎ステップの GPU→CPU 読戻しと同期を誘発しているためである。
3. **次の打ち手**: `docs/DRAFT17-OPTIMIZATION-PLAN.md` に、dispatch バッチ化と readback 最小化による具体的な Draft 17 最適化計画を整理した。
