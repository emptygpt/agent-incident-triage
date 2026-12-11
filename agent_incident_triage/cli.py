"""Command-line entry point."""

from __future__ import annotations

import argparse
import sys

from . import __version__
from .detectors import DETECTORS, Settings, run_all
from .model import SEVERITIES, SEVERITY_RANK
from .parsers import FORMATS, load
from .report import render


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-incident-triage",
        description="Read AI agent run logs and flag common production failure patterns. "
        "Writes a Markdown report to stdout (or --output).",
    )
    parser.add_argument("paths", nargs="+", metavar="LOG", help="log file(s) to read; use - for stdin")
    parser.add_argument("--format", choices=("auto",) + FORMATS, default="auto",
                        help="input format (default: auto-detect)")
    parser.add_argument("-o", "--output", help="write the report to this file instead of stdout")
    parser.add_argument("--min-repeats", type=int, default=3,
                        help="repeats needed before a loop or repeated error is flagged (default: 3)")
    parser.add_argument("--token-growth", type=float, default=4.0,
                        help="growth in tokens per turn (last third vs first third) that counts as a runaway (default: 4.0)")
    parser.add_argument("--token-budget", type=int, default=None,
                        help="flag runs that use more tokens than this in total")
    parser.add_argument("--fail-on", choices=("never",) + SEVERITIES, default="never",
                        help="exit with status 1 if any finding is at least this severe (default: never)")
    parser.add_argument("--max-timeline", type=int, default=40,
                        help="show every event when there are at most this many, else a trimmed timeline (default: 40)")
    parser.add_argument("--no-redact", action="store_true",
                        help="show strings that look like keys or tokens instead of [REDACTED]")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.min_repeats < 2:
        print("error: --min-repeats must be at least 2", file=sys.stderr)
        return 2
    settings = Settings(min_repeats=args.min_repeats, token_growth=args.token_growth, token_budget=args.token_budget)

    reports, worst = [], None
    for path in args.paths:
        try:
            run = load(path, args.format)
        except (OSError, ValueError) as exc:
            print(f"error: cannot read {path}: {exc}", file=sys.stderr)
            return 2
        findings = run_all(run, settings)
        for finding in findings:
            if worst is None or SEVERITY_RANK[finding.severity] < SEVERITY_RANK[worst]:
                worst = finding.severity
        reports.append(render(run, findings, redact_secrets=not args.no_redact, timeline_limit=args.max_timeline))

    text = "\n---\n\n".join(reports)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as handle:
            handle.write(text)
    else:
        sys.stdout.write(text)

    if args.fail_on != "never" and worst is not None and SEVERITY_RANK[worst] <= SEVERITY_RANK[args.fail_on]:
        return 1
    return 0


__all__ = ["main", "DETECTORS"]
