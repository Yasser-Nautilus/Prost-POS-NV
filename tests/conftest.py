"""Global pytest fixtures — applied to every test automatically."""
import pytest

from broast_pos.data.database.connection import DatabaseConnection


@pytest.fixture(autouse=True)
def _reset_db_singleton():
    """Reset the DB singleton before and after every test.

    Prevents test-order-dependent failures where one test's open singleton
    is silently reused by the next test's get_instance() call.
    """
    DatabaseConnection.reset()
    yield
    DatabaseConnection.reset()
