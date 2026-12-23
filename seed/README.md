# fool Seed C0 と v0 規則 API（共有契約 1.0・担当 B）

実行基点はリポジトリ直下。Python は `.venv/bin/python`（3.13.18）を使う。
MoonBit 0.1.20261126、Node v26.15.1（V8 WebAssembly）、WABT 1.0.42
（`wasm-validate`）を実際に使用した。

## 1. 公開 API

```python
from seed.api import compile_v0, load_rules, evaluate
```

| API | 内容 |
|---|---|
| `compile_v0(source: str) -> bytes` | MoonBit 製 Seed C0 で v0 ソースを Wasm にコンパイル。失敗は `ValueError` で、メッセージ先頭が `byte N: `（UTF-8 バイト開始位置）、続いて理由。成功結果は決定的で不変 `bytes`。 |
| `load_rules(source=None) -> dict` | `source=None` は `language/v1.fool`。同じ C0 でコンパイルし、生成 Wasm の `op_rows`/`op_at`/`type_rows`/`type_at` を Node で実行して `{"ops": [[ASCII,優先順位,方向,意味ID],...], "types": [[意味ID,左,右,結果],...]}` を返す。キーは `ops` と `types` のみ。毎回新しいリストを返す。演算子記号の重複は `ValueError`。 |
| `evaluate(ir, x, source=None) -> int` | 関数一つ（`{"body": 式, ...}` の dict、またはその1要素リスト）の正規化 IR を u32 引数 `x` で参照評価し、2³² を法とする値を返す。各二項ノードは、`source` の規則から C0 で生成した Wasm の export `eval_ref(meaning, a, b)` を呼んで計算する。ホストは木の走査とバッファ確保だけを行い、演算子表や算術規則を持たない。 |
| `rules_source(source=None) -> str` | `source` の解決だけを行う補助（None→既定ファイル、既存パス→そのファイル、その他文字列→v0 ソース文字列）。 |

`source` に既存ファイルパス（`str` または `os.PathLike`）を渡すとその中身を読み、そうでない文字列は v0 ソース本体として扱う。`evaluate` は IR の形・u32 リテラル範囲・引数番号0・型ID（リテラル/引数は u32=1）・意味ID が規則の型表に存在することを検査し、不正なら `ValueError`。Wasm の trap は `seed.WasmTrap`。

既定規則の実行結果:

```python
load_rules() == {
  "ops":   [[43, 10, 0, 1], [42, 20, 0, 2]],
  "types": [[1, 1, 1, 1], [2, 1, 1, 1]],
}
```

## 2. 構成

| パス | 役割 |
|---|---|
| `seed/c0/lexer.mbt` | UTF-8 バイト単位の字句解析。位置はバイト半開区間。`//` 行コメント。 |
| `seed/c0/parser.mbt` | v0 の再帰下降構文解析。最初のエラーを位置と理由で記録。 |
| `seed/c0/ast.mbt` | v0 の AST と型・演算子。 |
| `seed/c0/check.mbt` | 関数名重複、引数重複、直接・間接再帰の検査。 |
| `seed/c0/codegen.mbt` | 型検査と Wasm バイナリ生成、`compile` と `to_hex`。 |
| `seed/c0/cmd/main/main.mbt` | MoonBit ネイティブ実行ファイル。argv[1] のソース、または `--join` 以降のチャンクを連結したソースをコンパイルし、Wasm を hex で標準出力。失敗は `ERR:byte N: ...`。 |
| `seed/api.py` | 契約 API。C0 実行、規則表の抽出、重複記号検査、IR 検査。 |
| `seed/wasm.py` | Node の WebAssembly を呼ぶ実実行ラッパ。`run_calls`/`run_eval`/`run_function`。 |
| `seed/runtime.mjs` | Node 側ランナー。Wasm をインスタンス化し、メモリ初期化、export 呼び出し、IR の反復走査（`eval_ref` 呼び出し）を行う。 |
| `seed/tests/test_seed.py` | 40 テスト（下記）。 |
| `language/v1.fool` | v0 で書いた v1 規則（演算子表、型表、型判定、mul32、参照評価）。 |
| `language/v1_precedence_flipped.fool` | 優先順位だけを入替えた実験版 v0 ソース。 |
| `language/limits/` | v0 に足りない機能の最小拒否例と説明。 |

