import json
import re
from pathlib import Path

ALERTS = Path("infrastructure/monitoring/alerts.yml").read_text(encoding="utf-8")
METRIC = re.compile(r"\b(?:http|event|outbox|database|data_quality|periodic)_[a-z_]+\b")


def test_every_alert_has_an_existing_runbook() -> None:
    runbooks = re.findall(r"runbook: (\S+)", ALERTS)
    assert len(runbooks) == ALERTS.count("- alert:")
    assert [r for r in runbooks if not Path(r).is_file()] == []


def test_alerts_and_dashboard_use_metrics_the_code_exposes() -> None:
    code = "\n".join(p.read_text(encoding="utf-8") for p in Path("packages").rglob("*.py"))
    dashboard = Path("infrastructure/monitoring/grafana/dashboards/platform.json").read_text(encoding="utf-8")
    panels = "\n".join(t["expr"] for p in json.loads(dashboard)["panels"] for t in p["targets"])
    used = set(METRIC.findall(ALERTS + panels))
    assert len(used) > 8
    assert [m for m in used if m.removesuffix("_bucket") not in code] == []


def test_documentation_links_resolve() -> None:
    broken = []
    for doc in [Path("README.md"), *Path("docs").rglob("*.md")]:
        for link in re.findall(r"\]\((?!http|#)([^)#]+)", doc.read_text(encoding="utf-8")):
            if not (doc.parent / link).exists():
                broken.append(f"{doc}: {link}")
    assert broken == []
