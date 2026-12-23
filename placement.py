"""Checked, deterministic variable-length output layout (§13)."""

from bisect import bisect_right

U32_MAX = (1 << 32) - 1


def layout(counts):
    offsets = []
    total = 0
    for count in counts:
        if type(count) is not int or count < 0:
            raise ValueError("expected nonnegative integer count")
        offsets.append(total)
        total += count
        if total > U32_MAX:
            raise OverflowError("output exceeds u32")
    return offsets, total


def owners(counts):
    offsets, total = layout(counts)
    result = []
    for j in range(total):
        # Ties belong to the last input, not to an empty interval before it.
        i = bisect_right(offsets, j) - 1
        result.append((i, j - offsets[i]))
    return result
