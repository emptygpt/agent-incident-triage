"""Render a run and its findings as a Markdown report."""

from __future__ import annotations

import os
import re

from .detectors import error_line, is_errorish
from .model import Event, Finding, Run
from .timeutil import human_duration, parse_ts, short_time

MAX_RAW = 300

SECRET_PATTERNS = [
    re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]{16,}"),
]
SECRET_ASSIGN = re.compile(
    r"(?i)(\b(?:api[_-]?key|secret|token|password|passwd|authorization)\b[\"']?\s*[:=]\s*[\"']?)([^\s\"',}]{8,})"
)

CANNOT_TELL = [
    "Whether the final answer was correct. It only sees whether there was one.",
    "Root cause versus symptom. Findings are ranked by severity, not by what caused what: a 429 storm or a "
    "token runaway is often the symptom of a loop.",
    "Anything that is not in the log: the model's hidden reasoning, prompts or files that were not logged, "
    "and the state of external systems.",
    "Whether a prompt injection succeeded. The check matches phrases in tool output; a hit is a lead, and a "
    "clean result does not prove the output was safe.",
    "Failures with no text signature, such as wrong tool arguments that return a plausible result.",
]


def redact(text: str) -> str:
    for pattern in SECRET_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return SECRET_ASSIGN.sub(lambda m: m.group(1) + "[REDACTED]", text)


class _Text:
    def __init__(self, do_redact: bool) -> None:
        self.do_redact = do_redact
        self.redacted = False

    def __call__(self, text: str) -> str:
        if not self.do_redact:
            return text
        clean = redact(text)
        if clean != text:
            self.redacted = True
        return clean


def _one_line(text: str, limit: int) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("`", "'")


def _raw(ev: Event) -> str:
    raw = ev.raw.rstrip("\n")
    if len(raw) > MAX_RAW:
        raw = raw[:MAX_RAW] + f" … [+{len(raw) - MAX_RAW} chars]"
    return raw


def _where(ev: Event) -> str:
    return f"L{ev.line_no}" if ev.line_no is not None else f"#{ev.index + 1}"


def describe(ev: Event) -> str:
    if ev.kind == "message":
        return f'{ev.role}: "{_one_line(ev.text, 90)}"' if ev.text.strip() else f"{ev.role}: (empty message)"
    if ev.kind == "tool_call":
        return f"call {ev.tool_name}({_one_line(ev.tool_input or '', 70)})"
    if ev.kind == "tool_result":
        lines = [line for line in ev.text.splitlines() if line.strip()]
        first = lines[0] if lines else ""
        if ev.is_error or is_errorish(ev):
            first = error_line(ev.text) or first
        label = "result ERROR" if ev.is_error else "result"
        return f"{label}: {_one_line(first, 80)}"
    if ev.kind == "error":
        return f"error: {_one_line(ev.text, 90)}"
    if ev.kind == "usage":
        return f"usage: {ev.input_tokens or 0:,} in / {ev.output_tokens or 0:,} out"
    return _one_line(ev.text, 100)


def _stats(run: Run) -> list[str]:
    events = run.events
    calls = sum(1 for ev in events if ev.kind == "tool_call")
    failed = sum(1 for ev in events if ev.kind == "tool_result" and ev.is_error)
    errors = sum(1 for ev in events if ev.kind == "error")
    usage = [ev for ev in events if ev.kind == "usage"]
    times = [t for t in (parse_ts(ev.timestamp) for ev in events) if t is not None]
    lines = [
        f"- **Source:** `{os.path.basename(run.source) or run.source}`",
        f"- **Format:** {run.fmt}",
        f"- **Events:** {len(events)} from {run.total_lines} lines",
        f"- **Tool calls:** {calls} ({failed} reported as failed)",
        f"- **Errors:** {errors}",
    ]
    if times:
        span = (max(times) - min(times)).total_seconds()
        lines.append(
            f"- **Time span:** {min(times).strftime('%Y-%m-%d %H:%M:%S')} to "
            f"{max(times).strftime('%H:%M:%S')} UTC ({human_duration(span)})"
        )
    if usage:
        tin = sum(ev.input_tokens or 0 for ev in usage)
        tout = sum(ev.output_tokens or 0 for ev in usage)
        lines.append(f"- **Tokens:** {tin + tout:,} ({tin:,} in, {tout:,} out) over {len(usage)} model turns")
    return lines


