"""Registry completeness and tamper checks before a package is offered to users."""

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from ocm.plugins.catalog import Entry, Index


@given(st.sampled_from(sorted(Entry.model_fields)), st.text(min_size=1, max_size=32))
def test_registry_requires_every_field(missing: str, suffix: str) -> None:
    row = {
        "name": "demo" + suffix,
        "version": "1.0",
        "author": "A",
        "license": "Apache-2.0",
        "operations": ["read"],
        "platform_compat": ">=0.1",
        "sha256": "a" * 64,
        "bundle_url": "https://catalog.example/demo.zip",
        "signature_url": "https://catalog.example/demo.sig",
    }
    assert Index.model_validate({"entries": [row]}).entries
    with pytest.raises(ValidationError):
        Index.model_validate({"entries": [row, row]})
    del row[missing]
    with pytest.raises(ValidationError):
        Index.model_validate({"entries": [row]})
