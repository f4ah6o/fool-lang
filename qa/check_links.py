#!/usr/bin/env python3
"""Check relative links and anchors in tracked Markdown files.

Only repository-relative links are checked.  External URLs, protocol-relative
URLs and root-absolute URLs are left to their own owners.  For a link to a
Markdown file, the fragment is compared with GitHub-style heading slugs and
explicit HTML ``id``/``name`` anchors.

Past evidence under ``logs/`` and ``original/`` is excluded by default so that
historical records can be preserved byte-for-byte.  Pass
``--include-historical`` to check them as well.

Exit status: 0 when every checked link resolves, 1 when a link or anchor is
broken, 2 when the file list cannot be obtained or no Markdown was found.
"""

from __future__ import annotations

import argparse
from bisect import bisect_right
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
import sys
import unicodedata
from urllib.parse import unquote

MARKDOWN_SUFFIXES = {".md", ".markdown", ".mdx"}
HTML_SUFFIXES = {".html", ".htm"}
EXTERNAL_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


@dataclass(frozen=True)
class Link:
    line: int
    destination: str


@dataclass(frozen=True)
class Issue:
    path: str
    line: int
    message: str


def _blank(text: str) -> str:
    """Replace non-newline characters with spaces, preserving offsets."""
    return "".join(ch if ch in "\r\n" else " " for ch in text)


def _mask_fenced_code(text: str) -> str:
    out: list[str] = []
    fence: tuple[str, int] | None = None
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        if fence is None:
            match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", body)
            if match:
                fence = (match.group(1)[0], len(match.group(1)))
                out.append(_blank(line))
            else:
                out.append(line)
        else:
            char, length = fence
            if re.match(r"^ {0,3}" + re.escape(char) + "{" + str(length) + r",}\s*$", body):
                fence = None
            out.append(_blank(line))
    return "".join(out)


def _mask_inline_code_and_comments(text: str) -> str:
    chars = list(text)
    n = len(chars)
    i = 0
    while i < n:
        if text.startswith("<!--", i):
            end = text.find("-->", i + 4)
            end = n if end == -1 else end + 3
            for j in range(i, end):
                if chars[j] not in "\r\n":
                    chars[j] = " "
            i = end
            continue
        if chars[i] == "`":
            j = i
            while j < n and chars[j] == "`":
                j += 1
            run = j - i
            k = j
            found = -1
            while k < n:
                if chars[k] == "`":
                    m = k
                    while m < n and chars[m] == "`":
                        m += 1
                    if m - k == run:
                        found = m
                        break
                    k = m
                else:
                    k += 1
            if found == -1:
                i = j
                continue
            for p in range(i, found):
                if chars[p] not in "\r\n":
                    chars[p] = " "
            i = found
            continue
        i += 1
    return "".join(chars)


def _mask_code(text: str) -> str:
    return _mask_inline_code_and_comments(_mask_fenced_code(text))


def _normalize_label(label: str) -> str:
    return re.sub(r"\s+", " ", label.strip()).casefold()


DEFINITION_RE = re.compile(
    r"^ {0,3}\[([^\]\n]+)\]:[ \t]*(?:<([^>\n]+)>|(\S+))"
    r"(?:[ \t]+(?:\"[^\"\n]*\"|'[^'\n]*'|\([^)\n]*\)))?[ \t]*$",
    re.MULTILINE,
)


def _definitions(text: str) -> tuple[dict[str, str], str]:
    definitions: dict[str, str] = {}
    pieces: list[str] = []
    last = 0
    for match in DEFINITION_RE.finditer(text):
        label = _normalize_label(match.group(1))
        destination = match.group(2) if match.group(2) is not None else match.group(3)
        definitions.setdefault(label, destination)
        pieces.append(text[last:match.start()])
        pieces.append(_blank(match.group(0)))
        last = match.end()
    pieces.append(text[last:])
    return definitions, "".join(pieces)


def _parse_inline_destination(text: str, pos: int) -> tuple[str | None, int]:
    n = len(text)
    j = pos
    while j < n and text[j] in " \t\r\n":
        j += 1
    if j < n and text[j] == "<":
        end = text.find(">", j + 1)
        if end == -1:
            return None, pos
        destination = text[j + 1:end]
        j = end + 1
    else:
        start = j
        depth = 0
        while j < n:
            ch = text[j]
            if ch == "\\" and j + 1 < n:
                j += 2
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                if depth == 0:
                    break
                depth -= 1
            elif ch in " \t\r\n" and depth == 0:
                break
            j += 1
        destination = text[start:j]
    while j < n and text[j] in " \t\r\n":
        j += 1
    if j < n and text[j] in "\"'(":
        opener = text[j]
        closer = ")" if opener == "(" else opener
        j += 1
        while j < n:
            if text[j] == "\\" and j + 1 < n:
                j += 2
                continue
            if text[j] == closer:
                j += 1
                break
            j += 1
        while j < n and text[j] in " \t\r\n":
            j += 1
    if j < n and text[j] == ")":
        return destination, j + 1
    return None, pos


