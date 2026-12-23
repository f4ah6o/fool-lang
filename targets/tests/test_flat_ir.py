"""Regression tests for Flat IR v2 (``targets/flat_ir.py``).

The tests are imported by ``targets.test_targets`` so the existing entry point
``python -m targets.test_targets`` (and its ``--cpu`` mode) runs them.  Every
test is GPU-free: Flat IR is pure Python and never touches wgpu, Node or Lean.
The one test in group ``wasm`` executes the old Wasm path on Node.js through
``targets.run_wasm``.

What is pinned here:

* the versioned schema (format ``fool-flat-ir``, version 2, node fields,
  stable global IDs, function boundaries, positions) and JSON round trips;
* canonical left-to-right postorder, operand order (add/mul commute in value,
  so order is asserted on the node table and on operand IDs), stable IDs and
  function boundaries for multi-function modules;
* non-recursive bidirectional conversion between the old typed tree
  (``targets.ir.Function`` / ``Lit`` / ``Arg`` / ``Bin``) and Flat IR, and the
  contract nested-list dict via ``raise_ir``;
* evaluation agreement ``eval_flat(lower(tree), x) == eval_ir(raise_ir(...), x)``
  for hand examples, fixed-seed random expressions and shared DAGs;
* rejection of malformed, non-postorder, non-canonical and wrong-version
  flat tables;
* the old compatible path (``emit_wasm`` / ``emit_wgsl`` / ``emit_lean`` /
  ``run_wasm``) is byte-for-byte unchanged for the raised contract IR.
"""

from __future__ import annotations

import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from targets import (  # noqa: E402
    IrError,
    emit_lean,
    emit_wasm,
    emit_wgsl,
    eval_ir,
    run_wasm,
)
from targets import flat_ir as flat  # noqa: E402
from targets.examples import CHECKS, EXAMPLES  # noqa: E402
from targets.flat_ir import (  # noqa: E402
    ADD,
    MUL,
    U32,
    U32_MAX,
    FlatFunction,
    FlatModule,
    FlatNode,
    check_flat_function,
    check_flat_module,
    eval_flat,
    flat_from_dict,
    flat_to_dict,
    lower_function,
    lower_module,
    raise_function,
    raise_ir,
    raise_ir_module,
    raise_module,
)
from targets.ir import Arg, Bin, Function, Lit, check_function  # noqa: E402

MASK = 2**32 - 1


def flat_test(group: str):
    def deco(fn):
        fn._group = group
        fn._gpu = False
        return fn

    return deco


def independent_ref(ir: dict, x: int) -> int:
    """Independent recursive reference used only to cross-check evaluations."""
    def go(e):
        if e[0] == "lit":
            return e[2]
        if e[0] == "arg":
            return x
        a, b = go(e[2]), go(e[3])
        if e[0] == ADD:
            return (a + b) & MASK
        if e[0] == MUL:
            return (a * b) & MASK
        raise AssertionError(e)

    return go(ir["body"]) & MASK


def random_expr(rng: random.Random, depth: int):
    if depth <= 0 or rng.random() < 0.3:
        if rng.random() < 0.55:
            return ["arg", U32, 0]
        edge = rng.random() < 0.6
        return ["lit", U32, rng.choice([0, 1, 63, 64, 127, 128, 2**31 - 1, 2**31, 2**31 + 1, MASK]) if edge else rng.randrange(2**32)]
    op = rng.choice([ADD, MUL])
    return [op, U32, random_expr(rng, depth - 1), random_expr(rng, depth - 1)]


def random_irs(seed: int, count: int) -> list[dict]:
    rng = random.Random(seed)
    return [
        {"name": f"r{i}", "param": "x", "body": random_expr(rng, 1 + i % 5)}
        for i in range(count)
    ]


RANDOM_IRS = random_irs(20261224, 40)
XS = [0, 1, 3, 2**31, 2**31 + 1, MASK, 123456789, 0xDEADBEEF]


# ---------------------------------------------------------------------------
# Schema, versioning, JSON interchange
# ---------------------------------------------------------------------------


