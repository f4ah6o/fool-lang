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
失敗時の `error` は 1 構文、2 型、3 名前解決、4 整数範囲、5 重複で、`position` は先頭からの UTF-8 バイト位置である。
`document: True` では成功した宣言を `modules` に記録し、最初の失敗で停止する。

現在の対象は `fn`、0〜120個の u32 引数、単一の `return`、十進 u32、引数参照、括弧、`+` と `*` である。
多引数は移植用の拡張であり、共有 IR の一引数試験と区別する。
長さなどの可変整数に固定5バイトの LEB 表現を使う箇所があるため、別実装の生成物との比較はバイト列の一致ではなく、WABT 検証と実行結果で行う。
複数関数は個別モジュールであり、相互参照、制御構文、局所代入、バッファ操作はまだ読めない。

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
| `stage2/stage2.wasm` | Stage2 の単一コンパイラ Wasm。現在は失敗するため存在しない。 |
| `stage3/stage3.wasm` | Stage3 の単一コンパイラ Wasm。現在は未実行のため存在しない。 |
| `stage2/partial_document/op_rows.wasm` | Stage2 の文書モードで失敗前に得られた宣言単体のモジュール（現在 `op_rows` のみ）。 |

各段の記録には、実際の実行コマンド（Stage1 は C0 実行ファイルと S を argv[1] で
渡す形、Stage2/3 は `node bootstrap/host.mjs` に Wasm と S を stdin で渡す形）、
S・規則・`lexer.fool`・`parser.fool`・`wasm.fool` の sha256、Node・
`wasm-validate`・MoonBit・Python の版、`host.mjs` と C0 実行ファイルの sha256 を残す。

### 現在の実測（Stage2/3 未達）

`python3 -m bootstrap.stage` の実測は次の通りである（終了コード 1）。

| 段 | 状態 | 実測 |
|---|---|---|
| Stage1 = C0(S) | 成功 | `stage1/stage1.wasm` 5,596 bytes、sha256 `79e6dee8356dfa06db746e9e6b517d8b7ec902f152c01d15f9e42eb04c2f3616`、`wasm-validate` 成功。スモーク入力 `fn f(x: u32) -> u32 { return x + 1 }`、x=3 → 4。 |
| Stage2 = Stage1(S) | 失敗 | 文書モード: `op_rows` を 60 bytes の Wasm にした後、error=1（構文）、**byte 632**（S 18行目・3列目、`op_at` 内の `if col == 0 {` の `if`）で停止。単一モジュール経路: error=1、byte 592（17行目先頭の次の宣言 `fn op_at`）で停止。Stage2 の成果物は無い。 |
| Stage3 = Stage2(S) | 未実行 | Stage2 の成果物が無いため実行しない。`not_run` であり成功ではない。 |
| Stage2/3 比較 | 未実行 | 両方の成果物が必要。`first_byte_mismatch` は `null`。 |

Stage2 は二つの経路を記録する。文書モードはホストが宣言を分割して個別に
コンパイルする経路で、言語機能として最初に足りない `if` の位置（byte 632）を示す。
一方、得られるのは宣言ごとの独立モジュールであり、Stage3 に渡せる単一の
コンパイラ Wasm ではない。Stage2 の成果物として採用するのは単一モジュール経路の
出力だけであり、現在はそちらも byte 592（単一関数パーサが次の宣言を受け付けない）
で停止する。両経路が失敗した場合、`first_failure` には言語機能の最初の不足である
文書モードの byte 632 を記録し、両試行と `partial_modules` を manifest に残す。
Stage2 が成功しても Stage3 が未実行・不一致・検証未完了なら `overall_status` は
`success` にならず、`self_hosted` は `false` のままである。

S の 39 宣言のうち現在の次版が受理するのは `op_rows` と `type_rows` の 2 つだけであり、
自己入力の残りは `if`、`for`、`let`、比較・bool、呼び出し、ビット演算、バッファ、
複数関数のリンクなどの言語拡張を必要とする。これは M1 では実装せず、ランナーは
未達の現状を正直に記録する。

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
- 現在の `python3 -m bootstrap.stage` は Stage2 が document / single_module とも
  **byte 1117 の `for row in 0..op_rows()`** で停止する（byte 592 の宣言境界と
  byte 632 の `if` は通過。document は `op_rows`・`op_at` を生成）。Stage2 成果物は
  無く Stage3 は未実行。`test_stage.py` の旧ハッシュ・旧停止位置固定は F が更新する。
