# v0 で書いた次版の式コンパイラ

`bootstrap.compiler_source()` は [規則](../language/v1.fool)、[字句](lexer.fool)、[構文と型](parser.fool)、[Wasm 出力](wasm.fool)、[モジュール結合](module.fool)、[ドライバ](driver.fool) をこの順に連結する。
`bootstrap.compiler()` は C₀ でこのソースを Wasm にする。
次に [Node ホスト](host.mjs) がその Wasm をロードし、入力ソースを UTF-8 の1バイトにつき1語で渡す。
ホストは CPU フロントエンドや独立の出力器を呼ばない。

Draft 10 では、コンパイル全体を [driver.fool](driver.fool) が行い、[host10.mjs](host10.mjs) が ABI（[docs/DRAFT10-ABI.md](../docs/DRAFT10-ABI.md)）経由で呼ぶ。Draft 11 の host10 と Stage 経路は ABI v2（[docs/DRAFT11-ABI.md](../docs/DRAFT11-ABI.md)）に移った。この文書の「Draft 11 の ABI v2・高水位・配布物」と「Stage1/2/3 再現ランナー」の記述を新経路の基準とし、それより前の `host.mjs` と `bootstrap.run` の記述は旧経路（Draft 09 まで）の比較用である。

## Draft 11 の ABI v2・高水位・配布物

コンパイラの通常入口は `compile_v2(input_ptr, input_len, workspace_ptr, capacity, scratch_ptr, scratch_len)` と `scratch_required(input_len)`。正本は [docs/DRAFT11-ABI.md](../docs/DRAFT11-ABI.md)、共有契約は [spec/CONTRACT.md](../spec/CONTRACT.md) の Draft 11 節。`MAX_SOURCE_BYTES = 4,194,304`、上限内では `workspace_required(L) = 96 + 24L` と `scratch_required(L) = 672 + 386L`、上限超過は両方 `0xffffffff`。旧 `compile` v1 は既存ホストの互換用に残すが、通常の host10 は v2 だけを使う。

`host10.mjs` は入力を `[0, L)`、ワークスペースを8バイト整列した `align8(L)` から、scratch をその直後から置く。入力を書き換えず、呼び出し前に必要なページだけを高水位まで成長させる。同じインスタンスの後続ケースが既存ページに収まるなら `memory.grow` しない。呼び出し中に線形メモリが増えれば失敗として扱う。各呼び出しは scratch を初期化し、呼び出し側の汚れたデータを前提にしない。`abi.py` はソース・ヘッダ・Wasm を解釈しない薄い Python ラッパー。旧 `host.mjs` は文書モードの probe にだけ残し、失敗時のフォールバックにしない。

```sh
# ソースをコンパイルして実行（ランチャー名はリポジトリ内では host10.mjs）
node bootstrap/host10.mjs --wasm /path/to/compiler.wasm --source hello.fool --out hello.wasm
node -e 'const m=new WebAssembly.Instance(new WebAssembly.Module(require("node:fs").readFileSync("hello.wasm"))).exports; console.log(m.hello(41))'
# テスト定義（実測件数は実行ログと docs/STATUS.md）
python -m unittest -v bootstrap.tests.test_draft11_abi bootstrap.tests.test_host10 bootstrap.tests.test_stage
python -m unittest -v bootstrap.tests.test_purity
```

### 配布物を一つのコマンドで作る

リポジトリのルートで、開発環境の Python・C0 ビルド・Node を使う。出力先はリポジトリ外の存在しないか空のディレクトリでなければ拒否する。

```sh
.venv/bin/python -m bootstrap.dist --out /tmp/fool-dist-draft11
.venv/bin/python bootstrap/tests/test_distribution.py -v
```

配布物は Stage2 `compiler.wasm`（ABI v2）、同梱 S `compiler.fool`、最小ランチャー `launcher.mjs`、利用手順 `README.md`、`manifest.json`、`SHA256SUMS` の6ファイル。ビルド中に Stage2 が S を再コンパイルし Stage2=Stage3 の生バイト一致を確かめ、未見の小プログラムをコンパイル・実行する。各 Stage のサイズとハッシュは manifest が正本で、ここでは固定期待値にしない。利用側は配布物だけを別ディレクトリへコピーし、Node で以下を実行できる。

```sh
cd /tmp/fool-dist-draft11
node launcher.mjs --wasm compiler.wasm --source hello.fool --out hello.wasm
node launcher.mjs --wasm compiler.wasm --source compiler.fool --out rebuilt.wasm
cmp compiler.wasm rebuilt.wasm && echo 'Stage2 == Stage3: identical bytes'
shasum -a 256 -c SHA256SUMS   # sha256sum -c SHA256SUMS でもよい
```

配布物の利用と自己再構築に Python・MoonBit・旧ホスト・ネットワークは要らない。`test_distribution.py` は 11 件で、別ディレクトリの Node だけの再構築、未見実行、1 インスタンスの混合ケース、欠損・破損・ハッシュ不一致・開発ツリー参照を拒否する負の対照を検査する。CI は配布物を `fool-dist-draft11` の Actions 成果物としてアップロードする。取得方法は Actions の当該 Run の成果物から。実効結果と未達は [docs/STATUS.md](../docs/STATUS.md)。

