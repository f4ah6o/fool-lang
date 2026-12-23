# proofs（Lean 4 による検証。§1–3 は Draft 08 まで、§4 `IrSemantics.lean` は Draft 09 担当 G）

Lean 4.24.0（`.cache/lean/bin/lean`、arm64-apple-darwin）で検査した。
Mathlib は使わず、Lean コアの `Init.Data.BitVec.Basic` と標準 Nat 補題だけを使う。
`sorry`・`admit`・独自公理は無い。依存公理は各ファイル末尾の `#print axioms` で表示する。

## ファイルと実行コマンド

```sh
export PATH=$PWD/.cache/lean/bin:$PATH
lean proofs/Mul32.lean              # 終了コード 0
lean proofs/RedAt.lean              # 終了コード 0
lean proofs/GeneratedExamples.lean  # 終了コード 0
.venv/bin/python -m targets.test_targets   # 上記 3 ファイルもコンパイルして検査
.venv/bin/python -m targets.gen_proofs     # GeneratedExamples.lean を再生成

# IrSemantics.lean は GeneratedExamples.lean を import するため olean を作る
mkdir -p /tmp/fool-lean-olean
lean -o /tmp/fool-lean-olean/GeneratedExamples.olean proofs/GeneratedExamples.lean
LEAN_PATH=/tmp/fool-lean-olean lean proofs/IrSemantics.lean   # 終了コード 0
```

`GeneratedExamples.lean` は `targets.emit_lean` の出力（6 個の定義）と、
`targets/examples.py` の手書き期待値に対する `by decide` の検査からなる。
生成物と生成器出力が一致することも `test_targets.py` が確認する。

## 1. `Mul32.lean` — §12.1 の `mul32` の全入力一致

### 証明の対象

仕様 §12.1 のソース

```fool
fn mul32(a: u32, b: u32) -> u32 {
  let acc: u32 = 0
  for i in 0..32 {
    if ((b >> i) & 1) == 1 {
      acc = acc + (a << i)
    }
  }
  return acc
}
```

を、`BitVec 32` 上の明示的なモデルに写したもの:

- `step a b i acc := if ((b >>> i) &&& 1#32) = 1#32 then acc + (a <<< i) else acc`
- `run a b k acc` は `i = 0, ..., k-1` を順に適用（`run a b 0 acc = acc`、
  `run a b (k+1) acc = step a b k (run a b k acc)`）。
- `mul32 a b := run a b 32 0#32`。

`BitVec 32` の意味（幅 32 のビット列、値は `toNat : {0,…,2^32-1}`）:

| 演算 | 意味 |
|---|---|
| `x + y` | `(x.toNat + y.toNat) % 2^32`（2^32 を法とする加算、桁上がりを捨てる） |
| `x * y` | `(x.toNat * y.toNat) % 2^32`（2^32 を法とする乗算） |
| `x <<< k` | 論理左シフト。`k < 32` では `(x.toNat * 2^k) % 2^32` |
| `x >>> k` | 論理右シフト。`k < 32` では `x.toNat / 2^k`（切り捨て） |
| `x &&& y` | ビットごとの論理積。`x &&& 1#32` の値は `x.toNat % 2` |

シフト量は仕様 §3.3 では下位 5 ビットを使う。この証明のループでは
`i = 0, ..., 31` のみを扱うので、Lean の `<<< i`・`>>> i` と下位 5 ビットの規則は
この範囲で一致する。32 以上のシフト量はモデルに現れない。

### 反復不変条件と定理

- `bitAt b k := (b.toNat / 2^k) % 2`
- `bit_test`: `((b >>> k) &&& 1#32) = 1#32 ↔ bitAt b k = 1`
- `mod_pow_succ`: `B % 2^(k+1) = B % 2^k + 2^k * ((B / 2^k) % 2)`
- `mod_step`: ビットが 1 のとき `acc + A*(B % 2^k) + A*2^k` を足すことは
  `acc + A*(B % 2^(k+1))` を足すことに等しい（mod 2^32）。
- **`run_invariant`**（反復不変条件）:
  ```lean
  theorem run_invariant (a b : BitVec 32) (k : Nat) (hk : k ≤ 32) (acc : BitVec 32) :
      (run a b k acc).toNat
        = (acc.toNat + a.toNat * (b.toNat % 2 ^ k)) % 2 ^ 32
  ```
  仮定は `k ≤ 32` のみ（`a`, `b`, `acc` は任意の 32 ビット値）。
  証明は `k` の帰納。`k=0` は `b % 1 = 0` と `acc.toNat < 2^32`。段は
  `bit_test` で場合分けし、`BitVec.toNat_add`・`toNat_shiftLeft`・`Nat.add_mod`
  と `mod_step` で不変条件を保つ。
