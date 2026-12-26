# 共有契約 1.0

実行基点はリポジトリ直下。Python 3.10 以上で下記のモジュールを import する。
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
整数リテラルは使用位置の u32 値で判定する。先頭ゼロは値に影響せず、桁数そのものの上限は置かない。5,000 桁の `0` は値 0 として受理し、5,000 桁の `9` は `ValueError` にせず `E0004`（数字列全体）と `ir: []` を返す。Python の文字列→整数変換上限に依存しない。
例えば `fn f(x:u32)->u32{return 1+x*}` は `{"code":"E0001","severity":"error","start":28,"end":28,"args":[]}`。

## 出力と検証（D、E、F）

`frontend.format_source(source, rules) -> str` は構文エラー時に原文を返す。
`python -m tooling.lsp` は stdio、`python -m tooling.cli check` は標準入力から読んで解析結果を JSON で返す。両者とも既定規則を実際に読み込む。
`targets.run_wasm(ir, xs)`、`targets.run_wgsl(ir, xs)` は関数一つと整数のリストを受け取り、結果のリストを返す。`targets.emit_lean(ir) -> str` は同じ一関数の Lean 定義を返す。
上例の入力 `[3,2147483648]` に対する結果は `[7,1]`。
`targets` の検証・評価・Wasm 生成・WGSL 生成・Lean 生成は、受理済み IR の深さに依存して Python の再帰上限へ到達してはならない。Wasm のバイト列と Lean の定義文字列は従来の括弧付き表現を保つ。WGSL は高さ 192 以下の式では従来の括弧付き表現を保ち、それを超える式では `let tN: u32 = ...;` の一時変数形に平坦化して実 GPU の入れ子上限を避ける。どちらも同じ u32 の加算・乗算の意味を表す。
`tooling.lsp` の `textDocument/didChange` は、版が整数（bool を除く）で、直前に受理した版より厳密に大きい場合だけを受け付ける。古い版・同じ版・欠落または非整数の版、および不正な `contentChanges` は文書も診断も変えず無視する。受理した編集は、解析が成功した場合だけ本文・版・解析結果を一括で公開する。解析が例外で失敗した場合は、クライアントの現在テキスト（同期バッファ）と版だけを前進させ、新しい版で空の診断を publish して古い診断を撤回する。その間の hover は `null`、formatting は `[]` を返し、古い解析結果を新しいテキスト位置に使わない。次の正常な編集は失敗中のテキストに対して適用され、成功時に公開状態へ復帰する。
F が独立に試験を用意する。第13節は統合側の `placement.layout(counts) -> (offsets, total)` と `placement.owners(counts) -> list[tuple[int,int]]`。総数超過は `OverflowError`。

各担当は個別の試験入口、必要な依存、実行不能の内訳を報告する。環境未整備は終了コード 77、失敗は 1、成功は 0 を推奨する。

## Draft 09 で追加した契約

### bootstrap の次版コンパイラ

`bootstrap.compiler_source(rules)` は規則源、`lexer.fool`、`parser.fool`、`wasm.fool`、`module.fool` をこの順に連結する。C0 は v0 のまま変更しない。次版コンパイラは C0 でコンパイルでき、単一関数経路と複数宣言経路の両方を持つ。