@flat_test("ir")
def test_flat_schema_constants_and_hand_example():
    assert flat.FLAT_IR_FORMAT == "fool-flat-ir"
    assert flat.FLAT_IR_VERSION == 2
    assert (flat.KIND_LIT, flat.KIND_ARG, flat.KIND_OP) == ("lit", "arg", "op")
    assert (flat.SEM_LITERAL, flat.SEM_ARGUMENT, ADD, MUL, U32) == (0, 0, 1, 2, 1)

    ir = {"name": "f", "param": "x", "body": [ADD, U32, ["lit", U32, 1], [MUL, U32, ["arg", U32, 0], ["lit", U32, 2]]]}
    fn = lower_function(ir)
    assert isinstance(fn, FlatFunction)
    assert (fn.name, fn.param, fn.root, fn.start, fn.end) == ("f", "x", 4, 0, 5)
    assert fn.nodes == (
        FlatNode(0, "lit", 0, U32, (), 1, None),
        FlatNode(1, "arg", 0, U32, (), 0, None),
        FlatNode(2, "lit", 0, U32, (), 2, None),
        FlatNode(3, "op", MUL, U32, (1, 2), 0, None),
        FlatNode(4, "op", ADD, U32, (0, 3), 0, None),
    )
    # Every operand ID is strictly smaller than its parent; root is last.
    for node in fn.nodes:
        assert all(op < node.id for op in node.operands)
    assert fn.root == fn.end - 1
    assert check_flat_function(fn) is fn
    # Typed old tree round trip.
    tree = raise_function(fn)
    assert isinstance(tree, Function)
    assert tree == check_function(ir)
    assert lower_function(tree) == fn
    # Contract dict round trip and evaluation.
    assert raise_ir(fn) == ir
    assert lower_function(ir) == fn
    for x in XS:
        assert eval_flat(fn, x) == eval_ir(ir, x) == independent_ref(ir, x)


@flat_test("ir")
def test_flat_operand_order_is_preserved_for_commuting_operators():
    # add/mul are commutative in value, so operand order is checked on the
    # node table (IDs, operand tuples) and on the postorder sequence, not only
    # on the result.
    a = lower_function({"name": "f", "param": "x", "body": [ADD, U32, ["lit", U32, 4294967295], ["arg", U32, 0]]})
    b = lower_function({"name": "f", "param": "x", "body": [ADD, U32, ["arg", U32, 0], ["lit", U32, 4294967295]]})
    assert [n.kind for n in a.nodes] == ["lit", "arg", "op"]
    assert [n.kind for n in b.nodes] == ["arg", "lit", "op"]
    # Both parents read (id 0, id 1); what differs is which operand kind sits
    # at the lower ID, i.e. the postorder left-to-right layout.
    assert a.nodes[2].operands == b.nodes[2].operands == (0, 1)
    assert (a.nodes[0].kind, a.nodes[1].kind) == ("lit", "arg")
    assert (b.nodes[0].kind, b.nodes[1].kind) == ("arg", "lit")
    assert a != b
    for x in XS:
        assert eval_flat(a, x) == eval_flat(b, x)  # same value, different layout

    c = lower_function({"name": "f", "param": "x", "body": [MUL, U32, [ADD, U32, ["lit", U32, 1], ["arg", U32, 0]], ["lit", U32, 2]]})
    d = lower_function({"name": "f", "param": "x", "body": [ADD, U32, ["lit", U32, 1], [MUL, U32, ["arg", U32, 0], ["lit", U32, 2]]]})
    assert [n.kind for n in c.nodes] == ["lit", "arg", "op", "lit", "op"]
    assert [n.sem for n in c.nodes] == [0, 0, ADD, 0, MUL]
    assert [n.kind for n in d.nodes] == ["lit", "arg", "lit", "op", "op"]
    assert [n.sem for n in d.nodes] == [0, 0, 0, MUL, ADD]
    assert eval_flat(c, 3) == 8 and eval_flat(d, 3) == 7
    # Right-nested versus left-nested chains have different operand IDs.
    left = lower_function({"name": "f", "param": "x", "body": [ADD, U32, [ADD, U32, ["lit", U32, 1], ["lit", U32, 2]], ["lit", U32, 3]]})
    right = lower_function({"name": "f", "param": "x", "body": [ADD, U32, ["lit", U32, 1], [ADD, U32, ["lit", U32, 2], ["lit", U32, 3]]]})
    assert left.nodes[-1].operands == (2, 3)
    assert right.nodes[-1].operands == (0, 3)
    assert left.nodes[2].operands == (0, 1)
    assert right.nodes[3].operands == (1, 2)
    assert left != right
    for x in XS:
        assert eval_flat(left, x) == eval_flat(right, x) == 6


