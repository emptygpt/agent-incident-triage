"""Tests for ``agent-incident-triage redact``.

No key- or token-shaped string is written in this file or in any fixture: every fake
credential is assembled at test time from obviously fake parts, so secret scanners
have nothing to find in the repository.
"""

import base64
import json
import random
import string
import subprocess
import sys
from pathlib import Path

import pytest

from agent_incident_triage.cli import main
from agent_incident_triage.detectors import run_all
from agent_incident_triage.parsers import load
from agent_incident_triage.redaction import CATEGORIES, redact_file_text

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
SHARE = "claude_code_share_logs.jsonl"


def _fill(n: int, alphabet: str = string.ascii_letters + string.digits, seed: int = 0) -> str:
    rng = random.Random(seed)
    return "".join(rng.choice(alphabet) for _ in range(n))


def fake(kind: str, seed: int = 0) -> str:
    """Fake credentials in the right shape, built at run time."""
    if kind == "openai_key":
        return "sk-" + "proj-" + "FAKE" + _fill(44, seed=seed)
    if kind == "anthropic_key":
        return "sk-" + "ant-" + "api03-" + "FAKE" + _fill(76, seed=seed) + "AA"
    if kind == "aws_key":
        return "AK" + "IA" + "FAKE" + _fill(12, string.ascii_uppercase + string.digits, seed)
    if kind == "github_token":
        return "gh" + "p_" + "FAKE" + _fill(32, seed=seed)
    if kind == "github_pat":
        return "github_" + "pat_" + "FAKE" + _fill(78, string.ascii_letters + string.digits + "_", seed)
    if kind == "google_key":
        return "AI" + "za" + "FAKE" + _fill(31, seed=seed)
    if kind == "slack_token":
        return "xo" + "xb-" + "0000-FAKE-" + _fill(24, seed=seed)
    if kind == "jwt":
        head = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
        body = base64.urlsafe_b64encode(b'{"sub":"fake-user","iat":1700000000}').decode().rstrip("=")
        return f"{head}.{body}.{_fill(43, seed=seed)}"
    if kind == "blob":
        rng = random.Random(seed)
        return base64.b64encode(bytes(rng.randrange(256) for _ in range(300))).decode()
    if kind == "opaque":
        return "FAKE" + _fill(28, seed=seed)
    raise KeyError(kind)


def redacted(text: str, **kw) -> str:
    return redact_file_text(text, **kw).text


# --------------------------------------------------------------------------- what it removes

KEY_CASES = [
    ("openai_key", "openai_key", "OPENAI_API_KEY={}"),
    ("anthropic_key", "anthropic_key", "using {} for this run"),
    ("aws_key", "aws_key", "aws_access_key_id {}"),
    ("github_token", "github_token", "remote https://{}@github.example/repo"),
    ("github_token", "github_pat", "GH token {} loaded"),
    ("google_key", "google_key", "maps key {}"),
    ("slack_token", "slack_token", "slack {}"),
    ("jwt", "jwt", "id {} expired"),
    ("base64_blob", "blob", "data:image/png;base64,{}"),
]


@pytest.mark.parametrize("category,kind,template", KEY_CASES)
def test_credential_shapes_are_removed(category, kind, template):
    secret = fake(kind)
    out = redacted(template.format(secret) + "\n")
    assert secret not in out
    assert out == template.format(f"[REDACTED:{category}:1]") + "\n"


def test_bearer_url_credentials_and_named_values():
    token = fake("opaque")
    word = "hunter" + "22" + "x"
    line = (f"curl -H 'Authorization: Bearer {token}' https://bob:{word}@api.example.com/v1 "
            f"&& export DB_PASS" + f"WORD={word}9\n")
    out = redacted(line)
    assert token not in out and word not in out
    assert "Authorization: Bearer [REDACTED:bearer_token:1]" in out
    assert "https://[REDACTED:url_credentials:1]@api.example.com" in out
    assert "[REDACTED:secret_value:1]" in out


