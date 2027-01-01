"""The Connector interface module stays standard-library only (Req 4.1)."""

from __future__ import annotations

import ast
import asyncio
import sys
from pathlib import Path

import pytest

import ocm_connector_sdk
from ocm_connector_sdk import interface


def test_interface_module_depends_on_stdlib_only() -> None:
    tree = ast.parse(Path(interface.__file__).read_text(encoding="utf-8"))
    modules = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        (node.module or "").split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.level == 0
    }
    assert modules <= set(sys.stdlib_module_names) | {"__future__"}
    assert not any(isinstance(n, ast.ImportFrom) and n.level > 0 for n in ast.walk(tree))


def test_package_reexports_the_interface() -> None:
    for name in interface.__all__:
        assert getattr(ocm_connector_sdk, name) is getattr(interface, name)
    assert set(interface.__all__) <= set(ocm_connector_sdk.__all__)


def test_connector_is_abstract() -> None:
    with pytest.raises(TypeError):
        interface.Connector()  # type: ignore[abstract]


def test_directory_methods_default_to_capability_not_supported(tmp_path: Path) -> None:
    # Interface 1.2 added list_users/list_groups; a connector without them keeps working.
    connector = ocm_connector_sdk.LocalFolderConnector(tmp_path)
    assert not connector.supports(interface.Capability.DIRECTORY)
    for method in (connector.list_users, connector.list_groups):
        with pytest.raises(interface.CapabilityNotSupportedError) as exc:
            method()
        assert exc.value.capability is interface.Capability.DIRECTORY


def test_directory_entry_defaults() -> None:
    entry = interface.DirectoryEntry("u1")
    assert (entry.kind, entry.email, entry.display_name, entry.active) == ("user", None, None, True)
    assert dict(entry.extra) == {}


def test_interface_version_is_1_3() -> None:
    assert interface.INTERFACE_VERSION == "1.3.0"


def test_remove_permissions_defaults_to_capability_not_supported(tmp_path: Path) -> None:
    # Interface 1.3 added remove_permissions for Batch rollback; older connectors keep working.
    connector = ocm_connector_sdk.LocalFolderConnector(tmp_path)
    with pytest.raises(interface.CapabilityNotSupportedError) as exc:
        asyncio.run(connector.remove_permissions(interface.DestRef("x", "/x"), ["p"]))
    assert exc.value.capability is interface.Capability.PERMISSIONS
