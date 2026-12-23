"""Unit tests for UTF-8 <-> LSP UTF-16 conversion and range edits."""

from __future__ import annotations

import unittest

from frontend import analyze
from tooling.lsp_positions import (
    apply_content_changes,
    full_document_range,
    index_to_position,
    line_starts,
    position_to_index,
    utf8_byte_to_index,
    utf8_range_to_lsp_range,
)


class PositionConversionTests(unittest.TestCase):
    def test_utf16_positions_with_emoji_and_japanese(self):
        text = "a😀b\r\nc日本語\r\nd"
        self.assertEqual(line_starts(text), [0, 5, 11])
        # line 0: a=1 unit, emoji=2 units, b=1 unit
        self.assertEqual(position_to_index(text, 0, 0), 0)
        self.assertEqual(position_to_index(text, 0, 1), 1)
        self.assertEqual(position_to_index(text, 0, 3), 2)  # b starts after emoji
        self.assertEqual(position_to_index(text, 0, 4), 3)  # end of line content
        self.assertEqual(position_to_index(text, 0, 99), 3)  # clamped to line content
        self.assertEqual(position_to_index(text, 1, 0), 5)
        self.assertEqual(position_to_index(text, 1, 1), 6)
        self.assertEqual(position_to_index(text, 1, 3), 8)  # 本? c=1, 日=1, 本 starts at units 2 -> index7; units3 -> index8
        self.assertEqual(position_to_index(text, 2, 0), 11)
        self.assertEqual(position_to_index(text, 2, 1), 12)
        self.assertEqual(position_to_index(text, 99, 0), len(text))
        self.assertEqual(index_to_position(text, 0), {"line": 0, "character": 0})
        self.assertEqual(index_to_position(text, 2), {"line": 0, "character": 3})
        self.assertEqual(index_to_position(text, 3), {"line": 0, "character": 4})
        self.assertEqual(index_to_position(text, 5), {"line": 1, "character": 0})
        self.assertEqual(index_to_position(text, 8), {"line": 1, "character": 3})
        self.assertEqual(index_to_position(text, 11), {"line": 2, "character": 0})
        self.assertEqual(index_to_position(text, 12), {"line": 2, "character": 1})

    def test_position_inside_surrogate_pair_rounds_down_to_character_start(self):
        text = "a😀b"
        self.assertEqual(position_to_index(text, 0, 2), 1)
        self.assertEqual(index_to_position(text, 1), {"line": 0, "character": 1})

    def test_utf8_byte_offsets_to_string_indices(self):
        text = "a😀b"
        self.assertEqual(len(text.encode("utf-8")), 6)
        self.assertEqual(utf8_byte_to_index(text, 0), 0)
        self.assertEqual(utf8_byte_to_index(text, 1), 1)
        self.assertEqual(utf8_byte_to_index(text, 5), 2)
        self.assertEqual(utf8_byte_to_index(text, 6), 3)
        self.assertEqual(utf8_byte_to_index(text, 999), 3)

    def test_diagnostic_range_after_emoji_comment(self):
        source = "fn f(x:u32)->u32{return /*😀*/ x*true}"
        result = analyze(source, {"ops": [[43, 10, 0, 1], [42, 20, 0, 2]], "types": [[1, 1, 1, 1], [2, 1, 1, 1]]})
        diag = result["diagnostics"][0]
        self.assertEqual(diag["code"], "E0002")
        prefix = source[: source.index("true")]
        expected_start_byte = len(prefix.encode("utf-8"))
        self.assertEqual(diag["start"], expected_start_byte)
        expected_start_char = len(prefix.encode("utf-16-le")) // 2
        self.assertEqual(expected_start_char, len(prefix) + 1, "emoji is 1 code point but 2 UTF-16 units")
        lsp_range = utf8_range_to_lsp_range(source, diag["start"], diag["end"])
        self.assertEqual(lsp_range["start"], {"line": 0, "character": expected_start_char})
        self.assertEqual(lsp_range["end"], {"line": 0, "character": expected_start_char + 4})

    def test_diagnostic_on_second_line_after_japanese_line_comment(self):
        source = "fn f(x:u32)->u32{return x // 日本語😀\n* true}"
        rules = {"ops": [[43, 10, 0, 1], [42, 20, 0, 2]], "types": [[1, 1, 1, 1], [2, 1, 1, 1]]}
        result = analyze(source, rules)
        diag = result["diagnostics"][0]
        self.assertEqual(diag["code"], "E0002")
        line2 = source.split("\n")[1]
        self.assertEqual(source[source.index("true"):source.index("true") + 4], "true")
        lsp_range = utf8_range_to_lsp_range(source, diag["start"], diag["end"])
        self.assertEqual(lsp_range["start"], {"line": 1, "character": line2.index("true")})
        self.assertEqual(lsp_range["end"], {"line": 1, "character": line2.index("true") + 4})

    def test_full_document_range(self):
        self.assertEqual(full_document_range("abc"), {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}})
        self.assertEqual(full_document_range("a\n"), {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 0}})
        self.assertEqual(full_document_range("a\r\nb"), {"start": {"line": 0, "character": 0}, "end": {"line": 1, "character": 1}})


