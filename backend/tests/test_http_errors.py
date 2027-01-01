"""Unit tests for the common error envelope and request IDs."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel

from ocm.errors import AppError
from ocm.http_errors import REQUEST_ID_HEADER, get_request_id, install_error_handling

ENVELOPE_KEYS = {"code", "message", "details", "request_id"}


class Login(BaseModel):
    username: str
    password: str


def _client() -> TestClient:
    app = FastAPI()
    install_error_handling(app)

    @app.get("/app-error")
    def app_error() -> None:
        raise AppError(
            "TENANT_MISMATCH", "errors.tenant_mismatch", status_code=403, details={"a": 1}
        )

    @app.get("/http-error")
    def http_error() -> None:
        raise HTTPException(401, "errors.unauthenticated", headers={"WWW-Authenticate": "Bearer"})

    @app.get("/boom")
    def boom() -> None:
        raise RuntimeError("db password=hunter2 leaked")

    @app.get("/rid")
    def rid() -> dict[str, Any]:
        return {"request_id": get_request_id()}

    @app.post("/login")
    def login(body: Login) -> dict[str, str]:
        return {"user": body.username}

    return TestClient(app)


def test_app_error_uses_envelope() -> None:
    response = _client().get("/app-error")
    body = response.json()
    assert response.status_code == 403
    assert set(body) == ENVELOPE_KEYS
    assert body["code"] == "TENANT_MISMATCH"
    assert body["details"] == {"a": 1}
    assert body["request_id"] == response.headers[REQUEST_ID_HEADER]


def test_http_exception_keeps_status_and_headers() -> None:
    response = _client().get("/http-error")
    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHENTICATED"
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_unknown_route_is_not_found_envelope() -> None:
    response = _client().get("/missing")
    assert response.status_code == 404
    assert response.json()["code"] == "NOT_FOUND"


def test_unhandled_exception_is_internal_error_without_leak() -> None:
    response = _client().get("/boom")
    assert response.status_code == 500
    assert response.json()["code"] == "INTERNAL_ERROR"
    assert "hunter2" not in response.text
    assert response.json()["request_id"] == response.headers[REQUEST_ID_HEADER]


def test_validation_error_does_not_echo_input() -> None:
    response = _client().post("/login", json={"password": "hunter2"})
    body = response.json()
    assert response.status_code == 422
    assert body["code"] == "VALIDATION_ERROR"
    assert body["details"][0]["loc"] == ["body", "username"]
    assert "hunter2" not in response.text


def test_wellformed_incoming_request_id_is_reused() -> None:
    response = _client().get("/rid", headers={REQUEST_ID_HEADER: "abc-123"})
    assert response.json() == {"request_id": "abc-123"}
    assert response.headers[REQUEST_ID_HEADER] == "abc-123"


def test_malformed_incoming_request_id_is_replaced() -> None:
    response = _client().get("/rid", headers={REQUEST_ID_HEADER: "bad id!"})
    assert response.headers[REQUEST_ID_HEADER] != "bad id!"
    assert response.json()["request_id"] == response.headers[REQUEST_ID_HEADER]
