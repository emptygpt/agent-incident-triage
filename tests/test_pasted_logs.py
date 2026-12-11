"""Log shapes found in public bug reports, reproduced with synthetic fixtures.

Running the CLI on logs that people attached to or pasted into public GitHub
issues showed these gaps. The real logs are not in this repository; each
fixture here is made up and reproduces one shape.
"""

import json

from agent_incident_triage.detectors import Settings, run_all
from agent_incident_triage.parsers import load


def findings_for(path, **settings):
    return run_all(load(path), Settings(**settings))


def by_detector(findings, name):
    return [f for f in findings if f.detector == name]


def test_console_errors_without_log_levels_are_errors(fixture_path):
    run = load(fixture_path("text_console_errors.log"))
    errors = [ev for ev in run.events if ev.kind == "error"]
    assert [ev.line_no for ev in errors] == [3, 9]
    assert errors[0].text.startswith("API Error: 400")
    assert errors[1].text == "example_agent.errors.PipelineError: tool result missing"
    header = next(ev for ev in run.events if ev.line_no == 4)
    assert header.kind == "log" and not header.is_error, "the traceback header is not a second error"


def test_console_traceback_ending_is_reported(fixture_path):
    stops = by_detector(findings_for(fixture_path("text_console_errors.log")), "silent_stop")
    assert stops and stops[0].evidence[0].event.line_no == 9


def test_plain_error_prefixes(tmp_path):
    log = tmp_path / "console.log"
    log.write_text(
        "Error: upstream API rate limit exceeded\n"
        "⚠  stream error: stream disconnected before completion; retrying 1/5 in 200ms…\n"
        "2026-01-15T10:00:00Z  INFO session_loop: example::core: Turn error: stream disconnected\n"
        "INFO tool call: search {\"q\": \"error: none\"}\n"
        "everything is fine, no errors here\n",
        encoding="utf-8",
    )
    kinds = [ev.kind for ev in load(str(log)).events]
    assert kinds == ["error", "error", "error", "tool_call", "log"]


def test_agents_sdk_max_turns_traceback(fixture_path):
    findings = findings_for(fixture_path("text_turn_limit.log"))
    limits = by_detector(findings, "turn_limit")
    assert len(limits) == 1 and limits[0].severity == "high"
    assert limits[0].evidence[0].event.text.startswith("agents.exceptions.MaxTurnsExceeded")
    assert not by_detector(findings, "silent_stop"), "the cap explains the stop; no second finding"


def test_langgraph_recursion_limit_line(tmp_path):
    log = tmp_path / "graph.log"
    log.write_text(
        "langgraph.errors.GraphRecursionError: Recursion limit of 25 reached without hitting a stop "
        "condition. You can increase the limit by setting the recursion_limit config key.\n",
        encoding="utf-8",
    )
    findings = findings_for(str(log))
    assert [f.detector for f in findings] == ["turn_limit"]


def test_crewai_iteration_limit_answer(tmp_path):
    log = tmp_path / "crew_log.txt"
    log.write_text(
        '2026-01-15 10:00:00: task_name="lookup", task="Find similar cases.", agent="Retriever", status="started"\n'
        '2026-01-15 10:00:20: task_name="lookup", task="Find similar cases.", agent="Retriever", '
        'status="completed", output="Agent stopped due to iteration limit or time limit."\n',
        encoding="utf-8",
    )
    run = load(str(log))
    assert run.fmt == "crewai"
    assert [f.detector for f in run_all(run, Settings())] == ["turn_limit"]


def test_model_mentioning_a_limit_is_not_a_stop(tmp_path):
    log = tmp_path / "chat.jsonl"
    log.write_text(
        '{"role": "user", "content": "Why did my graph fail?"}\n'
        '{"role": "assistant", "content": "A GraphRecursionError means the recursion limit of 25 reached its cap; '
        'add a stop condition."}\n',
        encoding="utf-8",
    )
    assert by_detector(findings_for(str(log)), "turn_limit") == []


