# v0 で書いた次版の式コンパイラ

`bootstrap.compiler_source()` は [規則](../language/v1.fool)、[字句](lexer.fool)、[構文と型](parser.fool)、[Wasm 出力](wasm.fool) をこの順に連結する。
`bootstrap.compiler()` は C₀ でこのソースを Wasm にする。
次に [Node ホスト](host.mjs) がその Wasm をロードし、入力ソースを UTF-8 の1バイトにつき1語で渡す。
ホストは CPU フロントエンドや独立の出力器を呼ばない。

| 処理 | v0 が決めるもの | ホストに残るもの |
|---|---|---|
| 字句 | 所有位置、終端、種別、記号 | 出力のない位置を除き、各列をメモリに配置する。 |
| 構文 | 宣言境界、仮引数、式、型、最初の失敗位置 | 複数宣言を分割し、宣言間の重複名を検査する。 |
| 木 | 深さ、左右の親候補、後置順の次位置、意味 ID | 各位置を呼び出し、深さと親の列を用意する。Python が後置列から比較用 IR を組み立てる。 |
| Wasm | 命令、即値、セクション長、公開名、モジュール各バイト | 領域を確保し、結果を連結し、Node で検証して関数を実行する。 |

`bootstrap.run(cases, rules=None)` の `cases` は `source` と `xs` を持つ辞書の列である。
一引数では `xs: [3, 2147483648]`、引数なしでは `xs: [[]]`、二引数では `xs: [[3, 5]]` とする。
成功時は `tokens`、`ir`、`binary`（bytes）、`values` を返す。
失敗時の `error` は 1 構文、2 型、3 名前解決、4 整数範囲、5 重複、6 制御フロー、7 読み取り専用への代入で、`position` は先頭からの UTF-8 バイト位置である。
`document: True` では成功した宣言を `modules` に記録し、最初の失敗で停止する。

現在の対象は `fn`（単一・複数宣言）、0〜120個の u32/bool 引数と `[u32]` 引数、`return`、`if`/`else`、有界 `for i in a..b`、`let`/代入、十進 u32、括弧、`+`・`*`、`<<`・`>>`・`&`、比較、`len(s)`、`s[i]`、関数呼び出しである。
多引数は移植用の拡張であり、共有 IR の一引数試験と区別する。
長さなどの可変整数に固定5バイトの LEB 表現を使う箇所があるため、別実装の生成物との比較はバイト列の一致ではなく、WABT 検証と実行結果で行う。

512重の括弧で `x` を囲むと、式は1,025トークンとなる。
閉じ波括弧まで深さを個別に求めるループは `1026 × 1025 / 2 = 525825` 回反復する。
これはループ境界から求めた値であり、時間の測定値ではない。
親探索は別に各ノードで左右を再走査するため、式全体では最悪二次になる。

```sh
python -m unittest -v test_integration.Bootstrap
```

[I04](../logs/integration.log) が成功するのは、先頭宣言の検証と次の失敗位置が再現できたという意味である。
自己入力に対して C₀ が実装済みの `if` を次版はまだ読めない。
式だけを処理する次版は、前版の全機能を含む上位互換版ではない。

## Stage1/2/3 再現ランナー

[stage.py](stage.py) は同じ処理系ソース S（`bootstrap.compiler_source()`、既定は
`language/v1.fool` + `lexer.fool` + `parser.fool` + `wasm.fool`）から三つの段を
再現し、コマンド・ハッシュ・ホスト依存・最初の失敗を保存する。

- Stage1 = C0(S): Seed C0 が S を Wasm にコンパイルする。
- Stage2 = Stage1(S): Stage1 の Wasm に同じ S を入力する。
- Stage3 = Stage2(S): Stage2 の Wasm に同じ S を入力する。

Stage1 以外は前段の Wasm を既存の [host.mjs](host.mjs) の stdin JSON に直接渡す。
CPU フロントエンドや入れ子 IR を入力には使わない。ホストは分割・重複検査・
列配置・メモリ管理・走査の調停だけを行い、言語処理は Wasm の export が行う。

### 実行

リポジトリのルートから実行する。

```sh
python3 -m bootstrap.stage                      # 新しい一時ディレクトリに出力
python3 -m bootstrap.stage --out /tmp/fool-stage-run1
python3 -m bootstrap.stage --json               # manifest.json を標準出力へ
python3 bootstrap/tests/test_stage.py -v        # ランナーの回帰試験（5件）
```

- `--out` はリポジトリ外の、存在しないか空のディレクトリでなければならない。
  リポジトリ内や空でないディレクトリを指定すると拒否する。省略時は
  `tempfile.mkdtemp(prefix="fool-stage-")` で一時ディレクトリを作る。
