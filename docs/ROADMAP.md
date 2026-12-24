# fool-lang Roadmap (Draft 15 – Draft 22)

本ロードマップは、Draft 15 で到達した **203 関数 GPU コンパイルおよび自己コンパイル固定点（`G1 == G2 == G3 == C2 == C3`）** を起点として、正確性・物理 GPU 検証・性能最適化・ブラウザ自己ホスト・GPU ネイティブ実行へ至る段階的計画を定義する。各 Draft は 8 項目（目的・完了条件・非目標・主要リスク・検証方法・実行環境・成果物・次の判断点）で管理する。

---

## Draft 15（完了 / PR #10 マージ済み）

- **目的**: 関数別可変容量 storage buffer と線形メモリプリミティブ 5 種を実装し、未加工 `bootstrap.compiler_source()`（203 関数, 324,257 B）を WebGPU で単一 Wasm `G0` へコンパイルし、自己コンパイル固定点 `G1 == G2 == G3 == C2 == C3` を達成する。
- **完了条件**: `G0`（56,423 B, SHA-256 `a571188f...`）生成、Node.js Wasm ランタイム上で `G0 -> G1 -> G2 -> G3 == C2 == C3`（85,233 B, SHA-256 `50af6458...`）、`proofs/CapacityBounds.lean` 検証、`qa/draft15_independent.py` 全 9 群 PASS。
- **非目標**: 物理ハードウェア GPU での実測、コンパイル高速化、ブラウザ上での WebGPU 実行、GPU 上でのコンパイラ自己実行。
- **主要リスク**: QA の変異検出・`module.fool` 実実行・`G1 == C2` 判定の抜け漏れ、ソフトウェアアダプタと物理 GPU の混同。
- **検証方法**: `qa/draft15_independent.py`、`wasm-validate`、CPU Stage2/3 比較、Lean 4.24。
- **実行環境**: CPU CI（Ubuntu）+ ローカルソフトウェア Vulkan（`llvmpipe`、`webgpu_software`）。
- **成果物**: `gpu/compiler/program_ir.py` / `program_wasm.py`、`proofs/CapacityBounds.lean`、`qa/draft15_independent.py`、`docs/DRAFT15-*.md`。
- **次の判断点**: QA 欠陥（P1-01〜P1-05）の是正と再現可能な証跡・性能基盤の確立（→ Draft 16）。

---

## Draft 16（本 PR: 正確性・GPU 実行証跡・差分 QA・性能計測基盤）

- **目的**: Draft 15 の QA 欠陥（P1-01〜P1-05）を完全に修正し、`GpuContext` と `fool-gpu-evidence/1` によるデバイス所有権と実行モード分離、203 関数 `G0` vs `C1` の Wasm 1.0 構造比較、1,000 件規模の差分テスト、再現可能なステージ別性能計測・安全なパイプラインキャッシュ、Browser Dawn 8KB 監査、および Lean 4 `LocalRenaming.lean` を整備する。
- **完了条件**:
  - 12 種の独立変異テストが実検出器＋無効化対照で 12/12 KILLED。
  - `GpuContext` が `webgpu_software` / `webgpu_hardware` / `saved_replay` を厳格分離し、`require_hardware=True` でソフトウェアアダプタを拒否。
  - `qa/wasm_equivalence.py` で 203 関数 `G0` vs `C1` の全関数分類が完了（`UNSUPPORTED=0`, `INVALID=0`）。
  - `qa/differential.py` で `smoke`（100 件）および `standard`（1,000 件）が 0 mismatch。
  - `qa/draft16_benchmark.py` で 6 スケール（8〜203 関数）の cold/warm 計測とボトルネック特定が完了。
  - `qa/browser_smoke.mjs` で全 WGSL シェーダの Dawn 8KB private memory 制限内を確認。
  - `proofs/LocalRenaming.lean` が `sorry`/`admit`/根拠のない `axiom` なしで Lean 4.24 を通過。
