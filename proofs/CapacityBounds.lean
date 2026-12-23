import Init.Data.Nat.Basic

/-!
Draft 11 capacity model for the ABI v2 exports.

This file proves properties of the arithmetic *model* used in
`bootstrap/driver.fool` and `docs/DRAFT11-ABI.md`.  It does not prove that the
Wasm implementation computes the same functions; the correspondence is checked
by the executable tests in `bootstrap/tests/test_draft11_abi.py`.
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

#print axioms workspaceRequired_lt_u32
#print axioms scratchRequired_lt_u32
#print axioms over_limit_is_sentinel

end Fool.Capacity
