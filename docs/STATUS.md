# 統合記録 ｜ 草案08（2026-12-23）

実行基点はリポジトリ直下（旧 `fool/` ではない）。ブランチは `main`。
基準版は `4735bab6397fa3a4efc68a9c559a374af16d02c5`（Draft 07）、今回の実装は `5745e09` までのローカルコミットである。
マスタープロンプトのモデル選択は親セッションのモデルを継承し、別モデルへ切り替えていない。サブエージェントへの明示モデル指定は設定で拒否されたため、既定の継承を使用した。

## 現在の状態

| 工程 | 状態 | 実測・残る問題 |
|---|---|---|
| 移動前の基準試験 | completed | 隔離 worktree `/tmp/fool-lang-baseline-4735bab/fool`（`4735bab`）で `check.py` を実行し、**21 群 PASS / FAIL 0 / UNAVAILABLE 0、終了値 0**。生ログは `/tmp/fool-baseline-evidence/check-before.log` と `baseline-summary.json` に保存。 |
| M0 移動 | completed | `20c8508`。追跡 164 ファイルを `git mv` でルート直下へ移動し、すべて R100（内容差分なし）。旧 `fool/` の無視キャッシュは内容確認後に削除。 |
| M0 パス・文書 | completed | `0898409` で実行基点をルートに統一、`d0984b1` で `spec/fool-spec.md`、`spec/CONTRACT.md`、`docs/STATUS.md` に集約。Markdown 相対リンク・アンカーは 176 件すべて解決。 |
| M0 クリーンコピー再試験 | completed | `d0984b1` を `/tmp/fool-lang-m0-d0984b1` に展開し、`.venv` と `.cache` をルートから共有して `check.py` を実行。**21 群 PASS / FAIL 0 / UNAVAILABLE 0、終了値 0**。移動前基準と同じ群別結果で、試験数の減少はない。 |
| M1 深い式 | completed | `b05dca6`。`targets` の検証・評価・Wasm/WGSL/Lean 生成を非再帰化。WGSL は木の高さ 192 以下で従来形、193 以上で `let tN` 一時変数形。`targets.test_targets` は 34 PASS / 0 FAIL / 0 SKIP。 |
| M1 巨大リテラル | completed | `2996df4`。一括 `int()` を上限付き逐次変換に置換。5,000 桁の 0 は値 0、5,000 桁の 9 は `E0004`。frontend 53 件成功、`PYTHONINTMAXSTRDIGITS=640` でも成功。 |
| M1 LSP | completed | `2996df4`。受理済みスナップショットと同期バッファを分離。同じ版・古い版・不正な版・無効編集は無視、解析失敗時は新版で空診断を publish し hover `null`・formatting `[]`、次の正常編集で復帰。tooling 37 件成功。 |
| 独立 P1 回帰 | completed | `8b8df53`。`qa/check_p1.py` は **97 PASS / FAIL 0 / UNAVAILABLE 0、終了値 0**（deep 35、literal 33、lsp 29）。既存の凍結 5 ファイルと `FREEZE.sha256` は不変。 |
| CI・リンク検査 | completed（実ランナー未実行） | `7f0aaff`。`.github/workflows/ci.yml` は CPU 必須群と任意の実 GPU 群を分離。`qa/check_links.py` はローカルで 22 Markdown / 176 相対リンク成功。GitHub 上の実ランナー実行は未実施。 |
| Stage1/2/3 再現 | completed（Stage2 は失敗、Stage3 未実行） | `2e06c2b`。Stage1 = C0(S) は成功（5,596 bytes）。Stage2 は文書モード byte 632 の `if`、単一モジュール経路は byte 592 で停止。Stage3 は未実行。 |
| GPU 上の Wasm 命令長 | partial / completed slice | `dfecbfc`。実 GPU で opcode・SLEB/ULEB 長・排他オフセット・body 合計を計算し、`gpu.compiler.tests.test_wasm_plan` 16 件成功（gpu 全体 76 件）。後置配置・命令バイト出力・モジュール枠は未実装。 |
| 最終全群検証 | completed | ルート（`1fce752`、未コミットの文書・ログ更新を含む作業ツリー）で `check.py` を実行。**23 群 PASS / FAIL 0 / UNAVAILABLE 0、終了値 0**。13 変異すべて KILLED。 |

## 担当と成果

全担当が共有タスクを取得し、書込み範囲を分離して実装した。設計・統合・最終再実行は lead が行った。

| 担当 | モデル | 主な成果 |
|---|---|---|
| lead | DeepSeek V4.1 Flash 1214 | M0 の移動・パス監査・文書集約、統合、差分レビュー、最終検証、仕様同期 |
| A | 親から継承 | 移動衝突・パス監査、`qa/check_links.py`、CPU/GPU 分離 CI、再現入口の点検 |
| B | 親から継承 | `targets` の非再帰化と WGSL 一時変数形、深い式の回帰 13 件、`targets` 文書・証跡同期 |
| C | 親から継承 | 自己入力の実測、`bootstrap/stage.py` と Stage1/2/3 証跡ランナー、回帰 5 件 |
| D | 親から継承 | GPU 上の Wasm lower・命令長・排他オフセット・body 合計、実 GPU 回帰 16 件 |
| E | 親から継承 | 上限付き整数パーサ、LSP の原子的公開と同期バッファ、stdio 回帰 |
| F | 親から継承 | 既知失敗の独立再現、`conformance/p1_expected.json` と `qa/check_p1.py` 97 件 |
| G | 親から継承 | Lean 証明の依存公理・範囲監査、B 差分の独立レビュー（重大欠陥なし） |