@flat_test("ir")
def test_flat_single_leaves_and_u32_boundaries():
    for value in (0, 1, 63, 64, 127, 128, 2**31 - 1, 2**31, 2**31 + 1, U32_MAX - 1, U32_MAX):
        fn = lower_function({"name": "k", "param": "x", "body": ["lit", U32, value]})
        assert fn.nodes == (FlatNode(0, "lit", 0, U32, (), value, None),)
        assert (fn.root, fn.start, fn.end) == (0, 0, 1)
        assert raise_ir(fn) == {"name": "k", "param": "x", "body": ["lit", U32, value]}
        assert eval_flat(fn, 123) == value
        assert lower_function(raise_function(fn)) == fn
    arg = lower_function({"name": "id", "param": "y", "body": ["arg", U32, 0]})
    assert arg.nodes == (FlatNode(0, "arg", 0, U32, (), 0, None),)
    assert raise_ir(arg) == {"name": "id", "param": "y", "body": ["arg", U32, 0]}
    for x in XS:
        assert eval_flat(arg, x) == x


@flat_test("ir")
def test_flat_versioned_json_roundtrip_and_version_rejection():
    module = lower_module(RANDOM_IRS[:6])
    data = flat_to_dict(module)
    assert data["format"] == "fool-flat-ir" and data["version"] == 2
    assert set(data) == {"format", "version", "nodes", "functions"}
    assert set(data["nodes"][0]) == {"id", "kind", "sem", "type", "operands", "value", "pos"}
    assert set(data["functions"][0]) == {"name", "param", "root", "start", "end"}
    text = json.dumps(data, sort_keys=True)
    restored = flat_from_dict(json.loads(text))
    assert restored == module
    assert raise_module(restored) == raise_module(module)
    assert raise_ir_module(restored) == RANDOM_IRS[:6]
    # Wrong format / version / shape are rejected, never coerced.
    for bad in (
        {**data, "version": 1},
        {**data, "version": 3},
        {**data, "version": "2"},
        {**data, "version": True},
        {**data, "version": 2.0},
        {**data, "format": "fool-flat-ir/1"},
        {k: v for k, v in data.items() if k != "version"},
        {k: v for k, v in data.items() if k != "format"},
        {**data, "nodes": "nope"},
        {**data, "functions": "nope"},
    ):
        try:
            flat_from_dict(bad)
        except IrError:
            pass
        else:  # pragma: no cover - failure path
            raise AssertionError(f"bad flat IR accepted: {bad!r}")
    # Direct module construction with a wrong header is rejected too.
    for version, fmt in ((1, flat.FLAT_IR_FORMAT), (3, flat.FLAT_IR_FORMAT), (2, "other"), (True, flat.FLAT_IR_FORMAT)):
        try:
            check_flat_module(FlatModule(version, fmt, module.nodes, module.functions))
        except IrError:
            pass
        else:  # pragma: no cover
            raise AssertionError((version, fmt))


# ---------------------------------------------------------------------------
# Bidirectional conversion: random, typed, shared DAG, deep
# ---------------------------------------------------------------------------


