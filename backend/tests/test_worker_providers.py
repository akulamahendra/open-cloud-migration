"""Exercise the worker resolver without sending credentials over the network."""

import asyncio
import json
import uuid

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from ocm.credential_store import CredentialStore, generate_key
from ocm.db.base import Base
from ocm.db.models import ConnectorInstance, Tenant
from ocm.engine import tasks
from ocm.engine.providers import provider_session, resolve_builtin
from ocm.plugins import worker


def test_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tasks, "_resolver", None)
    monkeypatch.setattr(worker, "load_installed_plugins", lambda: None)
    worker._on_worker_init()
    assert tasks.get_connector_resolver() is resolve_builtin


@pytest.mark.parametrize(
    "kind",
    [
        "google_drive",
        "onedrive",
        "sharepoint",
        "dropbox",
        "box",
        "gmail",
        "imap",
        "exchange",
        "slack",
        "teams",
        "google_chat",
        "egnyte",
        "sharefile",
    ],
)
def test_provider(kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    store = CredentialStore(generate_key())
    monkeypatch.setattr(CredentialStore, "from_environment", lambda: store)
    config = {
        "teams": {"team_id": "team"},
        "sharefile": {"subdomain": "acme"},
        "egnyte": {"domain": "acme"},
        "sharepoint": {"drive_id": "drive"},
    }.get(kind, {})

    async def run() -> None:
        async with provider_session(sessionmaker(engine)) as session:
            tenant = Tenant(id=uuid.uuid4(), name="A", slug="a")
            cid = uuid.uuid4()
            sample = uuid.uuid4().hex
            row = store.seal(
                tenant,
                cid,
                json.dumps(
                    {"access_token": sample, "host": "mail.example.com", "username": "demo"}
                ).encode(),
            )
            session.add_all([tenant, row])
            session.flush()
            instance = ConnectorInstance(
                id=cid,
                name="test",
                tenant_id=tenant.id,
                type=kind,
                config_json=config,
                credential_id=row.id,
            )
            session.add(instance)
            session.commit()
            client = await resolve_builtin(session, instance)
            assert client.tokens.access_token == sample
            with pytest.raises(LookupError):
                await tasks._resolve_client(session, resolve_builtin, cid, uuid.uuid4())
            instance.config_json = {"base_url": "invalid"}
            with pytest.raises(ValueError, match="Unsupported connector configuration"):
                await resolve_builtin(session, instance)

    asyncio.run(run())
    engine.dispose()
