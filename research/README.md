# fool 研究・実験記録

共有契約 1.0 に基づく担当別の実験成果物。仕様本文（[`spec/fool-spec.md`](../spec/fool-spec.md)）は統合担当が更新する。

| 実験 | 担当 | 置き場所 | 仕様への提案 |
|---|---|---|---|
| E04 固定長8スロットとブロック内再走査 | A（research） | [e04/README.md](e04/README.md) | [spec/proposals/E04.md](../spec/proposals/E04.md) |

E04 の成果物は、モデル実装 `e04/impl.py`、独立オラクル `e04/tests/oracle.py`、
独立試験 `e04/tests/test_e04.py`、ベンチマーク `e04/bench.py`、生データ
`e04/results/e04_bench.json`・`e04_bench.csv`、再現ログ。実行基点はリポジトリ直下。
