"""Authentication and access control (Req 26).

- :mod:`ocm.auth.rbac`: roles and permissions.
- :mod:`ocm.auth.passwords`: Argon2id hashing for local accounts.
- :mod:`ocm.auth.tokens`: role-scoped API tokens and signed session tokens.
- :mod:`ocm.auth.oidc`: OIDC provider interface and discovery-based implementation.
- :mod:`ocm.auth.service`: login, account, and token operations.
- :mod:`ocm.auth.registry`: ``public()`` / ``requires()`` route declarations and enforcement.
- :mod:`ocm.auth.routes`: the ``/auth`` API.
"""
