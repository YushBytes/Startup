import re
from pathlib import Path
from types import UnionType
from typing import Any, get_args

import pytest
from core_api.api import router
from core_api.settings import CoreSettings
from cryptography.fernet import Fernet
from fastapi.routing import APIRoute
from pydantic import ValidationError

from tests.unit.test_http_contract import ACCESS, _dependencies, _name

SERVICES = [("_artifacts_service", "Artifact service"), ("_ai_service", "AI service")]


def rows() -> list[str]:
    found = []
    for route in router.routes:
        assert isinstance(route, APIRoute)
        used = set(_dependencies(route.dependant))
        person = next((label for name, label in ACCESS if name in used), None)
        service = next((label for name, label in SERVICES if name in used), None)
        access = " + ".join(filter(None, [service, person and person.lower() if service else person])) or "Anyone"
        body = _name(route.body_field.field_info.annotation) if route.body_field else "-"
        method = next(iter(route.methods))
        model = route.response_model
        response = " or ".join(map(_name, get_args(model) if isinstance(model, UnionType) else [model]))
        found.append(f"| {method} | `{route.path}` | {access} | {body} | {response} |")
    return found


def test_contract_lists_every_route_with_its_access_rule() -> None:
    doc = Path("docs/contracts/core-http.md").read_text(encoding="utf-8")
    assert re.findall(r"^\| (?:GET|POST|PUT|DELETE|PATCH) \|.*$", doc, re.MULTILINE) == rows()


SAFE = {
    "app_env": "production",
    "database_url": "postgresql+psycopg://u:p@db/app",
    "core_adapter": "core_api.platform_adapter:create",
    "public_base_url": "https://startup.example",
    "analytics_pseudonym_key": "x" * 32,
    "ai_service_key": "x" * 32,
    "artifacts_service_key": "y" * 32,
    "smtp_host": "smtp.example",
    "email_from": "Startup <no-reply@startup.example>",
    "mfa_encryption_keys": [Fernet.generate_key().decode()],
}


LOCAL_KEYS = [key.get_secret_value() for key in CoreSettings.model_validate({"database_url": "x"}).mfa_encryption_keys]


def test_production_starts_with_safe_settings() -> None:
    CoreSettings.model_validate(SAFE)


@pytest.mark.parametrize(
    ("change", "named"),
    [
        ({"ai_service_key": "local-only-ai-service-key"}, "ai_service_key"),
        ({"smtp_host": None}, "smtp_host"),
        ({"email_from": "Startup <no-reply@localhost>"}, "email_from"),
        ({"ai_service_key": "y" * 32}, "must differ"),
        ({"ai_service_key": "x" * 20}, "32 characters"),
        ({"cors_origins": ["*"]}, "exact origins"),
        ({"mfa_encryption_keys": LOCAL_KEYS}, "mfa_encryption_keys"),
        ({"mfa_encryption_keys": []}, "mfa_encryption_keys"),
        ({"mfa_encryption_keys": ["not a key"]}, "Fernet"),
        ({"forwarded_allow_ips": "*"}, "forwarded_allow_ips"),
        ({"cors_origins": ["http://startup.example"]}, "https"),
        ({"github_client_id": "only-one-of-three"}, "github_client_id"),
        ({"payment_provider": "local"}, "test double"),
    ],
)
def test_production_refuses_unsafe_settings(change: dict[str, Any], named: str) -> None:
    with pytest.raises(ValidationError, match=named):
        CoreSettings.model_validate(SAFE | change)
