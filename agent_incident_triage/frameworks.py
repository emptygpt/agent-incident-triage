"""Parsers for agent-framework trace exports.

* ``langsmith``      LangChain / LangGraph runs exported from LangSmith
* ``openai-agents``  OpenAI Agents SDK traces and spans
* ``crewai``         CrewAI ``output_log_file`` logs (``.txt`` or ``.json``)
* ``langchain-callbacks``  LangChain / LangGraph callback events written as they
  happen (``on_chain_start``, ``on_tool_end``, ``on_llm_error`` ...), one per line

Each format was written against the project's own public source, read in
December 2026:

* LangSmith: the ``Run`` schema in the LangSmith SDK
  https://github.com/langchain-ai/langsmith-sdk/blob/main/python/langsmith/schemas.py
  and how LangChain fills a run's inputs, outputs and error
  https://github.com/langchain-ai/langchain/blob/master/libs/core/langchain_core/tracers/core.py
* OpenAI Agents SDK: ``Trace.export()``, ``Span.export()`` and the span data types
  https://github.com/openai/openai-agents-python/blob/main/src/agents/tracing/traces.py
  https://github.com/openai/openai-agents-python/blob/main/src/agents/tracing/spans.py
  https://github.com/openai/openai-agents-python/blob/main/src/agents/tracing/span_data.py
  and the ``{"data": [...]}`` ingest payload in
  https://github.com/openai/openai-agents-python/blob/main/src/agents/tracing/processors.py
* CrewAI: ``FileHandler.log`` and its ``LogEntry`` fields
  https://github.com/crewAIInc/crewAI/blob/main/lib/crewai/src/crewai/utilities/file_handler.py
  called from ``Crew._log_task_start`` and ``Crew._process_task_result`` in
  https://github.com/crewAIInc/crewAI/blob/main/lib/crewai/src/crewai/crew.py
* LangChain callbacks: the ``on_*`` hooks of ``BaseCallbackHandler`` and the
  ``astream_events`` v2 event shape
  https://github.com/langchain-ai/langchain/blob/master/libs/core/langchain_core/callbacks/base.py
  https://github.com/langchain-ai/langchain/blob/master/libs/core/langchain_core/runnables/schema.py
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable

from .model import Event, Run

FORMATS = ("langsmith", "openai-agents", "crewai", "langchain-callbacks")


@dataclass
class Item:
    """One record from the source file: a run, a span or a log entry."""

    obj: dict
    line_no: int | None
    raw: str


# --------------------------------------------------------------------------- small helpers


def _text(value: Any) -> str:
    from .parsers import content_to_text

    return content_to_text(value)


def _canon(value: Any) -> str:
    from .parsers import canonical_input

    return canonical_input(value)


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _str(value: Any) -> str | None:
    return None if value in (None, "") else str(value)


def _compact(obj: Any) -> str:
    try:
        return json.dumps(obj, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(obj)


def _emit(b: Any, item: Item, ts: str | None, role: str, kind: str, **fields: Any) -> Event:
    b.line_no, b.raw, b.ts = item.line_no, item.raw, ts
    return b.add(role, kind, **fields)


# --------------------------------------------------------------------------- detection


CREW_KEYS = {
    "timestamp", "task_name", "task", "agent", "status", "output", "input", "message", "level",
    "crew", "flow", "tool", "error", "duration", "metadata",
}
CREW_TEXT_ENTRY = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}): "
    r"(?=(?:" + "|".join(sorted(CREW_KEYS - {"timestamp"}, key=len, reverse=True)) + r')=")'
)
CREW_TEXT_KEY = re.compile(
    r'(?:^|, )(?P<key>' + "|".join(sorted(CREW_KEYS - {"timestamp"}, key=len, reverse=True)) + r')="'
)


def is_langsmith_run(obj: dict) -> bool:
    return (
        isinstance(obj.get("run_type"), str)
        and "id" in obj
        and any(key in obj for key in ("start_time", "trace_id", "dotted_order", "parent_run_id", "inputs"))
    )


def is_agents_item(obj: dict) -> bool:
    if obj.get("object") in ("trace", "trace.span"):
        return True
    return isinstance(obj.get("span_data"), dict) and "trace_id" in obj


def is_crewai_entry(obj: dict) -> bool:
    keys = set(obj)
    return (
        "timestamp" in keys
        and keys <= CREW_KEYS
        and bool(keys & {"agent", "task", "task_name", "crew", "flow"})
    )


LC_EVENTS = {
    f"on_{kind}_{phase}"
    for kind in ("chain", "tool", "llm", "chat_model", "retriever", "prompt", "parser", "agent")
    for phase in ("start", "end", "error", "stream")
} | {"on_retry", "on_text", "on_agent_action", "on_agent_finish", "on_custom_event", "on_llm_new_token"}


def is_lc_callback_event(obj: dict) -> bool:
    """One LangChain callback event: ``{"event": "on_tool_start", "run_id": ..., ...}``."""
    return obj.get("event") in LC_EVENTS and ("run_id" in obj or "parent_run_id" in obj or "parent_ids" in obj)


def classify_object(obj: dict) -> str | None:
    if is_lc_callback_event(obj):
        return "langchain-callbacks"
    if is_langsmith_run(obj):
        return "langsmith"
    if is_agents_item(obj):
        return "openai-agents"
    if is_crewai_entry(obj):
        return "crewai"
    return None


def looks_like_crewai_text(lines: list[str]) -> bool:
    """True for a CrewAI ``.txt`` log: ``2026-01-15 10:00:00: task_name="…", agent="…", …``."""
    first = next((line for line in lines if line.strip()), "")
    if not CREW_TEXT_ENTRY.match(first):
        return False
    stamped = [line for line in lines if re.match(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", line)]
    entries = [line for line in stamped if CREW_TEXT_ENTRY.match(line)]
    return len(entries) >= max(1, len(stamped) // 2)


def document_format(doc: Any) -> str | None:
    """The framework format of a whole-file JSON document, or None."""
    if isinstance(doc, list):
        sample = [item for item in doc[:50] if isinstance(item, dict)]
        if not sample:
            return None
        votes: dict[str, int] = {}
        for obj in sample:
            fmt = classify_object(obj)
            if fmt:
                votes[fmt] = votes.get(fmt, 0) + 1
        if not votes:
            return None
        best = max(votes, key=lambda name: votes[name])
        return best if votes[best] >= 0.6 * len(sample) else None
    if isinstance(doc, dict):
        if is_langsmith_run(doc):
            return "langsmith"
        if is_agents_item(doc):
            return "openai-agents"
        for key in ("runs", "data", "spans", "traces", "items", "events"):
            if isinstance(doc.get(key), list):
                inner = document_format(doc[key])
                if inner:
                    return inner
    return None


# --------------------------------------------------------------------------- whole-file documents


ID_FIELD = re.compile(r'"id"\s*:\s*"([^"\\]{1,200})"')


def _id_lines(text: str) -> dict[str, int]:
    """Map each ``"id": "..."`` value to the line it first appears on, in one pass."""
    lines: dict[str, int] = {}
    line, position = 1, 0
    for match in ID_FIELD.finditer(text):
        line += text.count("\n", position, match.start())
        position = match.start()
        lines.setdefault(match.group(1), line)
    return lines


def _array_item_lines(text: str) -> list[int]:
    """Line numbers where each object of a top-level JSON array starts."""
    lines, depth, line, in_str, escape = [], 0, 1, False, False
    for ch in text:
        if ch == "\n":
            line += 1
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "[{":
            if ch == "{" and depth == 1:
                lines.append(line)
            depth += 1
        elif ch in "]}":
            depth -= 1
    return lines


def _flatten_langsmith(obj: dict, parent_id: Any = None) -> list[dict]:
    node = dict(obj)
    children = node.pop("child_runs", None) or []
    if parent_id is not None and not node.get("parent_run_id"):
        node["parent_run_id"] = parent_id
    out = [node]
    for child in children:
        if isinstance(child, dict):
            out.extend(_flatten_langsmith(child, node.get("id")))
    return out


def expand(fmt: str, obj: dict) -> list[dict]:
    """Records held in one JSONL line (a LangSmith run may carry nested ``child_runs``)."""
    if fmt == "langsmith" and isinstance(obj.get("child_runs"), list):
        return _flatten_langsmith(obj)
    if fmt == "openai-agents" and isinstance(obj.get("data"), list) and "object" not in obj:
        return [x for x in obj["data"] if isinstance(x, dict)]
    return [obj]


def document_items(fmt: str, doc: Any, text: str) -> list[Item]:
    """Split a whole-file JSON document into records, with best-effort line numbers."""
    if isinstance(doc, dict):
        if fmt == "langsmith" and is_langsmith_run(doc):
            records = [doc]
        elif fmt == "openai-agents" and is_agents_item(doc):
            records = [doc]
        else:
            records = []
            for key in ("traces", "runs", "data", "spans", "items", "events"):
                if isinstance(doc.get(key), list):
                    records.extend(x for x in doc[key] if isinstance(x, dict))
    elif isinstance(doc, list):
        records = [x for x in doc if isinstance(x, dict)]
    else:
        records = []

    items: list[Item] = []
    if fmt in ("crewai", "langchain-callbacks"):
        starts = _array_item_lines(text) if isinstance(doc, list) else []
        for position, obj in enumerate(records):
            line = starts[position] if position < len(starts) and len(starts) == len(records) else None
            items.append(Item(obj, line, _compact(obj)))
        return items

    if fmt == "langsmith":
        flat: list[dict] = []
        for obj in records:
            flat.extend(_flatten_langsmith(obj))
        records = flat
    id_lines = _id_lines(text)
    for obj in records:
        shown = {k: v for k, v in obj.items() if k != "child_runs"}
        items.append(Item(obj, id_lines.get(str(obj.get("id"))), _compact(shown)))
    return items


# --------------------------------------------------------------------------- chat messages

ROLE_NAMES = {
    "human": "user", "humanmessage": "user", "humanmessagechunk": "user", "user": "user",
    "ai": "assistant", "aimessage": "assistant", "aimessagechunk": "assistant", "assistant": "assistant",
    "system": "system", "systemmessage": "system", "developer": "system",
    "tool": "tool", "toolmessage": "tool", "toolmessagechunk": "tool", "function": "tool", "functionmessage": "tool",
}


@dataclass
class Message:
    role: str
    text: str
    tool_calls: list[tuple[str, str, str | None]]  # (name, canonical input, call id)
    tool_call_id: str | None = None
    status: str | None = None
    usage: tuple[int | None, int | None] | None = None
    finish: str | None = None


def read_message(obj: Any) -> Message | None:
    """Read a LangChain message (serialised ``{"lc": 1, ...}`` or plain) or an OpenAI chat message."""
    if isinstance(obj, str):
        return Message("user", obj, [])
    if not isinstance(obj, dict):
        return None
    data, kind = obj, obj.get("role") or obj.get("type")
    if obj.get("lc") == 1 and isinstance(obj.get("kwargs"), dict):
        data = obj["kwargs"]
        ident = obj.get("id")
        kind = ident[-1] if isinstance(ident, list) and ident else data.get("type")
    if kind == "message" and "role" in data:  # Responses API style input item
        kind = data["role"]
    role = ROLE_NAMES.get(str(kind or "").lower().replace("_", ""))
    if role is None:
        return None

    calls: list[tuple[str, str, str | None]] = []
    for call in data.get("tool_calls") or (data.get("additional_kwargs") or {}).get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        function = call.get("function") if isinstance(call.get("function"), dict) else None
        if function is not None:
            calls.append((str(function.get("name", "?")), _canon(function.get("arguments", "")), _str(call.get("id"))))
        else:
            calls.append((str(call.get("name", "?")), _canon(call.get("args", call.get("arguments", {}))), _str(call.get("id"))))

    usage = None
    meta = data.get("usage_metadata")
    if isinstance(meta, dict):
        usage = (_int(meta.get("input_tokens")), _int(meta.get("output_tokens")))
    response_meta = data.get("response_metadata") if isinstance(data.get("response_metadata"), dict) else {}
    finish = _str(response_meta.get("finish_reason") or response_meta.get("stop_reason") or data.get("finish_reason"))
    return Message(
        role=role,
        text=_text(data.get("content")),
        tool_calls=calls,
        tool_call_id=_str(data.get("tool_call_id")),
        status=_str(data.get("status")),
        usage=usage,
        finish=finish,
    )


def _message_key(message: Message) -> str:
    return f"{message.role}\x00{' '.join(message.text.split())}\x00{message.tool_call_id or ''}"


class _Conversation:
    """Emit each input message once, though every model call repeats the whole history."""

    def __init__(self, emit_tool_messages: bool) -> None:
        self.seen: set[str] = set()
        self.emit_tool_messages = emit_tool_messages

    def inputs(self, b: Any, item: Item, ts: str | None, messages: list[Any]) -> None:
        for raw in messages:
            message = read_message(raw)
            if message is None or message.role == "assistant":
                if message is not None:
                    self.seen.add(_message_key(message))
                continue
            key = _message_key(message)
            if key in self.seen:
                continue
            self.seen.add(key)
            if message.role == "tool":
                if self.emit_tool_messages:
                    _emit(b, item, ts, "tool", "tool_result", text=message.text, call_id=message.tool_call_id,
                          is_error=message.status == "error", error_known=message.status is not None)
            elif message.text.strip():
                _emit(b, item, ts, message.role, "message", text=message.text)

    def output(self, b: Any, item: Item, ts: str | None, message: Message) -> list[Event]:
        self.seen.add(_message_key(message))
        made: list[Event] = []
        if message.text.strip():
            made.append(_emit(b, item, ts, "assistant", "message", text=message.text))
        for name, args, call_id in message.tool_calls:
            made.append(_emit(b, item, ts, "assistant", "tool_call", tool_name=name, tool_input=args, call_id=call_id))
        if not made:
            made.append(_emit(b, item, ts, "assistant", "message", text=""))
        if message.finish:
            made[-1].stop_reason = message.finish
        return made


def _error_head(error: str) -> str:
    head = error.split("Traceback (most recent call last)")[0].strip()
    return " ".join((head.splitlines() or [""])[0].split())[:300]


# --------------------------------------------------------------------------- LangSmith


LS_LEAF_TYPES = {"llm", "tool", "retriever", "embedding", "prompt", "parser"}


def parse_langsmith(b: Any, items: list[Item], run: Run) -> None:
    nodes: dict[str, tuple[dict, Item, int]] = {}
    order: list[str] = []
    for position, item in enumerate(items):
        key = str(item.obj.get("id") or f"#{position}")
        if key not in nodes:
            order.append(key)
        nodes[key] = (item.obj, item, position)
    children: dict[str, list[str]] = {}
    roots: list[str] = []
    for key in order:
        parent = _str(nodes[key][0].get("parent_run_id"))
        if parent and parent in nodes and parent != key:
            children.setdefault(parent, []).append(key)
        else:
            roots.append(key)

    def sort_key(key: str) -> tuple[str, str, int]:
        obj, _, position = nodes[key]
        return (str(obj.get("dotted_order") or ""), str(obj.get("start_time") or ""), position)

    has_tools = any(obj.get("run_type") == "tool" for obj, _, _ in nodes.values())
    leaf_errors = {
        _error_head(str(obj["error"]))
        for obj, _, _ in nodes.values()
        if obj.get("error") and obj.get("run_type") in LS_LEAF_TYPES
    }
    conv = _Conversation(emit_tool_messages=not has_tools)
    pending: list[Event] = []  # tool calls the model asked for that no tool run has answered yet
    visited: set[str] = set()

    def walk(key: str) -> None:
        if key in visited:
            return
        visited.add(key)
        obj, item, _ = nodes[key]
        kind = obj.get("run_type")
        start, end = _str(obj.get("start_time")), _str(obj.get("end_time")) or _str(obj.get("start_time"))
        error = _str(obj.get("error"))
        if kind == "llm":
            _ls_llm(b, item, obj, start, end, error, conv, pending)
        elif kind == "tool":
            _ls_tool_call(b, item, obj, start, pending)
        for child in sorted(children.get(key, []), key=sort_key):
            walk(child)
        if kind == "tool":
            _ls_tool_result(b, item, obj, end, error)
        elif kind in ("retriever", "embedding", "prompt", "parser") and error:
            _emit(b, item, end, "system", "error", text=error, is_error=True)
        elif kind not in LS_LEAF_TYPES and error and _error_head(error) not in leaf_errors:
            leaf_errors.add(_error_head(error))
            _emit(b, item, end, "system", "error", text=error, is_error=True)

    for key in sorted(roots, key=sort_key):
        walk(key)
    if not any(obj.get("run_type") == "llm" for obj, _, _ in nodes.values()):
        run.notes.append("The export has no LLM runs, so model messages and token counts are missing.")


def _ls_llm(b: Any, item: Item, obj: dict, start: str | None, end: str | None, error: str | None,
            conv: _Conversation, pending: list[Event]) -> None:
    _llm_inputs(b, item, start, obj.get("inputs"), conv)
    _llm_outputs(b, item, end, obj.get("outputs"), error, conv, pending,
                 (_int(obj.get("prompt_tokens")), _int(obj.get("completion_tokens"))))


def _llm_inputs(b: Any, item: Item, ts: str | None, inputs: Any, conv: _Conversation) -> None:
    """A model call's input messages (``messages``, one batch per call) or string ``prompts``."""
    inputs = inputs if isinstance(inputs, dict) else {}
    messages = inputs.get("messages")
    if isinstance(messages, list) and messages and isinstance(messages[0], list):
        messages = messages[0]  # one batch per call
    if isinstance(messages, list):
        conv.inputs(b, item, ts, messages)
    elif isinstance(inputs.get("prompts"), list):
        conv.inputs(b, item, ts, [p for p in inputs["prompts"][:1] if isinstance(p, str)])


