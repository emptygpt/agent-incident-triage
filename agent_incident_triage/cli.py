"""Command-line entry point."""

from __future__ import annotations

import argparse
import sys

from . import __version__
from .detectors import DETECTORS, Settings, run_all
from .model import SEVERITIES, SEVERITY_RANK
from .parsers import FORMATS, load
from .redaction import CATEGORIES, DEFAULT_MIN_BLOB, mask, redact_file_text
from .report import render


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-incident-triage",
        description="Read AI agent run logs and flag common production failure patterns. "
        "Writes a Markdown report to stdout (or --output).",
        epilog="To strip keys, emails, IPs and home paths from a log before you share it, run "
        "'agent-incident-triage redact LOG' (see 'agent-incident-triage redact --help').",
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


def build_redact_parser() -> argparse.ArgumentParser:
    categories = "\n".join(f"  {name:<16} {about}" for name, about in CATEGORIES.items())
    parser = argparse.ArgumentParser(
        prog="agent-incident-triage redact",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Strip API keys, tokens, emails, IP addresses, home directories and long base64 blobs "
        "from a log before you share it. Writes the redacted log to stdout (or --output) and a summary of "
        "what was removed to stderr. JSON and JSONL stay valid, so the redacted file can still be triaged. "
        "Redaction is pattern-based: read the output before you send it.",
        epilog=f"categories:\n{categories}\n\n"
        "exit codes: 0 done (with --check: nothing found), 1 --check found something, 2 bad input or options.\n"
        "A log file literally named 'redact' must be given as ./redact.",
    )
    parser.add_argument("paths", nargs="+", metavar="LOG", help="log file(s); use - for stdin")
    parser.add_argument("-o", "--output", help="write the redacted log to this file instead of stdout")
    parser.add_argument("--check", action="store_true",
                        help="write nothing; list what still looks sensitive and exit 1 if anything does")
    parser.add_argument("--keep", action="append", default=[], metavar="CATEGORY",
                        help="leave this category alone (repeat, or separate with commas), e.g. --keep ip")
    parser.add_argument("--min-blob", type=int, default=DEFAULT_MIN_BLOB,
                        help=f"shortest base64 run treated as a blob (default: {DEFAULT_MIN_BLOB})")
    parser.add_argument("-q", "--quiet", action="store_true", help="do not print the summary")
    return parser


def _read_text(path: str) -> str:
    if path == "-":
        return sys.stdin.buffer.read().decode("utf-8", errors="surrogateescape")
    with open(path, "r", encoding="utf-8", errors="surrogateescape", newline="") as handle:
        return handle.read()


def _summary(name: str, result, wrote: str | None) -> str:
    counts, distinct = result.counts(), result.distinct()
    if not counts:
        lines = [f"Nothing to redact in {name}."]
    else:
        total, unique = sum(counts.values()), sum(distinct.values())
        lines = [f"Redacted {total} item(s), {unique} distinct value(s), in {name}:"]
        for category in CATEGORIES:
            if counts[category]:
                lines.append(f"  {category:<16} {counts[category]:>5}  ({distinct[category]} distinct)")
    if wrote:
        lines.append(f"Wrote {wrote}. Redaction is pattern-based and can miss things: read it before you share it.")
    return "\n".join(lines) + "\n"


def redact_main(argv: list[str]) -> int:
    parser = build_redact_parser()
    args = parser.parse_args(argv)
    keep = {name.strip() for item in args.keep for name in item.split(",") if name.strip()}
    unknown = keep - set(CATEGORIES)
    if unknown:
        parser.error(f"unknown category for --keep: {', '.join(sorted(unknown))} (choose from {', '.join(CATEGORIES)})")
    if args.min_blob < 16:
        parser.error("--min-blob must be at least 16")
    if not args.check and len(args.paths) != 1:
        parser.error("give one LOG to redact (several are fine with --check)")
    if args.check and args.output:
        parser.error("--check writes nothing, so it takes no --output")

    found_any = False
    for path in args.paths:
        name = "stdin" if path == "-" else path
        try:
            content = _read_text(path)
        except OSError as exc:
            print(f"error: cannot read {path}: {exc}", file=sys.stderr)
            return 2
        result = redact_file_text(content, keep=keep, min_blob=args.min_blob)

        if args.check:
            if not result.hits:
                print(f"{name}: clean, nothing looks sensitive.")
                continue
            found_any = True
            print(f"{name}: {len(result.hits)} item(s) still look sensitive:")
            for hit in result.hits[:50]:
                print(f"  L{hit.line:<6} {hit.category:<16} {mask(hit.category, hit.value)}")
            if len(result.hits) > 50:
                print(f"  ... and {len(result.hits) - 50} more")
            continue

        data = result.text.encode("utf-8", errors="surrogateescape")
        if args.output:
            try:
                with open(args.output, "wb") as handle:
                    handle.write(data)
            except OSError as exc:
                print(f"error: cannot write {args.output}: {exc}", file=sys.stderr)
                return 2
        else:
            sys.stdout.flush()
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
        if not args.quiet:
            sys.stderr.write(_summary(name, result, args.output))

    return 1 if found_any else 0


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] == "redact":
        return redact_main(argv[1:])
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


__all__ = ["main", "redact_main", "DETECTORS"]