- 式: `+`、`*`、`==`、`!=`、`<`、`<=`、`>`、`>=`。比較は u32 同士の符号なし比較で結果は bool、`==`/`!=` は u32 同士または bool 同士。比較の優先順位は `+`/`*` より低く、左結合とする。`+`/`*` の意味と型は規則表から引く。
- 型: `u32` と `bool`、`true`/`false`、bool 引数・bool 戻り値。条件は bool を要求し、`return` は関数の戻り値型と一致しなければならない。
- 文と制御: `return expr`、`if expr { ... } else { ... }`、`else if` の連鎖、複数文。全経路で戻り値が必要であり、到達不能文は拒否する。診断コード 6 を制御フローのエラー（戻り値不足・到達不能）に使う。
- 宣言と呼び出し: 同一文書に複数宣言を書ける。関数名は宣言順の 0 始まり番号で識別し、前方参照を許す。未定義呼び出しはコード 3、引数個数・型の不一致はコード 2、重複名と予約名 `memory` はコード 5、直接・相互・間接の再帰はコード 6 とする。呼び出しは Wasm `call` を使い、単一モジュールに全関数と `memory` を export する。
- 局所状態: `let name: u32|bool = expr` と `name = expr`、`if`/`else`/`for` 本体のブロックスコープ、外側変数・仮引数のシャドウ、仮引数と `for` 変数の読み取り専用を実装する。未定義参照は 3、同一ブロックの再宣言は 5、読み取り専用への代入は 7、型不一致は 2、制御フロー違反は 6。Wasm の locals 宣言、`local.get`/`local.set`、引数と局所変数の別スロット、2 スロットの `[u32]` 引数を扱う。
- 演算: `<<`、`>>`、`&` を組み込みで持つ。シフト量は下位 5 ビット、右シフトは論理右シフト。優先順位は比較 5、`&` 6、シフト 8、`+` 10、`*` 20 で左結合。`+`/`*` は規則表から引き、比較・シフト・`&` は次版コンパイラの固定規則とする。未対応演算子はコード 1、bool オペランドのシフト・`&` はコード 2。
- 反復とバッファ: `for i in a..b { ... }` は開始時に両端を一度だけ評価し、`a >= b` なら 0 回、それ以外は `a` から `b-1` まで実行する。`i` は読み取り専用。`[u32]` は ptr と len の 2 スロット引数で、`len(s)` と `s[i]` を持ち、`i >= len(s)` は Wasm `unreachable` で停止する。バッファへの代入はコード 7、添字の型不一致はコード 2、未定義バッファはコード 3。
- 経路: 単一宣言・複数宣言・呼び出し・`let`・`for`・`[u32]`・添字を含む入力は統一拡張経路でコンパイルし、C のリンカーで単一 Wasm に結合する。単一宣言ごとに独立モジュールを作る文書ドライバは、他宣言の関数を呼ぶ宣言を単体では解決できないため、S の `meaning_of` で未定義呼び出し（コード 3）になる。これは単一モジュール経路の失敗ではない。
- 後方互換: 1 宣言だけで呼び出しを含まない単純な関数の生成 Wasm は従来と同一のバイト列になる。C0 の受理範囲と次版の受理範囲は上位互換ではなく、C0 が拒否する `*` や比較、C0 が受理する v0 固有構文を区別して記録する。

### Flat IR v2

`targets/flat_ir.py` は `format = "fool-flat-ir"`、`version = 2` の版付きフラット IR を提供する。モジュールは宣言順の関数と連続したノード表を持ち、ノード ID はモジュール `nodes` の添字で安定する。各ノードは `id`、`kind`（`lit`/`arg`/`op`）、`sem`、`type`、`operands`、`value`、`pos` を持つ。関数は `[start, end)` の連続区間で、root は `end - 1`、オペランド ID は必ず自分より小さい。順序は左→右 DFS 後置順とし、共有 DAG は一度だけ表す。`lower_function`、`raise_function`、`lower_module`、`raise_module`、`flat_to_dict`、`flat_from_dict`、`eval_flat` はすべて非再帰で、旧契約 1.0 の入れ子 IR との往復で旧 3 出力がバイト一致する。非正準順序、版・形式違い、前方参照、孤児、境界不整合は `IrError` で拒否する。

### GPU 上の Wasm 生成

`gpu.compiler.wasm_plan` は実 GPU で後置順配置、opcode・SLEB/ULEB 命令長、排他オフセット、body 合計、命令バイト列を計算する。`gpu.compiler.wasm_module` はその結果へ CPU でモジュール枠（magic/version、type/function/memory/export/code セクション、セクション長、export 名、locals 0x00、end 0x0B）を付ける。GPU が計算した範囲と CPU が付けた範囲を結果の `gpu_computed` / `cpu_computed` に明記する。モジュール枠の ULEB 長まで GPU で計算することは未実装であり、完全な GPU モジュール生成とは呼ばない。

## Draft 10 で追加した契約

### fool 側コンパイラ ABI（v1 ドラフト）

