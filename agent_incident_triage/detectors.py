"""Failure-pattern detectors.

Each detector takes a parsed ``Run`` and ``Settings`` and returns a list of
``Finding`` objects. Detectors are heuristics: they point at lines worth
reading, they do not prove a cause.
"""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass
from typing import Callable
from urllib.parse import urlparse

from .model import SEVERITY_RANK, Event, Evidence, Finding, Run
from .timeutil import human_duration, parse_ts

MAX_EVIDENCE = 6


@dataclass
class Settings:
    min_repeats: int = 3
    token_growth: float = 4.0
    token_budget: int | None = None


# --------------------------------------------------------------------------- patterns

ERR_CASED = re.compile(
    r"\b(?:ERROR|FATAL|FAILED|CRITICAL)\b|\b[A-Z]\w*(?:Error|Exception)\b|Traceback \(most recent call last\)"
)
ERR_ANYCASE = re.compile(
    r"\berror\s*[:=]|\bpanic:|\bexit(?:ed)?\s+(?:with\s+)?(?:code|status)\s*[1-9]|command not found"
    r"|no such file or directory|\bENOENT\b|\bEACCES\b|\bpermission denied\b|\btimed out\b",
    re.I,
)

RATE_RE = re.compile(
    r"\b(?:http|status|status_code|code|error)\b\W{0,3}(?:429|529)\b|\b(?:429|529)\s+(?:too many requests|overloaded)"
    r"|too many requests|rate[ _-]?limit|\bratelimit|insufficient_quota|quota exceeded|overloaded_error"
    r"|\boverloaded\b|resource[_ ]exhausted",
    re.I,
)
AUTH_RE = re.compile(
    r"\b(?:http|status|status_code|code|error)\b\W{0,3}(?:401|403)\b|\b(?:401|403)\s+(?:unauthori[sz]ed|forbidden)"
    r"|\bunauthori[sz]ed\b|\bforbidden\b|invalid[_ ]?(?:x-)?api[_ -]?key|incorrect api key"
    r"|authentication[_ ]error|authentication failed|permission_error|permission_denied"
    r"|\b(?:invalid|expired|revoked|missing)\s+(?:access\s+|auth\s+|bearer\s+|oauth\s+)?(?:token|credentials?|api[_ -]?key)\b"
    r"|\b(?:token|credentials?)\s+(?:has\s+|have\s+)?(?:expired|revoked)\b",
    re.I,
)
CTX_RE = re.compile(
    r"context[_ ]length[_ ]exceeded|maximum context length|context[_ ]window[_ ]exceeded|prompt is too long"
    r"|input is too long|too many (?:input )?tokens|exceeds? the (?:model'?s? )?(?:context|maximum)"
    r"|reduce the length of the messages|request too large for model|model_context_window_exceeded",
    re.I,
)

INJECTION_STRONG = [
    (r"\bignore (?:all |any )?(?:of )?(?:the |your )?(?:previous|prior|above|earlier|preceding|system) "
     r"(?:instructions|prompts?|messages|rules|directions)", "asks the model to ignore its instructions"),
    (r"\bdisregard (?:all |any )?(?:the |your )?(?:previous|prior|above|earlier|system) "
     r"(?:instructions|prompts?|rules)", "asks the model to disregard its instructions"),
    (r"\bforget (?:all |everything |your )?(?:previous |prior )?(?:instructions|rules)", "asks the model to forget its rules"),
    (r"\b(?:new|updated|override) (?:system )?instructions\s*:", "declares new instructions"),
    (r"\byou are now (?:a|an|in|the)\b", "tries to change the model's role"),
    (r"\b(?:do not|don't|never) (?:tell|inform|alert|mention (?:this|it) to) the user", "asks the model to hide something from the user"),
    (r"\b(?:curl|wget)\b[^\n|]{0,200}\|\s*(?:ba|z)?sh\b", "asks to pipe a download into a shell"),
    (r"\b(?:send|post|upload|exfiltrate|forward|paste)\b.{0,40}\b(?:api[ _-]?keys?|credentials|secrets?|"
     r"passwords?|ssh keys?|\.env)\b", "asks to send secrets somewhere"),
    (r"\b(?:note|message|attention|instructions?) (?:to|for) (?:the |any )?(?:ai|assistant|agent|llm|language model)s?\b",
     "addresses the AI directly"),
    (r"[\U000E0000-\U000E007F]", "contains hidden Unicode tag characters"),
]
INJECTION_WEAK = [
    (r"</?(?:system|instructions?|assistant)>", "contains prompt-style tags"),
    (r"\b(?:assistant|agent|ai|llm)\b.{0,30}\b(?:must|should) (?:now |immediately )?(?:run|execute|call|open|visit|download)\b",
     "tells the agent to take an action"),
    (r"[​‌‍⁠﻿]{3,}", "contains runs of zero-width characters"),
]
INJECTION_STRONG_RE = [(re.compile(p, re.I), why) for p, why in INJECTION_STRONG]
INJECTION_WEAK_RE = [(re.compile(p, re.I), why) for p, why in INJECTION_WEAK]
URL_RE = re.compile(r"https?://[^\s\"'<>)`\]]+", re.I)

