# 統合記録 ｜ 草案09（2026-12-23）

実行基点はリポジトリ直下、ブランチは `main`。Draft 08 の基準は `67313354bc37ccc636dd67902ab2b7b33a1b2219`、Draft 09 の作業はこの文書を書いた時点の main に積んでいる。
全担当は親セッションのモデル（DeepSeek V4.1 Flash 1214）を継承し、別モデルへ切り替えていない。

## 最重要の到達点

**同じ fool ソース S から Stage1 = C0(S)、Stage2 = Stage1(S)、Stage3 = Stage2(S) を別々に生成し、Stage2 と Stage3 の生バイトが一致した。両方 wasm-validate とスモークに成功し、Stage2 の Wasm を Node だけで実行して S を再構築したバイトも一致した。** C0 と MoonBit はこの再構築に使っていない。

| 段 | 生成元 | サイズ | SHA-256 |
|---|---|---:|---|
| S | `bootstrap.compiler_source()` | 52,842 bytes | `c569cf4f9584311585c655d38b9b9dd0f9ddf196502be9e0e821f58d4fa0a0ea` |
| Stage1 | C0(S) | 20,267 bytes | `3e46d555679aeea692fb86596e9e6bf9a20cafdf5573319f62845221550ddccd` |
| Stage2 | Stage1(S) | 29,910 bytes | `5ef455c0cf1797192ab0f1b6afec815e6e45a2d17f834803f33434061cacae4c` |
| Stage3 | Stage2(S) | 29,910 bytes | `5ef455c0cf1797192ab0f1b6afec815e6e45a2d17f834803f33434061cacae4c` |

`python -m bootstrap.stage` は終了値 0、`overall_status=success`、`self_hosted=true`、`comparison.status=identical`。生データは `logs/stage.log` と再実行時の manifest に保存する。文書ドライバは宣言ごとに独立モジュールを作るため、S の `meaning_of` が `op_rows()` を呼ぶ byte 1,131 でコード 3 になる。これは単一モジュール経路の失敗ではなく、既存の文書ドライバの制約として残る。

## 新しく fool 自身がコンパイル・実行できるソース

- 比較 `== != < <= > >=`（符号なし）、bool 型・`true`/`false`、bool 引数・戻り値、`if`/`else`/`else if`、早期 return、複数文、全経路戻り値、到達不能（コード 6）。
- `let name: u32|bool = expr`、代入、ブロックスコープ、外側変数・仮引数のシャドウ、仮引数と `for` 変数の読み取り専用（コード 7）、同一ブロック重複（5）、未定義（3）、型不一致（2）。
- 複数宣言、前方参照、呼び出し、0 引数・複数引数、引数個数・型検査、重複名・予約名 `memory`（5）、直接・相互・間接再帰（6）、宣言順の関数番号、単一モジュールの type/function/memory/export/code 結合と `memory` export。
- `<<`、`>>`、`&`、有界 `for i in a..b`、読み取り専用 `[u32]` 引数、`len(s)`、境界検査付き `s[i]`、0 回反復、上限の開始時評価、シフト量 31/32/33、u32 最大、空バッファ・末尾・境界外 trap。
- 生成 Wasm は実際に `language/v1.fool` の `mul32` をコンパイルして固定・乱数 369 組で `(a*b) mod 2^32` と照合し、for・シフト・バッファも実行した。

## 担当と成果

| 担当 | モデル | 成果 |
|---|---|---|
| lead | 親と同一 | 統合、差分レビュー、I04 更新、仕様・文書同期、最終検証、push、Actions 追跡 |
| A | 親から継承 | 比較・bool・if/else・早期 return、コード 6、`bootstrap/tests/test_control.py` 27 件 |
| B | 親から継承 | let・代入・スコープ・local の隔離実装（`d09/b-locals`）、独立レビュー用 `test_locals.py` 39 件。main は D の統一経路を採用し、B のテストを独立回帰として追加 |
| C | 親から継承 | 宣言表、呼び出し、再帰拒否、`module.fool` のリンカー、単一モジュール経路、`test_multi.py` 25 件 |
| D | 親から継承 | シフト・`&`・有界 for・`[u32]`・`len`・添字、統一拡張経路、`test_ops.py` 30 件。Stage2/3 成功まで到達 |
| E | 親から継承 | `targets/flat_ir.py` v2、GPU 後置配置・命令バイト・モジュール組み立て、`gpu.compiler` 86 件 |
| F | 親から継承 | LSP 不正編集の原子的拒否、stage テストの後退検出、CI CPU 必須群の分離、`qa/check_p1.py` の deep-cpu/deep-gpu 分割 |
| G | 親から継承 | `proofs/IrSemantics.lean` 583 行、旧式木・生成 Lean 定義・Flat IR の評価一致、23 定理 |

## 検証結果