- **`mul32_eq_mul`**（主定理、全入力一致）:
  ```lean
  theorem mul32_eq_mul (a b : BitVec 32) : mul32 a b = a * b
  ```
  仮定は `a b : BitVec 32` のみ。`k=32, acc=0` を不変条件に代入すると
  `(0 + a.toNat * (b.toNat % 2^32)) % 2^32` で、`b.toNat < 2^32` より
  `b.toNat % 2^32 = b.toNat`。右辺は `BitVec.toNat_mul` により `a.toNat * b.toNat % 2^32`。
  `BitVec.toNat` の単射性で `BitVec` の等式に戻す。

`#print axioms mul32_eq_mul` の出力:
`'Fool.Mul32.mul32_eq_mul' depends on axioms: [propext, Classical.choice, Quot.sound]`。
いずれも Lean 標準の公理で、`sorryAx` や結論を仮定する独自公理は含まない。

具体例も同ファイルで `by decide` により検査する:
`mul32 4294967295 4294967295 = 1`、`mul32 0 4294967295 = 0`、
`mul32 4294967295 2 = 4294967294`。

### 範囲（証明していないこと）

- これは §12.1 のアルゴリズムを `BitVec 32` 上でモデル化したものの証明であり、
  B の Seed C0 がソース `mul32` を Wasm に正しくコンパイルすることや、
  その Wasm の実行結果の正しさは含まない（別担当・別課題）。
- E の `targets` は契約 1.0 の IR（一引数 u32、`Add`/`Mul` のみ）を対象とするため、
  `mul32` のソースを `targets` で生成した Wasm/WGSL ではない。
  `Mul32.lean` の `step`・`run` がソースの for/if/代入に対応することは目視の対応付けであり、
  ソース構文からモデルへの翻訳器は機械検証していない。

## 2. `RedAt.lean` — §6 `red_at` の境界安全性

### モデル

```fool
fn red_at(input: [u8], x: u32, y: u32, w: u32, h: u32) -> u32
requires x < w
requires y < h
requires input.len == 4 * w * h
{
  let idx: u32 = (y * w + x) * 4
  return load8_u(input, idx)
}
```

- 契約（`requires`）の値は仕様 §6 のとおり**数学的整数 `Nat`** として扱い、折り返さない。
- `input : List UInt8`、`input.length` が `input.len`。§3.4 により長さは u32 で
  表現可能、すなわち `input.length < 2^32` を明示的な仮定にする。
- `load8_u input idx` は全関数で、`idx < input.length` なら `.ok (input[idx])`、
  そうでなければ `.bounds` を返す。
- 本体の `idx` は 32 ビット機械演算のモデル
  `machineIdx x y w h := (BitVec.ofNat 32 y * BitVec.ofNat 32 w + BitVec.ofNat 32 x) * BitVec.ofNat 32 4`
  （`BitVec 32` の加算・乗算は 2^32 を法とする）で表す。

### 定理と仮定

- **`index_lt_length`**（数式の不等式）: `x < w`, `y < h`,
  `input.length = 4*w*h`, `input.length < 2^32` のとき
  `4 * (y*w + x) < input.length`。
  証明: `y*w + x < (y+1)*w`（`x < w`）`≤ h*w`（`y+1 ≤ h`）より
  `4*(y*w+x) < 4*(h*w) = 4*w*h = input.length`。
- **`intermediates_fit`**: 同じ仮定のとき
  `y*w < 2^32`、`y*w+x < 2^32`、`4*(y*w+x) < 2^32`、かつ
  `y*w ≤ 4*(y*w+x)`、`y*w+x ≤ 4*(y*w+x)`。
  すなわち各中間値は非負で最終添字以下であり、32 ビットに収まる。
- **`machineIdx_toNat`**: u32 引数の範囲（`y,w,x < 2^32`）と上記の契約・長さの
  仮定のとき、機械演算の結果の自然数値は折り返さず
  `(machineIdx x y w h).toNat = 4 * (y*w + x)`。
  `BitVec.toNat_add`・`toNat_mul`・`toNat_ofNat` と `Nat.mod_eq_of_lt` で
  各段の法が消えることを示す。
