"""Turn a log file into a list of normalised events.

Supported inputs (auto-detected):

* ``claude-code``  Claude Code session transcripts (JSONL)
* ``codex``        Codex CLI rollout files (JSONL, new and older layouts)
* ``openai``       OpenAI-style chat logs: one message, one ``{"messages": [...]}``
                   conversation, one API response (``choices``/``usage``) or one
                   API error per line; a JSON array of messages also works
* ``text``         plain text logs, one entry per line
* ``langsmith``    LangChain / LangGraph runs exported from LangSmith (JSON or JSONL)
* ``openai-agents`` OpenAI Agents SDK traces and spans (JSON or JSONL)
* ``crewai``       CrewAI ``output_log_file`` logs (``.txt`` or ``.json``)
* ``langchain-callbacks`` LangChain / LangGraph callback events (``on_tool_start`` ...), one per line

The last four live in ``frameworks.py``.
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any, Iterable

from . import frameworks
from .model import Event, Run

FORMATS = ("claude-code", "codex", "openai", "text") + frameworks.FORMATS

CODEX_OUTER_TYPES = {"session_meta", "response_item", "event_msg", "turn_context", "compacted"}
CODEX_ITEM_TYPES = {
    "function_call",
    "function_call_output",
    "custom_tool_call",
    "custom_tool_call_output",
    "local_shell_call",
    "reasoning",
}
CLAUDE_TYPES = {"user", "assistant", "system", "summary"}


# --------------------------------------------------------------------------- input


def read_text(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read()


def load(path: str, fmt: str = "auto") -> Run:
    return parse_text(read_text(path), source=path, fmt=fmt)


def parse_text(text: str, source: str = "<input>", fmt: str = "auto") -> Run:
    lines = text.splitlines()
    doc = _try_json_document(text)
    array = doc if isinstance(doc, list) and doc and all(isinstance(item, dict) for item in doc) else None
    doc_fmt = frameworks.document_format(doc) if doc is not None else None
    records = None
    if fmt == "auto":
        if doc_fmt:
            fmt = doc_fmt
        else:
            records = _pasted_records(text, lines, array)
            if records is not None:
                fmt = records[0]
            else:
                fmt = "openai" if array is not None else detect_format(lines)
    if fmt not in FORMATS:
        raise ValueError(f"unknown format {fmt!r}; choose one of {', '.join(FORMATS)}")

    builder = _Builder()
    run = Run(source=source, fmt=fmt, events=builder.events, total_lines=len(lines))

    if fmt in frameworks.FORMATS:
        _parse_framework(builder, run, fmt, text, lines, doc)
        return run

    if array is not None and fmt == "openai":
        for position, item in enumerate(array, start=1):
            if isinstance(item, dict):
                builder.line_no = None
                builder.raw = json.dumps(item, ensure_ascii=False)
                builder.ts = _first(item, "timestamp", "created_at", "time")
                _parse_openai_obj(builder, item)
        run.notes.append("Input was a JSON array, so evidence shows items, not file line numbers.")
        return run

    if fmt == "text":
        _parse_text_lines(builder, lines)
        return run

    parser = {"claude-code": _ClaudeParser, "codex": _CodexParser, "openai": _OpenAIParser}[fmt]()
    if records is not None:
        for line_no, obj in records[1]:
            builder.line_no = line_no
            builder.raw = json.dumps(obj, ensure_ascii=False)
            builder.ts = _first(obj, "timestamp", "created_at", "time")
            parser.parse(builder, obj)
        run.notes.append(
            "Input was pasted records (pretty-printed JSON or a JSON array), not one record per line; "
            "evidence shows each record on one line"
            + (", with the line it starts on." if records[1][0][0] is not None else ", numbered as items.")
        )
        if getattr(parser, "finish", None):
            parser.finish(builder)
        return run
    for line_no, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            run.skipped_lines.append(line_no)
            continue
        if not isinstance(obj, dict):
            run.skipped_lines.append(line_no)
            continue
        builder.line_no = line_no
        builder.raw = line
        builder.ts = _first(obj, "timestamp", "created_at", "time")
        parser.parse(builder, obj)
    if getattr(parser, "finish", None):
        parser.finish(builder)
    return run


def _parse_framework(builder: "_Builder", run: Run, fmt: str, text: str, lines: list[str], doc: Any) -> None:
    if doc is not None and (isinstance(doc, list) or frameworks.document_format(doc) == fmt or len(lines) > 1):
        items = frameworks.document_items(fmt, doc, text)
        if not any(item.line_no for item in items):
            run.notes.append("Input was one JSON document, so evidence shows items, not file line numbers.")
    elif fmt == "crewai" and frameworks.looks_like_crewai_text(lines):
        items = frameworks.parse_crewai_text(lines)
    else:
        items = []
        for line_no, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                run.skipped_lines.append(line_no)
                continue
            if not isinstance(obj, dict):
                run.skipped_lines.append(line_no)
                continue
            for record in frameworks.expand(fmt, obj):
                items.append(frameworks.Item(record, line_no, line))
    frameworks.PARSERS[fmt](builder, items, run)


def detect_format(lines: list[str]) -> str:
    sample = [line for line in lines if line.strip()][:200]
    if not sample:
        return "text"
    if frameworks.looks_like_crewai_text(sample):
        return "crewai"
    objects: list[dict] = []
    for line in sample:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            objects.append(obj)
    if len(objects) < 0.6 * len(sample):
        return "text"

    scores = {name: 0 for name in FORMATS if name != "text"}
    for obj in objects:
        kind = obj.get("type")
        framework = frameworks.classify_object(obj)
        if framework:
            scores[framework] += 1
        elif kind in CLAUDE_TYPES and (
            "message" in obj or "sessionId" in obj or "uuid" in obj or "parentUuid" in obj
        ):
            scores["claude-code"] += 1
        elif kind in CODEX_OUTER_TYPES and "payload" in obj:
            scores["codex"] += 1
        elif kind in CODEX_ITEM_TYPES:
            scores["codex"] += 1
        elif kind == "message" and isinstance(obj.get("content"), list) and any(
            isinstance(b, dict) and b.get("type") in ("input_text", "output_text")
            for b in obj["content"]
        ):
            scores["codex"] += 1
        elif "role" in obj or "messages" in obj or "choices" in obj or isinstance(obj.get("error"), dict):
            scores["openai"] += 1
    best = max(scores, key=lambda name: scores[name])
    return best if scores[best] > 0 else "text"


# --------------------------------------------------------------------------- helpers


class _Builder:
    def __init__(self) -> None:
        self.events: list[Event] = []
        self.line_no: int | None = None
        self.raw: str = ""
        self.ts: str | None = None

    def add(self, role: str, kind: str, **fields: Any) -> Event:
        fields.setdefault("timestamp", self.ts)
        event = Event(index=len(self.events), line_no=self.line_no, raw=self.raw, role=role, kind=kind, **fields)
        self.events.append(event)
        return event


def _first(obj: dict, *keys: str) -> Any:
    for key in keys:
        value = obj.get(key)
        if value not in (None, ""):
            return str(value)
    return None


RECORD_START = re.compile(r"(?m)^[ \t]*\{")


def _pasted_records(text: str, lines: list[str], array: list | None) -> tuple[str, list[tuple[int | None, dict]]] | None:
    """Claude Code or Codex records pasted the way people paste them into bug reports.

    Either pretty-printed (one record over many lines, often with notes between
    records) or wrapped in a JSON array. Returns the format and (start line, record)
    pairs, or None when the input is something else.
    """
    if array is not None:
        found: list[tuple[int | None, dict]] = [(None, item) for item in array]
    else:
        if detect_format(lines) != "text":
            return None
        decoder, found, pos = json.JSONDecoder(), [], 0
        for match in RECORD_START.finditer(text):
            start = match.end() - 1
            if start < pos:
                continue
            try:
                obj, end = decoder.raw_decode(text, start)
            except ValueError:
                continue
            if isinstance(obj, dict) and "\n" in text[start:end]:
                found.append((text.count("\n", 0, start) + 1, obj))
                pos = end
        if not found:
            return None
    fmt = detect_format([json.dumps(obj) for _, obj in found])
    allowed = ("claude-code", "codex") if array is not None else ("claude-code", "codex", "openai")
    return (fmt, found) if fmt in allowed else None


def _try_json_document(text: str) -> Any:
    """The whole input as one JSON array or object, or None (JSONL and text return None)."""
    stripped = text.strip()
    if not stripped.startswith(("[", "{")):
        return None
    try:
        value = json.loads(stripped)
    except ValueError:
        return None
    return value if isinstance(value, (list, dict)) else None


def content_to_text(content: Any) -> str:
    """Flatten the many shapes a message's content can take into plain text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        for key in ("text", "content", "output", "message"):
            if key in content:
                return content_to_text(content[key])
        return json.dumps(content, ensure_ascii=False)
    if isinstance(content, list):
        return "\n".join(part for part in (content_to_text(item) for item in content) if part)
    return str(content)


