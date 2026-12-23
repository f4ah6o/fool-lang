# Draft 09 C: 複数宣言・関数呼び出し・単一 Wasm モジュール（A 統合版）

担当 C（モデルは親から継承）。main `37eaff6`（A の制御フロー）の上に、
隔離 worktree `/tmp/fool-d09-c` の branch `d09/c-multi` で統合した。
C0（`seed/c0`）と main の bootstrap は変更しない。

## 1. 単一モジュール経路 byte 592 の原因と現在地

旧 `host.mjs` の `document=false` 経路は `validate(...)` をトークン列全体に1回だけ呼び、
`parser.fool` の `validate_body` は最初の `}` で
`if (j + 1) != len(t) { return issue(field, 1, j + 1) }`
を返していた。2番目の宣言 `fn op_at` の先頭（S の byte 592）が余剰トークンとして
構文エラーになっていたのであり、`if` を読めない byte 632 より手前の、
**単一関数前提のホスト・検証器の境界**が原因だった。

統合後、`python3 -m bootstrap.stage` の実測は次のとおり（終了コード 1）。

| 段/経路 | 状態 | 実測 |
|---|---|---|
| Stage1 = C0(S) | 成功 | 16,085 bytes、sha256 `23a8af21521b32d604a2187effbffc6445b42f54997d0fedf12d7653632e1ab9` |
| Stage2 document | 失敗 | `op_rows`・`op_at` を個別モジュールとして生成（両方 `wasm-validate` 可）。次に error=1（構文）、**byte 1117**（S 40行目 `for row in 0..op_rows() {` の `for`）で停止 |
| Stage2 single_module | 失敗 | error=1、**byte 1117** の `for` で停止（byte 592 の宣言境界と byte 632 の `if` を通過） |
| Stage3 | 未実行 | Stage2 成果物が無い |

S は 41,108 bytes、sha256 `2afc79b1bd0183e929e0ec0ad9ee56b50e7f3adc90bce8535903346467b039fb`。
残る最初の失敗は `for`（および `let`、バッファ、`len`）の未実装で、複数宣言・呼び出し・
制御フローの範囲では止まらない。

## 2. アーキテクチャ（A 統合後）

役割分担は従来どおり、**言語判断は S（Wasm export）、ホストは配列配置と反復だけ**。
A の単一関数経路（`validate` → flow → types → emission → 旧 `module_size/module_byte`）は
1宣言・呼び出し無しの入力に対してそのまま残し、生成バイトも変えない。
複数宣言または呼び出し構文がある場合だけ、A の規則を**宣言スライス単位**で再利用する。

1. **宣言表**（`bootstrap/module.fool`）
   - `decl_count(t)`、`decl_start(t,d)`、`decl_name(t,d)`、`decl_end(t,d)`、
     `decl_close(t,d)`、`decl_param_count(t,d)`、`decl_param(t,d,k)`、
     `decl_body(t,d)`、`decl_slots(t,d)`、`body_scan_start(t,d)`、
     `decl_ret_type(t,d)`、`decl_param_type(t,d,k)`。
   - 関数番号は **宣言順 0..D-1** で決定的。前方参照は宣言表全体を引く。
2. **全体検査**
   - 各宣言は `[decl_start, decl_end)` のトークン列に切り出し、A の
     `validate(s,a,b,t,0/1)` でヘッダ・仮引数重複・文構造・式の構文・範囲・
     非呼び出し名を検査する。エラー位置は宣言先頭のグローバル位置へ変換する。
   - `names_error`: 関数名重複と予約名 `memory`（error 5）。
   - `calls_error(s,a,b,t,names,field)`: 全宣言の本体（`body_scan_start..decl_end-1`）を
     走査し、未定義呼び出し（error 3）、引数個数不一致（error 2）、
     直接・相互・間接の再帰（error 6）を最初の違反位置で返す。
     再帰は呼び出しグラフの到達可能性（2×u32 ビットセット、最大64関数）。
3. **呼び出しの式レベル射影**
   - `callee(args...)` は、そのレベルでは `callee` 1トークンの葉として扱い、
     引数リストの中身は別レベルとしてホストが再帰的に処理する。
   - `visible_count` / `visible_at` が呼び出し括弧内を飛ばした可視トークン列を返し、
     `call_arity`、`call_arg_start`、`call_arg_end`、`call_target` が引数範囲と呼び先を返す。
   - 各レベルは「宣言ヘッダ（`fn .. {`）+ 可視トークン」を配列にして、A の式エンジン
     （`depth_at`、`node_tag`、`parent_at`、`first_leaf`、`next_post`、`meaning`、
     `immediate`、`ins_size`、`ins_byte`、`op_side`、`op_type`）に渡す。
     ヘッダを先頭に置くので `param_at(k)=3+4k` の引数参照がそのまま成立する。
   - `level_error(s,a,b,T,start,count,mask,field)` は A の `is_leaf_sym`/`is_operator` を
     使って1レベル分の構文・範囲・名前を検査する。呼び出し先頭は `mask[i]=1` の葉。
   - ホストの `exprType` は A の型折り畳みを射影配列に適用し、呼び出し葉の型を
     呼び先の戻り型（`decl_ret_type`）とし、各引数を `decl_param_type` と照合する。
   - ホストの `emitExpr` は呼び出し葉に到達したら引数範囲を左から再帰生成してから
     `call` 命令を出す。後置順は `[arg..., call target]`。
