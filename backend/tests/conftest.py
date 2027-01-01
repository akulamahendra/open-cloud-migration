"""Shared pytest configuration.

Hypothesis profiles: every profile runs at least 100 examples per property
(design: Testing Strategy). Select with HYPOTHESIS_PROFILE=ocm|ci.
"""

from __future__ import annotations

import os

from hypothesis import settings

MIN_EXAMPLES = 100

settings.register_profile("ocm", max_examples=MIN_EXAMPLES)
settings.register_profile("ci", max_examples=2 * MIN_EXAMPLES, deadline=None, print_blob=True)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ocm"))
