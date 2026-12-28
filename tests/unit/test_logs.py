import json
import logging
import sys
from uuid import UUID

import pytest
from common_utils.correlation import correlation
from common_utils.logs import JsonFormatter, scrub
from pydantic import BaseModel

ID = UUID("11111111-1111-4111-8111-111111111111")


def line(message: str = "hello", exc_info: object = None, **extra: object) -> dict[str, object]:
    record = logging.makeLogRecord({"msg": message, "exc_info": exc_info, **extra})
    parsed: dict[str, object] = json.loads(JsonFormatter("api").format(record))
    return parsed


def test_line_carries_the_correlation_id_and_extra_fields() -> None:
    with correlation(ID):
        out = line(job="scan")
    assert out["correlation_id"] == str(ID)
    assert out["job"] == "scan"
    assert "correlation_id" not in line()


@pytest.mark.parametrize(
    "text",
    [
        "Authorization: Bearer abc.SECRET.def",
        "login password=SECRET failed",
        "GET /reset?token=SECRET&x=1",
        "postgresql://app:SECRET@db/startup",
        "no account for SECRET@example.com",
        "duplicate key\nDETAIL: Key (name)=(SECRET) already exists.",
        "github_token: SECRET",
    ],
)
def test_secrets_in_text_are_scrubbed(text: str) -> None:
    assert "SECRET" not in scrub(text)


def test_sensitive_keys_are_redacted_at_any_depth() -> None:
    out = json.dumps(line(context={"user": {"api_key": "SECRET", "cards": ["SECRET"]}}, email="SECRET"))
    assert "SECRET" not in out


def test_exceptions_keep_the_stack_but_not_the_input() -> None:
    class Form(BaseModel):
        age: int

    try:
        Form.model_validate({"age": "SECRET"})
    except ValueError:
        out = line(exc_info=sys.exc_info())
    assert "SECRET" not in json.dumps(out)
    assert out["error"] == "ValidationError: 1 invalid fields in Form"
    assert "test_exceptions_keep" in str(out["stack"])
