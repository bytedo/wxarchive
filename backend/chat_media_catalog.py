"""Disposable SQLite filename index for a local media recovery session.

Only relative filenames are indexed. Message bodies, media bytes and keys are
never stored here. Each tree becomes visible after its complete scan commits;
cancelled scans roll back and can be retried. Readers and builders own their
connections, and the index is removed when its owner closes it.
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import tempfile
import threading
import weakref

from sns_snapshot import check_cancel


MAX_CATALOG_BYTES = 256 * 1024 * 1024
CATALOG_CACHE_KIB = 2048
CATALOG_BATCH_ITEMS = 256
CATALOG_BATCH_BYTES = 1024 * 1024
CATALOG_READ_ITEMS = 64
CATALOG_READY_TREES = 128


class MediaCatalogError(Exception):
    def __init__(self, code="media_database_unavailable"):
        self.code = code
        super().__init__("本机媒体文件索引暂时无法读取。")


class MediaFileCatalog:
    def __init__(self, parent=None, *, maximum_bytes=MAX_CATALOG_BYTES):
        self.parent = Path(parent).absolute() if parent is not None else None
        if self.parent is not None and (self.parent.resolve() != self.parent or not self.parent.is_dir()):
            raise MediaCatalogError("unsafe_media_source")
        if type(maximum_bytes) is not int or maximum_bytes < 64 * 1024:
            raise ValueError("media catalog size must be at least 64 KiB")
        self.maximum_bytes = maximum_bytes
        self._lock = threading.Lock()
        self._temporary = self._finalizer = self._path = None
        self._ready_trees = OrderedDict()
        self._closed = self._exhausted = False

    @contextmanager
    def _locked(self, cancel=None):
        while not self._lock.acquire(timeout=.05):
            check_cancel(cancel)
        try:
            check_cancel(cancel)
            if self._closed:
                raise MediaCatalogError()
            yield
        finally:
            self._lock.release()

    def _initialise(self):
        if self._path is not None:
            return
        temporary = tempfile.TemporaryDirectory(prefix=".chat-media-index-", dir=self.parent)
        directory = Path(temporary.name).absolute()
        # Cleanup is confined to this newly allocated directory, never the
        # account, archive, or caller's entire session directory.
        expected_parent = self.parent or Path(tempfile.gettempdir()).resolve()
        if directory.resolve() != directory or directory.parent != expected_parent:
            temporary.cleanup()
            raise MediaCatalogError("unsafe_media_source")
        path = directory / "filenames.sqlite"
        try:
            with closing(sqlite3.connect(path)) as connection:
                connection.execute("PRAGMA page_size=4096")
                connection.execute(f"PRAGMA max_page_count={self.maximum_bytes // 4096}")
                connection.execute(f"PRAGMA cache_size=-{CATALOG_CACHE_KIB}")
                connection.execute("PRAGMA temp_store=FILE")
                connection.executescript("""
                    CREATE TABLE trees(tree TEXT PRIMARY KEY NOT NULL);
                    CREATE TABLE files(
                        ordinal INTEGER PRIMARY KEY, tree TEXT NOT NULL,
                        name TEXT NOT NULL, path TEXT NOT NULL);
                    CREATE INDEX media_filename ON files(tree,name,ordinal);
                """)
        except BaseException:
            temporary.cleanup()
            raise
        self._temporary, self._path = temporary, path
        self._finalizer = weakref.finalize(self, temporary.cleanup)

    def _connect(self, *, readonly=False):
        mode = "ro" if readonly else "rw"
        connection = sqlite3.connect(self._path.as_uri() + "?mode=" + mode, uri=True)
        try:
            connection.execute(f"PRAGMA cache_size=-{CATALOG_CACHE_KIB}")
            connection.execute("PRAGMA temp_store=FILE")
            if not readonly:
                connection.execute(f"PRAGMA max_page_count={self.maximum_bytes // 4096}")
        except BaseException:
            connection.close()
            raise
        return connection

    def ensure(self, tree, enumerate_files, cancel=None):
        """Call the streaming scanner once per tree, atomically publishing it."""
        if not isinstance(tree, str) or not tree or len(tree) > 4096:
            raise MediaCatalogError("unsafe_media_source")
        with self._locked(cancel):
            if tree in self._ready_trees:
                self._ready_trees.move_to_end(tree)
                return
            try:
                self._initialise()
                with closing(self._connect()) as connection:
                    if connection.execute("SELECT 1 FROM trees WHERE tree=?", (tree,)).fetchone():
                        self._remember_tree(tree)
                        return
                    if self._exhausted:
                        raise MediaCatalogError("media_lookup_limit")
                    if cancel is not None:
                        connection.set_progress_handler(lambda: int(cancel.is_set()), 1000)
                    try:
                        connection.execute("BEGIN")
                        batch, size = [], 0
                        for name, relative in enumerate_files():
                            check_cancel(cancel)
                            if (not isinstance(name, str) or not name or not isinstance(relative, str)
                                    or not relative or relative.startswith("/") or "\\" in relative
                                    or ":" in relative or "\0" in relative or ".." in relative.split("/")):
                                raise MediaCatalogError("unsafe_media_source")
                            if len(name) > 240 or len(relative) > 32768:
                                raise MediaCatalogError("media_lookup_limit")
                            row = (tree, name.casefold(), relative)
                            row_size = sum(len(part.encode("utf-8")) for part in row)
                            if row_size > CATALOG_BATCH_BYTES:
                                raise MediaCatalogError("media_lookup_limit")
                            if batch and (len(batch) >= CATALOG_BATCH_ITEMS or size + row_size > CATALOG_BATCH_BYTES):
                                connection.executemany("INSERT INTO files(tree,name,path) VALUES(?,?,?)", batch)
                                batch, size = [], 0
                            batch.append(row)
                            size += row_size
                        if batch:
                            connection.executemany("INSERT INTO files(tree,name,path) VALUES(?,?,?)", batch)
                        check_cancel(cancel)
                        connection.execute("INSERT INTO trees VALUES(?)", (tree,))
                        connection.commit()
                        self._remember_tree(tree)
                    except BaseException:
                        connection.set_progress_handler(None, 0)
                        connection.rollback()
                        raise
            except (OSError, sqlite3.Error) as error:
                check_cancel(cancel)
                if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
                    self._exhausted = True
                    raise MediaCatalogError("media_lookup_limit") from None
                raise MediaCatalogError() from None

    def _remember_tree(self, tree):
        self._ready_trees[tree] = True
        self._ready_trees.move_to_end(tree)
        while len(self._ready_trees) > CATALOG_READY_TREES:
            self._ready_trees.popitem(last=False)

    def iter_paths(self, tree, name, cancel=None):
        """Stream all same-name paths; callers validate and bound candidates.

        Keeping all indexed paths allows an ambiguous filename to remain
        ambiguous, and permits a surviving match after earlier files disappear.
        """
        with self._locked(cancel):
            if self._path is None:
                return
            try:
                with closing(self._connect(readonly=True)) as connection:
                    if cancel is not None:
                        connection.set_progress_handler(lambda: int(cancel.is_set()), 1000)
                    cursor = connection.execute(
                        "SELECT path FROM files WHERE tree=? AND name=? ORDER BY ordinal", (tree, name.casefold()))
                    while rows := cursor.fetchmany(CATALOG_READ_ITEMS):
                        for (relative,) in rows:
                            check_cancel(cancel)
                            yield relative
            except (OSError, sqlite3.Error):
                check_cancel(cancel)
                raise MediaCatalogError() from None

    def stats(self):
        """Counters for diagnostics/benchmarks, without revealing filenames."""
        with self._locked():
            if self._path is None:
                return {"trees": 0, "files": 0, "bytes": 0}
            with closing(self._connect(readonly=True)) as connection:
                return {"trees": connection.execute("SELECT COUNT(*) FROM trees").fetchone()[0],
                        "files": connection.execute("SELECT COUNT(*) FROM files").fetchone()[0],
                        "bytes": self._path.stat().st_size}

    def _clear_locked(self):
        if self._temporary is not None:
            self._temporary.cleanup()
            self._finalizer.detach()
        self._temporary = self._finalizer = self._path = None
        self._exhausted = False
        self._ready_trees.clear()

    def clear(self):
        with self._locked():
            self._clear_locked()

    def close(self):
        with self._lock:
            if not self._closed:
                self._clear_locked()
                self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