def _llm_outputs(b: Any, item: Item, ts: str | None, outputs: Any, error: str | None, conv: _Conversation,
                 pending: list[Event], tokens: tuple[int | None, int | None] = (None, None)) -> None:
    """A model call's reply (an ``LLMResult``, an OpenAI response or one message), its error and token use."""
    outputs = outputs if isinstance(outputs, dict) else {}
    message = None
    generations = outputs.get("generations")
    if isinstance(generations, list) and generations:
        first = generations[0][0] if isinstance(generations[0], list) and generations[0] else generations[0]
        if isinstance(first, dict):
            message = read_message(first.get("message")) if first.get("message") else None
            if message is None and first.get("text") is not None:
                message = Message("assistant", str(first.get("text")), [])
            info = first.get("generation_info") if isinstance(first.get("generation_info"), dict) else {}
            if message is not None and not message.finish and info.get("finish_reason"):
                message.finish = str(info["finish_reason"])
    elif isinstance(outputs.get("choices"), list) and outputs["choices"]:  # an OpenAI client call traced directly
        choice = outputs["choices"][0] if isinstance(outputs["choices"][0], dict) else {}
        message = read_message(choice.get("message") or {})
        if message is not None and choice.get("finish_reason"):
            message.finish = str(choice["finish_reason"])
    elif outputs.get("role") or outputs.get("type") or outputs.get("lc") == 1:
        message = read_message(outputs)

    if message is not None:
        for event in conv.output(b, item, ts, message):
            if event.kind == "tool_call":
                pending.append(event)
    if error:
        _emit(b, item, ts, "system", "error", text=error, is_error=True)

    tin, tout = message.usage if message is not None and message.usage else (None, None)
    if tin is None and tout is None:
        tin, tout = tokens
    if tin is None and tout is None:
        llm_output = outputs.get("llm_output") if isinstance(outputs.get("llm_output"), dict) else {}
        usage = llm_output.get("token_usage") or llm_output.get("usage") or outputs.get("usage") or {}
        if isinstance(usage, dict):
            tin = _int(usage.get("prompt_tokens", usage.get("input_tokens")))
            tout = _int(usage.get("completion_tokens", usage.get("output_tokens")))
    if tin is not None or tout is not None:
        _emit(b, item, ts, "assistant", "usage", input_tokens=tin, output_tokens=tout)


