"""``/api/v1/plugins``: install, list and uninstall Connector plugins (Req 4.2, 4.4-4.6).

Admin only (``settings:manage``). Plugins are Platform-wide, so these routes are not scoped
to the caller's Tenant; the Audit_Log entry goes to the caller's Tenant chain.

``POST /plugins`` takes the bundle zip (see :mod:`ocm.plugins.bundle`) as the raw request
body. An unsigned bundle also needs ``allow_unsigned=true`` and ``confirmation`` set to
``install unsigned plugin <name>``. A refused install answers 422 with the failed check in
``details.reason``. Workers load newly installed plugins on their next restart.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from functools import lru_cache
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy import select

from ocm.api.deps import PageDep, count_rows
from ocm.api.schemas import Page
from ocm.auth.dependencies import SessionDep
from ocm.auth.rbac import Permission
from ocm.auth.registry import requires
from ocm.auth.service import Principal
from ocm.db.plugins import Plugin
from ocm.errors import AppError
from ocm.plugins.bundle import MAX_BUNDLE_BYTES, BundleError, PluginBundle
from ocm.plugins.catalog import Index, fetch_catalog
from ocm.plugins.installer import PluginInstaller

__all__ = ["PluginOut", "get_plugin_installer", "router"]

router = APIRouter(prefix="/plugins", tags=["plugins"])

Admin = Annotated[Principal, requires(Permission.SETTINGS_MANAGE)]

_BUNDLE_BODY: Final[dict[str, Any]] = {
    "requestBody": {
        "required": False,
        "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}},
    }
}


class PluginOut(BaseModel):
    id: uuid.UUID
    name: str
    version: str
    author: str
    license: str
    interface_version: str
    platform_compat: str
    kind: str
    connector_type: str
    capabilities: list[str]
    operations: list[str]
    signature_method: str
    signature_status: str
    installed_by: str
    installed_at: datetime


def _out(plugin: Plugin) -> PluginOut:
    return PluginOut(
        id=plugin.id,
        name=plugin.name,
        version=plugin.version,
        author=plugin.author,
        license=plugin.license,
        interface_version=plugin.interface_version,
        platform_compat=plugin.platform_compat,
        kind=plugin.kind,
        connector_type=plugin.connector_type,
        capabilities=[str(c) for c in plugin.capabilities],
        operations=[str(o) for o in plugin.operations],
        signature_method=plugin.signature_method,
        signature_status=plugin.signature_status,
        installed_by=plugin.installed_by,
        installed_at=plugin.installed_at,
    )


@lru_cache
def get_plugin_installer() -> PluginInstaller:
    return PluginInstaller.from_settings()


InstallerDep = Annotated[PluginInstaller, Depends(get_plugin_installer)]


async def _bundle_body(request: Request) -> bytes:
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BUNDLE_BYTES:
            raise AppError(
                "PLUGIN_BUNDLE_TOO_LARGE",
                "errors.plugin_bundle_too_large",
                status_code=413,
                details={"max_bytes": MAX_BUNDLE_BYTES},
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.get("/registry")
def registry(principal: Admin) -> Index:
    index = fetch_catalog()
    if not isinstance(index, Index):
        raise TypeError("Expected catalog")
    return index


@router.get("")
def list_plugins(principal: Admin, session: SessionDep, page: PageDep) -> Page[PluginOut]:
    stmt = select(Plugin)
    total = count_rows(session, stmt)
    rows = session.scalars(
        stmt.order_by(Plugin.name, Plugin.id).limit(page.limit).offset(page.offset)
    ).all()
    return Page(items=[_out(r) for r in rows], total=total, limit=page.limit, offset=page.offset)


@router.post("", status_code=201, openapi_extra=_BUNDLE_BODY)
def install_plugin(
    principal: Admin,
    session: SessionDep,
    installer: InstallerDep,
    body: Annotated[bytes, Depends(_bundle_body)],
    registry_sha256: Annotated[str | None, Query(pattern="^[0-9a-f]{64}$")] = None,
    allow_unsigned: Annotated[bool, Query()] = False,
    confirmation: Annotated[str | None, Query(max_length=200)] = None,
) -> PluginOut:
    if registry_sha256 is not None:
        if body or allow_unsigned or confirmation:
            raise AppError("REGISTRY_CONFLICT", "errors.registry_conflict", status_code=400)
        payload = fetch_catalog(registry_sha256)
        if not isinstance(payload, bytes):
            raise TypeError("Expected bundle")
        body = payload
    try:
        bundle = PluginBundle.from_zip(body)
    except BundleError as exc:
        raise AppError(
            "PLUGIN_BUNDLE_INVALID",
            "errors.plugin_bundle_invalid",
            status_code=400,
            details={"reason": str(exc)},
        ) from None
    plugin = installer.install(
        session,
        bundle,
        actor=principal.email,
        tenant_id=principal.tenant_id,
        allow_unsigned=allow_unsigned,
        confirmation=confirmation,
    )
    session.commit()
    return _out(plugin)


@router.delete("/{plugin_id}", status_code=204)
def uninstall_plugin(
    principal: Admin, plugin_id: uuid.UUID, session: SessionDep, installer: InstallerDep
) -> Response:
    plugin = installer.uninstall(
        session, plugin_id, actor=principal.email, tenant_id=principal.tenant_id
    )
    install_path = plugin.install_path
    session.commit()
    installer.discard_files(install_path)
    return Response(status_code=204)
