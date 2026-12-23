# 統合記録（2026-12-23）

実行基点はこのディレクトリ。
担当は A 研究、B Seed、C GPU 解析、D ツール、E 出力、F 独立 QA、統合は Astra。

## 最終再検証

`python check.py` は [21群成功、失敗0、未実行0、終了0](../logs/summary.json) だった。
この集計には依存の確認も含み、言語の全構想が実現したことは意味しない。
外部ツールを外した [隔離試験](../logs/unavailable-check.log) は4群成功・18群未実行、wgpu 等の Python 依存を外した [隔離試験](../logs/no-wgpu.log) は16群成功・6群未実行で、どちらも終了77になった。

| 結合 | 担当 | 最後に成功した個別コマンド | 結果と残る問題 | 次の確認 |
|---|---|---|---|---|
| 1　規則→解析 | B・D・F・統合 | `python qa/run_conformance.py --json logs/qa.json` | [195件成功](../logs/conformance.log)。CPU の深さ制限は 1,024。独立評価器の512重の限界は別記した。 | `python -m unittest -v test_integration.Bootstrap` で規則反転と復元を再確認する。 |
| 2　CPU・GPU→出力 | C・E・統合 | `python -m unittest -v test_integration.Hardware` | [I05、I06 成功](../logs/hardware.log)。複合エラー `x*}}` の余剰括弧の報告は CPU のみ。 | 回復規則を決めて GPU の `test_robustness` に複合例を追加する。 |
| 3　編集→実行 | D・統合 | `python -m unittest -v test_integration.Editor` | [I07 成功](../logs/integration.log)。stdio の編集と整形結果を二つの Wasm 生成器で実行した。 | 深い式の生成器側の上限を検査する。 |
| 移植 | B・統合 | `python -m unittest -v test_integration.Bootstrap` | [I04](../logs/integration.log) で byte 632 の `if` が最初の障害。Stage 2・3 未実行。 | 比較式・条件分岐・早期 return を実装して同じ自己入力で再測定する。 |
| 探索 | A・統合 | `python -m unittest -v research.e04.tests.test_e04` | [14件成功](../logs/e04.log)。固定容量の実装で再測定し、固定長8の優位性は結論にしなかった。 | 同じ前処理と同期条件で両方式を実機比較する。 |
| 反証 | F・統合 | `python qa/mutation_check.py --json logs/mutations.json` | [13変異すべて検出](../logs/mutations.log)。凍結した入力から独立に判定した。 | 次の言語機能を追加する前に、その期待値と反例を固定する。 |

## 分担とレビュー

DeepSeek V4.1 Flash の A・B・C・F を先に並行起動し、続いて D・E を起動した。
F は正解を凍結してから実装との比較に進んだ。
B は v0 移植を、E は CPU と GPU の差を相互レビューした。
A の固定容量、C の連続演算子と逆割り当て、D の深い入力、E の型 ID と識別子について修正後に再検証した。
Astra は仕様、共有契約、配置、v0 で書く式コンパイラ、三段階の実結合、再現入口を担当した。
採否は [設計判断](../spec/ADR.md)、実装箇所と試験結果は [対応表](../spec/TRACE.md) に記載した。

## 初回の統合記録（当時の結果）

| 結合 | 担当 | 最後に成功したコマンド | 実際の状態、失敗箇所 | 次の確認 |
|---|---|---|---|---|
| 1 | B・D・F | `python qa/run_conformance.py --json build-check.json` | 実結合の初回 185 件成功。相互レビューで CPU の 498 項と 496 重括弧が再帰上限を超えた | D の回帰試験と規則変更の往復 |
| 2 | C・E | `python -m targets.test_targets` | 初回 17 件成功。GPU は Apple M4。連続演算子の回復列に差 | 型 ID 強化後に再検証 |
| 3 | D・統合 | `python -m unittest discover -s tooling/tests -t .` | 26 件成功。編集応答から実行までの接続は別試験 | 整形編集を適用し再実行 |
| 移植 | B・統合 | `python seed/tests/test_seed.py` | 40 件成功。v0 解析器で `truex` が真偽値に化けた | 語末検査と自己入力の位置を再検証 |
| 探索 | A | `python -m unittest research.e04.tests.test_e04` | 初版 13 件成功。伸縮可能な配列の初回測定は不採用 | 固定容量の配列で再測定 |