### C0 実行ファイルの更新

`seed.api` は `FOOL_C0_EXE` が明示されていればそのバイナリを**変更せず**使う。
既定では Python プロセス初回のコンパイル前に `moon build cmd/main --target native`
を1回実行し、MoonBit ソースの変更を拾う（moon がなく既存バイナリがあればそれを使う）。
ビルドは `seed/c0/` で `moon build cmd/main --target native` を手動実行しても同じ。
出力は `seed/c0/_build/native/debug/build/cmd/main/main.exe`。

## 3. v0 の受理範囲（C0 が受理する全構文）

```text
program := { fn_decl }
fn_decl := "fn" IDENT "(" [ param { "," param } ] ")" "->" type block
param   := IDENT ":" type
type    := "u32" | "bool" | "[" "u32" "]"
block   := "{" { stmt } "}"
stmt    := "let" IDENT ":" type "=" expr
         | IDENT "=" expr
         | "if" expr block [ "else" ( block | if_stmt ) ]
         | "for" IDENT "in" expr ".." expr block
         | "return" expr
expr    := atom [ binop atom ]
atom    := U32DEC | "true" | "false" | IDENT
         | IDENT "(" [ expr { "," expr } ] ")"
         | "len" "(" expr ")"
         | IDENT "[" expr "]"
         | "(" expr ")"
binop   := "+" | "<<" | ">>" | "&" | "==" | "!=" | "<" | "<=" | ">" | ">="
```

- 字句: 空白は space/tab/CR/LF。`//` から LF までコメント（UTF-8 可）。コメント外の非 ASCII は先頭バイト位置で拒否。識別子は ASCII `[A-Za-z_][A-Za-z0-9_]*`。予約語 `fn let if else for in return true false u32 bool len`。数値は十進のみで 0..4294967295。
  Draft 10 では汎用線形メモリプリミティブ `mload8(addr)`、`mstore8(addr, value)`、`mload32(addr)`、`mstore32(addr, value)`、`memgrow(pages)` を組み込み呼び出しとして追加した。いずれも u32 引数と u32 戻り値を持ち、言語固有の構文・型規則・共有状態は増やさない。詳細は [Draft 10 ABI](../docs/DRAFT10-ABI.md) と [ADR 第11節](../spec/ADR.md) を参照。
- 文: `let` は初期化必須。代入できるのは `let` 局所のみ（引数・for 変数は読取専用）。式文・空文・セミコロン・`/* */`・単独ブロック文は無い。`else if` は `else { if ... }` と同義に脱糖。全経路 `return` を要求（`if` の両分岐が return する場合を除き末尾 return が必要）。
- 式: 二項演算は `atom binop atom` の1段だけ。入れ子は括弧必須（`a+b+c` は不可、`(a+b)+c` は可）。`*` は括弧の有無によらず演算子位置で拒否。`/ % - | ^ ~ ! && ||` と単項演算は未対応。十進リテラル・識別子・呼び出し・添字・`len` は atom。
- 型: `u32`・`bool`・引数専用の読取専用 `[u32]`。戻り値型は `u32` か `bool` のみ。ローカル `[u32]` は拒否。暗黙変換なし。
- 演算: `+ << >> &` は `u32,u32→u32`。`== !=` は `u32,u32` または `bool,bool→bool`。`< <= > >=` は `u32,u32→bool`。加算は下位32ビットを残し、シフト量は下位5ビット。右シフトは u32 の論理シフト。
- 呼び出し: ユーザ関数は前方参照可、非再帰（直接・間接再帰は拒否）。引数の個数と型を厳密検査。`len` は予約済みで `len(buf)` のみ（引数は `[u32]` の仮引数名）。
- スコープ: 仮引数は関数スコープで読取専用。関数本体・`if`/`else` の各ブロック・`for` 本体はブロックスコープ。同一ブロック内の同名 `let` と for 変数の同名 `let` は拒否。内側ブロックでは外側の名前を隠せる（シャドウイング）。内側ブロックの局所は外へ漏れない。
- `for i in a..b`: 両端は u32。開始時に左から右へ一度だけ評価し、`a >= b` なら0回、そうでなければ `i=a..b-1` を昇順に実行。`i` は読取専用。カウンタは u32 で、`b<=2^32-1` のため終了時に折り返さない。

