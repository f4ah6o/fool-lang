"""Flat IR v2: a versioned, flat, postorder representation of contract IR.

This module is the E-side bridge between the recursive-looking contract tree
(CONTRACT.md 1.0) and a flat node table that a stack machine, a GPU kernel or a
proof assistant can consume without walking a tree.

Format
------
``format = "fool-flat-ir"``, ``version = 2`` (``FLAT_IR_FORMAT`` /
``FLAT_IR_VERSION``).  A module is a tuple of functions plus one flat node
table.  Nodes of a function are a contiguous slice ``[start, end)`` of that
table and node IDs are their indices in the module table, so they are stable
across calls, processes and JSON round-trips.

One node::

    FlatNode(
        id       = int          # stable ID == index in FlatModule.nodes
        kind     = "lit" | "arg" | "op"
        sem      = int          # semantic ID: 0 for lit/arg, ADD=1, MUL=2
        type     = int          # type ID: U32=1 (the only contract-1.0 type)
        operands = tuple[int]   # () for lit/arg, (left_id, right_id) for op
        value    = int          # lit: u32 value; arg: parameter index (0); op: 0
        pos      = (start, end) | None   # source byte span, None if synthetic
    )

Nodes are in deterministic postorder: every operand ID is strictly smaller
than its parent ID, and the root of a function is its last node
(``root == end - 1``).  The order is the left-to-right depth-first postorder
of the old tree, with a shared node (same Python object) emitted once.
``lower`` is therefore canonical; ``raise`` reconstructs the typed tree with
the same sharing.  Round trips::

    lower_function(raise_function(flat))  == flat      (ignoring pos)
    raise_function(lower_function(tree))  == tree      (typed tree, sharing kept)
    raise_ir(lower_function(ir_dict))     == ir_dict   (tree-shaped dict IR)

The contract nested-list dict is a serialization: ``raise_ir`` may reuse a
shared list object for a shared node, and ``check_function`` expands sharing
when it validates a dict, so a DAG only survives as a DAG through the typed
tree API (``lower_function(Function)`` / ``raise_function``).

Non-canonical flat tables (for example a topological order that is not the
DFS postorder of the tree it encodes) are rejected by ``raise_function`` and
``flat_from_dict`` instead of being silently re-canonicalised.

Semantics: the evaluation function ``eval_flat`` is a forward scan of the
value table: each node reads already computed values of its operands.  It is
non-recursive and handles shared nodes (DAGs); a shared node is computed once
and both parents read the same value.  The old targets expand sharing into a
tree when they emit Wasm/WGSL/Lean; that old compatible path is unchanged.

Public API (all iterative, no Python recursion on expression depth)
-------------------------------------------------------------------
``lower_function(ir, *, positions=None) -> FlatFunction``
    Contract IR (dict, one-element list, or typed ``targets.ir.Function``) to
    one flat function with IDs starting at 0.
``raise_function(flat) -> Function``
    Flat function to the old-style typed tree (sharing preserved).
``raise_ir(flat) -> dict``
    Flat function to the contract nested-list dict ``{"name","param","body"}``.
``lower_module(functions, *, positions=None) -> FlatModule``
    Several contract functions to one module with global stable IDs.
``raise_module(module) -> list[Function]`` / ``raise_ir_module(module) -> list[dict]``
    Module to declaration-ordered typed trees / contract dicts.
``eval_flat(flat, x) -> int``
    u32 result of one function on one u32 input (FlatFunction or a
    single-function FlatModule).
``check_flat_function(flat)`` / ``check_flat_module(module)``
    Validate structure and canonical postorder; raise ``IrError`` on failure.
``flat_to_dict(module) -> dict`` / ``flat_from_dict(data) -> FlatModule``
    Versioned JSON-shaped interchange; ``flat_from_dict`` rejects any other
    ``format`` or ``version``.
``FlatNode``, ``FlatFunction``, ``FlatModule``
    The frozen dataclasses above.  ``FlatModule.boundaries`` is the tuple of
    ``(start, end, root)`` function boundaries.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from .ir import (
    ADD,
    MUL,
    U32,
    U32_MAX,
    Arg,
    Bin,
    Expr,
    Function,
    IrError,
    Lit,
    check_function,
    check_inputs,
)

FLAT_IR_FORMAT = "fool-flat-ir"
FLAT_IR_VERSION = 2

KIND_LIT = "lit"
KIND_ARG = "arg"
KIND_OP = "op"
KINDS = (KIND_LIT, KIND_ARG, KIND_OP)

# Semantic IDs of leaves.  Operators reuse the contract-1.0 IDs ADD=1, MUL=2.
SEM_LITERAL = 0
SEM_ARGUMENT = 0
OPERATOR_SEMS = (ADD, MUL)

Pos = tuple[int, int] | None


@dataclass(frozen=True)
class FlatNode:
    """One node of the flat table; see the module docstring for the fields."""

    id: int
    kind: str
    sem: int
    type: int
    operands: tuple[int, ...]
    value: int
    pos: Pos = None


@dataclass(frozen=True)
class FlatFunction:
    """One function: a contiguous slice ``[start, end)`` of module nodes."""

    name: str
    param: str
    nodes: tuple[FlatNode, ...]
    root: int
    start: int
    end: int


@dataclass(frozen=True)
class FlatModule:
    """A versioned module: declaration-ordered functions and one node table."""

    version: int
    format: str
    nodes: tuple[FlatNode, ...]
    functions: tuple[FlatFunction, ...]

    @property
    def boundaries(self) -> tuple[tuple[int, int, int], ...]:
        """Function boundaries as ``(start, end, root)`` triples."""
        return tuple((fn.start, fn.end, fn.root) for fn in self.functions)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _pos(value: Any) -> Pos:
    if value is None:
        return None
    if isinstance(value, (tuple, list)) and len(value) == 2 and all(_is_int(v) for v in value):
        start, end = int(value[0]), int(value[1])
        if start >= 0 and end >= start:
            return (start, end)
    raise IrError(f"position must be None or an ordered pair of non-negative integers, got {value!r}")


def _lookup_pos(positions: Mapping[int, Any] | None, node: Any) -> Pos:
    if positions is None:
        return None
    if not isinstance(positions, Mapping):
        raise IrError("positions must be a mapping from id(expression node) to (start, end)")
    return _pos(positions.get(id(node)))


# ---------------------------------------------------------------------------
# lower: tree -> flat (iterative postorder)
# ---------------------------------------------------------------------------


def _lower_typed(fn: Function, positions: Mapping[int, Any] | None = None) -> FlatFunction:
    nodes: list[FlatNode] = []
    memo: dict[int, int] = {}
    # (node, expanded): expanded=True means both operands have been emitted.
    stack: list[tuple[Expr, bool]] = [(fn.body, False)]
    while stack:
        node, expanded = stack.pop()
        key = id(node)
        if key in memo:
            continue
        if isinstance(node, Lit):
            nid = len(nodes)
            nodes.append(FlatNode(nid, KIND_LIT, SEM_LITERAL, node.type, (), node.value, _lookup_pos(positions, node)))
            memo[key] = nid
            continue
        if isinstance(node, Arg):
            nid = len(nodes)
            nodes.append(FlatNode(nid, KIND_ARG, SEM_ARGUMENT, node.type, (), node.index, _lookup_pos(positions, node)))
            memo[key] = nid
            continue
        if not isinstance(node, Bin):
            raise IrError(f"unsupported expression node {node!r}")
        if not expanded:
            stack.append((node, True))
            stack.append((node.right, False))
            stack.append((node.left, False))
            continue
        left_id = memo[id(node.left)]
        right_id = memo[id(node.right)]
        nid = len(nodes)
        nodes.append(
            FlatNode(nid, KIND_OP, node.sem, node.type, (left_id, right_id), 0, _lookup_pos(positions, node))
        )
        memo[key] = nid
    root = memo[id(fn.body)]
    table = tuple(nodes)
    return FlatFunction(fn.name, fn.param, table, root, 0, len(table))


def lower_function(ir: Any, *, positions: Mapping[int, Any] | None = None) -> FlatFunction:
    """Lower one contract-1.0 function to a canonical flat function (IDs 0..n-1).

    ``ir`` is a contract dict ``{"name","param","body"}``, a one-element list
    holding it, or an already validated typed ``targets.ir.Function``.
    ``positions`` optionally maps ``id(expression_node)`` to a ``(start, end)``
    source byte span; nodes without an entry get ``pos=None``.
    """
    if isinstance(ir, Function):
        fn = ir
        if not isinstance(fn.name, str) or not fn.name:
            raise IrError(f"function name must be a non-empty string, got {fn.name!r}")
        if not isinstance(fn.param, str) or not fn.param:
            raise IrError(f"parameter name must be a non-empty string, got {fn.param!r}")
        if not isinstance(fn.body, (Lit, Arg, Bin)):
            raise IrError(f"function body must be a typed expression, got {fn.body!r}")
    else:
        fn = check_function(ir)
    return _lower_typed(fn, positions)


def _shift_function(flat: FlatFunction, offset: int) -> FlatFunction:
    """Return ``flat`` with every ID shifted by ``offset`` (start must be 0)."""
    if flat.start != 0:
        raise IrError("internal: _shift_function expects a function starting at 0")
    if offset == 0:
        return flat
    shifted = tuple(
        FlatNode(
            node.id + offset,
            node.kind,
            node.sem,
            node.type,
            tuple(op + offset for op in node.operands),
            node.value,
            node.pos,
        )
        for node in flat.nodes
    )
    return FlatFunction(flat.name, flat.param, shifted, flat.root + offset, offset, offset + len(shifted))


def lower_module(
    functions: Iterable[Any], *, positions: Sequence[Mapping[int, Any] | None] | None = None
) -> FlatModule:
    """Lower several contract functions to one module with global stable IDs.

    Function order is declaration order.  Node IDs of function ``k`` start at
    the total node count of functions ``0..k-1`` and form the contiguous
    boundary ``[start, end)``.  ``positions``, when given, holds one mapping
    per function (or ``None`` for a function without positions).
    """
    if isinstance(functions, (dict, str, bytes)):
        raise IrError("lower_module expects an iterable of functions, not a single function")
    items = list(functions)
    if positions is not None:
        if isinstance(positions, Mapping) or len(positions) != len(items):
            raise IrError("positions must be a sequence with one entry per function")
        pos_list: Sequence[Mapping[int, Any] | None] = list(positions)
    else:
        pos_list = [None] * len(items)
    table: list[FlatNode] = []
    out: list[FlatFunction] = []
    for item, pos in zip(items, pos_list):
        local = lower_function(item, positions=pos)
        shifted = _shift_function(local, len(table))
        table.extend(shifted.nodes)
        out.append(shifted)
    return FlatModule(FLAT_IR_VERSION, FLAT_IR_FORMAT, tuple(table), tuple(out))


# ---------------------------------------------------------------------------
# Validation and raise: flat -> tree
# ---------------------------------------------------------------------------


def _check_structure(flat: Any) -> None:
    """Validate one FlatFunction's structure, IDs, types and reachability."""
    if not isinstance(flat, FlatFunction):
        raise IrError(f"expected FlatFunction, got {type(flat).__name__}")
    if not isinstance(flat.name, str) or not flat.name:
        raise IrError(f"function name must be a non-empty string, got {flat.name!r}")
    if not isinstance(flat.param, str) or not flat.param:
        raise IrError(f"parameter name must be a non-empty string, got {flat.param!r}")
    if not isinstance(flat.nodes, tuple):
        raise IrError("FlatFunction.nodes must be a tuple")
    for field in ("root", "start", "end"):
        if not _is_int(getattr(flat, field)):
            raise IrError(f"FlatFunction.{field} must be an integer")
    if flat.start < 0:
        raise IrError(f"function start must be non-negative, got {flat.start}")
    n = len(flat.nodes)
    if flat.end - flat.start != n:
        raise IrError(f"function boundary [{flat.start}, {flat.end}) does not match {n} nodes")
    if n == 0:
        raise IrError("a flat function must contain at least one node")
    if flat.root != flat.end - 1:
        raise IrError(f"root must be the last node of the postorder slice ({flat.end - 1}), got {flat.root}")
    referenced: set[int] = set()
    for local, node in enumerate(flat.nodes):
        if not isinstance(node, FlatNode):
            raise IrError(f"node {local} is not a FlatNode")
        expected_id = flat.start + local
        if not _is_int(node.id) or node.id != expected_id:
            raise IrError(f"node at local index {local} has ID {node.id!r}, expected stable ID {expected_id}")
        if node.kind not in KINDS:
            raise IrError(f"node {node.id}: unknown kind {node.kind!r}")
        if not _is_int(node.sem) or not _is_int(node.type) or not _is_int(node.value):
            raise IrError(f"node {node.id}: sem, type and value must be integers")
        if node.type != U32:
            raise IrError(f"node {node.id}: type must be u32 (1), got {node.type!r}")
        if not isinstance(node.operands, tuple) or not all(_is_int(op) for op in node.operands):
            raise IrError(f"node {node.id}: operands must be a tuple of integer node IDs")
        _pos(node.pos)
        if node.kind == KIND_LIT:
            if node.sem != SEM_LITERAL or node.operands != ():
                raise IrError(f"node {node.id}: a literal has sem 0 and no operands")
            if not 0 <= node.value <= U32_MAX:
                raise IrError(f"node {node.id}: u32 literal out of range: {node.value}")
        elif node.kind == KIND_ARG:
            if node.sem != SEM_ARGUMENT or node.operands != ():
                raise IrError(f"node {node.id}: an argument has sem 0 and no operands")
            if node.value != 0:
                raise IrError(f"node {node.id}: a contract-1.0 function has exactly one u32 argument (index 0), got {node.value!r}")
        else:
            if node.sem not in OPERATOR_SEMS:
                raise IrError(f"node {node.id}: unsupported semantic ID {node.sem!r} (contract 1.0 defines Add=1, Mul=2)")
            if len(node.operands) != 2:
                raise IrError(f"node {node.id}: an operator has exactly two operands, got {len(node.operands)}")
            if node.value != 0:
                raise IrError(f"node {node.id}: an operator node has value 0, got {node.value!r}")
            for op in node.operands:
                if op < flat.start or op >= node.id:
                    raise IrError(
                        f"node {node.id}: operand {op} must be an earlier node of this function "
                        f"[{flat.start}, {node.id})"
                    )
                referenced.add(op)
    expected_refs = set(range(flat.start, flat.end - 1))
    if referenced != expected_refs:
        missing = sorted(expected_refs - referenced)
        extra = sorted(referenced - expected_refs)
        raise IrError(f"flat function is not a single rooted postorder: unreferenced nodes {missing}, bad references {extra}")