4. **A の構文検査の呼び出し対応**（`bootstrap/parser.fool` への追加）
   - `call_span_end(t,i,limit)`: 呼び出し `name(` の対応 `)` の直後を返す。
   - `check_expr` / `expr_end`: need 状態で `name (` を見たら引数リスト全体を1つの葉として
     飛ばす。未閉じ `)` は error 1。引数リストの中身はホストが射影レベルとして検査する。
   - `stmt_kind`/`expr_end`/`stmt_end`/`match_brace` など A の文走査はこの `expr_end` を
     通るため、`if 呼び出し()` や `return 呼び出し()` も文として認識される。
5. **呼び出し命令**
   - ホストの分岐で `call_byte(target,i)` を出力。`i=0` は `0x10`、以降は固定5バイト ULEB の
     関数番号（計6バイト）。`post` には `[0xfffffffe, target]` を積む。
6. **単一モジュール結合**（`link_size` / `link_byte`）
   - セクション順は type(1), function(3), memory(5), export(7), code(10)。
   - すべての長さ・件数・関数番号・型番号は固定5バイト ULEB（合法な Wasm）。
     `link_byte(offset)` はセクション内ループだけで決まり状態を持たない。
   - type: 関数ごとに固有型 `(params i32*) -> i32`。`meta` の `slots` を使う。
   - function: 型番号 = 関数番号。memory: 1ページ・最大なし。
   - export: 全宣言を宣言順に `名前, kind=0, index=d` で公開し、最後に
     `memory`（kind=2, index=0）を公開する。**S 自身を動かすには全関数と memory の
     export が必要**（ホストは `v.resume_at` 等を名前で呼び、`v.memory` を grow する）。
   - code: 各本体はホストが渡す完全な body（locals ベクタ + 命令 + `0x0b`）。
     A の `emitBlock`/`emitExpr` の制御バイト（`0x04 0x40`/`0x05`/`0x0b`/`0x0f`）と
     非単純本体の末尾 `0x00` unreachable をそのまま使い、先頭に locals=0、末尾に `0x0b` を付ける。
   - `meta[d] = [name_off, name_len, arity, slots, body_off, body_len]`。

## 3. ホストの経路と結果形

- 宣言数が 1 以下かつ呼び出し構文が無い場合（`has_call` は宣言名の直後の `(` を除外）は
  **A の単一関数経路をそのまま通す**。
- それ以外は複数宣言経路。各宣言スライスに A の `validate` → `flowBlock/blockReturns` →
  `walkTypes`（射影 `exprType`）→ `emitExpr/emitBlock` を適用し、C の linker で結合する。
- 複数宣言の結果は
  `{tokens, functions:[{name, params, post}], exports:[...names, "memory"], binary, values}`。
  `xs` の各要素は `{fn:"name", args:[...]}` で任意の export を呼べる。
  配列だけの要素は先頭宣言の関数に適用する。`ir` は単一関数経路のみ。
- `bootstrap/__init__.py` は A 版の bool/比較 post 変換を維持し、`module` を S に追加し、
  `functions` を持つ結果は base64 復号だけして通す。
- `bootstrap/stage.py` は構成要素に `module.fool` を加え、`ERROR_NAMES` に
  6=recursion を追加し、`functions` 結果を素通しする。
- `test_integration.py` の I04 は A の進捗で旧固定期待（`op_rows` のみ・byte 632）が
  矛盾するため、新しい実測（`op_rows`・`op_at` を生成、最初の失敗は byte 1117 の `for`）
  へ最小更新した。I01-I03, I08-I10 は不変。

## 4. 追加 export 一覧（`bootstrap/module.fool`）

`decl_count`, `decl_start`, `decl_name`, `decl_end`, `decl_close`,
`decl_param_count`, `decl_param`, `decl_body`, `decl_slots`, `body_scan_start`,
`decl_ret_type`, `decl_param_type`, `tok`, `is_call`, `has_call`, `header_error`,
`name_is_memory`, `names_error`, `call_target`, `call_arity`, `call_arg_start`,
`call_arg_end`, `reaches`, `calls_error`, `skip_call`, `visible_count`, `visible_at`,
`level_error`, `call_size`, `call_byte`, `meta_at`, `type_content_size`,
`export_content_size`, `code_content_size`, `link_size`, `type_byte`, `func_byte`,
`export_byte`, `code_byte`, `link_byte`。