- **非目標**: `program_ir.py` の大規模アルゴリズム書き換え（Draft 17 で実施）、`gh-pages` への直接デプロイ、物理 GPU 非搭載環境でのハードウェア PASS 主張。
- **主要リスク**: `llvmpipe` の低速なシェーダコンパイルによるテスト時間増大、CPU 専用 CI での `wgpu` 非存在時の import エラー。
- **検証方法**: `qa/draft16_independent.py`（CPU/replay 8 群 + ライブ WebGPU 6 群 + Lean 1 群）、`bootstrap/tests/test_draft16_qa.py`、`gpu/compiler/tests/test_gpu_context.py`、GitHub Actions CI。
- **実行環境**: CPU CI（Ubuntu, Lean 4.24, Node 26, WABT, MoonBit）+ ローカル `llvmpipe`（`webgpu_software`）+ 物理 GPU ランナー（`gpu-optional`、`--require-hardware`）。
- **成果物**: `gpu/compiler/context.py`、`qa/wasm_equivalence.py`、`qa/differential.py`、`qa/draft16_benchmark.py`、`qa/browser_smoke.mjs`、`qa/draft16_independent.py`、`proofs/LocalRenaming.lean`、`docs/ROADMAP.md`、`docs/DRAFT16-*.md`、`docs/DRAFT17-OPTIMIZATION-PLAN.md`。
- **次の判断点**: Draft 16 で特定したボトルネック（`program_ir.py` の 6,237 dispatch / 227.59 MB readback = 全体の 99.5%）を削減する最適化実装へ進む（→ Draft 17）。

---

## Draft 17（GPU コンパイラ最適化: Dispatch・Readback 削減）

- **目的**: Draft 16 で特定した最大の性能律速である `program_ir.py` の 6,237 dispatch および 227.59 MB readback を削減し、203 関数コンパイルのレイテンシとメモリ転送量を桁単位で改善する。
- **完了条件**: 203 関数 `G0` の意味的同等性（`G1 == G2 == G3 == C2 == C3`）を維持したまま、dispatch 数および readback バイト数を少なくとも 50% 以上削減し、`qa/draft16_benchmark.py` で cold/warm 改善を実測記録する。
- **非目標**: 言語仕様・ABI v2 の破壊的変更、CPU コンパイラへのフォールバック。
- **主要リスク**: コマンドエンコーダのバッチ化や終了判定の集約による GPU 同期バグ、ワークグループ間データ競合。
- **検証方法**: `qa/differential.py --tier standard`（1,000 件）+ `qa/draft16_independent.py` 全群 + 固定点一致。
- **実行環境**: `llvmpipe`（ソフトウェア Vulkan）および物理 GPU（Metal / Vulkan / D3D12）。
- **成果物**: バッチ化ディスパッチ・最小読戻し `program_ir.py`、更新ベンチマーク記録、`docs/DRAFT17-RESULTS.md`。
- **次の判断点**: 物理 GPU マルチベンダー（Apple Metal / NVIDIA Vulkan / AMD Vulkan / Windows D3D12）での安定性検証（→ Draft 18）。

---

## Draft 18（マルチベンダー物理 GPU 検証と CI 強化）

- **目的**: 物理ハードウェア GPU（Apple Silicon Metal、Linux Vulkan、Windows D3D12）上で `--require-hardware` による `G0 -> G1 == G2 == G3 == C2 == C3` の再現と、ベンダー固有の WGSL / Dawn / naga 制約の洗い出しを行う。
- **完了条件**: 少なくとも 2 種以上の物理 GPU アーキテクチャで `executionMode="webgpu_hardware"` の `fool-gpu-evidence/1` 証跡を取得し、`timestamp-query` 対応デバイスでの GPU 純計算時間計測を実装する。
- **非目標**: WebGL2 フォールバック、モバイル GPU 対応。
- **主要リスク**: ベンダー依存の `maxStorageBufferBindingSize` や WGSL 最適化差異、ドライバタイムアウト（TDR）。
- **検証方法**: `qa/draft16_independent.py --require-hardware`、GPU タイムスタンプクエリ計測、10,000 件差分テスト（`--tier extended`）。
- **実行環境**: 物理 GPU 搭載 self-hosted runner / ローカル実機。
- **成果物**: 物理 GPU 証跡アーカイブ、`timestamp-query` 計測モジュール、`docs/DRAFT18-MULTIVENDOR.md`。
- **次の判断点**: ブラウザ WebGPU（Chrome Dawn / Safari WebGPU）上でのセルフホスト実行へ移行（→ Draft 19）。

---

## Draft 19（Browser WebGPU Self-Hosting）

