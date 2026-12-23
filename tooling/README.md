# tooling（D: CLI / LSP）

`fool/` を実行基点に `.venv/bin/python` から使う。CLI・LSP とも既定では起動時に
`seed.api.load_rules()` を呼び、C0 が `language/v1.fool` から読み取った規則をそのまま
`frontend` へ渡す。Seed が import できない場合や既定規則を読めない場合は、手書き表へ
フォールバックせず終了コード 77 で終了する。

`--rules PATH` は単体試験用に規則 JSON を明示するためだけのオプションで、既定経路では使わない。

## CLI

```sh
printf 'fn f(x:u32)->u32{return 1+x*2}' | .venv/bin/python -m tooling.cli check
printf 'fn f(x:u32)->u32{return 1+x*2}' | .venv/bin/python -m tooling.cli format
printf 'fn f(x:u32)->u32{return x*true}' | .venv/bin/python -m tooling.cli lint
```

| サブコマンド | stdin（UTF-8） | stdout |
|---|---|---|
| `check` | ソース全体 | `frontend.analyze` の結果を JSON 1行で出力（`tokens`/`ir`/`diagnostics` と追加の lossless 情報）。`--reverse` で本体処理順を逆転。 |
| `format` | ソース全体 | 整形結果をそのまま出力。構文エラー時は原文と同一バイト列。 |
| `lint` | ソース全体 | 診断の JSON 配列のみ。 |

終了コード: 0 成功（ソースに診断があっても解析自体が成功なら 0）、1 不正な UTF-8 入力や規則読込失敗、
77 Seed 未整備。ログやエラーは stderr のみに出す。

## LSP

```sh
.venv/bin/python -m tooling.lsp
```

stdio 上の JSON-RPC 2.0、`Content-Length` ヘッダ（バイト長）で通信する。stdout には応答と
`textDocument/publishDiagnostics` 通知だけを書き、ログは stderr に出す。

### 対応メッセージ

- リクエスト: `initialize`（`positionEncoding: "utf-16"`、`textDocumentSync.change = 2`、`hoverProvider`、`documentFormattingProvider`）、`shutdown`（結果 `null`）、`textDocument/hover`、`textDocument/formatting`
- 通知: `initialized`、`exit`（shutdown 後は終了コード 0、shutdown なしは 1）、`textDocument/didOpen`、`textDocument/didChange`（全文置換と `range` 付き増分編集の両方、1通知内の複数 change は順に適用）、`textDocument/didClose`
- 未知のリクエストは JSON-RPC `-32601`、未知の通知は無視。

### 診断

`didOpen` / `didChange` のたびに `publishDiagnostics` を送る。`code` は `E0001`〜`E0006` / `W0001`、
`severity` は error=1、warning=2、`source` は `"fool"`、`range` は LSP の行・UTF-16 文字位置、
`data` に元の UTF-8 バイト `start`/`end` と `args` を持つ。CLI と同じコード・重大度・範囲を使う。
文書版 `version` は解析時の値を通知へ載せ、古い `version` の `didChange` は適用も通知もせず無視する。
`E0006` は式の深さが `frontend.MAX_EXPR_DEPTH`（1024）を超えたことを示す error で、範囲は関数本体の
式全体、`data.args` は `["1024"]`。CLI の `check` / `lint` も同じ診断を JSON で返す。

### 位置変換

解析結果は UTF-8 バイト半開区間。LSP 境界では行（`\n`、`\r\n`、`\r`）と UTF-16 コード単位へ変換する。
絵文字は Python では1コードポイント、UTF-8 では4バイト、UTF-16 では2単位なので、
`/*😀*/` の後のエラーでも CLI のバイト位置と LSP の文字位置を正しく相互変換する。
`didChange` の `range` は UTF-16 位置から Python 文字列の添字へ戻して編集する。

### hover

`token_types` を使い、カーソル直下の式トークン・演算子・括弧の型を
`{"contents":{"kind":"markdown","value":"u32"}}`（または `"bool"`）とトークン範囲で返す。
`x*2` の `*` は `u32`。型が確定しない `x*true` の `*` は `null`、`true` は `"bool"`。
対象外の位置や未オープン文書は `null`。

### formatting