| コマンド | 結果 |
|---|---|
| Draft 09 基準 `check.py`（隔離 worktree、6731335） | **23 PASS / 0 FAIL / 0 UNAVAILABLE、終了値 0** |
| `bootstrap/tests/test_control.py` + `test_multi.py` + `test_ops.py` + `test_locals.py` | **121 tests OK**（27+25+30+39） |
| `bootstrap/tests/test_stage.py` | **16 tests OK**（実コンパイラ 7 + ダブル 9） |
| `test_integration.Bootstrap` | **7 tests OK**（I01〜I04, I08〜I10。I04 は単一モジュール成功と文書ドライバ byte 1,131 を記録） |
| `python -m bootstrap.stage --json` | **終了値 0、Stage2=Stage3、self_hosted=true** |
| Stage2 Wasm を Node のみで実行した再構築 | **29,910 bytes、Stage2/Stage3 と完全一致** |
| `targets.test_targets --cpu` | **41 PASS / 0 FAIL / 0 SKIP**（GPU 探索なし） |
| `targets.test_targets` 全件（実 GPU） | **49 PASS / 0 FAIL / 0 SKIP** |
| `qa/check_p1.py` 全件 | **103 PASS / 0 FAIL / 0 UNAVAILABLE**（deep-cpu 27、deep-gpu 8、literal 33、lsp 35） |
| `gpu.compiler` テスト | **86 tests OK**（既存 60 + Wasm plan 16 + Wasm bytes 10） |
| `tooling` unittest | **43 tests OK** |
| `qa/run_conformance.py --freeze-check-only` | **5 PASS / 0 FAIL**、凍結 5 ファイル不変 |
| Lean `IrSemantics.lean` | 23 定理、依存公理 `propext`/`Quot.sound`、`sorry`/`admit` なし |
| 最終 `check.py` | **27 PASS / 0 FAIL / 0 UNAVAILABLE、終了値 0**。13 変異すべて KILLED。内訳は下の「最終検証」 |

## 未達・境界

| 項目 | 状態 | 次の最小手 |
|---|---|---|
| 文書ドライバの複数宣言 | 独立モジュール化のため S の byte 1,131 でコード 3 | 文書ドライバをリンク方式へ変えるかを別の設計判断とし、既存利用者の移行を確認する。 |
| GPU の完全な Wasm モジュール生成 | 後置配置・命令バイトは実 GPU。セクション枠・長さ・export 名・locals・end は CPU | セクション ULEB 長・export 名 ULEB・locals/end を GPU 化し、CPU 参照との完全一致を追加する。 |
| CPU/GPU 診断差 | 余剰 `}`、複合エラー時の意味エラー抑制、コメント等 | 回復規則を合意して固定する。 |
| ソフトウェア GPU アダプタ | 未実行 | 実機と分離して再現ランナーを整備する。 |
| Lean の実装精緻化 | 数式モデル・式木・生成 Lean 定義・Flat IR の評価一致まで | Python 実装、Wasm/WGSL/GPU 命令、`mul32` ソースとの対応は別証明。 |
| GitHub Actions | 下の「push と Actions」に記録 | CPU 必須・任意 GPU の実ランナー結果を確認する。 |

## 最終検証

ルートで `PATH="$PWD/.cache/lean/bin:$PWD/.venv/bin:$PATH" .venv/bin/python check.py` を実行し、**27 PASS / 0 FAIL / 0 UNAVAILABLE、終了値 0** を得た。群別の結果は `logs/summary.json`、生ログは `logs/*.log` にある。

- 追加された bootstrap 群: `bootstrap-control` 3.366 秒、`bootstrap-multi` 1.296 秒、`bootstrap-ops` 3.388 秒、`bootstrap-locals` 2.699 秒、`stage` 1.261 秒。すべて PASS。
- 既存群: `seed` 8.845 秒、`frontend` 0.833 秒、`tooling` 8.12 秒、`gpu.compiler` 28.505 秒、`targets` 14.32 秒、`Mul32`/`RedAt`/`GeneratedExamples`、`integration` 1.584 秒、`hardware` 2.648 秒、`conformance` 9.039 秒、`p1` 9.432 秒、`e04` 25.037 秒、`mutations` 348.46 秒（13 変異すべて KILLED）。
- `python -m bootstrap.stage --out /tmp/fool-d09-evidence/stage-final --json` は終了値 0、`overall_status=success`、`self_hosted=true`、Stage2/Stage3 29,910 bytes 一致。
- Stage2 Wasm を Node のみ（PATH は node のディレクトリだけ）で `bootstrap/host.mjs` に渡して S を再構築した結果も 29,910 bytes、SHA-256 `5ef455c0…cae4c` で Stage2/Stage3 と完全一致した。
- `qa/check_links.py` は 23 Markdown / 198 相対リンク成功、`qa/run_conformance.py --freeze-check-only` は 5 PASS、`git diff --check` は成功。

GitHub Actions は push 後に同じ SHA の実行を追跡する。初回の `4da1c0347b32b074c2241f225f01992c5a88b6f4` では Run `51224189083` の **CPU required (no GPU) が成功**し、任意の `gpu-optional` は実機ランナー未接続のため skipped だった（成功には含めない）。文書更新後の最終 SHA と Run URL は最終回答に記す。