def canonical_input(value: Any) -> str:
    """Stable text for a tool call's arguments, so identical calls compare equal."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return " ".join(value.split())
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False)
    except TypeError:
        return str(value)


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _sum_ints(*values: Any) -> int | None:
    numbers = [n for n in (_int(v) for v in values) if n is not None]
    return sum(numbers) if numbers else None


def _max_int(a: int | None, b: int | None) -> int | None:
    return b if a is None else a if b is None else max(a, b)


# --------------------------------------------------------------------------- Claude Code


class _ClaudeParser:
    def __init__(self) -> None:
        self.seen_usage: dict[str, Event] = {}

    def parse(self, b: _Builder, obj: dict) -> None:
        kind = obj.get("type")
        if kind == "summary":
            b.add("system", "meta", text=f"summary: {obj.get('summary', '')}")
            return
        if kind == "system":
            text = content_to_text(obj.get("content")) or str(obj.get("subtype") or "system")
            if obj.get("subtype") == "compact_boundary":
                text = "context compacted (compact_boundary)"
            is_err = str(obj.get("level", "")).lower() == "error"
            b.add("system", "error" if is_err else "meta", text=text, is_error=is_err)
            return

        message = obj.get("message")
        if not isinstance(message, dict):
            return
        role = message.get("role") or kind or "assistant"
        api_error = bool(obj.get("isApiErrorMessage"))
        content = message.get("content")
        message_id = message.get("id")
        made: list[Event] = []

        if isinstance(content, str):
            if content.strip():
                made.append(
                    b.add(
                        role,
                        "error" if api_error else "message",
                        text=content,
                        is_error=api_error,
                        message_id=message_id,
                    )
                )
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    made.append(
                        b.add(
                            role,
                            "error" if api_error else "message",
                            text=str(block.get("text", "")),
                            is_error=api_error,
                            message_id=message_id,
                        )
                    )
                elif btype == "tool_use":
                    made.append(
                        b.add(
                            "assistant",
                            "tool_call",
                            tool_name=str(block.get("name", "?")),
                            tool_input=canonical_input(block.get("input", {})),
                            call_id=block.get("id"),
                            message_id=message_id,
                        )
                    )
                elif btype == "tool_result":
                    made.append(
                        b.add(
                            "tool",
                            "tool_result",
                            text=content_to_text(block.get("content")),
                            call_id=block.get("tool_use_id"),
                            is_error=bool(block.get("is_error")),
                            error_known=True,
                        )
                    )

        usage = message.get("usage")
        if role == "assistant" and isinstance(usage, dict):
            key = message_id or f"line{b.line_no}"
            tin = _sum_ints(
                usage.get("input_tokens"),
                usage.get("cache_creation_input_tokens"),
                usage.get("cache_read_input_tokens"),
            )
            tout = _int(usage.get("output_tokens"))
            seen = self.seen_usage.get(key)
            if seen is None:
                self.seen_usage[key] = b.add("assistant", "usage", input_tokens=tin, output_tokens=tout,
                                             message_id=message_id)
            else:
                # Claude Code writes one line per content block while the reply streams, each with
                # the usage so far: the output count grows (8, 8, 310), so keep the largest.
                seen.input_tokens = _max_int(seen.input_tokens, tin)
                seen.output_tokens = _max_int(seen.output_tokens, tout)
        stop = message.get("stop_reason")
        if stop and made:
            made[-1].stop_reason = str(stop)


# --------------------------------------------------------------------------- Codex CLI


class _CodexParser:
    def __init__(self) -> None:
        self.pending: list[tuple[int | None, str, str | None, dict]] = []
        self.has_response_items = False
        self.last_total: tuple[int, int] | None = None

    def parse(self, b: _Builder, obj: dict) -> None:
        outer = obj.get("type")
        if outer in CODEX_OUTER_TYPES and isinstance(obj.get("payload"), dict):
            if outer == "response_item":
                self.has_response_items = True
            self.pending.append((b.line_no, b.raw, b.ts, obj))
        else:
            if obj.get("type") in CODEX_ITEM_TYPES or obj.get("type") == "message":
                self.has_response_items = True
            self.pending.append((b.line_no, b.raw, b.ts, obj))

    def finish(self, b: _Builder) -> None:
        for line_no, raw, ts, obj in self.pending:
            b.line_no, b.raw, b.ts = line_no, raw, ts
            outer = obj.get("type")
            if outer in CODEX_OUTER_TYPES and isinstance(obj.get("payload"), dict):
                payload = obj["payload"]
                if outer == "response_item":
                    self._item(b, payload)
                elif outer == "event_msg":
                    self._event(b, payload)
                elif outer == "compacted":
                    b.add("system", "meta", text="context compacted")
                elif outer == "session_meta":
                    b.add("system", "meta", text="session start")
            else:
                self._item(b, obj)

    def _item(self, b: _Builder, item: dict) -> None:
        kind = item.get("type")
        if kind == "message":
            role = item.get("role", "assistant")
            role = "system" if role in ("developer", "system") else role
            text = content_to_text(item.get("content"))
            if text.strip():
                b.add(role, "message", text=text)
        elif kind in ("function_call", "custom_tool_call"):
            args = item.get("arguments", item.get("input", ""))
            b.add(
                "assistant",
                "tool_call",
                tool_name=str(item.get("name", "?")),
                tool_input=canonical_input(args),
                call_id=item.get("call_id") or item.get("id"),
            )
        elif kind == "local_shell_call":
            action = item.get("action") or {}
            b.add(
                "assistant",
                "tool_call",
                tool_name="shell",
                tool_input=canonical_input(action.get("command", action)),
                call_id=item.get("call_id") or item.get("id"),
            )
        elif kind in ("function_call_output", "custom_tool_call_output"):
            text, is_err, known = _codex_output(item.get("output"))
            b.add(
                "tool",
                "tool_result",
                text=text,
                call_id=item.get("call_id"),
                is_error=is_err,
                error_known=known,
            )

    def _event(self, b: _Builder, payload: dict) -> None:
        kind = payload.get("type")
        if kind == "token_count":
            info = payload.get("info")
            if not isinstance(info, dict):
                return
            last = info.get("last_token_usage")
            total = info.get("total_token_usage")
            if isinstance(last, dict):
                tin, tout = _int(last.get("input_tokens")), _int(last.get("output_tokens"))
            elif isinstance(total, dict):
                now = (_int(total.get("input_tokens")) or 0, _int(total.get("output_tokens")) or 0)
                before = self.last_total or (0, 0)
                tin, tout = now[0] - before[0], now[1] - before[1]
            else:
                return
            if isinstance(total, dict):
                self.last_total = (_int(total.get("input_tokens")) or 0, _int(total.get("output_tokens")) or 0)
            b.add("assistant", "usage", input_tokens=tin, output_tokens=tout)
        elif kind in ("error", "stream_error"):
            b.add("system", "error", text=str(payload.get("message", kind)), is_error=True)
        elif kind == "turn_aborted":
            b.add("system", "meta", text=f"turn aborted: {payload.get('reason', '')}", stop_reason="aborted")
        elif kind == "task_complete":
            b.add("system", "meta", text="task complete", stop_reason="complete")
        elif kind in ("agent_message", "user_message") and not self.has_response_items:
            role = "assistant" if kind == "agent_message" else "user"
            text = str(payload.get("message", ""))
            if text.strip():
                b.add(role, "message", text=text)


def _codex_output(output: Any) -> tuple[str, bool, bool]:
    """Return (text, is_error, error_known) for a Codex tool output."""
    data = output
    if isinstance(output, str):
        try:
            data = json.loads(output)
        except ValueError:
            return output, False, False
    if isinstance(data, dict):
        text = content_to_text(data.get("output", data.get("content", "")))
        meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        code = _int(meta.get("exit_code"))
        if code is not None:
            return text, code != 0, True
        if "success" in data:
            return text, data.get("success") is False, True
        return text, False, False
    return content_to_text(data), False, False


# --------------------------------------------------------------------------- OpenAI style


class _OpenAIParser:
    def parse(self, b: _Builder, obj: dict) -> None:
        _parse_openai_obj(b, obj)


def _parse_openai_obj(b: _Builder, obj: dict) -> None:
    if isinstance(obj.get("messages"), list):
        for message in obj["messages"]:
            if isinstance(message, dict):
                _openai_message(b, message)
        return
    if isinstance(obj.get("choices"), list):
        for choice in obj["choices"]:
            if not isinstance(choice, dict):
                continue
            made = _openai_message(b, choice.get("message") or choice.get("delta") or {})
            if choice.get("finish_reason") and made:
                made[-1].stop_reason = str(choice["finish_reason"])
        _openai_usage(b, obj.get("usage"))
        return
    if obj.get("error"):
        error = obj["error"]
        if isinstance(error, dict):
            parts = [str(error.get(k)) for k in ("message", "type", "code") if error.get(k)]
            text = " | ".join(parts)
        else:
            text = str(error)
        status = _first(obj, "status", "status_code", "http_status")
        if status:
            text = f"status {status}: {text}"
        b.add("system", "error", text=text, is_error=True)
        return
    if "role" in obj:
        _openai_message(b, obj)
        _openai_usage(b, obj.get("usage"))


def _openai_message(b: _Builder, message: dict) -> list[Event]:
    made: list[Event] = []
    role = message.get("role", "assistant")
    text = content_to_text(message.get("content"))
    if role in ("tool", "function"):
        made.append(
            b.add("tool", "tool_result", text=text, call_id=message.get("tool_call_id") or message.get("name"))
        )
        return made
    if role in ("developer",):
        role = "system"
    if text.strip():
        made.append(b.add(role, "message", text=text))
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        function = call.get("function") or {}
        made.append(
            b.add(
                "assistant",
                "tool_call",
                tool_name=str(function.get("name", "?")),
                tool_input=canonical_input(function.get("arguments", "")),
                call_id=call.get("id"),
            )
        )
    legacy = message.get("function_call")
    if isinstance(legacy, dict):
        made.append(
            b.add(
                "assistant",
                "tool_call",
                tool_name=str(legacy.get("name", "?")),
                tool_input=canonical_input(legacy.get("arguments", "")),
            )
        )
    if role == "assistant" and not made:
        made.append(b.add("assistant", "message", text=""))
    if message.get("finish_reason") and made:
        made[-1].stop_reason = str(message["finish_reason"])
    return made


def _openai_usage(b: _Builder, usage: Any) -> None:
    if isinstance(usage, dict):
        tin = _int(usage.get("prompt_tokens", usage.get("input_tokens")))
        tout = _int(usage.get("completion_tokens", usage.get("output_tokens")))
        if tin is not None or tout is not None:
            b.add("assistant", "usage", input_tokens=tin, output_tokens=tout)


# --------------------------------------------------------------------------- plain text

TS_PREFIX = re.compile(
    r"^\s*\[?(?P<ts>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\]?\s*"
)
LEVEL_ERROR = re.compile(r"\b(ERROR|FATAL|CRITICAL)\b|Traceback \(most recent call last\)")
# Console output (the logs people paste into issues) prints errors without a log level:
# "Error: …", "API Error: 400 {…}", "⚠ stream error: …", "codex: Turn error: …",
# "langgraph.errors.GraphRecursionError: …".
PLAIN_ERROR = re.compile(r"(?:^\W{0,4}|:\s+)(?:\w+\s+)?error\s*:", re.I)
EXCEPTION_PREFIX = re.compile(r"^(?:[A-Za-z_]\w*\.)*[A-Z]\w*(?:Error|Exception)\s*:")
# The line that ends a Python traceback: an unindented "module.ExceptionName: message".
TRACEBACK_END = re.compile(r"^(?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*(?::\s|:?$)")
TRACEBACK_START = "Traceback (most recent call last)"
TEXT_TOOL_CALL = re.compile(
    r"\b(?:tool[_ ]call|calling tool|invoking tool|tool_use)\b\s*[:=]?\s*(?P<name>[\w.\-/]+)\s*(?P<args>.*)$",
    re.I,
)


def _is_text_error(body: str) -> bool:
    return bool(LEVEL_ERROR.search(body) or PLAIN_ERROR.search(body) or EXCEPTION_PREFIX.match(body))


def _parse_text_lines(b: _Builder, lines: Iterable[str]) -> None:
    traceback: Event | None = None
    for line_no, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        b.line_no, b.raw = line_no, line
        match = TS_PREFIX.match(line)
        b.ts = match.group("ts").replace(",", ".") if match else None
        body = line[match.end():] if match else line.strip()
        if traceback is not None and not match and not line[:1].isspace() and TRACEBACK_END.match(body):
            # The exception line names the error, so it carries it rather than the "Traceback" header.
            traceback.kind, traceback.is_error = "log", False
            traceback = None
            b.add("log", "error", text=body, is_error=True)
            continue
        tool = TEXT_TOOL_CALL.search(body)
        if tool and not _is_text_error(body):
            b.add("assistant", "tool_call", text=body, tool_name=tool.group("name"),
                  tool_input=canonical_input(tool.group("args").strip()))
            continue
        is_err = _is_text_error(body)
        event = b.add("log", "error" if is_err else "log", text=body, is_error=is_err)
        if TRACEBACK_START in body:
            traceback = event
