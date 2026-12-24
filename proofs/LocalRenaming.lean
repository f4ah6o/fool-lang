import Init.Data.Nat.Basic

/-!
Draft 16 (M9): Formal model of Wasm local-renaming semantic preservation used
by `qa/wasm_equivalence.py`.

This file proves properties of the *model* of bijective local renaming over a
stack-machine instruction stream:
  - parameters (`idx < paramCount`) are fixed identically,
  - injective renaming preserves local lookup and local update invariants,
  - single-instruction and multi-instruction stream evaluation preserve the
    operand stack and the renamed local-environment relation.

Scope boundary: this proves the abstract renaming model in Lean 4; correspondence
with the Python normalizer (`qa/wasm_equivalence.py`) is checked by executable
tests in `bootstrap/tests/test_draft16_qa.py`.
-/

namespace Fool.LocalRenaming

/-- Abstract local environment mapping local slot index to an i32 value (Nat). -/
abbrev Env := Nat → Nat

/-- Functional update of local slot `idx` with value `v`. -/
def updateEnv (env : Env) (idx v : Nat) : Env :=
  fun k => if k = idx then v else env k

/-- Minimal stack-machine instruction subset modeling local access and pure ops. -/
inductive Instr where
  | localGet (idx : Nat)
  | localSet (idx : Nat)
  | localTee (idx : Nat)
  | constVal (v : Nat)
  | addTop
  deriving Repr, DecidableEq

/-- Apply a local-slot renaming function to one instruction. -/
def renameInstr (r : Nat → Nat) : Instr → Instr
  | .localGet i => .localGet (r i)
  | .localSet i => .localSet (r i)
  | .localTee i => .localTee (r i)
  | .constVal v => .constVal v
  | .addTop     => .addTop

/-- Apply a local-slot renaming function to an instruction stream. -/
def renameStream (r : Nat → Nat) (s : List Instr) : List Instr :=
  s.map (renameInstr r)

/-- A renaming preserves parameters if every index `< paramCount` is fixed. -/
def PreservesParams (paramCount : Nat) (r : Nat → Nat) : Prop :=
  ∀ i, i < paramCount → r i = i

/-- A renaming is injective if distinct source slots map to distinct target slots. -/
def Injective (r : Nat → Nat) : Prop :=
  ∀ i j, r i = r j → i = j

/-- Relation stating that `env'` agrees with `env` through renaming `r`. -/
def EnvRelated (r : Nat → Nat) (env env' : Env) : Prop :=
  ∀ i, env' (r i) = env i

/-- Small-step stack-machine semantics for one instruction. -/
def evalInstr (st : List Nat × Env) : Instr → Option (List Nat × Env)
  | .localGet i => some (st.2 i :: st.1, st.2)
  | .localSet i =>
      match st.1 with
      | v :: rest => some (rest, updateEnv st.2 i v)
      | []        => none
  | .localTee i =>
      match st.1 with
      | v :: rest => some (v :: rest, updateEnv st.2 i v)
      | []        => none
  | .constVal v => some (v :: st.1, st.2)
  | .addTop =>
      match st.1 with
      | b :: a :: rest => some ((a + b) :: rest, st.2)
      | _              => none

/-- Multi-step evaluation of an instruction stream. -/
def evalStream : List Instr → (List Nat × Env) → Option (List Nat × Env)
  | [], st => some st
  | ins :: rest, st =>
      match evalInstr st ins with
      | none => none
      | some st' => evalStream rest st'

/-- Parameters below `paramCount` are invariant under any parameter-preserving renaming. -/
theorem rename_param_id (paramCount : Nat) (r : Nat → Nat)
    (hp : PreservesParams paramCount r) (i : Nat) (hi : i < paramCount) :
    r i = i :=
  hp i hi

/-- Injective renaming preserves local-environment agreement across `updateEnv`. -/
theorem updateEnv_preserves_rel (r : Nat → Nat) (hinj : Injective r)
    (env env' : Env) (hrel : EnvRelated r env env') (idx v : Nat) :
    EnvRelated r (updateEnv env idx v) (updateEnv env' (r idx) v) := by
  intro k
  dsimp [updateEnv]
  by_cases hk : k = idx
  · subst hk
    simp
  · have hne : r k ≠ r idx := fun heq => hk (hinj k idx heq)
    simp [hk, hne, hrel k]

/-- Single-instruction evaluation preserves stack equality and `EnvRelated`. -/
theorem evalInstr_preserved (r : Nat → Nat) (hinj : Injective r)
    (stack : List Nat) (env env' : Env) (hrel : EnvRelated r env env')
    (ins : Instr) :
    match evalInstr (stack, env) ins, evalInstr (stack, env') (renameInstr r ins) with
    | none, none => True
    | some (s1, e1), some (s2, e2) => s1 = s2 ∧ EnvRelated r e1 e2
    | _, _ => False := by
  cases ins with
  | localGet i =>
    dsimp [renameInstr, evalInstr]
    exact ⟨by rw [hrel i], hrel⟩
  | localSet i =>
    cases stack with
    | nil =>
      dsimp [renameInstr, evalInstr]
      trivial
    | cons v rest =>
      dsimp [renameInstr, evalInstr]
      exact ⟨rfl, updateEnv_preserves_rel r hinj env env' hrel i v⟩
  | localTee i =>
    cases stack with
    | nil =>
      dsimp [renameInstr, evalInstr]
      trivial
    | cons v rest =>
      dsimp [renameInstr, evalInstr]
      exact ⟨rfl, updateEnv_preserves_rel r hinj env env' hrel i v⟩
  | constVal v =>
    dsimp [renameInstr, evalInstr]
    exact ⟨rfl, hrel⟩
  | addTop =>
    cases stack with
    | nil =>
      dsimp [renameInstr, evalInstr]
      trivial
    | cons b tl =>
      cases tl with
      | nil =>
        dsimp [renameInstr, evalInstr]
        trivial
      | cons a rest =>
        dsimp [renameInstr, evalInstr]
        exact ⟨rfl, hrel⟩

/-- Stream evaluation preserves stack equality and `EnvRelated` for any instruction list. -/
theorem evalStream_preserved (r : Nat → Nat) (hinj : Injective r)
    (s : List Instr) :
    ∀ (stack : List Nat) (env env' : Env), EnvRelated r env env' →
    match evalStream s (stack, env), evalStream (renameStream r s) (stack, env') with
    | none, none => True
    | some (s1, e1), some (s2, e2) => s1 = s2 ∧ EnvRelated r e1 e2
    | _, _ => False := by
  induction s with
  | nil =>
    intro stack env env' hrel
    dsimp [renameStream, evalStream]
    exact ⟨rfl, hrel⟩
  | cons ins rest ih =>
    intro stack env env' hrel
    dsimp [renameStream, evalStream]
    have hstep := evalInstr_preserved r hinj stack env env' hrel ins
    cases h1 : evalInstr (stack, env) ins <;>
    cases h2 : evalInstr (stack, env') (renameInstr r ins) <;>
    rw [h1, h2] at hstep
    · trivial
    · exact False.elim hstep
    · exact False.elim hstep
    · rename_i p1 p2
      cases p1 with
      | mk s1 e1 =>
        cases p2 with
        | mk s2 e2 =>
          rcases hstep with ⟨hs, he⟩
          subst hs
          exact ih s1 e1 e2 he

#print axioms rename_param_id
#print axioms updateEnv_preserves_rel
#print axioms evalInstr_preserved
#print axioms evalStream_preserved

end Fool.LocalRenaming
