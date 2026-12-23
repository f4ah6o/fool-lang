# 共有契約 1.0

実行基点は `fool/`。Python 3.10 以上で下記のモジュールを import する。
交換は JSON 互換の dict と list で行う。内部の表現は問わない。

## Seed と規則（B）

`seed.api.compile_v0(source: str) -> bytes` は Wasm を返す。
失敗は `ValueError`（メッセージに UTF-8 の開始位置と理由を含める）。
`seed.api.load_rules(source=None) -> dict` は既定で `language/v1.fool` を使い、同じ C0 でコンパイルして Wasm を実行する。
`seed.api.evaluate(ir, x, source=None) -> int` は下記の関数一つを受け取り、その規則の Wasm によって参照評価する。
重複記号を拒否する。手書きの交換例は次のとおり。

```json
{"ops":[[43,10,0,1],[42,20,0,2]],"types":[[1,1,1,1],[2,1,1,1]]}
```

列は順に ASCII、優先順位、方向（0 左、1 右）、意味 ID。型表は意味 ID、左、右、結果。
型 ID は 1 が u32、2 が bool、0 が未確定。意味 ID は 1 が Add、2 が Mul。
評価値は 2³² を法とする。シフト量は下位5ビットを使う。
`[u32]` は Wasm で順に i32 のバイトポインタと要素数。メモリを `memory` として公開する。入力の範囲外はトラップ。
`memory` は C0 で関数名に使えない。独立の v1 Wasm 出力では同名の関数を許し、衝突する場合だけメモリを `$memory` として公開する。

## ソースからの解析（D と C）

`frontend.analyze(source, rules, *, reverse=False)` と `gpu.compiler.analyze(source, rules)` が次の形を返す。
`reverse` は関数本体の処理順だけを逆転する。
GPU の比較対象は ASCII、コメントなし、一引数の u32 関数列、十進 u32、変数、二項式、括弧、真偽値の型不一致。空文書は関数ゼロ。

```text
fn f(x:u32)->u32{return 1+x*2}
```

```json
{"tokens":[[1,0,2],[1,3,4],[3,4,5],[1,5,6],[3,6,7],[1,7,10],[3,10,11],[3,11,13],[1,13,16],[3,16,17],[1,17,23],[2,24,25],[3,25,26],[1,26,27],[3,27,28],[2,28,29],[3,29,30]],"ir":[{"name":"f","param":"x","body":[1,1,["lit",1,1],[2,1,["arg",1,0],["lit",1,2]]]}],"diagnostics":[]}
```

トークンは `[種別,開始,終了]`。UTF-8 バイト半開区間。1 語、2 数字、3 記号、4 不正。
空白とコメントはトークン外。D は trivia と括弧を保持し、欠損を長さゼロの仮想ノードとして別に保持する。追加フィールド可。
IR の順序は宣言順。式は `[意味ID,型ID,左,右]`、定数は `["lit",型ID,値]`、仮引数は `["arg",型ID,番号]`。エラーのある文書は `ir: []`。
診断は `{code,severity,start,end,args}`、重大度は `error` または `warning`、引数は文字列配列（下記は空）。論理パス、開始、終了、コード、引数列の順に並べる。
`E0001` 構文（右辺欠損なら次トークン直前の空区間、EOF なら末尾）、`E0002` 型（`true` 全体）、`E0003` 未定義名、`E0004` 数値範囲、`E0005` 重複名（後出の名前）、`W0001` 型確定した乗算の右辺が 1（式全体、D のみ）。
`W0001` の右辺は括弧を除いたリテラル値で判定し、`01`、`(1)` も含む。左辺が 1 というだけでは警告しない。
CPU ツールの実装上限は葉と括弧を数えて深さ1,024である。
1,025以上では関数本体の式全体に `E0006`（`error`、`args: ["1024"]`）を出し、`ir: []` と打ち切った木を返す。
その式の hover は `null`、整形は無変更である。
例えば `fn f(x:u32)->u32{return 1+x*}` は `{"code":"E0001","severity":"error","start":28,"end":28,"args":[]}`。

## 出力と検証（D、E、F）

`frontend.format_source(source, rules) -> str` は構文エラー時に原文を返す。
`python -m tooling.lsp` は stdio、`python -m tooling.cli check` は標準入力から読んで解析結果を JSON で返す。両者とも既定規則を実際に読み込む。
`targets.run_wasm(ir, xs)`、`targets.run_wgsl(ir, xs)` は関数一つと整数のリストを受け取り、結果のリストを返す。`targets.emit_lean(ir) -> str` は同じ一関数の Lean 定義を返す。
上例の入力 `[3,2147483648]` に対する結果は `[7,1]`。
F が独立に試験を用意する。第13節は統合側の `placement.layout(counts) -> (offsets, total)` と `placement.owners(counts) -> list[tuple[int,int]]`。総数超過は `OverflowError`。

各担当は個別の試験入口、必要な依存、実行不能の内訳を報告する。環境未整備は終了コード 77、失敗は 1、成功は 0 を推奨する。