def test_codex_style_retries_then_turn_error(fixture_path):
    findings = findings_for(fixture_path("text_retries_exhausted.log"))
    assert [f.detector for f in findings] == ["retries_exhausted"]
    finding = findings[0]
    lines = [e.event.line_no for e in finding.evidence] + finding.extra_lines
    assert lines == [2, 4, 6, 8, 10, 12], "five retries and the turn error they end on"
    assert "Turn error: stream disconnected" in finding.summary


def test_retries_that_recover_are_not_reported(tmp_path):
    log = tmp_path / "console.log"
    log.write_text(
        "⚠ stream error: connection reset; retrying 1/5 in 200ms…\n"
        "⚠ stream error: connection reset; retrying 2/5 in 410ms…\n"
        "Done. All tests pass.\n",
        encoding="utf-8",
    )
    assert findings_for(str(log)) == []


def test_wrapped_retry_lines_and_restarted_sequences(tmp_path):
    rows = []
    for _ in range(2):  # the user asks again, and the retries start over at 1/5
        for i, wait in enumerate(["190ms", "400ms", "780ms", "1.5s", "3.1s"], start=1):
            rows += ["⚠ stream error: stream disconnected before completion: Transport error: error",
                     f"decoding response body; retrying {i}/5 in {wait}…", ""]
        rows += ["🖐 stream disconnected before completion: Transport error: error decoding", "response body", "",
                 "user", "Please try again."]
    log = tmp_path / "console.log"
    log.write_text("\n".join(rows) + "\n", encoding="utf-8")
    findings = findings_for(str(log))
    assert [f.detector for f in findings] == ["retries_exhausted"], "no separate repeated-error finding"
    assert findings[0].count == 2


def test_durations_do_not_split_a_repeated_error(tmp_path):
    log = tmp_path / "tool.log"
    log.write_text(
        "".join(f"ERROR tool fetch_page failed: upstream timed out after {d}\n" for d in ["200ms", "1.5s", "30s"]),
        encoding="utf-8",
    )
    errors = [f for f in findings_for(str(log)) if f.detector == "repeated_error"]
    assert len(errors) == 1 and errors[0].count == 3


def test_pretty_printed_claude_records_with_notes(fixture_path):
    run = load(fixture_path("claude_code_pasted_excerpt.txt"))
    assert run.fmt == "claude-code"
    calls = [ev for ev in run.events if ev.kind == "tool_call"]
    assert [ev.line_no for ev in calls] == [3, 49, 92], "evidence points at the line each record starts on"
    assert any("pasted records" in note for note in run.notes)
    loops = by_detector(run_all(run, Settings()), "tool_loop")
    assert loops and loops[0].count == 3


def test_claude_records_in_a_json_array(fixture_path, tmp_path):
    rows = [json.loads(line) for line in open(fixture_path("claude_code_tool_loop.jsonl"), encoding="utf-8")]
    pasted = tmp_path / "excerpt.json"
    pasted.write_text(json.dumps(rows, indent=2), encoding="utf-8")
    run = load(str(pasted))
    assert run.fmt == "claude-code"
    assert by_detector(run_all(run, Settings()), "tool_loop")


def test_claude_streaming_usage_keeps_the_final_output_count(fixture_path):
    run = load(fixture_path("claude_code_streaming_usage.jsonl"))
    usage = [ev for ev in run.events if ev.kind == "usage"]
    assert [(ev.input_tokens, ev.output_tokens) for ev in usage] == [(41227, 310), (1, 40)]
    assert run_all(run, Settings()) == []


def test_plain_text_with_a_json_blob_stays_text(tmp_path):
    log = tmp_path / "app.log"
    log.write_text(
        "INFO starting\n{\n  \"config\": {\"retries\": 3}\n}\nINFO done\n",
        encoding="utf-8",
    )
    assert load(str(log)).fmt == "text"


def test_single_pasted_error_line_is_not_a_stopped_run(tmp_path):
    log = tmp_path / "issue.txt"
    log.write_text("Error: upstream API rate limit exceeded\n", encoding="utf-8")
    assert [f.detector for f in findings_for(str(log))] == ["rate_limit"]