def _canonical_form(flat: FlatFunction) -> tuple[tuple[Any, ...], ...]:
    """Position-free structural form of a flat function (local IDs 0..n-1)."""
    start = flat.start
    return tuple(
        (
            node.id - start,
            node.kind,
            node.sem,
            node.type,
            tuple(op - start for op in node.operands),
            node.value,
        )
        for node in flat.nodes
    )


def _build_typed(flat: FlatFunction) -> Function:
    """Build the typed tree from a structurally valid flat function (forward scan)."""
    start = flat.start
    built: dict[int, Expr] = {}
    for node in flat.nodes:
        if node.kind == KIND_LIT:
            built[node.id] = Lit(node.type, node.value)
        elif node.kind == KIND_ARG:
            built[node.id] = Arg(node.type, node.value)
        else:
            left, right = node.operands
            built[node.id] = Bin(node.sem, node.type, built[left], built[right])
    return Function(flat.name, flat.param, built[flat.root])


def _raise_typed(flat: Any) -> Function:
    """Validate and raise a flat function to the typed old-style tree."""
    _check_structure(flat)
    tree = _build_typed(flat)
    rebuilt = _lower_typed(tree)
    if _canonical_form(rebuilt) != _canonical_form(flat):
        raise IrError("flat function is not in canonical left-to-right postorder")
    return tree