Draft 11 のローカル確認では、配布テスト **11 tests OK**、独立 QA の空ディレクトリ再構築も Stage2 と Stage3 が **85,233 bytes** の生バイト一致。全群の最終検証と CI の実行は lead が行い、成功状態は [docs/STATUS.md](../docs/STATUS.md) の実行節を参照する。

| 処理 | v0 が決めるもの | ホストに残るもの |
|---|---|---|
| 字句 | 所有位置、終端、種別、記号 | 出力のない位置を除き、各列をメモリに配置する。 |
| 構文 | 宣言境界、仮引数、式、型、最初の失敗位置 | 複数宣言を分割し、宣言間の重複名を検査する。 |
| 木 | 深さ、左右の親候補、後置順の次位置、意味 ID | 各位置を呼び出し、深さと親の列を用意する。Python が後置列から比較用 IR を組み立てる。 |
| Wasm | 命令、即値、セクション長、公開名、モジュール各バイト | 領域を確保し、結果を連結し、Node で検証して関数を実行する。 |

Draft 12 では `bootstrap.run(cases, rules=None)` は C0 で作った Stage1 コンパイラを `bootstrap.abi`（`host10.mjs`）経由の ABI v2 で呼び、`binary`（bytes）、`status`、`error`/`error_name`/`position`、必要なら `values` を返す。旧ホストの `tokens`・`ir`・`post` が必要な比較は `bootstrap.run_legacy`、`document=True` の独立宣言契約は `bootstrap.run_document` を明示的に使う（[docs/DRAFT12-ABI.md](../docs/DRAFT12-ABI.md)）。上の表は旧ホスト（Draft 10 の比較用経路）の分担であり、通常の単一モジュール経路は Draft 11 以降 host10 + ABI v2 である。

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
`language/v1.fool` + `lexer.fool` + `parser.fool` + `wasm.fool` + `module.fool` + `driver.fool`）から
三つの段を再現し、コマンド・ハッシュ・ホスト依存・最初の失敗・個別判定を保存する。

- Stage1 = C0(S): Seed C0 が S を Wasm にコンパイルする。
- Stage2 = Stage1(S): Stage1 の Wasm に同じ S を入力する。
- Stage3 = Stage2(S): Stage2 の Wasm に同じ S を入力する。

Stage2/3 の単一モジュール成果物は、前段の Wasm を最小ランチャー
[host10.mjs](host10.mjs)（Python からは [abi.py](abi.py)）の stdin JSON に渡して生成する。
ホストは UTF-8 バイト列の受け渡し、入力・workspace・scratch の確保、`compile_v2` の起動、
status・ヘッダ・出力の転送、エラー表示だけを行い、トークン・構文木・演算子・
Wasm 命令を解釈しない。CPU フロントエンドや入れ子 IR は入力に使わない。

旧 [host.mjs](host.mjs) は文書モード（宣言ごとに独立したモジュールを作る既知の制約）の
probe にだけ使い、Stage 成果物には使わない。probe は S が `driver.fool` を含む現在も
`meaning_of` の `for row in 0..op_rows()`（error 3、byte 1131）で停止するが、
単一モジュール経路の成否には影響しない。Stage2/3 の単一モジュール生成と Stage1 smoke は
すべて host10.mjs を通る。

### 実行

リポジトリのルートから実行する。

```sh
python3 -m bootstrap.stage                      # 新しい一時ディレクトリに出力
python3 -m bootstrap.stage --out /tmp/fool-stage-run1
python3 -m bootstrap.stage --json               # manifest.json を標準出力へ
python3 bootstrap/tests/test_stage.py -v        # ランナーの回帰試験（定義 28 件）
```

- `--out` はリポジトリ外の、存在しないか空のディレクトリでなければならない。
  リポジトリ内や空でないディレクトリを指定すると拒否する。省略時は
  `tempfile.mkdtemp(prefix="fool-stage-")` で一時ディレクトリを作る。
- 出力先には `stage1/`、`stage2/`、`stage3/` を別々の空ディレクトリとして作り、
  各段の成果物はその中にだけ書く。追跡済みの `logs/` 等は変更しない。
  `launcher/` には `host10.mjs` のコピーだけを置き、新 ABI の呼び出しはすべてこのコピーを使う。
- `manifest.json`（機械可読）と `report.md`（人が読む要約）を出力先直下に保存する。
- 終了コードは、0 が全判定 ok（`overall_status=success`）、1 が未達または失敗、
  2 が引数・環境エラーである。`not_run` や検証未実行を成功には含めない。

### 出力の構造

