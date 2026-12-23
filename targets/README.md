# targets（担当 E: 実行ターゲット）

共有契約 1.0 の型付き正規化 IR 一つから、Wasm・WGSL・Lean 4 を生成し、
Wasm と WGSL を実際に実行して u32 の結果を読み戻す。生成器は IR の構造だけを
たどり、例の答えや特定の式を埋め込まない。

## 公開 API（`import targets`、実行基点はリポジトリ直下）

| 関数 | 入力 | 出力 |
|---|---|---|
| `targets.run_wasm(ir, xs)` | 契約 IR の関数一つ、u32 のリスト | 結果の u32 リスト（`list[int]`） |
| `targets.run_wgsl(ir, xs)` | 同上 | 結果の u32 リスト（`list[int]`） |
| `targets.emit_lean(ir)` | 契約 IR の関数一つ | 自己完結した Lean 4 定義文字列 |
| `targets.emit_wasm(ir)` | 同上 | Wasm 1.0 バイナリ `bytes` |
| `targets.emit_wgsl(ir)` | 同上 | WGSL 計算シェーダ文字列 |
| `targets.lean_def_name(ir)` | 同上 | Lean 定義名 `fool_<関数名>` |
| `targets.eval_ir(ir, x)` | 同上、u32 一つ | Python 上の参照値（E 内の相互確認専用） |
| `targets.adapter_info()` | なし | `run_wgsl` が使う GPU アダプタ情報 |

`ir` は `{"name": str, "param": str, "body": <expr>}`。`analyze(...)["ir"]` の
唯一の要素をそのまま渡せる（長さ 1 のリストも受理する）。それ以外の個数は拒否する。

### 受理する IR（契約 1.0 の範囲）

```text
<expr> ::= [1, 1, <expr>, <expr>]          Add : u32 × u32 -> u32
         | [2, 1, <expr>, <expr>]          Mul : u32 × u32 -> u32
         | ["lit", 1, n]                   0 ≤ n < 2^32
         | ["arg", 1, 0]                   唯一の u32 引数
```

未知の意味 ID、型 ID の不一致、bool リテラル、負数・2^32 以上のリテラル、
引数番号 1 以上、フィールド欠落は `targets.IrError`（`ValueError` の派生）で拒否する。
型 ID・意味 ID・引数番号・リテラル値は厳密な整数（`int` かつ `bool` でない）に限り、
`True` や `1.0` のような値は値が 1 に等しくても受理しない。
`xs` の各要素も 0 ≤ x < 2^32 の整数（bool を除く）に限る。

## 各ターゲットの意味

- **Wasm**（`wasm.py`）: モジュールは型 `(i32) -> i32`、関数一つ、1 ページの
  `memory` を公開し、IR の関数名で関数を export する。`i32.add` と `i32.mul` は
  32 ビットのビット演算で、u32 の 2^32 を法とする加算・乗算と同じ。リテラルは
  0 以上 2^31 未満ならそのまま、それ以上は符号付き i32 として SLEB128 に符号化する。
  `run_wasm` は Node.js の V8 WebAssembly を独立した検証器・実行器として使い、
  `WebAssembly.validate` ののちインスタンス化し、結果を `>>> 0` で u32 に読み戻す。
  トラップや検証失敗は `RuntimeError`。WABT の `wasm-validate` でも別途検証できる。
