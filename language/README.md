# language/ — v0 で書いた v1 規則

ここにある `.fool` はすべて **v0 ソース**であり、MoonBit 製 Seed C0
（`seed/c0`、変更しない同一実行ファイル）が受理して Wasm に変換する。
ホスト（Python/Node）は演算子表や算術規則を持たず、生成 Wasm の export を
実行して表と値を読む。

## ファイル

| ファイル | 内容 |
|---|---|
| `v1.fool` | 既定規則。演算子表・型表・型判定 `type_of`・`mul32`・参照評価 `eval_ref`。 |
| `v1_precedence_flipped.fool` | 実験版。`v1.fool` と比べヘッダコメントと `op_at` の優先順位2値（`+`:10→20、`*`:20→10）だけが異なる。 |
| `limits/*.fool` | v0 に足りない機能の最小拒否例。`limits/README.md` 参照。 |

## `v1.fool` のデータ

演算子表 `ops`（行 = `[ASCII, 優先順位, 方向, 意味ID]`、優先順位は大きい方が強く束縛、方向0=左結合・1=右結合）:

| 記号 | ASCII | 優先順位 | 方向 | 意味ID |
|---|---:|---:|---:|---:|
| `+` | 43 | 10 | 0 | 1 (Add) |
| `*` | 42 | 20 | 0 | 2 (Mul) |

型表 `types`（行 = `[意味ID, 左型, 右型, 結果型]`、型ID 0=未確定・1=u32・2=bool）:

| 意味ID | 左 | 右 | 結果 |
|---:|---:|---:|---:|
| 1 (Add) | 1 (u32) | 1 (u32) | 1 (u32) |
| 2 (Mul) | 1 (u32) | 1 (u32) | 1 (u32) |

`v1.fool` は表を直接 JSON 等で持たず、v0 の関数 `op_rows`/`op_at`/
`type_rows`/`type_at` が行番号・列番号からセルを返す。`type_of(meaning,left,right)`
は表を走査して結果型を返し、不一致は0。`meaning_of(symbol)` は ASCII 記号から
意味IDを返す。`mul32` は第12節の shift-and-add 乗算をそのまま v0 で実装する
（`*` は使わない）。`eval_ref(meaning,a,b)` は意味ID 1 を `a+b`、2 を
`mul32(a,b)` で評価する。

## 公開 API（`seed.api`）

```python
from seed.api import load_rules, evaluate
load_rules()                 # {"ops": [...], "types": [...]}
load_rules("language/v1_precedence_flipped.fool")
evaluate({"body": [1,1,["lit",1,1],[2,1,["arg",1,0],["lit",1,2]]]}, 3)  # 7
```

- `load_rules(source=None)`: None は `language/v1.fool`。既存パスならそのファイル、その他文字列は v0 ソース本体。C0 でコンパイルし、Node の WebAssembly で表を読む。同じ ASCII 記号が複数行にあれば `ValueError`。
- `evaluate(ir, x, source=None)`: 関数 IR 一つ（dict または1要素リスト）を u32 `x` で評価。二項ごとに、その `source` の規則 Wasm の export `eval_ref` を呼ぶ。ホストは木を反復走査するだけで、演算表を持たない。`x` は 0..4294967295、結果は 2³² を法とする。
- 詳細な ABI・診断・限界・試験は `seed/README.md`。

## 優先順位反転の確認

同じ C0 exe で両ファイルをコンパイルできる。`seed/tests/test_seed.py` の
`TestRulesAndReferenceEvaluation` が規則の `ops` だけを読む試験用パーサで
`1+x*2` を組み、次を実測する。

| 規則 | `1+x*2` の木 | x=3 | x=2147483648 |
|---|---|---:|---:|
| 既定 `v1.fool` | `Add(1, Mul(x,2))` | 7 | 1 |
| 反転版 | `Mul(Add(1,x), 2)` | 8 | 2（`(1+2147483648)*2 mod 2^32 = 2`） |
| 既定へ復元 | `Add(1, Mul(x,2))` | 7 | 1 |

反転は v0 側の表の値だけを変えて行い、C0 は変更しない。C0 exe と
`v1.fool` のハッシュは実験前後で不変であることを試験で確認する。