@flat_test("ir")
def test_flat_random_roundtrip_and_eval_agreement():
    for index, ir in enumerate(RANDOM_IRS):
        fn = lower_function(ir)
        # Stable IDs: lowering the same input twice gives the identical table.
        assert lower_function(ir) == fn, index
        # Tree -> flat -> tree is the identity on the typed old tree.
        tree = raise_function(fn)
        assert tree == check_function(ir), index
        # Flat -> tree -> flat is the identity on the canonical table.
        assert lower_function(tree) == fn, index
        # Dict round trip and single-element list convenience.
        assert raise_ir(fn) == ir, index
        assert lower_function([ir]) == fn, index
        assert lower_function(check_function(ir)) == fn, index
        assert check_flat_function(fn) is fn
        for x in XS:
            want = independent_ref(ir, x)
            assert eval_flat(fn, x) == want, (index, x)
            assert eval_ir(raise_ir(fn), x) == want, (index, x)
        # Module of one function: IDs still start at 0.
        module = lower_module([ir])
        assert module.boundaries == ((0, fn.end, fn.root),)
        assert module.nodes == fn.nodes
        assert eval_flat(module, XS[0]) == eval_flat(fn, XS[0])


@flat_test("ir")
def test_flat_shared_dag_is_preserved_and_evaluated_once():
    # d = x; repeat d = d + d twelve times: 4096*x with only 13 flat nodes.
    leaf = Arg(U32, 0)
    node = leaf
    for _ in range(12):
        node = Bin(ADD, U32, node, node)
    tree = Function("dag", "x", node)
    fn = lower_function(tree)
    assert len(fn.nodes) == 13
    assert fn.nodes[0] == FlatNode(0, "arg", 0, U32, (), 0, None)
    for k in range(1, 13):
        assert fn.nodes[k].kind == "op" and fn.nodes[k].sem == ADD
        assert fn.nodes[k].operands == (k - 1, k - 1)
    raised = raise_function(fn)
    assert raised == tree
    # Sharing is real object identity, not a copied subtree.
    body = raised.body
    assert body.left is body.right
    assert body.left.left is body.left.right
    # Re-lowering keeps the compact DAG and the same IDs.
    assert lower_function(raised) == fn
    # The contract dict shares the nested list object; check_function expands
    # sharing into a tree (documented), whose evaluation still agrees.
    ir = raise_ir(fn)
    assert ir["body"][2] is ir["body"][3]
    expanded = lower_function(ir)
    # check_function expands the shared list object into a full tree:
    # 4096 argument leaves + 4095 Add nodes.
    assert len(expanded.nodes) == 8191
    for x in (0, 1, 2, 7, 2**31, MASK, 0xDEADBEEF):
        want = (x * 4096) & MASK
        assert eval_flat(fn, x) == want
        assert eval_flat(expanded, x) == want
        assert eval_ir(ir, x) == want
    # Shared leaf: x + x uses one arg node with operands (0, 0).
    shared_leaf = lower_function(Function("s", "x", Bin(MUL, U32, leaf, leaf)))
    assert shared_leaf.nodes == (
        FlatNode(0, "arg", 0, U32, (), 0, None),
        FlatNode(1, "op", MUL, U32, (0, 0), 0, None),
    )
    assert eval_flat(shared_leaf, 9) == 81
    raised_leaf = raise_function(shared_leaf)
    assert raised_leaf.body.left is raised_leaf.body.right
    assert lower_function(raised_leaf) == shared_leaf
    # A DAG module JSON round trip preserves the shared operand IDs.
    module = lower_module([tree])
    assert flat_from_dict(flat_to_dict(module)) == module


