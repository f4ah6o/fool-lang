"""UTF-8 byte offsets <-> LSP UTF-16 positions and incremental edits.

Analysis reports UTF-8 byte offsets.  LSP positions are (line, character) with
``character`` counted in UTF-16 code units.  Astral characters such as emoji
are one Python code point, four UTF-8 bytes and two UTF-16 code units, so the
three coordinate systems must never be mixed.
"""

from __future__ import annotations

from bisect import bisect_right
from typing import Any, Dict, List, Mapping, Sequence, Tuple


def utf16_units(text: str) -> int:
    """Number of UTF-16 code units in ``text``."""

    return len(text.encode("utf-16-le")) // 2


def line_starts(text: str) -> List[int]:
    """Python string indices at which each line starts.

    LSP lines are terminated by ``\\n``, ``\\r\\n`` or ``\\r``.  A trailing
    terminator opens a final empty line, matching editor behaviour.
    """

    starts = [0]
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\r":
            if i + 1 < n and text[i + 1] == "\n":
                i += 2
            else:
                i += 1
            starts.append(i)
        elif ch == "\n":
            i += 1
            starts.append(i)
        else:
            i += 1
    return starts


def _line_content_end(text: str, starts: Sequence[int], line: int) -> int:
    start = starts[line]
    end = starts[line + 1] if line + 1 < len(starts) else len(text)
    if end > start:
        if text[end - 1] == "\n":
            end -= 1
            if end > start and text[end - 1] == "\r":
                end -= 1
        elif text[end - 1] == "\r":
            end -= 1
    return end


def position_to_index(text: str, line: int, character: int, starts: Sequence[int] | None = None) -> int:
    """Convert an LSP position to a Python string index.

    Out-of-range lines clamp to the end of the document; characters beyond the
    line content clamp to the end of that line.  A position inside a surrogate
    pair is rounded down to the start of that character.
    """

    if starts is None:
        starts = line_starts(text)
    if line < 0:
        return 0
    if line >= len(starts):
        return len(text)
    start = starts[line]
    end = _line_content_end(text, starts, line)
    if character <= 0:
        return start
    units = 0
    i = start
    while i < end:
        width = 2 if ord(text[i]) > 0xFFFF else 1
        if units + width > character:
            break
        units += width
        i += 1
    return i


def index_to_position(text: str, index: int, starts: Sequence[int] | None = None) -> Dict[str, int]:
    """Convert a Python string index to an LSP position."""

    if starts is None:
        starts = line_starts(text)
    if index < 0:
        index = 0
    elif index > len(text):
        index = len(text)
    line = bisect_right(starts, index) - 1
    if line < 0:
        line = 0
    start = starts[line]
    return {"line": line, "character": utf16_units(text[start:index])}


def _char_byte_starts(text: str) -> List[int]:
    starts = [0]
    total = 0
    for ch in text:
        total += len(ch.encode("utf-8"))
        starts.append(total)
    return starts


def utf8_byte_to_index(text: str, byte_offset: int) -> int:
    """Convert a UTF-8 byte offset (char boundary) to a Python string index."""

    starts = _char_byte_starts(text)
    if byte_offset <= 0:
        return 0
    if byte_offset >= starts[-1]:
        return len(text)
    index = bisect_right(starts, byte_offset) - 1
    return max(0, min(index, len(text)))


def utf8_range_to_lsp_range(text: str, start_byte: int, end_byte: int) -> Dict[str, Dict[str, int]]:
    """Convert a half-open UTF-8 byte range to an LSP Range."""

    starts = line_starts(text)
    start_index = utf8_byte_to_index(text, start_byte)
    end_index = utf8_byte_to_index(text, end_byte)
    return {
        "start": index_to_position(text, start_index, starts),
        "end": index_to_position(text, end_index, starts),
    }


def full_document_range(text: str) -> Dict[str, Dict[str, int]]:
    starts = line_starts(text)
    return {
        "start": {"line": 0, "character": 0},
        "end": index_to_position(text, len(text), starts),
    }


def apply_content_changes(text: str, changes: Sequence[Mapping[str, Any]]) -> str:
    """Apply LSP ``textDocument/didChange`` content changes in order.

    A change with no ``range`` replaces the whole document.  Incremental
    changes carry UTF-16 positions evaluated against the text produced by the
    preceding change in the same notification.
    """

    for change in changes:
        new_text = change.get("text", "")
        if not isinstance(new_text, str):
            raise ValueError("content change text must be a string")
        rng = change.get("range")
        if rng is None:
            text = new_text
            continue
        starts = line_starts(text)
        start = rng["start"]
        end = rng["end"]
        start_index = position_to_index(text, start["line"], start["character"], starts)
        end_index = position_to_index(text, end["line"], end["character"], starts)
        if end_index < start_index:
            start_index, end_index = end_index, start_index
        text = text[:start_index] + new_text + text[end_index:]
    return text


__all__ = [
    "utf16_units",
    "line_starts",
    "position_to_index",
    "index_to_position",
    "utf8_byte_to_index",
    "utf8_range_to_lsp_range",
    "full_document_range",
    "apply_content_changes",
]
