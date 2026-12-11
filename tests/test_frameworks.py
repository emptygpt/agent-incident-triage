"""LangSmith (LangChain / LangGraph), OpenAI Agents SDK and CrewAI inputs."""

import json

import pytest

from agent_incident_triage.cli import main
from agent_incident_triage.detectors import run_all
from agent_incident_triage.parsers import FORMATS, load, parse_text


def detectors(run):
    return sorted({f.detector for f in run_all(run)})


def kinds(run, kind):
    return [e for e in run.events if e.kind == kind]


@pytest.mark.parametrize(
    "name, expected",
    [
        ("langsmith_tool_loop.json", "langsmith"),
        ("langsmith_rate_limit.json", "langsmith"),
        ("openai_agents_prompt_injection.jsonl", "openai-agents"),
        ("openai_agents_token_runaway.json", "openai-agents"),
        ("crewai_silent_stop.json", "crewai"),
        ("crewai_tool_errors.txt", "crewai"),
    ],
)
def test_auto_detects_new_formats(fixture_path, name, expected):
    assert load(fixture_path(name)).fmt == expected


def test_new_formats_are_cli_choices():
    assert {"langsmith", "openai-agents", "crewai"} <= set(FORMATS)


# --------------------------------------------------------------------------- LangSmith


def test_langsmith_flat_export_events(fixture_path):
    run = load(fixture_path("langsmith_tool_loop.json"))
    calls, results = kinds(run, "tool_call"), kinds(run, "tool_result")
    # the model's tool call and the tool run are one call, not two
    assert [c.tool_name for c in calls] == ["search_docs"] * 4
    assert [c.call_id for c in calls] == ["call_001", "call_002", "call_003", "call_004"]
    assert [r.call_id for r in results] == ["call_001", "call_002", "call_003", "call_004"]
    assert all(r.is_error and r.error_known for r in results)
    assert "docs index unavailable" in results[0].text
    # every model call repeats the history; each input message is counted once
    users = [e for e in run.events if e.role == "user"]
    assert len(users) == 1 and users[0].text == "Find the refund policy for annual plans."
    assert len(kinds(run, "usage")) == 4
    assert kinds(run, "usage")[0].input_tokens == 1020
    # the root graph error comes last, after the tool errors it was caused by
    assert run.events[-1].kind == "error" and "GraphRecursionError" in run.events[-1].text
    # pretty-printed JSON still gets real line numbers, found from each run's id
    assert calls[0].line_no is not None and calls[0].line_no > 1


def test_langsmith_tool_loop_detectors(fixture_path):
    assert detectors(load(fixture_path("langsmith_tool_loop.json"))) == ["repeated_error", "tool_loop", "turn_limit"]


def test_langsmith_nested_child_runs_rate_limit(fixture_path):
    run = load(fixture_path("langsmith_rate_limit.json"))
    errors = kinds(run, "error")
    assert len(errors) == 4 and all("429" in e.text for e in errors)
    last = run.events[-2]
    assert last.role == "assistant" and last.text.startswith("Sorry for the delay")
    assert last.stop_reason == "stop"
    assert detectors(run) == ["rate_limit"]


def _ls_run(n, name, run_type, parent=None, **fields):
    row = {"id": f"00000000-0000-4000-9000-{n:012d}", "name": name, "run_type": run_type,
           "start_time": f"2026-01-15T10:00:{n:02d}+00:00", "end_time": f"2026-01-15T10:00:{n:02d}.500000+00:00",
           "parent_run_id": parent, "inputs": {}, "outputs": None, "error": None}
    row.update(fields)
    return row