@flat_test("ir")
def test_flat_deep_chains_are_non_recursive():
    # 10,000-term left-deep chain: Python's default recursion limit is 1000.
    body = ["lit", U32, 1]
    for _ in range(10000):
        body = [ADD, U32, body, ["arg", U32, 0]]
    ir = {"name": "deep", "param": "x", "body": body}
    fn = lower_function(ir)
    # One literal, 10,000 distinct argument nodes (one per source occurrence)
    # and 10,000 Add nodes: 2*10000 + 1 flat nodes in DFS postorder.
    assert len(fn.nodes) == 20001
    assert fn.root == 20000 and fn.end == 20001
    assert fn.nodes[0] == _leaf(0, value=1)
    assert fn.nodes[1].kind == "arg" and fn.nodes[1].operands == ()
    assert fn.nodes[2].operands == (0, 1)
    assert fn.nodes[20000].operands == (19998, 19999)
    for x in (0, 1, 7, MASK):
        assert eval_flat(fn, x) == (1 + 10000 * x) & MASK
    raised = raise_function(fn)
    assert lower_function(raised) == fn
    # Comparing two 10,000-deep nested Python lists with ``==`` would itself
    # recurse in CPython, so the encoded dict is verified by re-lowering it.
    assert lower_function(raise_ir(fn)) == fn
    encoded = raise_ir(fn)
    cursor = encoded["body"]
    steps = 0
    while isinstance(cursor[2], list):
        assert cursor[0] == ADD and cursor[1] == U32
        assert cursor[3] == ["arg", U32, 0]
        cursor = cursor[2]
        steps += 1
    # 10,000 ADD frames, innermost left operand is the literal 1.
    assert steps == 10000 and cursor == ["lit", U32, 1]
    assert check_flat_function(fn) is fn
    # Right-deep chain, 5,000 terms: x + (x + (... + 1)).
    rbody = ["lit", U32, 1]
    for _ in range(5000):
        rbody = [ADD, U32, ["arg", U32, 0], rbody]
    rir = {"name": "rdeep", "param": "x", "body": rbody}
    rfn = lower_function(rir)
    assert len(rfn.nodes) == 10001
    # 5,000 arg nodes (IDs 0..4999), the innermost literal (5000), then the
    # Add nodes from the innermost (5001) out to the root (10000).
    assert [rfn.nodes[i].kind for i in (0, 1, 4999, 5000, 5001, 10000)] == ["arg", "arg", "arg", "lit", "op", "op"]
    assert rfn.nodes[5001].operands == (4999, 5000)
    assert rfn.nodes[-1].operands == (0, 9999)
    assert eval_flat(rfn, 3) == (5000 * 3 + 1) & MASK
    assert lower_function(raise_ir(rfn)) == rfn
    assert lower_function(raise_function(rfn)) == rfn
    # Balanced 2048-leaf tree built bottom-up.
    level = [["arg", U32, 0]] * 2048
    while len(level) > 1:
        level = [[MUL, U32, level[i], level[i + 1]] for i in range(0, len(level), 2)]
    bir = {"name": "bal", "param": "x", "body": level[0]}
    bfn = lower_function(bir)
    assert len(bfn.nodes) == 4095
    assert eval_flat(bfn, 3) == pow(3, 2048, 2**32)
    assert lower_function(raise_function(bfn)) == bfn
    assert flat_from_dict(flat_to_dict(lower_module([bir]))) == lower_module([bir])
    # JSON serialization of a deep flat module is iterative in the stdlib too.
    text = json.dumps(flat_to_dict(lower_module([ir])))
    assert len(flat_from_dict(json.loads(text)).nodes) == 20001