def _ls_tool_call(b: Any, item: Item, obj: dict, start: str | None, pending: list[Event]) -> None:
    name = str(obj.get("name") or "?")
    call_id = _tool_message_id(obj.get("outputs"))
    match = None
    if call_id:
        match = next((ev for ev in pending if ev.call_id == call_id), None)
    if match is None:
        match = next((ev for ev in pending if ev.tool_name == name), None)
    if match is not None:
        pending.remove(match)
        obj["__call_id"] = match.call_id
        return
    inputs = obj.get("inputs") if isinstance(obj.get("inputs"), dict) else {}
    args = inputs.get("input", inputs) if set(inputs) <= {"input", "tool_call_id", "callbacks"} else inputs
    event = _emit(b, item, start, "assistant", "tool_call", tool_name=name, tool_input=_canon(args),
                  call_id=call_id or _str(obj.get("id")))
    obj["__call_id"] = event.call_id


def _tool_message_id(outputs: Any) -> str | None:
    if not isinstance(outputs, dict):
        return None
    message = read_message(outputs.get("output"))
    return message.tool_call_id if message is not None else None


def _ls_tool_result(b: Any, item: Item, obj: dict, end: str | None, error: str | None) -> None:
    outputs = obj.get("outputs") if isinstance(obj.get("outputs"), dict) else {}
    output = outputs.get("output", outputs if outputs else None)
    message = read_message(output) if isinstance(output, dict) else None
    text = message.text if message is not None and message.role == "tool" else _text(output)
    failed = bool(error) or obj.get("status") == "error" or (message is not None and message.status == "error")
    if error and not text.strip():
        text = error
    _emit(b, item, end, "tool", "tool_result", text=text, call_id=obj.pop("__call_id", None),
          is_error=failed, error_known=True)