- **WGSL**（`wgsl.py`）: `@group(0) @binding(0)` の読み取り専用 storage buffer
  `inputs: array<u32>` と `@binding(1)` の `outputs: array<u32>` を使う計算シェーダ。
  `@workgroup_size(64)`、`gid.x >= arrayLength(&outputs)` の余剰起動は何も書かずに
  戻る。`u32` 演算の 2^32 を法とする折り返しを使う。式の出力は IR の二分木の高さ
  （葉から根までの二項演算ノード数。葉は 0、`+`/`*` が 1 段ごとに 1）で二形を選ぶ。
  - 高さ ≤ `WGSL_NESTED_LIMIT`（192）: `+` と `*` を括弧で明示した単一式
    `outputs[gid.x] = (...);` を出す。契約 1.0 の従来出力とバイト単位で同一。
  - 高さ > 192: 後順走査で二項演算ごとに一時変数 `let t0: u32 = ...;` を並べ、
    最後に `outputs[gid.x] = tN;` を出す。括弧の入れ子は 1 に固定される。
    たとえば 194 項の左結合加算は `let t0: u32 = x + x;` から `let t192` まで、
    1024 項では `t0`〜`t1022` を出す。乗算鎖・Add/Mul 混合・右結合鎖・共有 DAG も
    同じ一時変数経路を通る（一時変数は二項演算ノードごとに 1 個）。
  理由: 実測で Metal（Apple M4、wgpu 0.33.0）は括弧入れ子 257（258 項の左結合加算）まで
  コンパイルし、258（259 項）で `bracket nesting level exceeded maximum of 256` になる。
  192 は安全側のしきい値で、高さ 192 の 193 項鎖は括弧形のまま実 GPU で実行できる。
  WGSL に出す識別子は固定 5 個の `inputs`・`outputs`・`main`・`gid`・`x` と、
  高さ > 192 のときだけ生成する一時変数 `t0`, `t1`, ...（`t` + 連番）である。
  いずれも WGSL のキーワード・予約語ではない。IR の関数名・引数名は WGSL の
  識別子には使わず、ASCII 英数字と `_` 以外を `_` に置換したヘッダコメントにのみ現れる。
  `run_wgsl` は wgpu でシェーダをコンパイルし、入力を storage buffer に置き、
  dispatch し、結果バッファを読み戻して little-endian の u32 として復号する。
  CPU 側で式を評価する経路はない。`xs` が空なら dispatch せず `[]` を返す。
  この環境のアダプタは `backend_type='Metal'`, `device='Apple M4'`,
  `adapter_type='IntegratedGPU'`（wgpu 0.33.0、実 GPU）。
- **Lean 4**（`lean.py`）: `import Init.Data.BitVec.Basic` を含む自己完結な断片を返す。
  定義は `def fool_<名前> (x : BitVec 32) : BitVec 32 := <項>`。
  束縛子は常に固定の `x` とし、IR の引数名は Lean には出力しない。これにより
  `where`・`unif_hint`・`macro_rules` など Lean の予約語・予約トークンが引数名に
  来ても解析が壊れない。定義名は `fool_` + 関数名の ASCII 英数字・`_` 以外を `_` に
  置換したもので、先頭に `_` を補う場合がある。関数名もヘッダコメントでは同じ
  置換後の形だけを使い、改行などで Lean のコマンドを注入できない。リテラルは
  `BitVec.ofNat 32 n`、`Add` は `+`、`Mul` は `*`。`BitVec 32` の `+`・`*` は
  2^32 を法とする加算・乗算なので、Wasm/WGSL の u32 意味論と一致する。
  シフトは生成しない（契約 1.0 の IR にシフト演算がない）。`mul32` の証明で使う
  `>>>`・`<<<` の意味は `proofs/README.md` に記す。

## Flat IR v2（`targets/flat_ir.py`、Draft 09 追加）

旧式木（契約 1.0 の入れ子リスト／`targets.ir` の型付き `Function`・`Bin`・`Lit`・`Arg`）と、
版付きのフラットなノード表を**再帰を使わず双方向変換**する。既存の `targets.run_wasm`・
`targets.emit_wasm`・`targets.emit_wgsl`・`targets.emit_lean` の旧互換経路は変更していない。

### スキーマ

- `FLAT_IR_FORMAT = "fool-flat-ir"`、`FLAT_IR_VERSION = 2`。異なる format/version は拒否する。
- ノード `FlatNode(id, kind, sem, type, operands, value, pos)`:
  - `id`: `FlatModule.nodes` の添字＝安定 ID。同じ入力からは毎回同じ ID 列になる。
  - `kind`: `"lit"`（リテラル）／`"arg"`（引数）／`"op"`（二項演算）。
  - `sem`: 意味 ID。リテラル・引数は `0`、演算子は契約と同じ `ADD=1`・`MUL=2`。
  - `type`: 型 ID。契約 1.0 の `U32=1` のみ。
  - `operands`: `lit`/`arg` は `()`、`op` は `(left_id, right_id)`。オペランド ID は必ず親より小さい。
  - `value`: `lit` は u32 値（0..2^32-1）、`arg` は引数番号（契約 1.0 では `0`）、`op` は `0`。
  - `pos`: ソースのバイト半開区間 `(start, end)` または `None`（合成ノード）。位置は注釈であり
    `raise` では復元しない。`lower_function(..., positions=...)` は `id(式ノード)` をキーにする。