def test_json_fields_named_like_secrets():
    row = {"headers": {"x-api-key": fake("opaque", 1), "Authorization": "Basic " + fake("opaque", 2)},
           "client_secret": fake("opaque", 3), "input_tokens": 1234, "max_tokens": 4096, "token_type": "bearer"}
    out = json.loads(redacted(json.dumps(row) + "\n"))
    assert out["headers"]["x-api-key"].startswith("[REDACTED:secret_value:")
    assert out["headers"]["Authorization"].startswith("[REDACTED:")
    assert out["client_secret"].startswith("[REDACTED:secret_value:")
    assert out["input_tokens"] == 1234 and out["max_tokens"] == 4096 and out["token_type"] == "bearer"


def test_private_key_block_in_a_json_string():
    pem = ("-----BEGIN " + "PRIVATE KEY-----\n" + "\n".join(_fill(64, seed=i) for i in range(4))
           + "\n-----END " + "PRIVATE KEY-----")
    out = json.loads(redacted(json.dumps({"content": "key file:\n" + pem}) + "\n"))
    assert out["content"] == "key file:\n[REDACTED:private_key:1]"


def test_emails_ips_and_home_paths():
    text = ("mail alice@example.com and bob.smith+ci@mail.example.org\n"
            "connect 10.0.12.7:22 via 203.0.113.9 and 2001:db8::42 and fd12:3456:789a::7\n"
            "cwd /Users/alice/shop, /home/bob/app, C:\\Users\\carol\\proj and /Users/Shared/x\n"
            "~/.claude/projects/-Users-alice-shop/session.jsonl\n")
    out = redacted(text)
    for gone in ("alice@example.com", "bob.smith", "10.0.12.7", "203.0.113.9", "2001:db8::42", "fd12:3456:789a::7",
                 "/Users/alice", "/home/bob", "carol", "-Users-alice-"):
        assert gone not in out, gone
    assert "cwd ~/shop, ~/app, ~\\proj and /Users/Shared/x" in out
    assert "projects/-~-shop/session.jsonl" in out
    assert "[REDACTED:ip:1]:22" in out


def test_a_home_name_with_a_dash_is_removed_whole():
    text = json.dumps({"cwd": "/Users/alice-smith/shop",
                       "file": "/Users/x/.claude/projects/-Users-alice-smith-shop/a.jsonl"}) + "\n"
    out = json.loads(redacted(text))
    assert out["cwd"] == "~/shop"
    assert out["file"] == "~/.claude/projects/-~-shop/a.jsonl"


def test_harmless_text_is_left_alone():
    text = ("127.0.0.1 ::1 0.0.0.0 at 10:00:02, slice a[::2], std::vector, Chrome/120.0.6099.109, "
            "MAC aa:bb:cc:dd:ee:ff, sha256 e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855, "
            "uuid 00000000-0000-4000-8000-000000000003, git@github.com:org/repo.git, logo@2x.png, "
            "risk-assessment-for-the-quarterly-report, /usr/local/lib/python3.12/site-packages/agent_incident_triage, "
            "the token expired, input_tokens: 1200, toolu_01, msg_0002\n")
    result = redact_file_text(text)
    assert result.hits == [], result.hits
    assert result.text == text


def test_keep_leaves_a_category_alone():
    text = "alice@example.com from 10.0.12.7\n"
    out = redacted(text, keep={"ip"})
    assert "10.0.12.7" in out and "alice@example.com" not in out
    with pytest.raises(ValueError):
        redact_file_text(text, keep={"nope"})


# --------------------------------------------------------------------------- keeping the log usable


def test_same_value_same_placeholder():
    a, b = fake("openai_key", 1), fake("openai_key", 2)
    out = redacted(f"{a}\n{b}\n{a}\nx@example.com y@example.com x@example.com\n")
    assert out.splitlines()[:3] == ["[REDACTED:openai_key:1]", "[REDACTED:openai_key:2]", "[REDACTED:openai_key:1]"]
    assert out.splitlines()[3] == "[REDACTED:email:1] [REDACTED:email:2] [REDACTED:email:1]"