- **`red_at_safe`**（主定理）: `y,w,x < 2^32`、`x < w`、`y < h`、
  `input.length = 4*w*h`、`input.length < 2^32` のとき
  ```lean
  (machineIdx x y w h).toNat < input.length ∧
  load8_u input (machineIdx x y w h).toNat = .ok (input[(machineIdx x y w h).toNat]'…)
  ```
  つまり機械添字は範囲内で、`load8_u` は `Bounds` ではなくそのバイトを返す。
- 具体例: `machineIdx 1 0 2 1 = 4#32`（§7 の幅 2・高さ 1・座標 (1,0)）、
  `load8_u [10,…,17] 4 = .ok 14`。

`#print axioms` の出力は 4 定理とも
`[propext, Quot.sound]` のみ。`sorryAx` や独自公理は無い。

### 範囲（証明していないこと）

- `red_at` は `[u8]`・`load8_u`・契約を含み、E の `targets` が扱う契約 1.0 IR の外にある。
  したがってこの定理は **数式と `BitVec 32` の添字計算のモデル** についてのもので、
  `red_at` を Wasm/WGSL に生成して実行した結果や、生成コードの境界検査の実装が
  このモデルと一致することは証明していない。
- `x ≥ w` や `y ≥ h` のときの `Precondition` の伝達、幅・高さが 3 以上の Sobel への
  拡張、`load8_u` より先の読み取り順序などは対象外。
- 長さ `input.length < 2^32` は仕様 §3.4 の前提を明示的な仮定として置いている。

## 3. `GeneratedExamples.lean` — 生成 Lean 定義の具体例検査

`targets/examples.py` の 6 式（`f = 1+x*2`、`g = (1+x)*2`、
`poly = y*y+3*y+7`（IR の引数名は `y` だが、生成 Lean の束縛子は常に `x`）、
`wrap = 4294967295*4294967295+4294967295`、
右入れ子 `deep_right`、左入れ子 `deep_left`）について、
`targets.emit_lean` が返す定義そのものを並べ、手書き期待値に対する
`theorem check_<名前>_<入力> : fool_<名前> <入力>#32 = <期待値>#32 := by decide`
を 35 件置く。`#print axioms` は 6 代表定理すべて
`does not depend on any axioms`。これは生成定義の**具体例での**検査であり、
Lean 定義と IR の表示的意味論の全入力一致を機械証明したものではない。
`targets/test_targets.py` は別に乱数 24 式 × 6 入力 = 144 点を `#eval` で独立計算と照合する。

## 4. `IrSemantics.lean` — 旧式木（契約 1.0 型付き IR）・生成 Lean 定義・Flat IR v2 の評価一致

### 対象とモデル

`targets/ir.py` の検証を通る u32 式の形だけを Lean の帰納型 `Expr` にした。

```lean
inductive Expr where
  | lit (value : Nat)      -- ["lit", 1, value]（検証で 0 ≤ value < 2^32）
  | arg                    -- ["arg", 1, 0]（契約 1.0 は一引数）
  | add (left right : Expr) -- [1, 1, left, right]（Add）
  | mul (left right : Expr) -- [2, 1, left, right]（Mul）
```

- `eval : Expr → BitVec 32 → BitVec 32` は `targets.ir.eval_ir` の参照意味論を
  `BitVec 32` 上に写したもの。定数は `BitVec.ofNat 32 n`（値域内なので n のまま）、
  引数は入力 `x`、加算・乗算は 32 ビットで折り返す `+`・`*`。
- `Term` は `targets.lean._expr` が出力する項の文法
  （`BitVec.ofNat 32 n`、束縛子 `x`、`(a + b)`、`(a * b)`）。
  `denote : Term → BitVec 32 → BitVec 32` は生成定義の本体を Lean の評価どおりに
  解釈したもの。`compile : Expr → Term` は `_expr` の写像、`render : Term → String` は
  その出力文字列（両オペランドを括弧で包み演算子の前後に空白を置く）を再現する。
- 共有 DAG は同じ部分木を複製した木として扱う。`eval` は純粋なので評価値は変わらない。
  循環は `targets/ir.py` が拒否するため `Expr` に現れない。

### 定理と依存公理

`#print axioms` の出力（Lean 4.24.0、実際に実行して確認）:

