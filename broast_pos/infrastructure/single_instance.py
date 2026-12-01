"""One running copy of the POS per database file.

Two copies on one PC would each hold their own cart, their own printer
connections and their own kitchen print queue against the same database:
tickets could interleave on the shared printer and a cart parked in one copy
would be invisible in the other. The lock lives next to the database file, so
copies pointed at different databases (tests, a training DB) still run.

``QLockFile`` writes the owner's PID into the lock. If that process no longer
exists (crash, power cut, killed from Task Manager), the lock is stale and the
next start takes it over instead of refusing forever.
"""
from __future__ import annotations

import logging
from pathlib import Path

from PyQt6.QtCore import QLockFile

logger = logging.getLogger(__name__)


class SingleInstanceLock:
    def __init__(self, db_path: str | Path) -> None:
        self.path = str(Path(db_path).with_name(Path(db_path).name + ".lock"))
        self._lock = QLockFile(self.path)
        # A crashed copy's lock counts as stale as soon as its PID is gone;
        # 0 disables the age-based rule so a long shift is never "stale".
        self._lock.setStaleLockTime(0)

    def acquire(self) -> bool:
        """Take the lock. False when another live copy holds it."""
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        if self._lock.tryLock(500):
            return True
        if self._lock.error() == QLockFile.LockError.LockFailedError:
            ok, pid, host, _app = self._lock.getLockInfo()
            logger.error("Another copy of the POS is running (pid %s on %s)", pid if ok else "?", host if ok else "?")
            return False
        # The lock file itself could not be written: never keep the shop from
        # starting over the guard; log it and run unguarded.
        logger.error("Could not create the single-instance lock %s (%s); starting without it",
                     self.path, self._lock.error())
        return True

    def release(self) -> None:
        if self._lock.isLocked():
            self._lock.unlock()
