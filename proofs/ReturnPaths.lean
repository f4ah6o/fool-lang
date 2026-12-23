import Init.Data.Nat.Basic

/-!
# `ReturnPaths.lean` — soundness of the all-paths return analysis (Draft 12, task G)

This file formalizes a small statement language with the all-paths return
analysis used by the CPU driver (`d_compile_body`) and the GPU control
frontend (`ret_seen`), and proves that the analysis is sound.

Scope:

* `Stmt` models statements: `ret`, `assign`, sequencing `seq a b`, `ite cond
  then else?` (condition evaluated on the state; no `else` arm is optional
  `none`), and `forLoop body` (zero or more iterations).
* `alwaysReturns` is the analysis: `ret` returns; `assign` does not; `seq a b`
  returns iff `a` returns or (`a` falls through and `b` returns); `if` without
  `else` never returns; `if ... else ...` returns iff both arms return; `for`
  never returns.
* `WF` (well formed): no statement follows a sub-block that already definitely
  returns.  `seq a b` requires `WF a`, `WF b` and `alwaysReturns a = false`.
* `Run s c r` is a big-step relation: `r = true` means the execution hits
  `ret` (that return leaves the whole function, including from inside a loop
  body); `r = false` means it falls through (`Done`).  A loop either exits
  with zero iterations (`forStop`), runs its body once and returns if the body
  returns (`forReturn`), or runs its body once and continues if the body
  falls through (`forAgain`).  Divergent runs are simply not related by `Run`.
* **`alwaysReturns_sound`** (main theorem): for a well-formed statement, if
  the analysis says it always returns, then no finite execution falls through.
  Its only axiom dependency is `propext` (checked with `#print axioms`).
* Completeness (`alwaysReturns = false` implies a falling-through execution)
  and concrete `by decide` examples are not included in this revision.
* Not proved: correspondence with the actual CPU (Wasm) or GPU (WGSL)
  implementations; the Lean statement and semantics are a hand-written model.
-/

namespace Fool.ReturnPaths

/-- Statement language.  `ite` takes an opaque Boolean condition on the state
and an optional `else` arm. -/
inductive Stmt where
  | ret
  | assign
  | seq (a b : Stmt)
  | ite (cond : Nat → Bool) (thenBr : Stmt) (elseBr : Option Stmt)
  | forLoop (body : Stmt)

/-- Custom induction principle for `Stmt` that also carries a motive over
the optional `else` arm. -/
theorem Stmt.rec2 (P : Stmt → Prop) (Q : Option Stmt → Prop)
    (hret : P .ret) (hassign : P .assign)
    (hseq : ∀ a b, P a → P b → P (.seq a b))
    (hite : ∀ p t e, P t → Q e → P (.ite p t e))
    (hfor : ∀ body, P body → P (.forLoop body))
    (qnone : Q none) (qsome : ∀ x, P x → Q (some x)) :
    ∀ s, P s := fun s => Stmt.rec (motive_1 := P) (motive_2 := Q)
      hret hassign hseq hite hfor qnone qsome s

/-- All-paths return analysis. -/
def alwaysReturns : Stmt → Bool
  | .ret => true
  | .assign => false
  | .seq a b => alwaysReturns a || (!alwaysReturns a && alwaysReturns b)
  | .ite _ _ none => false
  | .ite _ t (some e) => alwaysReturns t && alwaysReturns e
  | .forLoop _ => false

/-- The `seq` rule simplifies to `a || b`. -/
theorem alwaysReturns_seq (a b : Stmt) :
    alwaysReturns (.seq a b) = (alwaysReturns a || alwaysReturns b) := by
  cases h : alwaysReturns a <;> simp [alwaysReturns, h]

/-- Well-formedness: nothing follows a statement that definitely returns. -/
def WF : Stmt → Prop
  | .ret => True
  | .assign => True
  | .seq a b => WF a ∧ WF b ∧ alwaysReturns a = false
  | .ite _ t none => WF t
  | .ite _ t (some e) => WF t ∧ WF e
  | .forLoop body => WF body

