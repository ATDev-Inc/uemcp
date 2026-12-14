"""Hypothesis profiles for the property tests in test_fuzz.py.

`ci` is what pull requests run: a fixed set of examples, so a red build is the
change's fault and not the luck of the draw. `nightly` draws many more, at random,
and is what the Fuzz workflow uses. `dev` is the default on a developer's machine.
"""

import os

from hypothesis import HealthCheck, settings

_COMMON = {"deadline": None, "suppress_health_check": [HealthCheck.too_slow]}
settings.register_profile("dev", max_examples=100, **_COMMON)
settings.register_profile("ci", max_examples=100, derandomize=True, database=None, **_COMMON)
settings.register_profile("nightly", max_examples=3000, database=None, **_COMMON)
settings.load_profile(
    os.environ.get("HYPOTHESIS_PROFILE") or ("ci" if os.environ.get("CI") else "dev")
)