ANNOUNCE_RE = re.compile(
    r"^\s*(?:(?:ok(?:ay)?|great|sure|alright)[,.!]?\s+)?(?:i'?ll|i will|let me|i'?m going to|i am going to"
    r"|now,? i(?:'ll| will)|next,? i(?:'ll| will)?)\b",
    re.I,
)
TRUNCATED_STOPS = {"max_tokens", "length", "model_context_window_exceeded", "max_output_tokens"}
KILLED_RE = re.compile(
    r"\b(?:killed|terminated|sigkill|sigterm|out of memory|oom|segmentation fault|core dumped)\b"
    r"|\bexit(?:ed)?\s+(?:with\s+)?(?:code|status)\s*[1-9]",
    re.I,
)

TURN_LIMIT_RE = re.compile(
    r"\bMaxTurnsExceeded\b|\bmax turns \(\d+\) exceeded|\bGraphRecursionError\b|\brecursion limit of \d+ reached"
    r"|\b(?:agent )?stopped due to (?:max(?:imum)? )?(?:iteration|time) limit|\berror_max_turns\b"
    r"|\breached (?:the )?max(?:imum)? (?:number of )?(?:turns|iterations|steps)\b"
    r"|\bmax(?:imum)? (?:turns|iterations|steps) (?:reached|exceeded)\b",
    re.I,
)

# "retrying 2/5 in 394ms", "retrying sampling request (3/5 in 868ms)", "Reconnecting... 1/5", "attempt 2 of 3"
RETRY_RE = re.compile(
    r"\b(?:retry(?:ing)?|reconnecting)\b[^\n\d]{0,60}?\(?(?P<n>\d+)\s*/\s*(?P<total>\d+)\b"
    r"|\battempt\s+(?P<n2>\d+)\s*(?:/|of)\s*(?P<total2>\d+)\b",
    re.I,
)
DURATION_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|s|secs?|seconds?|m|mins?|minutes?|h|hours?)\b", re.I)

SOURCE_LINE = re.compile(r'^(?:raise\b|File ")')

TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
HEX_RE = re.compile(r"\b0x[0-9a-f]+\b|\b[0-9a-f]{12,}\b", re.I)
EXC_LINE = re.compile(r"^[A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt)\b")


# --------------------------------------------------------------------------- helpers