def test_secret_after_an_escape_inside_nested_json():
    key = fake("openai_key")
    inner = json.dumps({"env": {"OPENAI": key}, "note": "line\n" + key})  # JSON text inside a tool result
    row = {"type": "user", "message": {"content": [{"type": "tool_result", "content": inner + "\n" + key}]}}
    line = json.dumps(row)
    out = redacted(line + "\n")
    assert key not in out
    assert json.loads(out)  # still valid JSON
    assert json.loads(json.loads(out)["message"]["content"][0]["content"].split("\n")[0])


def test_ascii_escaped_json_keeps_its_style():
    row = {"text": "café alice@example.com", "other": "naïve"}
    line = json.dumps(row)  # ensure_ascii=True: \u00e9
    out = redacted(line + "\n").rstrip("\n")
    assert out.isascii() and "\\u00e9" in out and "\\u00ef" in out
    assert json.loads(out) == {"text": "café [REDACTED:email:1]", "other": "naïve"}


def test_pretty_printed_json_stays_valid_with_the_same_lines():
    doc = json.dumps({"runs": [{"id": "r1", "inputs": {"email": "alice@example.com", "path": "/home/alice/x"}}]},
                     indent=2) + "\n"
    out = redacted(doc)
    assert out.count("\n") == doc.count("\n")
    parsed = json.loads(out)
    assert parsed["runs"][0]["inputs"] == {"email": "[REDACTED:email:1]", "path": "~/x"}


def test_line_endings_and_untouched_lines_are_kept():
    text = "plain line\r\nmail alice@example.com\r\nlast line without newline"
    out = redacted(text)
    assert out == "plain line\r\nmail [REDACTED:email:1]\r\nlast line without newline"


def test_redacting_twice_changes_nothing():
    first = redacted((FIXTURES / SHARE).read_text(encoding="utf-8"))
    second = redact_file_text(first)
    assert second.text == first and second.hits == []


def test_fixture_is_redacted_and_stays_valid_jsonl():
    original = (FIXTURES / SHARE).read_text(encoding="utf-8")
    result = redact_file_text(original)
    for gone in ("alice@example.com", "ops@example.com", "10.0.12.7", "192.168.1.20", "fd12:3456:789a::7",
                 "/Users/alice", "-Users-alice-"):
        assert gone in original and gone not in result.text, gone
    assert result.counts() == {"email": 2, "ip": 7, "home_path": 15}
    assert result.distinct() == {"email": 2, "ip": 3, "home_path": 1}
    lines_in, lines_out = original.splitlines(), result.text.splitlines()
    assert len(lines_in) == len(lines_out)
    for before, after in zip(lines_in, lines_out):
        assert json.loads(after).keys() == json.loads(before).keys()


def test_triage_reads_redacted_logs_the_same(tmp_path):
    """Every fixture, redacted, must produce the same findings as the original."""
    for path in sorted(FIXTURES.iterdir()):
        if path.suffix == ".py" or not path.is_file():
            continue
        clean = tmp_path / path.name
        clean.write_text(redacted(path.read_text(encoding="utf-8")), encoding="utf-8")
        before = [(f.detector, f.severity, f.title) for f in run_all(load(str(path)))]
        after = [(f.detector, f.severity, f.title) for f in run_all(load(str(clean)))]
        assert before == after, path.name
        run_before, run_after = load(str(path)), load(str(clean))
        assert (run_after.fmt, len(run_after.events), run_after.skipped_lines) == \
            (run_before.fmt, len(run_before.events), run_before.skipped_lines), path.name


def test_fixtures_without_secrets_are_unchanged():
    for path in sorted(FIXTURES.iterdir()):
        if path.suffix == ".py" or path.name == SHARE or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        assert redacted(text) == text, path.name


def test_every_category_is_documented_in_the_readme():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.split("## Share logs safely", 1)[1].split("\n## ", 1)[0]
    for category in CATEGORIES:
        assert f"`{category}`" in section, category


# --------------------------------------------------------------------------- command line


