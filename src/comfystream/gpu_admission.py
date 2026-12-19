"""One GPU's admission lock, shared by containers through a file on a common volume.

The owner holds an exclusive lock on the file while its model occupies GPU
memory. A contender publishes demand as a locked ``<file>.waiter_*`` file and
polls the main lock. An idle owner that sees live demand unloads its model and
releases. Waiter files left unlocked by crashed processes are not demand.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path

POLL_S = 0.05


def _try_lock(handle):
    """Nonblocking lock, also used to distinguish live demand from crash debris."""
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


class SharedGpuLock:
    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path)
        self._handle = None

    @property
    def held(self) -> bool:
        return self._handle is not None

    def _open(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        # A Windows lock denies other readers access to byte zero. Inspect metadata only.
        if os.fstat(handle.fileno()).st_size == 0:
            handle.write(b"0")
            handle.flush()
        return handle

    def requested(self) -> bool:
        """Whether another process is waiting for this GPU right now."""
        for path in self.path.parent.glob(self.path.name + ".waiter_*"):
            try:
                with path.open("r+b") as handle:
                    try:
                        _try_lock(handle)
                    except OSError:
                        return True
            except FileNotFoundError:
                continue
        return False

    def try_acquire(self) -> bool:
        if self._handle is not None:
            return True
        handle = self._open()
        try:
            _try_lock(handle)
        except OSError:
            handle.close()
            return False
        self._handle = handle
        return True

    async def acquire(self) -> None:
        """Wait for the lock, publishing demand so an idle owner releases it."""
        if self._handle is not None:
            return
        handle = self._open()
        demand = None
        demand_path = None
        admitted = False
        try:
            while True:
                try:
                    _try_lock(handle)
                    self._handle = handle
                    admitted = True
                    return
                except OSError:
                    if demand is None:
                        descriptor, name = tempfile.mkstemp(
                            prefix=self.path.name + ".waiter_",
                            dir=self.path.parent,
                        )
                        demand_path = Path(name)
                        demand = os.fdopen(descriptor, "r+b")
                        demand.write(b"0")
                        demand.flush()
                        _try_lock(demand)
                    await asyncio.sleep(POLL_S)
        finally:
            if demand is not None:
                demand.close()
            if demand_path is not None:
                demand_path.unlink(missing_ok=True)
            if not admitted:
                handle.close()

    def release(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None
