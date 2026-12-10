"""Root pytest configuration for gammavac.

When this repo is used as a git submodule, a parent repo running ``pytest``
from its own root would otherwise collect these tests, which rely on this
repo's ``pythonpath`` setting in pyproject.toml and fail there.  Skip
collection of everything under this directory unless pytest's rootdir is
this repo.
"""
from pathlib import Path

_HERE = Path(__file__).parent.resolve()


def pytest_ignore_collect(collection_path, config):
    """Skip this repo's tests when it is collected as part of a parent repo."""
    if config.rootpath.resolve() != _HERE:
        return True
    return None