def _secret_log(tmp_path: Path) -> Path:
    row = {"type": "user", "cwd": "/Users/alice/shop",
           "message": {"role": "user", "content": f"use {fake('anthropic_key')} and mail alice@example.com"}}
    path = tmp_path / "run.jsonl"
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    return path


def test_cli_redacts_to_a_file_and_prints_a_summary(tmp_path, capsys):
    src, out = _secret_log(tmp_path), tmp_path / "run.redacted.jsonl"
    assert main(["redact", str(src), "-o", str(out)]) == 0
    err = capsys.readouterr().err
    assert "Redacted 3 item(s), 3 distinct value(s)" in err
    for category in ("anthropic_key", "email", "home_path"):
        assert category in err
    assert "Wrote" in err and "can miss things" in err
    assert "sk-" not in out.read_text(encoding="utf-8")
    assert "FAKE" not in err  # the summary never prints a secret


def test_cli_check_exit_codes(tmp_path, capsys):
    src, out = _secret_log(tmp_path), tmp_path / "clean.jsonl"
    assert main(["redact", "--check", str(src)]) == 1
    report = capsys.readouterr().out
    assert "3 item(s) still look sensitive" in report and "L1" in report and "anthropic_key" in report
    assert "FAKE" not in report  # values are masked
    assert main(["redact", str(src), "-o", str(out), "-q"]) == 0
    assert capsys.readouterr().err == ""
    assert main(["redact", "--check", str(out)]) == 0
    assert "clean" in capsys.readouterr().out
    assert main(["redact", "--check", str(out), str(src)]) == 1
    assert main(["redact", "--check", "--keep", "anthropic_key,email,base64_blob", "--keep", "home_path", str(src)]) == 0


def test_cli_redact_errors(tmp_path, capsys):
    src = _secret_log(tmp_path)
    assert main(["redact", str(tmp_path / "missing.jsonl")]) == 2
    for argv in (["redact", str(src), str(src)], ["redact", "--keep", "nope", str(src)],
                 ["redact", "--check", "-o", str(tmp_path / "x"), str(src)], ["redact", "--min-blob", "4", str(src)]):
        with pytest.raises(SystemExit) as exc:
            main(argv)
        assert exc.value.code == 2


def test_cli_redact_stdin_to_stdout_with_python_dash_m(tmp_path):
    src = _secret_log(tmp_path)
    result = subprocess.run([sys.executable, "-m", "agent_incident_triage", "redact", "-"],
                            input=src.read_bytes(), capture_output=True, cwd=ROOT, check=True)
    out = result.stdout.decode("utf-8")
    assert json.loads(out)["cwd"] == "~/shop"
    assert "sk-" not in out and "alice@example.com" not in out
    assert "Redacted 3 item(s)" in result.stderr.decode("utf-8")


def test_redact_then_triage_end_to_end(tmp_path, capsys):
    out = tmp_path / "shared.jsonl"
    assert main(["redact", str(FIXTURES / SHARE), "-o", str(out), "-q"]) == 0
    assert main([str(out), "-o", str(tmp_path / "report.md")]) == 0
    report = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert "[CRITICAL] Authentication / permission failure" in report
    assert "alice@example.com" not in report and "10.0.12.7" not in report


def test_long_runs_do_not_slow_it_down():
    """Guards against regexes that rescan a run from every position (quadratic time)."""
    import time

    text = "\n".join(["x" * 200_000, "a." * 100_000, "a_" * 100_000 + "=", "1." * 100_000, "token " * 30_000]) + "\n"
    start = time.perf_counter()
    redact_file_text(text)
    assert time.perf_counter() - start < 5


def test_unicode_line_separators_inside_json_strings():
    row = {"text": "first second alice@example.com", "n": 1}
    line = json.dumps(row, ensure_ascii=False)
    out = redacted(line + "\n" + line + "\n")
    rows = [json.loads(x) for x in out.split("\n") if x]
    assert len(rows) == 2 and rows[0]["text"] == "first second [REDACTED:email:1]"