class RangeEditTests(unittest.TestCase):
    RULES = {"ops": [[43, 10, 0, 1], [42, 20, 0, 2]], "types": [[1, 1, 1, 1], [2, 1, 1, 1]]}

    def test_apply_single_range_edit(self):
        text = "hello world"
        edited = apply_content_changes(text, [{"range": {"start": {"line": 0, "character": 6}, "end": {"line": 0, "character": 11}}, "text": "fool"}])
        self.assertEqual(edited, "hello fool")

    def test_apply_full_replacement_without_range(self):
        self.assertEqual(apply_content_changes("old", [{"text": "new"}]), "new")

    def test_multiple_changes_in_one_notification_are_sequential(self):
        text = "abcdef"
        changes = [
            {"range": {"start": {"line": 0, "character": 1}, "end": {"line": 0, "character": 2}}, "text": "XY"},
            # Evaluated on "aXYcdef": replace positions 3..4 ("c") with "Z".
            {"range": {"start": {"line": 0, "character": 3}, "end": {"line": 0, "character": 4}}, "text": "Z"},
            {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}}, "text": "!"},
        ]
        self.assertEqual(apply_content_changes(text, changes), "!aXYZdef")

    def test_utf16_range_edit_after_emoji(self):
        source = "fn f(x:u32)->u32{return /*😀*/ x*true}"
        prefix = source[: source.index("true")]
        start_char = len(prefix.encode("utf-16-le")) // 2
        # Replace true with x through a UTF-16 range positioned after the emoji.
        edited = apply_content_changes(
            source,
            [{"range": {"start": {"line": 0, "character": start_char}, "end": {"line": 0, "character": start_char + 4}}, "text": "x"}],
        )
        self.assertEqual(edited, source.replace("true", "x"))
        self.assertEqual(analyze(edited, self.RULES)["diagnostics"], [])

    def test_edit_whole_emoji_comment_with_utf16_columns(self):
        source = "fn f(x:u32)->u32{return /*😀*/ x}"
        # The emoji occupies two UTF-16 units; the comment spans 2 + 2 + 2 = 6 units.
        start = len("fn f(x:u32)->u32{return ".encode("utf-16-le")) // 2
        edited = apply_content_changes(
            source,
            [{"range": {"start": {"line": 0, "character": start}, "end": {"line": 0, "character": start + 6}}, "text": ""}],
        )
        self.assertEqual(edited, "fn f(x:u32)->u32{return  x}")
        self.assertEqual(analyze(edited, self.RULES)["diagnostics"], [])

    def test_multiline_edit_across_crlf(self):
        text = "line1\r\nline2\r\nline3"
        edited = apply_content_changes(
            text,
            [{"range": {"start": {"line": 0, "character": 2}, "end": {"line": 1, "character": 3}}, "text": "X"}],
        )
        self.assertEqual(edited, "liXe2\r\nline3")

    # -- strict, atomic validation of content changes ------------------

    def test_missing_text_is_rejected_not_treated_as_empty_string(self):
        # [{}] on "abc" used to be a silent no-op deletion; it is invalid.
        for change in (
            {},
            {"range": None},
            {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}},
            {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 0}}},
        ):
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    apply_content_changes("abc", [change])
        with self.assertRaises(ValueError):
            apply_content_changes("abc", [{"text": None}])
        with self.assertRaises(ValueError):
            apply_content_changes("abc", [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}, "text": None}])

    def test_reversed_range_is_rejected_not_swapped(self):
        # start 2, end 1 on "abc" used to be swapped into a deletion of "b".
        reversed_change = {
            "range": {"start": {"line": 0, "character": 2}, "end": {"line": 0, "character": 1}},
            "text": "X",
        }
        with self.assertRaises(ValueError):
            apply_content_changes("abc", [reversed_change])
        # Also reversed when the two ends are on different lines.
        multiline = {
            "range": {"start": {"line": 1, "character": 2}, "end": {"line": 0, "character": 1}},
            "text": "X",
        }
        with self.assertRaises(ValueError):
            apply_content_changes("abc\ndef", [multiline])
        # A position past the end of the line is clamped; a raw reversal must
        # still be rejected even when both clamped indices coincide.
        clamped = {
            "range": {"start": {"line": 0, "character": 10}, "end": {"line": 0, "character": 5}},
            "text": "X",
        }
        with self.assertRaises(ValueError):
            apply_content_changes("abc", [clamped])

    def test_malformed_change_entries_raise_value_error(self):
        bad_changes = [
            "not-a-list",
            {"text": "x"},
            42,
            [42],
            [{"text": "x"}, 42],
            [{"range": "nope", "text": "x"}],
            [{"range": {"start": {"line": 0}, "end": {"line": 0, "character": 0}}, "text": "x"}],
            [{"range": {"start": {"line": "0", "character": 0}, "end": {"line": 0, "character": 1}}, "text": "x"}],
            [{"range": {"start": {"line": True, "character": 0}, "end": {"line": 0, "character": 1}}, "text": "x"}],
            [{"range": {"start": {"line": -1, "character": 0}, "end": {"line": 0, "character": 1}}, "text": "x"}],
            [{"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}, "text": 5}],
        ]
        for changes in bad_changes:
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    apply_content_changes("abc", changes)  # type: ignore[arg-type]

    def test_invalid_later_change_rejects_whole_notification(self):
        text = "abc"
        notifications = [
            # Valid first edit, then a change without text.
            [
                {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}, "text": "Z"},
                {"range": {"start": {"line": 0, "character": 1}, "end": {"line": 0, "character": 2}}},
            ],
            # Valid first edit, then a reversed range.
            [
                {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}, "text": "Z"},
                {"range": {"start": {"line": 0, "character": 2}, "end": {"line": 0, "character": 1}}, "text": "X"},
            ],
            # Valid full replacement, then a reversed range against the new text.
            [
                {"text": "wxyz"},
                {"range": {"start": {"line": 0, "character": 3}, "end": {"line": 0, "character": 1}}, "text": "X"},
            ],
        ]
        for changes in notifications:
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    apply_content_changes(text, changes)
                # The caller's original text is untouched; nothing partial escaped.
                self.assertEqual(text, "abc")

    def test_legitimate_empty_text_deletion_is_still_allowed(self):
        # Deleting "b" from "abc" with an explicit empty replacement string.
        edited = apply_content_changes(
            "abc",
            [{"range": {"start": {"line": 0, "character": 1}, "end": {"line": 0, "character": 2}}, "text": ""}],
        )
        self.assertEqual(edited, "ac")
        # Zero-width insertion with empty text is a valid no-op.
        self.assertEqual(
            apply_content_changes(
                "abc",
                [{"range": {"start": {"line": 0, "character": 2}, "end": {"line": 0, "character": 2}}, "text": ""}],
            ),
            "abc",
        )
        # Full-document replacement with an explicitly empty string clears it.
        self.assertEqual(apply_content_changes("abc", [{"text": ""}]), "")


if __name__ == "__main__":
    unittest.main()