`format_source` の結果が現在の文書と異なれば、全文範囲の `TextEdit` 1件で `newText` を返す。
既に正規形なら空配列 `[]`（2回目の変更ゼロ）。構文エラー時と `E0006`（深さ上限超過）時は
`format_source` が原文を返すため編集も `[]`。型エラーだけの文書は整形する。

### 制限

- v1 の一引数・呼出しなし部分集合のみ。複数ファイルのワークスペース管理、補完、定義ジャンプ、`rangeFormatting` は未実装。
- hover は式トークンの型のみ。関数名のシグネチャや引数名の説明は返さない。
- 規則はサーバ起動時に一度読み込む。起動後の規則ファイル変更は反映しない。
- 式の深さ上限は `frontend.MAX_EXPR_DEPTH = 1024`。深い式でも解析・整形・CLI・LSP は再帰上限で
  落ちず、上限超過は `E0006` を返す。`E0006` の文書は hover 用の型を確定せず、整形は非破壊。

#### 深い入力の実測記録

Python 3.13.18（`sys.getrecursionlimit() == 1000`、変更なし）で、既定規則の
`fn f(x:u32)->u32{return <式>}` を実結合した実測例。CLI は各サブプロセスの起動を含む経過時間、
LSP は実 stdio サーバへ `didOpen` を送って `publishDiagnostics` を受けるまでと、
`textDocument/formatting` の応答までの経過時間。環境依存の参考値であり、テストの合否条件にはしない。

| 式 | CLI `check` / `format` / `lint` | LSP open→publish / formatting | 診断・編集 |
|---|---:|---:|---|
| `'+'.join(['x']*498)` | 133 / 131 / 135 ms | 4 / 5 ms | 診断なし、全文編集1件 |
| `'('*496+'x'+')'*496` | 121 / 128 / 125 ms | 2 / 3 ms | 診断なし、全文編集1件 |
| `'+'.join(['x']*1025)` | 122 / 121 / 125 ms | 4 / 7 ms | `E0006`、LSP の編集は `[]` |
| `'('*1024+'x'+')'*1024` | 128 / 125 / 119 ms | 3 / 4 ms | `E0006`、LSP の編集は `[]` |
| `'+'.join(['x']*30000)` | 225 / 307 / 221 ms | 98 / 186 ms | `E0006`、原文を保持 |
| `'('*100000+'x'+')'*100000` | 403 / 588 / 371 ms | 301 / 503 ms | `E0006`、原文を保持 |

いずれも CLI は終了コード0・stderr 空、LSP はサーバが生存したまま応答し、stderr への例外出力は
なかった。30,000項・100,000段の `check` 出力は約1.1 MB・約3.5 MB（木は1024段で打ち切り）。

## ファイル

| ファイル | 役割 |
|---|---|
| `cli.py` | `python -m tooling.cli`。 |
| `lsp.py` | `python -m tooling.lsp`。JSON-RPC フレーミング、文書管理、診断・hover・整形。 |
| `lsp_positions.py` | UTF-8 バイト ↔ Python 添字 ↔ LSP UTF-16 位置、増分編集の適用。 |
| `rules_loader.py` | 既定規則は `seed.api.load_rules()` のみ。環境未整備は `RulesUnavailable`。 |
| `tests/test_cli.py` | 実プロセス CLI 試験。既定規則の実結合、--rules フィクスチャとの一致、終了コード 77。 |
| `tests/test_positions.py` | 絵文字・日本語・CRLF・UTF-16 範囲編集の単体試験。 |
| `tests/test_lsp.py` | 実 stdio の LSP クライアント＝サーバ試験。initialize/didOpen/hover/formatting/増分 didChange/診断更新/stale version/shutdown/exit、CLI との範囲一致、絵文字後の UTF-16 編集。 |
| `tests/test_depth_limits.py` | 深い式の実結合回帰。CLI の check/format/lint と実 stdio LSP の didOpen/hover/formatting/didChange で約500段の2例を受理し、上限超過は `E0006` として診断・非破壊整形・旧診断解消を確認。 |

## 試験

```sh
cd fool
.venv/bin/python -m unittest discover -s tooling/tests -t . -v
```

結果（2026-12-23、この環境）: `Ran 29 tests ... OK`。独立 QA の `cli` と `lsp` スイートも全件 PASS。