## 4. Wasm ABI

- モジュールは magic/version の後、type(1)・function(3)・memory(5)・export(7)・code(10)。import・data・table なし。
- 各 v0 関数は**ソース名そのまま**で export。線形メモリの公開名と衝突する関数名 `memory` は拒否する（統合試験 I08）。`u32`/`bool` の引数と戻り値は i32（bool は 0/1、u32 はビット表現）。
- `[u32]` 引数は Wasm では順に **i32 バイトポインタ、i32 要素数**。複数引数ではソースの引数順にこの2スロットが入る。`memory` を export（初期1ページ=64KiB、最大なしで `memory.grow` 可、リトルエンディアン）。
- ホストは `memory` の任意の4バイト境界オフセットに u32 を書き、`(ptr, len)` を渡す。`buf[i]` は i を一度だけ評価し、**i >= len なら `unreachable` で trap**（メモリがその先に存在しても読まない）。i < len なら `ptr + 4*i` から `i32.load align=2`。ptr が確保範囲外なら load が trap。バッファは読取専用で書き込み命令は生成しない。
- 生成コードは直接 Wasm バイナリ。Node の V8 WebAssembly で実行し、WABT `wasm-validate` で全試験モジュールを検証する。Python は Wasm 命令を解釈しない。
- 参照評価 `evaluate` では Node が IR をヒープ上の明示スタックで反復走査する（ホスト再帰の深さ上限なし）。リテラルは値、`arg` は `x`、二項は左→右の順に部分評価した値を Wasm export `eval_ref(meaning, a, b)` に渡す。ホストは加算・乗算の意味を実装しない。

## 5. 規則 v0 の公開関数と `evaluate`

`language/v1.fool` は C0 が受理する v0 だけで書いてある。コメント中の `*` 等は字句として無視される。公開 export:

| export | 意味 |
|---|---|
| `op_rows() -> u32` | 演算子表の行数（既定2）。 |
| `op_at(row, col) -> u32` | 行・列のセル。col 0=ASCII、1=優先順位、2=方向（0左結合,1右結合）、3=意味ID。範囲外は 4294967295。 |
| `meaning_of(symbol) -> u32` | ASCII 記号の意味ID。表になければ0。 |
| `type_rows() -> u32` | 型表の行数（既定2）。 |
| `type_at(row, col) -> u32` | col 0=意味ID、1=左型、2=右型、3=結果型。範囲外は 4294967295。 |
| `type_of(meaning, left, right) -> u32` | 型表を走査した型判定。一致行の結果型、不一致は0（未確定）。 |
| `mul32(a, b) -> u32` | 第12節の shift-and-add による u32 乗算。 |
| `eval_ref(meaning, a, b) -> u32` | 意味ID 1=Add は `a+b`、2=Mul は `mul32(a,b)`。未知の意味IDは0（ホストは型表にない意味IDを事前に拒否）。 |

型ID: 0=未確定、1=u32、2=bool。意味ID: 1=Add、2=Mul。
`load_rules` は `op_rows`→`op_at` と `type_rows`→`type_at` を Wasm 実行して表を組み立てる。同じ ASCII 記号が複数行にあれば `ValueError`（例: `duplicate operator symbol ASCII 43 ('+'): ops rows 0 and 1 in rules source`）。

`evaluate(ir, x, source=None)` の IR 式は契約どおり `[意味ID, 型ID, 左, 右]`、`["lit", 型ID, 値]`、`["arg", 型ID, 番号]`。関数 IR は `{"body": 式, ...}`（`name`・`param` などは任意）。既定規則での例:

