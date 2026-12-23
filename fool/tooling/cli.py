"""Command line entry point for the fool CPU frontend.

    python -m tooling.cli check   < source.fool   # full analysis JSON
    python -m tooling.cli format  < source.fool   # canonical formatted text
    python -m tooling.cli lint    < source.fool   # diagnostics JSON array

By default every subcommand loads the production rules with
``seed.api.load_rules()``.  ``--rules PATH`` exists only for fixture-driven
unit tests and explicitly names a rule file; it is never used implicitly.
Exit codes: 0 success, 1 failure, 77 environment (Seed) unavailable.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, List, Optional

from frontend import analyze, format_source
from frontend.rules import RuleError

from .rules_loader import RulesUnavailable, load_default_rules, load_rules_file

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_UNAVAILABLE = 77


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m tooling.cli", description="fool CPU frontend tools")
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="read UTF-8 source from stdin and print analysis JSON")
    check.add_argument("--rules", metavar="PATH", help="explicit rule fixture (tests only; default: seed.api.load_rules())")
    check.add_argument("--reverse", action="store_true", help="reverse function-body processing order")

    fmt = sub.add_parser("format", help="read UTF-8 source from stdin and print canonical formatting")
    fmt.add_argument("--rules", metavar="PATH", help="explicit rule fixture (tests only; default: seed.api.load_rules())")

    lint = sub.add_parser("lint", help="read UTF-8 source from stdin and print the diagnostics JSON array")
    lint.add_argument("--rules", metavar="PATH", help="explicit rule fixture (tests only; default: seed.api.load_rules())")
    return parser


def _load_rules(path: Optional[str]) -> Any:
    if path is not None:
        return load_rules_file(path)
    return load_default_rules()


def main(argv: Optional[List[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        rules = _load_rules(args.rules)
    except RulesUnavailable as exc:
        print(f"fool: environment unavailable: {exc}", file=sys.stderr)
        return EXIT_UNAVAILABLE
    except (RuleError, ValueError, OSError) as exc:
        print(f"fool: cannot load rules: {exc}", file=sys.stderr)
        return EXIT_FAIL

    try:
        raw = sys.stdin.buffer.read()
        source = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        print(f"fool: stdin is not valid UTF-8: {exc}", file=sys.stderr)
        return EXIT_FAIL

    try:
        if args.command == "check":
            result = analyze(source, rules, reverse=bool(args.reverse))
            text = json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n"
            sys.stdout.buffer.write(text.encode("utf-8"))
        elif args.command == "format":
            sys.stdout.buffer.write(format_source(source, rules).encode("utf-8"))
        elif args.command == "lint":
            diagnostics = analyze(source, rules)["diagnostics"]
            text = json.dumps(diagnostics, ensure_ascii=False, separators=(",", ":")) + "\n"
            sys.stdout.buffer.write(text.encode("utf-8"))
        else:  # pragma: no cover - argparse enforces choices
            print(f"fool: unknown command {args.command!r}", file=sys.stderr)
            return EXIT_FAIL
        sys.stdout.buffer.flush()
    except (RuleError, ValueError) as exc:
        print(f"fool: analysis failed: {exc}", file=sys.stderr)
        return EXIT_FAIL
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