# --------------------------------------------------------------------------- OpenAI Agents SDK


def parse_openai_agents(b: Any, items: list[Item], run: Run) -> None:
    queue: list[tuple[str, int, int, Callable[[], None]]] = []
    seq = 0

    def at(ts: str | None, step: int, action: Callable[[], None]) -> None:
        nonlocal seq
        seq += 1
        queue.append((ts or "", step, seq, action))

    spans = [item for item in items if item.obj.get("object") != "trace"]
    has_functions = any((item.obj.get("span_data") or {}).get("type") == "function" for item in spans)
    has_generation_output = any(
        (item.obj.get("span_data") or {}).get("type") == "generation" and (item.obj["span_data"].get("output"))
        for item in spans
    )
    conv = _Conversation(emit_tool_messages=not has_functions)
    response_only = False
    pending: list[Event] = []  # tool calls in model output that no function span has matched yet
    call_ids: dict[str, str | None] = {}

    def function_call(item: Item, name: str, args: Any, start: str | None, span_id: str) -> None:
        match = next((ev for ev in pending if ev.tool_name == name), None)
        if match is not None:
            pending.remove(match)
            if not match.call_id:
                match.call_id = span_id
            call_ids[span_id] = match.call_id
            return
        _emit(b, item, start, "assistant", "tool_call", tool_name=name, tool_input=_canon(args or ""), call_id=span_id)
        call_ids[span_id] = span_id

    for item in items:
        obj = item.obj
        if obj.get("object") == "trace":
            name = obj.get("workflow_name") or obj.get("name") or "trace"
            at(None, 0, lambda item=item, name=name: _emit(b, item, None, "system", "meta", text=f"trace: {name}"))
            continue
        data = obj.get("span_data") if isinstance(obj.get("span_data"), dict) else {}
        kind = data.get("type")
        start, end = _str(obj.get("started_at")), _str(obj.get("ended_at")) or _str(obj.get("started_at"))
        error = obj.get("error") if isinstance(obj.get("error"), dict) else None
        error_text = _span_error_text(error) if error else None

        if kind == "function":
            name = str(data.get("name") or "?")
            span_id = _str(obj.get("id")) or f"span#{len(queue)}"
            at(start, 1, lambda item=item, name=name, data=data, start=start, span_id=span_id: function_call(
                item, name, data.get("input"), start, span_id))
            text = _text(data.get("output"))
            if error_text and not text.strip():
                text = error_text
            elif error_text:
                text = f"{text}\n{error_text}"
            at(end, 2, lambda item=item, text=text, end=end, span_id=span_id, failed=bool(error): _emit(
                b, item, end, "tool", "tool_result", text=text, call_id=call_ids.get(span_id),
                is_error=failed, error_known=True))
            continue

        if kind == "generation":
            def generation(item=item, data=data, start=start, end=end) -> None:
                inputs = data.get("input")
                if isinstance(inputs, list):
                    conv.inputs(b, item, start, inputs)
                outputs = data.get("output")
                for raw in outputs if isinstance(outputs, list) else []:
                    message = read_message(raw)
                    if message is not None and message.role == "assistant":
                        pending.extend(ev for ev in conv.output(b, item, end, message) if ev.kind == "tool_call")
                _agents_usage(b, item, end, data.get("usage"))
            at(start, 1, generation)
        elif kind == "response":
            if not has_generation_output:
                response_only = True
                rid = _str(data.get("response_id")) or "?"
                at(end, 2, lambda item=item, end=end, rid=rid: _emit(
                    b, item, end, "assistant", "message",
                    text=f"[model response {rid}; its text is not stored in the trace]"))
            at(end, 2, lambda item=item, end=end, usage=data.get("usage"): _agents_usage(b, item, end, usage))
        elif kind == "agent":
            name = data.get("name") or "agent"
            at(start, 0, lambda item=item, start=start, name=name: _emit(
                b, item, start, "system", "meta", text=f"agent {name} started"))
        elif kind == "handoff":
            text = f"handoff from {data.get('from_agent') or '?'} to {data.get('to_agent') or '?'}"
            at(start, 1, lambda item=item, start=start, text=text: _emit(b, item, start, "system", "meta", text=text))
        elif kind == "guardrail" and data.get("triggered"):
            text = f"guardrail tripwire triggered: {data.get('name') or '?'}"
            at(end, 2, lambda item=item, end=end, text=text: _emit(
                b, item, end, "system", "error", text=text, is_error=True))
        elif kind == "custom" and isinstance(data.get("data"), dict):
            inner = data["data"]
            if inner.get("error"):
                text = f"{data.get('name') or 'custom'}: {_text(inner['error'])}"
                at(end, 2, lambda item=item, end=end, text=text: _emit(
                    b, item, end, "system", "error", text=text, is_error=True))

        if error_text and kind != "function":
            at(end, 3, lambda item=item, end=end, text=error_text: _emit(
                b, item, end, "system", "error", text=text, is_error=True))

    queue.sort(key=lambda entry: (_sortable_ts(entry[0]), entry[1] if entry[0] else 0, entry[2]))
    for _, _, _, action in queue:
        action()
    if response_only:
        run.notes.append(
            "These are Responses API spans, which keep token counts but not the model's text, so the report "
            "cannot read the agent's messages or tool-call arguments chosen by the model."
        )


