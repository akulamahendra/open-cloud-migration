"""Plugin settings, read from ``OCM_PLUGINS_``-prefixed environment variables."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Final

from pydantic_settings import BaseSettings, SettingsConfigDict

__all__ = ["DEFAULT_PLUGINS_DIR", "PluginSettings", "get_plugin_settings"]

DEFAULT_PLUGINS_DIR: Final = "/var/lib/ocm/plugins"


class PluginSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="OCM_PLUGINS_", extra="ignore")

    # The plugins volume, shared by the API (which installs) and the workers (which load).
    dir: Path = Path(DEFAULT_PLUGINS_DIR)
    # Seconds a pip install may take before it is aborted.
    registry_url: str | None = None
    registry_public_key: str | None = None
    pip_timeout: int = 600


@lru_cache
def get_plugin_settings() -> PluginSettings:
    return PluginSettings()
