# Draft 15 独立 QA 仕様と検証結果

## 1. M0: 既存 QA 判定欠陥の修正（P1-01〜P1-05）

- **P1-01 (`ensure_baseline`)**: `bootstrap.stage` の非ゼロ終了を一律 `UNAVAILABLE` としていた欠陥を修正。確認済みの依存ツール不足のみ `UNAVAILABLE` とし、コンパイルエラー・内部例外・不正生成物・タイムアウト・未知の非ゼロ終了は `FAIL` へ分類（`qa/draft14_independent.py`, `qa/draft13_independent.py`, `qa/draft12_independent.py`）。
- **P1-02 (`run_one`)**: 子プロセス終了コード `0`、単一の期待結果マーカー、妥当な JSON、期待テスト名、妥当な status のすべてが揃った場合のみ報告結果を採用。`rc=1 + PASS`、重複マーカー、不正 JSON、シグナル終了、タイムアウト、異なるテスト名は必ず `FAIL`。
- **P1-03 (`run_full_suite_against_wasm`)**: 要求ケース数・target/Stage2/Stage3 結果数・ケース名・順序・重複・欠落・余分なケースを `zip(strict=True)` 相当で明示検査。
- **P1-04 (Mutation testing)**: 例外による無条件 `KILLED` を廃止し、`mutation_id` / 対象ケース / 期待検出器 / 発火検出器 / 検出フィールド / 期待値 / 観測値 / 判定理由を記録。`KILLED` / `SURVIVED` / `INVALID` / `ERROR` / `UNAVAILABLE` へ分類し、検出器無効化時の `SURVIVED` 対照試験を追加。
- **P1-05 (`check.py` と CI)**: `check.py` に `--log-dir` を追加して既存 `logs/` を上書きせず実行可能にし、Draft 12〜15 のテストを `cpu` / `replay` / `gpu` / `lean` へ明示分離。陰性回帰スイート [bootstrap/tests/test_draft14_qa_negative.py](../bootstrap/tests/test_draft14_qa_negative.py)（26 ケース）を追加し、`test_draft14_qa.py` と合わせて 30/30 OK を確認。

## 2. Draft 15 独立 QA 構成

- ハーネス: [qa/draft15_independent.py](../qa/draft15_independent.py)
- 実行ランナー: [qa/draft15_runner.mjs](../qa/draft15_runner.mjs)
- unittest ラッパー: [bootstrap/tests/test_draft15_qa.py](../bootstrap/tests/test_draft15_qa.py)
- 保存済み GPU リプレイ成果物: `gpu/compiler/results/draft15-gpu-compiler.wasm.json`（`56,423 B`, SHA-256 `a571188fa28a12b2f8e22bf9494f752acba4bd08c11fdeacc9e4c2285835a05e`）

### グループ分類と実測結果

| グループ | 実行区分 | 検証内容 | 実測結果 |
|---|---|---|---|
| `model` | CPU-only | 排他的 prefix-sum 非重複モデル、ULEB128、32-bit LE 分解 | **PASS** (0.000s) |
| `struct` | CPU-only | fresh CPU Stage2==Stage3、203 export/0 import、`G0` vs `C1` セクション一致 | **PASS** (0.643s) |
| `replay` | Saved Wasm replay | 保存済み `G0` の `wasm-validate`、`G0→G1→G2→G3 == C2 == C3`、未知 3 本実行 | **PASS** (55.638s) |
| `mutation` | CPU-only | 6 変異（export 破壊・定数逸脱・固定点反転・構文拒否・prefix 重複・8-bit 切り捨て）+ 無効化対照 1 件 | **PASS** (6/6 KILLED, 1/1 control SURVIVED, 3.389s) |
| `capacity` | Live WebGPU (`llvmpipe`) | 127/128/129・255/256/257 locals 境界 + 関数間分離 | **PASS** (108.084s) |
| `memory` | Live WebGPU (`llvmpipe`) | `mload8`/`mload32`/`mstore8`/`mstore32`/`memgrow`、LE、8-bit 切り捨て、OOB trap、ADR 13 | **PASS** (0.649s) |
| `gpu` | Live WebGPU (`llvmpipe`) | 72 関数 `wasm.fool` 実行、116 関数 `module.fool`、203 関数 2 回生成決定性 | **PASS** (186.475s) |
| `bootstrap` | Live WebGPU (`llvmpipe`) | ライブ `G0` からの `G0(S)→G1` 生成と未知 3 本実行 | **PASS** (85.392s) |
| `fixedpoint` | Live WebGPU (`llvmpipe`) | ライブ `G0→G1→G2→G3 == C2 == C3` 完全一致 | **PASS** (117.039s) |

終了コード契約は全群共通で `0`（全成功）、`1`（FAIL あり）、`77`（FAIL なし・UNAVAILABLE あり）を維持する。