def _sortable_ts(ts: str) -> str:
    from .timeutil import parse_ts

    parsed = parse_ts(ts) if ts else None
    return parsed.isoformat() if parsed else ""


def _span_error_text(error: dict) -> str:
    message = str(error.get("message") or "error")
    data = error.get("data")
    if isinstance(data, dict):
        detail = data.get("error") or data.get("message")
        if detail:
            return f"{message}: {detail}"
        if data:
            return f"{message}: {_compact(data)}"
    elif data:
        return f"{message}: {data}"
    return message


def _agents_usage(b: Any, item: Item, ts: str | None, usage: Any) -> None:
    if not isinstance(usage, dict):
        return
    tin = _int(usage.get("input_tokens", usage.get("prompt_tokens")))
    tout = _int(usage.get("output_tokens", usage.get("completion_tokens")))
    if tin is not None or tout is not None:
        _emit(b, item, ts, "assistant", "usage", input_tokens=tin, output_tokens=tout)


# --------------------------------------------------------------------------- CrewAI

CREW_ERROR_LEVELS = {"error", "critical", "fatal"}


def parse_crewai_text(lines: list[str]) -> list[Item]:
    """Group a CrewAI ``.txt`` log into entries. A value may span lines, so an entry runs until the next stamp."""
    items: list[Item] = []
    current: list[str] = []
    start = 0

    def flush() -> None:
        if not current:
            return
        raw = "\n".join(current)
        items.append(Item(_crew_text_fields(raw), start, raw))

    for line_no, line in enumerate(lines, start=1):
        if CREW_TEXT_ENTRY.match(line):
            flush()
            current, start = [line], line_no
        elif current:
            current.append(line)
    flush()
    return items