def _extract_links(text: str) -> list[Link]:
    masked = _mask_code(text)
    definitions, masked = _definitions(masked)
    line_starts = [0] + [m.end() for m in re.finditer(r"\n", masked)]

    def line_of(index: int) -> int:
        return bisect_right(line_starts, index)

    links: list[Link] = []
    n = len(masked)
    i = 0
    while i < n:
        ch = masked[i]
        if ch == "\\":
            i += 2
            continue
        if ch != "[":
            i += 1
            continue
        depth = 0
        j = i
        while j < n:
            current = masked[j]
            if current == "\\":
                j += 2
                continue
            if current == "[":
                depth += 1
            elif current == "]":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        if j >= n:
            i += 1
            continue
        close = j
        after = close + 1
        if after < n and masked[after] == "(":
            destination, end = _parse_inline_destination(masked, after + 1)
            if destination is not None:
                links.append(Link(line_of(i), destination))
                i = end
                continue
        if after < n and masked[after] == "[":
            end = masked.find("]", after + 1)
            if end != -1:
                label = masked[after + 1:end]
                if not label.strip():
                    label = masked[i + 1:close]
                destination = definitions.get(_normalize_label(label))
                if destination is not None:
                    links.append(Link(line_of(i), destination))
                    i = end + 1
                    continue
        destination = definitions.get(_normalize_label(masked[i + 1:close]))
        if destination is not None:
            links.append(Link(line_of(i), destination))
            i = close + 1
            continue
        i += 1
    return links


def _inline_heading_text(text: str) -> str:
    text = re.sub(r"(`+)(.+?)\1", r"\2", text)
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^\]]*)\]\[[^\]]*\]", r"\1", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\\([\\`*_{}\[\]()#+\-.!])", r"\1", text)
    text = re.sub(r"(\*\*|__)(.+?)\1", r"\2", text)
    text = re.sub(r"(?<!\w)[*_]([^*_]+)[*_](?!\w)", r"\1", text)
    return text.replace("~~", "")


def _slugify(heading: str) -> str:
    text = unicodedata.normalize("NFC", _inline_heading_text(heading)).lower()
    out: list[str] = []
    for ch in text:
        if ch == " ":
            out.append("-")
            continue
        if ch in "-_":
            out.append(ch)
            continue
        category = unicodedata.category(ch)
        if category[0] in "LMN":
            out.append(ch)
    return "".join(out)


HTML_ANCHOR_RE = re.compile(
    r"<[A-Za-z][^>]*?\b(?:id|name)\s*=\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s>]+))",
    re.DOTALL,
)


def _anchors(text: str) -> set[str]:
    # Inline code contributes its literal text to a heading slug, so headings
    # are read from the fence-masked text.  HTML anchors are read from the
    # fully masked text so examples inside code spans are not treated as ids.
    fenced = _mask_fenced_code(text)
    masked = _mask_inline_code_and_comments(fenced)
    anchors: set[str] = set()
    for match in HTML_ANCHOR_RE.finditer(masked):
        value = match.group(1) or match.group(2) or match.group(3)
        if value:
            anchors.add(value)

    lines = fenced.splitlines()
    occurrences: dict[str, int] = {}
    index = 0
    while index < len(lines):
        line = lines[index]
        blockquote_stripped = re.sub(r"^(?: {0,3}> ?)+", "", line)
        atx = re.match(r"^ {0,3}#{1,6}[ \t]+(.+?)[ \t]*$", blockquote_stripped)
        heading: str | None = None
        if atx:
            heading = re.sub(r"[ \t]+#+[ \t]*$", "", atx.group(1))
        elif (
            index + 1 < len(lines)
            and blockquote_stripped.strip()
            and re.match(r"^ {0,3}(?:=+|-+)[ \t]*$", lines[index + 1])
            and not re.match(r"^ {0,3}(?:[-*+]|\d+[.)])[ \t]+", blockquote_stripped)
        ):
            heading = blockquote_stripped.strip()
            index += 1
        index += 1
        if not heading:
            continue
        base = _slugify(heading)
        if not base:
            continue
        result = base
        while result in occurrences:
            occurrences[base] += 1
            result = "%s-%d" % (base, occurrences[base])
        occurrences[result] = 0
        anchors.add(result)
    return anchors


def _anchors_for(path: Path, cache: dict[Path, set[str]]) -> set[str]:
    key = path.resolve()
    if key not in cache:
        cache[key] = _anchors(path.read_text(encoding="utf-8"))
    return cache[key]


