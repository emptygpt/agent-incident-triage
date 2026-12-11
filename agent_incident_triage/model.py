"""Plain data types shared by the parsers, detectors and report."""

from __future__ import annotations

from dataclasses import dataclass, field

SEVERITIES = ("critical", "high", "medium", "low")
SEVERITY_RANK = {name: rank for rank, name in enumerate(SEVERITIES)}


@dataclass
class Event:
    """One normalised thing that happened in a run.

    A single source line can produce several events (for example an
    assistant message that holds text and two tool calls).
    """

    index: int
    line_no: int | None  # 1-based line in the source file, None if unknown
    raw: str  # the exact source line this event came from
    role: str  # user | assistant | tool | system | log
    kind: str  # message | tool_call | tool_result | error | usage | meta | log
    text: str = ""
    timestamp: str | None = None
    tool_name: str | None = None
    tool_input: str | None = None
    call_id: str | None = None
    is_error: bool = False
    error_known: bool = False  # True when the log format reports success/failure itself
    input_tokens: int | None = None
    output_tokens: int | None = None
    stop_reason: str | None = None
    message_id: str | None = None


@dataclass
class Evidence:
    event: Event
    match: str | None = None  # the part of the line that triggered the detector


@dataclass
class Finding:
    detector: str
    title: str
    severity: str
    summary: str
    evidence: list[Evidence]
    hint: str = ""
    count: int = 0
    extra_lines: list[int] = field(default_factory=list)
    related: list[int] = field(default_factory=list)  # indexes of every event behind the finding

    @property
    def first_line(self) -> int:
        lines = [e.event.line_no for e in self.evidence if e.event.line_no is not None]
        return min(lines) if lines else 0


@dataclass
class Run:
    source: str
    fmt: str
    events: list[Event]
    total_lines: int = 0
    skipped_lines: list[int] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