def _crew_text_fields(raw: str) -> dict:
    match = CREW_TEXT_ENTRY.match(raw)
    fields: dict[str, str] = {"timestamp": match.group("ts") if match else ""}
    body = raw[match.end():] if match else raw
    keys = list(CREW_TEXT_KEY.finditer(body))
    for position, key in enumerate(keys):
        value_end = keys[position + 1].start() if position + 1 < len(keys) else len(body)
        value = body[key.end():value_end].rstrip()
        if value.endswith('"'):
            value = value[:-1]
        fields[key.group("key")] = value
    return fields


def parse_crewai(b: Any, items: list[Item], run: Run) -> None:
    for item in items:
        entry = item.obj
        ts = _str(entry.get("timestamp"))
        status = str(entry.get("status") or "").lower()
        agent = _str(entry.get("agent"))
        task = _str(entry.get("task_name")) or _str(entry.get("task"))
        level = str(entry.get("level") or "").lower()
        error = _str(entry.get("error"))
        tool = _str(entry.get("tool"))

        if tool:
            _emit(b, item, ts, "assistant", "tool_call", tool_name=tool, tool_input=_canon(entry.get("input") or ""))
            if entry.get("output") is not None or error:
                text = _text(entry.get("output")) if entry.get("output") is not None else ""
                if error:
                    text = f"{text}\n{error}".strip()
                _emit(b, item, ts, "tool", "tool_result", text=text, is_error=bool(error) or status in ("failed", "error"),
                      error_known="error" in entry or "status" in entry)
            continue

        if status == "started":
            who = f" (agent: {agent})" if agent and agent != "None" else ""
            detail = _str(entry.get("task")) or ""
            text = f"Task {task or '?'} started{who}: {detail}".rstrip(": ")
            _emit(b, item, ts, "user", "message", text=text)
        elif status == "completed" or (entry.get("output") is not None and not error):
            _emit(b, item, ts, "assistant", "message", text=_text(entry.get("output")))
        if error or level in CREW_ERROR_LEVELS or status in ("failed", "error"):
            text = error or _str(entry.get("message")) or f"task {task or '?'} {status or 'failed'}"
            _emit(b, item, ts, "system", "error", text=text, is_error=True)
        elif entry.get("message") is not None:
            _emit(b, item, ts, "log", "log", text=_text(entry.get("message")))

    if items and not any(item.obj.get("tool") for item in items):
        run.notes.append(
            "CrewAI's output_log_file records when each task starts and finishes, not tool calls or tokens, "
            "so loop and token checks have nothing to read."
        )
    if items and any(re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", str(i.obj.get("timestamp") or "")) for i in items):
        run.notes.append("CrewAI writes local time with no time zone; times are shown as written.")


# --------------------------------------------------------------------------- LangChain callback events

LC_MODEL_KINDS = ("llm", "chat_model")
LC_LEAF_KINDS = {"llm", "chat_model", "tool", "retriever", "prompt", "parser"}


def _lc_kind(event: str) -> tuple[str, str]:
    """``on_chat_model_end`` -> (``chat_model``, ``end``)."""
    body = event[3:] if event.startswith("on_") else event
    kind, _, phase = body.rpartition("_")
    return kind, phase


def _lc_field(obj: dict, *keys: str) -> Any:
    """A field at the top level, or under ``data`` as ``astream_events`` writes it."""
    data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
    for key in keys:
        for source in (obj, data):
            if source.get(key) not in (None, ""):
                return source[key]
    return None


def _lc_parent(obj: dict) -> str | None:
    parent = _str(obj.get("parent_run_id"))
    if parent is None and isinstance(obj.get("parent_ids"), list) and obj["parent_ids"]:
        parent = _str(obj["parent_ids"][-1])
    return parent


def _lc_error_text(error: Any) -> str:
    if isinstance(error, dict):
        kind = error.get("type") or error.get("name")
        message = error.get("message") or error.get("error") or _compact(error)
        return f"{kind}: {message}" if kind else str(message)
    return str(error)


def _lc_user_input(inputs: Any) -> str | None:
    """The question a root chain was started with."""
    if isinstance(inputs, str):
        return inputs
    if not isinstance(inputs, dict):
        return None
    messages = inputs.get("messages")
    if isinstance(messages, list):
        for raw in reversed(messages):
            message = read_message(raw)
            if message is not None and message.role == "user" and message.text.strip():
                return message.text
        return None
    for key in ("input", "question", "query", "prompt", "task"):
        if isinstance(inputs.get(key), str):
            return inputs[key]
    return None


def parse_langchain_callbacks(b: Any, items: list[Item], run: Run) -> None:
    starts: dict[str, dict] = {}  # run_id -> its start event, for names and inputs on end/error events
    kinds_by_id: dict[str, str] = {}
    call_ids: dict[str, str | None] = {}  # tool run_id -> the call id its result answers
    has_tools = any(_lc_kind(str(i.obj.get("event")))[0] == "tool" for i in items)
    has_models = any(_lc_kind(str(i.obj.get("event")))[0] in LC_MODEL_KINDS for i in items)
    conv = _Conversation(emit_tool_messages=not has_tools)
    pending: list[Event] = []  # tool calls the model asked for that no tool run has answered yet
    leaf_errors: set[str] = set()
    root_asked = False

    for item in items:
        obj = item.obj
        event = str(obj.get("event") or "")
        kind, phase = _lc_kind(event)
        run_id = _str(obj.get("run_id")) or f"#{item.line_no}"
        ts = _str(obj.get("timestamp") or obj.get("time") or obj.get("created_at"))
        start = starts.get(run_id, {})
        if phase == "start":
            starts[run_id] = obj
            kinds_by_id[run_id] = kind
        kind = kinds_by_id.get(run_id, kind)
        name = _str(obj.get("name")) or _str(start.get("name")) or "?"
        error = _lc_field(obj, "error")
        error_text = _lc_error_text(error) if error not in (None, "") else None

        if event == "on_retry":
            _emit(b, item, ts, "log", "log", text=f"retrying {name}: {_text(_lc_field(obj, 'retry_state', 'error'))}")
            continue

        if kind in LC_MODEL_KINDS:
            if phase == "start":
                inputs = _lc_field(obj, "inputs", "input")
                if not isinstance(inputs, dict):
                    inputs = {}
                inputs = dict(inputs)
                for key in ("messages", "prompts"):
                    if key in obj and key not in inputs:
                        inputs[key] = obj[key]
                _llm_inputs(b, item, ts, inputs, conv)
            elif phase in ("end", "error"):
                outputs = _lc_field(obj, "outputs", "response", "output")
                if error_text:
                    leaf_errors.add(_error_head(error_text))
                _llm_outputs(b, item, ts, outputs, error_text, conv, pending)
            continue

        if kind == "tool":
            if phase == "start":
                inputs = _lc_field(obj, "inputs", "input", "input_str")
                if isinstance(inputs, dict) and set(inputs) <= {"input", "tool_call_id", "callbacks"} and "input" in inputs:
                    args = inputs["input"]
                else:
                    args = inputs
                call_id = _str(inputs.get("tool_call_id")) if isinstance(inputs, dict) else None
                call_id = call_id or _str(obj.get("tool_call_id"))
                match = next((ev for ev in pending if call_id and ev.call_id == call_id), None)
                if match is None:
                    match = next((ev for ev in pending if ev.tool_name == name), None)
                if match is not None:
                    pending.remove(match)
                    call_ids[run_id] = match.call_id
                else:
                    made = _emit(b, item, ts, "assistant", "tool_call", tool_name=name,
                                 tool_input=_canon(args if args is not None else ""), call_id=call_id or run_id)
                    call_ids[run_id] = made.call_id
            elif phase in ("end", "error"):
                output = _lc_field(obj, "outputs", "output")
                if isinstance(output, dict) and "output" in output and len(output) == 1:
                    output = output["output"]
                message = read_message(output) if isinstance(output, dict) else None
                text = message.text if message is not None and message.role == "tool" else _text(output)
                failed = phase == "error" or bool(error_text) or (message is not None and message.status == "error")
                if error_text:
                    leaf_errors.add(_error_head(error_text))
                    text = f"{text}\n{error_text}".strip() if text.strip() else error_text
                call_id = call_ids.pop(run_id, None)
                if call_id is None and run_id not in kinds_by_id:  # no start event: show the call anyway
                    call_id = _emit(b, item, ts, "assistant", "tool_call", tool_name=name, tool_input="",
                                    call_id=run_id).call_id
                _emit(b, item, ts, "tool", "tool_result", text=text, call_id=call_id, is_error=failed, error_known=True)
            continue

        is_root = _lc_parent(obj) is None and _lc_parent(start) is None
        if phase == "start" and kind == "chain" and is_root and not has_models and not root_asked:
            question = _lc_user_input(_lc_field(obj, "inputs", "input"))
            if question and question.strip():
                root_asked = True
                _emit(b, item, ts, "user", "message", text=question)
        elif phase == "start" and kind == "chain" and is_root and has_models:
            root_asked = True  # the model's own input messages carry the question
        if error_text:
            head = _error_head(error_text)
            if kind in LC_LEAF_KINDS or head not in leaf_errors:
                leaf_errors.add(head)
                _emit(b, item, ts, "system", "error", text=error_text, is_error=True)

    if items and not has_models:
        run.notes.append("The callback log has no LLM or chat model events, so model messages and token counts are missing.")


PARSERS: dict[str, Callable[[Any, list[Item], Run], None]] = {
    "langsmith": parse_langsmith,
    "openai-agents": parse_openai_agents,
    "crewai": parse_crewai,
    "langchain-callbacks": parse_langchain_callbacks,
}
