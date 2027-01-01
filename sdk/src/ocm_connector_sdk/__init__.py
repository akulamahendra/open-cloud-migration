"""Open Cloud Migration Connector plugin SDK (Req 4.1).

* :mod:`ocm_connector_sdk.interface`: the Connector interface (also re-exported here).
* :mod:`ocm_connector_sdk.local`: ``LocalFolderConnector``, the reference connector.
* :mod:`ocm_connector_sdk.conformance`: the ``ocm-conformance`` pytest suite (needs pytest).
* :mod:`ocm_connector_sdk.manifest`: the ``ocm-plugin.toml`` packaging manifest.
"""

from __future__ import annotations

__version__ = "0.1.0"

from .interface import (
    INTERFACE_VERSION,
    AuthContext,
    AuthExpiredError,
    AuthRefreshError,
    Capability,
    CapabilityNotSupportedError,
    Change,
    ChangeKind,
    ConflictPolicy,
    Connector,
    ConnectorError,
    ConnectorKind,
    DestRef,
    DirectoryEntry,
    DirectoryKind,
    ItemMeta,
    ItemNotFoundError,
    ItemType,
    Permission,
    PermissionOutcome,
    PermissionResult,
    PrincipalType,
    ProviderLimits,
    RateLimitedError,
    Scope,
    TokenSet,
    TransientConnectorError,
    VersionMeta,
    WriteAction,
    WriteOptions,
    WriteResult,
)
from .local import LocalFolderConnector, RequestBudget
from .manifest import (
    ConformanceResult,
    ManifestError,
    PluginManifest,
    Signature,
    load_manifest,
    parse_manifest,
)

__all__ = [
    "INTERFACE_VERSION",
    "AuthContext",
    "AuthExpiredError",
    "AuthRefreshError",
    "Capability",
    "CapabilityNotSupportedError",
    "Change",
    "ChangeKind",
    "ConflictPolicy",
    "ConformanceResult",
    "Connector",
    "ConnectorError",
    "ConnectorKind",
    "DestRef",
    "DirectoryEntry",
    "DirectoryKind",
    "ItemMeta",
    "ItemNotFoundError",
    "ItemType",
    "LocalFolderConnector",
    "ManifestError",
    "Permission",
    "PermissionOutcome",
    "PermissionResult",
    "PluginManifest",
    "PrincipalType",
    "ProviderLimits",
    "RateLimitedError",
    "RequestBudget",
    "Scope",
    "Signature",
    "TokenSet",
    "TransientConnectorError",
    "VersionMeta",
    "WriteAction",
    "WriteOptions",
    "WriteResult",
    "__version__",
    "load_manifest",
    "parse_manifest",
]
