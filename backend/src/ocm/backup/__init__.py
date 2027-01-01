"""Encrypted PostgreSQL backups (Req 14.4, 27.7, 27.8).

* :mod:`ocm.backup.stream`: the chunked AES-256-GCM file format, keyed by an HKDF subkey
  of the Credential_Store KEK.
* :mod:`ocm.backup.retention`: the pure selection of which backups to prune.
* :mod:`ocm.backup.service`: ``pg_dump``/``pg_restore`` piping, the backup directory,
  manifests, and pruning.
* :mod:`ocm.backup.schedule`: the beat schedule and queue name.
* :mod:`ocm.backup.tasks`: the Celery task that beat triggers.
* ``python -m ocm.backup``: ``create``, ``list``, ``prune``, and ``restore`` commands.

This module imports nothing so that ``ocm.celery_app`` can import the schedule cheaply.
"""