def _exists_case_sensitive(root: Path, target: Path) -> bool:
    root_abs = Path(os.path.abspath(str(root)))
    target_abs = Path(os.path.abspath(str(target)))
    try:
        relative = target_abs.relative_to(root_abs)
    except ValueError:
        return target_abs.exists()
    current = root_abs
    for part in relative.parts:
        if part in ("", "."):
            continue
        try:
            names = {entry.name for entry in os.scandir(current)}
        except OSError:
            return False
        if part not in names:
            return False
        current = current / part
    return current.exists()


def _is_historical(relative: str) -> bool:
    parts = Path(relative).parts
    return "logs" in parts or (bool(parts) and parts[0] == "original")


def _discover(root: Path, all_files: bool) -> list[str] | None:
    if all_files:
        ignored_dirs = {".git", ".cache", ".venv", "_build", "__pycache__"}
        result = []
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in MARKDOWN_SUFFIXES:
                continue
            relative = path.relative_to(root)
            if any(part in ignored_dirs for part in relative.parts):
                continue
            result.append(relative.as_posix())
        return sorted(result)
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as exc:
        print("error: cannot run git: %s" % exc, file=sys.stderr)
        return None
    if completed.returncode != 0:
        message = completed.stderr.decode("utf-8", "replace").strip()
        print("error: git ls-files failed: %s" % message, file=sys.stderr)
        return None
    result = []
    for raw in completed.stdout.decode("utf-8", "surrogateescape").split("\0"):
        if not raw or Path(raw).suffix.lower() not in MARKDOWN_SUFFIXES:
            continue
        result.append(raw)
    return sorted(result)


def check(root: Path, include_historical: bool, all_files: bool) -> int:
    root = root.resolve()
    candidates = _discover(root, all_files)
    if candidates is None:
        return 2
    selected: list[str] = []
    historical_skipped = 0
    for relative in candidates:
        if not include_historical and _is_historical(relative):
            historical_skipped += 1
            continue
        if (root / relative).is_file():
            selected.append(relative)
    if not selected:
        print("error: no Markdown files to check under %s" % root, file=sys.stderr)
        return 2

    issues: list[Issue] = []
    checked_links = 0
    anchor_cache: dict[Path, set[str]] = {}
    for relative in selected:
        source = root / relative
        text = source.read_text(encoding="utf-8")
        for link in _extract_links(text):
            destination = link.destination.strip()
            if not destination:
                issues.append(Issue(relative, link.line, "empty link destination"))
                continue
            if destination.startswith("<") and destination.endswith(">"):
                destination = destination[1:-1]
            destination = re.sub(r"\\([\\()<> ])", r"\1", destination)
            if EXTERNAL_SCHEME.match(destination) or destination.startswith("//"):
                continue
            if destination.startswith("/"):
                continue
            checked_links += 1
            path_part, separator, fragment = destination.partition("#")
            path_part = path_part.split("?", 1)[0]
            decoded_path = unquote(path_part)
            decoded_fragment = unquote(fragment) if separator else ""

            if decoded_path == "":
                target = source
                target_relative = relative
            else:
                target = Path(os.path.normpath(str(source.parent / decoded_path)))
                try:
                    target_relative = target.relative_to(root).as_posix()
                except ValueError:
                    target_relative = str(target)
                if not _exists_case_sensitive(root, target):
                    issues.append(Issue(
                        relative, link.line,
                        "missing relative link target %r (resolved to %s)" % (destination, target_relative),
                    ))
                    continue
            if not separator or decoded_fragment == "":
                continue
            if target.is_dir():
                continue
            suffix = target.suffix.lower()
            if suffix in MARKDOWN_SUFFIXES:
                anchors = _anchors_for(target, anchor_cache)
            elif suffix in HTML_SUFFIXES:
                anchors = _anchors_for(target, anchor_cache)
            else:
                continue
            candidates_for_fragment = {decoded_fragment}
            if decoded_fragment.startswith("user-content-"):
                candidates_for_fragment.add(decoded_fragment[len("user-content-"):])
            if not (candidates_for_fragment & anchors):
                issues.append(Issue(
                    relative, link.line,
                    "missing anchor #%s in %s" % (decoded_fragment, target_relative),
                ))

    for issue in issues:
        print("%s:%d: %s" % (issue.path, issue.line, issue.message))
    if issues:
        print("FAILED: %d issue(s) in %d Markdown files (%d relative links checked, %d historical files excluded)" % (
            len(issues), len(selected), checked_links, historical_skipped))
        return 1
    print("OK: %d Markdown files, %d relative links checked, %d historical files excluded" % (
        len(selected), checked_links, historical_skipped))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent,
                        help="repository root (default: parent of qa/)")
    parser.add_argument("--include-historical", action="store_true",
                        help="also check Markdown under logs/ and original/")
    parser.add_argument("--all-files", action="store_true",
                        help="walk the filesystem instead of asking git ls-files (for fixtures without git)")
    args = parser.parse_args(argv)
    return check(args.root, args.include_historical, args.all_files)


if __name__ == "__main__":
    raise SystemExit(main())
