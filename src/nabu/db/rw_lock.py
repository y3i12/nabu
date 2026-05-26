"""
Read-Write Lock implementation for KuzuDB connection coordination.

Provides concurrent read access with exclusive write access,
essential for coordinating MCP tool queries with file watcher mutations.
"""

import threading
import logging
from contextlib import contextmanager
from typing import Optional

logger = logging.getLogger(__name__)


class RWLock:
    """
    Simple Read-Write Lock implementation.

    - Multiple readers can hold the lock simultaneously
    - Writers get exclusive access (no readers, no other writers)
    - Writers have priority (prevents reader starvation of writers)

    Usage:
        lock = RWLock()

        # Reader (concurrent access allowed)
        with lock.read():
            # read operations

        # Writer (exclusive access)
        with lock.write():
            # write operations

    Thread Safety:
        All methods are thread-safe. The lock can be used across
        multiple threads (MCP async loop, file watcher threads, etc.)
    """

    def __init__(self, name: str = "RWLock"):
        """
        Initialize the read-write lock.

        Args:
            name: Optional name for logging/debugging
        """
        self._name = name
        self._read_ready = threading.Condition(threading.Lock())
        self._readers = 0
        self._writers_waiting = 0
        self._writer_active = False

    @contextmanager
    def read(self, timeout: Optional[float] = None):
        """
        Acquire read lock (shared access).

        Multiple readers can hold the lock simultaneously.
        Blocks if a writer is active or writers are waiting.

        Args:
            timeout: Max seconds to wait for lock (None = wait forever)

        Yields:
            None (lock is held during context)

        Raises:
            TimeoutError: If lock cannot be acquired within timeout
        """
        acquired = self._acquire_read(timeout)
        if not acquired:
            raise TimeoutError(f"{self._name}: Failed to acquire read lock (timeout={timeout}s)")
        try:
            yield
        finally:
            self._release_read()

    @contextmanager
    def write(self, timeout: Optional[float] = None):
        """
        Acquire write lock (exclusive access).

        Only one writer can hold the lock. Blocks all readers.
        Writers have priority over readers to prevent starvation.

        Args:
            timeout: Max seconds to wait for lock (None = wait forever)

        Yields:
            None (lock is held during context)

        Raises:
            TimeoutError: If lock cannot be acquired within timeout
        """
        acquired = self._acquire_write(timeout)
        if not acquired:
            raise TimeoutError(f"{self._name}: Failed to acquire write lock (timeout={timeout}s)")
        try:
            yield
        finally:
            self._release_write()

    def _acquire_read(self, timeout: Optional[float] = None) -> bool:
        """
        Internal: Acquire read lock.

        Args:
            timeout: Max seconds to wait

        Returns:
            True if acquired, False if timeout
        """
        with self._read_ready:
            # Wait if writer is active or writers are waiting (writer priority)
            # This prevents writer starvation when there's constant read traffic
            if not self._read_ready.wait_for(
                lambda: not self._writer_active and self._writers_waiting == 0,
                timeout=timeout
            ):
                logger.warning(f"{self._name}: Read lock acquisition timed out")
                return False

            self._readers += 1
            logger.debug(f"{self._name}: Read lock acquired (readers={self._readers})")
            return True

    def _release_read(self):
        """Internal: Release read lock."""
        with self._read_ready:
            self._readers -= 1
            logger.debug(f"{self._name}: Read lock released (readers={self._readers})")

            # If no more readers, notify waiting writers
            if self._readers == 0:
                self._read_ready.notify_all()

    def _acquire_write(self, timeout: Optional[float] = None) -> bool:
        """
        Internal: Acquire write lock.

        Args:
            timeout: Max seconds to wait

        Returns:
            True if acquired, False if timeout
        """
        with self._read_ready:
            # Register as waiting writer (gives us priority over new readers)
            self._writers_waiting += 1
            logger.debug(f"{self._name}: Writer waiting (waiting={self._writers_waiting})")

            try:
                # Wait until no readers and no active writer
                if not self._read_ready.wait_for(
                    lambda: self._readers == 0 and not self._writer_active,
                    timeout=timeout
                ):
                    logger.warning(f"{self._name}: Write lock acquisition timed out")
                    return False

                self._writer_active = True
                logger.debug(f"{self._name}: Write lock acquired")
                return True

            finally:
                self._writers_waiting -= 1

    def _release_write(self):
        """Internal: Release write lock."""
        with self._read_ready:
            self._writer_active = False
            logger.debug(f"{self._name}: Write lock released")

            # Notify all waiting readers and writers
            self._read_ready.notify_all()

    @property
    def readers(self) -> int:
        """Current number of active readers."""
        with self._read_ready:
            return self._readers

    @property
    def writer_active(self) -> bool:
        """Whether a writer currently holds the lock."""
        with self._read_ready:
            return self._writer_active

    @property
    def writers_waiting(self) -> int:
        """Number of writers waiting for the lock."""
        with self._read_ready:
            return self._writers_waiting

    def __repr__(self) -> str:
        with self._read_ready:
            return (
                f"RWLock(name={self._name}, readers={self._readers}, "
                f"writer_active={self._writer_active}, writers_waiting={self._writers_waiting})"
            )
