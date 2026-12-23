import Init.Data.BitVec.Basic
import GeneratedExamples

/-!
# `IrSemantics`: contract-1.0 u32 expression trees and the generated Lean definitions

Scope of this file (what is proved and what is not):

* The **old expression tree** is the contract-1.0 typed IR of `targets/ir.py`
  restricted to the shapes that validation accepts: `["lit", 1, n]` with
  `0 ≤ n < 2^32`, `["arg", 1, 0]`, and the binary nodes `Add` (semantic ID 1)
  and `Mul` (semantic ID 2) over u32 operands.  `Expr` below has exactly these
  four constructors, so every `Expr` is a well-typed contract-1.0 body.
* `eval e x` is the reference semantics of `targets.ir.eval_ir` written over
  `BitVec 32`: literals are `BitVec.ofNat 32 n`, the single argument is `x`,
  and `add`/`mul` are the wrapping 32-bit operations (`+`, `*` on
  `BitVec 32`, i.e. modulo 2^32).
* The **generated Lean definition** of `targets/lean.py` is a term of the
  grammar `Term`: `BitVec.ofNat 32 n`, `x`, `(a + b)`, `(a * b)`.
  `denote t x` is the value of such a term under the single binder `x`.
  `compile e` is the translation from the old tree to that term grammar
  (mirroring `targets.lean._expr`), and `render` reproduces the printed text
  (mirroring the parenthesisation and spacing of `targets.lean._expr`).
* **`compile_correct`** proves, for *every* old tree `e` and *every* u32 input
  `x`, that the denoted generated term equals the reference evaluation:
  `denote (compile e) x = eval e x`.  There is no hypothesis on `e` or `x`.
* The concrete definitions `fool_f`, `fool_g`, `fool_poly`, `fool_wrap`,
  `fool_deep_right`, `fool_deep_left` are imported verbatim from
  `GeneratedExamples.lean` (which `targets.gen_proofs` renders from
  `targets.emit_lean`).  For each of them `fool_* = denote (compile expr_*)`
  is proved by `rfl` (definitional equality with the generated term), and
  `fool_*_eq_eval` then gives agreement with `eval` for every u32 input.
  `render` is checked against the generated text for the same six examples
  by kernel `decide`.

Not proved here: that the Python generator `targets/lean.py` is correct for
arbitrary inputs (its `_expr` is a non-recursive pre-order printer; the Lean
`render`/`compile` are a re-implementation of its rules, matched to the
generated output on the six fixed examples and to `#eval` random checks in
`targets/test_targets.py`).  This file does not prove that the Lean parser
elaborates `render t` to `denote t`; the bridge is definitional equality with
the actual generated definitions, which are Lean terms already elaborated by
the kernel.  Nor is Wasm/WGSL code generation, the frontend, or `mul32`
covered; see `Mul32.lean`, `RedAt.lean` and `GeneratedExamples.lean`.
-/

namespace Fool.IrSemantics

/-! ## Old expression tree (contract-1.0 typed IR) -/

/-- Well-typed contract-1.0 u32 expressions: u32 literal, the single formal
parameter (`["arg", 1, 0]`), u32 addition (`Add`, ID 1) and u32
multiplication (`Mul`, ID 2). -/
inductive Expr where
  | lit (value : Nat)
  | arg
  | add (left right : Expr)
  | mul (left right : Expr)

/-- Reference semantics of the old tree: `targets.ir.eval_ir` over `BitVec 32`.
The literal is reduced modulo 2^32 (the validator restricts it to
`[0, 2^32-1]`, where this is the identity); `+` and `*` on `BitVec 32` wrap
modulo 2^32. -/
def eval : Expr → BitVec 32 → BitVec 32
  | .lit n, _ => BitVec.ofNat 32 n
  | .arg, x => x
  | .add l r, x => eval l x + eval r x
  | .mul l r, x => eval l x * eval r x

/-! ## Arithmetic reading of the reference semantics -/

/-- A literal denotes `n mod 2^32`. -/
theorem eval_lit_toNat (n : Nat) (x : BitVec 32) :
    (eval (.lit n) x).toNat = n % 2 ^ 32 := by
  simp [eval, BitVec.toNat_ofNat]

/-- The argument denotes the input itself. -/
theorem eval_arg (x : BitVec 32) : eval .arg x = x := rfl

