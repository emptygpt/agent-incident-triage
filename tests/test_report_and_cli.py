import subprocess
import sys
from pathlib import Path

from agent_incident_triage import __version__
from agent_incident_triage.cli import main
from agent_incident_triage.detectors import run_all
from agent_incident_triage.parsers import load, parse_text
from agent_incident_triage.report import redact, render

ROOT = Path(__file__).resolve().parent.parent


def test_report_sections(fixture_path):
    run = load(fixture_path("claude_code_tool_loop.jsonl"))
    text = render(run, run_all(run))
    for heading in ("# Agent incident triage report", "## Summary", "## Findings", "## Timeline",
                    "## What this tool cannot tell you"):
        assert heading in text
    assert "### F1 [HIGH] Tool-call loop" in text


def test_report_quotes_exact_log_lines(fixture_path):
    path = fixture_path("text_auth_failure.log")
    text = render(load(path), run_all(load(path)))
    exact = Path(path).read_text(encoding="utf-8").splitlines()[2]
    assert f"L3: {exact}" in text


def test_report_shows_only_file_name_not_path(fixture_path):
    run = load(fixture_path("openai_silent_stop.jsonl"))
    text = render(run, run_all(run))
    assert "`openai_silent_stop.jsonl`" in text
    assert str(Path(fixture_path("x")).parent) not in text


def test_healthy_report(fixture_path):
    run = load(fixture_path("claude_code_healthy.jsonl"))
    assert "No known failure pattern found." in render(run, run_all(run))


def test_secrets_in_evidence_are_redacted():
    fake_key = "sk-" + "a1B2" * 8  # built at runtime so no key-shaped string sits in the repo
    line = f"2026-01-15 10:00:00 ERROR HTTP 401 Unauthorized: invalid api key {fake_key}"
    run = parse_text(line)
    text = render(run, run_all(run))
    assert fake_key not in text
    assert "[REDACTED]" in text
    assert fake_key in render(run, run_all(run), redact_secrets=False)


def test_redact_assignments():
    assert redact("password=hunter2hunter2") == "password=[REDACTED]"
    assert redact('"token": "abcdefgh12345678"') == '"token": "[REDACTED]"'


def test_cli_writes_report_and_exit_codes(fixture_path, tmp_path, capsys):
    out = tmp_path / "report.md"
    assert main([fixture_path("openai_silent_stop.jsonl"), "-o", str(out)]) == 0
    assert "Silent stop" in out.read_text(encoding="utf-8")
    assert main([fixture_path("openai_silent_stop.jsonl"), "--fail-on", "high", "-o", str(out)]) == 1
    assert main([fixture_path("openai_silent_stop.jsonl"), "--fail-on", "critical", "-o", str(out)]) == 0
    assert main([fixture_path("claude_code_healthy.jsonl"), "--fail-on", "low", "-o", str(out)]) == 0
    assert main([str(tmp_path / "missing.jsonl")]) == 2


def test_cli_multiple_files(fixture_path, capsys):
    main([fixture_path("openai_rate_limit.jsonl"), fixture_path("text_auth_failure.log")])
    out = capsys.readouterr().out
    assert out.count("# Agent incident triage report") == 2


def test_python_dash_m(fixture_path):
    result = subprocess.run(
        [sys.executable, "-m", "agent_incident_triage", fixture_path("claude_code_prompt_injection.jsonl")],
        capture_output=True, text=True, cwd=ROOT, check=True,
    )
    assert "[CRITICAL] Possible prompt injection" in result.stdout


def test_version(capsys):
    try:
        main(["--version"])
    except SystemExit as exc:
        assert exc.code == 0
    assert __version__ in capsys.readouterr().out