def raise_function(flat: Any) -> Function:
    """Raise a flat function to the old-style typed tree (``targets.ir.Function``).

    A shared flat node becomes one shared typed node referenced by every
    parent that uses it, so ``lower_function(raise_function(flat))``
    reproduces the same canonical table (positions are annotations and are
    not reconstructed).  ``raise_ir`` encodes the same tree as the contract's
    nested-list dict.
    """
    return _raise_typed(flat)


def raise_ir(flat: Any) -> dict:
    """Raise a flat function to the contract nested-list dict form.

    Shared nodes are encoded as one shared nested list object; the contract
    validator ``targets.ir.check_function`` expands sharing into a tree when
    it validates, so a DAG does not survive a dict round trip as a DAG.
    """
    tree = _raise_typed(flat)
    return {"name": tree.name, "param": tree.param, "body": _encode_expr(tree.body)}


def _encode_expr(e: Expr) -> list:
    """Iterative re-encoder of a typed tree to the contract nested-list form."""
    results: dict[int, list] = {}
    stack: list[tuple[Expr, bool]] = [(e, False)]
    while stack:
        node, expanded = stack.pop()
        key = id(node)
        if key in results:
            continue
        if isinstance(node, Lit):
            results[key] = ["lit", node.type, node.value]
            continue
        if isinstance(node, Arg):
            results[key] = ["arg", node.type, node.index]
            continue
        assert isinstance(node, Bin)
        if not expanded:
            stack.append((node, True))
            stack.append((node.right, False))
            stack.append((node.left, False))
            continue
        results[key] = [node.sem, node.type, results[id(node.left)], results[id(node.right)]]
    return results[id(e)]


