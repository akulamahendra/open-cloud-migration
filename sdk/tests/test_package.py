"""Scaffolding smoke tests for ocm-connector-sdk."""

from __future__ import annotations

from importlib.metadata import version

from hypothesis import settings

import ocm_connector_sdk

from .conftest import MIN_EXAMPLES


def test_package_version_matches_distribution() -> None:
    assert ocm_connector_sdk.__version__ == version("ocm-connector-sdk")


def test_active_hypothesis_profile_meets_minimum_examples() -> None:
    assert settings().max_examples >= MIN_EXAMPLES
