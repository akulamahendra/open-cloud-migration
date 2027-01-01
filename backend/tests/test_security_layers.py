"""Security layers: sign-in throttling, session revocation, response headers, SSRF guard."""

from __future__ import annotations

from pathlib import Path

import pytest

from ocm.auth.rbac import Role
from ocm.auth.throttle import LoginThrottle
from ocm.netguard import blocked_reason, cleartext_key_reason, is_internal_host
from ocm.reports.notifier import JobEvent, Notifier, NotifierConfig
from tests.api_harness import PASSWORD, build_env


def test_throttle_window_and_reset() -> None:
    now = [0.0]
    throttle = LoginThrottle(window=60, account_limit=3, client_limit=5, clock=lambda: now[0])
    keys = throttle.keys("A@example.com", "10.0.0.1")
    for _ in range(3):
        assert throttle.retry_after(keys) is None
        throttle.failure(keys)
    assert throttle.retry_after(keys) == 60
    other = throttle.keys("b@example.com", "10.0.0.1")
    throttle.failure(other)
    throttle.failure(other)
    assert throttle.retry_after(other) is not None  # the client key is also full (5)
    now[0] = 61
    assert throttle.retry_after(keys) is None
    throttle.failure(keys)
    throttle.success("a@EXAMPLE.com")
    assert throttle.retry_after(throttle.keys("a@example.com", None)) is None


def test_login_is_throttled_then_logout_revokes_sessions(tmp_path: Path) -> None:
    with build_env(tmp_path) as env:
        _, email = env.user(Role.ADMIN)
        bad = {"email": email, "password": "wrong password!"}
        codes = [env.client.post("/auth/login", json=bad).status_code for _ in range(11)]
        assert codes[:10] == [401] * 10 and codes[10] == 429
        blocked = env.client.post("/auth/login", json={**bad, "password": PASSWORD})
        assert blocked.status_code == 429 and int(blocked.headers["Retry-After"]) > 0
        env.client.app.state.login_throttle = LoginThrottle()  # type: ignore[attr-defined]

        token = env.client.post("/auth/login", json={"email": email, "password": PASSWORD}).json()[
            "access_token"
        ]
        auth = {"Authorization": f"Bearer {token}"}
        me = env.client.get("/auth/me", headers=auth)
        assert me.status_code == 200
        assert me.headers["Cache-Control"] == "no-store"
        assert me.headers["X-Content-Type-Options"] == "nosniff"
        assert me.headers["X-Frame-Options"] == "DENY"
        assert "frame-ancestors 'none'" in me.headers["Content-Security-Policy"]
        assert "Strict-Transport-Security" not in me.headers  # plain HTTP
        assert env.client.post("/auth/logout", headers=auth).status_code == 204
        assert env.client.get("/auth/me", headers=auth).status_code == 401
        assert "auth.logout" in env.audit_actions()
        assert env.client.get("/healthz").headers.get("Cache-Control") != "no-store"


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/hook",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.1.2.3/",
        "http://[::1]:8080/",
        "http://[::ffff:127.0.0.1]/",
        "http://0.0.0.0/",
        "ftp://example.com/",
        "http://localhost/",
    ],
)
def test_internal_webhook_targets_are_blocked(url: str) -> None:
    assert blocked_reason(url) is not None


def test_public_address_is_allowed_and_cleartext_keys_are_refused() -> None:
    assert blocked_reason("https://93.184.216.34/hook") is None
    assert cleartext_key_reason("http://93.184.216.34/v1") == "https_required"
    assert cleartext_key_reason("https://api.openai.com/v1") is None
    assert cleartext_key_reason("http://ollama:11434") is None
    assert is_internal_host("ollama") and is_internal_host("192.168.1.5")


def test_notifier_refuses_internal_webhook() -> None:
    config = NotifierConfig(webhook_enabled=True, webhook_url="http://169.254.169.254/x")
    event = JobEvent(event="job.completed", tenant_id="t", job_id="j", status="completed")
    (result,) = Notifier(config).notify(event)
    assert not result.ok and result.error == "internal_address"