def check_flat_function(flat: Any) -> FlatFunction:
    """Validate one flat function (structure + canonical postorder)."""
    _check_structure(flat)
    tree = _build_typed(flat)
    rebuilt = _lower_typed(tree)
    if _canonical_form(rebuilt) != _canonical_form(flat):
        raise IrError("flat function is not in canonical left-to-right postorder")
    return flat


def _check_module_header(module: Any) -> None:
    if not isinstance(module, FlatModule):
        raise IrError(f"expected FlatModule, got {type(module).__name__}")
    if module.format != FLAT_IR_FORMAT:
        raise IrError(f"unsupported flat IR format {module.format!r}; expected {FLAT_IR_FORMAT!r}")
    if not _is_int(module.version) or module.version != FLAT_IR_VERSION:
        raise IrError(f"unsupported flat IR version {module.version!r}; this module implements version {FLAT_IR_VERSION}")


def check_flat_module(module: Any) -> FlatModule:
    """Validate module header, function boundaries and every function."""
    _check_module_header(module)
    if not isinstance(module.nodes, tuple) or not isinstance(module.functions, tuple):
        raise IrError("FlatModule.nodes and FlatModule.functions must be tuples")
    expected = 0
    for index, fn in enumerate(module.functions):
        if not isinstance(fn, FlatFunction):
            raise IrError(f"function {index} is not a FlatFunction")
        if fn.start != expected:
            raise IrError(
                f"function {index} ({fn.name!r}) starts at {fn.start}, expected contiguous boundary {expected}"
            )
        check_flat_function(fn)
        expected = fn.end
    if expected != len(module.nodes):
        raise IrError(f"module has {len(module.nodes)} nodes but function boundaries end at {expected}")
    for fn in module.functions:
        if module.nodes[fn.start:fn.end] != fn.nodes:
            raise IrError(f"function {fn.name!r} nodes differ from the module table slice [{fn.start}, {fn.end})")
    return module


