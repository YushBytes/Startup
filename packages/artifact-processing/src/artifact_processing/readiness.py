"""Is a file ready to be part of a version? Each answer names its evidence. The same input always gives the same list.

This is advice for the team. What really stops a publication is Person 1's rule that the scan has passed, and `ready`
is never true when that rule would refuse.
"""

from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, Field

from artifact_processing.checks import NAMES, Check, ScanState
from artifact_processing.facts import Facts
from artifact_processing.sandbox import RunView

State = Literal["pass", "warning", "fail", "unknown"]


class Item(BaseModel):
    name: str
    state: State
    blocking: bool = Field(description="Without `pass`, the file is not ready")
    detail: str
    evidence: list[str] = []


class Readiness(BaseModel):
    ready: bool
    blockers: list[str] = Field(description="Names of the items that stand in the way")
    warnings: list[str] = Field(description="Names of the items that a person should look at")
    items: list[Item]


def evaluate(scan: ScanState, checks: Sequence[Check], facts: Facts | None, build: RunView | None = None) -> Readiness:
    items = [_scan(scan), *_checks(checks)]
    items += (
        _content(facts)
        if facts
        else [_item("content", "unknown", "The archive has not been read, or not by this version.", blocking=True)]
    )
    items.append(_build(build))
    blockers = [item.name for item in items if item.blocking and item.state != "pass"]
    warnings = [item.name for item in items if not item.blocking and item.state != "pass"]
    return Readiness(ready=not blockers, blockers=blockers, warnings=warnings, items=items)


def _item(name: str, state: State, detail: str, evidence: Sequence[str] = (), *, blocking: bool = False) -> Item:
    return Item(name=name, state=state, blocking=blocking, detail=detail, evidence=list(evidence)[:20])


def _build(run: RunView | None) -> Item:
    if run is None:
        return _item("build", "unknown", "Nothing was built or run, so nobody knows whether it works.")
    if run.state == "succeeded":
        return _item("build", "pass", "It was installed and built in the sandbox.", [f"run {run.run_id}"])
    state: State = "fail" if run.state in ("failed", "timed_out", "out_of_resources") else "unknown"
    return _item("build", state, run.reason or "It has not finished.", [f"run {run.run_id}"])


def _scan(scan: ScanState) -> Item:
    details = {
        "pending": "The security scan has not finished.",
        "passed": "All required security checks ran, and none found a reason to stop.",
        "failed": "The security scan found a reason to stop.",
        "error": "A required security check did not run, so nothing is known.",
        "unsupported": "This kind of archive cannot be checked. That does not mean that it is safe.",
    }
    state: State = "pass" if scan == "passed" else "fail" if scan == "failed" else "unknown"
    return _item("security_scan", state, details[scan], blocking=True)


def _checks(checks: Sequence[Check]) -> list[Item]:
    known = {check.name: check for check in checks}
    items = []
    for name in NAMES:
        check = known.get(name)
        if check is None:
            items.append(_item(f"check_{name}", "unknown", "It has not run."))
            continue
        states: dict[str, State] = {"pass": "pass", "fail": "fail", "warning": "warning"}
        found = sum(check.counts.values())
        detail = " ".join(filter(None, [f"{found} findings." if found else "", check.reason])) or "Nothing was found."
        evidence = [f"{f.rule}: {f.subject} {f.evidence}".strip() for f in check.findings]
        items.append(_item(f"check_{name}", states.get(check.status, "unknown"), detail, evidence))
    return items


def _present(name: str, what: str, paths: Sequence[str]) -> Item:
    if paths:
        return _item(name, "pass", f"There is {what}.", paths)
    return _item(name, "warning", f"There is no file with {what}.")


def _content(facts: Facts) -> list[Item]:
    top = [path for path in facts.documentation if "/" not in path and path.lower().startswith("readme")]
    items = [
        _present("readme", "an introduction (README)", top),
        _present("licence", "licence terms", [path for path in facts.licences if "/" not in path]),
        _present("manifest", "a list of dependencies or build settings", facts.manifests),
    ]
    packages = facts.dependencies
    if packages.unpinned:
        names = sorted({f"{p.ecosystem}:{p.name}" for p in packages.unpinned})
        detail = f"{len(names)} packages have no fixed version, so customers can get other ones than you."
        items.append(_item("fixed_versions", "warning", detail, names))
    elif packages.packages:
        items.append(_item("fixed_versions", "pass", f"All {len(packages.packages)} packages have a fixed version."))
    if packages.unread_files or packages.gaps:
        detail = "The list of dependencies is not complete."
        items.append(_item("dependency_list", "warning", detail, [*packages.unread_files, *packages.gaps]))
    if packages.conflicts:
        detail = "The lock file does not fit the manifest, so an installation can fail."
        items.append(_item("lock_file", "warning", detail, [c.message for c in packages.conflicts]))
    if facts.needs.env_required:
        detail = "It stops when these settings are missing. Name them in the documentation."
        undocumented = sorted(set(facts.needs.env_required) - set(facts.needs.env_documented))
        items.append(_item("required_settings", "warning" if undocumented else "pass", detail, undocumented))
    runtimes = [r for r in facts.needs.requirements if r.kind == "runtime"]
    if runtimes:
        evidence = [f"{r.source} {r.name} {r.spec}" for r in runtimes]
        items.append(_item("runtime", "pass", "It says which runtime it needs.", evidence))
    else:
        items.append(_item("runtime", "warning", "No file says which version of a language it needs."))
    for conflict in facts.needs.conflicts:
        items.append(_item("contradiction", "fail", conflict.message, conflict.sources, blocking=True))
    missing = sorted(set(facts.needs.env_used) - set(facts.needs.env_documented))
    if missing:
        detail = "The code reads settings that no example file names."
        items.append(_item("settings", "warning", detail, missing))
    if not facts.needs.entry_points:
        items.append(_item("entry_point", "warning", "Nothing shows how to start or build it."))
    return items