- 関数 `FlatFunction(name, param, nodes, root, start, end)`: `nodes` はモジュール表の連続区間
  `[start, end)`。`root == end - 1`、全非 root ノードは誰かのオペランドとして参照される。
- モジュール `FlatModule(version, format, nodes, functions)`: `functions` は宣言順、区間は 0 から
  隙間なく連結。`boundaries` は `(start, end, root)` の列。`nodes` は各関数ノードの連結。
- JSON 形 `flat_to_dict` / `flat_from_dict`: `{"format","version","nodes":[{id,kind,sem,type,
  operands,value,pos}],"functions":[{name,param,root,start,end}]}`。

### 順序と往復

- ノード順は**決定的な左→右 DFS 後置順**（左部分木、右部分木、演算子）。同じ Python オブジェクトを
  共有するノード（DAG）は 1 回だけ出力し、`raise_function` は同じ共有を保つ型付き木を返す。
- `lower_function(raise_function(flat)) == flat`（`pos` を除く）、
  `raise_function(lower_function(tree)) == tree`（型付き木）、
  `raise_ir(lower_function(ir_dict)) == ir_dict`（木形の契約 dict）。
- 契約 dict は共有をリストオブジェクトの再利用で表すが、`targets.ir.check_function` は dict を
  検証する際に共有を木へ展開する。したがって DAG の共有は型付き木 API 経由でのみ保たれる
  （`raise_ir` した dict を旧経路へ渡すと、手書きの共有リストと同じく展開されて実行される）。
- 構造検査を通っても DFS 後置順でない非正準の表（例: `a,b,ab=op(a,b),c,d=op(c,ab)`）は
  `raise_function` / `check_flat_function` / `flat_from_dict` が `IrError` で拒否する。
  前方参照・自己参照・孤児・ID の飛び・型/意味 ID 不正・リテラル範囲外・引数番号非 0 も拒否。

### API（すべて反復。式の深さで Python 再帰を使わない）

| 関数 | 入力 → 出力 |
|---|---|
| `lower_function(ir, *, positions=None)` | 契約 dict／1 要素リスト／型付き `Function` → `FlatFunction`（ID は 0 から） |
| `raise_function(flat)` | `FlatFunction` → 型付き `targets.ir.Function`（共有保持） |
| `raise_ir(flat)` | `FlatFunction` → 契約の入れ子リスト dict |
| `lower_module(functions, *, positions=None)` | 関数列 → `FlatModule`（グローバル安定 ID、関数境界） |
| `raise_module(module)` / `raise_ir_module(module)` | `FlatModule` → 型付き木列／契約 dict 列 |
| `check_flat_function(flat)` / `check_flat_module(module)` | 構造と正準後置順を検査し引数を返す（不正は `IrError`） |
| `flat_to_dict(module)` / `flat_from_dict(data)` | 版付き JSON 互換 dict との相互変換 |
| `eval_flat(flat, x)` | `FlatFunction` または単一関数 `FlatModule` と u32 入力 → u32 結果 |

`eval_flat` は値表方式の前進スキャン: 各ノードは既に計算済みのオペランド値
`values[id - start]` を読み、`lit` は値を、`arg` は入力を、`op` は `ADD` なら
`(a + b) mod 2^32`、`MUL` なら `(a * b) mod 2^32` を書く。共有ノードは 1 回だけ計算し
両親が同じ値を読むため DAG でも成立する。木（共有なし）ではスタック機械評価と一致する。

### 検証範囲（`targets/tests/test_flat_ir.py`、11 件すべて GPU 不要）

- 手書き例 `1+x*2` の完全なノード表、リテラル境界、単一葉。
- 固定シード乱数 40 式の往復・安定 ID・`eval_flat == eval_ir == 独立計算`。
- 加算・乗算は値が可換なので、**オペランド順はノード表・ID・後置順序で検査**する
  （`4294967295+x` と `x+4294967295`、`(1+x)*2` と `1+x*2`、左結合と右結合）。
- 共有 DAG（`d=d+d` 12 回で 4096*x、13 ノード）の共有保持・1 回評価・展開時の一致。
- 左結合 10,000 項（20,001 ノード）と右結合 5,000 項、平衡木 2,048 葉の lower/raise/eval/JSON を
  既定の再帰上限のまま実行。深い入れ子リストの `==` 比較は CPython 側が再帰するため、
  深い往復は再 lower で構造を検証する。
