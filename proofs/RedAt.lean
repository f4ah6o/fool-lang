import Init.Data.BitVec.Basic

/-!
# `red_at`: boundary safety (specification §6)

Scope of this file (what is and is not proved):

* The contract (`requires`) is read in mathematical integers, as §6 demands.
* The body's index computation `(y * w + x) * 4` is modelled twice:
  first in `Nat` (the mathematical value), then in `BitVec 32` (the machine
  value with 32-bit wrap-around).  We prove that, under the contract, the
  machine computation does not wrap and its `toNat` equals the mathematical
  index.
* `load8_u` is modelled as a total function returning either the addressed
  byte or `Bounds`.  We prove that under the contract the result is the byte
  at index `4 * (y * w + x)`, never `Bounds`.
* This is a proof about the mathematical model of §6 and the `BitVec 32`
  index arithmetic.  It is *not* a proof about the generated Wasm or WGSL
  code: `red_at` uses `[u8]`, `load8_u` and contracts, which are outside the
  contract-1.0 IR (`Add`/`Mul` on one `u32` parameter) accepted by
  `fool.targets`.  Connecting generated code to this model is a separate
  refinement proof, not claimed here.
-/

namespace Fool.RedAt

/-- Observable result of `load8_u`. -/
inductive LoadResult where
  | ok (byte : UInt8)
  | bounds
  deriving DecidableEq

/-- `load8_u(input, idx)`: the byte at `idx` if `idx < input.len`, else Bounds.
`input.length` is the u32-representable length of §3.4. -/
def load8_u (input : List UInt8) (idx : Nat) : LoadResult :=
  match input[idx]? with
  | some byte => .ok byte
  | none => .bounds

/-- The body's `let idx: u32 = (y * w + x) * 4`, as 32-bit machine arithmetic. -/
def machineIdx (x y w _h : Nat) : BitVec 32 :=
  (BitVec.ofNat 32 y * BitVec.ofNat 32 w + BitVec.ofNat 32 x) * BitVec.ofNat 32 4

/-! ## Mathematical (non-wrapping) bounds -/

/-- Under the three `requires` clauses and the u32-representable length, the
mathematical index is strictly below the buffer length.  This is the
calculation of §6: `y*w + x < (y+1)*w ≤ h*w`, hence
`4*(y*w+x) < 4*w*h = input.len`. -/
theorem index_lt_length
    (input : List UInt8) (x y w _h : Nat)
    (hx : x < w) (hy : y < h) (hlen : input.length = 4 * w * h)
    (hlen32 : input.length < 2 ^ 32) :
    4 * (y * w + x) < input.length := by
  have hw : 0 < w := Nat.lt_of_le_of_lt (Nat.zero_le x) hx
  have hh : 0 < h := Nat.lt_of_le_of_lt (Nat.zero_le y) hy
  -- y * w + x < (y + 1) * w
  have h1 : y * w + x < (y + 1) * w := by
    rw [Nat.add_mul, Nat.one_mul]
    exact Nat.add_lt_add_left hx (y * w)
  -- (y + 1) * w ≤ h * w
  have h2 : (y + 1) * w ≤ h * w :=
    Nat.mul_le_mul_right w (Nat.succ_le_of_lt hy)
  have h3 : y * w + x < h * w := Nat.lt_of_lt_of_le h1 h2
  -- h * w ≤ 4 * (h * w) = 4 * w * h
  have h4 : h * w ≤ 4 * (h * w) := by
    have : h * w = 1 * (h * w) := (Nat.one_mul _).symm
    calc h * w = 1 * (h * w) := this
      _ ≤ 4 * (h * w) := Nat.mul_le_mul_right (h * w) (by decide)
  have h5 : 4 * (y * w + x) < 4 * (h * w) :=
    Nat.mul_lt_mul_of_pos_left h3 (by decide)
  have h6 : 4 * (h * w) = 4 * w * h := by ac_rfl
  have h7 : 4 * w * h < 2 ^ 32 := by rw [← hlen]; exact hlen32
  rw [hlen, ← h6]
  exact h5

