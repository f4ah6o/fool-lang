import IrSemantics

/-!
# `FlatIRRoundTrip`: lowered flat tables are well formed and rebuild their tree

Draft 10, role G.  This file adds one general result to the existing
`proofs/IrSemantics.lean` model.  It does not replace or weaken any existing
theorem; it connects the two halves that were previously separate.

## What is strengthened

`IrSemantics.lean` proves two families of facts about `targets/flat_ir.py`:

* **Old tree → flat IR** (`evalFlat_lower`): the table produced by the Lean
  lowering `lowerFrom` (the counterpart of `_lower_typed`) evaluates to
  `eval e x` at its root.
* **Any well-formed flat IR → old tree** (`evalFlat_eq_eval_tree`): if a table
  satisfies `WF` (every operator operand is an earlier node, the operand rule
  modelled on `_check_structure`) and the root is in range, `evalFlat` equals
  `eval` of the tree rebuilt by `buildTable` (the counterpart of
  `_build_typed`).

What was not shown is that the output of the lowering is itself a table to
which the general theorem applies, nor that rebuilding the tree from a lowered
table recovers the original tree.  This file proves both, for every
contract-1.0 expression `e`:

* `lowerFrom_wf` / `lower_wf`: `WF base (lowerFrom base e)` and
  `WF 0 (lower e)` hold with no hypothesis on `e`.  Every operand index emitted
  by the lowering is strictly smaller than its operator's index.
* `buildTable_lowerFrom` / `buildTable_lower`: scanning the lowered table with
  `buildTable` and reading the root gives back `e` exactly.
* `evalFlat_lower_via_tree`: the generic `evalFlat_eq_eval_tree` theorem,
  applied to the lowered table using `lower_wf` and `lower_root_lt`, yields the
  same evaluation agreement as `evalFlat_lower`.  Both routes are now
  available and agree.

## Proof target

The statement is about the Lean model only: `Expr`, `FlatNode`, `lowerFrom`,
`WF`, `buildTable` and `eval`/`evalFlat` as defined in `IrSemantics.lean`.
`lowerFrom` is the written counterpart of `targets.flat_ir._lower_typed` on a
tree and `WF` is the operand-order condition checked by
`targets.flat_ir._check_structure`.  The new theorems say that this lowering
always meets that condition and is reversed by `buildTable`.

## Dependent axioms

Each `#print axioms` at the end of this file is produced by the Lean kernel
(Lean 4.24.0).  The result uses only the standard axioms `propext`,
`Quot.sound` and (for `lowerFrom_wf` and the theorems built on it)
`Classical.choice`; there is no `sorry`, `admit`, `native_decide` or user
axiom.

## Not proved

* The Python implementation `targets/flat_ir.py` itself (`_lower_typed`,
  `_build_typed`, `_check_structure`, `lower_function`, `eval_flat`) is not
  executed by Lean.  As before, agreement with Python is checked by the six
  fixed `decide` examples in `IrSemantics.lean` and temporary random
  differential runs, not by a general theorem about Python.
* Canonical postorder, single-root reachability, module/version/format checks,
  source positions, names and parameter metadata are not part of `WF` and are
  not proved here.
* Wasm/WGSL/GPU code generation, the bootstrap compiler `S`, the CPU frontend
  and `mul32`/`red_at` are outside this file's scope.
-/

namespace Fool.IrSemantics

/-! ## Well-formedness of appended and singleton tables -/

/-- `WF` is a homomorphism for list append. -/
theorem wf_append (xs ys : List FlatNode) :
    ∀ k : Nat, WF k (xs ++ ys) ↔ WF k xs ∧ WF (k + xs.length) ys := by
  induction xs with
  | nil =>
      intro k
      simp [WF]
  | cons x xs ih =>
      intro k
      simp only [List.cons_append, WF, List.length_cons]
      rw [ih (k + 1)]
      have hk : (k + 1) + xs.length = k + (xs.length + 1) := by omega
      rw [hk]
      constructor
      · rintro ⟨h1, h2, h3⟩
        exact ⟨⟨h1, h2⟩, h3⟩
      · rintro ⟨⟨h1, h2⟩, h3⟩
        exact ⟨h1, h2, h3⟩

/-- A one-node table is well formed exactly when that node's operands are
earlier than its own index. -/
theorem wf_singleton (k : Nat) (n : FlatNode) : WF k [n] ↔ nodeWF k n := by
  simp [WF]

/-! ## The lowering always produces a well-formed table -/