def test_langsmith_jsonl_tool_runs_only_and_chain_error_not_doubled():
    root = _ls_run(1, "pipeline", "chain", error="ValueError('bad date')Traceback (most recent call last):\nValueError: bad date")
    rows = [root] + [
        _ls_run(i, "parse_date", "tool", root["id"], inputs={"input": "15/01/2026"},
                error="ValueError('bad date')Traceback (most recent call last):\nValueError: bad date")
        for i in (2, 3, 4)
    ]
    run = parse_text("\n".join(json.dumps(r) for r in rows))
    assert run.fmt == "langsmith"
    assert [e.kind for e in run.events] == ["tool_call", "tool_result"] * 3  # the chain's copy of the error is dropped
    assert [e.line_no for e in kinds(run, "tool_call")] == [2, 3, 4]
    assert kinds(run, "tool_call")[0].tool_input == "15/01/2026"
    assert any("no LLM runs" in note for note in run.notes)
    assert "tool_loop" in detectors(run)


def test_langsmith_healthy_and_openai_shaped_outputs():
    root = _ls_run(1, "qa", "chain", outputs={"output": "Paris"})
    llm = _ls_run(2, "openai.chat", "llm", root["id"],
                  inputs={"messages": [{"role": "user", "content": "Capital of France?"}]},
                  outputs={"choices": [{"message": {"role": "assistant", "content": "Paris"}, "finish_reason": "stop"}],
                           "usage": {"prompt_tokens": 12, "completion_tokens": 2}})
    run = parse_text(json.dumps([root, llm], indent=2))
    assert run.fmt == "langsmith"
    assert [(e.role, e.kind) for e in run.events] == [("user", "message"), ("assistant", "message"), ("assistant", "usage")]
    assert run_all(run) == []


# --------------------------------------------------------------------------- OpenAI Agents SDK


def test_openai_agents_spans_sorted_and_calls_matched(fixture_path):
    run = load(fixture_path("openai_agents_prompt_injection.jsonl"))
    calls = kinds(run, "tool_call")
    assert [c.tool_name for c in calls] == ["fetch_url", "run_shell"]  # generation output + function span = one call
    results = kinds(run, "tool_result")
    assert [r.call_id for r in results] == ["call_1", "call_2"]
    # the file is in span end order; events are in start order
    stamps = [e.timestamp for e in run.events if e.timestamp]
    assert stamps == sorted(stamps)
    final = kinds(run, "message")[-1]
    assert final.role == "assistant" and "CSV export" in final.text


def test_openai_agents_prompt_injection_is_critical(fixture_path):
    findings = run_all(load(fixture_path("openai_agents_prompt_injection.jsonl")))
    assert [(f.detector, f.severity) for f in findings] == [("prompt_injection", "critical")]


def test_openai_agents_ingest_payload_token_runaway(fixture_path):
    run = load(fixture_path("openai_agents_token_runaway.json"))
    assert len(kinds(run, "usage")) == 8
    failed = [r for r in kinds(run, "tool_result") if r.is_error]
    assert len(failed) == 1 and "FileNotFoundError" in failed[0].text
    assert any("Responses API" in note for note in run.notes)
    # response spans carry no text, which must not read as a silent stop
    assert detectors(run) == ["token_runaway"]


def _span(n, data, start, end, error=None):
    return {"object": "trace.span", "id": f"span_{n:024d}", "trace_id": "trace_" + "0" * 32,
            "parent_id": None, "started_at": f"2026-01-15T10:00:{start:02d}+00:00",
            "ended_at": f"2026-01-15T10:00:{end:02d}+00:00", "span_data": data, "error": error}