/-- Big-step execution.  `Run s c r`: starting from state `c`, statement `s`
terminates with outcome `r`; `true` = returned, `false` = fell through.
An assignment is deterministic in the state (`next c`). -/
inductive Run (next : Nat → Nat) : Stmt → Nat → Bool → Prop where
  | ret (c : Nat) : Run next .ret c true
  | assign (c : Nat) : Run next .assign c false
  | seqReturn {a b : Stmt} {c : Nat} :
      Run next a c true → Run next (.seq a b) c true
  | seqFall {a b : Stmt} {c c' : Nat} {r : Bool} :
      Run next a c false → Run next b c' r → Run next (.seq a b) c r
  | iteThen {p : Nat → Bool} {t : Stmt} {e : Option Stmt} {c : Nat} {r : Bool}
      (h : p c = true) : Run next t c r → Run next (.ite p t e) c r
  | iteElse {p : Nat → Bool} {t : Stmt} {c : Nat}
      (h : p c = false) : Run next (.ite p t none) c false
  | iteElseArm {p : Nat → Bool} {t e : Stmt} {c : Nat} {r : Bool}
      (h : p c = false) : Run next e c r → Run next (.ite p t (some e)) c r
  | forStop {body : Stmt} {c : Nat} : Run next (.forLoop body) c false
  | forReturn {body : Stmt} {c : Nat} :
      Run next body c true → Run next (.forLoop body) c true
  | forAgain {body : Stmt} {c c' : Nat} :
      Run next body c false → Run next (.forLoop body) c' false →
      Run next (.forLoop body) c false

/-- Runs of `ret` and `assign` have a fixed outcome. -/
theorem run_ret {next : Nat → Nat} {s : Stmt} {c : Nat} {r : Bool} (hs : s = .ret)
    (h : Run next s c r) : r = true := by
  subst hs; cases h; rfl

theorem run_assign {next : Nat → Nat} {s : Stmt} {c : Nat} {r : Bool} (hs : s = .assign)
    (h : Run next s c r) : r = false := by
  subst hs; cases h; rfl

/-- A falling-through run of an `if ... else ...` comes from one of its arms. -/
theorem run_ite_some {next : Nat → Nat} {p : Nat → Bool} {t eb : Stmt} {c : Nat}
    (h : Run next (.ite p t (some eb)) c false) :
    (p c = true ∧ Run next t c false) ∨ (p c = false ∧ Run next eb c false) := by
  cases h with
  | iteThen hp ht => exact .inl ⟨hp, ht⟩
  | iteElseArm hp he => exact .inr ⟨hp, he⟩

/-- Soundness: if the analysis says a well-formed statement always returns, then
no finite execution falls through. -/
theorem alwaysReturns_sound {next : Nat → Nat} {s : Stmt} {c : Nat}
    (hwf : WF s) (har : alwaysReturns s = true) : ¬ Run next s c false := by
  have main : ∀ s : Stmt, WF s → alwaysReturns s = true → ∀ c, ¬ Run next s c false := by
    intro s
    refine Stmt.rec2
      (fun s => WF s → alwaysReturns s = true → ∀ c, ¬ Run next s c false)
      (fun e => match e with
        | none => True
        | some eb => WF eb → alwaysReturns eb = true → ∀ c, ¬ Run next eb c false)
      ?_ ?_ ?_ ?_ ?_ ?_ ?_ s
    · intro hwf har c h; exact Bool.noConfusion (run_ret rfl h)
    · intro hwf har; simp [alwaysReturns] at har
    · intro a b iha ihb hwf har c h
      obtain ⟨hwa, hwb, hna⟩ := hwf
      have hna' : alwaysReturns a = false := hna
      have hb' : alwaysReturns b = true := by
        simp [alwaysReturns, hna'] at har; exact har
      cases h with
      | seqFall ha hb => exact ihb hwb hb' _ hb
    · intro p t e iht ihe hwf har c h
      cases e with
      | none => simp [alwaysReturns] at har
      | some eb =>
          obtain ⟨hwt, hwe⟩ := hwf
          have ht : alwaysReturns t = true := by simp [alwaysReturns] at har; exact har.1
          have he : alwaysReturns eb = true := by simp [alwaysReturns] at har; exact har.2
          rcases run_ite_some h with ⟨hp, ht'run⟩ | ⟨hp, he'run⟩
          · exact iht hwt ht c ht'run
          · exact ihe hwe he c he'run
    · intro body ihb hwf har; simp [alwaysReturns] at har
    · trivial
    · intro x ihx hwf har c h; exact ihx hwf har c h
  exact main s hwf har c

end Fool.ReturnPaths