/-- Every operator emitted by `lowerFrom` points only to earlier nodes. -/
theorem lowerFrom_wf (e : Expr) : ∀ base : Nat, WF base (lowerFrom base e) := by
  induction e with
  | lit n =>
      intro base
      simp [lowerFrom, WF, nodeWF]
  | arg =>
      intro base
      simp [lowerFrom, WF, nodeWF]
  | add l r ihl ihr =>
      intro base
      have hL : 0 < (lowerFrom base l).length := lowerFrom_length_pos l base
      have hR : 0 < (lowerFrom (base + (lowerFrom base l).length) r).length :=
        lowerFrom_length_pos r (base + (lowerFrom base l).length)
      simp only [lowerFrom]
      rw [wf_append, wf_append, wf_singleton]
      refine ⟨⟨ihl base, ihr (base + (lowerFrom base l).length)⟩, ?_⟩
      simp only [nodeWF, List.length_append]
      omega
  | mul l r ihl ihr =>
      intro base
      have hL : 0 < (lowerFrom base l).length := lowerFrom_length_pos l base
      have hR : 0 < (lowerFrom (base + (lowerFrom base l).length) r).length :=
        lowerFrom_length_pos r (base + (lowerFrom base l).length)
      simp only [lowerFrom]
      rw [wf_append, wf_append, wf_singleton]
      refine ⟨⟨ihl base, ihr (base + (lowerFrom base l).length)⟩, ?_⟩
      simp only [nodeWF, List.length_append]
      omega

/-- The table `lower_function` produces (IDs from zero) is well formed. -/
theorem lower_wf (e : Expr) : WF 0 (lower e) := lowerFrom_wf e 0

/-- The root of a lowered table is its last node, hence in range. -/
theorem lower_root_lt (e : Expr) : (lower e).length - 1 < (lower e).length := by
  have h := lower_length_pos e
  omega

/-! ## Rebuilding the tree from a lowered table recovers the original tree -/

/-- `buildTable` is a homomorphism for list append: first build the left
list, then continue with the right list at the shifted index. -/
theorem buildTable_append (xs ys : List FlatNode) :
    ∀ (tbl : Nat → Expr) (k : Nat),
      buildTable tbl k (xs ++ ys)
        = buildTable (buildTable tbl k xs) (k + xs.length) ys := by
  induction xs with
  | nil =>
      intro tbl k
      simp [buildTable]
  | cons x xs ih =>
      intro tbl k
      simp only [List.cons_append, buildTable, List.length_cons]
      rw [ih]
      congr 1
      omega

/-- Building a one-node table writes that node's tree at its own index. -/
theorem buildTable_single (tbl : Nat → Expr) (k : Nat) (n : FlatNode) :
    buildTable tbl k [n] k = nodeTree tbl n := by
  simp [buildTable]

/-- Building nodes starting at index `k` never changes entries below `k`. -/
theorem buildTable_preserves_below (nodes : List FlatNode) :
    ∀ (tbl : Nat → Expr) (k j : Nat), j < k → buildTable tbl k nodes j = tbl j := by
  induction nodes with
  | nil =>
      intro tbl k j _
      rfl
  | cons n ns ih =>
      intro tbl k j hj
      simp only [buildTable]
      rw [ih _ (k + 1) j (by omega)]
      rw [if_neg (Nat.ne_of_lt hj)]