def raise_module(module: Any) -> list[Function]:
    """Raise a flat module to declaration-ordered typed trees."""
    check_flat_module(module)
    return [_raise_typed(fn) for fn in module.functions]


def raise_ir_module(module: Any) -> list[dict]:
    """Raise a flat module to declaration-ordered contract nested-list dicts."""
    check_flat_module(module)
    return [raise_ir(fn) for fn in module.functions]


# ---------------------------------------------------------------------------
# Versioned interchange
# ---------------------------------------------------------------------------


def _node_to_dict(node: FlatNode) -> dict:
    return {
        "id": node.id,
        "kind": node.kind,
        "sem": node.sem,
        "type": node.type,
        "operands": list(node.operands),
        "value": node.value,
        "pos": None if node.pos is None else [node.pos[0], node.pos[1]],
    }


def flat_to_dict(module: FlatModule) -> dict:
    """Serialize a validated module to a JSON-compatible versioned dict."""
    check_flat_module(module)
    return {
        "format": module.format,
        "version": module.version,
        "nodes": [_node_to_dict(node) for node in module.nodes],
        "functions": [
            {"name": fn.name, "param": fn.param, "root": fn.root, "start": fn.start, "end": fn.end}
            for fn in module.functions
        ],
    }


def _int_field(obj: Mapping[str, Any], key: str, where: str) -> int:
    if key not in obj:
        raise IrError(f"{where}: missing field {key!r}")
    value = obj[key]
    if not _is_int(value):
        raise IrError(f"{where}: field {key!r} must be an integer, got {value!r}")
    return int(value)