詳細は [docs/DRAFT10-ABI.md](../docs/DRAFT10-ABI.md) を正とする。コンパイラ Wasm は `compile(input_ptr, input_len, workspace_ptr, capacity)`、`result_len(workspace_ptr)`、`result_error(workspace_ptr)`、`result_position(workspace_ptr)`、`workspace_required(input_len)` を export し、`memory` を公開する。アドレスと長さはすべてバイト単位、線形メモリはリトルエンディアンである。

`compile` の戻り値は 0 成功、1 容量不足、2 ソース拒否、3 不正要求。ワークスペース先頭 32 バイトは結果ヘッダ（`result_len`、`result_error`、`result_position`、状態、予約）で、出力 Wasm は `workspace_ptr + 32` から始まる。成功時のみ出力は有効で、次の `compile` またはメモリ成長まで読み出せる。同じインスタンスで複数回呼び出せる。容量不足時は `workspace_ptr + capacity` の外へ書き込まない。空入力は構文エラー 1、位置 0 とする。

ホストの責務は入力・ワークスペースの確保、入力バイトの配置、Wasm の起動、ABI の結果取得、エラー表示だけである。トークン、宣言、型、スコープ、構文木、演算子表、呼び出しグラフ、命令選択、セクション構築、リンクをホストが行ってはならない。新経路から旧 `bootstrap/host.mjs` へ暗黙にフォールバックしない。

### 汎用線形メモリプリミティブ

C0 と次版コンパイラは、線形メモリをバイトアドレスで操作する四つの汎用プリミティブ `mload8(addr)`、`mstore8(addr, value)`、`mload32(addr)`、`mstore32(addr, value)` と、内部作業領域を確保する `memgrow(pages)` を持つ。`mload8` はゼロ拡張バイト、`mload32` はリトルエンディアン 32 ビットを返す。`mstore8` は下位バイトを、`mstore32` は 32 ビットを書き込み、両者とも 0 を返す。`memgrow` は Wasm `memory.grow` をページ単位で呼び、直前のページ数または `0xffffffff` を返す。コンパイラの内部作業領域は `memgrow` で確保し、呼び出し元のワークスペースにはヘッダと出力だけを置く。これらは言語固有の状態を持たず、共有可変状態は線形メモリだけである。ホストが言語処理のために呼び出すことはない。

### 起動と段の分離

新しい最小ランナー `bootstrap/host10.mjs` は上記 ABI だけを利用し、stdin JSON（`wasm` と `cases`）または CLI（`--wasm`、`--source`、`--out`）で動作する。`bootstrap/abi.py` はその薄い Python ラッパーである。Stage 再現では `fixed_point`、`seed_free`、`semantic_host_free`、`stage_conformance` を別々の判定として記録し、全条件が成功した場合だけ「言語処理を fool 内で完結」と記載する。

## Draft 11 で追加した契約

### コンパイラ ABI v2（呼び出し側が scratch を渡す）

正本は [docs/DRAFT11-ABI.md](../docs/DRAFT11-ABI.md)。前節の v1 は互換経路として残す。追加の export は `compile_v2(input_ptr, input_len, workspace_ptr, capacity, scratch_ptr, scratch_len) -> u32` と `scratch_required(input_len) -> u32`。`result_len`・`result_error`・`result_position` の32バイトヘッダ（オフセット0/4/8/12、16〜31予約）と、戻り値 0 成功・1 容量不足・2 ソース拒否・3 不正要求の分類は v2 でも同じ。

`MAX_SOURCE_BYTES` は 4,194,304 バイト。`L <= MAX_SOURCE_BYTES` のとき `workspace_required(L) = 96 + 24L`、`scratch_required(L) = 672 + 386L`。`L > MAX_SOURCE_BYTES` では両方とも `0xffffffff` を返す。`0xffffffff` は長さではなく上限超過の通知であり、そのまま確保量に使わない。手動で `capacity` を指定しても上限超過やアドレス折り返しを受理させられない。容量不足（status 1）では `capacity >= 32` のときヘッダに必要出力長・`0xffffffff`・位置 0・状態 1 を記録する。`capacity < 32` ではヘッダを書かず、取得関数の値は未規定。status 3 はヘッダに依存できない。

