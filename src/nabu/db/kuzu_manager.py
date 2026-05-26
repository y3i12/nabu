"""
KuzuDB Connection Manager

Singleton manager ensuring one Database instance per database file.
Prevents corruption from multiple Database instances.

Enhanced with read-write lock coordination for safe concurrent access
from MCP tools (readers) and file watcher (writer).
"""

import kuzu
import threading
import asyncio
import time
import logging
from typing import Optional, Any, Literal
from contextlib import contextmanager
from pathlib import Path

from nabu.db.rw_lock import RWLock

logger = logging.getLogger(__name__)

# Type alias for connection mode
ConnectionMode = Literal['read', 'write']


class KuzuConnectionManager:
    """
    Singleton manager for KuzuDB Database instances with R/W coordination.

    Ensures single Database instance per database file path.
    Provides connection lifecycle management with proper extension loading.
    Coordinates concurrent access from multiple threads (MCP tools, file watcher).

    Connection Modes:
        - 'read': For queries (concurrent access allowed)
        - 'write': For mutations (exclusive access)

    Usage:
        # Initialize (once at startup)
        manager = KuzuConnectionManager.get_instance("/path/to/db.kuzu")

        # Read operations (MCP tools) - concurrent access allowed
        result = manager.execute("MATCH (n) RETURN count(n)")

        # Write operations (file watcher) - exclusive access
        with manager.connection(mode='write') as conn:
            conn.execute("BEGIN TRANSACTION")
            conn.execute("CREATE ...")
            conn.execute("COMMIT")

        # Flush and reopen (waits for all connections to close)
        manager.flush_and_reopen()
    """

    _instances = {}  # Map: db_path -> manager instance
    _lock = threading.Lock()  # For singleton creation only

    def __init__(self, db_path: str):
        """
        Initialize manager with Database instance.

        Args:
            db_path: Path to database file

        Note:
            Database is always opened in read-write mode to ensure
            all connections see committed changes immediately.
            Read-only behavior can be enforced at the application level.
        """
        self.db_path = str(Path(db_path).resolve())

        # Connection tracking
        self._active_connections: set = set()
        self._conn_lock = threading.Lock()

        # Read-write coordination
        self._rw_lock = RWLock(name=f"KuzuRW:{Path(db_path).name}")

        # Flush protection
        self._flush_lock = threading.Lock()
        self._flush_in_progress = False

        logger.info(f"Creating KuzuDB Database instance: {self.db_path}")
        self.db = kuzu.Database(self.db_path, read_only=False)
        logger.info(f"Database instance created successfully")

    @classmethod
    def get_instance(cls, db_path: str) -> 'KuzuConnectionManager':
        """
        Get or create manager instance for database path.

        Thread-safe singleton per database path.

        Args:
            db_path: Path to database file

        Returns:
            KuzuConnectionManager instance

        Note:
            Only one Database instance exists per path, shared by all
            readers and writers. This ensures all connections see
            committed changes immediately.
        """
        # Normalize path for consistent key
        normalized_path = str(Path(db_path).resolve())

        if normalized_path not in cls._instances:
            with cls._lock:
                # Double-check locking
                if normalized_path not in cls._instances:
                    cls._instances[normalized_path] = cls(db_path)

        return cls._instances[normalized_path]

    @contextmanager
    def connection(
        self,
        load_extensions: bool = True,
        timeout_ms: int = 5000,
        mode: ConnectionMode = 'read',
        lock_timeout: float = 30.0
    ):
        """
        Context manager for connection lifecycle with R/W coordination.

        Creates connection, optionally loads extensions, yields, then closes.
        Tracks active connections for safe flush_and_reopen().

        Args:
            load_extensions: Whether to load FTS/VECTOR extensions
            timeout_ms: Query timeout in milliseconds (default: 5000ms = 5s)
            mode: 'read' for queries (shared), 'write' for mutations (exclusive)
            lock_timeout: Seconds to wait for lock acquisition (default: 30s)

        Yields:
            kuzu.Connection instance

        Raises:
            TimeoutError: If lock cannot be acquired within timeout
            RuntimeError: If database flush is in progress

        Example:
            # Read (concurrent)
            with manager.connection(mode='read') as conn:
                result = conn.execute("MATCH (n) RETURN n")

            # Write (exclusive)
            with manager.connection(mode='write') as conn:
                conn.execute("BEGIN TRANSACTION")
                conn.execute("CREATE ...")
                conn.execute("COMMIT")
        """
        # Check flush guard BEFORE acquiring lock
        with self._flush_lock:
            if self._flush_in_progress:
                raise RuntimeError(
                    f"Database flush in progress for {self.db_path} - retry later"
                )

        # Acquire appropriate lock
        lock_context = self._rw_lock.write if mode == 'write' else self._rw_lock.read

        with lock_context(timeout=lock_timeout):
            # Double-check flush guard after acquiring lock
            with self._flush_lock:
                if self._flush_in_progress:
                    raise RuntimeError(
                        f"Database flush in progress for {self.db_path} - retry later"
                    )

            # Create connection
            conn = kuzu.Connection(self.db)

            # Track this connection
            with self._conn_lock:
                self._active_connections.add(conn)

            try:
                # Set query timeout
                conn.set_query_timeout(timeout_ms)

                if load_extensions:
                    self._load_extensions(conn)

                yield conn

            finally:
                # Untrack and close connection
                with self._conn_lock:
                    self._active_connections.discard(conn)
                try:
                    conn.close()
                except Exception:
                    pass  # Connection may already be closed

    def _load_extensions(self, conn) -> None:
        """
        Load FTS and VECTOR extensions (idempotent).

        Args:
            conn: Active KuzuDB connection
        """
        for ext in ["FTS", "VECTOR"]:
            try:
                conn.execute(f"LOAD {ext};")
            except RuntimeError as e:
                if "already loaded" not in str(e):
                    raise
                # Extension already loaded - this is fine

    def execute(
        self,
        query: str,
        params: Optional[dict] = None,
        load_extensions: bool = True,
        timeout_ms: int = 5000,
        mode: ConnectionMode = 'read'
    ) -> Any:
        """
        Execute query with ephemeral connection.

        Args:
            query: Cypher query string
            params: Optional query parameters
            load_extensions: Whether to load extensions
            timeout_ms: Query timeout in milliseconds (default: 5000ms = 5s)
            mode: 'read' for queries, 'write' for mutations

        Returns:
            Query result
        """
        with self.connection(
            load_extensions=load_extensions,
            timeout_ms=timeout_ms,
            mode=mode
        ) as conn:
            if params:
                return conn.execute(query, params)
            else:
                return conn.execute(query)

    async def execute_async(
        self,
        query: str,
        params: Optional[dict] = None,
        load_extensions: bool = True,
        timeout_ms: int = 5000,
        mode: ConnectionMode = 'read'
    ) -> Any:
        """
        Async wrapper for query execution.

        Runs query in thread pool executor to avoid blocking event loop.

        Args:
            query: Cypher query string
            params: Optional query parameters
            load_extensions: Whether to load extensions
            timeout_ms: Query timeout in milliseconds (default: 5000ms = 5s)
            mode: 'read' for queries, 'write' for mutations

        Returns:
            Query result
        """
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            None,
            lambda: self.execute(query, params, load_extensions, timeout_ms, mode)
        )

    def flush_and_reopen(self, timeout: float = 60.0) -> None:
        """
        Force flush by closing and reopening Database instance.

        This ensures all pending WAL entries and catalog changes are persisted
        to disk. Useful after DDL operations (DROP/CREATE INDEX) that may not
        be immediately visible to new connections.

        Acquires exclusive write lock and waits for all active connections
        to close before flushing.

        Args:
            timeout: Max seconds to wait for lock and connections (default: 60s)

        Raises:
            TimeoutError: If lock or connection close times out

        Note:
            This is a heavy operation - use sparingly. Intended for batch
            update boundaries where index consistency is critical.
        """
        logger.info(f"flush_and_reopen requested for {self.db_path}")

        # Acquire write lock (blocks new reads and writes)
        with self._rw_lock.write(timeout=timeout):
            # Set flush guard (blocks new connection() calls that slip through)
            with self._flush_lock:
                self._flush_in_progress = True

            try:
                # Wait for active connections to close (with timeout)
                start_time = time.time()
                while True:
                    with self._conn_lock:
                        if not self._active_connections:
                            break
                        active_count = len(self._active_connections)

                    elapsed = time.time() - start_time
                    if elapsed > timeout:
                        raise TimeoutError(
                            f"Timeout ({timeout}s) waiting for {active_count} "
                            f"connection(s) to close on {self.db_path}"
                        )

                    logger.debug(
                        f"Waiting for {active_count} connection(s) to close "
                        f"({elapsed:.1f}s elapsed)..."
                    )
                    time.sleep(0.1)

                # Close and reopen database
                logger.info(f"Flushing database (close/reopen): {self.db_path}")
                self.db.close()
                self.db = kuzu.Database(self.db_path, read_only=False)
                logger.info(f"Database reopened after flush: {self.db_path}")

            finally:
                # Clear flush guard
                with self._flush_lock:
                    self._flush_in_progress = False

    def close(self) -> None:
        """
        Close Database instance and remove from registry.

        Should only be called during shutdown or before deleting database file.
        """
        if self.db:
            logger.info(f"Closing Database instance: {self.db_path}")
            self.db.close()
            self.db = None

            # Remove from registry
            if self.db_path in self._instances:
                del self._instances[self.db_path]

    @classmethod
    def close_all(cls) -> None:
        """Close all managed Database instances."""
        with cls._lock:
            for manager in list(cls._instances.values()):
                manager.close()
            cls._instances.clear()

    @property
    def active_connection_count(self) -> int:
        """Number of currently active connections."""
        with self._conn_lock:
            return len(self._active_connections)

    @property
    def is_flush_in_progress(self) -> bool:
        """Whether a flush operation is currently in progress."""
        with self._flush_lock:
            return self._flush_in_progress

    def __repr__(self) -> str:
        return (
            f"KuzuConnectionManager(path={self.db_path}, "
            f"active_conns={self.active_connection_count}, "
            f"flush_in_progress={self.is_flush_in_progress})"
        )