def test_openai_agents_errors_handoffs_and_guardrails():
    rows = [
        {"object": "trace", "id": "trace_" + "0" * 32, "workflow_name": "triage", "group_id": None, "metadata": None},
        _span(1, {"type": "agent", "name": "Triage", "handoffs": ["Billing"], "tools": [], "output_type": "str"}, 0, 9,
              error={"message": "Max turns (10) exceeded", "data": None}),
        _span(2, {"type": "handoff", "from_agent": "Triage", "to_agent": "Billing"}, 1, 1),
        _span(3, {"type": "guardrail", "name": "no_account_numbers", "triggered": True}, 2, 3),
        _span(4, {"type": "function", "name": "lookup", "input": "{\"id\": 7}", "output": None, "mcp_data": None}, 4, 5,
              error={"message": "Error running tool", "data": {"tool_name": "lookup", "error": "timed out"}}),
    ]
    run = parse_text("\n".join(json.dumps(r) for r in rows))
    assert run.fmt == "openai-agents"
    texts = [e.text for e in run.events]
    assert "handoff from Triage to Billing" in texts
    assert "guardrail tripwire triggered: no_account_numbers" in texts
    assert run.events[-1].kind == "error" and "Max turns (10) exceeded" in run.events[-1].text
    result = kinds(run, "tool_result")[0]
    assert result.is_error and result.error_known and result.text == "Error running tool: timed out"
    assert "turn_limit" in detectors(run)  # the max-turns error explains the stop


def test_openai_agents_healthy_chat_completions_trace():
    rows = [
        _span(1, {"type": "generation", "input": [{"role": "user", "content": "Hi"}],
                  "output": [{"role": "assistant", "content": "Hello! How can I help?"}],
                  "model": "chat-model", "model_config": {}, "usage": {"input_tokens": 8, "output_tokens": 6}}, 0, 1),
    ]
    run = parse_text(json.dumps({"data": rows}, indent=2))
    assert run.fmt == "openai-agents"
    assert run_all(run) == []


# --------------------------------------------------------------------------- CrewAI


def test_crewai_json_log(fixture_path):
    run = load(fixture_path("crewai_silent_stop.json"))
    assert [e.role for e in run.events] == ["user", "assistant", "user"]
    assert [e.line_no for e in run.events] == [2, 9, 17]  # where each entry starts in the indent=4 file
    assert run.events[1].text.startswith("Plan A")
    assert detectors(run) == ["silent_stop"]


def test_crewai_text_log_multiline_values(fixture_path):
    run = load(fixture_path("crewai_tool_errors.txt"))
    final = run.events[-1]
    assert final.role == "assistant" and final.line_no == 6
    assert final.text.endswith('1. "Robots in the aisle"\n2. A general overview of picking robots')
    calls = kinds(run, "tool_call")
    assert len(calls) == 4 and calls[0].tool_input == "{'query': 'warehouse robots 2026'}"
    assert detectors(run) == ["rate_limit", "tool_loop"]


def test_crewai_healthy_text_log():
    text = "\n".join([
        '2026-01-15 10:00:00: task_name="t1", task="Say hi.", agent="Greeter", status="started"',
        '2026-01-15 10:00:02: task_name="t1", task="Say hi.", agent="Greeter", status="completed", output="Hi!"',
    ])
    run = parse_text(text)
    assert run.fmt == "crewai"
    assert run_all(run) == []


def test_plain_text_with_similar_stamps_stays_text():
    text = "2026-01-15 10:00:00: starting\n2026-01-15 10:00:01: done"
    assert parse_text(text).fmt == "text"


# --------------------------------------------------------------------------- CLI


@pytest.mark.parametrize(
    "name",
    ["langsmith_tool_loop.json", "langsmith_rate_limit.json", "openai_agents_prompt_injection.jsonl",
     "openai_agents_token_runaway.json", "crewai_silent_stop.json", "crewai_tool_errors.txt"],
)
def test_cli_fails_on_high_for_each_new_fixture(fixture_path, tmp_path, name):
    out = tmp_path / "report.md"
    assert main([fixture_path(name), "-o", str(out), "--fail-on", "high"]) == 1
    assert "# Agent incident triage report" in out.read_text(encoding="utf-8")


def test_cli_forced_format(fixture_path, tmp_path):
    out = tmp_path / "report.md"
    assert main([fixture_path("crewai_tool_errors.txt"), "--format", "crewai", "-o", str(out)]) == 0
    assert "**Format:** crewai" in out.read_text(encoding="utf-8")
