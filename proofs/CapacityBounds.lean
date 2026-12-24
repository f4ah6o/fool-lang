import Init.Data.Nat.Basic

/-!
Draft 11 capacity model for the ABI v2 exports, extended in Draft 15 with the
per-function variable-capacity exclusive prefix-sum buffer layout model used in
`gpu/compiler/program_ir.py`.

This file proves properties of the arithmetic *models* used in
`bootstrap/driver.fool`, `docs/DRAFT11-ABI.md`, and `gpu/compiler/program_ir.py`.
It does not prove that the Wasm or WGSL implementations compute the same
functions; correspondence is checked by executable tests in
`bootstrap/tests/test_draft11_abi.py` and `qa/draft15_independent.py`.
-/

namespace Fool.Capacity

/-- Largest source length accepted by ABI v2 (4 MiB). -/
def maxSourceBytes : Nat := 4194304

/-- Model of `workspace_required(input_len)`. -/
def workspaceRequired (inputLen : Nat) : Nat :=
  if inputLen > maxSourceBytes then 4294967295 else 96 + 24 * inputLen

/-- Model of `scratch_required(input_len)`. -/
def scratchRequired (inputLen : Nat) : Nat :=
  if inputLen > maxSourceBytes then 4294967295 else 672 + 386 * inputLen

/-- For every accepted length the workspace bound fits in a u32 without wrapping. -/
theorem workspaceRequired_lt_u32 (inputLen : Nat) (h : inputLen ≤ maxSourceBytes) :
    workspaceRequired inputLen < 4294967296 := by
  unfold workspaceRequired
  unfold maxSourceBytes at h ⊢
  rw [if_neg (by omega)]
  omega

/-- For every accepted length the scratch bound fits in a u32 without wrapping. -/
theorem scratchRequired_lt_u32 (inputLen : Nat) (h : inputLen ≤ maxSourceBytes) :
    scratchRequired inputLen < 4294967296 := by
  unfold scratchRequired
  unfold maxSourceBytes at h ⊢
  rw [if_neg (by omega)]
  omega

/-- Above the limit both queries return the failure sentinel. -/
theorem over_limit_is_sentinel (inputLen : Nat) (h : inputLen > maxSourceBytes) :
    workspaceRequired inputLen = 4294967295 ∧ scratchRequired inputLen = 4294967295 := by
  unfold workspaceRequired scratchRequired
  rw [if_pos h, if_pos h]
  exact ⟨rfl, rfl⟩

/-- The old formula `96 + 24*n` has already wrapped at n = 178956967; the model
answers the sentinel instead of a small number for that and larger lengths. -/
example : workspaceRequired 178956967 = 4294967295 := by decide
example : scratchRequired 178956968 = 4294967295 := by decide
example : workspaceRequired 4294967295 = 4294967295 := by decide
example : workspaceRequired 0 = 96 := by decide
example : scratchRequired 0 = 672 := by decide
example : workspaceRequired maxSourceBytes = 100663392 := by decide
example : scratchRequired maxSourceBytes = 1619002016 := by decide

/-- Accepted lengths are closed downward: shrinking the source never moves an
accepted length above the limit. -/
theorem accepted_monotone (small large : Nat) (hsmall : small ≤ large)
    (hlarge : large ≤ maxSourceBytes) : small ≤ maxSourceBytes := by omega

-- ---------------------------------------------------------------------------
-- Draft 15: Per-function variable-capacity exclusive prefix-sum layout model
-- ---------------------------------------------------------------------------

/-- Exclusive prefix-sum base offset for function `n` given per-function
capacities `cap : Nat → Nat`. Total allocated buffer size for `F` functions is
`prefixBase cap F`. -/
def prefixBase (cap : Nat → Nat) : Nat → Nat
  | 0 => 0
  | n + 1 => prefixBase cap n + cap n

/-- Prefix-sum bases are monotonically non-decreasing. -/
theorem prefixBase_mono (cap : Nat → Nat) (i j : Nat) (h : i ≤ j) :
    prefixBase cap i ≤ prefixBase cap j := by
  induction h with
  | refl => exact Nat.le_refl _
  | step _ ih =>
    unfold prefixBase
    omega

/-- Distinct functions `i < j` occupy strictly non-overlapping slices
`[prefixBase cap i, prefixBase cap i + cap i)` and `[prefixBase cap j, ...)`. -/
theorem prefix_region_disjoint (cap : Nat → Nat) (i j : Nat) (h : i < j) :
    prefixBase cap i + cap i ≤ prefixBase cap j := by
  have h1 : i + 1 ≤ j := h
  have h2 := prefixBase_mono cap (i + 1) j h1
  unfold prefixBase at h2
  exact h2

/-- Every function `i < n` fits inside the total allocated buffer `prefixBase cap n`. -/
theorem prefix_region_in_bounds (cap : Nat → Nat) (i n : Nat) (h : i < n) :
    prefixBase cap i + cap i ≤ prefixBase cap n :=
  prefix_region_disjoint cap i n h

/-- Any within-slice access `off < cap i` for `i < n` lands strictly within
the total buffer `[0, prefixBase cap n)`. -/
theorem prefix_access_in_bounds (cap : Nat → Nat) (i off n : Nat)
    (hi : i < n) (hoff : off < cap i) :
    prefixBase cap i + off < prefixBase cap n := by
  have h := prefix_region_in_bounds cap i n hi
  omega

#print axioms workspaceRequired_lt_u32
#print axioms scratchRequired_lt_u32
#print axioms over_limit_is_sentinel
#print axioms prefix_region_disjoint
#print axioms prefix_access_in_bounds

end Fool.Capacity