| 定理 | 内容 | 依存公理 |
|---|---|---|
| `eval_lit_toNat` | `(eval (.lit n) x).toNat = n % 2^32` | `[propext]` |
| `eval_arg` | `eval .arg x = x` | なし（`rfl`） |
| `eval_add_toNat` | 加算は `(a.toNat + b.toNat) % 2^32` | `[propext]` |
| `eval_mul_toNat` | 乗算は `(a.toNat * b.toNat) % 2^32` | `[propext]` |
| **`compile_correct`** | `∀ e x, denote (compile e) x = eval e x` | `[propext]` |
| `compile_correct_ofNat` | 入力を `BitVec.ofNat 32 n` と書いた系 | `[propext]` |
| `compile_toNat` | 両者の `toNat` が等しい系 | `[propext]` |
| `fool_*_eq_denote`（6 件） | 実生成定義 = `denote (compile expr_*)`（`rfl`） | なし |
| `fool_*_eq_eval`（6 件） | `∀ x, fool_* x = eval expr_* x` | `[propext]` |

`compile_correct` は `e` と `x` に仮定を置かない全入力一致で、証明は `e` の帰納。
`lit`・`arg` は定義等式、`add`・`mul` は帰納仮説を両オペランドに適用する。
`sorry`・`admit`・独自公理・`native_decide` は使っていない。

実生成定義との接続: `GeneratedExamples.lean` を import し、`targets.emit_lean` が
出力した 6 定義 `fool_f`, `fool_g`, `fool_poly`, `fool_wrap`, `fool_deep_right`,
`fool_deep_left` そのものについて `fool_* = denote (compile expr_*)` を `rfl` で示す。
`expr_*` は `targets/examples.py` の `F`, `G`, `POLY`, `WRAP`, `DEEP_RIGHT`, `DEEP_LEFT`
の写し。さらに `render (compile expr_*)` が生成テキストの本体行と一致することを
`by decide` で 6 件検査する。したがって `fool_*_eq_eval` は「生成された Lean 定義そのもの」
についての全入力一致である。

### Flat IR v2（`targets/flat_ir.py`）との評価一致

E が確定した Flat IR v2（`format = "fool-flat-ir"`, `version = 2`、左→右 DFS 後置順、
安定 ID = ノード表の添字）のうち、値に影響する部分だけを Lean に写した。

```lean
inductive FlatNode where
  | lit (value : Nat)                 -- kind="lit", sem=0, operands=(), value=v
  | arg                               -- kind="arg", sem=0, operands=(), value=0
  | add (left right : Nat)            -- kind="op", sem=ADD=1, operands=(l,r)
  | mul (left right : Nat)            -- kind="op", sem=MUL=2, operands=(l,r)
```

- `scan x values k nodes` は `eval_flat` の前進スキャン。値表 `values : Nat → BitVec 32`
  の添字は安定 ID、ノード `k` は先行オペランドの値を読み、自分の値を `k` に書く。
  `evalFlat nodes root x := scan x (fun _ => 0) 0 nodes root` が返す `BitVec 32` の
  `toNat` が Python の `eval_flat(flat, x)` の返す u32 整数に対応する。
- `lowerFrom base e` は `targets.flat_ir._lower_typed` の木に対する規則
  （左部分木、右部分木、演算子ノードの順。オペランド ID は表内の絶対添字、根は末尾）を
  写したもの。`lower e := lowerFrom 0 e`。`renderFlat` は表を
  `id:lit v` / `id:arg` / `id:add l r` / `id:mul l r` の `;` 区切りにした比較用文字列。
- `nodeTree`/`buildTable` は `_build_typed` と同じく前進スキャンで各ノードの旧式木を作る。
  `nodeWF k n` は「演算子の 2 オペランドがノード自身の添字より小さい」、
  `WF k nodes` はその表全体への条件（`_check_structure` のオペランド規則）。

`#print axioms` の出力（実際に実行して確認）:

| 定理 | 内容 | 依存公理 |
|---|---|---|
| `lowerFrom_length_pos` | `∀ base, 0 < (lowerFrom base e).length` | `[propext, Quot.sound]` |
| `scan_append` | `scan` は表の連結に準同型 | `[propext, Quot.sound]` |
| `scan_preserves_below` | 添字 `k` からの走査は `k` 未満の値を変えない | `[propext, Quot.sound]` |
| `scan_single` | 1 ノードの走査はその添字にノード値を書く | `[propext]` |
| `scan_lowerFrom` | `lowerFrom base e` の根の添字の値は `eval e x`（任意の初期値表） | `[propext, Quot.sound]` |
| **`evalFlat_lower`** | `∀ e x, evalFlat (lower e) ((lower e).length - 1) x = eval e x` | `[propext, Quot.sound]` |
| `lower_length_pos` | `0 < (lower e).length` | `[propext, Quot.sound]` |
| `scan_build` | 任意の `WF` な表で、各添字の走査値 = そこに構築される木の `eval` | `[propext, Quot.sound]` |
| **`evalFlat_eq_eval_tree`** | `WF 0 nodes → root < nodes.length → evalFlat nodes root x = eval (buildTable … root) x` | `[propext, Quot.sound]` |

