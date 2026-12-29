"""Verify packaged sync entry points match the runtime built-ins."""

from importlib.metadata import distribution

import pytest

import mirror.sync

pytestmark = pytest.mark.usefixtures("clean_plugin_registry")


def test_packaged_sync_entry_points_match_runtime_builtins():
    """Every runtime built-in sync method must be shipped as an entry point."""
    packaged = {
        entry_point.name
        for entry_point in distribution("mirror.py").entry_points
        if entry_point.group == "mirror.sync"
    }

    assert packaged == set(mirror.sync.methods)