| x | `Add(1, Mul(x, 2))` |
|---:|---:|
| 0 | 1 |
| 1 | 3 |
| 3 | 7 |
| 2147483648 | 1 |
| 4294967295 | 4294967295 |

## 6. 優先順位反転の実験

`language/v1_precedence_flipped.fool` は `v1.fool` と比べ、ヘッダコメントと `op_at` の優先順位2値だけが異なる（`+`: 10→20、`*`: 20→10）。どちらも同じ C0 実行ファイルでコンパイル・`wasm-validate` 成功する。C0 は実験中に変更しない。`load_rules` の結果:

| ソース | ops |
|---|---|
| `language/v1.fool` | `[[43, 10, 0, 1], [42, 20, 0, 2]]` |
| `language/v1_precedence_flipped.fool` | `[[43, 20, 0, 1], [42, 10, 0, 2]]` |

試験 `TestRulesAndReferenceEvaluation` は、規則の `ops` だけを読む試験用の優先順位クライミング（ホストの演算子表なし）で `1+x*2` の木を組み、次を確認する（`build_tree` はテスト専用で、Seed の実行時コードではない）:

- 既定: `Add(1, Mul(x,2))` = `[1,1,["lit",1,1],[2,1,["arg",1,0],["lit",1,2]]]`、x=3→7、x=2147483648→1。
- 反転版: `Mul(Add(1,x),2)` = `[2,1,[1,1,["lit",1,1],["arg",1,0]],["lit",1,2]]`、x=3→8。
- 既定へ戻すと木・値（7,1）とも復元。C0 exe と `v1.fool` のハッシュは実験前後で不変。
- 既定規則のまま v1 式 `(1+x)*2` を組むと `Mul(Add(1,x),2)` になり x=3→8（これは v1 側の解析であり、C0 が `*` を受理したわけではない）。

## 7. 変異試験と拒否例（テストで実際に確認）

- 規則ソースの優先順位値だけを変更→ `load_rules()["ops"]` が変わる。
- 規則ソースの記号 ASCII を変更→ `ops` が変わる。
- 型表の結果型を変更→ `types` が変わる。
- `eval_ref` の Add を `(a+b)+1` に変更→ `evaluate(DEFAULT_IR,3)` が 7→8。Mul を `a+b` に変更→ 7→6。既定へ戻すと 7。いずれもホスト側に演算規則がないことの証拠。
- 演算子記号の重複、`fn op_rows` の再定義、v0 規則ソースへの `a * b` 混入（新構文の自己使用）は拒否。
- `compile_v0` は `*`（括弧あり・なし）、`/ % - | ^ ~ ! && ||`、括弧なし入れ子、欠損トークン、u32 範囲外リテラル、非 ASCII 外部、セミコロン、重複関数・引数・局所、直接・間接再帰、未定義名・関数、引数個数・型不一致、if 条件非 bool、読取専用変数への代入、ブロック外参照、局所 `[u32]`、バッファの誤用を、UTF-8 バイト位置と理由付きで拒否。

## 8. 試験と再現コマンド

```sh
# 1) C0 をビルド（seed.api も既定で初回に自動実行する）
(cd seed/c0 && moon build cmd/main --target native)

# 2) 全試験（40 件）
.venv/bin/python seed/tests/test_seed.py
# または
.venv/bin/python -m unittest discover -s seed/tests -v
```

実測結果（最終実行）: `Ran 40 tests in 10.356s` / `OK` / 終了コード 0。
Node 不在・`wasm-validate` 不在・C0 実行ファイルも moon も無い場合は終了コード 77。失敗は 1。
`wasm-validate` は試験中に生成した全モジュール（v0 試験・`v1.fool`・反転版・変異版）を検証して PASS。Node v26.15.1 の V8 WebAssembly で実際に export を呼び、結果を Python の独立な期待値（`mul32` は Python の `(a*b)&0xFFFFFFFF`、シフトは `n&31` など）と照合した。乱数は固定シード（mul32 追加200組は seed 20261223）。

