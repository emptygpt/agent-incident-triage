"""Strip credentials and personal details from a log before it is shared.

Used by ``agent-incident-triage redact``. Everything here is regular expressions
plus a few checks (IP addresses must parse, long blobs must look random), so it
can miss things a person would spot and can occasionally hide harmless text.

JSON is handled string by string: in a JSONL line or a JSON document, each string
literal is decoded, redacted and written back only if it changed, so the output
stays valid JSON with the same line structure and the triage parsers can still
read it. Other lines are redacted as plain text.

Each distinct secret gets its own numbered placeholder, for example
``[REDACTED:email:2]``: the same value is replaced by the same placeholder
everywhere in the file, so a reader (and the loop detectors) can still see that
two tool calls used the same key or address. Home directories become ``~``.
"""

from __future__ import annotations

import ipaddress
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable

PLACEHOLDER_PREFIX = "[REDACTED"

# Category name -> one-line description, in the order the rules run.
CATEGORIES: dict[str, str] = dict([
    ("private_key", "PEM private key blocks"),
    ("url_credentials", "user:password@ in URLs"),
    ("anthropic_key", "Anthropic API keys (sk-ant-...)"),
    ("openai_key", "OpenAI API keys (sk-..., sk-proj-...)"),
    ("aws_key", "AWS access key ids (AKIA..., ASIA...)"),
    ("github_token", "GitHub tokens (ghp_, gho_, ghu_, ghs_, ghr_, github_pat_)"),
    ("google_key", "Google API keys (AIza...), OAuth tokens (ya29.) and client secrets (GOCSPX-)"),
    ("slack_token", "Slack tokens (xoxb-, xoxp-, ...)"),
    ("jwt", "JSON Web Tokens (eyJ...eyJ...)"),
    ("bearer_token", "Authorization: Bearer and Basic credentials"),
    ("secret_value", "values of fields named like api_key, secret, token, password, authorization, cookie"),
    ("email", "email addresses"),
    ("ip", "IPv4 and IPv6 addresses (not loopback)"),
    ("home_path", "home directories (/Users/NAME, /home/NAME, C:\\Users\\NAME) become ~"),
    ("base64_blob", "long random-looking base64 strings (images, encrypted payloads, unknown tokens)"),
])

DEFAULT_MIN_BLOB = 40
BLOB_MIN_ENTROPY = 4.5


def _left(chars: str) -> str:
    """Start-of-token guard: not after one of ``chars`` or a backslash, but allowed right
    after an escape such as ``\\n`` that sits inside a string which itself holds JSON."""
    return rf"(?:(?<![\\{chars}])|(?<=\\[nrt]))"


_W = "A-Za-z0-9_"


@dataclass
class Rule:
    category: str
    pattern: re.Pattern[str]
    group: int = 0  # the part of the match that is secret
    accept: Callable[[str], bool] | None = None
    replace_with: str | None = None  # fixed text instead of a numbered placeholder


@dataclass
class Hit:
    category: str
    line: int
    value: str


@dataclass
class Result:
    text: str
    hits: list[Hit] = field(default_factory=list)

    def counts(self) -> Counter[str]:
        return Counter(hit.category for hit in self.hits)

    def distinct(self) -> Counter[str]:
        return Counter(category for category, _ in {(hit.category, hit.value) for hit in self.hits})


# --------------------------------------------------------------------------- checks


def _entropy(value: str) -> float:
    counts = Counter(value)
    total = len(value)
    return -sum(n / total * math.log2(n / total) for n in counts.values())


def _looks_random(value: str) -> bool:
    core = value.rstrip("=")
    return (any(c.isupper() for c in core) and any(c.islower() for c in core) and any(c.isdigit() for c in core)
            and _entropy(core) >= BLOB_MIN_ENTROPY)