| パス | 内容 |
|---|---|
| `manifest.json` | schema `fool-stage-manifest/2`。S・規則・部品・ホスト依存のハッシュ、各段のコマンドと試行、成果物、最初の失敗、Stage2/3 比較、4つの個別判定。 |
| `report.md` | 上記の日本語要約。 |
| `launcher/host10.mjs` | ABI v2 用ランチャーの隔離コピー（このディレクトリにはこれだけ）。 |
| `stage1/stage1.wasm` | Stage1 の成果物。 |
| `stage2/stage2.wasm` | Stage2 の単一コンパイラ Wasm（ABI v2 経由で生成）。 |
| `stage3/stage3.wasm` | Stage3 の単一コンパイラ Wasm（ABI v2 経由で生成、Stage2 と生バイト一致が `fixed_point`）。 |
| `stage2/partial_document/*.wasm` | 旧 host の文書モードで失敗前に得られた宣言単体のモジュール（現在 `op_rows`・`op_at`）。 |

各段の記録には、実際の実行コマンド（Stage1 は C0 実行ファイルと S を argv[1] で
渡す形、Stage2/3 は文書 probe が `node bootstrap/host.mjs`、単一モジュールが
`node bootstrap/host10.mjs` に Wasm と S を stdin で渡す形）、
S・規則・`lexer.fool`・`parser.fool`・`wasm.fool`・`module.fool`・`driver.fool` の sha256、
Node・`wasm-validate`・MoonBit・Python の版、`host.mjs`・`host10.mjs`・`abi.py`・
隔離コピー・C0 実行ファイルの sha256 を残す。

### 個別判定（全条件成功時だけ `self_hosted=true`）

| 判定 | 内容 |
|---|---|
| `fixed_point` | Stage2 と Stage3 の生バイトが一致する。 |
| `seed_free` | Stage2/3 の単一モジュール成果物が host10.mjs 経由で生成され、その間 C0/MoonBit を呼んでいない（Stage1 の C0 呼び出し回数と、Stage2/3 生成中の増分 0 を記録）。 |
| `semantic_host_free` | host10.mjs と abi.py の import/依存を静的に検査し（host10 は `node:fs` のみ、旧 host.mjs 参照なし）、`launcher/host10.mjs` だけの隔離ディレクトリで smoke のコンパイルと Node 実行が成功する。 |
| `stage_conformance` | Stage1/2/3 の各成果物が固定の適合試験（smoke、未見の算術・ループ・分岐・前方呼び出し・バッファ、エラー種別 1..7 の拒否）を新 ABI で通す。 |

`overall_status` は段の失敗（`failed_at_stage1/2/3`）、`stage2_stage3_mismatch`、
`validation_failed` / `validation_incomplete` の後、`stage_conformance_failed`、
`seed_free_failed`、`semantic_host_free_failed`（未確認は各 `*_incomplete`）を順に判定し、
すべて通った場合だけ `success` になる。`self_hosted` は `overall_status=success` かつ
4判定すべて `ok` のときだけ `true` である。

### 現在の実測

Draft 11 の manifest は `python -m bootstrap.stage --out <空ディレクトリ> --json` で作り、各段の `bytes`・`sha256`・`wasm_validate`、Stage2/3 比較、4つの個別判定を読む。S・Stage のサイズとハッシュは実装の進行で変わるため、ここに固定しない。実際に取得した値・実行環境・未達は [docs/STATUS.md](../docs/STATUS.md) に記録する。Draft 10 の Stage 記録はその過去節に残した。

## Draft 10 の実測（過去）

当時は Stage1 55,677 bytes、Stage2/Stage3 84,109 bytes で生バイト一致、S 317,158 bytes、4判定すべて `ok` だった。旧 Stage2/3 は Draft 10 の `compile` v1 で生成されていた。現在の Stage と比較する固定期待値には使わない。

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
`[u32]` 引数、`len(s)`、`s[i]` の境界検査と trap を追加した。C0/seed は変更しない（Draft 09 時点。Draft 10 で汎用メモリプリミティブを追加した）。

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
  `module.fool` の `link_size`/`link_byte` を使う。従来の `runSingle`/`runMulti` は変更しない。（Draft 09 時点の記述。Draft 10 では型判定とコード生成を [driver.fool](driver.fool) が行う。）
- 検証: `python3 bootstrap/tests/test_ops.py -v`（30件）が正常例・拒否例・境界値・trap を
  `wasm-validate` と Node 実行で検査する。`language/v1.fool` 全体を単一モジュールとしてコンパイルし、
  `mul32` を固定例+乱数200組（計369組）で Python の `(a*b) & 0xFFFFFFFF` と照合する。
- 統合上の注意: B の `let_slot`/`binding_pos`/`local_count` とは番号付け・エラーコード7を合わせたが、
  D の `runD` はスコープ解決をホスト JS で行うため、B 統合時は B の v0 束縛関数へ置き換える。
  `runD` の呼び出しグラフ検査は JS 側にあり、C の `calls_error` と重複する。`test_stage.py` の
  ディレクトリ期待は document 失敗時の `partial_document` を成功時に許容していない（F 側の更新対象）。
