# fool-lang ｜ 草案19（ブラウザ内 WebGPU フルコンパイル・ページ内 Wasm 固定点・GPU 同期最適化）

## 1. 概要

**fool-lang** は、前版の言語規則から次版の解析・コード生成・WebAssembly 実行・WebGPU コンピュートシェーダコンパイル（ネイティブおよびブラウザ内 `navigator.gpu`）・Lean 4 形式検証・自己コンパイル固定点までを縦断検証する言語処理系である。

Draft 15/16 で未改変の `bootstrap.compiler_source()`（203 関数, 324,257 B）をネイティブ WebGPU 上で単一 Wasm `G0`（56,423 B）へコンパイルして自己コンパイル固定点 `G1 == G2 == G3 == C2 == C3`（85,233 B）と独立 QA・実行証跡・構造比較・差分テスト・Lean 4 検証を確立した。Draft 18 はこれをブラウザ内 WebGPU（`navigator.gpu`）へ拡張し、SSOT 静的 WGSL バンドル（67 シェーダ、8 バインディング超過 6 本の機械的 3 バインディング・プール化）とオフライン隔離（Service Worker 無効＋全通信遮断・0 リクエスト）のもと、未改変 `1 → 8 → 16 → 67 → 72 → 116 → 203` 全段のブラウザ内コンパイルと `G0`（56,423 B）生成を検証した（[docs/DRAFT18-BROWSER.md](docs/DRAFT18-BROWSER.md)）。さらに **Draft 19** は、Node `host10.mjs`（`node_host10`）とは別に隔離ページ内の `WebAssembly.instantiate`（`browser_inpage_webassembly`）でブラウザ生成 `G0` を直接実行し、ABI v2 境界・`memory.grow`・再利用・14 ケース差分テスト（0 mismatch vs fresh CPU `Stage2`）・ページ内自己コンパイル固定点 `G0 → G1 → G2 → G3 == C2 == C3`（85,233 B）および WGSL 無改変の `pir_front` バッチ同期最適化までを Playwright Chromium（`software_webgpu` / `SwiftShader`）の CI 統合ジョブで検証した（物理 GPU 実測は未搭載のため `physical_gpu=UNAVAILABLE` / exit `77` として明確に分離）。詳細は [docs/DRAFT19-INPAGE-EXEC.md](docs/DRAFT19-INPAGE-EXEC.md)。

## 2. アーキテクチャと実行主体の分離

```mermaid
flowchart LR
  S["compiler_source()<br/>203 fns / 324,257 B"]
  subgraph CPU_Path["CPU Bootstrap Path"]
    C0["Seed C0 (MoonBit)"] --> C1["C1: stage1.wasm<br/>56,423 B"]
    C1 --> C2["C2: stage2.wasm<br/>85,233 B"]
    C2 --> C3["C3: stage3.wasm<br/>85,233 B"]
  end
  subgraph GPU_Path["WebGPU Compile + Node Wasm Exec Path"]
    CTX["GpuContext<br/>fool-gpu-evidence/1"] --> IR["program_ir.py<br/>(WGSL Frontend)"]
    IR --> ENC["program_wasm.py<br/>(WGSL Encoder)"]
    ENC --> G0["G0: 56,423 B<br/>(llvmpipe webgpu_software)"]
    G0 --> G1["G1 (Node Wasm)<br/>85,233 B"]
    G1 --> G2["G2 (Node Wasm)<br/>85,233 B"]
    G2 --> G3["G3 (Node Wasm)<br/>85,233 B"]
  end
  S --> C0
  S --> CTX
  G1 -. "byte-identical fixed point" .- C2
  G2 -. "byte-identical fixed point" .- C3
```

- **GPU が担う処理**: `program_ir.py` / `program_wasm.py` の WGSL コンピュートシェーダによる字句・構文・型・IR 生成と Wasm バイナリ符号化（`G0` 生成）。
- **CPU / Node.js が担う処理**: ホスト制御・バッファ転送、`G0` / `G1` / `G2` / `C1` / `C2` の Wasm 実行、`wasm-validate`、独立 QA、Lean 4 証明検証。
- **誠実な区別**: 本リポジトリの `G0` 実測はソフトウェア Vulkan アダプタ `llvmpipe`（`executionMode="webgpu_software"`）であり、物理ハードウェア GPU（`webgpu_hardware`）や GPU 上での自己実行とは明確に分離して記録する。

