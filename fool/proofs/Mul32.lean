import Init.Data.BitVec.Basic

namespace Fool.Mul32

/-- One iteration at index `i`: if bit `i` of `b` is set, add `a <<< i` to
the accumulator.  `>>>` is logical shift right, `<<<` logical shift left,
and `+` on `BitVec 32` wraps modulo 2^32. -/
def step (a b : BitVec 32) (i : Nat) (acc : BitVec 32) : BitVec 32 :=
  if ((b >>> i) &&& 1#32) = 1#32 then acc + (a <<< i) else acc

/-- `run a b k acc` performs the iterations `i = 0, ..., k-1`. -/
def run (a b : BitVec 32) : Nat → BitVec 32 → BitVec 32
  | 0, acc => acc
  | k + 1, acc => step a b k (run a b k acc)

/-- The loop of `mul32` in §12.1 of the specification, over `BitVec 32`. -/
def mul32 (a b : BitVec 32) : BitVec 32 := run a b 32 0#32

/-- The bit tested at iteration `k`, as a natural number 0 or 1. -/
def bitAt (b : BitVec 32) (k : Nat) : Nat := (b.toNat / 2 ^ k) % 2

theorem bit_test (b : BitVec 32) (k : Nat) :
    ((b >>> k) &&& 1#32) = 1#32 ↔ bitAt b k = 1 := by
  rw [BitVec.toNat_eq]
  simp [bitAt, BitVec.toNat_and, BitVec.toNat_ushiftRight,
    Nat.and_one_is_mod, Nat.shiftRight_eq_div_pow]

/-- Splitting `B % 2^(k+1)` into its low `k` bits and bit `k`. -/
theorem mod_pow_succ (B k : Nat) :
    B % 2 ^ (k + 1) = B % 2 ^ k + 2 ^ k * ((B / 2 ^ k) % 2) := by
  rw [Nat.pow_succ, Nat.mod_mul]

/-- The arithmetic heart of the invariant step. -/
theorem mod_step (acc A B k c : Nat) (hc : c = (B / 2 ^ k) % 2) :
    (acc + A * (B % 2 ^ k) + A * 2 ^ k * c) % 2 ^ 32
      = (acc + A * (B % 2 ^ (k + 1))) % 2 ^ 32 := by
  subst hc
  rw [mod_pow_succ B k]
  congr 1
  rw [Nat.mul_add]
  ac_rfl

/-- Loop invariant: after `k` iterations (`k ≤ 32`), the accumulator is
`acc + a * (b mod 2^k)` modulo 2^32. -/
theorem run_invariant (a b : BitVec 32) (k : Nat) (hk : k ≤ 32) (acc : BitVec 32) :
    (run a b k acc).toNat
      = (acc.toNat + a.toNat * (b.toNat % 2 ^ k)) % 2 ^ 32 := by
  induction k generalizing acc with
  | zero =>
      show acc.toNat = (acc.toNat + a.toNat * (b.toNat % 2 ^ 0)) % 2 ^ 32
      rw [Nat.pow_zero, Nat.mod_one, Nat.mul_zero, Nat.add_zero]
      exact (Nat.mod_eq_of_lt acc.isLt).symm
  | succ k ih =>
      have hk' : k < 32 := by omega
      have hle : k ≤ 32 := by omega
      have hih := ih hle acc
      show (step a b k (run a b k acc)).toNat = _
      rw [step]
      by_cases hb : ((b >>> k) &&& 1#32) = 1#32
      · rw [if_pos hb]
        have hbit : bitAt b k = 1 := (bit_test b k).mp hb
        rw [BitVec.toNat_add, hih, BitVec.toNat_shiftLeft, Nat.shiftLeft_eq,
          ← Nat.add_mod]
        have hstep := mod_step acc.toNat a.toNat b.toNat k (bitAt b k) rfl
        rw [hbit, Nat.mul_one] at hstep
        exact hstep
      · rw [if_neg hb, hih]
        have hbit : bitAt b k ≠ 1 := fun h => hb ((bit_test b k).mpr h)
        have hc : bitAt b k = 0 := by
          have h01 := Nat.mod_two_eq_zero_or_one (b.toNat / 2 ^ k)
          unfold bitAt at hbit ⊢
          omega
        have hstep := mod_step acc.toNat a.toNat b.toNat k (bitAt b k) rfl
        rw [hc, Nat.mul_zero, Nat.add_zero] at hstep
        exact hstep

/-- Main theorem: the 32-iteration loop computes the u32 product of `a` and
`b` for every pair of 32-bit inputs. -/
theorem mul32_eq_mul (a b : BitVec 32) : mul32 a b = a * b := by
  apply BitVec.eq_of_toNat_eq
  unfold mul32
  have h := run_invariant a b 32 (Nat.le_refl 32) 0#32
  rw [h, BitVec.toNat_zero, Nat.zero_add, BitVec.toNat_mul, Nat.mod_eq_of_lt b.isLt]

/-- Sanity check: concrete evaluation of the loop agrees with `*`. -/
example : mul32 3#32 2147483648#32 = 3#32 * 2147483648#32 := mul32_eq_mul _ _
example : mul32 4294967295#32 4294967295#32 = 1#32 := by decide
example : mul32 0#32 4294967295#32 = 0#32 := by decide
example : mul32 4294967295#32 2#32 = 4294967294#32 := by decide

#print axioms run_invariant
#print axioms mul32_eq_mul

end Fool.Mul32