- モジュール境界・グローバル安定 ID・位置アノテーション・版違い拒否・不正表（型・意味ID・前方参照・自己参照・孤児・ID 飛び・非正準順など）の拒否。
- 旧経路のバイト一致: `raise_ir(lower_function(ir))` に対する `emit_wasm`・`emit_wgsl`・
  `emit_lean` が元の `ir` と同一バイト列。共有 DAG も手書き共有リストと同じ出力。
- `wasm` 群 1 件: 起こした契約 dict を Node V8 の `targets.run_wasm` で実行し独立計算と一致。

## 試験

```sh
.venv/bin/python -m targets.test_targets          # 全試験（実 GPU を含む）
.venv/bin/python -m targets.test_targets --cpu    # GPU 不要の CPU 必須群だけ
.venv/bin/python -m targets.tests.test_flat_ir    # Flat IR v2 の単体実行
```

終了コードは 0（全 PASS）、1（FAIL あり）、77（Node / wgpu / Lean の必須依存が
欠けて未実行あり）。個別の依存が無い場合は該当群を SKIP として集計し、成功終了では
隠さない。Lean は `FOOL_LEAN`、次に `PATH` 上の `lean`、次に
`.cache/lean/bin/lean` を探す。Node は `FOOL_NODE` か `PATH` 上の `node`。
`--cpu` は GPU アダプタを探索せず、収集件数が下限を下回る／必須依存が欠ける場合は
緑にせず非ゼロ終了する（2026-12-23 時点の下限 41 件）。

試験内容（2026-12-23 の Draft 09 追補時点で **49 件すべて PASS**、内訳 ir 24・wasm 7・
wgsl 8・lean 9・integration 1。`--cpu` は 41 件収集・全 PASS、GPU 未使用）:

- `ir`（11 件）: 不正 IR・不正入力の拒否、型 ID への `True`/`1.0` 等の厳密拒否、
  単一要素リスト、参照値と手書き期待値の一致。深い式の回帰 7 件として、左結合加算
  n=1,999,1000,1001,1024 の `check_function`・`eval_ir`・3 生成・`fn_to_dict` 再生成、
  深い括弧 1023 受理と 1024 拒否、平衡木 1024/1025 葉、1025 項の E0006
  （`args: ["1024"]`、`ir: []`）、右結合加算 513 項受理と 514 項 E0006、
  左自己循環・右自己循環・相互循環・深さ 3000 の不正葉が RecursionError でなく
  決定的な `IrError` になること、共有 DAG の受理、WGSL 高さ境界（193 項は入れ子、
  194 項は一時変数）、flat 経路の乗算（194/1024 項）・Add/Mul 混合（300 積）・
  右結合加算/乗算（513 項）・共有 DAG（300 項）の生成と評価。
- `wasm`（6 件）: 契約例 `[3, 2147483648] -> [7, 1]`、手書き 6 例、
  固定シード乱数 24 式（深さ 1〜5、辺値リテラル・辺値入力）、WABT `wasm-validate`。
  深い式 2 件として、左結合加算 1/999/1000/1001/1024・括弧 1023・平衡木 1024/1025 葉と、
  flat 経路の乗算 194/1024・Add/Mul 混合 300・右結合加算/乗算 513・共有 DAG 300 を
  `emit_wasm` → WABT 検証 → Node V8 `run_wasm` で n*x・x^n・300*x*x の期待値と照合。
- `wgsl`（8 件）: 契約例、手書き 6 例、workgroup 境界
  （入力長 0,1,2,7,31,32,63,64,65,127,128,129,191,192,193,1000）、
  乱数 24 式、生成物が答えを埋め込んでいないことの確認、固定識別子が WGSL の
  キーワード・予約語と重ならないことと、IR 名に `loop`・`override`・`struct` や
  改行を含む場合も実 GPU で正しく動くことの確認。深い式 2 件として、実 GPU
  （Metal / Apple M4）で左結合加算 1/193/194/259/999/1000/1001/1024・括弧 1023・
  平衡木 1024/1025 葉、および flat 経路の乗算 194/1024・Add/Mul 混合 300・
  右結合加算/乗算 513・共有 DAG 300 を実行し期待値と照合。193 項は入れ子形の上限、
  194 項は一時変数形の最初、259 項は旧入れ子形が Metal で落ちた最小の鎖である。