/-- Addition wraps modulo 2^32. -/
theorem eval_add_toNat (l r : Expr) (x : BitVec 32) :
    (eval (.add l r) x).toNat = ((eval l x).toNat + (eval r x).toNat) % 2 ^ 32 := by
  simp [eval, BitVec.toNat_add]

/-- Multiplication wraps modulo 2^32. -/
theorem eval_mul_toNat (l r : Expr) (x : BitVec 32) :
    (eval (.mul l r) x).toNat = ((eval l x).toNat * (eval r x).toNat) % 2 ^ 32 := by
  simp [eval, BitVec.toNat_mul]

/-! ## Generated Lean terms -/

/-- Grammar of the terms printed by `targets.lean._expr`:
`BitVec.ofNat 32 n`, the binder `x`, `(a + b)` and `(a * b)`. -/
inductive Term where
  | ofNat (value : Nat)
  | var
  | add (left right : Term)
  | mul (left right : Term)

/-- Denotation of a generated term under the fixed binder `x`.  This is
literally Lean's evaluation of the generated definition body: `BitVec.ofNat 32`
for a literal, `x` for the parameter, `+` and `*` on `BitVec 32` for the two
operators. -/
def denote : Term → BitVec 32 → BitVec 32
  | .ofNat n, _ => BitVec.ofNat 32 n
  | .var, x => x
  | .add a b, x => denote a x + denote b x
  | .mul a b, x => denote a x * denote b x

/-- The generator `targets.lean._expr` as a function on the old tree.  A
literal becomes `BitVec.ofNat 32 n`, the argument becomes `x`, and `Add`/`Mul`
become `+`/`*` with both operands parenthesised. -/
def compile : Expr → Term
  | .lit n => .ofNat n
  | .arg => .var
  | .add l r => .add (compile l) (compile r)
  | .mul l r => .mul (compile l) (compile r)

/-- The printed text of a term, mirroring `targets.lean._expr`: literals are
`BitVec.ofNat 32 n`, the binder is `x`, and every binary node is wrapped in
parentheses with single spaces around the operator. -/
def render : Term → String
  | .ofNat n => "BitVec.ofNat 32 " ++ toString n
  | .var => "x"
  | .add a b => "(" ++ render a ++ " + " ++ render b ++ ")"
  | .mul a b => "(" ++ render a ++ " * " ++ render b ++ ")"

/-! ## Main theorem: every old tree agrees with its generated Lean term -/

/-- The translation from the old expression tree to the generated Lean term
grammar preserves the value on every u32 input. -/
theorem compile_correct (e : Expr) (x : BitVec 32) :
    denote (compile e) x = eval e x := by
  induction e generalizing x with
  | lit n => rfl
  | arg => rfl
  | add l r ihl ihr =>
      simp only [compile, denote, eval, ihl, ihr]
  | mul l r ihl ihr =>
      simp only [compile, denote, eval, ihl, ihr]

/-- The same statement with the input written as a natural number in
`[0, 2^32-1]`: the generated Lean term evaluated at `BitVec.ofNat 32 x`
equals the reference semantics at that value. -/
theorem compile_correct_ofNat (e : Expr) (n : Nat) :
    denote (compile e) (BitVec.ofNat 32 n) = eval e (BitVec.ofNat 32 n) :=
  compile_correct e (BitVec.ofNat 32 n)

/-- Closed form of the generated term's value: every old tree denotes a
polynomial in the input with constants reduced modulo 2^32.  This is an
immediate consequence of `compile_correct`; it records that the only
observable is the returned `BitVec 32`. -/
theorem compile_toNat (e : Expr) (x : BitVec 32) :
    (denote (compile e) x).toNat = (eval e x).toNat := by
  rw [compile_correct]

/-! ## Fixed examples from `targets/examples.py` -/

/-- `fn f(x:u32)->u32{return 1+x*2}` -/
def exprF : Expr := .add (.lit 1) (.mul .arg (.lit 2))

/-- `(1+x)*2` -/
def exprG : Expr := .mul (.add (.lit 1) .arg) (.lit 2)

/-- `x*x + 3*x + 7` (the IR parameter is named `y`; the binder is `x`) -/
def exprPoly : Expr :=
  .add (.add (.mul .arg .arg) (.mul (.lit 3) .arg)) (.lit 7)

