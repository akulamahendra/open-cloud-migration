"""Portable column types: native PostgreSQL types in production, generic fallbacks elsewhere.

PostgreSQL is the only supported production database. The generic fallbacks let unit tests
create the schema on SQLite without a running server.
"""

from __future__ import annotations

from sqlalchemy import JSON, Text
from sqlalchemy.dialects import postgresql

# JSONB on PostgreSQL, JSON elsewhere.
JSONType = JSON().with_variant(postgresql.JSONB(), "postgresql")

# TEXT[] on PostgreSQL, a JSON list elsewhere.
TextArray = JSON().with_variant(postgresql.ARRAY(Text()), "postgresql")