def _timeline(run: Run, findings: list[Finding], limit: int, t: _Text) -> list[str]:
    flags: dict[int, list[str]] = {}
    for number, finding in enumerate(findings, start=1):
        for index in finding.related or [e.event.index for e in finding.evidence]:
            flags.setdefault(index, []).append(f"F{number}")
    rows = [ev for ev in run.events if ev.kind != "usage" or ev.index in flags]
    rows = [ev for ev in rows if ev.kind != "meta" or ev.text.strip()]
    if not rows:
        return ["_No events._"]
    keep = set(range(min(5, len(rows)))) | set(range(max(0, len(rows) - 8), len(rows)))
    keep |= {i for i, ev in enumerate(rows) if ev.index in flags}
    if len(rows) <= limit:
        keep = set(range(len(rows)))
    out = ["| Line | Time | What | Flags |", "|---:|---|---|---|"]
    previous = -1
    for i in sorted(keep):
        if i - previous > 1:
            out.append(f"| | | … {i - previous - 1} more events … | |")
        ev = rows[i]
        out.append(
            f"| {_where(ev)} | {short_time(ev.timestamp)} | {_cell(t(describe(ev)))} | "
            f"{', '.join(dict.fromkeys(flags.get(ev.index, [])))} |"
        )
        previous = i
    if previous < len(rows) - 1:
        out.append(f"| | | … {len(rows) - 1 - previous} more events … | |")
    return out


def _cannot_tell(run: Run, redacted: bool) -> list[str]:
    items = list(CANNOT_TELL)
    if not any(parse_ts(ev.timestamp) for ev in run.events):
        items.append("Timing. The log has no timestamps, so backoff and storm duration were not measured.")
    if not any(ev.kind == "usage" for ev in run.events):
        items.append("Token use. The log has no token counts, so token runaway was not checked.")
    if run.fmt == "text":
        items.append(
            "For plain text logs: tool calls are only recognised from lines like `tool call: NAME ARGS`, and a "
            "silent stop is judged from the last few lines only."
        )
    if run.skipped_lines:
        shown = ", ".join(str(n) for n in run.skipped_lines[:5])
        more = "…" if len(run.skipped_lines) > 5 else ""
        items.append(f"{len(run.skipped_lines)} line(s) could not be parsed and were skipped (lines {shown}{more}).")
    if redacted:
        items.append("Secrets: strings that look like keys or tokens are shown as [REDACTED]; run with --no-redact to see them.")
    items.extend(run.notes)
    return [f"- {item}" for item in items]


def render(run: Run, findings: list[Finding], *, redact_secrets: bool = True, timeline_limit: int = 40) -> str:
    t = _Text(redact_secrets)
    out = ["# Agent incident triage report", ""]
    out += _stats(run)
    out.append("")

    out.append("## Summary")
    out.append("")
    if findings:
        top = findings[0]
        out.append(
            f"{len(findings)} finding(s). Start with **F1: {top.title}** "
            f"({top.severity}, first seen at {_where(top.evidence[0].event) if top.evidence else 'unknown'})."
        )
        out.append("")
        for number, finding in enumerate(findings, start=1):
            out.append(f"- **F{number}** [{finding.severity.upper()}] {finding.title}")
    else:
        out.append("No known failure pattern found. See the limits at the end of this report.")
    out.append("")

    if findings:
        out.append("## Findings")
        out.append("")
        for number, finding in enumerate(findings, start=1):
            out.append(f"### F{number} [{finding.severity.upper()}] {finding.title}")
            out.append("")
            out.append(t(finding.summary))
            out.append("")
            out.append("Evidence:")
            out.append("")
            out.append("```text")
            for evidence in finding.evidence:
                out.append(f"{_where(evidence.event)}: {t(_raw(evidence.event))}")
                if evidence.match:
                    out.append(f"    matched: {t(evidence.match)}")
                else:
                    out.append(f"    -> {t(describe(evidence.event))}")
            out.append("```")
            if finding.extra_lines:
                shown = ", ".join(str(n) for n in finding.extra_lines[:20])
                more = ", …" if len(finding.extra_lines) > 20 else ""
                out.append("")
                out.append(f"Also at lines: {shown}{more}")
            if finding.hint:
                out.append("")
                out.append(f"Next check: {finding.hint}")
            out.append("")

    out.append("## Timeline")
    out.append("")
    out += _timeline(run, findings, timeline_limit, t)
    out.append("")

    out.append("## What this tool cannot tell you")
    out.append("")
    out += _cannot_tell(run, t.redacted)
    out.append("")
    return "\n".join(out)
