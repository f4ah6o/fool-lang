# targets（担当 E: 実行ターゲット）

共有契約 1.0 の型付き正規化 IR 一つから、Wasm・WGSL・Lean 4 を生成し、
Wasm と WGSL を実際に実行して u32 の結果を読み戻す。生成器は IR の構造だけを
たどり、例の答えや特定の式を埋め込まない。

## 公開 API（`import targets`、実行基点 `fool/`）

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
  戻る。式は `+` と `*` を括弧で明示し、`u32` 演算の 2^32 を法とする折り返しを使う。
  WGSL に出す識別子は `inputs`・`outputs`・`main`・`gid`・`x` の固定 5 個だけで、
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

## 試験

```sh
cd fool
.venv/bin/python -m targets.test_targets
```

終了コードは 0（全 PASS）、1（FAIL あり）、77（Node / wgpu / Lean の必須依存が
欠けて未実行あり）。個別の依存が無い場合は該当群を SKIP として集計し、成功終了では
隠さない。Lean は `FOOL_LEAN`、次に `PATH` 上の `lean`、次に
`fool/.cache/lean/bin/lean` を探す。Node は `FOOL_NODE` か `PATH` 上の `node`。

試験内容（2026-12-23 時点で 21 件すべて PASS、内訳は 4 群 + 実結合 1 件）:

- `ir`（4 件）: 不正 IR・不正入力の拒否、型 ID への `True`/`1.0` 等の厳密拒否、
  単一要素リスト、参照値と手書き期待値の一致。
- `wasm`（4 件）: 契約例 `[3, 2147483648] -> [7, 1]`、手書き 6 例、
  固定シード乱数 24 式（深さ 1〜5、辺値リテラル・辺値入力）、WABT `wasm-validate`。
- `wgsl`（6 件）: 契約例、手書き 6 例、workgroup 境界
  （入力長 0,1,2,7,31,32,63,64,65,127,128,129,191,192,193,1000）、
  乱数 24 式、生成物が答えを埋め込んでいないことの確認、固定識別子が WGSL の
  キーワード・予約語と重ならないことと、IR 名に `loop`・`override`・`struct` や
  改行を含む場合も実 GPU で正しく動くことの確認。
- `lean`（6 件）: `emit_lean` の形、`proofs/GeneratedExamples.lean` が生成器出力と
  一致すること、3 つの Lean ファイルのコンパイルと `#print axioms`、
  乱数 24 式 × 6 入力 = 144 点の `#eval` を独立計算と照合、
  23 種の引数名（`where`・`unif_hint`・`macro_rules` 等を含む）で束縛子が常に `x` に
  なり Lean がコンパイル・評価できること、13 種の異例な関数名（予約語・数字始まり・
  改行入り等）が ASCII に無害化されコード注入なくコンパイル・評価できること。
- `integration`（1 件、任意）: `frontend.analyze`（`reverse=False/True`）と
  `gpu.compiler.analyze` が実在する場合、その IR をそのまま 3 ターゲットへ渡し、
  期待値と一致すること・CPU と GPU の IR が一致することを確認する。
  D/C が無い環境では「未実行」と表示して E の必須判定には含めない。

## 限界と未実施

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

`fool/targets/` のみ: `__init__.py`, `ir.py`, `wasm.py`, `wasm_driver.mjs`,
`wgsl.py`, `lean.py`, `examples.py`, `gen_proofs.py`, `test_targets.py`,
`README.md`, `logs/`。`fool/proofs/GeneratedExamples.lean` は
`.venv/bin/python -m targets.gen_proofs` で再生成できる。
