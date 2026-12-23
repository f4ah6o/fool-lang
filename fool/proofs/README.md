# proofs（担当 E: Lean 4 による検証）

Lean 4.24.0（`fool/.cache/lean/bin/lean`、arm64-apple-darwin）で検査した。
Mathlib は使わず、Lean コアの `Init.Data.BitVec.Basic` と標準 Nat 補題だけを使う。
`sorry`・`admit`・独自公理は無い。依存公理は各ファイル末尾の `#print axioms` で表示する。

## ファイルと実行コマンド

```sh
cd fool
export PATH=$PWD/.cache/lean/bin:$PATH
lean proofs/Mul32.lean              # 終了コード 0
lean proofs/RedAt.lean              # 終了コード 0
lean proofs/GeneratedExamples.lean  # 終了コード 0
.venv/bin/python -m targets.test_targets   # 上記 3 ファイルもコンパイルして検査
.venv/bin/python -m targets.gen_proofs     # GeneratedExamples.lean を再生成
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
