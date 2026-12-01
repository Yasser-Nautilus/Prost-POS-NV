"""Only one copy of the POS may run against one database.

Before: nothing stopped a second copy (double-click on the icon) from
starting on the same database, each with its own cart, printer connections
and kitchen queue.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest

from broast_pos.infrastructure.single_instance import SingleInstanceLock

HOLDER = textwrap.dedent("""
    import sys, time
    sys.path.insert(0, {root!r})
    from broast_pos.infrastructure.single_instance import SingleInstanceLock
    lock = SingleInstanceLock({db!r})
    print("got" if lock.acquire() else "refused", flush=True)
    time.sleep(60)
""")


def _hold(db, root):
    p = subprocess.Popen([sys.executable, "-c", HOLDER.format(db=str(db), root=root)],
                         stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "got"
    return p


@pytest.fixture
def root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_second_copy_is_refused_while_the_first_runs(tmp_path, root):
    db = tmp_path / "pos.db"
    first = _hold(db, root)
    try:
        assert SingleInstanceLock(db).acquire() is False
    finally:
        first.kill()
        first.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="SIGKILL")
def test_lock_of_a_crashed_copy_is_taken_over(tmp_path, root):
    db = tmp_path / "pos.db"
    first = _hold(db, root)
    os.kill(first.pid, signal.SIGKILL)  # crash: the lock file stays behind
    first.wait()
    assert os.path.exists(str(db) + ".lock")
    t = time.perf_counter()
    lock = SingleInstanceLock(db)
    assert lock.acquire() is True
    assert time.perf_counter() - t < 3
    lock.release()


def test_other_databases_are_not_blocked(tmp_path, root):
    first = _hold(tmp_path / "a.db", root)
    try:
        lock = SingleInstanceLock(tmp_path / "b.db")
        assert lock.acquire() is True
        lock.release()
    finally:
        first.kill()
        first.wait()


def test_released_lock_lets_the_next_start_run(tmp_path):
    a = SingleInstanceLock(tmp_path / "pos.db")
    assert a.acquire()
    a.release()
    b = SingleInstanceLock(tmp_path / "pos.db")
    assert b.acquire()
    b.release()


def test_main_refuses_to_start_a_second_copy(monkeypatch, tmp_path):
    import broast_pos.main as main_mod

    told = []
    from broast_pos.data.database.connection import DatabaseConnection

    DatabaseConnection.reset()
    monkeypatch.setattr(main_mod.DatabaseConnection, "get_instance",
                        classmethod(lambda cls, p=None: DatabaseConnection(str(tmp_path / "pos.db"))))
    monkeypatch.setattr(main_mod.SingleInstanceLock, "acquire", lambda self: False)
    monkeypatch.setattr(main_mod, "_tell_already_running", lambda: told.append(True))
    monkeypatch.setattr(main_mod.config, "validate_production_secrets", lambda: None)
    monkeypatch.setattr(main_mod, "initialise_database",
                        lambda db: (_ for _ in ()).throw(AssertionError("DB touched by a second copy")))
    try:
        assert main_mod.main() == 2
        assert told == [True]
    finally:
        DatabaseConnection.reset()