/-- `4294967295 * 4294967295 + 4294967295` -/
def exprWrap : Expr :=
  .add (.mul (.lit 4294967295) (.lit 4294967295)) (.lit 4294967295)

/-- `x*(1 + x*(1 + x*(1 + x*2)))` -/
def exprDeepRight : Expr :=
  .mul .arg (.add (.lit 1) (.mul .arg (.add (.lit 1)
    (.mul .arg (.add (.lit 1) (.mul .arg (.lit 2)))))))

/-- `((((x*x)*x) + (x*x)) + x) + 1 + 2` -/
def exprDeepLeft : Expr :=
  .add (.add (.add (.add (.mul (.mul .arg .arg) .arg) (.mul .arg .arg)) .arg)
    (.lit 1)) (.lit 2)

/-- The printed term for each fixed example equals the body text of the
corresponding definition in `GeneratedExamples.lean` (produced by
`targets.emit_lean`). -/
example : render (compile exprF) = "(BitVec.ofNat 32 1 + (x * BitVec.ofNat 32 2))" := by decide
example : render (compile exprG) = "((BitVec.ofNat 32 1 + x) * BitVec.ofNat 32 2)" := by decide
example : render (compile exprPoly) =
    "(((x * x) + (BitVec.ofNat 32 3 * x)) + BitVec.ofNat 32 7)" := by decide
example : render (compile exprWrap) =
    "((BitVec.ofNat 32 4294967295 * BitVec.ofNat 32 4294967295) + BitVec.ofNat 32 4294967295)" := by decide
example : render (compile exprDeepRight) =
    "(x * (BitVec.ofNat 32 1 + (x * (BitVec.ofNat 32 1 + (x * (BitVec.ofNat 32 1 + (x * BitVec.ofNat 32 2)))))))" := by decide
example : render (compile exprDeepLeft) =
    "((((((x * x) * x) + (x * x)) + x) + BitVec.ofNat 32 1) + BitVec.ofNat 32 2)" := by decide

/-- Each actual generated definition (imported from `GeneratedExamples.lean`)
is definitionally equal to the denotation of the compiled old tree. -/
theorem fool_f_eq_denote : fool_f = denote (compile exprF) := rfl
theorem fool_g_eq_denote : fool_g = denote (compile exprG) := rfl
theorem fool_poly_eq_denote : fool_poly = denote (compile exprPoly) := rfl
theorem fool_wrap_eq_denote : fool_wrap = denote (compile exprWrap) := rfl
theorem fool_deep_right_eq_denote : fool_deep_right = denote (compile exprDeepRight) := rfl
theorem fool_deep_left_eq_denote : fool_deep_left = denote (compile exprDeepLeft) := rfl

/-- All-input agreement of each actual generated Lean definition with the
reference semantics of its old tree. -/
theorem fool_f_eq_eval (x : BitVec 32) : fool_f x = eval exprF x := by
  rw [fool_f_eq_denote]; exact compile_correct exprF x

theorem fool_g_eq_eval (x : BitVec 32) : fool_g x = eval exprG x := by
  rw [fool_g_eq_denote]; exact compile_correct exprG x

theorem fool_poly_eq_eval (x : BitVec 32) : fool_poly x = eval exprPoly x := by
  rw [fool_poly_eq_denote]; exact compile_correct exprPoly x

theorem fool_wrap_eq_eval (x : BitVec 32) : fool_wrap x = eval exprWrap x := by
  rw [fool_wrap_eq_denote]; exact compile_correct exprWrap x

theorem fool_deep_right_eq_eval (x : BitVec 32) :
    fool_deep_right x = eval exprDeepRight x := by
  rw [fool_deep_right_eq_denote]; exact compile_correct exprDeepRight x

theorem fool_deep_left_eq_eval (x : BitVec 32) :
    fool_deep_left x = eval exprDeepLeft x := by
  rw [fool_deep_left_eq_denote]; exact compile_correct exprDeepLeft x

/-! ## Flat IR v2 (`targets/flat_ir.py`) -/

