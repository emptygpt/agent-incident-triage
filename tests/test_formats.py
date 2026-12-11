import json

import pytest

from agent_incident_triage.parsers import detect_format, load, parse_text


@pytest.mark.parametrize(
    "name, expected",
    [
        ("claude_code_tool_loop.jsonl", "claude-code"),
        ("claude_code_context_overflow.jsonl", "claude-code"),
        ("claude_code_prompt_injection.jsonl", "claude-code"),
        ("claude_code_healthy.jsonl", "claude-code"),
        ("codex_repeated_error.jsonl", "codex"),
        ("codex_token_runaway.jsonl", "codex"),
        ("openai_rate_limit.jsonl", "openai"),
        ("openai_silent_stop.jsonl", "openai"),
        ("text_auth_failure.log", "text"),
    ],
)
def test_auto_detects_format(fixture_path, name, expected):
    assert load(fixture_path(name)).fmt == expected


def test_claude_code_events(fixture_path):
    run = load(fixture_path("claude_code_tool_loop.jsonl"))
    calls = [e for e in run.events if e.kind == "tool_call"]
    results = [e for e in run.events if e.kind == "tool_result"]
    assert len(calls) == 6 and len(results) == 6
    assert all(r.is_error and r.error_known for r in results)
    assert calls[0].tool_name == "Bash"
    assert calls[0].line_no == 3
    # usage is counted once per message even though Claude Code splits a message over lines
    usage = [e for e in run.events if e.kind == "usage"]
    assert len(usage) == 7


def test_codex_events_and_duplicate_messages(fixture_path):
    run = load(fixture_path("codex_repeated_error.jsonl"))
    calls = [e for e in run.events if e.kind == "tool_call"]
    assert [c.tool_name for c in calls] == ["shell"] * 4
    results = [e for e in run.events if e.kind == "tool_result"]
    assert all(r.is_error and r.error_known for r in results)
    finals = [e for e in run.events if e.role == "assistant" and e.kind == "message"]
    assert len(finals) == 1  # the event_msg copy of the message is not counted twice


def test_codex_older_layout_without_payload():
    lines = [
        {"id": "x", "timestamp": "2026-01-15T10:00:00Z", "instructions": None},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        {"type": "function_call", "name": "shell", "arguments": "{\"command\": [\"ls\"]}", "call_id": "c1"},
        {"type": "function_call_output", "call_id": "c1", "output": {"content": "a.txt", "success": True}},
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "One file."}]},
    ]
    run = parse_text("\n".join(json.dumps(x) for x in lines))
    assert run.fmt == "codex"
    assert [e.kind for e in run.events] == ["message", "tool_call", "tool_result", "message"]


def test_openai_conversation_per_line_and_choices():
    rows = [
        {"messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]},
        {"choices": [{"message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}],
         "usage": {"prompt_tokens": 10, "completion_tokens": 2}},
    ]
    run = parse_text("\n".join(json.dumps(r) for r in rows))
    assert run.fmt == "openai"
    assert [e.kind for e in run.events] == ["message", "message", "message", "usage"]
    assert run.events[2].stop_reason == "stop"


def test_openai_json_array():
    text = json.dumps([{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}])
    run = parse_text(text)
    assert run.fmt == "openai"
    assert len(run.events) == 2
    assert run.events[0].line_no is None


def test_text_log_timestamps_levels_and_tool_calls(fixture_path):
    run = load(fixture_path("text_auth_failure.log"))
    assert run.events[0].timestamp == "2026-01-15 10:00:00.001"
    assert [e.kind for e in run.events].count("tool_call") == 2
    assert [e.kind for e in run.events].count("error") == 2


def test_bad_json_lines_are_skipped_not_fatal():
    good = json.dumps({"role": "user", "content": "hi"})
    run = parse_text("\n".join([good, good, "{not json", good]))
    assert run.fmt == "openai"
    assert run.skipped_lines == [3]


def test_mostly_text_is_text():
    assert detect_format(["hello", "world", json.dumps({"role": "user"})]) == "text"
    assert detect_format([]) == "text"


def test_forced_format_rejects_unknown():
    with pytest.raises(ValueError):
        parse_text("x", fmt="yaml")
