"""Hypothesis settings shared by the generated tests (tests/test_props_*.py).

Two profiles, chosen by FLEETWATCH_HYPOTHESIS_PROFILE:

- `default`: small and deterministic, for CI and every local run (about 50 examples, a fixed
  seed, no deadline);
- `dogfood`: large and random (about 2000 examples, longer stateful runs), for the run before a
  release.

The example database is off in both, so a run writes nothing into the repository. A failure found
in a dogfood run is kept as an @example on its test, so the default profile replays it.

Import `hypothesis` from here: when it is not installed, HAVE is False and every generated module
skips with the reason in SKIP_REASON.
"""
import os

try:
    import hypothesis
    from hypothesis import HealthCheck, settings
except ImportError:      # the `test` extra is not installed
    hypothesis = None
    HAVE = False
else:
    HAVE = True

SKIP_REASON = ("hypothesis is not installed; install the test extra "
               "(pip install -e '.[test]') to run the generated tests")
PROFILE = os.environ.get("FLEETWATCH_HYPOTHESIS_PROFILE", "default")

if HAVE:
    _quiet = [HealthCheck.too_slow, HealthCheck.data_too_large, HealthCheck.filter_too_much]
    settings.register_profile("default", max_examples=50, deadline=None, derandomize=True,
                              database=None, print_blob=True, suppress_health_check=_quiet,
                              stateful_step_count=20)
    settings.register_profile("dogfood", max_examples=2000, deadline=None, derandomize=False,
                              database=None, print_blob=True, suppress_health_check=_quiet,
                              stateful_step_count=60)
    settings.load_profile(PROFILE if PROFILE in ("default", "dogfood") else "default")

if HAVE:
    from hypothesis import example, given, strategies as st  # noqa: F401
else:
    # Stand-ins so a generated module still imports and its skipped tests still define.
    def given(*_args, **_kwargs):
        return lambda test: test

    example = given

    class _Strategies:
        def __getattr__(self, _name):
            return lambda *_args, **_kwargs: None

    st = _Strategies()