/-- Every intermediate value of the body fits in u32 and is at most the final
index.  In particular there is no wrap-around in `y * w`, `y * w + x` or
`(y * w + x) * 4`. -/
theorem intermediates_fit
    (input : List UInt8) (x y w _h : Nat)
    (hx : x < w) (hy : y < h) (hlen : input.length = 4 * w * h)
    (hlen32 : input.length < 2 ^ 32) :
    y * w < 2 ^ 32 ∧
    y * w + x < 2 ^ 32 ∧
    4 * (y * w + x) < 2 ^ 32 ∧
    y * w ≤ 4 * (y * w + x) ∧
    y * w + x ≤ 4 * (y * w + x) := by
  have hidx := index_lt_length input x y w h hx hy hlen hlen32
  rw [hlen] at hidx
  have h7 : 4 * w * h < 2 ^ 32 := by rw [← hlen]; exact hlen32
  have hM : 4 * (y * w + x) < 2 ^ 32 := Nat.lt_trans hidx h7
  have hle1 : y * w ≤ y * w + x := Nat.le_add_right _ _
  have hle2 : y * w + x ≤ 4 * (y * w + x) := by
    have h := Nat.mul_le_mul_right (y * w + x) (by decide : 1 ≤ 4)
    simpa using h
  have h1 : y * w < 2 ^ 32 := Nat.lt_of_le_of_lt (Nat.le_trans hle1 hle2) hM
  have h2 : y * w + x < 2 ^ 32 := Nat.lt_of_le_of_lt hle2 hM
  exact ⟨h1, h2, hM, Nat.le_trans hle1 hle2, hle2⟩

/-! ## The machine computation does not wrap -/

/-- The `BitVec 32` index equals the mathematical index on its `toNat`. -/
theorem machineIdx_toNat
    (input : List UInt8) (x y w h : Nat)
    (hx : x < w) (hy : y < h) (hlen : input.length = 4 * w * h)
    (hlen32 : input.length < 2 ^ 32)
    (hy32 : y < 2 ^ 32) (hw32 : w < 2 ^ 32) (hx32 : x < 2 ^ 32) :
    (machineIdx x y w h).toNat = 4 * (y * w + x) := by
  obtain ⟨hyw, hywx, hidx, -, -⟩ := intermediates_fit input x y w h hx hy hlen hlen32
  unfold machineIdx
  rw [BitVec.toNat_mul, BitVec.toNat_add, BitVec.toNat_mul,
    BitVec.toNat_ofNat, BitVec.toNat_ofNat, BitVec.toNat_ofNat,
    BitVec.toNat_ofNat]
  rw [Nat.mod_eq_of_lt hy32, Nat.mod_eq_of_lt hw32, Nat.mod_eq_of_lt hx32,
    Nat.mod_eq_of_lt hyw, Nat.mod_eq_of_lt hywx,
    Nat.mod_eq_of_lt (by decide : 4 < 2 ^ 32)]
  rw [Nat.mul_comm (y * w + x) 4, Nat.mod_eq_of_lt hidx]

/-- Main boundary theorem: for every input buffer and every coordinate and
dimension satisfying the three `requires` clauses (with u32 arguments and a
u32-representable length), the machine index is below `input.len` and
`load8_u` returns the addressed byte rather than `Bounds`. -/
theorem red_at_safe
    (input : List UInt8) (x y w h : Nat)
    (hy32 : y < 2 ^ 32) (hw32 : w < 2 ^ 32) (hx32 : x < 2 ^ 32)
    (hx : x < w) (hy : y < h) (hlen : input.length = 4 * w * h)
    (hlen32 : input.length < 2 ^ 32) :
    (machineIdx x y w h).toNat < input.length ∧
    load8_u input (machineIdx x y w h).toNat
      = .ok (input[(machineIdx x y w h).toNat]'(
          by
            rw [machineIdx_toNat input x y w h hx hy hlen hlen32 hy32 hw32 hx32]
            exact index_lt_length input x y w h hx hy hlen hlen32)) := by
  have hto := machineIdx_toNat input x y w h hx hy hlen hlen32 hy32 hw32 hx32
  have hlt : (machineIdx x y w h).toNat < input.length := by
    rw [hto]; exact index_lt_length input x y w h hx hy hlen hlen32
  constructor
  · exact hlt
  · unfold load8_u
    rw [List.getElem?_eq_getElem hlt]

/-- The concrete example from §7: a 2x1 image of 8 bytes with coordinates
(1,0) reads index 4 (not Bounds); the contract itself excludes (2,0). -/
example : machineIdx 1 0 2 1 = 4#32 := by decide
example : load8_u [10, 11, 12, 13, 14, 15, 16, 17] 4 = .ok 14 := by decide
example : ¬ (2 < 2) := by decide

#print axioms index_lt_length
#print axioms intermediates_fit
#print axioms machineIdx_toNat
#print axioms red_at_safe

end Fool.RedAt