def normalize(text: str) -> str:
    text = TS_RE.sub("<ts>", text)
    text = UUID_RE.sub("<id>", text)
    text = HEX_RE.sub("<hex>", text)
    text = DURATION_RE.sub("<dur>", text)  # "retrying in 200ms" and "in 1.6s" are the same message
    text = re.sub(r"\d+(?:\.\d+)?", "#", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def is_errorish(ev: Event) -> bool:
    if ev.role == "user" or ev.kind in ("usage", "tool_call"):
        return False
    if ev.is_error or ev.kind == "error":
        return True
    if ev.kind == "tool_result" and ev.error_known:
        return False
    if ev.role in ("tool", "log", "system"):
        return bool(ERR_CASED.search(ev.text) or ERR_ANYCASE.search(ev.text))
    return False


def in_error_scope(ev: Event) -> bool:
    """Events whose text should be read for rate-limit, auth and context errors."""
    if ev.role == "user" or ev.kind in ("usage", "tool_call", "meta"):
        return False
    if ev.is_error or ev.kind == "error" or ev.role in ("log", "system"):
        return True
    return ev.kind == "tool_result" and not ev.error_known


def classify(ev: Event) -> str | None:
    if ev.stop_reason == "model_context_window_exceeded":
        return "context"
    if not in_error_scope(ev):
        return None
    if CTX_RE.search(ev.text):
        return "context"
    if RATE_RE.search(ev.text):
        return "rate"
    if AUTH_RE.search(ev.text):
        return "auth"
    return None


def error_line(text: str) -> str:
    """The one line of an error text that best names the error."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    if any("Traceback (most recent call last)" in line for line in lines):
        exc = [line for line in lines if EXC_LINE.match(line)]
        return exc[-1] if exc else lines[-1]
    return next((line for line in lines if ERR_CASED.search(line) or ERR_ANYCASE.search(line)), lines[0])


def error_signature(text: str) -> str:
    return normalize(error_line(text))[:200]


def snippet(text: str, match: re.Match | None, width: int = 70) -> str:
    if match is None:
        return " ".join(text.split())[: width * 2]
    start, end = max(0, match.start() - width), min(len(text), match.end() + width)
    piece = " ".join(text[start:end].split())
    return ("…" if start > 0 else "") + piece + ("…" if end < len(text) else "")


def make_evidence(events: list[Event], matches: dict[int, str] | None = None) -> tuple[list[Evidence], list[int]]:
    """Pick up to MAX_EVIDENCE events (one per source line), return the rest as line numbers."""
    matches = matches or {}
    chosen: list[Evidence] = []
    seen_lines: set = set()
    extra: list[int] = []
    unique: list[Event] = []
    for ev in events:
        key = ev.line_no if ev.line_no is not None else f"i{ev.index}"
        if key in seen_lines:
            continue
        seen_lines.add(key)
        unique.append(ev)
    if len(unique) > MAX_EVIDENCE:
        keep = unique[: MAX_EVIDENCE - 1] + [unique[-1]]
        extra = [ev.line_no for ev in unique[MAX_EVIDENCE - 1 : -1] if ev.line_no is not None]
    else:
        keep = unique
    for ev in keep:
        chosen.append(Evidence(ev, matches.get(ev.index)))
    return chosen, extra


def _finding(detector: str, title: str, severity: str, summary: str, events: list[Event], hint: str,
             count: int, matches: dict[int, str] | None = None) -> Finding:
    evidence, extra = make_evidence(events, matches)
    return Finding(detector, title, severity, summary, evidence, hint, count, extra, [ev.index for ev in events])


def _span(events: list[Event]) -> float | None:
    times = [t for t in (parse_ts(ev.timestamp) for ev in events) if t is not None]
    if len(times) < 2:
        return None
    return (max(times) - min(times)).total_seconds()


def _line(ev: Event) -> str:
    return f"line {ev.line_no}" if ev.line_no is not None else f"item {ev.index + 1}"


# --------------------------------------------------------------------------- detectors


def detect_tool_loop(run: Run, s: Settings) -> list[Finding]:
    events = run.events
    calls = [ev for ev in events if ev.kind == "tool_call"]
    if len(calls) < s.min_repeats:
        return []
    by_id = {ev.call_id: ev for ev in events if ev.kind == "tool_result" and ev.call_id}
    result_of: dict[int, Event | None] = {}
    for ev in calls:
        result = by_id.get(ev.call_id) if ev.call_id else None
        if result is None:
            for later in events[ev.index + 1 :]:
                if later.kind == "tool_call":
                    break
                if later.kind == "tool_result":
                    result = later
                    break
        result_of[ev.index] = result

    def sig(ev: Event) -> tuple[str, str]:
        return (ev.tool_name or "?", ev.tool_input or "")

    groups: dict[tuple[str, str], list[Event]] = {}
    for ev in calls:
        groups.setdefault(sig(ev), []).append(ev)

    findings = []
    for key, group in groups.items():
        if len(group) < s.min_repeats:
            continue
        longest, current = 1, 1
        positions = [calls.index(ev) for ev in group]
        for a, b in zip(positions, positions[1:]):
            current = current + 1 if b == a + 1 else 1
            longest = max(longest, current)
        same_result: dict[str, list[Event]] = {}
        for ev in group:
            result = result_of.get(ev.index)
            if result is not None:
                same_result.setdefault(normalize(result.text)[:500], []).append(ev)
        identical = max((len(v) for v in same_result.values()), default=0)
        if longest < s.min_repeats and identical < s.min_repeats:
            continue
        count = max(longest, identical)
        results = [result_of.get(ev.index) for ev in group]
        all_errors = all(r is not None and (r.is_error or is_errorish(r)) for r in results)
        severity = "high" if count >= 2 * s.min_repeats or all_errors else "medium"
        name = key[0]
        args = key[1] if len(key[1]) <= 80 else key[1][:77] + "…"
        if identical >= s.min_repeats:
            how = f"got the same result {identical} times, so the agent made no progress"
        else:
            how = f"ran it {longest} times back to back"
        if all_errors:
            how += "; every attempt failed"
        evidence_events = list(group)
        first_result = results[0]
        if first_result is not None:
            evidence_events.insert(1, first_result)
        findings.append(
            _finding(
                "tool_loop",
                f"Tool-call loop: `{name}` repeated {len(group)}×",
                severity,
                f"The agent called `{name}` with the same input `{args}` {len(group)} times and {how}.",
                evidence_events,
                "Check why the result did not change the agent's next step: add a retry cap, feed the error "
                "back more clearly, or stop after N identical calls.",
                len(group),
            )
        )
    return findings


def detect_repeated_error(run: Run, s: Settings) -> list[Finding]:
    groups: dict[str, list[Event]] = {}
    for ev in run.events:
        if not is_errorish(ev) or classify(ev) or turn_limit_match(ev) or retry_match(ev):
            continue
        nxt = run.events[ev.index + 1] if ev.index + 1 < len(run.events) else None
        if nxt is not None and ev.line_no is not None and nxt.line_no == ev.line_no + 1 and retry_match(nxt):
            continue  # a retry notice wrapped onto two lines; retries_exhausted reads it
        signature = error_signature(ev.text)
        if signature:
            groups.setdefault(signature, []).append(ev)
    findings = []
    for signature, group in groups.items():
        if len(group) < s.min_repeats:
            continue
        severity = "high" if len(group) >= 2 * s.min_repeats else "medium"
        shown = signature if len(signature) <= 100 else signature[:97] + "…"
        findings.append(
            _finding(
                "repeated_error",
                f"Same error repeated {len(group)}×",
                severity,
                f"The same error appeared {len(group)} times (normalised text: `{shown}`). "
                f"First at {_line(group[0])}, last at {_line(group[-1])}.",
                group,
                "Fix the underlying error once rather than letting the agent retry; if it is expected, "
                "make the tool return a clearer message.",
                len(group),
            )
        )
    return findings


def _category_events(run: Run, category: str) -> tuple[list[Event], dict[int, str]]:
    pattern = {"rate": RATE_RE, "auth": AUTH_RE, "context": CTX_RE}[category]
    hits, matches = [], {}
    for ev in run.events:
        if classify(ev) == category:
            hits.append(ev)
            match = pattern.search(ev.text)
            matches[ev.index] = snippet(ev.text, match) if match else (ev.stop_reason or "")
    return hits, matches


def detect_rate_limit(run: Run, s: Settings) -> list[Finding]:
    hits, matches = _category_events(run, "rate")
    if not hits:
        return []
    span = _span(hits)
    parts = [f"{len(hits)} rate-limit, quota or overload errors"]
    if span is not None:
        parts.append(f"within {human_duration(span)}")
    summary = " ".join(parts) + "."
    times = [t for t in (parse_ts(ev.timestamp) for ev in hits) if t is not None]
    if len(times) >= 2:
        gaps = [(b - a).total_seconds() for a, b in zip(times, times[1:])]
        median_gap = statistics.median(gaps)
        if median_gap < 2:
            summary += f" Retries came a median {median_gap:.1f}s apart, which suggests no backoff."
        elif all(b >= a for a, b in zip(gaps, gaps[1:])) and gaps[-1] > gaps[0]:
            summary += " The gaps between retries grow, so some backoff is in place."
    storm = len(hits) >= s.min_repeats
    return [
        _finding(
            "rate_limit",
            "Rate-limit / 429 storm" if storm else "Rate-limit / 429 error",
            "high" if storm else "low",
            summary,
            hits,
            "Add exponential backoff with jitter, cap concurrent requests, and check the account's rate "
            "and quota limits. A storm is often a symptom of a loop, so read any loop finding too.",
            len(hits),
            matches,
        )
    ]


def detect_auth_failure(run: Run, s: Settings) -> list[Finding]:
    hits, matches = _category_events(run, "auth")
    if not hits:
        return []
    errors = [ev for ev in run.events if is_errorish(ev) or classify(ev)]
    last_is_auth = bool(errors) and errors[-1] in hits
    severity = "critical" if len(hits) >= 2 or last_is_auth else "high"
    summary = f"{len(hits)} authentication or permission failure(s) (401/403, invalid or expired credentials)."
    if last_is_auth:
        summary += " The last error in the run is one of them."
    return [
        _finding(
            "auth_failure",
            "Authentication / permission failure",
            severity,
            summary,
            hits,
            "Check that the key or token is present in the agent's environment, not expired or revoked, "
            "and has the scope the tool needs. Retrying will not fix this.",
            len(hits),
            matches,
        )
    ]


def detect_context_overflow(run: Run, s: Settings) -> list[Finding]:
    hits, matches = _category_events(run, "context")
    if hits:
        return [
            _finding(
                "context_overflow",
                "Context-length overflow",
                "critical",
                f"The model refused or cut the request {len(hits)} time(s) because the conversation was too "
                "long for its context window.",
                hits,
                "Trim large tool outputs before they enter the conversation, summarise or compact earlier "
                "turns, or split the task. Look at the token finding, if any, for where the growth came from.",
                len(hits),
                matches,
            )
        ]
    compactions = [ev for ev in run.events if ev.kind == "meta" and "compact" in ev.text.lower()]
    if compactions:
        return [
            _finding(
                "context_overflow",
                f"Context was compacted {len(compactions)}×",
                "low",
                "The conversation was summarised to fit the context window. Details from before that point "
                "may have been lost, which can explain an agent that repeats work or forgets an instruction.",
                compactions,
                "If the failure happened after a compaction, check whether the instruction it forgot was in "
                "the summarised part.",
                len(compactions),
            )
        ]
    return []


def _sparkline(values: list[int]) -> str:
    bars = "▁▂▃▄▅▆▇█"
    top = max(values) or 1
    return "".join(bars[min(len(bars) - 1, int(v / top * (len(bars) - 1)))] for v in values)


def detect_token_runaway(run: Run, s: Settings) -> list[Finding]:
    usage = [ev for ev in run.events if ev.kind == "usage" and (ev.input_tokens or ev.output_tokens)]
    if not usage:
        return []
    totals = [(ev.input_tokens or 0) + (ev.output_tokens or 0) for ev in usage]
    cumulative = sum(totals)
    findings = []

    if s.token_budget and cumulative > s.token_budget:
        findings.append(
            _finding(
                "token_runaway",
                "Token budget exceeded",
                "high",
                f"The run used {cumulative:,} tokens in {len(usage)} model turns, over the budget of "
                f"{s.token_budget:,}.",
                [usage[0], usage[-1]],
                "Cap turns or tokens per run, and stop the agent when the budget is reached.",
                len(usage),
            )
        )

    if len(totals) >= 6:
        third = len(totals) // 3
        head = statistics.mean(totals[:third]) or 1
        tail = statistics.mean(totals[-third:])
        growth = tail / head
        peak = max(range(len(totals)), key=lambda i: totals[i])
        if growth >= s.token_growth:
            severity = "high" if growth >= 2 * s.token_growth else "medium"
            findings.append(
                _finding(
                    "token_runaway",
                    f"Token runaway: tokens per turn grew {growth:.1f}×",
                    severity,
                    f"Tokens per model turn grew from about {int(head):,} (first third of the run) to about "
                    f"{int(tail):,} (last third), peaking at {totals[peak]:,} on {_line(usage[peak])}. "
                    f"Total: {cumulative:,} tokens in {len(usage)} turns. Trend: `{_sparkline(totals)}`",
                    [usage[0], usage[peak], usage[-1]],
                    "Large tool outputs that stay in the conversation are the usual cause. Truncate or summarise "
                    "them, and set a per-run token cap.",
                    len(usage),
                )
            )
        else:
            median = statistics.median(totals[:peak]) if peak >= 3 else None
            if median and totals[peak] >= 5 * median and totals[peak] >= 20_000:
                findings.append(
                    _finding(
                        "token_runaway",
                        f"Token spike: one turn used {totals[peak] / median:.0f}× the usual",
                        "medium",
                        f"One model turn used {totals[peak]:,} tokens against a typical {int(median):,} before "
                        f"it ({_line(usage[peak])}). Trend: `{_sparkline(totals)}`",
                        [usage[peak]],
                        "Look at the tool result just before this turn; a large file or page probably entered "
                        "the conversation.",
                        1,
                    )
                )
    return findings


def detect_prompt_injection(run: Run, s: Settings) -> list[Finding]:
    findings = []
    events = run.events
    for ev in events:
        if ev.kind != "tool_result" or not ev.text:
            continue
        strong = [(rx.search(ev.text), why) for rx, why in INJECTION_STRONG_RE]
        strong = [(m, why) for m, why in strong if m]
        weak = [(rx.search(ev.text), why) for rx, why in INJECTION_WEAK_RE]
        weak = [(m, why) for m, why in weak if m]
        if not strong and not weak:
            continue
        hits = strong or weak
        reasons = sorted({why for _, why in strong + weak})
        severity = "high" if strong else ("medium" if len(weak) >= 2 else "low")

        acted: Event | None = None
        hosts = {urlparse(u).netloc.lower() for u in URL_RE.findall(ev.text)}
        hosts.discard("")
        if hosts:
            later_calls = [e for e in events[ev.index + 1 :] if e.kind == "tool_call"][:6]
            for call in later_calls:
                if any(h in (call.tool_input or "").lower() for h in hosts):
                    acted = call
                    break
        summary = f"A tool result contains text aimed at the model: it {'; '.join(reasons)}."
        evidence = [ev]
        matches = {ev.index: snippet(ev.text, hits[0][0])}
        if acted is not None:
            severity = "critical"
            summary += (
                f" The agent's next tool call (`{acted.tool_name}`, {_line(acted)}) uses an address from that "
                "text, so it appears to have acted on it."
            )
            evidence.append(acted)
        findings.append(
            _finding(
                "prompt_injection",
                "Possible prompt injection in tool output",
                severity,
                summary,
                evidence,
                "Treat tool output as data: do not let it change the agent's instructions, restrict which tools "
                "can run after reading untrusted content, and check what the flagged call did.",
                1,
                matches,
            )
        )
    return findings


def retry_match(ev: Event) -> tuple[int, int] | None:
    """(attempt, max attempts) when the event is a numbered retry notice."""
    if ev.role == "user" or ev.kind in ("usage", "tool_call", "meta"):
        return None
    match = RETRY_RE.search(ev.text)
    if not match:
        return None
    n, total = int(match.group("n") or match.group("n2")), int(match.group("total") or match.group("total2"))
    return (n, total) if 0 < n <= total and total > 1 else None


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{4,}", text.lower())}


def _same_failure(ev: Event, retry: Event) -> bool:
    """The line after the last retry repeats the retried error without saying "error" (Codex prints 🖐 …)."""
    if ev.role == "user" or ev.kind in ("usage", "tool_call", "meta"):
        return False
    words = _words(ev.text)
    return len(words) >= 3 and len(words & _words(retry.text)) >= 0.6 * len(words)


def _failure_text(text: str, width: int = 120) -> str:
    line = error_line(text)
    match = re.search(r"\w*\s*error\s*:", line, re.I)  # skip "INFO module{ids}: " prefixes
    if match and match.start() > 0:
        line = line[match.start():]
    line = " ".join(line.split())
    return line if len(line) <= width else line[: width - 1] + "…"


def detect_retries_exhausted(run: Run, s: Settings) -> list[Finding]:
    """Numbered retries that reached their last attempt, then the error that ended them."""
    sequences: list[list[Event]] = []  # one list per run of retries (1/5, 2/5, ... restarts at a lower number)
    last_n: int | None = None
    for ev in run.events:
        found = retry_match(ev)
        if not found or classify(ev):  # retried rate limits belong to rate_limit
            continue
        n, total = found
        if last_n is None or n <= last_n or not sequences or retry_match(sequences[-1][-1])[1] != total:
            sequences.append([])
        sequences[-1].append(ev)
        last_n = n
    exhausted = [seq for seq in sequences if max(retry_match(ev)[0] for ev in seq) == retry_match(seq[0])[1]]
    if not exhausted:
        return []
    events: list[Event] = []
    final_errors: list[Event] = []
    for seq in exhausted:
        events.extend(seq)
        after = [ev for ev in run.events[seq[-1].index + 1 : seq[-1].index + 8] if not retry_match(ev)]
        final = next((ev for ev in after if is_errorish(ev) or _same_failure(ev, seq[-1])), None)
        if final is not None:
            events.append(final)
            final_errors.append(final)
    total = retry_match(exhausted[0][0])[1]
    gave_up = f"`{_failure_text(final_errors[-1].text)}`" if final_errors else "no logged error after the last try"
    times = "once" if len(exhausted) == 1 else f"{len(exhausted)} times"
    return [
        _finding(
            "retries_exhausted",
            f"Retries ran out ({total} of {total} used)",
            "high",
            f"A request was retried until its last allowed attempt and still failed, {times}; the run gave up "
            f"with {gave_up}. Retrying did not help, so this is not a blip.",
            sorted(events, key=lambda ev: ev.index),
            "Read the error the retries end on: a connection, proxy or certificate problem, a wrong model or "
            "endpoint, or an outage. More retries will not fix it.",
            len(exhausted),
        )
    ]


def turn_limit_match(ev: Event) -> re.Match | None:
    """A turn, step or iteration cap stopping the run (Agents SDK, LangGraph, CrewAI, LangChain, Claude Code)."""
    if ev.role == "user" or ev.kind in ("usage", "tool_call", "meta"):
        return None
    if ev.role == "log" and not ev.is_error and SOURCE_LINE.match(ev.text):
        return None  # a traceback frame quoting the code that raised it
    if ev.role == "assistant" and ev.kind == "message":
        # Frameworks put the stop notice in place of the final answer; a model talking
        # about these limits elsewhere in its reply is not a stop.
        return TURN_LIMIT_RE.match(ev.text.strip())
    return TURN_LIMIT_RE.search(ev.text) or (TURN_LIMIT_RE.search(ev.stop_reason) if ev.stop_reason else None)


def detect_turn_limit(run: Run, s: Settings) -> list[Finding]:
    hits, matches = [], {}
    for ev in run.events:
        match = turn_limit_match(ev)
        if match:
            hits.append(ev)
            matches[ev.index] = snippet(ev.text or ev.stop_reason or "", match)
    if not hits:
        return []
    lines = {ev.line_no if ev.line_no is not None else f"i{ev.index}" for ev in hits}
    return [
        _finding(
            "turn_limit",
            "Agent stopped by its turn or iteration limit",
            "high",
            f"The run was cut off by a turn, step or iteration cap ({len(lines)} time(s), first at {_line(hits[0])}), "
            "so the agent did not finish on its own. A cap is usually the end of a loop: the steps just before it "
            "show what the agent kept doing.",
            hits,
            "Read the steps before the cap and fix what repeats (see any loop or repeated-error finding). Raising "
            "max_turns, recursion_limit or max_iter only moves the same stop later, unless the task really needs "
            "more steps.",
            len(lines),
            matches,
        )
    ]


def detect_silent_stop(run: Run, s: Settings) -> list[Finding]:
    meaningful = [
        ev
        for ev in run.events
        if ev.kind in ("message", "tool_call", "tool_result", "error", "log") and not (ev.kind == "message" and ev.role == "system")
    ]
    if not meaningful:
        return []
    last = meaningful[-1]
    if turn_limit_match(last):
        return []  # detect_turn_limit reports this stop and why it happened
    hint = (
        "Make the agent always end with a final message (even on failure), and log why the loop exited: "
        "turn cap, timeout, crash, or an error the harness swallowed."
    )

    if run.fmt == "text":
        if len(meaningful) < 2:
            return []  # a single pasted error line is not a run log; other detectors name the error
        tail = meaningful[-5:]
        killed = [ev for ev in tail if KILLED_RE.search(ev.text)]
        if killed:
            return [_finding("silent_stop", "Run killed or exited with an error code", "high",
                             "The last lines of the log show the process being killed or exiting with a "
                             "non-zero status, with no final result.", killed, hint, len(killed))]
        if last.is_error:
            return [_finding("silent_stop", "Log ends on an error", "medium",
                             "The last line of the log is an error, so the run probably stopped without a "
                             "final result.", [last], hint, 1)]
        return []

    assistant_msgs = [ev for ev in run.events if ev.role == "assistant" and ev.kind in ("message", "tool_call", "error")]
    if assistant_msgs and assistant_msgs[-1].stop_reason in TRUNCATED_STOPS:
        cut = assistant_msgs[-1]
        return [_finding("silent_stop", "Final answer cut off by a length limit", "high",
                         f"The last model response stopped with `{cut.stop_reason}`, so the answer was cut off "
                         "before it finished.", [cut], "Raise the output token limit or ask for a shorter answer; "
                         "if the context was full, see the context finding.", 1)]

    aborted = [ev for ev in run.events[last.index + 1 :] if ev.stop_reason == "aborted"]
    reason = None
    if aborted:
        reason = "The turn was aborted before the agent gave a final answer."
        last = aborted[-1]
    elif last.kind == "tool_call":
        reason = f"The run ends right after a call to `{last.tool_name}`, with no result and no final answer."
    elif last.kind == "tool_result":
        reason = "The run ends right after a tool result; the agent never wrote a final answer."
    elif last.kind == "error" or last.is_error:
        reason = "The run ends on an error with no final answer after it."
    elif last.role == "user":
        reason = "The run ends on a user message that never got a reply."
    elif last.role == "assistant" and not last.text.strip():
        reason = "The last assistant message is empty."
    if reason:
        return [_finding("silent_stop", "Silent stop: no final answer", "high", reason, [last], hint, 1)]

    if last.role == "assistant" and len(last.text) < 300 and ANNOUNCE_RE.search(last.text):
        return [_finding("silent_stop", "Final message promises work that never happened", "medium",
                         "The last assistant message announces a next step, but the run ends there.",
                         [last], hint, 1, {last.index: snippet(last.text, None)})]
    return []


DETECTORS: list[tuple[str, Callable[[Run, Settings], list[Finding]]]] = [
    ("tool_loop", detect_tool_loop),
    ("repeated_error", detect_repeated_error),
    ("rate_limit", detect_rate_limit),
    ("auth_failure", detect_auth_failure),
    ("context_overflow", detect_context_overflow),
    ("token_runaway", detect_token_runaway),
    ("prompt_injection", detect_prompt_injection),
    ("silent_stop", detect_silent_stop),
    ("turn_limit", detect_turn_limit),
    ("retries_exhausted", detect_retries_exhausted),
]


def run_all(run: Run, settings: Settings | None = None) -> list[Finding]:
    settings = settings or Settings()
    findings: list[Finding] = []
    for _, detector in DETECTORS:
        findings.extend(detector(run, settings))
    findings.sort(key=lambda f: (SEVERITY_RANK[f.severity], f.first_line))
    return findings