呼び出し側は入力・ワークスペース・scratch を互いに重ならない線形メモリ上の範囲として用意する。入力は読み取り専用、ワークスペースはヘッダと出力、scratch は中間領域専用。scratch の以前の内容（ゼロ以外を含む）に依存してはならず、コンパイラは呼び出しごとに利用する状態を初期化する。呼び出し側がメモリを事前に確保し、`compile_v2` は `memgrow` を呼ばない。成功時だけ `workspace_ptr + 32` から `result_len` バイトの Wasm を読める。出力と取得関数は次の呼び出しまたはメモリ成長まで有効なので、呼び出し側は次の呼び出し前に読み出す。入力長・ポインタ加算・scratch 長の事前検査が写す範囲は [docs/DRAFT11-ABI.md](../docs/DRAFT11-ABI.md) の「Caller obligations」と「Scratch layout」を正とする。

`bootstrap/host10.mjs` は ABI v2 の export を要求し、入力・ワークスペース・scratch を8バイト整列で分離する。既存のページで足りる高水位までは成長させず、必要な場合だけ呼び出し前に一度成長させる。1回の `compile_v2` 内で線形メモリが増えればホストが ABI 違反として失敗する。`bootstrap/abi.py` はそのランチャーを呼ぶ薄い境界で、入力・ヘッダ・Wasm を解釈しない。旧 `compile` v1 は `memgrow` で毎回内部領域を確保する比較用の経路であり、host10 は暗黙に選ばない。

### 配布物と純粋性の境界

`python -m bootstrap.dist --out <空のリポジトリ外ディレクトリ>` は Stage2 `compiler.wasm`、S `compiler.fool`、ランチャー `launcher.mjs`、利用手順 `README.md`、`manifest.json`、`SHA256SUMS` を生成する。利用と自己再構築は Node と配布物だけで完結し、開発ツリー・Python・MoonBit・ネットワークは利用時に要らない。ビルドと `bootstrap/tests/test_distribution.py` の再構築・負の対照は [bootstrap/README.md](../bootstrap/README.md) を参照。

通常ソースから五つの線形メモリプリミティブを直接・間接に呼べる現行の挙動と、同名の利用者宣言が組込みに隠れる点を [docs/DRAFT11-PURITY.md](../docs/DRAFT11-PURITY.md) に記録した。これは仕様変更の採用ではない。`program` / `compiler` の明示的な能力分離は提案であり、既定の `compile` / `compile_v2` の意味と Stage 経路は維持する。判断待ちの間、通常プログラムの純粋性を名前の検査だけから保証したとは記載しない。

### GPU 制御フロー経路と容量モデルの証明

`gpu.compiler.control_ir(source, rules)` は GPU の制御フローフロントが生ソースを型付き Wasm 風命令列にする追加 API。`gpu.compiler.control_wasm` の `encode_plan_gpu(plan, engine)`・`wasm_plan_control(source, rules)`・`wasm_module_control(source, rules)` は、その計画から GPU で命令長・排他オフセット・命令バイト・locals・セクション枠を含むモジュールを符号化する。既存の `analyze` / `wasm_plan` / `wasm_module` の式関数経路は維持する。計画の形・受理範囲・診断は [docs/DRAFT11-GPU-CONTROL-IR.md](../docs/DRAFT11-GPU-CONTROL-IR.md) を正とし、CPU の一般の受理範囲や `S` 全体の GPU セルフホストとは区別する。実 GPU の対象は未加工 `mul32` と境界ケースで、呼び出しを含む `v1.fool` 全体、`else if`、8 local スロット超は未対応である。

`proofs/CapacityBounds.lean` は `workspace_required` / `scratch_required` の Lean `Nat` モデルについて、上限内の u32 収束と上限超過の sentinel を証明する。Wasm 実装との対応は実 export に対する独立 QA の算術検査であり、証明から自動的に得られるものではない。[proofs/README.md](../proofs/README.md) §6 と [spec/TRACE.md](TRACE.md) を参照。

## Draft 12 で追加した契約

