"""What a check reports, and how all checks together become the scan result that Person 1's contract knows.

Only `pass` and `warning` say that a check ran to its end. A check that did not run is `skipped` or `error`, and no file
passes while one that is required did not run.
"""

from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Status = Literal["pass", "fail", "warning", "error", "skipped"]
Severity = Literal["critical", "high", "medium", "low"]
ScanState = Literal["pending", "passed", "failed", "error", "unsupported"]
SEVERITIES: tuple[Severity, ...] = ("critical", "high", "medium", "low")
NAMES = ("integrity", "archive", "secrets", "patterns", "malware", "vulnerabilities")

MAX_FINDINGS = 200


class Finding(BaseModel):
    """`evidence` says where it is. It never quotes a secret or a line of code."""

    model_config = ConfigDict(frozen=True)

    rule: str
    severity: Severity
    message: str
    subject: str = Field(description="The file or package it is about")
    evidence: str = ""
    blocking: bool = Field(default=False, description="The file cannot pass because of this")


class Check(BaseModel):
    name: str
    status: Status
    tool: str = ""
    tool_version: str = ""
    checked_at: datetime
    reason: str = Field(default="", description="Why it was skipped or could not finish, or what it did not cover")
    findings: list[Finding] = Field(default=[], description="The most serious ones, at most 200")
    counts: dict[Severity, int] = Field(default={}, description="All findings, also those not listed")
    unsupported: bool = Field(default=False, description="No tool here can read this kind of file")


def finished(name: str, tool: str, version: str, findings: Sequence[Finding], reason: str = "") -> Check:
    """`reason` says what was not covered. Then the check is a warning also without findings."""
    ranked = sorted(findings, key=lambda f: (not f.blocking, SEVERITIES.index(f.severity)))
    status: Status = "pass"
    if findings or reason:
        status = "fail" if ranked and ranked[0].blocking else "warning"
    return Check(
        name=name,
        status=status,
        tool=tool,
        tool_version=version,
        checked_at=datetime.now(UTC),
        reason=reason,
        findings=ranked[:MAX_FINDINGS],
        counts=dict(Counter(f.severity for f in findings)),
    )


def unfinished(
    name: str, status: Literal["error", "skipped"], reason: str, *, tool: str = "", unsupported: bool = False
) -> Check:
    return Check(
        name=name, status=status, tool=tool, checked_at=datetime.now(UTC), reason=reason, unsupported=unsupported
    )


def verdict(checks: Iterable[Check], optional: frozenset[str] | set[str] = frozenset()) -> ScanState:
    """A check that is missing from the list counts as one that did not run."""
    found: Mapping[str, Check] = {c.name: c for c in checks}
    if any(c.status == "fail" for c in found.values()):
        return "failed"
    if any(c.unsupported for c in found.values()):
        return "unsupported"
    for name in NAMES:
        ran = name in found and found[name].status in ("pass", "warning")
        if not ran and name not in optional:
            return "error"
    return "passed"


def counts(checks: Iterable[Check]) -> dict[Severity, int]:
    total: Counter[Severity] = Counter()
    for check in checks:
        total.update(check.counts)
    return {severity: total[severity] for severity in SEVERITIES if total[severity]}


def tools(checks: Iterable[Check]) -> str:
    """Only tools that ran to their end, so that nobody reads a skipped one as a clean result."""
    ran = [f"{c.tool} {c.tool_version}".strip() for c in checks if c.status in ("pass", "fail", "warning") and c.tool]
    return ", ".join(dict.fromkeys(ran))[:200]


def guarded(name: str, run: Callable[[], Check], failed: Callable[[Exception], None]) -> Check:
    """One broken check must not hide the results of the others."""
    try:
        return run()
    except Exception as exc:
        failed(exc)
        return unfinished(name, "error", f"The check stopped with {type(exc).__name__}.")