/-- Scanning `lowerFrom base e` with the tree builder and reading the root
index returns `e` itself, for any initial table. -/
theorem buildTable_lowerFrom (e : Expr) :
    ∀ (base : Nat) (tbl : Nat → Expr),
      buildTable tbl base (lowerFrom base e) (base + (lowerFrom base e).length - 1) = e := by
  induction e with
  | lit n =>
      intro base tbl
      simp [lowerFrom, buildTable, nodeTree]
  | arg =>
      intro base tbl
      simp [lowerFrom, buildTable, nodeTree]
  | add l r ihl ihr =>
      intro base tbl
      simp only [lowerFrom]
      generalize hL : lowerFrom base l = L
      generalize hR : lowerFrom (base + L.length) r = R
      have hLpos : 0 < L.length := by rw [← hL]; exact lowerFrom_length_pos l base
      have hRpos : 0 < R.length := by rw [← hR]; exact lowerFrom_length_pos r (base + L.length)
      have hlen : (L ++ R ++ [FlatNode.add (base + L.length - 1)
          (base + L.length + R.length - 1)]).length = L.length + R.length + 1 := by
        simp [List.length_append]
        omega
      rw [hlen]
      have hroot : base + (L.length + R.length + 1) - 1 = base + L.length + R.length := by omega
      rw [hroot]
      rw [buildTable_append, buildTable_append]
      have hk : base + (L ++ R).length = base + L.length + R.length := by
        simp [List.length_append]
        omega
      rw [hk, buildTable_single]
      simp only [nodeTree]
      have hleft : buildTable (buildTable tbl base L) (base + L.length) R
            (base + L.length - 1) = l := by
        rw [buildTable_preserves_below R (buildTable tbl base L) (base + L.length)
          (base + L.length - 1) (by omega)]
        rw [← hL]
        exact ihl base tbl
      have hright : buildTable (buildTable tbl base L) (base + L.length) R
            (base + L.length + R.length - 1) = r := by
        rw [← hR]
        exact ihr (base + L.length) (buildTable tbl base L)
      rw [hleft, hright]
  | mul l r ihl ihr =>
      intro base tbl
      simp only [lowerFrom]
      generalize hL : lowerFrom base l = L
      generalize hR : lowerFrom (base + L.length) r = R
      have hLpos : 0 < L.length := by rw [← hL]; exact lowerFrom_length_pos l base
      have hRpos : 0 < R.length := by rw [← hR]; exact lowerFrom_length_pos r (base + L.length)
      have hlen : (L ++ R ++ [FlatNode.mul (base + L.length - 1)
          (base + L.length + R.length - 1)]).length = L.length + R.length + 1 := by
        simp [List.length_append]
        omega
      rw [hlen]
      have hroot : base + (L.length + R.length + 1) - 1 = base + L.length + R.length := by omega
      rw [hroot]
      rw [buildTable_append, buildTable_append]
      have hk : base + (L ++ R).length = base + L.length + R.length := by
        simp [List.length_append]
        omega
      rw [hk, buildTable_single]
      simp only [nodeTree]
      have hleft : buildTable (buildTable tbl base L) (base + L.length) R
            (base + L.length - 1) = l := by
        rw [buildTable_preserves_below R (buildTable tbl base L) (base + L.length)
          (base + L.length - 1) (by omega)]
        rw [← hL]
        exact ihl base tbl
      have hright : buildTable (buildTable tbl base L) (base + L.length) R
            (base + L.length + R.length - 1) = r := by
        rw [← hR]
        exact ihr (base + L.length) (buildTable tbl base L)
      rw [hleft, hright]

/-- Rebuilding from `lower e` at its root gives back `e` exactly. -/
theorem buildTable_lower (e : Expr) :
    buildTable (fun _ => Expr.lit 0) 0 (lower e) ((lower e).length - 1) = e := by
  have h := buildTable_lowerFrom e 0 (fun _ => Expr.lit 0)
  simpa [lower] using h

/-! ## The general flat-IR theorem applies to every lowered table -/

/-- The generic flat-IR → old-tree agreement instantiated at `lower e`. -/
theorem evalFlat_lower_eq_eval_tree (e : Expr) (x : BitVec 32) :
    evalFlat (lower e) ((lower e).length - 1) x
      = eval (buildTable (fun _ => Expr.lit 0) 0 (lower e) ((lower e).length - 1)) x :=
  evalFlat_eq_eval_tree (lower e) ((lower e).length - 1) x (lower_wf e) (lower_root_lt e)

/-- **Round trip**: the old-tree → flat-IR agreement also follows from the
general well-formed-table theorem, because the lowering is well formed and
`buildTable` recovers the source tree.  This is the same statement as
`evalFlat_lower`, obtained through the other half of `IrSemantics.lean`. -/
theorem evalFlat_lower_via_tree (e : Expr) (x : BitVec 32) :
    evalFlat (lower e) ((lower e).length - 1) x = eval e x := by
  rw [evalFlat_lower_eq_eval_tree, buildTable_lower]

/-! ## Concrete sanity checks on the existing fixed examples -/

example : WF 0 (lower exprF) := lower_wf exprF
example : (lower exprF).length = 5 := by decide
example : evalFlat (lower exprDeepLeft) ((lower exprDeepLeft).length - 1) 3#32 = 42#32 := by decide

#print axioms wf_append
#print axioms wf_singleton
#print axioms lowerFrom_wf
#print axioms lower_wf
#print axioms lower_root_lt
#print axioms buildTable_append
#print axioms buildTable_single
#print axioms buildTable_preserves_below
#print axioms buildTable_lowerFrom
#print axioms buildTable_lower
#print axioms evalFlat_lower_eq_eval_tree
#print axioms evalFlat_lower_via_tree

end Fool.IrSemantics