@flat_test("ir")
def test_flat_module_boundaries_stable_ids_and_positions():
    functions = [EXAMPLES[0], EXAMPLES[1], RANDOM_IRS[0]]
    module = lower_module(functions)
    assert isinstance(module, FlatModule)
    assert (module.format, module.version) == ("fool-flat-ir", 2)
    expected = 0
    boundaries = []
    for fn in module.functions:
        assert fn.start == expected
        assert fn.end == fn.start + len(fn.nodes)
        assert fn.root == fn.end - 1
        assert module.nodes[fn.start:fn.end] == fn.nodes
        assert all(node.id == fn.start + local for local, node in enumerate(fn.nodes))
        assert all(fn.start <= op < node.id for node in fn.nodes for op in node.operands)
        expected = fn.end
        boundaries.append((fn.start, fn.end, fn.root))
    assert expected == len(module.nodes)
    assert module.boundaries == tuple(boundaries)
    assert [fn.name for fn in module.functions] == [ir["name"] for ir in functions]
    # Stable IDs across independent lowerings and across raise -> lower.
    assert lower_module(functions) == module
    raised = raise_module(module)
    assert [r.name for r in raised] == [ir["name"] for ir in functions]
    assert all(isinstance(r, Function) for r in raised)
    assert raise_ir_module(module) == functions
    relowered = lower_module(raised)
    assert relowered == module
    assert check_flat_module(module) is module
    # Positions: byte spans are carried per node, survive JSON, and are
    # ignored by raise (annotations, not structure).
    leaf_a, leaf_b, leaf_c = Lit(U32, 1), Arg(U32, 0), Lit(U32, 2)
    tree = Function("p", "x", Bin(ADD, U32, leaf_a, Bin(MUL, U32, leaf_b, leaf_c)))
    positions = {id(leaf_a): (10, 11), id(leaf_b): (12, 13), id(leaf_c): (14, 15), id(tree.body): (10, 15)}
    fn = lower_function(tree, positions=positions)
    # Postorder: leaf_a, leaf_b, leaf_c, Mul (no entry -> None), Add.
    assert [n.pos for n in fn.nodes] == [(10, 11), (12, 13), (14, 15), None, (10, 15)]
    assert fn.nodes[3].operands == (1, 2) and fn.nodes[4].operands == (0, 3)
    data = flat_to_dict(lower_module([tree], positions=[positions]))
    assert data["nodes"][0]["pos"] == [10, 11] and data["nodes"][3]["pos"] is None
    assert data["nodes"][4]["pos"] == [10, 15]
    restored = flat_from_dict(data)
    assert [n.pos for n in restored.nodes] == [(10, 11), (12, 13), (14, 15), None, (10, 15)]
    # raise drops positions; re-lowering gives the same table with pos=None.
    bare = lower_function(raise_function(fn))
    assert bare == lower_function(tree)
    assert all(n.pos is None for n in bare.nodes)
    # Invalid positions are rejected.
    lone = Lit(U32, 1)
    lone_tree = Function("p", "x", lone)
    for bad in ((5, 4), (-1, 2), (1,), "12", (1, "2"), (1.0, 2), (True, 2)):
        try:
            lower_function(lone_tree, positions={id(lone): bad})
        except IrError:
            pass
        else:  # pragma: no cover
            raise AssertionError(f"bad position accepted: {bad!r}")


# ---------------------------------------------------------------------------
# Malformed / non-canonical flat IR is rejected
# ---------------------------------------------------------------------------


def _leaf(i: int, kind: str = "lit", value: int = 0) -> FlatNode:
    return FlatNode(i, kind, 0, U32, (), value, None)


def _op(i: int, sem: int, left: int, right: int) -> FlatNode:
    return FlatNode(i, "op", sem, U32, (left, right), 0, None)


def _fn(nodes, root=None, start=0, name="bad", param="x") -> FlatFunction:
    end = start + len(nodes)
    return FlatFunction(name, param, tuple(nodes), end - 1 if root is None else root, start, end)


def _expect_ir_error(callable_, label: str):
    try:
        callable_()
    except IrError:
        return
    raise AssertionError(f"malformed flat IR accepted: {label}")