- `lean`（8 件）: `emit_lean` の形、`proofs/GeneratedExamples.lean` が生成器出力と
  一致すること、3 つの Lean ファイルのコンパイルと `#print axioms`、
  乱数 24 式 × 6 入力 = 144 点の `#eval` を独立計算と照合、
  23 種の引数名（`where`・`unif_hint`・`macro_rules` 等を含む）で束縛子が常に `x` に
  なり Lean がコンパイル・評価できること、13 種の異例な関数名（予約語・数字始まり・
  改行入り等）が ASCII に無害化されコード注入なくコンパイル・評価できること。
  深い式 2 件として、左結合加算 1/999/1000/1001/1024・括弧 1023・平衡木 1024/1025 葉、
  および flat 経路の乗算 194/1024・Add/Mul 混合 300・右結合加算/乗算 513・共有 DAG 300 の
  生成定義を 1 ファイルにまとめて Lean でコンパイル（rc=0）し、各定義を x=3 と
  x=2^32-1 で `#eval` して期待値と照合。生成成功・コンパイル成功・評価成功を区別する。
- `ir` の追加 10 件と `wasm` の追加 1 件は Flat IR v2 の回帰（上記「Flat IR v2」）。
  残りの追加分（ir 3、lean 1）は Draft 09 の他担当（G の Lean 意味一致など）による。
- `integration`（1 件、任意）: `frontend.analyze`（`reverse=False/True`）と
  `gpu.compiler.analyze` が実在する場合、その IR をそのまま 3 ターゲットへ渡し、
  期待値と一致すること・CPU と GPU の IR が一致することを確認する。
  D/C が無い環境では「未実行」と表示して E の必須判定には含めない。

## 限界と未実施

- 深い式の範囲: frontend の上限は式の経路ノード数 1024 のままで、1025 項の左結合加算・
  1024 対の括弧・514 項の右結合加算は E0006（`ir: []`）である。targets 側に独自の
  深さ上限はなく、検証・評価・再エンコード・3 生成は Python の再帰を使わない。
  今回の実測は frontend が受理する式（左結合加算 1024 項、右結合加算/乗算 513 項、
  括弧 1023 対、平衡木 1025 葉）と、手書き IR の共有 DAG 300 項・深さ 3000 の不正葉まで。
  任意の巨大 IR、他の GPU ドライバ・ソフトウェアアダプタ、Lean の全入力に対する証明は
  対象外である。
- E の生成対象は契約 1.0 の IR（一引数 u32 関数、`Add`・`Mul`・リテラル・引数）に
  限る。`if`・`for`・代入・シフト・`[u32]`・`load8_u`・契約は IR に無いため生成しない。
  したがって `mul32` や `red_at` の本体をこの生成器でコンパイルした、という主張は
  しない。両者は Lean のモデル上で証明する（`proofs/README.md`）。
- 乱数試験は固定シードの標本であり、全 IR に対する生成器の正しさの機械証明ではない。
- Wasm の実行は Node の V8 のみ。`wasmtime` は `.venv` に無いため未使用。
  `wasm-interp` など他のエンジンでの実行は未実施。Wasm の実行時間や速度は測定しない。
- WGSL は実 GPU で実行して読み戻すが、GPU 上のコンパイルを GPU 自身に解析させる
  担当は C（`gpu/compiler/`）であり、E は wgpu のシェーダコンパイル成否と結果だけを
  扱う。ソフトウェアアダプタ（Lavapipe 等）では未試験。
- Lean 生成定義の「具体的な入力での一致」は `decide` と `#eval` で確認するが、
  生成された定義が IR の表示的意味論と全入力で一致する証明は機械化していない。
  普遍証明の対象は `mul32` の BitVec 32 アルゴリズムと `red_at` の境界モデルである。

## 変更ファイル

`targets/` のみ: `__init__.py`, `ir.py`, `flat_ir.py`（Draft 09 新規）, `wasm.py`,
`wasm_driver.mjs`, `wgsl.py`, `lean.py`, `examples.py`, `gen_proofs.py`,
`test_targets.py`, `tests/__init__.py`, `tests/test_deep_expr.py`,
`tests/test_flat_ir.py`（Draft 09 新規）, `README.md`, `EVIDENCE.md`, `logs/`。
`proofs/GeneratedExamples.lean` は `.venv/bin/python -m targets.gen_proofs` で再生成できる。
