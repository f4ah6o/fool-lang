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


def _change_position(value: Any, label: str) -> Tuple[int, int]:
    """Validate one LSP position of an incremental content change."""

    if not isinstance(value, Mapping):
        raise ValueError("%s must be an object with line and character" % label)
    if "line" not in value or "character" not in value:
        raise ValueError("%s must contain line and character" % label)
    line = value["line"]
    character = value["character"]
    if (
        not isinstance(line, int)
        or isinstance(line, bool)
        or not isinstance(character, int)
        or isinstance(character, bool)
    ):
        raise ValueError("%s line and character must be integers" % label)
    if line < 0 or character < 0:
        raise ValueError("%s must not be negative" % label)
    return line, character


def apply_content_changes(text: str, changes: Sequence[Mapping[str, Any]]) -> str:
    """Apply LSP ``textDocument/didChange`` content changes in order.

    A change with no ``range`` replaces the whole document.  Incremental
    changes carry UTF-16 positions evaluated against the text produced by the
    preceding change in the same notification.

    Validation is strict and the whole notification is atomic: every change
    must carry a string ``text`` (a missing ``text`` is never treated as an
    empty deletion) and an incremental ``range`` must not be reversed.  Any
    invalid change raises ``ValueError`` before the caller can observe a
    partially edited document; the input ``text`` is never mutated.
    """

    if isinstance(changes, (str, bytes, bytearray, Mapping)) or not isinstance(changes, Sequence):
        raise ValueError("contentChanges must be a list of content changes")
    working = text
    for index, change in enumerate(changes):
        if not isinstance(change, Mapping):
            raise ValueError("content change #%d must be an object" % index)
        if "text" not in change:
            raise ValueError("content change #%d is missing text" % index)
        new_text = change["text"]
        if not isinstance(new_text, str):
            raise ValueError("content change #%d text must be a string" % index)
        rng = change.get("range")
        if rng is None:
            working = new_text
            continue
        if not isinstance(rng, Mapping):
            raise ValueError("content change #%d range must be an object" % index)
        if "start" not in rng or "end" not in rng:
            raise ValueError("content change #%d range must contain start and end" % index)
        start_line, start_character = _change_position(rng["start"], "content change #%d range.start" % index)
        end_line, end_character = _change_position(rng["end"], "content change #%d range.end" % index)
        if (end_line, end_character) < (start_line, start_character):
            raise ValueError(
                "content change #%d has a reversed range: start (%d, %d) is after end (%d, %d)"
                % (index, start_line, start_character, end_line, end_character)
            )
        starts = line_starts(working)
        start_index = position_to_index(working, start_line, start_character, starts)
        end_index = position_to_index(working, end_line, end_character, starts)
        if end_index < start_index:
            raise ValueError("content change #%d has a reversed range" % index)
        working = working[:start_index] + new_text + working[end_index:]
    return working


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