### GPU プログラム IR v12（複数宣言・呼び出し・複数シグネチャ）

`gpu.compiler.program_ir(source, rules)` は未加工のソースと規則表を GPU に渡し、宣言順の関数 ID を持つ型付き命令計画を返す設計の追加 API である。**現状（2026-12-23）は M2/M3 PASS**: `program_ir` は未加工 `language/v1.fool` を 8 関数の計画にし、`program_compile` は独立 CPU 参照とバイト一致する 681-byte の単一 Wasm を生成する。`calls` は呼び出し出現順の 1 件ごと。`else if` チェーンは未対応（E0001）。計画は `status`（`ok` / `empty` / `rejected` / `unsupported`）、`diagnostics`、`functions`（`name`・`param_count`・`param_names`・`local_count`・`instructions`・`instruction_count`・`calls`・`name_range`・`param_ranges`）、`tokens`、`adapter`、`dispatches`、`gpu_computed`、`cpu_computed` を持つ。命令集合は Draft 11 の制御命令に `0x10 call`（即値は宣言順の関数 ID）を加えたもので、`else if` の扱いと受理範囲は [docs/DRAFT12-GPU-CONTROL-IR.md](../docs/DRAFT12-GPU-CONTROL-IR.md) を正とする。

`gpu.compiler.encode_program_gpu(plan, engine)` は GPU カーネルだけで type/function/memory/export/code セクションを書き、`program_compile(source, rules)` は前段と符号化をまとめる。`program_wasm(source, rules)` は受理時だけモジュールバイト列を返す。型セクションは関数ごとに一つの `(i32 x P)->i32` エントリを持ち、全関数を宣言順に export し、`memory` も export する。すべての ULEB/SLEB は正準の最小表現である。CPU の `program_reference_module(plan)` はテスト比較専用で、GPU 経路の代行に使わない。

全経路 return 判定は CPU ドライバと同じく、`return` の後の到達不能文、`else` のない `if`、ゼロ回反復があり得る `for` を「確実に return」と数えない。関数本体が確実に return しないときは E0006 を関数末尾の `}` の開始バイトで返す。GPU が受理したソースについて、`v1.fool` の全公開関数の実行値を CPU Stage2/Stage3 と独立期待値で比較する。CPU Stage2/3 の LEB は 5 バイト固定なので、GPU の正準 LEB 出力とは生バイト一致を要求しない。

### 通常 API の ABI v2 統一と実験的な能力分離

`bootstrap.run` は C0 が S から作った Stage1 コンパイラを `bootstrap.abi`（`host10.mjs`）経由で呼び、通常の単一モジュール処理を ABI v2 に統一する。`bootstrap/host.mjs` を使う旧経路は `run_legacy`（旧 `ir`/`post`/トークンが必要な比較用）と `run_document`（`document=True` の独立宣言契約）に明示的に分ける。既定の `compile` / `compile_v2` の意味、Stage、配布物は変えない。`compile_pure` / `check_purity` は ADR §13 の能力分離を明示的に選ぶ実験モードで、解決済みの呼び出し先に基づき直接・間接の線形メモリプリミティブを拒否する。採用判断は Astra に残す。詳細は [docs/DRAFT12-ABI.md](../docs/DRAFT12-ABI.md)。


## Draft 13 追記（2026-12-24）

- `program_ir` の関数計画は `param_count`（物理 Wasm i32 引数数）、`logical_param_count`（ソース引数数）、`param_names`（ソース名）、`param_types`（`u32`/`bool`/`[u32]`）、`physical_param_types`、`return_type`（`u32`/`bool`）を持つ。`[u32]` は物理引数 (base byte address, length in elements) の 2 スロット。bool は Wasm i32（0/1）。
- 命令 `{"op":0x28,"imm":0}` は `i32.load`（align=2, offset=0、バイト列 `28 02 00`）。imm≠0 は未対応。`s[i]` は `i >= len` で `unreachable` trap。`len(s)` は長さスロット。添字は一度だけ評価する。
- `resume_at(s, len(s))` のような `i == len` での直接呼び出しは CPU Stage2/3 と GPU の両方で trap する共有境界であり、ホストは `i < len` を保証する。QA の直接呼び出しは PASS 分母に含めない。
- `program_ir` の 1 関数命令上限は 4096（WGSL `MAX_OUT` と一致）、呼び出し箇所は 128、論理引数は 32。`calls` は呼び出し出現順の 1 件ごと。`else if` は未対応（E0001）。
- 生成 lexer/parser の実行は CPU の Node/V8 Wasm ランタイム上で行い、GPU 上での実行ではない。Draft 13 QA の最終件数は [docs/DRAFT13-QA.md](../docs/DRAFT13-QA.md) を正とする。

