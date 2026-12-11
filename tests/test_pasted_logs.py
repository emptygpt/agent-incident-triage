"""Log shapes found in public bug reports, reproduced with synthetic fixtures.

Running the CLI on logs that people attached to or pasted into public GitHub
issues showed these gaps. The real logs are not in this repository; each
fixture here is made up and reproduces one shape.
"""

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
