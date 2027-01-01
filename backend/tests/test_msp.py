from pathlib import Path

import pytest

from ocm.auth.rbac import Role
from ocm.config import get_settings
from tests.api_harness import API, build_env


def test_switch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with build_env(tmp_path) as env:
        admin = env.headers(Role.MSP_ADMIN)
        url = "/auth/tenants"
        monkeypatch.setattr(get_settings(), "msp_enabled", False)
        assert env.client.get(url, headers=admin).status_code == 403
        monkeypatch.setattr(get_settings(), "msp_enabled", True)
        assert env.client.get(url, headers=env.headers(Role.ADMIN)).status_code == 403
        body = {"name": "New", "slug": "new", "worker_quota": 2, "branding_name": "North"}
        created = env.client.post(url, headers=admin, json=body)
        assert created.status_code == 201, created.text
        tenant = created.json()["id"]
        assert any(t["id"] == tenant for t in env.client.get(url, headers=admin).json())
        switch = env.client.post(f"{url}/{tenant}/switch", headers=admin)
        assert switch.status_code == 200, switch.text
        scoped = {"Authorization": "Bearer " + switch.json()["access_token"]}
        me = env.client.get("/auth/me", headers=scoped).json()
        assert me["tenant_id"] == tenant and me["branding_name"] == "North"
        assert env.client.get("/auth/tokens", headers=scoped).status_code == 403
        record = env.client.post(
            f"{API}/connectors", headers=scoped, json={"name": "private", "type": "box"}
        )
        assert record.status_code == 201
        assert env.client.get(f"{API}/connectors", headers=admin).json()["total"] == 0
        assert "tenant.switch" in env.audit_actions()
        monkeypatch.setattr(get_settings(), "msp_enabled", False)
        assert env.client.get("/auth/me", headers=scoped).status_code == 401
