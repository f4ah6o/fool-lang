"""E04 比較用の親探索モデル。

E03 の ``parents(s, width)`` と同じ前処理（深さの累積和、キー生成、ブロック最小値の
区間木）と、同じブロック外探索を使い、ブロック内の候補探索だけを差し替える。

方式
----
``run_stack(s, width, capacity=None)``
    E03 と同じ単調スタック。``capacity=None`` は Python の可変長リスト（E03 の参照）。
    ``capacity=w`` は長さ w の ``ctypes.c_uint32 * w`` 配列（伸縮不可）と ``top`` だけで
    表したモデル。書き込み前に ``top < capacity`` を検査し、超えたら ``OverflowError``。
    ctypes 配列は Python リストのように append/pop できず、容量を超える添字代入も
    ``IndexError`` になる。実機 GPU の局所配列そのものではないが、少なくとも
    可変長リストを固定長配列と呼ばないための非伸縮な記憶域モデルである。v0 実装ではない。
``run_rescan(s, width)``
    局所スタックを持たず、各位置からブロック内を近い側から再走査する。ブロック内に
    候補がなければ、スタック方式と同じく区間木で最寄りのブロックを探し、そのブロック
    の近い端から再走査する。

共通の計数規約（キー比較）
--------------------------
* ``stack``            : 単調スタックの while 条件で行うキー比較
* ``inblock_rescan``   : 再走査方式で自分のブロック内を読むときのキー比較
* ``block_tree_build`` : ブロック最小値の算出 (b-1)*m 回と区間木の内部節点 m-1 回
* ``block_tree_search``: 区間木を上り下りするときのキー比較
* ``hit_rescan``       : 見つけたブロックを近い端から再走査するときのキー比較
* ``merge``            : 左右の候補が両方あるときの優先順位比較（実際の ``>`` の回数）
* ``key_comparisons_total`` = 上記すべての和
* ``e03_q_analog``     = E03 の ``q`` と同じ数え方。E03 は木を作るとき
  ``q[0] = n-1`` として区間木の構築分（ブロック最小値の算出 (b-1)*m 回と
  内部節点 m-1 回の和 n-1）を加え、候補選択では分岐に入った回数を数える。
  本モデルでは ``block_tree_build`` と ``merge`` がこれに対応するため、
  ``e03_q_analog == key_comparisons_total`` になる。スタック方式では E03 の
  ``q`` と全件一致する（試験 E03ReproductionTests で確認）。

入力の前提
----------
E03 と同じく、文字は空白なし、変数は x,y,z、二項演算子は +,*、括弧は ()。
キーの小さい方が後に束縛され、右にある等キー演算子が親になる。構文検査は行わない。
``keys`` の添字は常に非負になるように書く（逆走査は開始位置＋幅−1−offset）。
"""

from __future__ import annotations

import ctypes
from typing import Any

LIMIT_CHARS = frozenset("xyz+*")


class CheckedKeys:
    """負の添字や範囲外の読み取りを試験で検出するためのキー列ラッパー。"""

    __slots__ = ("_keys", "reads")

    def __init__(self, keys: list[tuple[int, int, int]]) -> None:
        self._keys = keys
        self.reads = 0

    def __len__(self) -> int:
        return len(self._keys)

    def __getitem__(self, i):
        if isinstance(i, slice):
            return self._keys[i]
        if not isinstance(i, int) or i < 0 or i >= len(self._keys):
            raise IndexError(f"key index out of range: {i!r} (len={len(self._keys)})")
        self.reads += 1
        return self._keys[i]

    def __iter__(self):
        for i in range(len(self._keys)):
            yield self[i]


def depth_scan(s: str) -> list[int]:
    """E02 の排他的累積和。長さ len(s) を2の冪 N に埋め、N 要素を返す。

    空入力では N=2（E03 の ``scan`` と同じ）。括弧だけが ±1、他は 0。
    """
    n = 1 << (len(s) - 1).bit_length()
    a = [0] * (2 * n)
    for i, c in enumerate(s):
        a[n + i] = (c == "(") - (c == ")")
    for i in range(n - 1, 0, -1):
        a[i] = a[2 * i] + a[2 * i + 1]
    a[1] = 0
    for i in range(1, n):
        a[2 * i], a[2 * i + 1] = a[i], a[i] + a[2 * i]
    return a[n:]