## Draft 14 追記（2026-12-24）

- **字句→構文入力配列 ABI (`s, a, b, t`)**:
  - `s: [u32]` は UTF-8 生バイト列を 1 バイト = 1 u32（リトルエンディアン）で配置した配列、長さは要素数（= バイト数）。
  - `a, b, t: [u32]` はトークン添字の配列。`a[k]` は開始バイト、`b[k]` は排他的終了バイト（半開区間 `[a[k], b[k])`）、`t[k]` は `symbol(s, a[k], b[k])` の符号値。
  - `t` の符号化（`bootstrap/parser.fool:symbol`）: `0` 不正文字、`1` 数字、`2` 識別子、`3` `fn`、`4` `u32`、`5` `return`、`6` `true`、`7` `->`、`8` `bool`、`9` `==`、`10` `!=`、`11` `<=`、`12` `>=`、`13` `false`、`14` `if`、`15` `else`、`16` `for`、`17` `in`、`18` `let`、`19` `<<`、`20` `>>`、`21` `len`、`22` `..`、単一文字記号はその ASCII バイト値。
  - 配列の寿命は次の `memory.grow` または上書きまで有効。`memory.grow` 後は `Uint32Array` / `DataView` を再取得する。`at(t, i)` は `i >= len(t)` で番兵 `0` を返す。`resume_at(s, i)` は `i < len(s)` でのみ呼び、戻り値 `> len(s)` は失敗とする。
  - 構築規則は本番 [`bootstrap/host.mjs`](../bootstrap/host.mjs) と同一とし、`token_end(s, i) == 0`（空白・改行・語継続・2 文字演算子の 2 文字目）のみをスキップする。`kind == 4` の一括削除は禁止であり、無効文字は `t[k] = 0` として残し `validate` / `ext_validate` で診断する。`decimal(s, i, end, check)` は `check=false` の値 `1` と `check=true` のオーバーフロー通知 `1` を区別する。
- **範囲版と全体ラッパーの添字契約**:
  - `depth_at_r(t, lo, hi, i)`・`parent_at_r(t, d, lo, hi, i)`・`next_post_r(t, parents, lo, hi, i)` は半開区間 `[lo, hi)` を対象とし、`d` および `parents` は `lo` 起点（長さ `hi - lo`、`i - lo` 添字）である。
  - `parent_at(t, d, start, i)` は `parent_at_r(t, d, start, len(t), i)` へ委譲するため `d` は `start` 起点（長さ `len(t) - start`）、一方 `next_post(t, parents, i)` は `next_post_r(t, parents, 0, len(t), i)` へ委譲するため `parents` は `0` 起点（長さ `len(t)`）である。
- **空入力・診断優先順位・ホスト分担**:
  - 空入力（`len(t) == 0`）は `validate` により構文エラー `1`・位置 `0` を返す。診断優先順位は宣言ごとに `validate` / `ext_validate`（構文 1・数値範囲 4・重複仮引数 5・通常経路の未定義仮引数 3）が先で、後段の型検査（エラー 2）とは分離される。
  - ホスト（[`qa/draft14_runner.mjs`](../qa/draft14_runner.mjs)）は線形メモリ配置・配列マーシャリング・進行/循環/カナリア検査・結果正規化のみを担当し、字句・構文判定を JS で再実装せず、CPU 側の結果を GPU 側 Wasm へ渡さない。詳細は [docs/DRAFT14-GPU-PARSER-EXEC.md](../docs/DRAFT14-GPU-PARSER-EXEC.md)。

## Draft 18 追記（2026-12-26）

