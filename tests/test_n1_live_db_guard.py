"""N1 regression — test suite must never open the live database on disk."""
from __future__ import annotations

import os

from broast_pos.data.database.connection import _DEFAULT_DB_PATH, DatabaseConnection


def test_no_path_redirects_to_memory(tmp_path):
    """get_instance() with no explicit path must redirect to ':memory:' in tests,
    not open the live on-disk database."""
    db = DatabaseConnection.get_instance()
    assert db.path == ":memory:", (
        f"Expected ':memory:' but got {db.path!r}. "
        "The live DB path must never be opened during tests."
    )


def test_explicit_default_path_redirects_to_memory():
    """get_instance(_DEFAULT_DB_PATH) must also redirect to ':memory:' in tests."""
    db = DatabaseConnection.get_instance(_DEFAULT_DB_PATH)
    assert db.path == ":memory:"


def test_memory_path_is_unchanged():
    """An explicit ':memory:' request must pass through unmodified."""
    db = DatabaseConnection.get_instance(":memory:")
    assert db.path == ":memory:"


def test_tmp_file_path_is_unchanged(tmp_path):
    """A temporary file path must NOT be redirected — it is not the live DB."""
    path = str(tmp_path / "test.db")
    db = DatabaseConnection.get_instance(path)
    assert db.path == path


def test_live_db_file_not_created_at_default_path(tmp_path):
    """After the redirect, the default live DB file must not exist on disk."""
    DatabaseConnection.get_instance()
    assert not os.path.exists(_DEFAULT_DB_PATH), (
        f"Live DB file was created at {_DEFAULT_DB_PATH!r} during tests. "
        "The redirect did not work."
    )
