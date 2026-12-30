import re
from pathlib import Path

from artifact_processing.app import router
from fastapi.routing import APIRoute

from tests.unit.test_http_contract import _dependencies, _name

ACCESS = {
    "upload": "Editor of the project",
    "start_build": "Editor of the project",
    "cancel_build": "Editor of the project",
    "download": "Whoever the core API allows",
    "get_extract": "AI service",
}


def test_contract_lists_every_route() -> None:
    rows = []
    for route in router.routes:
        assert isinstance(route, APIRoute)
        name, used = route.endpoint.__name__, set(_dependencies(route.dependant))
        # Every route asks for a person's token, except the one for the AI service.
        assert ("_bearer" in used) != ("_ai_service" in used) == (name == "get_extract"), name
        assert route.path.startswith("/api/v1/internal/") == (name == "get_extract")
        body = "The file" if name == "upload" else _name(route.body_field and route.body_field.field_info.annotation)
        response = "The file" if name == "download" else _name(route.response_model)
        access = ACCESS.get(name, "Team of the project")
        rows.append(f"| {next(iter(route.methods))} | `{route.path}` | {access} | {body} | {response} |")
    doc = Path("docs/contracts/artifacts-http.md").read_text(encoding="utf-8")
    assert re.findall(r"^\| (?:GET|POST|PUT|DELETE|PATCH) \|.*$", doc, re.MULTILINE) == rows
