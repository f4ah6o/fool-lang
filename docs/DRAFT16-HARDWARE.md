# Draft 16: Hardware GPU Readiness & Software Adapter Separation

本書は、M5（物理ハードウェア GPU 検証経路の整備とソフトウェアアダプタの厳格分離）の設計・契約・実測状況を記録する。

---

## 1. 実行モードの厳格分離

Draft 16 では、すべてのコンパイル・QA 実行結果に明示的な `executionMode` を付与する。

| `executionMode` | 意味 | 物理 GPU 検証としての扱い |
|---|---|---|
| `cpu` | CPU コンパイラ（MoonBit `C0` または Node.js 上の Stage2/3） | 非 GPU |
| `saved_replay` | 保存済み Wasm（`draft15-gpu-compiler.wasm.json`）の Node.js 再生 | 非ライブ GPU（ライブコンパイルではない） |
| `webgpu_software` | ソフトウェアラスタライザ／CPU バックエンド上の WebGPU（`llvmpipe`, `SwiftShader`, `lavapipe`, `WARP`） | **ソフトウェア WebGPU（物理 GPU ではない）** |
| `webgpu_hardware` | 物理 GPU 上の WebGPU（`discrete-gpu` または `integrated-gpu`、かつソフトウェアトークン非該当） | **物理ハードウェア GPU** |
| `unknown` | アダプタ情報欠落または判別不能 | 物理 GPU として受理しない |

---

## 2. `--require-hardware` 契約

`GpuContext(require_hardware=True)` および `qa/draft16_independent.py --require-hardware` は以下を強制する。

1. `classify_execution_mode(adapter_info)` が `webgpu_hardware` 以外を返した場合、即座に `GPUHardwareRequiredError` を送出する（暗黙の CPU フォールバックやソフトウェア継続は禁止）。
2. `qa/draft16_independent.py` は `GPUHardwareRequiredError` または `GPUUnavailableError` を捕捉した場合、そのグループを `UNAVAILABLE` として記録し、プロセス終了コード **`77`** を返す（絶対に `0` / `PASS` にしない）。
3. GitHub Actions の `gpu-optional` ジョブ（`[self-hosted, gpu]`）では、`--require-hardware` を指定して Draft 16 GPU 6 群を実行するよう `.github/workflows/ci.yml` を更新済みである。

---

## 3. 本環境での実測結果（2026-12-24）

| 項目 | 実測値 |
|---|---|
| 検出アダプタ | `llvmpipe (LLVM 15.0.6, 256 bits)` (`Mesa 22.3.6`) |
| `adapter_type` / `backend_type` | `CPU` / `Vulkan` |
| `wgpu-py` バージョン | `0.33.0` |
| `max-storage-buffer-binding-size` | `134,217,728` B (128 MiB) |
| `max-buffer-size` | `2,147,483,647` B (~2 GiB) |
| `timestamp-query` 対応 | `false`（`timingSource = "cpu_wall_clock_with_sync"`） |
| 自動分類結果 | **`webgpu_software`** |
| `GpuContext(require_hardware=True)` | **`GPUHardwareRequiredError` を送出して拒否（期待通り）** |
| `GPULimitError` 境界検査 | 上限超過要求（`max-storage-buffer-binding-size` 超過）で `GPULimitError` を送出（`test_gpu_context.py` PASS） |
| `GPUDeviceLostError` 検査 | `destroy()` / `mark_lost()` 後のコンパイル試行で `GPUDeviceLostError` を送出（`test_gpu_context.py` PASS） |

---

## 4. 物理ハードウェア GPU 実測ステータス

本開発環境には物理ハードウェア GPU が搭載されていないため、`executionMode="webgpu_hardware"` の実測は **未実行（`UNAVAILABLE`）** である。`llvmpipe` 上でのライブ WebGPU 6 群 PASS はあくまで `webgpu_software` としての検証であり、物理ハードウェア GPU での実機検証は `self-hosted, gpu` ランナーまたは物理 GPU 実機で以下のコマンドを実行して完了させる。

```bash
python qa/draft16_independent.py \
  --require-hardware \
  --group capacity --group memory --group gpu \
  --group bootstrap --group fixedpoint --group benchmark \
  --json logs/draft16-hardware-qa.json
```