## 3. 検証済み基準値（Draft 15 / 16 維持）

| 成果物 | 生成元 | サイズ | SHA-256 |
|---|---|---:|---|
| `S` | `bootstrap.compiler_source()`（203 関数, 6,827 行） | 324,257 B | `c7486bfebcebc5dc0991d5ee094f7df97250da728ee416e177997b6cf9dbe446` |
| `C1` | CPU Seed `C0(S)` (`stage1.wasm`) | 56,423 B | `5b8e231a24e0eb50e243db535b59a898d87a00a983364df4a2660c17aa4d468c` |
| `G0` | GPU `program_compile(S)` (`llvmpipe`, `webgpu_software`) | 56,423 B | `a571188fa28a12b2f8e22bf9494f752acba4bd08c11fdeacc9e4c2285835a05e` |
| `G1 = G2 = G3 = C2 = C3` | 自己コンパイル固定点（Node Wasm / ABI v2） | 85,233 B | `50af645869a30e7889c4150e2ac51bb45999c30e8b34d1d930905ca92122dc72` |

## 4. Draft 16 の主な追加・改善

- **QA 正確性（M1）**: 12 種の独立変異テスト＋検出器無効化対照、`module116` 9 ケース機能実行、`G1 == C2` 必須判定、`qa-negative` 負例テスト（[docs/DRAFT16-CORRECTNESS.md](docs/DRAFT16-CORRECTNESS.md)）。
- **GPU デバイス所有権と証跡（M2 / M5）**: `gpu/compiler/context.py`（`GpuContext`, `GpuCapabilities`, `GpuExecutionEvidence` `fool-gpu-evidence/1`, `ExecutionMode`, `require_hardware=True`, `GPULimitError`, `GPUDeviceLostError`）（[docs/DRAFT16-HARDWARE.md](docs/DRAFT16-HARDWARE.md)）。
- **構造同値解析（M3）**: `qa/wasm_equivalence.py` により `G0` vs `C1` の全 203 関数を解析。Type/Function/Memory/Export は 100% バイト一致、Code セクションは **92 `IDENTICAL` / 0 `LOCAL_RENAMING_EQUIVALENT` / 111 `STRUCTURALLY_DIFFERENT` / 0 `UNSUPPORTED` / 0 `INVALID`**。111 件の差異原因（`for` ヘッダ初期化順序および `arr[idx]` 境界検査の `local.get base` 配置）を特定（[docs/DRAFT16-EQUIVALENCE.md](docs/DRAFT16-EQUIVALENCE.md)）。
- **構造化差分テスト（M4）**: `qa/differential.py` + 構文ベース Shrinker。`smoke`（100 件, 8.812 s）および `standard`（1,000 件, 88.991 s）で 0 mismatch。
- **性能計測と安全なキャッシュ（M6 / M7）**: `qa/draft16_benchmark.py` で 8〜203 関数の 6 スケール計測。`GpuContext` パイプラインキャッシュにより `8_v1` で cold 15,306 ms → warm 269 ms（**56.9×**、出力バイト一致）。`203_compiler`（warm 24.25 s）の **99.5%** が `program_ir.py`（6,237 dispatches / 227.59 MB readback）であることを特定（[docs/DRAFT16-BENCHMARK.md](docs/DRAFT16-BENCHMARK.md)、[docs/DRAFT17-OPTIMIZATION-PLAN.md](docs/DRAFT17-OPTIMIZATION-PLAN.md)）。
- **Browser 準備（M8）**: `qa/browser_smoke.mjs` で全 3 WGSL ファイルが Dawn 8KB private memory 制限内であることを確認（[docs/DRAFT16-BROWSER.md](docs/DRAFT16-BROWSER.md)）。
- **Lean 4 形式検証（M9）**: `proofs/LocalRenaming.lean` を追加（`sorry` / `admit` / 根拠のない `axiom` ゼロ）。
- **ロードマップ（M0.2）**: Draft 15〜22 の 8 項目別計画を [docs/ROADMAP.md](docs/ROADMAP.md) に整備。