## 主な変更

1. 追跡 164 ファイルを `fool/` からルートへ移動し、旧パスに依存する実行例・docstring・テスト探索・出力先を更新した。
2. 深い式の `RecursionError` を、再帰上限の引き上げや受理上限の引き下げなしで解消した。Wasm バイトと Lean 文字列は従来と同一で、WGSL だけが高さ 192 超で意味を保つ一時変数形になる。
3. `int(tok.text)` の Python 桁数上限依存を除去した。先頭ゼロと桁数を混同せず、値の上限だけで `E0004` を判定する。
4. LSP の `didChange` が本文・版・解析結果を別々に更新していた問題を、成功時だけ一括公開する設計に変更した。解析失敗中も同期バッファは前進し、次の正常編集で復帰する。
5. 凍結済みの独立オラクルと期待値は変更せず、P1 の新しい独立期待値とランナーを追加した。
6. 自己ホストの Stage1 成功と Stage2/3 未達を、再現可能な manifest として残すランナーを追加した。
7. GPU の正規化 IR から Wasm 命令長・排他オフセットを計算する最小スライスを追加し、未実装のバイト出力を明示した。
8. 非再帰化で移動した Wasm・WGSL・Lean の実装文字列に合わせて変異試験の対象行を更新し、13 変異すべてが引き続き検出されることを確認した（`1fce752`）。

## 最終検証

- ルート最終実行: `/tmp/fool-final-evidence/check-final.log`、`logs/summary.json`。**23 PASS / 0 FAIL / 0 UNAVAILABLE、終了値 0**。群別の実行時間は `logs/summary.json` に保存した。主な内訳は seed 8.304 秒、stage 0.548 秒、frontend 0.814 秒（53 件）、tooling 7.304 秒（37 件）、gpu.compiler 26.141 秒（76 件）、targets 9.824 秒（34 件）、Lean 3 件、integration 1.335 秒、hardware 2.513 秒、conformance 8.471 秒（195 件）、p1 9.386 秒（97 件）、e04 24.931 秒、mutations 327.944 秒（13 件すべて KILLED）。
- 途中で一度、変異 M10〜M12 の置換対象が非再帰化前の文字列のままで `NOT_APPLICABLE` になった。`qa/mutation_check.py` の対象行を新しい実装に合わせ、`--only M10 --only M11 --only M12` で 3 件とも KILLED を確認してから全群を再実行し、上記の 23 PASS を得た。
- M0 クリーンコピー: `/tmp/fool-m0-evidence/check-m0.log`、21 PASS / 0 FAIL / 0 UNAVAILABLE、終了値 0。mutations は 338.279 秒。
- 移動前基準: `/tmp/fool-baseline-evidence/check-before.log`、21 PASS / 0 FAIL / 0 UNAVAILABLE、終了値 0。

## 未達・未実行・次の最小課題

| 項目 | 状態 | 次の最小手 |
|---|---|---|
| Flat IR | 未実装 | B の契約案（`ir_version`、安定 ID、operands、span、関数境界、旧形式との非再帰変換）を共有契約として確定し、CPU・GPU・fool の境界へ接続する。 |
| GPU 上の Wasm 完全生成 | 命令長と排他オフセットまで | 後置順への配置、1 バイト出力、`end`・locals・セクション枠、Node V8 実行との完全一致を追加する。 |
| 自己ホスト | Stage1 成功、Stage2 失敗、Stage3 未実行 | Stage2 の最小障害は byte 632 の `if`。型考慮の比較・bool・分岐・早期 return から順に、正常例・拒否例・ツール・仕様差分を一組で追加する。 |
| Lean の変換意味保存 | 未証明 | Flat IR 確定後、旧式木と新 IR の評価対応、生成 Lean 定義との全入力対応を別ファイルで証明する。既存の `sorry`/`admit` なしの範囲は維持する。 |
| CPU/GPU 診断差 | 既知の差が残る | 余剰 `}` の後続スキャン、同一関数で構文エラー確定時の意味エラー抑制、複合ヘッダエラーの回復規則を合意して固定する。 |
| 実 GPU 以外 | ソフトウェアアダプタ未実行 | 実機ランナーで GPU 任意ジョブを初回実行し、ソフトウェア経路と比較する場合は実機証跡と分離する。 |
| CPU CI の `targets` | CPU 必須ジョブから除外 | `targets.test_targets` の Wasm/Lean 部分を GPU なしで実行できる入口に分離する。 |
| CI 実ランナー | 未実行 | GitHub 上で `cpu-required` を初回実行し、依存導入と終了値を確認する。 |