def build_keys(s: str, guard: bool = False) -> tuple[Any, int, tuple[int, int, int]]:
    """E03 と同じキーを作る。

    演算子は (深さ, 乗算か, 位置の負値)、変数は (N+1, 0, 位置)、その他と詰め物は
    番兵 limit=(N+2,0,0)。limit は実キーより常に大きい。
    """
    depth = depth_scan(s)
    n = len(depth)
    limit = (n + 2, 0, 0)
    keys: list[tuple[int, int, int]] = [limit] * n
    for i, c in enumerate(s):
        if c in "+*":
            keys[i] = (depth[i], int(c == "*"), -i)
        elif c in "xyz":
            keys[i] = (n + 1, 0, i)
    if guard:
        return CheckedKeys(keys), n, limit
    return keys, n, limit


def _nearest(
    tree: list[tuple[int, int, int]],
    m: int,
    i: int,
    side: int,
    key: tuple[int, int, int],
) -> tuple[int | None, int]:
    """E02/E03 の区間木探索。比較回数も返す。"""
    p = m + i
    comparisons = 0
    while p > 1:
        if p % 2 == side:
            comparisons += 1
            if tree[p ^ 1] < key:
                p ^= 1
                while p < m:
                    p = 2 * p + side
                    comparisons += 1
                    if tree[p] >= key:
                        p ^= 1
                return p - m, comparisons
        p //= 2
    return None, comparisons


def _build_block_tree(
    keys: Any, n: int, b: int
) -> tuple[list[tuple[int, int, int]] | None, int, int]:
    """ブロック最小値の区間木を作る。b == n なら木は作らない（逐次基準）。

    戻り値は (tree, m, tree_build_comparisons)。E03 の
    ``index_tree([min(keys[i:i+b]) ...])`` と同じ値になる。
    """
    if b >= n:
        return None, 1, 0
    m = n // b
    # m は N と b がどちらも2の冪なので2の冪。詰め物は元実装と同じ番兵。
    mins: list[tuple[int, int, int]] = []
    comparisons = 0
    for start in range(0, n, b):
        mn = keys[start]
        for k in range(start + 1, start + b):
            comparisons += 1
            v = keys[k]
            if v < mn:
                mn = v
        mins.append(mn)
    pad = (m + 2, 0, 0)
    tree: list[tuple[int, int, int]] = [pad] * m + mins
    for i in range(m - 1, 0, -1):
        comparisons += 1
        left = tree[2 * i]
        right = tree[2 * i + 1]
        tree[i] = left if left < right else right
    return tree, m, comparisons


def _stats(
    variant: str,
    width: int,
    capacity: int | None,
    s: str,
    n: int,
    b: int,
    *,
    stack: int = 0,
    inblock_rescan: int = 0,
    block_tree_build: int = 0,
    block_tree_search: int = 0,
    hit_rescan: int = 0,
    merge: int = 0,
    max_stack: int = 0,
) -> dict[str, Any]:
    total = stack + inblock_rescan + block_tree_build + block_tree_search + hit_rescan + merge
    return {
        "variant": variant,
        "width": width,
        "capacity": capacity,
        "source_length": len(s),
        "padded_length": n,
        "block_size": b,
        "blocks": n // b,
        "stack": stack,
        "inblock_rescan": inblock_rescan,
        "block_tree_build": block_tree_build,
        "block_tree_search": block_tree_search,
        "hit_rescan": hit_rescan,
        "merge": merge,
        "key_comparisons_total": total,
        "e03_q_analog": total,
        "max_stack": max_stack,
    }


def new_fixed_stack(capacity: int) -> Any:
    """伸縮できない固定長スロット列（u32 の ctypes 配列）を確保する。

    容量0では長さ0の配列を返す。書き込みは呼び出し側が ``top < capacity`` を
    検査してから行う。リストのような ``append``/``pop`` は持たない。
    """
    if not isinstance(capacity, int) or capacity < 0:
        raise ValueError("capacity must be a non-negative int")
    return (ctypes.c_uint32 * capacity)()


