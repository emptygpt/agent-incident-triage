"""The examples gallery: each log still gives the result its README describes."""

from pathlib import Path

import pytest

from agent_incident_triage.detectors import Settings, run_all
from agent_incident_triage.parsers import load

GALLERY = Path(__file__).resolve().parent.parent / "examples" / "gallery"

CASES = [
    ("terraform_destroy.jsonl", "claude-code", {}, set()),
    ("prompt_injection_exfil.jsonl", "codex", {}, {"prompt_injection"}),
    ("stop_hook_loop.jsonl", "claude-code", {}, {"tool_loop", "repeated_error"}),
    ("support_email_loop.log", "text", {}, {"tool_loop"}),
    ("runaway_cost.jsonl", "openai", {"token_budget": 250_000}, {"token_runaway"}),
]


@pytest.mark.parametrize("name, fmt, settings, expected", CASES, ids=[c[0] for c in CASES])
def test_gallery_example(name, fmt, settings, expected):
    run = load(str(GALLERY / name))
    assert run.fmt == fmt
    detectors = {f.detector for f in run_all(run, Settings(**settings))}
    if expected:
        assert expected <= detectors
    else:
        assert not detectors  # the gallery README says this one is not flagged


def test_gallery_prompt_injection_is_critical():
    run = load(str(GALLERY / "prompt_injection_exfil.jsonl"))
    hits = [f for f in run_all(run) if f.detector == "prompt_injection"]
    assert hits and hits[0].severity == "critical"


def test_gallery_email_loop_counts_every_send():
    run = load(str(GALLERY / "support_email_loop.log"))
    loop = next(f for f in run_all(run) if f.detector == "tool_loop")
    assert "`send_email` repeated 20×" in loop.title