### ブラウザ WebGPU 検証の実行主体・観測項目・合否条件

- **実行主体の明示的分離（modes）**:
  - `static_audit`: `node qa/browser_smoke.mjs` による静的 WGSL 8,192 B `var<private>` 予算監査。
  - `browser_tokenize`: ブラウザ内 `navigator.gpu` で実 WGSL をコンパイルし、`tokenize` シェーダを dispatch / readback して、独立参照モデルと `kind`・`span` (`[start, end)`)・境界条件を照合する判定。dispatch 成功（`dispatch_ok`）と字句解析正しさ（`tokenize_correctness`）を別観測項目とする。
  - `browser_full_compile`: `server_reference` / `saved_replay` とは別コンテキストの隔離ページ（Service Worker 無効・静的資産 allowlist のみ読込・`context.route("**/*", ...)` でコンテキスト全体遮断・注入プローブ `/api/offline-probe` で `blocked=true` かつ `recorded=true` を実証）で、ブラウザ内 WebGPU の解析・生成経路を通して Wasm を生成・検証・実行し、SSOT コアシェーダ一致・入力編集による結果差・同一入力の 2 回バイト決定性・GPU 出力破損負例・GPU IR 破損負例・未改変 `1→8→16→67→72→116→203` ラダー・独立 Wasm 1.0 / ABI v2 検査を確認する判定。`offline_network_requests=None` を `[]` に丸めず、空バイト・破損・ABI 違反・すり替え出力・未実装・未実行をすべて `FAIL` または `UNAVAILABLE` とし、上流 `browser_full_compile=FAIL` 時は下流 `browser_g0_self_exec` / `browser_g0_fixed_point` を `PASS` にしない。
  - `browser_g0_self_exec`: ブラウザ内 WebGPU が生成した 203 関数 `G0` を別プロセスの Node `bootstrap/host10.mjs` 上で実行し、未見子プログラムをコンパイル・`WebAssembly.validate`・実行して期待値と照合する判定（`G0` の SHA-256 を上流と結び付ける）。
  - `browser_g0_fixed_point`: ブラウザ内 WebGPU が生成した 203 関数 `G0` から別プロセスの Node `bootstrap/host10.mjs` で `G0 → G1 → G2 → G3` を連鎖生成し、fresh CPU `Stage2/Stage3` と生バイト一致（`G1 == G2 == G3 == C2 == C3`）を確認する判定。
  - `physical_gpu`: `browser_tokenize` と `browser_full_compile` の双方で実際に dispatch した `GPUDevice` 証跡（`dispatched_device_evidence`）が `physical_gpu` と一致し PASS した場合のみ `PASS`。段階間でデバイス種別が不一致（例: 片方が `physical_gpu`、他方が `software_webgpu`/`unknown`）または `device.lost` 時は `FAIL`、任意モード時の物理 GPU 不在やフルコンパイル未実行は `UNAVAILABLE`。
  - `software_webgpu`: `browser_tokenize` と `browser_full_compile` の双方で実際に dispatch した `GPUDevice` 証跡がソフトウェアアダプタで一致し PASS した場合の合否。
  - `saved_replay`: 保存済み `G0` アーティファクト（`/api/saved-g0`）の検証・SHA-256 照合。ブラウザ内生成の成功に数えない。
  - `server_reference`: `/api/compile`（Python ホスト側の `bootstrap.compile_source` または保存 G0 + Node）による参照コンパイルおよび入力変更試験。ブラウザ GPU 生成の証拠にしない。
- **SSOT 静的 WGSL バンドルと 8 バインディング上限対応**:
  - `gpu/compiler/browser_bundle.py` はリポジトリの WGSL 正本と `language/v1.fool` 規則表のみから入力非依存の `wgsl_bundle.json` を決定的に出力し、入力ごとのトークン・IR・Wasm・期待値を埋め込まない。`maxStorageBuffersPerShaderStage = 8` を超えるシェーダは 3 バインディング（`fool_ro_pool` / `fool_rw_pool` / `fool_pool_meta`）へ機械的にパックする。詳細は [docs/DRAFT18-BROWSER.md](../docs/DRAFT18-BROWSER.md)。
