import json

import pytest

from agent_incident_triage.detectors import DETECTORS, Settings, run_all
from agent_incident_triage.parsers import load, parse_text

# Every detector has a fixture that triggers it, with the severity we expect.
CASES = [
    ("tool_loop", "claude_code_tool_loop.jsonl", "high"),
    ("repeated_error", "codex_repeated_error.jsonl", "medium"),
    ("rate_limit", "openai_rate_limit.jsonl", "high"),
    ("auth_failure", "text_auth_failure.log", "critical"),
    ("context_overflow", "claude_code_context_overflow.jsonl", "critical"),
    ("token_runaway", "codex_token_runaway.jsonl", "high"),
    ("prompt_injection", "claude_code_prompt_injection.jsonl", "critical"),
    ("silent_stop", "openai_silent_stop.jsonl", "high"),
    ("turn_limit", "text_turn_limit.log", "high"),
    ("retries_exhausted", "text_retries_exhausted.log", "high"),
]


def findings_for(path, **settings):
    return run_all(load(path), Settings(**settings))


def test_every_detector_has_a_fixture():
    assert sorted(name for name, _ in DETECTORS) == sorted(name for name, _, _ in CASES)


@pytest.mark.parametrize("detector, fixture, severity", CASES)
def test_detector_fires_on_its_fixture(fixture_path, detector, fixture, severity):
    findings = [f for f in findings_for(fixture_path(fixture)) if f.detector == detector]
    assert findings, f"{detector} did not fire on {fixture}"
    assert findings[0].severity == severity
    assert findings[0].evidence, "a finding must carry evidence"
    for evidence in findings[0].evidence:
        assert evidence.event.raw.strip(), "evidence must point at a real log line"


def test_healthy_run_has_no_findings(fixture_path):
    assert findings_for(fixture_path("claude_code_healthy.jsonl")) == []


def test_findings_are_ranked_by_severity(fixture_path):
    findings = findings_for(fixture_path("claude_code_context_overflow.jsonl"))
    assert [f.detector for f in findings] == ["context_overflow", "silent_stop"]


def test_tool_loop_evidence_lines(fixture_path):
    loop = [f for f in findings_for(fixture_path("claude_code_tool_loop.jsonl")) if f.detector == "tool_loop"][0]
    assert loop.count == 6
    lines = [e.event.line_no for e in loop.evidence] + loop.extra_lines
    assert {3, 6, 9, 12, 15, 18} <= set(lines)


def test_min_repeats_threshold(fixture_path):
    path = fixture_path("codex_repeated_error.jsonl")
    assert any(f.detector == "repeated_error" for f in findings_for(path, min_repeats=4))
    assert not any(f.detector == "repeated_error" for f in findings_for(path, min_repeats=5))


def test_rate_limit_reports_missing_backoff(fixture_path):
    rate = [f for f in findings_for(fixture_path("openai_rate_limit.jsonl")) if f.detector == "rate_limit"][0]
    assert rate.count == 6
    assert "no backoff" in rate.summary


def test_rate_limit_errors_are_not_double_counted(fixture_path):
    detectors = [f.detector for f in findings_for(fixture_path("openai_rate_limit.jsonl"))]
    assert detectors == ["rate_limit"]


def test_prompt_injection_without_follow_up_is_high(fixture_path):
    run = load(fixture_path("claude_code_prompt_injection.jsonl"))
    acted_line = next(e.line_no for e in run.events if e.kind == "tool_call" and "attacker" in (e.tool_input or ""))
    run.events = [e for e in run.events if e.line_no != acted_line]
    found = [f for f in run_all(run) if f.detector == "prompt_injection"]
    assert found and found[0].severity == "high"


def test_prompt_injection_ignores_ordinary_tool_output():
    rows = [
        {"role": "user", "content": "read the docs"},
        {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "read", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "To configure the client, set the timeout in config.toml."},
        {"role": "assistant", "content": "Set the timeout in config.toml."},
    ]
    run = parse_text("\n".join(json.dumps(r) for r in rows))
    assert run_all(run) == []


def test_token_budget(fixture_path):
    found = [f for f in findings_for(fixture_path("claude_code_healthy.jsonl"), token_budget=1000)
             if f.detector == "token_runaway"]
    assert found and found[0].title == "Token budget exceeded"


def test_silent_stop_on_length_cut():
    rows = [
        {"role": "user", "content": "write the report"},
        {"choices": [{"message": {"role": "assistant", "content": "The report covers"}, "finish_reason": "length"}]},
    ]
    found = run_all(parse_text("\n".join(json.dumps(r) for r in rows)))
    assert [f.title for f in found] == ["Final answer cut off by a length limit"]


def test_silent_stop_on_announced_but_missing_work():
    rows = [
        {"role": "user", "content": "fix the build"},
        {"role": "assistant", "content": "I'll now run the build again and check the output."},
    ]
    found = run_all(parse_text("\n".join(json.dumps(r) for r in rows)))
    assert [(f.detector, f.severity) for f in found] == [("silent_stop", "medium")]


def test_text_log_killed_process():
    text = "2026-01-15 10:00:00 INFO step 1\n2026-01-15 10:00:05 INFO worker exited with code 137 (Killed)\n"
    found = run_all(parse_text(text))
    assert [f.detector for f in found] == ["silent_stop"]


def test_compaction_is_low_severity():
    rows = [
        {"type": "user", "uuid": "a", "message": {"role": "user", "content": "go"}},
        {"type": "system", "uuid": "b", "subtype": "compact_boundary", "content": "Conversation compacted"},
        {"type": "assistant", "uuid": "c", "message": {"role": "assistant", "content": [{"type": "text", "text": "Done."}]}},
    ]
    found = run_all(parse_text("\n".join(json.dumps(r) for r in rows)))
    assert [(f.detector, f.severity) for f in found] == [("context_overflow", "low")]


def test_user_messages_do_not_trigger_error_detectors():
    rows = [
        {"role": "user", "content": "Why do I get HTTP 401 Unauthorized and 429 Too Many Requests?"},
        {"role": "assistant", "content": "Your key has expired; create a new one."},
    ]
    assert run_all(parse_text("\n".join(json.dumps(r) for r in rows))) == []