## 5. リポジトリ構成

| パス | 役割 |
|---|---|
| `frontend/` | CPU 字句・構文・型解析、Formatter、Linter（明示上限 1,024） |
| `tooling/` | CLI および stdio LSP（原子的 `didChange`・UTF-16 位置変換） |
| `targets/` | 契約 1.0 IR 検証および Wasm / WGSL / Lean 出力 |
| `seed/`, `bootstrap/`, `language/` | MoonBit Seed `C0`、203 関数セルフホストコンパイラ（`v1`/`lexer`/`parser`/`wasm`/`module`/`driver`）、ABI v2 `host10.mjs`、Node 単独配布物ビルダー `dist.py` |
| `gpu/compiler/` | WebGPU プログラムコンパイラ（`context.py`, `engine.py`, `program_ir.py`, `program_wasm.py`, `wgsl.py`）および `tests/` |
| `qa/` | 独立 QA（`draft12`〜`draft16_independent.py`）、`wasm_equivalence.py`、`differential.py`、`draft16_benchmark.py`、`browser_smoke.mjs`、リンク・凍結検査 |
| `proofs/` | Lean 4 証明（`Mul32.lean`, `RedAt.lean`, `GeneratedExamples.lean`, `CapacityBounds.lean`, `ReturnPaths.lean`, `LocalRenaming.lean`, `IrSemantics.lean`, `FlatIRRoundTrip.lean`） |
| `spec/`, `docs/` | 言語仕様（[spec/fool-spec.md](spec/fool-spec.md)）、契約（[spec/CONTRACT.md](spec/CONTRACT.md)）、設計判断（[spec/ADR.md](spec/ADR.md)）、対応表（[spec/TRACE.md](spec/TRACE.md)）、状態記録（[docs/STATUS.md](docs/STATUS.md)）、ロードマップ（[docs/ROADMAP.md](docs/ROADMAP.md)） |
| `original/`, `logs/` | 草案 06 の凍結原本および過去の実験記録（上書き禁止） |

## 6. クイックスタート（CPU / 保存再生 QA）

```sh
# 凍結・リンク・原本チェック
python qa/check_links.py
python qa/run_conformance.py --freeze-check-only
python -c "from check import original; original()"

# Stage1/2/3 固定点ビルド
python -m bootstrap.stage --out /tmp/fool-d16-baseline --json

# Draft 16 独立 QA（CPU + 保存 G0 再生 8 群）および単体テスト
FOOL_D16_BASELINE=/tmp/fool-d16-baseline python qa/draft16_independent.py \
  --group model --group qa-negative --group mutation --group struct \
  --group replay --group equivalence --group differential --group browser
FOOL_D16_BASELINE=/tmp/fool-d16-baseline python bootstrap/tests/test_draft16_qa.py -v
```

## 7. ライブ WebGPU 検証およびベンチマーク

```sh
# ソフトウェアまたは物理 WebGPU での Draft 16 ライブ GPU 6 群
FOOL_D16_BASELINE=/tmp/fool-d16-baseline python qa/draft16_independent.py \
  --group capacity --group memory --group gpu \
  --group bootstrap --group fixedpoint --group benchmark

# 物理ハードウェア GPU のみを要求（llvmpipe 等のソフトウェアアダプタは exit 77 UNAVAILABLE で拒否）
FOOL_D16_BASELINE=/tmp/fool-d16-baseline python qa/draft16_independent.py \
  --require-hardware --group gpu

# 6 スケール性能ベンチマーク（cold / warm）
python qa/draft16_benchmark.py --targets 8_v1 16_lexer 67_parser 72_wasm 116_module 203_compiler --iters 1 --warmup 1
```

## 8. 形式検証（Lean 4.24）

```sh
lean proofs/Mul32.lean
lean proofs/RedAt.lean
lean proofs/GeneratedExamples.lean
lean proofs/CapacityBounds.lean
lean proofs/ReturnPaths.lean
lean proofs/LocalRenaming.lean
```

## 9. 配布物（Node 単独・開発ツリー不要）