- **目的**: ブラウザ（Web Worker + `navigator.gpu` + `WebAssembly.instantiate`）上で、外部サーバーや Python を使わずに未加工 `compiler_source()` を WebGPU でコンパイルし、生成した `G0` を同ブラウザ内で自己コンパイル（`G0 -> G1 -> G2`）する。
- **完了条件**: ヘッドレス Chromium（または実ブラウザ）の自動テストで `G0` 生成および `G1 == G2 == C2` を確認し、UI に `executionMode`（hardware / software）と実行証跡を表示する。
- **非目標**: サーバーサイドコンパイル、事前ビルド済み Wasm の偽装再生。
- **主要リスク**: ブラウザの 8KB private memory 制限、メインスレッドブロック、WebGPU バッファサイズ上限（128 MiB デフォルト）。
- **検証方法**: Playwright / headless browser E2E テスト、`qa/browser_smoke.mjs` 拡張。
- **実行環境**: Chromium / Firefox / Safari（WebGPU 有効環境）。
- **成果物**: ブラウザ用 JS/WGSL コンパイラランタイム、E2E テスト、`docs/DRAFT19-BROWSER-SELFHOST.md`。
- **次の判断点**: コンパイラ出力の形式検証範囲を Wasm 構造同値から意味保存へ拡張（→ Draft 20）。

---

## Draft 20（形式検証の拡張: Lowering 意味保存）

- **目的**: Draft 16 で導入した `LocalRenaming.lean` と `CapacityBounds.lean` を拡張し、`G0` と `C1` の 111 関数で見られた lowering 差異（`for` ヘッダ評価順序・配列境界検査の `local.get base` 配置）の意味的同等性を Lean 4 で機械検証する。
- **完了条件**: 対象 lowering パターン（`for` ループヘッダ、`arr[idx]` 境界検査）に対する意味保存定理を `sorry`/`admit` なしで証明し、`qa/wasm_equivalence.py` に正規化ルールとして統合する。
- **非目標**: Wasm 1.0 全仕様の完全形式化、既存 CPU Stage2 のバイナリ変更。
- **主要リスク**: 副作用（trap 順序）を含む式での等価性条件の厳密化不足。
- **検証方法**: `lean proofs/*.lean`（CI 必須）、`qa/wasm_equivalence.py` による `G0` vs `C1` 再分類。
- **実行環境**: CPU CI（Lean 4.24+）。
- **成果物**: `proofs/LoweringEquiv.lean`、更新版 `qa/wasm_equivalence.py`、`docs/DRAFT20-FORMAL-EQUIV.md`。
- **次の判断点**: 言語拡張・開発者ツール（LSP / Formatter / Linter）のフル bootstrap 統合（→ Draft 21）。

---

## Draft 21（言語・ツールチェーン統合と ABI v2 安定化）

- **目的**: `frontend` / `tooling`（CLI・LSP・Formatter・Linter）を Draft 15/16 の全言語機能（配列・線形メモリ 5 プリミティブ・203 関数規模）に完全対応させ、ABI v2 の長期安定版仕様を確定する。
- **完了条件**: `compiler_source()` 全文に対して CLI check / format / LSP diagnostics がエラーなく動作し、ABI v2 適合テストが 100% PASS。
- **非目標**: ABI v3 への非互換移行。
- **主要リスク**: 既存 `conformance/` テストとの後方互換性維持。
- **検証方法**: `qa/run_conformance.py` 全スイート、`tooling/tests/`、`frontend/tests/`。
- **実行環境**: CPU CI + 任意 GPU CI。
- **成果物**: 更新版 CLI/LSP/Formatter、`spec/CONTRACT.md` ABI v2 確定版、`docs/DRAFT21-TOOLCHAIN.md`。
- **次の判断点**: GPU 上での Wasm バイトコード／IR 直接実行（GPU-native self-execution）の検証（→ Draft 22）。

---

## Draft 22（GPU-Native 実行と完全 GPU セルフホスト研究）

- **目的**: Draft 15〜21 までは「GPU がコンパイルし、CPU（Node/Browser Wasm ランタイム）が生成コンパイラを実行する」構成であった境界を越え、WGSL コンピュートシェーダ上でコンパイラ自身またはその主要パスを実行する GPU-native 自己実行のプロトタイプと可否判定を行う。
- **完了条件**: GPU-native 実行経路の設計・プロトタイプ・独立 QA 検証、またはアーキテクチャ上の制約（動的制御フロー・メモリモデル）に関する定量的限界報告を完了する。
- **非目標**: 実測なしでの「GPU セルフホスト完了」宣言。
- **主要リスク**: WGSL の構造化制御フロー制約、スレッド発散による極端な性能低下、デバッグ困難性。
- **検証方法**: 独立 QA による出力 Wasm バイト一致および `fool-gpu-evidence/1` 証跡検証。
- **実行環境**: 物理 GPU 実機（Metal / Vulkan / D3D12）。
- **成果物**: GPU-native 実行プロトタイプ、`docs/DRAFT22-GPU-SELFEXEC.md`。
- **次の判断点**: 長期アーキテクチャ（WGSL 直接ターゲット vs Wasm 経由ターゲット）の最終決定。