def _is_ipv4(value: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(value)
    except ValueError:
        return False
    return not (addr.is_loopback or addr.is_unspecified)


def _is_ipv6(value: str) -> bool:
    if sum(1 for part in value.split(":") if part) < 3:  # "::2" in a slice, "a::b" in C++
        return False
    try:
        addr = ipaddress.IPv6Address(value)
    except ValueError:
        return False
    return not (addr.is_loopback or addr.is_unspecified)


_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")


def _is_email(value: str) -> bool:
    local, _, domain = value.rpartition("@")
    return local.lower() != "git" and not domain.lower().endswith(_IMAGE_SUFFIXES)  # git@host:repo, logo@2x.png


def _not_placeholder(value: str) -> bool:
    return not value.startswith(PLACEHOLDER_PREFIX) and value.strip("*xX•.-_ ") != ""


_NOT_HOMES = {"shared", "public", "default", "all users", "default user"}


def _is_home_name(value: str) -> bool:
    return value.lower() not in _NOT_HOMES and not value.startswith(PLACEHOLDER_PREFIX)


# --------------------------------------------------------------------------- rules

_SECRET_NAME = (
    r"(?:api[_-]?key|apikey|secret(?:[_-]?(?:access[_-]?)?key)?|client[_-]?secret"
    r"|(?:access|refresh|auth|session|id|bearer|security)[_-]?token|token|password|passwd|private[_-]?key)"
)

RULES: list[Rule] = [
    Rule("private_key", re.compile(
        r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----.*?-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----", re.S)),
    Rule("url_credentials", re.compile(r"(?<=://)([^\s/:@\"'<>\\]+:[^\s/@\"'<>\\]+)@"), group=1,
         accept=_not_placeholder),
    Rule("anthropic_key", re.compile(_left(_W + "-") + r"sk-ant-[A-Za-z0-9_\-]{20,}")),
    Rule("openai_key", re.compile(_left(_W + "-") + r"sk-(?!ant-)(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,}")),
    Rule("aws_key", re.compile(_left(_W) + r"(?:AKIA|ASIA|ABIA|ACCA)[A-Z0-9]{16}(?![A-Za-z0-9])")),
    Rule("github_token", re.compile(
        _left(_W) + r"(?:gh[pousr]_[A-Za-z0-9]{36,255}|github_pat_[A-Za-z0-9_]{22,255})(?![A-Za-z0-9_])")),
    Rule("google_key", re.compile(
        _left(_W + "-") + r"(?:AIza[0-9A-Za-z_\-]{35}|ya29\.[0-9A-Za-z_\-]{20,}|GOCSPX-[0-9A-Za-z_\-]{20,})")),
    Rule("slack_token", re.compile(_left(_W) + r"xox[abposr]-[A-Za-z0-9\-]{10,}")),
    Rule("jwt", re.compile(_left(_W + "-") + r"eyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]*")),
    Rule("bearer_token", re.compile(r"(?i)" + _left(_W) + r"bearer\s+([A-Za-z0-9._~+/\-]{8,}=*)"), group=1,
         accept=_not_placeholder),
    Rule("bearer_token", re.compile(
        r"(?i)" + _left(_W) + r"authorization[\"']?\s*[:=]\s*[\"']?basic\s+([A-Za-z0-9+/]{8,}={0,2})"), group=1),
    Rule("secret_value", re.compile(
        r"(?i)" + _left(_W + ".-") + r"[A-Za-z0-9_.\-]*?" + _SECRET_NAME
        + r"[\"']?\s*[:=]\s*[\"']?(?!\[REDACTED)([^\s\"'`,;{}\[\]<>()\\]{6,})"), group=1, accept=_not_placeholder),
    Rule("email", re.compile(
        _left(r"A-Za-z0-9._%+\-") + r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}"
        r"(?![A-Za-z0-9\-])"), accept=_is_email),
    Rule("ip", re.compile(_left(_W + ".") + r"(?:\d{1,3}\.){3}\d{1,3}(?![A-Za-z0-9_]|\.\d)"), accept=_is_ipv4),
    Rule("ip", re.compile(_left(_W + ":.") + r"(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:])"),
         accept=_is_ipv6),
    Rule("home_path", re.compile(
        r"(?i)" + _left(_W) + r"[A-Z]:(?:\\\\|\\|/)(?:Users|Documents and Settings)(?:\\\\|\\|/)"
        r"([^\\/\s\"'`:;,|<>]+)"), group=1, accept=_is_home_name, replace_with="~"),
    Rule("home_path", re.compile(_left(_W + ".~-") + r"/(?:Users|home)/([^/\s\"'`:;,|<>()\[\]{}\\]+)"),
         group=1, accept=_is_home_name, replace_with="~"),
]

# Claude Code names project folders after the path: /Users/alice/shop -> -Users-alice-shop.
# A name with a dash in it is only caught whole once it has been seen in a normal path.
def _dashed_pattern(names: set[str]) -> re.Pattern[str]:
    known = "".join(re.escape(n) + "|" for n in sorted(names, key=len, reverse=True))
    return re.compile(_left(_W + "-") + rf"-(?:Users|home)-({known}[A-Za-z0-9_.]+)(?=-|[/\\\s\"']|$)")


_DASHED_HOME = _dashed_pattern(set())

_BLOB_CHARS = "A-Za-z0-9+/_\\-"
_BLOB_CACHE: dict[int, re.Pattern[str]] = {}


def _blob_rule(min_len: int) -> Rule:
    if min_len not in _BLOB_CACHE:
        _BLOB_CACHE[min_len] = re.compile(
            _left(_BLOB_CHARS) + rf"[{_BLOB_CHARS}]{{{min_len},}}={{0,2}}(?![{_BLOB_CHARS}=])")
    return Rule("base64_blob", _BLOB_CACHE[min_len], accept=_looks_random)


# --------------------------------------------------------------------------- engine

_JSON_STRING = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"', re.S)
_SECRET_KEY = re.compile(r"(?i)^(?:.*[_.\-])?(?:" + _SECRET_NAME[3:-1] + r"|authorization|cookie|set-cookie)$")


class Redactor:
    """Redacts text and remembers which placeholder each distinct value got."""

    def __init__(self, keep: set[str] | frozenset[str] = frozenset(), min_blob: int = DEFAULT_MIN_BLOB) -> None:
        unknown = set(keep) - set(CATEGORIES)
        if unknown:
            raise ValueError(f"unknown categories: {', '.join(sorted(unknown))}")
        if min_blob < 16:
            raise ValueError("--min-blob must be at least 16")
        self.keep = set(keep)
        self.rules = [r for r in RULES + [_blob_rule(min_blob)] if r.category not in self.keep]
        self.numbers: dict[str, dict[str, int]] = {}
        self.home_names: set[str] = set()
        self.hits: list[Hit] = []
        self._dashed_re = _DASHED_HOME

    # -- placeholders

    def placeholder(self, category: str, value: str) -> str:
        seen = self.numbers.setdefault(category, {})
        if value not in seen:
            seen[value] = len(seen) + 1
        return f"{PLACEHOLDER_PREFIX}:{category}:{seen[value]}]"

    # -- plain text

    def text(self, value: str, line: int) -> str:
        for rule in self.rules:
            value = rule.pattern.sub(lambda m, r=rule: self._replace(m, r, line), value)
        if "home_path" not in self.keep:
            value = self._dashed_re.sub(lambda m: self._dashed(m, line), value)
        return value

    def _replace(self, m: re.Match[str], rule: Rule, line: int) -> str:
        secret = m.group(rule.group)
        if rule.accept and not rule.accept(secret):
            return m.group(0)
        self.hits.append(Hit(rule.category, line, secret))
        if rule.category == "home_path":
            self.home_names.add(secret)
            return "~"
        new = rule.replace_with or self.placeholder(rule.category, secret)
        if rule.group == 0:
            return new
        whole, start = m.group(0), m.start(0)
        return whole[: m.start(rule.group) - start] + new + whole[m.end(rule.group) - start:]

    def _dashed(self, m: re.Match[str], line: int) -> str:
        name = m.group(1)
        if not _is_home_name(name):
            return m.group(0)
        self.hits.append(Hit("home_path", line, name))
        return "-~"

    # -- JSON

    def json_text(self, value: str, first_line: int) -> str:
        """Redact every string literal in JSON text; non-string tokens are left as they are."""
        out: list[str] = []
        pos = 0
        pending_key: str | None = None
        key_end = -1
        line, counted = first_line, 0
        for m in _JSON_STRING.finditer(value):
            literal = m.group(0)
            line += value.count("\n", counted, m.start())
            counted = m.start()
            try:
                decoded = json.loads(literal)
            except ValueError:
                continue
            is_value_of = pending_key if (pending_key is not None and value[key_end:m.start()].strip() == ":") else None
            pending_key = None
            after = value[m.end():m.end() + 64].lstrip()
            if after.startswith(":"):
                pending_key, key_end = decoded, m.end()
            if (is_value_of is not None and "secret_value" not in self.keep and _SECRET_KEY.match(is_value_of)
                    and len(decoded) >= 6 and _not_placeholder(decoded)):
                self.hits.append(Hit("secret_value", line, decoded))
                new = self.placeholder("secret_value", decoded)
            else:
                new = self.text(decoded, line)
            if new != decoded:
                out.append(value[pos:m.start()])
                out.append(json.dumps(new, ensure_ascii=literal.isascii()))
                pos = m.end()
        out.append(value[pos:])
        return "".join(out)

    # -- whole files

    def learn_home_names(self, content: str) -> None:
        if "home_path" in self.keep:
            return
        for rule in RULES:
            if rule.category == "home_path":
                for m in rule.pattern.finditer(content):
                    if _is_home_name(m.group(1)):
                        self.home_names.add(m.group(1))
        self._dashed_re = _dashed_pattern({n for n in self.home_names if re.fullmatch(r"[A-Za-z0-9_.\-]+", n)})

    def file(self, content: str) -> Result:
        """Redact a whole log. JSON documents and JSONL lines stay valid JSON."""
        self.hits = []
        self.learn_home_names(content)
        stripped = content.lstrip()
        if stripped[:1] in ("[", "{") and _is_json(content):
            text = self.json_text(content, 1)
        else:
            parts = []
            # Split on \n only: other line separators can sit inside a JSON string.
            for number, line in enumerate(content.split("\n"), start=1):
                body = line[:-1] if line.endswith("\r") else line
                ending = line[len(body):] + "\n"
                if body.lstrip()[:1] in ("[", "{") and _is_json(body):
                    parts.append(self.json_text(body, number) + ending)
                else:
                    parts.append(self.text(body, number) + ending)
            text = "".join(parts)[:-1]  # the split added one \n too many
        return Result(text, list(self.hits))


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def redact_file_text(content: str, *, keep: set[str] | frozenset[str] = frozenset(),
                     min_blob: int = DEFAULT_MIN_BLOB) -> Result:
    """Redact ``content`` (a whole log file) and return the new text and what was found."""
    return Redactor(keep, min_blob).file(content)


# Categories whose first few characters are a public prefix (sk-p, AKIA, ghp_, eyJh), safe to show.
_PREFIXED = {"private_key", "anthropic_key", "openai_key", "aws_key", "github_token", "google_key", "slack_token",
             "jwt", "base64_blob"}


def mask(category: str, value: str) -> str:
    """A preview that does not give the value away: a public prefix at most, and the length."""
    shown = value[:4] if category in _PREFIXED else ""
    return f"{shown}… ({len(value)} chars)"