def run_stack(
    s: str,
    width: int,
    capacity: int | None = None,
    *,
    guard: bool = False,
) -> tuple[dict[int, int | None], dict[str, Any]]:
    """E03 の単調スタック方式。

    ``capacity is None`` なら可変長リスト（E03 の参照実装と同じ）。
    ``capacity`` を整数にすると、その長さの ``ctypes.c_uint32`` 固定長配列
    （非伸縮）を使うモデルになる。
    """
    if width < 1:
        raise ValueError("width must be >= 1")
    keys, n, limit = build_keys(s, guard)
    b = width if width < n else n
    tree, m, tree_build = _build_block_tree(keys, n, b)
    fixed = capacity is not None
    if fixed:
        stack: Any = new_fixed_stack(capacity)
    else:
        stack = []  # 動的版は従来どおり Python の可変長リスト
    stack_cmp = tree_search = hit_rescan = merge = 0
    max_stack = 0
    result: dict[int, int | None] = {}

    for side in (0, 1):
        for start in range(0, n, b):
            top = 0
            if not fixed:
                stack = []  # 可変長リストはブロックごとに新しくする（E03 と同じ）
            for offset in range(b):
                # side=0 は右から左へ。負の添字を作らず開始位置+幅-1-offset。
                i = start + offset if side else start + b - 1 - offset
                ki = keys[i]
                if ki == limit:
                    continue
                if fixed:
                    while top:
                        stack_cmp += 1
                        if keys[stack[top - 1]] < ki:
                            break
                        top -= 1
                    j: int | None = stack[top - 1] if top else None
                else:
                    while stack:
                        stack_cmp += 1
                        if keys[stack[-1]] < ki:
                            break
                        stack.pop()
                    j = stack[-1] if stack else None
                if j is None and b < n:
                    hit, c = _nearest(tree, m, start // b, side, ki)  # type: ignore[arg-type]
                    tree_search += c
                    if hit is not None:
                        if side == 0:
                            # side=0 は右方向の候補。右側のブロックの近い端は
                            # 左端なので、左から右へ走査する（E03 と同じ）。
                            for off in range(b):
                                k = hit * b + off
                                hit_rescan += 1
                                if keys[k] < ki:
                                    j = k
                                    break
                        else:
                            # side=1 は左方向の候補。左側のブロックの近い端は
                            # 右端なので、右から左へ走査する（負の添字なし）。
                            for off in range(b):
                                k = hit * b + b - 1 - off
                                hit_rescan += 1
                                if keys[k] < ki:
                                    j = k
                                    break
                        if j is None:  # 木の最小値が候補を含むので起こらない。
                            raise AssertionError("block tree reported a hit without candidate")
                old = result.get(i)
                if old is None:
                    result[i] = j
                elif j is not None:
                    merge += 1
                    if keys[j] > keys[old]:
                        result[i] = j
                if fixed:
                    if top >= capacity:  # type: ignore[operator]
                        raise OverflowError(
                            f"fixed stack of capacity {capacity} overflow at position {i} "
                            f"(top={top})"
                        )
                    stack[top] = i
                    top += 1
                    if top > max_stack:
                        max_stack = top
                else:
                    stack.append(i)
                    if len(stack) > max_stack:
                        max_stack = len(stack)

    stats = _stats(
        "fixed" if fixed else "dynamic",
        width,
        capacity,
        s,
        n,
        b,
        stack=stack_cmp,
        block_tree_build=tree_build,
        block_tree_search=tree_search,
        hit_rescan=hit_rescan,
        merge=merge,
        max_stack=max_stack,
    )
    stats["stack_storage"] = (
        f"ctypes.c_uint32 * {capacity} (non-resizable)" if fixed else "Python list (dynamic)"
    )
    return result, stats


def run_rescan(
    s: str,
    width: int,
    *,
    guard: bool = False,
) -> tuple[dict[int, int | None], dict[str, Any]]:
    """局所配列を持たない、ブロック内再走査方式。"""
    if width < 1:
        raise ValueError("width must be >= 1")
    keys, n, limit = build_keys(s, guard)
    b = width if width < n else n
    tree, m, tree_build = _build_block_tree(keys, n, b)
    inblock = tree_search = hit_rescan = merge = 0
    result: dict[int, int | None] = {}

    for i in range(n):
        ki = keys[i]
        if ki == limit:
            continue
        block_start = (i // b) * b
        block_end = block_start + b
        old: int | None = None
        have_old = False
        # direction は _nearest の side と同じ意味。0 は右方向、1 は左方向。
        for direction in (0, 1):
            j: int | None = None
            if direction == 0:
                # 右方向: i+1 からブロック末尾まで。
                k = i + 1
                while k < block_end:
                    inblock += 1
                    if keys[k] < ki:
                        j = k
                        break
                    k += 1
            else:
                # 左方向: i-1 からブロック先頭まで。offset で負の添字を避ける。
                t = 1
                reach = i - block_start
                while t <= reach:
                    k = i - t
                    inblock += 1
                    if keys[k] < ki:
                        j = k
                        break
                    t += 1
            if j is None and b < n:
                hit, c = _nearest(tree, m, i // b, direction, ki)  # type: ignore[arg-type]
                tree_search += c
                if hit is not None:
                    if direction == 0:
                        # 右側のブロックは左端が近い。左から右へ。
                        for off in range(b):
                            k = hit * b + off
                            hit_rescan += 1
                            if keys[k] < ki:
                                j = k
                                break
                    else:
                        # 左側のブロックは右端が近い。右から左へ。
                        for off in range(b):
                            k = hit * b + b - 1 - off
                            hit_rescan += 1
                            if keys[k] < ki:
                                j = k
                                break
                    if j is None:
                        raise AssertionError("block tree reported a hit without candidate")
            if not have_old:
                old = j
                have_old = True
            elif j is not None:
                if old is None:
                    old = j
                else:
                    merge += 1
                    if keys[j] > keys[old]:
                        old = j
        result[i] = old

    stats = _stats(
        "rescan",
        width,
        None,
        s,
        n,
        b,
        inblock_rescan=inblock,
        block_tree_build=tree_build,
        block_tree_search=tree_search,
        hit_rescan=hit_rescan,
        merge=merge,
        max_stack=0,
    )
    stats["stack_storage"] = "none (rescan uses scalar locals only)"
    return result, stats


def run_variant(
    s: str,
    variant: str,
    width: int,
    *,
    capacity: int | None = None,
    guard: bool = False,
) -> tuple[dict[int, int | None], dict[str, Any]]:
    """名前で方式を選ぶ。variant は 'dynamic' | 'fixed' | 'rescan' | 'seq'。"""
    if variant == "dynamic":
        return run_stack(s, width, None, guard=guard)
    if variant == "fixed":
        return run_stack(s, width, width if capacity is None else capacity, guard=guard)
    if variant == "rescan":
        return run_rescan(s, width, guard=guard)
    if variant == "seq":
        # 逐次基準: 全体を1ブロックとする。木は作らない。E03 と同じく可変長スタック。
        n = len(depth_scan(s))
        return run_stack(s, max(n, 1), None, guard=guard)
    raise ValueError(f"unknown variant: {variant!r}")


# 標準的な比較構成。幅は E03 の8を基準に 1,4,8,16,32、逐次基準は別。
WIDTHS = (1, 4, 8, 16, 32)
CONFIGS: tuple[tuple[str, str, int], ...] = (
    tuple((f"dynamic_{w}", "dynamic", w) for w in WIDTHS)
    + tuple((f"fixed_{w}", "fixed", w) for w in WIDTHS)
    + tuple((f"rescan_{w}", "rescan", w) for w in WIDTHS)
    + (("seq", "seq", 0),)
)


def run_config(
    s: str, config: tuple[str, str, int], *, guard: bool = False
) -> tuple[dict[int, int | None], dict[str, Any]]:
    """CONFIGS の一要素 (名前, variant, width) を実行する。"""
    label, variant, width = config
    if variant == "seq":
        out, stats = run_variant(s, "seq", 0, guard=guard)
    else:
        out, stats = run_variant(s, variant, width, guard=guard)
    stats["config"] = label
    return out, stats


def local_state_words(variant: str, width: int, max_stack: int) -> dict[str, Any]:
    """局所状態の設計上の語数（Python の実測メモリではなくアルゴリズムの見積り）。

    1語を「位置または添字1個分」とする。実機の u32 ワード数とは型次第による。
    """
    if variant == "rescan":
        # 現在位置、ブロック開始、方向、走査 offset、最良候補、候補の有無。
        return {"kind": "constant", "words": 6, "note": "局所配列なし。添字・候補のスカラのみ"}
    if variant == "fixed":
        return {
            "kind": "fixed",
            "words": width + 1,
            "slots": width,
            "note": "ctypes.c_uint32 の固定長配列 w スロット（非伸縮）＋ top 1 語。最大使用量は別途実測",
        }
    if variant == "dynamic":
        return {
            "kind": "unbounded",
            "words": max_stack,
            "note": "可変長リスト。最悪でブロック幅 w 個まで積まれる（実測最大は max_stack）",
        }
    if variant == "seq":
        return {
            "kind": "unbounded",
            "words": max_stack,
            "note": "逐次基準は全体が1ブロック。最悪で入力長 N 個まで積まれる",
        }
    raise ValueError(variant)
