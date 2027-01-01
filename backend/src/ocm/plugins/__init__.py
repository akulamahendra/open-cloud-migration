"""Connector plugin installation and loading (Req 4.2, 4.4-4.6).

- :mod:`ocm.plugins.checks`: pure interface-version, platform and conformance checks;
- :mod:`ocm.plugins.signature`: the :class:`Verifier` interface, minisign and Sigstore;
- :mod:`ocm.plugins.bundle`: the zip upload format;
- :mod:`ocm.plugins.evaluation`: the install decision for a bundle;
- :mod:`ocm.plugins.installer`: :class:`PluginInstaller` (pip install, record, audit);
- :mod:`ocm.plugins.discovery` and :mod:`ocm.plugins.worker`: entry-point loading on
  worker start into :data:`ocm.plugins.registry.connector_registry`.
"""