既存 export の引数順・意味は変更していない。C0 は S の全関数を自動的に export するので、
Stage1 では上記がそのまま呼べる。Stage2（Stage1 が S から生成する単一モジュール）では
linker が全宣言を export するため、Stage3 = Stage2(S) に必要な export も揃う。
`header_error` と `level_error` のうち `header_error` は旧式専用の残置（統合ホストは
A の `validate` を使う）。`level_error` は統合ホストが使用する。

## 5. 残る境界と次の統合時の注意

- **次の最小反例は byte 1117 の `for`**（`meaning_of`）。`let`、バッファ型 `[u32]`、
  `len(buf)`、局所変数も未実装。これらは A/B/D の後続作業で、C の宣言表・呼び出し・
  linker は変更不要。
- **`let`/`for` を追加するとき**: A の `stmt_kind`/`stmt_end`/`flowBlock`/`walkTypes`/
  `emitBlock` と host の複数宣言経路は同じ関数を共有しているので、A の単一関数経路と
  複数宣言経路の両方に同じ拡張を反映する。C 側は `calls_error`/`reaches` が
  `body_scan_start..decl_end-1` を走査するため、本体中の呼び出しは自動的に検査される。
- **`[u32]` 引数**: `decl_slots` を「u32/bool は1、`[u32]` は2」に更新する。
  linker は `meta` の slots を読むだけなので不変。型セクションは各関数 i32 引数のみ。
- **`len(buf)`**: v0 の `len` は関数呼び出しではない。D が `len` をキーワード記号
  （コード2以外）にすれば `is_call` はそのままでよい。名前コード2のままなら
  `is_call` と `parser.fool` の call 判定から `len` を除外する。
- **document モード**: ホストが宣言ごとに分割して単一宣言として再帰コンパイルする。
  宣言内の呼び出しは「その宣言だけのモジュール」では解決できないため、呼び出しを含む
  宣言は document モードでは未定義呼び出しエラーになり得る。Stage2 の成果物判定は
  従来どおり single_module 経路のみを使う。
- **64関数超**: 再帰検査のビットセットが2語のため、65関数以上は暫定で error 1 を返す。
  S は39宣言なので現状問題ない。

## 6. 実行結果（この worktree）

- `python3 -m unittest bootstrap.tests.test_control bootstrap.tests.test_multi`
  → **44 tests OK**（A の制御フロー 27 件 + C の複数宣言・呼び出し 25 件）。
- `python3 -m unittest test_integration.Bootstrap` → **7 tests OK**
  （I01-I04, I08-I10。I04 は上記の最小更新後）。
- `python3 -m bootstrap.stage` → 終了 1、`failed_at_stage2`。
  Stage1 16,085 bytes（sha256 `23a8af21…`）、document は `op_rows`・`op_at` を生成して
  byte 1117 の `for`、single_module も byte 1117 の `for` で停止。Stage3 未実行。
- I05/I06（Hardware）はこの環境に `numpy` が無く実行できず。I07（Editor）は成功。
- `bootstrap/tests/test_stage.py` は旧 S ハッシュ・旧 Stage1 SHA・旧停止位置固定のため
  失敗する（F の期待更新対象。C は変更していない）。

## 7. C のテスト（bootstrap/tests/test_multi.py）

- 正常: 前方参照、0引数・複数引数、入れ子呼び出し、引数内の式、優先順位、
  呼び先と仮引数の名前空間分離、40関数（index 32 超）、DAG、決定的バイト列、
  宣言順番号、既定 `xs` の先頭関数適用、memory export、`wasm-validate`。
- 拒否: 関数名重複(5)、予約名 memory(5)、仮引数重複(5)、未定義呼び出し(3)、
  引数不足・過多(2)、直接再帰(6)、単一宣言の自己再帰(6)、相互・間接再帰(6)、
  後方宣言内の未定義変数(3)/bool 型(2)/整数範囲(4)/構文(1)。
- 単一関数の生成バイトは旧経路と一致（58 bytes、hex 回帰あり）。
- 統合確認（`ControlFlowWithCalls` 8件）: 前方呼び出し先が if/else を持つ場合、
  bool 戻り呼び出しを条件・bool 引数に使う場合、bool 戻り値の u32 利用の型エラー、
  呼び出し引数の型不一致（bool→u32、u32→bool、条件に u32 呼び出し）、
  if/else 本体内の再帰・未定義・引数不一致、後方宣言の到達不能・全経路 return 不足、
  未閉じ呼び出し括弧の構文エラー、条件内の入れ子呼び出しを検査する。
- A の制御フロー単体は `test_control.py`（27件: if/else、bool、比較、全経路 return、
  到達不能）が担当し、統合後も全件成功する。
