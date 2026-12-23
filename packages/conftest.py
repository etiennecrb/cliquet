"""What the tests of both packages share: a uv cache of the run's own."""

import os
import tempfile

import pytest


def pytest_configure(config: pytest.Config) -> None:
    """Give the run a uv cache that is dropped as it ends.

    uv keeps what it unpacks for each folder a wheel is installed from, and never drops it.
    Each test's sandbox has a folder of its own, so a full run would leave 2 GB in the cache of
    whoever runs it.
    """
    if hasattr(config, "workerinput"):
        return  # A worker has the one of the process that started it.
    cache = tempfile.TemporaryDirectory(prefix="cliquet-tests-uv-", ignore_cleanup_errors=True)
    config.add_cleanup(cache.cleanup)
    os.environ["UV_CACHE_DIR"] = cache.name