主な試験クラス:

| クラス | 内容 |
|---|---|
| `TestDiagnostics` | 未対応演算子 `*` の位置、診断位置（UTF-8・絵文字コメント後）、重複、再帰、型・スコープ・バッファ誤用、NUL。 |
| `TestV0Execution` | u32 加算折返し、シフト下位5ビット、論理右シフト、符号なし比較、bool、let/代入、if/else if、有界 for（0回・境界・両端の一回評価・入れ子・カウンタ）、前方/後方呼び出し、複数引数、空文書、決定性、バッファ ABI（len、部分範囲、重複範囲、複数バッファ、1ページ超の grow、リトルエンディアン）と trap（index==len、巨大添字、範囲外 ptr、len=0 での参照、成功後の trap）。 |
| `TestRulesAndReferenceEvaluation` | 契約の手書き例との一致、`v1.fool` の実 mul32 実行（固定例+乱数200組）、`evaluate` の値・折返し、優先順位反転と復元、同一 C0 ハッシュ、変異5種、重複記号、自己使用拒否、不正 IR/規則。 |
| `TestLimitsFixtures` | `language/limits/*.fool` が理由付きで拒否されること。 |

## 9. 限界と未対応（明示）

- v0 に無いもの: 乗算 `*`・除算・剰余・減算・単項演算・論理 `&& ||`、局所配列、動的ヒープ／確保、再帰（左再帰含む）、`while`、`break`/`continue`、文字列、u8/i32、関数値、ADT、契約、`@gpu`、`/* */` コメント、セミコロン、単独ブロック文。これらは黙って受理せず `ValueError`。最小例は `language/limits/`。
- バッファは仮引数専用の読取専用 `[u32]`。ホストは `(ptr,len)` が指す範囲を確保する責任を負う。添字の範囲外（`i>=len`）は trap する。ptr の i32 折返しで偶然メモリ内へ落ちるような不正 ptr は ABI 上サポートしない（有効な確保範囲の ptr を渡すこと）。bool 引数は 0/1 を渡すこと。
- `evaluate` は規則の型表に意味IDがあることと IR の形を検査するが、式全体の型整合や型推論は行わない（型判定は `types`/`type_of` と D の型検査の担当）。評価値は u32 のみで bool を返す IR は対象外。
- `evaluate` の `eval_ref` は未知の意味IDに対し 0 を返すが、ホストが型表にない意味IDを事前に `ValueError` で拒否する。
- C0 の `compile_v0` はソースを最大 16,000 文字（UTF-8 で最大 64,000 bytes）のチャンクに分け、`--join` の後ろに渡して MoonBit 実行ファイル内で連結する。Linux の1引数 128 KiB 上限を超える自己入力 S を Stage1 でコンパイルするためである。NUL は Python 側で拒否する。総引数長の OS 上限（Linux は約 2 MiB）を超えるソースは対象外。
- C0 は最初のエラーだけを返す（複数診断の同時収集はしない）。
- v0 の C0 自身（MoonBit 実装）は対象外で、v0 で書いていない。v1 の解析器・整形・LSP 等は D/lead の担当。本担当は規則と参照評価の Wasm まで。
- `build_tree` は優先順位反転の証拠用テスト実装であり、本番のパーサではない（lead の v0 パーサが実結合を担う）。
- GPU・Lean・自己再構築は本担当の範囲外・未実施。

## 10. 成果物ハッシュ（最終）

| ファイル | sha256 |
|---|---|
| `seed/c0/_build/native/debug/build/cmd/main/main.exe`（I08 修正後、I01 で再計測） | `838b1d78e2d0bbc9209c322831b4496f735b5daf278b319a03aa8b30a5dbbe27` |
| `language/v1.fool` | `8ca850f002a3f210d825ba1c86a2f58e3d5d81aa1e1e6c7101f3d2bbb7e43730` |
| `language/v1_precedence_flipped.fool` | `e0714108960d716f8b60c85335aaee60bd035f79fc55bbbc5c604e1103fa85a4` |
