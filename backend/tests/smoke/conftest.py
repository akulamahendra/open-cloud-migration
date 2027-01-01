"""Fixtures shared by the compose and Helm smoke tests."""

from __future__ import annotations

import os

import pytest

from .helpers import BACKEND_DIR, DEFAULT_IMAGE, IMAGE_ENV, SDK_DIR, run


@pytest.fixture(scope="session")
def smoke_image() -> str:
    """The backend image under test: ``$OCM_SMOKE_IMAGE`` if set, else built once here."""
    if run(["docker", "info"], check=False, timeout=60).returncode != 0:
        pytest.skip("the Docker daemon is not reachable")
    image = os.environ.get(IMAGE_ENV)
    if image:
        return image
    run(
        [
            "docker",
            "build",
            "--build-context",
            f"sdk={SDK_DIR}",
            "-t",
            DEFAULT_IMAGE,
            str(BACKEND_DIR),
        ],
        timeout=1800,
    )
    return DEFAULT_IMAGE
