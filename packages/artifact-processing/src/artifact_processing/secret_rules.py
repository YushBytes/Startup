"""Looks for passwords and keys that were left in a project, with fixed rules.

A finding names the rule and the line, never the secret. Known formats block the file. A suspicious assignment is only
a warning, because it can be an example. A secret in an unknown format is not found.
"""

import math
import re
from collections import Counter
from collections.abc import Iterator

from artifact_processing.checks import Finding, Severity

VERSION = "2"

_KEY = re.compile(r"-----BEGIN (?:[A-Z0-9]{1,20} ){0,3}PRIVATE KEY(?: BLOCK)?-----")
_WHOLE_KEY = re.compile(_KEY.pattern + r"\s{0,4}(?:[A-Za-z-]{1,20}: [^\n]{0,80}\s{1,4}){0,3}[A-Za-z0-9+/]{40}")
_RULES: list[tuple[str, Severity, str, str]] = [
    ("aws_access_key", "critical", "An AWS access key", r"\b(?:AKIA|ASIA)[A-Z2-7]{16}\b"),
    ("github_token", "critical", "A GitHub token", r"\b(?:gh[pousr]_[A-Za-z0-9]{36,255}|github_pat_\w{22,255})\b"),
    ("gitlab_token", "critical", "A GitLab token", r"\bglpat-[\w-]{20,100}"),
    ("slack_token", "critical", "A Slack token", r"\bxox[abeoprs]-\d[\w-]{20,200}"),
    ("slack_webhook", "high", "A Slack webhook", r"hooks\.slack\.com/services/T\w{6,20}/B\w{6,20}/\w{16,40}"),
    ("stripe_key", "critical", "A live Stripe key", r"\b[sr]k_live_[A-Za-z0-9]{20,200}"),
    ("google_api_key", "high", "A Google API key", r"\bAIza[\w-]{35}(?![\w-])"),
    ("google_oauth_secret", "critical", "A Google OAuth secret", r"\bGOCSPX-[\w-]{28}"),
    ("anthropic_key", "critical", "An Anthropic key", r"\bsk-ant-[\w-]{40,200}"),
    ("openai_key", "critical", "An OpenAI key", r"\bsk-(?:proj|svcacct|admin)-[\w-]{40,250}"),
    ("npm_token", "critical", "An npm token", r"\bnpm_[A-Za-z0-9]{36}\b"),
    ("pypi_token", "critical", "A PyPI token", r"\bpypi-AgEIcHlwaS[\w-]{50,300}"),
    ("sendgrid_key", "critical", "A SendGrid key", r"\bSG\.[\w-]{22}\.[\w-]{43}"),
    ("huggingface_token", "high", "A Hugging Face token", r"\bhf_[A-Za-z0-9]{34}\b"),
]
_FORMATS = [(rule, severity, what, re.compile(pattern, re.ASCII)) for rule, severity, what, pattern in _RULES]
# One of these is in every match. Looking for them first makes the search many times faster.
_SIGNS = re.compile(
    r"AKIA|ASIA|gh[pousr]_|github_pat_|glpat-|xox|hooks\.slack|k_live_|AIza|GOCSPX-|sk-|npm_|pypi-|SG\.|hf_|PRIVATE KEY"
)
_WORDS = re.compile(r"(?i)secret|token|passw|passphrase|key|://")
_URL = re.compile(r"\b[a-z][a-z0-9+.-]{1,20}://[^\s:/@\"']{1,100}:([^\s/@\"'<>]{6,200})@[\w.-]{1,200}", re.ASCII)
_ASSIGNMENT = re.compile(
    r"(?i)(?:secret|token|passw(?:or)?d|passphrase|api_?key|private_?key|access_?key|client_?key)"
    r"\w{0,20}[\"']?\s{0,3}[:=]\s{0,3}[\"']?([^\s\"',;(){}\[\]]{16,200})"
)
# Words that people write where the reader has to put their own value.
_PLACEHOLDER = re.compile(
    r"(?i)example|changeme|change_me|placeholder|your[-_ ]?|dummy|sample|redacted|local-only|xxxx|\*\*\*|1234567|abcdef"
    r"|\$\{|<|process\.env|os\.environ|getenv"
)

# A real key can contain "abcdef" by chance, so known formats are only excused by these.
_EXAMPLE = re.compile(r"(?i)example|x{6}|placeholder")

_SUSPICIOUS = [
    ("password_in_url", "An address with a password in it", _URL),
    ("possible_secret", "Something that looks like a password or key", _ASSIGNMENT),
]

_PIECE, _OVERLAP = 4000, 600
MAX_IN_FILE = 1000


def pieces(text: str) -> Iterator[tuple[int, str]]:
    """Blocks of whole lines, with the number of their first line. An endless line is cut into pieces that overlap, so
    that it cannot make a pattern slow and nothing hides at a cut.
    """
    start, number = 0, 1
    while start < len(text):
        end = min(start + _PIECE, len(text))
        after = end
        if end < len(text):
            cut = text.rfind("\n", start, end) + 1
            after = cut or end - _OVERLAP
            end = cut or end
        yield number, text[start:end]
        number += text.count("\n", start, after)
        start = after


def line_of(number: int, piece: str, at: int) -> int:
    return number + piece.count("\n", 0, at)


def _random(value: str) -> bool:
    digit, letter = any(map(str.isdigit, value)), any(map(str.isalpha, value))
    entropy = -sum(n / len(value) * math.log2(n / len(value)) for n in Counter(value).values())
    return digit and letter and entropy >= 3.5


def scan_binary(path: str, data: bytes) -> list[Finding]:
    """Known formats only, in what is no text or pretends not to be. NULs are left out, so UTF-16 is read, too."""
    text = data.replace(b"\0", b"").decode("latin-1")
    if not _SIGNS.search(text):
        return []
    # Programs that read keys contain the first line of one, so here the key itself must follow.
    whole = _WHOLE_KEY.search(text) is not None
    return [f for f in scan(path, text) if f.blocking and (whole or f.rule != "private_key")]


def scan(path: str, text: str) -> list[Finding]:
    found: dict[tuple[str, int], Finding] = {}

    def add(rule: str, severity: Severity, message: str, line: int, *, blocking: bool) -> None:
        if len(found) >= (2 if blocking else 1) * MAX_IN_FILE:  # harmless ones never crowd out the ones that block
            return
        place = f"line {line}"
        finding = Finding(
            rule=rule, severity=severity, message=message, subject=path, evidence=place, blocking=blocking
        )
        found.setdefault((rule, line), finding)

    for number, piece in pieces(text):
        if len(found) >= 2 * MAX_IN_FILE:
            break
        certain: set[int] = set()
        signs = _SIGNS.search(piece) is not None
        if not signs and not _WORDS.search(piece):
            continue
        for match in _KEY.finditer(piece):
            add("private_key", "critical", "A private key", line_of(number, piece, match.start()), blocking=True)
        for rule, severity, what, pattern in _FORMATS if signs else ():
            for match in pattern.finditer(piece):
                if not _EXAMPLE.search(match[0]):
                    certain.add(line := line_of(number, piece, match.start()))
                    add(rule, severity, what, line, blocking=True)
        for rule, message, pattern in _SUSPICIOUS:
            for match in pattern.finditer(piece):
                value = match[1]
                line = line_of(number, piece, match.start(1))
                if line not in certain and not _PLACEHOLDER.search(value) and _random(value):
                    add(rule, "medium", message, line, blocking=False)
    return list(found.values())