```sh
python -m bootstrap.dist --out /tmp/fool-dist
python bootstrap/tests/test_distribution.py -v
```

生成される `compiler.wasm`・`compiler.fool`・`launcher.mjs` により、Python や MoonBit なしで Node.js 単体から自己再構築と生バイト一致を確認できる（詳細は [bootstrap/README.md](bootstrap/README.md)）。

## 10. 終了コード契約と CI

全統合入口 `python check.py` および `qa/draft16_independent.py` は以下の終了コード契約に従う。

- **`0`**: 選択された全群が `PASS`
- **`1`**: 1 つ以上の `FAIL`
- **`77`**: `FAIL` なしだが、依存ツールまたはハードウェア GPU 不在により `UNAVAILABLE` あり（決して `PASS` に読み替えない）

GitHub Actions（`.github/workflows/ci.yml`）は `CPU required (no GPU)`（必須・Lean 4.24・Node・WABT・MoonBit・Draft 12〜16 CPU/replay QA）と `Optional real GPU hardware`（`self-hosted, gpu`、`--require-hardware`）に分離されている。

## 11. 既知の制約・未達事項

- 物理ハードウェア GPU（`webgpu_hardware` / `physical_gpu`）上での実測は本 CI 環境に物理 GPU が未搭載のため未実行（`UNAVAILABLE`, `--require-hardware` 時は exit `77`）。
- 203 関数 `G0` コンパイルはネイティブ `llvmpipe` 上で 24.25 s、ブラウザ `SwiftShader` 上で 86.72 s（6,214 dispatches / 174.38 MB readback）を要する。
- GPU 上でのコンパイラ自己実行（GPU-native self-execution）は未達（Draft 22 の研究対象）。

## 12. 関連文書

- [docs/DRAFT19-INPAGE-EXEC.md](docs/DRAFT19-INPAGE-EXEC.md) — Draft 19 ページ内 `WebAssembly.instantiate` 実行・差分試験・ページ内固定点・GPU 同期最適化記録
- [docs/DRAFT18-BROWSER.md](docs/DRAFT18-BROWSER.md) — Draft 18 ブラウザ内 WebGPU フルコンパイル・オフライン隔離・203 関数固定点記録
- [docs/DRAFT17-BROWSER.md](docs/DRAFT17-BROWSER.md) — Draft 17 ブラウザ WebGPU 基盤
- [docs/DRAFT17-NATIVE-GPU.md](docs/DRAFT17-NATIVE-GPU.md) — Draft 17 ネイティブ GPU 検証契約
- [docs/STATUS.md](docs/STATUS.md) — Draft 10〜18 の統合実測記録
- [docs/ROADMAP.md](docs/ROADMAP.md) — Draft 15〜22 の全体ロードマップ
- [docs/DRAFT16-CORRECTNESS.md](docs/DRAFT16-CORRECTNESS.md) — Draft 16 正確性・変異・差分テスト・Lean
- [docs/DRAFT16-EQUIVALENCE.md](docs/DRAFT16-EQUIVALENCE.md) — `G0` vs `C1` 203 関数構造比較
- [docs/DRAFT16-HARDWARE.md](docs/DRAFT16-HARDWARE.md) — 物理 GPU 検証契約とソフトウェア分離
- [docs/DRAFT16-BENCHMARK.md](docs/DRAFT16-BENCHMARK.md) — 6 スケール性能計測とキャッシュ効果
- [docs/DRAFT16-BROWSER.md](docs/DRAFT16-BROWSER.md) — Browser WebGPU / Dawn 8KB 監査
- [docs/DRAFT17-OPTIMIZATION-PLAN.md](docs/DRAFT17-OPTIMIZATION-PLAN.md) — Draft 17 最適化計画
- [docs/DRAFT15-GPU-BOOTSTRAP.md](docs/DRAFT15-GPU-BOOTSTRAP.md) — Draft 15 203 関数 GPU ブートストラップ記録
- [docs/DRAFT11-ABI.md](docs/DRAFT11-ABI.md) — ABI v2 仕様
- [proofs/README.md](proofs/README.md) — Lean 4 証明の範囲と前提
