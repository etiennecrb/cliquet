"""What the tests of both packages share: a uv cache of the run's own, and the worker the heavy
ones keep to."""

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


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Keep the heavy, timing-sensitive tests on one worker.

    Browsers and real sandboxes compete for CPU and make scripted screens flaky when
    every worker starts one at once. Light tests still use all workers.
    """
    for item in items:
        if item.get_closest_marker("browser") or item.get_closest_marker("slow"):
            item.add_marker(pytest.mark.xdist_group("heavy"))