def flat_from_dict(data: Any) -> FlatModule:
    """Deserialize a versioned flat-IR dict, rejecting unknown versions/formats.

    The reconstructed module is validated for structure, boundaries and
    canonical postorder; non-canonical tables raise ``IrError``.
    """
    if not isinstance(data, Mapping):
        raise IrError(f"flat IR must be a mapping, got {type(data).__name__}")
    fmt = data.get("format")
    if fmt != FLAT_IR_FORMAT:
        raise IrError(f"unsupported flat IR format {fmt!r}; expected {FLAT_IR_FORMAT!r}")
    version = data.get("version")
    if not _is_int(version) or version != FLAT_IR_VERSION:
        raise IrError(f"unsupported flat IR version {version!r}; this module implements version {FLAT_IR_VERSION}")
    raw_nodes = data.get("nodes")
    raw_functions = data.get("functions")
    if not isinstance(raw_nodes, (list, tuple)) or not isinstance(raw_functions, (list, tuple)):
        raise IrError("flat IR 'nodes' and 'functions' must be arrays")
    nodes: list[FlatNode] = []
    for index, raw in enumerate(raw_nodes):
        where = f"nodes[{index}]"
        if not isinstance(raw, Mapping):
            raise IrError(f"{where}: node must be a mapping")
        for key in ("id", "kind", "sem", "type", "operands", "value"):
            if key not in raw:
                raise IrError(f"{where}: missing field {key!r}")
        kind = raw["kind"]
        if kind not in KINDS:
            raise IrError(f"{where}: unknown kind {kind!r}")
        operands = raw["operands"]
        if not isinstance(operands, (list, tuple)) or not all(_is_int(op) for op in operands):
            raise IrError(f"{where}: operands must be an array of integers")
        pos_raw = raw.get("pos")
        if pos_raw is None:
            pos: Pos = None
        elif isinstance(pos_raw, (list, tuple)) and len(pos_raw) == 2 and all(_is_int(v) for v in pos_raw):
            pos = _pos((pos_raw[0], pos_raw[1]))
        else:
            raise IrError(f"{where}: pos must be null or [start, end]")
        nodes.append(
            FlatNode(
                _int_field(raw, "id", where),
                kind,
                _int_field(raw, "sem", where),
                _int_field(raw, "type", where),
                tuple(int(op) for op in operands),
                _int_field(raw, "value", where),
                pos,
            )
        )
    table = tuple(nodes)
    functions: list[FlatFunction] = []
    for index, raw in enumerate(raw_functions):
        where = f"functions[{index}]"
        if not isinstance(raw, Mapping):
            raise IrError(f"{where}: function must be a mapping")
        for key in ("name", "param", "root", "start", "end"):
            if key not in raw:
                raise IrError(f"{where}: missing field {key!r}")
        name, param = raw["name"], raw["param"]
        if not isinstance(name, str) or not isinstance(param, str):
            raise IrError(f"{where}: name and param must be strings")
        start = _int_field(raw, "start", where)
        end = _int_field(raw, "end", where)
        root = _int_field(raw, "root", where)
        if start < 0 or end < start or end > len(table):
            raise IrError(f"{where}: invalid boundary [{start}, {end}) for {len(table)} nodes")
        functions.append(FlatFunction(name, param, table[start:end], root, start, end))
    module = FlatModule(FLAT_IR_VERSION, FLAT_IR_FORMAT, table, tuple(functions))
    return check_flat_module(module)


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------


def eval_flat(flat: Any, x: int) -> int:
    """Evaluate a flat function on one u32 input, wrapping modulo 2^32.

    ``flat`` is a ``FlatFunction`` or a ``FlatModule`` with exactly one
    function.  Values are computed into a forward value table: each node reads
    the already computed values of its operands (``values[node.id - start]``),
    so shared nodes are evaluated once and Python recursion is never used.
    """
    if isinstance(flat, FlatModule):
        if len(flat.functions) != 1:
            raise IrError(f"eval_flat expects a single function, module has {len(flat.functions)}")
        flat = flat.functions[0]
    _check_structure(flat)
    xv = check_inputs([x])[0]
    start = flat.start
    values = [0] * len(flat.nodes)
    for node in flat.nodes:
        slot = node.id - start
        if node.kind == KIND_LIT:
            values[slot] = node.value
        elif node.kind == KIND_ARG:
            values[slot] = xv
        else:
            left, right = node.operands
            a = values[left - start]
            b = values[right - start]
            if node.sem == ADD:
                values[slot] = (a + b) & U32_MAX
            else:
                values[slot] = (a * b) & U32_MAX
    return values[flat.root - start]
