"""Administrator-pinned, signed catalog of downloadable connector bundles."""

import hashlib
from typing import Annotated, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from ocm.compliance.tls import tls_context
from ocm.errors import AppError
from ocm.plugins.bundle import MAX_BUNDLE_BYTES, PluginBundle
from ocm.plugins.settings import get_plugin_settings
from ocm.plugins.signature import MinisignVerifier, SignatureError
from ocm_connector_sdk.manifest import Signature

type Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
type Digest = Annotated[str, StringConstraints(pattern="^[0-9a-f]{64}$")]


class Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: Text
    version: Text
    author: Text
    license: Text
    operations: list[Text] = Field(min_length=1, max_length=128)
    platform_compat: Text
    bundle_url: Text
    signature_url: Text
    sha256: Digest

    @model_validator(mode="after")
    def validate_urls(self) -> Self:
        for value in (self.bundle_url, self.signature_url):
            _https(value)
        return self


def _https(value: str) -> None:
    url = httpx.URL(value)
    if url.scheme != "https" or not url.host or url.userinfo or url.fragment:
        raise ValueError("Expected HTTPS URL")


class Index(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entries: list[Entry] = Field(max_length=2000)

    @model_validator(mode="after")
    def unique(self) -> Self:
        if len({(e.name, e.version) for e in self.entries}) != len(self.entries) or len(
            {e.sha256 for e in self.entries}
        ) != len(self.entries):
            raise ValueError("Duplicate catalog entry")
        return self


def _download(client: httpx.Client, url: str, limit: int) -> bytes:
    _https(url)
    with client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response:
        response.raise_for_status()
        body = bytearray()
        for part in response.iter_raw():
            if len(body) + len(part) > limit:
                raise ValueError("Registry response too large")
            body.extend(part)
        return bytes(body)


def read_catalog(client: httpx.Client, url: str, key: str) -> Index:
    raw = _download(client, url, 2_000_000)
    sig = _download(client, url + ".minisig", 8192)
    MinisignVerifier().verify(raw, sig, Signature(method="minisign", public_key=key))
    return Index.model_validate_json(raw)


def fetch_catalog(digest: str | None = None) -> Index | bytes:
    settings = get_plugin_settings()
    url, key = settings.registry_url, settings.registry_public_key
    if not url or not key:
        raise AppError("REGISTRY_DISABLED", "errors.registry_disabled", status_code=503)
    try:
        with httpx.Client(verify=tls_context(), timeout=15, follow_redirects=False) as client:
            index = read_catalog(client, url, key)
            if digest is None:
                return index
            entry = next((e for e in index.entries if e.sha256 == digest), None)
            if entry is None:
                raise AppError("REGISTRY_NOT_FOUND", "errors.registry_not_found", status_code=404)
            data = _download(client, entry.bundle_url, MAX_BUNDLE_BYTES)
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError("Bundle digest mismatch")
            manifest = PluginBundle.from_zip(data).manifest
            if (
                not manifest.signature.signed
                or any(
                    getattr(entry, k) != getattr(manifest, k)
                    for k in ("name", "version", "author", "license", "platform_compat")
                )
                or entry.operations != list(manifest.operations)
            ):
                raise ValueError("Bundle does not match catalog")
            return data
    except (ValueError, SignatureError, httpx.HTTPError, httpx.InvalidURL) as exc:
        raise AppError("REGISTRY_INVALID", "errors.registry_invalid", status_code=502) from exc
