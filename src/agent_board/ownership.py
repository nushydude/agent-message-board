"""Cooperative cross-process ownership shared by service and offline maintenance."""
import os
from pathlib import Path


def canonical_database(path):
    """Resolve relative paths and filesystem aliases before choosing the lock file."""
    return os.path.normcase(str(Path(path).resolve()))


class DatabaseOwnership:
    """Keep the legacy worker lock name; never unlink an ownership lock file."""

    def __init__(self, path):
        self.path = canonical_database(path)
        self.lock = None

    def acquire(self):
        if self.lock is not None:
            raise RuntimeError("database ownership already acquired")
        lock = open(self.path + ".delivery.lock", "a+b")  # noqa: SIM115
        try:
            lock.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            lock.close()
            raise RuntimeError("another service or worker already owns this database") from None
        self.lock = lock
        return self

    def check(self, path):
        if self.lock is None or self.lock.closed or self.path != canonical_database(path):
            raise RuntimeError("active ownership of this canonical database is required")

    def close(self):
        if self.lock is not None:
            self.lock.close()
            self.lock = None

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *_):
        self.close()