- **旧式木 → Flat IR**: `evalFlat_lower` は `e` と `x` に仮定を置かない全入力一致。
  証明は `e` の帰納で、`lowerFrom` の左・右部分木に帰納仮説を適用し、
  `scan_append` で走査を連結し、`scan_preserves_below` で左部分木の値を保つ。
- **Flat IR → 旧式木**: `evalFlat_eq_eval_tree` は共有ノード（同じオペランド ID を複数親が
  参照）や正準形でないトポロジカル順も含め、オペランドが先行する任意の表で
  `eval_flat` が再構成した木の `eval` と一致することを示す。正準性・到達可能性・
  単一根は評価に不要なので仮定しない（`WF` と根が範囲内であることだけ）。
- 固定 6 例（`exprF`, `exprG`, `exprPoly`, `exprWrap`, `exprDeepRight`, `exprDeepLeft`）に
  ついて、`renderFlat (lower expr_*)` が `targets.flat_ir.lower_function` の出力
  （`id:kind` 表記）と一致することを `by decide` で 6 件検査し、
  `evalFlat (lower expr_*)` の具体値も `by decide` で検査する。
- 実装との突き合わせ（コミットしない一時スクリプト、Lean 4.24.0 + 現在の
  `targets/flat_ir.py`）: 乱数 seed 20261223 で深さ ≤5 の木を 30 個生成し、
  Lean の `renderFlat (lower e)` と Python の `lower_function` 出力が 30/30 一致、
  Lean の `evalFlat` と Python の `eval_flat` が 30 木 × 7 入力 = 210 点で全一致
  （同じ 210 点で `eval_ir` とも一致）。`#print axioms` の検査は上記のとおり。

### 範囲（証明していないこと）

- `targets/flat_ir.py` の Python 実装そのもの（`lower_function`・`eval_flat`・
  `_check_structure`・`raise_function` 等）の全入力正しさは機械証明していない。
  Lean の `lowerFrom`/`evalFlat` はスキーマの写しであり、Python との一致は
  固定 6 例の `decide` と上記 30 木の一時照合で確認している。
- Flat IR の版・format 検査、`pos`（ソース位置）、`name`/`param`、モジュール境界の
  検証、`raise_function`/`flat_from_dict` の往復・非正準順の拒否は証明対象外。
  `evalFlat` は `start = 0` の関数区間を直接モデル化したもので、`start > 0` の
  スライスは添字を `start` だけ下げれば同じ走査になる（`lowerFrom base` はその形で
  定式化しているが、`start > 0` の `FlatFunction` からの変換は機械化していない）。
- Flat IR から生成する Wasm/WGSL/GPU 命令バイト列の正しさは対象外。本ファイルが
  保証するのは「旧式木の `eval`」「生成 Lean 定義の `denote`」「Flat IR の値表スキャン」
  の三者が u32 定数・引数・加算・乗算について同じ値になることである。

### 範囲（証明していないこと）

- `targets/lean.py` の Python 実装（`_expr` の非再帰スタック）が任意の IR に対して
  Lean の `compile`/`render` と同じ文字列を出すことは、6 固定例での一致と
  `targets/test_targets.py` の `#eval` 乱数照合（24 式 × 6 入力）で確認しているだけで、
  Python 実装の全入力正しさを機械証明したものではない。
- `render` した文字列を Lean のパーサ・elaborator が `denote` に解釈することは
  一般には証明していない。実生成定義 6 件は Lean が既に elaborate した項であり、
  `rfl` により `denote (compile expr_*)` と定義的に等しいことを使う。
- これは契約 1.0 の IR（u32 一引数、`Add`/`Mul` のみ）の意味論であり、
  フロントエンドの解析・`mul32` のソース・Wasm/WGSL 生成・Seed の正しさは対象外。
  `Mul32.lean`・`RedAt.lean`・`GeneratedExamples.lean` の範囲は上記のまま。
- Lean が使った標準公理は `propext`・`Quot.sound`（および既存 Mul32 の
  `Classical.choice`）だけで、`sorryAx`・`Lean.ofReduceBool`・結論を仮定する公理は
  含まれない。`by decide` はカーネル検査で、追加公理に依存しない。