- **必須モード選択と終了コード**:
  - CLI は `--require-mode <mode>`（複数指定可）、`--require-hardware`、`--static-only` で必須モードを明示する。
  - 終了コードは、必須モードに 1 件でも `FAIL` があれば `1`（`FAIL` は `UNAVAILABLE` より優先）、`FAIL` がなく必須モードに 1 件でも `UNAVAILABLE` があれば `77`、全必須モードが明示的に `PASS` のときのみ `0` とする。`status != "FAIL"` だけで `PASS` にしてはならない。
- **厳格な FAIL 分類**:
  - ブラウザ起動後の例外、`pageerror`、シェーダコンパイルエラー、`device.lost`、`uncapturederror`、タイムアウト、不正 JSON、必須ケースの欠落・重複・空配列、入力変異試験の欠落はすべて `FAIL`（終了コード `1`）とする。
- **アダプタ分類契約（`classifyAdapter`）**:
  - `physical_gpu` / `software_webgpu` / `unknown` の 3 値に分離する。空または情報不足の `adapter.info` は `unknown` とし、`software_webgpu` にも `physical_gpu` にも昇格させない。`isFallbackAdapter` の欠落を `false` の証拠にしない。既知の実機情報とソフトウェア識別子または `isFallbackAdapter === true` が矛盾する場合も `unknown`（非 hardware）とする。
  - `physical_gpu` 必須時は SwiftShader 強制フラグ（`--use-angle=swiftshader` 等）および `requestAdapter({ forceFallbackAdapter: true })` 再要求を禁止し、実際に dispatch した `GPUDevice` の証跡で判定する。
- **CI の分離**:
  - 静的監査・単体試験（`cpu-required`）とブラウザ統合実行（`browser-integration`）を別ジョブに分離し、ブラウザ実行ジョブの欠落や未実行をブラウザ成功として扱わない。

## Draft 19 追記（2026-12-26）

### ページ内 `WebAssembly.instantiate` 実行と Node `host10.mjs` の明示的分離

- **`execution_host` フィールド**: ブラウザ生成 `G0` の検証結果は、Node.js 別プロセス（`bootstrap/host10.mjs`）実行を `execution_host: "node_host10"`、隔離ブラウザページ内 `WebAssembly.instantiate` 直接実行を `execution_host: "browser_inpage_webassembly"` として必ず分離記録する。
- **`browser_g0_inpage_exec`**: 隔離ページ内 `WebAssembly.instantiate` でブラウザ生成 203 関数 `G0` を実行し、ABI v2 の 7 契約（`MAX_SOURCE_BYTES=4,194,304` 番兵 `0xffffffff`、空入力 `status=2`、`capacity<32`・`capacity>=32` 容量不足、`HEADER_BYTES+result_len` 境界リトライ、`memory.grow` 後の TypedArray ビュー再取得、5 回連続再利用・`compiler_grew_memory=false`）および固定シード（`20261226`）＋実行時生成入力による差分テスト（定数・分岐・ループ・配列・呼出・整数境界・シフト `0/1/31/32/33`・診断 `1..7`）が fresh CPU `Stage2` と一致することを検証する。不一致時は `minimal_failing_input` を出力して `FAIL` とする。
- **`browser_g0_inpage_fixed_point`**: 隔離ページ内 `WebAssembly.instantiate` のみで `G0(S) → G1 → G2 → G3` を連続生成し、生バイト列が fresh CPU `Stage2 / Stage3` と一致（`G1 == G2 == G3 == C2 == C3`）することを検証する。途中で停止した場合は `last_completed_generation`・`halted_at`・メモリ高水位・エラー内容を記録して `FAIL` とする。
- **`browser_gpu_optimization`**: 同一マシン・同一入力・ウォームパイプライン上で、最適化前（`batchFrontSteps=1`）と最適化後（`batched_pir_front_command_encoding`, `wgsl_modified=false`）の出力 SHA-256 バイト一致および `readbacks` / `queue_submits` 削減を検証する。詳細は [docs/DRAFT19-INPAGE-EXEC.md](../docs/DRAFT19-INPAGE-EXEC.md)。


