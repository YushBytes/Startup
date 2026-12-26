import re
from collections.abc import Iterator
from pathlib import Path
from typing import get_args

from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from platform_ops.api import router

ACCESS = [("_administrator", "Administrator"), ("_moderator", "Moderator"), ("_user", "Signed in")]


def _dependencies(dependant: Dependant) -> Iterator[str]:
    for child in dependant.dependencies:
        yield getattr(child.call, "__name__", "")
        yield from _dependencies(child)


def _name(model: object) -> str:
    if args := get_args(model):
        return f"list of `{args[0].__name__}`" if len(args) == 1 else "JSON object"
    return f"`{getattr(model, '__name__', model)}`" if model else "-"


def rows() -> list[str]:
    found = []
    for route in router.routes:
        assert isinstance(route, APIRoute)
        used = set(_dependencies(route.dependant))
        access = next((label for name, label in ACCESS if name in used), "Anyone")
        body = _name(route.body_field.field_info.annotation) if route.body_field else "-"
        method = next(iter(route.methods))
        found.append(f"| {method} | `{route.path}` | {access} | {body} | {_name(route.response_model)} |")
    return found


def test_contract_lists_every_route_with_its_access_rule() -> None:
    doc = Path("docs/contracts/http.md").read_text(encoding="utf-8")
    assert re.findall(r"^\| (?:GET|POST|PUT|DELETE|PATCH) \|.*$", doc, re.MULTILINE) == rows()
