# ocm-connector-sdk

SDK for building Open Cloud Migration Connector plugins (Req 4.1). It contains:

| Part | Module | Needs |
| --- | --- | --- |
| Connector interface (`Connector` ABC, metadata and error types, `INTERFACE_VERSION`) | `ocm_connector_sdk.interface` | standard library |
| Reference connector `LocalFolderConnector` | `ocm_connector_sdk.local` | standard library |
| Conformance suite `ocm-conformance` (pytest plugin and command) | `ocm_connector_sdk.conformance` | pytest (`[conformance]` extra) |
| Packaging manifest `ocm-plugin.toml` (parser, writer, JSON Schema) | `ocm_connector_sdk.manifest` | standard library |

## Where the interface lives

The interface is defined here, and the Platform re-exports it as `ocm.connectors.interface`, so
built-in connectors and plugins subclass the same `Connector` class and raise the same error
types. The backend therefore depends on this package. In a checkout, install it first:

```sh
pip install -e sdk -e "backend[dev]"
```

The backend image gets the SDK through the named build context `sdk`
(`docker build --build-context sdk=sdk backend`; compose sets `additional_contexts`).

The reverse direction (SDK importing from the backend) would make every plugin install the
whole Platform, and a copied interface would give plugins classes the engine does not
recognize.

## LocalFolderConnector

A storage connector over a local directory with `hash` (SHA-256), `timestamps` (set with
`os.utime`; creation times are reported but not written), `versions` (kept in the hidden
`.ocm-versions` directory), `permissions` (JSON sidecars in `.ocm-state`) and `change_feed`
(mtime scans; the cursor resumes mid-batch and picks up edits made outside the connector).
Auth is token-less. Item ids are `/`-separated paths from the root; ids with `..`, drive
letters, hidden directories or symbolic links on the way are refused with `INVALID_PATH`.
An optional `RequestBudget` shows how to raise `RateLimitedError(retry_after=...)`.

## Running the conformance suite

From your plugin's tests:

```python
import pytest
from ocm_connector_sdk.conformance import ConformanceTarget, ConnectorConformance


class TestMyConnector(ConnectorConformance):
    @pytest.fixture
    def ocm_connector_factory(self):
        def make(workdir):  # an empty scratch directory per test
            connector = MyConnector(...)  # already authorized
            return ConformanceTarget(connector, root=connector.root)

        return make
```

or from the command line, with a `module:callable` factory of the same shape:

```sh
ocm-conformance my_plugin.testing:make_target --report conformance.json --manifest ocm-plugin.toml
ocm-conformance ocm_connector_sdk.conformance.reference:local_folder   # the reference connector
```

Tests for optional features run only when the connector declares the capability: the
enumerate/read/write round trip, conflict policies and delete always run; hash correctness,
timestamps, versions, permissions, the change feed and the user directory are gated; a
connector that does not declare a feature must raise `CapabilityNotSupportedError`.

Interface 1.3 added `remove_permissions(ref, permission_ids)`, which Batch rollback calls to
remove permissions it applied to overwritten items. The default raises
`CapabilityNotSupportedError`; rollback then reports those permissions as not removed.

Interface 1.2 added the optional `directory` capability: `list_users()` and `list_groups()`
yield `DirectoryEntry` metadata (provider id, kind, email, display name, active) for user
mapping. A connector that declares it but has no groups may leave `list_groups()` raising
`CapabilityNotSupportedError`. Plugins built for 1.0 or 1.1 are unaffected: the defaults
raise, and the Platform accepts any plugin with the same major and a minor at or below its
own. `ConformanceTarget` also takes
`trigger_rate_limit` (makes the next `enumerate` throttled, to check `RateLimitedError`),
`sample_permissions`, extra `hashers` and `timestamp_tolerance`. `--manifest` writes the
counts, SDK version, interface version and the report's SHA-256 into `[conformance]`.

## ocm-plugin.toml

See the module docstring of `ocm_connector_sdk.manifest` for the full layout and
`src/ocm_connector_sdk/schemas/ocm-plugin.schema.json` for the JSON Schema. Tables:
`[plugin]` (name, version, interface_version, author, license, platform_compat),
`[connector]` (entry_point, kind, capabilities, operations), `[signature]` (method
`sigstore`, `minisign` or `none`, artifact and its SHA-256, signature file, key or identity)
and `[conformance]` (written by `ocm-conformance`).
