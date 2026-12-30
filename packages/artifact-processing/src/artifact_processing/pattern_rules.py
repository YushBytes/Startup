"""Signs of danger in names and texts. They are hints for the reviewer, so they are warnings and never block by
themselves. They do not detect malware: that is the malware check, which has signatures.
"""

import json
import re

from artifact_processing.checks import Finding, Severity
from artifact_processing.secret_rules import line_of, pieces

VERSION = "1"

_PROGRAMS = [
    (b"MZ", "Windows"),
    (b"\x7fELF", "Linux"),
    (b"\xfe\xed\xfa\xce", "macOS"),
    (b"\xfe\xed\xfa\xcf", "macOS"),
    (b"\xce\xfa\xed\xfe", "macOS"),
    (b"\xcf\xfa\xed\xfe", "macOS"),
]
_PACKED = [b"PK\x03\x04", b"\x1f\x8b\x08", b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07", b"BZh", b"\xfd7zXZ\x00"]
_KEY_FILES = re.compile(
    r"(?:id_(?:rsa|dsa|ecdsa|ed25519)|.*\.(?:pfx|p12|jks|keystore|kdbx)|\.netrc|\.pgpass|\.npmrc|\.pypirc)"
)
_ENV_FILE = re.compile(r"\.env(?:\.(?!example$|sample$|template$|dist$)[\w-]+)?")
_DOCUMENTS = (".md", ".rst", ".txt", ".adoc", ".html")

_RULES: list[tuple[str, Severity, str, str]] = [
    (
        "hidden_code",
        "high",
        "Runs code that is first decoded, which hides what it does",
        r"\b(?:exec|eval)\s{0,3}\(\s{0,3}(?:compile\s{0,3}\(\s{0,3})?(?:\w{1,30}\.){0,3}"
        r"(?:b64decode|b85decode|a85decode|fromhex|decompress|unhexlify|atob|loads)\s{0,3}\("
        r"|\beval\s{0,3}\(\s{0,3}Buffer\.from\s{0,3}\(",
    ),
    (
        "encoded_command",
        "high",
        "Starts PowerShell with a hidden command",
        r"(?i)powershell(?:\.exe)?\s[^\n]{0,100}-e(?:nc|ncodedcommand)?\s{1,3}[A-Za-z0-9+/=]{40}",
    ),
    (
        "remote_shell",
        "high",
        "Opens a shell for another computer",
        r"/dev/tcp/[\w.$-]{1,100}/|\bnc(?:at)?\s[^\n|;]{0,60}-e\s",
    ),
    ("crypto_mining", "high", "Names a server for mining cryptocurrency", r"stratum\+(?:tcp|ssl)://"),
    (
        "download_and_run",
        "medium",
        "Downloads a script and runs it at once",
        r"\b(?:curl|wget)\b[^\n|;]{0,300}\|\s{0,3}(?:sudo\s{1,3})?(?:ba|z|da)?sh\b",
    ),
    ("docker_socket", "medium", "Wants control over Docker, and so over the computer", r"/var/run/docker\.sock"),
    (
        "privileged_container",
        "medium",
        "Wants a container without protection",
        r"(?i)\bprivileged:\s{0,3}true|--privileged\b",
    ),
    (
        "insecure_index",
        "medium",
        "Installs packages from another place, or without encryption",
        r"--(?:extra-)?index-url[\s=]{1,3}http|--trusted-host\b|(?i:registry\s{0,3}=\s{0,3}http://)",
    ),
    (
        "tls_off",
        "medium",
        "Switches off the check of certificates",
        r"\bverify\s{0,3}=\s{0,3}False\b|rejectUnauthorized[\"']?\s{0,3}:\s{0,3}false|NODE_TLS_REJECT_UNAUTHORIZED",
    ),
]
# One of these is in every match.
_SIGNS = re.compile(
    r"(?i)eval|exec|powershell|/dev/tcp|\bnc|stratum|curl|wget|docker\.sock|privileged|index-url|trusted-host|registry"
    r"|verify|rejectunauthorized|node_tls"
)
_TEXTS = [(rule, severity, message, re.compile(pattern)) for rule, severity, message, pattern in _RULES]


def _finding(rule: str, severity: Severity, message: str, path: str, evidence: str = "") -> Finding:
    return Finding(rule=rule, severity=severity, message=message, subject=path, evidence=evidence)


def scan_file(path: str, head: bytes) -> list[Finding]:
    folder, _, name = path.rpartition("/")
    found = []
    if system := next((system for magic, system in _PROGRAMS if head.startswith(magic)), None):
        found.append(
            _finding("program", "medium", f"A finished program for {system}, whose source cannot be checked", path)
        )
    if any(head.startswith(magic) for magic in _PACKED):
        found.append(
            _finding("nested_archive", "medium", "An archive in the archive. Its content was not inspected", path)
        )
    if _KEY_FILES.fullmatch(name):
        found.append(_finding("key_file", "medium", "A kind of file that usually holds keys or passwords", path))
    if _ENV_FILE.fullmatch(name):
        found.append(_finding("env_file", "medium", "A settings file that usually holds real passwords", path))
    if name == "HEAD" and folder.rpartition("/")[2] == ".git":
        message = "The Git history is included. Secrets in old versions are not found"
        found.append(_finding("git_history", "medium", message, folder))
    return found


def scan_text(path: str, text: str) -> list[Finding]:
    found: dict[str, Finding] = {}
    name = path.rpartition("/")[2]
    if name == "package.json":
        found |= {f.rule: f for f in _install_scripts(path, text)}
    if name.lower().endswith(_DOCUMENTS) and not name.startswith("requirements"):
        return list(found.values())  # instructions for people, not something that runs
    for number, piece in pieces(text):
        if not _SIGNS.search(piece):
            continue
        for rule, severity, message, pattern in _TEXTS:
            if rule not in found and (match := pattern.search(piece)):
                place = f"line {line_of(number, piece, match.start())}"
                found[rule] = _finding(rule, severity, message, path, place)
    return list(found.values())


def _install_scripts(path: str, text: str) -> list[Finding]:
    try:
        scripts = json.loads(text).get("scripts") or {}
        names = sorted({"preinstall", "install", "postinstall"} & scripts.keys())
    except (ValueError, AttributeError, RecursionError):
        return []  # the reader of manifests reports it
    if not names:
        return []
    message = "Runs a command of its own while it is installed"
    return [_finding("install_script", "medium", message, path, "scripts." + ", scripts.".join(names))]