- 出力先には `stage1/`、`stage2/`、`stage3/` を別々の空ディレクトリとして作り、
  各段の成果物はその中にだけ書く。追跡済みの `logs/` 等は変更しない。
- `manifest.json`（機械可読）と `report.md`（人が読む要約）を出力先直下に保存する。
- 終了コードは、0 が Stage1/2/3 すべて成功・Stage2 と Stage3 の生バイト一致・
  `wasm-validate` 成功、1 が未達または失敗、2 が引数・環境エラーである。
  `not_run` や検証未実行を成功には含めない。

### 出力の構造

| パス | 内容 |
|---|---|
| `manifest.json` | schema `fool-stage-manifest/1`。S・規則・部品・ホスト依存のハッシュ、各段のコマンドと試行、成果物、最初の失敗、Stage2/3 比較。 |
| `report.md` | 上記の日本語要約。 |
| `stage1/stage1.wasm` | Stage1 の成果物。 |
| `stage2/stage2.wasm` | Stage2 の単一コンパイラ Wasm（現在は生成成功）。 |
| `stage3/stage3.wasm` | Stage3 の単一コンパイラ Wasm（現在は生成成功、Stage2 と生バイト一致）。 |
| `stage2/partial_document/*.wasm` | Stage2 の文書モードで失敗前に得られた宣言単体のモジュール（現在 `op_rows`・`op_at`）。 |

各段の記録には、実際の実行コマンド（Stage1 は C0 実行ファイルと S を argv[1] で
渡す形、Stage2/3 は `node bootstrap/host.mjs` に Wasm と S を stdin で渡す形）、
S・規則・`lexer.fool`・`parser.fool`・`wasm.fool` の sha256、Node・
`wasm-validate`・MoonBit・Python の版、`host.mjs` と C0 実行ファイルの sha256 を残す。

### 現在の実測（Draft 09 D 時点: Stage2/3 成功）

`python3 -m bootstrap.stage` の実測は次の通りである（終了コード 0）。

| 段 | 状態 | 実測 |
|---|---|---|
| Stage1 = C0(S) | 成功 | `stage1/stage1.wasm` 20,267 bytes、sha256 `3e46d555679aeea692fb86596e9e6bf9a20cafdf5573319f62845221550ddccd`、`wasm-validate` 成功。スモーク入力 `fn f(x: u32) -> u32 { return x + 1 }`、x=3 → 4。 |
| Stage2 = Stage1(S) | 成功 | 単一モジュール経路: `stage2/stage2.wasm` 29,910 bytes、sha256 `5ef455c0cf1797192ab0f1b6afec815e6e45a2d17f834803f33434061cacae4c`、`wasm-validate` 成功、スモーク x=3 → 4。 |
| Stage3 = Stage2(S) | 成功 | `stage3/stage3.wasm` 29,910 bytes、sha256 `5ef455c0cf1797192ab0f1b6afec815e6e45a2d17f834803f33434061cacae4c`、`wasm-validate` 成功。 |
| Stage2/3 比較 | 一致 | 29,910 bytes、生バイト一致（`first_byte_mismatch` は `null`）。 |

S は 52,842 bytes（sha256 `c569cf4f9584311585c655d38b9b9dd0f9ddf196502be9e0e821f58d4fa0a0ea`）。
Stage2 の文書モード（宣言を分割して個別にコンパイルする経路）は `op_rows`・`op_at` を生成した後、
`meaning_of` 内の `for row in 0..op_rows()` で error=3（名前解決）、byte 1131 で停止する。
文書モードは宣言ごとに独立したモジュールを作るため、他宣言の関数 `op_rows` は未定義になる。
Stage3 に渡す成果物は単一モジュール経路の出力であり、そちらは S 全体をコンパイルして成功する。
`self_hosted` は `true`。

## Draft 09 C 統合: 複数宣言・呼び出し・単一モジュール

A の制御フロー（`37eaff6`）の上に、複数宣言を1つの Wasm モジュールへ結合する経路を
統合した。設計・export 一覧・統合内容・残る境界は
[Draft09 C 設計メモ](../docs/DRAFT09-C-MULTI.md) を参照。

- `bootstrap/module.fool` を S の末尾に追加（`rules + lexer + parser + wasm + module`）。
  宣言表、関数名重複・予約名 `memory`・未定義呼び出し・引数個数不一致・
  直接/相互/間接再帰（error 6）の検査、呼び出し式のレベル射影、`call` 命令、
  type/function/memory/export/code の単一モジュール結合を提供する。
- `bootstrap/parser.fool` の `check_expr` / `expr_end` は `callee(...)` を1つの葉として
  括弧内を飛ばす（引数はホストが射影レベルとして検査する）。
- `bootstrap/host.mjs` は A の単一関数経路（1宣言・呼び出し無し）をそのまま残し、
  複数宣言または呼び出し構文がある場合だけ、宣言スライスごとに A の
  flow/types/emitBlock を適用し、C の linker で全関数と `memory` を export する。