@flat_test("ir")
def test_flat_malformed_tables_are_rejected():
    good = lower_function({"name": "f", "param": "x", "body": [ADD, U32, ["lit", U32, 1], ["arg", U32, 0]]})
    assert good.nodes == (_leaf(0, value=1), _leaf(1, "arg", 0), _op(2, ADD, 0, 1))
    cases = {
        "wrong node type": [_leaf(0, value=1), FlatNode(1, "arg", 0, 2, (), 0, None)],
        "unknown sem": [_leaf(0, value=1), _leaf(1, "arg", 0), FlatNode(2, "op", 3, U32, (0, 1), 0, None)],
        "unknown kind": [FlatNode(0, "var", 0, U32, (), 0, None)],
        "literal out of range": [_leaf(0, value=2**32)],
        "negative literal": [_leaf(0, value=-1)],
        "bool literal value": [_leaf(0, value=True)],
        "arg index 1": [_leaf(0, "arg", 1)],
        "arg index -1": [_leaf(0, "arg", -1)],
        "literal with operand": [FlatNode(0, "lit", 0, U32, (0,), 1, None)],
        "literal nonzero sem": [FlatNode(0, "lit", ADD, U32, (), 1, None)],
        "arg nonzero sem": [FlatNode(0, "arg", ADD, U32, (), 0, None)],
        "operator one operand": [_leaf(0, value=1), FlatNode(1, "op", ADD, U32, (0,), 0, None)],
        "operator three operands": [_leaf(0, value=1), FlatNode(1, "op", ADD, U32, (0, 0, 0), 0, None)],
        "operator nonzero value": [_leaf(0, value=1), FlatNode(1, "op", ADD, U32, (0, 0), 7, None)],
        "operator type bool": [_leaf(0, value=1), FlatNode(1, "op", ADD, 2, (0, 0), 0, None)],
        "forward operand": [_leaf(0, value=1), _op(1, ADD, 0, 2), _leaf(2, value=2)],
        "self operand": [_leaf(0, value=1), _op(1, ADD, 0, 1)],
        "operand outside function": [_leaf(1, value=1), _op(2, ADD, 0, 1)],
        "orphan node": [_leaf(0, value=1), _leaf(1, "arg", 0), _op(2, ADD, 0, 1), _leaf(3, value=9), _op(4, ADD, 2, 3)][:4],
        "gap in IDs": [FlatNode(0, "lit", 0, U32, (), 1, None), FlatNode(2, "lit", 0, U32, (), 2, None), _op(3, ADD, 0, 2)],
        "wrong boundary length": [FlatNode(0, "lit", 0, U32, (), 1, None), FlatNode(1, "lit", 0, U32, (), 2, None)],
        "empty function": [],
    }
    for label, nodes in cases.items():
        fn = _fn(nodes)
        _expect_ir_error(lambda fn=fn: check_flat_function(fn), label)
        _expect_ir_error(lambda fn=fn: raise_function(fn), label)
        _expect_ir_error(lambda fn=fn: eval_flat(fn, 1), label)
        _expect_ir_error(lambda fn=fn: raise_ir(fn), label)
    # Root not last: structurally a valid postorder prefix, but the root is
    # not the function's final node.
    root_not_last = _fn([_leaf(0, value=1), _leaf(1, "arg", 0), _op(2, ADD, 0, 1)], root=1)
    _expect_ir_error(lambda: check_flat_function(root_not_last), "root not last")
    _expect_ir_error(lambda: raise_function(root_not_last), "root not last raise")
    # Position errors are rejected as well.
    bad_pos = FlatNode(0, "lit", 0, U32, (), 1, (5, 4))
    _expect_ir_error(lambda: check_flat_function(_fn([bad_pos])), "reversed pos")
    # Not a FlatFunction / FlatModule at all.
    for junk in (None, {}, "flat", [], 3):
        _expect_ir_error(lambda junk=junk: check_flat_function(junk), f"type {type(junk).__name__}")
        _expect_ir_error(lambda junk=junk: check_flat_module(junk), f"module type {type(junk).__name__}")
    # Non-canonical DAG: a,b,ab=op(a,b),c,d=op(c,ab) has every operand earlier
    # and every non-root node referenced, but its DFS postorder would be
    # c,a,b,ab,d, so raising must reject instead of silently re-canonicalising.
    nodes = [_leaf(0, "arg", 0), _leaf(1, value=5), _op(2, ADD, 0, 1), _leaf(3, value=7), _op(4, MUL, 3, 2)]
    noncanonical = _fn(nodes)
    _expect_ir_error(lambda: check_flat_function(noncanonical), "non-canonical DAG order")
    _expect_ir_error(lambda: raise_function(noncanonical), "non-canonical DAG order raise")
    # Its canonical DFS postorder is accepted and evaluates the same tree:
    # root = MUL(lit7, ADD(arg x, lit5)) -> lit7, arg x, lit5, ADD, MUL.
    canonical = _fn([
        _leaf(0, value=7),
        _leaf(1, "arg", 0),
        _leaf(2, value=5),
        _op(3, ADD, 1, 2),
        _op(4, MUL, 0, 3),
    ])
    assert check_flat_function(canonical) is canonical
    for x in (0, 2, MASK):
        assert eval_flat(canonical, x) == eval_flat(noncanonical, x) == ((x + 5) * 7) & MASK
    assert eval_ir(raise_ir(canonical), x) == ((x + 5) * 7) & MASK
    # Module-level structural errors.
    module = lower_module([RANDOM_IRS[0], RANDOM_IRS[1]])
    _expect_ir_error(lambda: check_flat_module(FlatModule(2, flat.FLAT_IR_FORMAT, module.nodes[:-1], module.functions)), "node count mismatch")
    gap = FlatFunction(module.functions[1].name, module.functions[1].param, module.functions[1].nodes, module.functions[1].root + 1, module.functions[1].start + 1, module.functions[1].end + 1)
    _expect_ir_error(lambda: check_flat_module(FlatModule(2, flat.FLAT_IR_FORMAT, module.nodes, (module.functions[0], gap))), "non-contiguous boundary")
    _expect_ir_error(lambda: raise_module(FlatModule(1, flat.FLAT_IR_FORMAT, module.nodes, module.functions)), "module version")
    _expect_ir_error(lambda: eval_flat(module, 1), "eval multi-function module")


