"""Resolve built-in and pinned plugin providers from tenant-bound encrypted credentials."""

import json
import re
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC
from typing import Any

from sqlalchemy.orm import Session

from ocm.connectors.box import BoxConnector
from ocm.connectors.client import ConnectorClient, ConnectorRef
from ocm.connectors.dropbox import DropboxConnector
from ocm.connectors.egnyte import EgnyteConnector
from ocm.connectors.exchange import ExchangeConnector
from ocm.connectors.gmail import GmailConnector
from ocm.connectors.google_chat import GoogleChatConnector
from ocm.connectors.google_drive import GoogleDriveConnector
from ocm.connectors.imap import PASSWORD_TOKEN, ImapConnector
from ocm.connectors.interface import Connector, TokenSet
from ocm.connectors.onedrive import OneDriveConnector
from ocm.connectors.sharefile import ShareFileConnector
from ocm.connectors.sharepoint import SharePointConnector
from ocm.connectors.slack import SlackConnector
from ocm.connectors.teams import TeamsConnector
from ocm.credential_store import CredentialStore
from ocm.db.models import ConnectorInstance, Credential, Tenant
from ocm.plugins.registry import connector_registry

_PROVIDERS: dict[str, tuple[Callable[..., Any], set[str]]] = {
    "gmail": (GmailConnector, {"user_id"}),
    "exchange": (ExchangeConnector, {"tenant", "user_id"}),
    "google_chat": (GoogleChatConnector, set()),
    "teams": (TeamsConnector, {"tenant", "team_id"}),
    "slack": (SlackConnector, set()),
    "egnyte": (EgnyteConnector, {"domain", "root_path"}),
    "sharefile": (ShareFileConnector, {"subdomain", "root_id"}),
    "google_drive": (GoogleDriveConnector, {"drive_id"}),
    "onedrive": (OneDriveConnector, {"drive_id", "tenant", "user_id"}),
    "sharepoint": (SharePointConnector, {"drive_id", "tenant", "site", "library"}),
    "box": (BoxConnector, {"as_user"}),
    "dropbox": (DropboxConnector, {"namespace_id", "root_namespace_id", "team_space"}),
}


@asynccontextmanager
async def provider_session(factory: Callable[[], Session]) -> AsyncIterator[Session]:
    with factory() as session:
        async with AsyncExitStack() as resources:
            session.info["provider_resources"] = resources
            yield session


class _Saver:
    def __init__(
        self, row: Credential, store: CredentialStore, tenant: Tenant, data: dict[str, Any]
    ):
        self.row, self.store, self.tenant, self.data = row, store, tenant, data

    async def save_tokens(
        self, tenant_id: uuid.UUID, connector_id: uuid.UUID, tokens: TokenSet
    ) -> None:
        if tenant_id != self.tenant.id:
            raise ValueError("Credential tenant mismatch")
        self.data["access_token"] = tokens.access_token
        if tokens.refresh_token:
            self.data["refresh_token"] = tokens.refresh_token
        sealed = self.store.seal(self.tenant, connector_id, json.dumps(self.data).encode())
        self.row.ciphertext, self.row.nonce, self.row.aad = (
            sealed.ciphertext,
            sealed.nonce,
            sealed.aad,
        )
        self.row.expires_at = tokens.expires_at


async def resolve_builtin(session: Session, instance: ConnectorInstance) -> ConnectorClient:
    spec = _PROVIDERS.get(instance.type)
    plugin = connector_registry.get(instance.type) if instance.plugin_version is not None else None
    if instance.plugin_version is not None and (
        plugin is None or plugin.plugin_version != instance.plugin_version
    ):
        raise ValueError("Pinned plugin version unavailable")
    if plugin is None and spec is None and instance.type != "imap":
        raise ValueError("Unsupported built-in connector")
    tenant = session.get(Tenant, instance.tenant_id)
    row = session.get(Credential, instance.credential_id) if instance.credential_id else None
    if tenant is None or row is None or row.tenant_id != tenant.id:
        raise ValueError("Missing tenant-bound credential")
    store = CredentialStore.from_environment()
    data = json.loads(store.open(tenant, instance.id, row))
    if (
        instance.type == "imap"
        and plugin is None
        and isinstance(data, dict)
        and data.get("password")
    ):
        data["access_token"] = PASSWORD_TOKEN
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("access_token"), str)
        or not data["access_token"]
    ):
        raise ValueError("Missing access token")
    expiry = row.expires_at
    if expiry is not None and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=UTC)
    tokens = TokenSet(data["access_token"], data.get("refresh_token"), expiry)
    config = instance.config_json
    resources: AsyncExitStack = session.info["provider_resources"]
    if plugin is not None:
        build = getattr(plugin.connector_class, "from_config", None)
        if not callable(build):
            raise ValueError("Plugin must provide from_config(config, credentials)")
        custom = build(dict(config), dict(data))
        if not isinstance(custom, Connector):
            raise TypeError("Invalid plugin connector")
        close = getattr(custom, "aclose", None)
        if close is not None:
            resources.push_async_callback(close)
        return ConnectorClient(
            custom,
            tokens,
            ConnectorRef(tenant.id, instance.id),
            token_saver=_Saver(row, store, tenant, data),
        )
    if instance.type == "imap":
        if config.keys() - {"account_concurrency"}:
            raise ValueError("Unsupported connector configuration")
        mailbox = ImapConnector(
            host=data["host"],
            username=data["username"],
            password=data.get("password"),
            tokens=None if data.get("password") else tokens,
        )
        return ConnectorClient(mailbox, tokens, ConnectorRef(tenant.id, instance.id))
    if spec is None:
        raise ValueError("Unknown provider")
    factory, allowed = spec
    if config.keys() - allowed - {"client_id", "account_concurrency"}:
        raise ValueError("Unsupported connector configuration")
    if instance.type == "egnyte" and not re.fullmatch(
        "[a-zA-Z0-9-]{1,63}", str(config.get("domain", ""))
    ):
        raise ValueError("Invalid Egnyte domain")
    provider = factory(
        client_id=data.get("client_id", config.get("client_id", "")),
        client_secret=data.get("client_secret"),
        tokens=tokens,
        **{k: v for k, v in config.items() if k in allowed},
    )
    resources.push_async_callback(provider.aclose)
    return ConnectorClient(
        provider,
        tokens,
        ConnectorRef(tenant.id, instance.id),
        token_saver=_Saver(row, store, tenant, data),
    )