- `python3 -m unittest bootstrap.tests.test_control bootstrap.tests.test_multi` で
  A の制御フロー 27 件と C の複数宣言・呼び出し 25 件を検査する。
- C 統合時点では Stage2 が document / single_module とも **byte 1117 の
  `for row in 0..op_rows()`** で停止していた（byte 592 の宣言境界と byte 632 の `if` は通過）。
  D 統合後は下記のとおり Stage2/3 が成功する。

## Draft 09 D 統合: シフト・ビット演算・有界 for・読み取り専用バッファ

D は A/C の上に、`<<`・`>>`・`&`、有界 `for i in a..b`、`let`/代入/スコープ、
`[u32]` 引数、`len(s)`、`s[i]` の境界検査と trap を追加した。C0/seed は変更しない。

- 字句・記号: `<<`=19、`>>`=20、`&`=38、`len`=21、`..`=22。`&` は i32.and、`<<` は i32.shl、
  `>>` は i32.shr_u（u32 の論理右シフト）。シフト量は Wasm の定義どおり下位5ビットを使う。
  意味 ID は 11=Shl、12=Shr、13=And。優先順位は比較 5 < `&` 6 < `<<`/`>>` 8 < `+` 10 < `*` 20
  （表の `+`/`*` は従来どおり規則表から読む）。すべて左結合。
- 式: `len ( name )` と `name [ expr ]` を原子として扱う。`s[i]` は添字式を一度だけ評価して
  一時 local に保存し、`i >= len(s)` なら `unreachable` で trap、そうでなければ
  `ptr + 4*i` から `i32.load align=2 offset=0` で読む。バッファは読み取り専用で書き込み命令を生成しない。
- `[u32]` 引数は Wasm では i32 ポインタ、i32 要素数の2スロット。`host.mjs` の `xs` では
  バッファ引数を u32 配列で渡す（例: `fn sum(s: [u32]) -> u32` に `xs: [[[1,2,3]]]`）。
  複数宣言・呼び出しでは `{"fn": "sum", "args": [[1,2,3]]}` も使える。ホストは生成モジュールの
  `memory` に値を書き込み、1ページを超える場合は `memory.grow` する。
- `for i in a..b`: 開始式・上限式を左から右に一度だけ評価し、上限を隠し local に保存する。
  `a >= b` なら0回、それ以外は `i=a..b-1` を昇順に実行する。`i` は本体ブロックの読み取り専用束縛で、
  代入は error 7、本体外参照は error 3、本体直下の同名 `let` は error 5。外側の同名束縛は
  本体でシャドウされ、本体終了後に復元される。`b <= 2^32-1` なので終了時に折り返さない。
- `let name: type = expr` と `name = expr`: ローカルは引数スロットの後ろにソース評価順で割り当てる
  （`let` は初期化式の後、`for` は iv→終端 temp、`s[i]` は添字式の後に temp）。
  ブロックスコープは関数本体・`if`/`else`・`for` 本体。引数と `for` 変数は読み取り専用（代入は error 7）。
  同一ブロックの同名 `let` は error 5、外側ブロックの名前はシャドウ可能。ローカル `[u32]` は拒否する。
- 実装配置: `bootstrap/parser.fool` の `ext_*`（`is_extended` で従来入力と分離し、再帰なしの反復走査で
  構文検査）、`bootstrap/wasm.fool` の `ins_size`/`ins_byte` 拡張、`bootstrap/host.mjs` の `runD`。
  `runD` は単一宣言・複数宣言・呼び出し混在を同じ経路で扱い、型判定は v0 の `prec_of`/`dir_of`/
  `node_tag_r`/`meaning`/`op_side`/`op_type`/`ins_byte`、モジュール結合は C の
  `module.fool` の `link_size`/`link_byte` を使う。従来の `runSingle`/`runMulti` は変更しない。
- 検証: `python3 bootstrap/tests/test_ops.py -v`（30件）が正常例・拒否例・境界値・trap を
  `wasm-validate` と Node 実行で検査する。`language/v1.fool` 全体を単一モジュールとしてコンパイルし、
  `mul32` を固定例+乱数200組（計369組）で Python の `(a*b) & 0xFFFFFFFF` と照合する。
- 統合上の注意: B の `let_slot`/`binding_pos`/`local_count` とは番号付け・エラーコード7を合わせたが、
  D の `runD` はスコープ解決をホスト JS で行うため、B 統合時は B の v0 束縛関数へ置き換える。
  `runD` の呼び出しグラフ検査は JS 側にあり、C の `calls_error` と重複する。`test_stage.py` の
  ディレクトリ期待は document 失敗時の `partial_document` を成功時に許容していない（F 側の更新対象）。