# ---------------------------------------------------------------------------
# Old compatible path is unchanged
# ---------------------------------------------------------------------------


@flat_test("ir")
def test_flat_old_generators_are_byte_identical_for_raised_ir():
    for index, ir in enumerate(EXAMPLES + RANDOM_IRS):
        raised = raise_ir(lower_function(ir))
        assert raised == ir, index
        # The old tree path consumes the raised contract dict directly.
        assert emit_wasm(raised) == emit_wasm(ir), index
        assert emit_wgsl(raised) == emit_wgsl(ir), index
        assert emit_lean(raised) == emit_lean(ir), index
        for x in (0, 3, MASK):
            assert eval_ir(raised, x) == eval_flat(lower_function(ir), x), (index, x)
    # A DAG encoded through raise_ir is still accepted by the old path and
    # expands sharing exactly like a hand-written shared nested list.
    leaf = Arg(U32, 0)
    node = leaf
    for _ in range(5):
        node = Bin(ADD, U32, node, node)
    dag = Function("dag", "x", node)
    encoded = raise_ir(lower_function(dag))
    shared_list = ["arg", U32, 0]
    for _ in range(5):
        shared_list = [ADD, U32, shared_list, shared_list]
    hand = {"name": "dag", "param": "x", "body": shared_list}
    assert emit_wasm(encoded) == emit_wasm(hand)
    assert emit_wgsl(encoded) == emit_wgsl(hand)
    assert emit_lean(encoded) == emit_lean(hand)


@flat_test("wasm")
def test_flat_raised_ir_executes_identically_on_node_wasm():
    for ir in EXAMPLES:
        xs = [x for x, _ in CHECKS[ir["name"]]]
        want = [w for _, w in CHECKS[ir["name"]]]
        raised = raise_ir(lower_function(ir))
        assert run_wasm(raised, xs) == want, ir["name"]
        assert run_wasm(raised, xs) == [eval_flat(lower_function(ir), x) for x in xs]
    for index, ir in enumerate(RANDOM_IRS[:10]):
        xs = [0, 1, 3, 2**31, MASK, 0xDEADBEEF]
        raised = raise_ir(lower_function(ir))
        got = run_wasm(raised, xs)
        assert got == [independent_ref(ir, x) for x in xs], index
        assert got == [eval_flat(lower_function(ir), x) for x in xs], index


if __name__ == "__main__":  # pragma: no cover - manual convenience
    for _name, _case_fn in sorted(globals().items()):
        if _name.startswith("test_flat_") and callable(_case_fn):
            _case_fn()
            print("PASS", _name)