/-- A flat node of `targets/flat_ir.py`, restricted to the fields that affect
the value: `lit value` is `FlatNode(kind="lit", sem=0, operands=(), value=v)`,
`arg` is `FlatNode(kind="arg", sem=0, operands=(), value=0)`, `add l r` is
`FlatNode(kind="op", sem=ADD=1, operands=(l, r), value=0)` and `mul l r` is
`FlatNode(kind="op", sem=MUL=2, operands=(l, r), value=0)`.  Type (always
u32), stable ID (the node's index in the module table), source position,
function name/parameter and module version do not affect the value. -/
inductive FlatNode where
  | lit (value : Nat)
  | arg
  | add (left right : Nat)
  | mul (left right : Nat)

/-- Value of one node given the already computed value table `values`
(`values i` is the value of the node with stable ID `i`). -/
def evalNode (values : Nat → BitVec 32) (x : BitVec 32) : FlatNode → BitVec 32
  | .lit n => BitVec.ofNat 32 n
  | .arg => x
  | .add l r => values l + values r
  | .mul l r => values l * values r

/-- Forward scan of `targets.flat_ir.eval_flat`: starting at node index `k`,
each node reads the values of its (earlier) operands from the table and writes
its own value at its index. -/
def scan (x : BitVec 32) : (Nat → BitVec 32) → Nat → List FlatNode → (Nat → BitVec 32)
  | values, _, [] => values
  | values, k, n :: ns =>
      scan x (fun j => if j = k then evalNode values x n else values j) (k + 1) ns

/-- Value of a flat function: scan the whole table from zero and read the root.
This is `eval_flat(FlatFunction(nodes, root, start=0, ...), x)`; a function
slice with `start > 0` is handled by shifting indices down by `start`. -/
def evalFlat (nodes : List FlatNode) (root : Nat) (x : BitVec 32) : BitVec 32 :=
  scan x (fun _ => (0#32 : BitVec 32)) 0 nodes root

/-- Canonical left-to-right postorder lowering of an old tree, mirroring
`targets.flat_ir._lower_typed` on a tree: the left subtree, the right subtree,
then the operator node.  `base` is the first node ID of the slice; every
operand ID is an absolute index in the resulting table.  The root of
`lowerFrom base e` is its last node, at index `base + length - 1`. -/
def lowerFrom (base : Nat) : Expr → List FlatNode
  | .lit n => [.lit n]
  | .arg => [.arg]
  | .add l r =>
      let L := lowerFrom base l
      let R := lowerFrom (base + L.length) r
      L ++ R ++ [.add (base + L.length - 1) (base + L.length + R.length - 1)]
  | .mul l r =>
      let L := lowerFrom base l
      let R := lowerFrom (base + L.length) r
      L ++ R ++ [.mul (base + L.length - 1) (base + L.length + R.length - 1)]

/-- The flat node table `lower_function` produces for one contract-1.0
function (IDs starting at 0, no source positions). -/
def lower (e : Expr) : List FlatNode := lowerFrom 0 e

/-- Printed form of a flat node table, used to compare the Lean lowering with
`targets.flat_ir.lower_function` output: `id:kind value` for literals,
`id:arg`, `id:add l r`, `id:mul l r`, joined with `;`. -/
def renderFlatNode : FlatNode → String
  | .lit n => "lit " ++ toString n
  | .arg => "arg"
  | .add l r => "add " ++ toString l ++ " " ++ toString r
  | .mul l r => "mul " ++ toString l ++ " " ++ toString r

def renderFlat (nodes : List FlatNode) : String :=
  String.intercalate ";" ((List.range nodes.length).map fun i =>
    toString i ++ ":" ++ renderFlatNode (nodes.getD i (.lit 0)))

/-! ### Lemmas about the forward scan -/

theorem scan_append (x : BitVec 32) (nodes₁ nodes₂ : List FlatNode) :
    ∀ (values : Nat → BitVec 32) (k : Nat),
      scan x values k (nodes₁ ++ nodes₂)
        = scan x (scan x values k nodes₁) (k + nodes₁.length) nodes₂ := by
  induction nodes₁ with
  | nil =>
      intro values k
      simp [scan]
  | cons n ns ih =>
      intro values k
      simp only [List.cons_append, scan, List.length_cons]
      rw [ih]
      congr 1
      omega

/-- Scanning from index `k` never changes entries below `k`. -/
theorem scan_preserves_below (x : BitVec 32) (nodes : List FlatNode) :
    ∀ (values : Nat → BitVec 32) (k j : Nat), j < k →
      scan x values k nodes j = values j := by
  induction nodes with
  | nil =>
      intro values k j _
      rfl
  | cons n ns ih =>
      intro values k j hj
      simp only [scan]
      rw [ih _ (k + 1) j (by omega)]
      rw [if_neg (Nat.ne_of_lt hj)]

/-- Scanning a one-node list writes the node's value at its own index. -/
theorem scan_single (x : BitVec 32) (values : Nat → BitVec 32) (k : Nat) (n : FlatNode) :
    scan x values k [n] k = evalNode values x n := by
  simp [scan]

/-! ### Old tree to flat IR: evaluation agreement -/

/-- Every lowering is non-empty. -/
theorem lowerFrom_length_pos (e : Expr) : ∀ base : Nat, 0 < (lowerFrom base e).length := by
  induction e with
  | lit n => intro base; simp [lowerFrom]
  | arg => intro base; simp [lowerFrom]
  | add l r ihl ihr =>
      intro base
      simp [lowerFrom, List.length_append]
      omega
  | mul l r ihl ihr =>
      intro base
      simp [lowerFrom, List.length_append]
      omega

/-- Scanning `lowerFrom base e` from index `base` yields, at the root index
`base + length - 1`, the reference value `eval e x`.  No assumption is made on
`values`: the lowering only reads entries it has written itself. -/
theorem scan_lowerFrom (e : Expr) :
    ∀ (base : Nat) (values : Nat → BitVec 32) (x : BitVec 32),
      scan x values base (lowerFrom base e) (base + (lowerFrom base e).length - 1)
        = eval e x := by
  induction e with
  | lit n =>
      intro base values x
      simp [lowerFrom, scan, evalNode, eval]
  | arg =>
      intro base values x
      simp [lowerFrom, scan, evalNode, eval]
  | add l r ihl ihr =>
      intro base values x
      simp only [lowerFrom]
      generalize hL : lowerFrom base l = L
      generalize hR : lowerFrom (base + L.length) r = R
      have hLpos : 0 < L.length := by rw [← hL]; exact lowerFrom_length_pos l base
      -- root index after both subtrees
      have hlen : (L ++ R ++ [FlatNode.add (base + L.length - 1)
          (base + L.length + R.length - 1)]).length = L.length + R.length + 1 := by
        simp [List.length_append]
        omega
      rw [hlen]
      have hroot : base + (L.length + R.length + 1) - 1 = base + L.length + R.length := by omega
      rw [hroot]
      rw [scan_append, scan_append]
      rw [List.length_append, ← Nat.add_assoc]
      rw [scan_single]
      simp only [evalNode, eval]
      have hleft : scan x (scan x values base L) (base + L.length) R
            (base + L.length - 1) = eval l x := by
        rw [scan_preserves_below x R (scan x values base L) (base + L.length)
          (base + L.length - 1) (by omega)]
        rw [← hL]
        exact ihl base values x
      have hright : scan x (scan x values base L) (base + L.length) R
            (base + L.length + R.length - 1) = eval r x := by
        rw [← hR]
        exact ihr (base + L.length) (scan x values base L) x
      rw [hleft, hright]
  | mul l r ihl ihr =>
      intro base values x
      simp only [lowerFrom]
      generalize hL : lowerFrom base l = L
      generalize hR : lowerFrom (base + L.length) r = R
      have hLpos : 0 < L.length := by rw [← hL]; exact lowerFrom_length_pos l base
      have hlen : (L ++ R ++ [FlatNode.mul (base + L.length - 1)
          (base + L.length + R.length - 1)]).length = L.length + R.length + 1 := by
        simp [List.length_append]
        omega
      rw [hlen]
      have hroot : base + (L.length + R.length + 1) - 1 = base + L.length + R.length := by omega
      rw [hroot]
      rw [scan_append, scan_append]
      rw [List.length_append, ← Nat.add_assoc]
      rw [scan_single]
      simp only [evalNode, eval]
      have hleft : scan x (scan x values base L) (base + L.length) R
            (base + L.length - 1) = eval l x := by
        rw [scan_preserves_below x R (scan x values base L) (base + L.length)
          (base + L.length - 1) (by omega)]
        rw [← hL]
        exact ihl base values x
      have hright : scan x (scan x values base L) (base + L.length) R
            (base + L.length + R.length - 1) = eval r x := by
        rw [← hR]
        exact ihr (base + L.length) (scan x values base L) x
      rw [hleft, hright]

/-- **Old tree → flat IR evaluation agreement**: for every contract-1.0 old
tree `e` and every u32 input `x`, evaluating the flat table produced by the
lowering at its root gives the reference value `eval e x`. -/
theorem evalFlat_lower (e : Expr) (x : BitVec 32) :
    evalFlat (lower e) ((lower e).length - 1) x = eval e x := by
  have h := scan_lowerFrom e 0 (fun _ => (0#32 : BitVec 32)) x
  simpa [evalFlat, lower, Nat.zero_add] using h

/-- Lowered tables are non-empty and their root is the last node. -/
theorem lower_length_pos (e : Expr) : 0 < (lower e).length :=
  lowerFrom_length_pos e 0

/-! ### Flat IR to old tree: evaluation agreement for any well-formed table -/

/-- Tree read off the value table while building it from a flat table. -/
def nodeTree (tbl : Nat → Expr) : FlatNode → Expr
  | .lit n => .lit n
  | .arg => .arg
  | .add l r => .add (tbl l) (tbl r)
  | .mul l r => .mul (tbl l) (tbl r)

/-- Forward scan that builds the typed old tree of every node (the Lean
counterpart of `targets.flat_ir._build_typed`). -/
def buildTable : (Nat → Expr) → Nat → List FlatNode → (Nat → Expr)
  | tbl, _, [] => tbl
  | tbl, k, n :: ns =>
      buildTable (fun j => if j = k then nodeTree tbl n else tbl j) (k + 1) ns

/-- A single node at index `k` has only earlier operands. -/
def nodeWF (k : Nat) : FlatNode → Prop
  | .add l r => l < k ∧ r < k
  | .mul l r => l < k ∧ r < k
  | _ => True

/-- Structural well-formedness of a flat node list starting at index `k`:
every operator's two operands are indices strictly below the operator's own
index.  This is the operand rule checked by `flat_ir._check_structure`; the
canonical-postorder and reachability checks are not needed for evaluation. -/
def WF (k : Nat) : List FlatNode → Prop
  | [] => True
  | n :: ns => nodeWF k n ∧ WF (k + 1) ns

/-- At every index of a well-formed table, the forward scan equals the
reference evaluation of the tree built at that index. -/
theorem scan_build (nodes : List FlatNode) :
    ∀ (vals : Nat → BitVec 32) (tbl : Nat → Expr) (k : Nat) (x : BitVec 32),
      WF k nodes →
      (∀ j, j < k → vals j = eval (tbl j) x) →
      ∀ j, j < k + nodes.length →
        scan x vals k nodes j = eval (buildTable tbl k nodes j) x := by
  induction nodes with
  | nil =>
      intro vals tbl k x _ hinv j hj
      simp only [List.length_nil, Nat.add_zero] at hj
      simpa [scan, buildTable] using hinv j hj
  | cons n ns ih =>
      intro vals tbl k x hwf hinv j hj
      rw [List.length_cons] at hj
      have hhead : nodeWF k n := hwf.1
      have htail : WF (k + 1) ns := hwf.2
      -- the head node's value agrees with its tree
      have hnode : evalNode vals x n = eval (nodeTree tbl n) x := by
        cases n with
        | lit v => rfl
        | arg => rfl
        | add l r =>
            have hh := hhead
            simp only [nodeWF] at hh
            obtain ⟨hl, hr⟩ := hh
            simp only [evalNode, nodeTree, eval]
            rw [hinv l hl, hinv r hr]
        | mul l r =>
            have hh := hhead
            simp only [nodeWF] at hh
            obtain ⟨hl, hr⟩ := hh
            simp only [evalNode, nodeTree, eval]
            rw [hinv l hl, hinv r hr]
      -- invariant for the next index
      have hinv' : ∀ j, j < k + 1 →
          (fun j => if j = k then evalNode vals x n else vals j) j
            = eval ((fun j => if j = k then nodeTree tbl n else tbl j) j) x := by
        intro j hj
        by_cases hjk : j = k
        · subst hjk
          simp [hnode]
        · simp only [if_neg hjk]
          exact hinv j (by omega)
      -- unfold one step and apply the induction hypothesis
      have hstep := ih (fun j => if j = k then evalNode vals x n else vals j)
        (fun j => if j = k then nodeTree tbl n else tbl j) (k + 1) x htail hinv' j (by omega)
      simpa [scan, buildTable] using hstep

/-- **Flat IR → old tree evaluation agreement**: for any flat node table whose
operator operands are earlier nodes and whose root index is in range,
`eval_flat` agrees with the reference semantics of the tree reconstructed by a
forward scan.  Sharing is handled because the table stores each node's value
once and every parent reads the same entry. -/
theorem evalFlat_eq_eval_tree (nodes : List FlatNode) (root : Nat) (x : BitVec 32)
    (hwf : WF 0 nodes) (hroot : root < nodes.length) :
    evalFlat nodes root x
      = eval (buildTable (fun _ => Expr.lit 0) 0 nodes root) x := by
  have h := scan_build nodes (fun _ => (0#32 : BitVec 32)) (fun _ => Expr.lit 0) 0 x hwf
    (by intro j hj; omega) root (by omega)
  simpa [evalFlat] using h

/-! ### Lowering agreement with `targets/flat_ir.lower_function`

`renderFlat (lower expr_*)` for the six fixed examples equals the `id:kind`
text produced by `targets.flat_ir.lower_function` on the corresponding
`targets.examples` dictionaries (computed by Python, pasted here). -/

example : renderFlat (lower exprF) = "0:lit 1;1:arg;2:lit 2;3:mul 1 2;4:add 0 3" := by decide
example : renderFlat (lower exprG) = "0:lit 1;1:arg;2:add 0 1;3:lit 2;4:mul 2 3" := by decide
example : renderFlat (lower exprPoly) =
    "0:arg;1:arg;2:mul 0 1;3:lit 3;4:arg;5:mul 3 4;6:add 2 5;7:lit 7;8:add 6 7" := by decide
example : renderFlat (lower exprWrap) =
    "0:lit 4294967295;1:lit 4294967295;2:mul 0 1;3:lit 4294967295;4:add 2 3" := by decide
example : renderFlat (lower exprDeepRight) =
    "0:arg;1:lit 1;2:arg;3:lit 1;4:arg;5:lit 1;6:arg;7:lit 2;8:mul 6 7;9:add 5 8;10:mul 4 9;11:add 3 10;12:mul 2 11;13:add 1 12;14:mul 0 13" := by decide
example : renderFlat (lower exprDeepLeft) =
    "0:arg;1:arg;2:mul 0 1;3:arg;4:mul 2 3;5:arg;6:arg;7:mul 5 6;8:add 4 7;9:arg;10:add 8 9;11:lit 1;12:add 10 11;13:lit 2;14:add 12 13" := by decide

/-- Concrete evaluations of the lowered flat tables. -/
example : evalFlat (lower exprF) ((lower exprF).length - 1) 1#32 = 3#32 := by decide
example : evalFlat (lower exprF) ((lower exprF).length - 1) 4294967295#32 = 4294967295#32 := by decide
example : evalFlat (lower exprWrap) ((lower exprWrap).length - 1) 7#32 = 0#32 := by decide
example : evalFlat (lower exprDeepRight) ((lower exprDeepRight).length - 1) 2#32 = 46#32 := by decide
example : evalFlat (lower exprDeepLeft) ((lower exprDeepLeft).length - 1) 3#32 = 42#32 := by decide

/-! Concrete sanity checks of the reference semantics. -/
example : eval exprF 1#32 = 3#32 := by decide
example : eval exprF 4294967295#32 = 4294967295#32 := by decide
example : eval exprWrap 7#32 = 0#32 := by decide
example : eval exprDeepRight 2#32 = 46#32 := by decide
example : eval exprDeepLeft 3#32 = 42#32 := by decide

#print axioms lowerFrom_length_pos
#print axioms scan_append
#print axioms scan_preserves_below
#print axioms scan_single
#print axioms scan_lowerFrom
#print axioms evalFlat_lower
#print axioms lower_length_pos
#print axioms scan_build
#print axioms evalFlat_eq_eval_tree
#print axioms eval_lit_toNat
#print axioms eval_arg
#print axioms eval_add_toNat
#print axioms eval_mul_toNat
#print axioms compile_correct
#print axioms compile_correct_ofNat
#print axioms compile_toNat
#print axioms fool_f_eq_denote
#print axioms fool_f_eq_eval
#print axioms fool_g_eq_eval
#print axioms fool_poly_eq_eval
#print axioms fool_wrap_eq_eval
#print axioms fool_deep_right_eq_eval
#print axioms fool_deep_left_eq_eval

end Fool.IrSemantics
