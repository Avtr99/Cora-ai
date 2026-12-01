import sqlite3
import os
import re
import logging
import threading


from ..config import get_settings

logger = logging.getLogger(__name__)

_MIGRATION_FILENAME_RE = re.compile(r"^\d{3}_[a-zA-Z0-9_]+\.sql$")

# Makes ``ADD COLUMN`` migrations idempotent when another path already
# created the schema (e.g. ``ensure_document_store_tables``). Matches only
# simple one-line ``ALTER TABLE t ADD COLUMN c ...;`` statements — keep
# migrations in that form (no quoted identifiers, schema prefixes, or
# multi-line clauses).
_ADD_COLUMN_RE = re.compile(
    r"^\s*ALTER\s+TABLE\s+(?P<table>\w+)\s+ADD\s+COLUMN\s+(?P<column>\w+)[^;]*;",
    re.IGNORECASE | re.MULTILINE,
)


def _columns_in_table(conn: sqlite3.Connection, table_name: str) -> set[str]:
    """Return the set of column names in a SQLite table."""
    # Validate the table name to avoid accidental string interpolation issues,
    # even though callers currently only pass migration-controlled identifiers.
    if not re.fullmatch(r"\w+", table_name):
        raise ValueError(f"Invalid table name: {table_name!r}")
    cursor = conn.execute(f"PRAGMA table_info({table_name})")
    return {row["name"] for row in cursor.fetchall()}


def _skip_existing_add_columns(conn: sqlite3.Connection, script: str) -> str:
    """Remove ``ALTER TABLE ... ADD COLUMN`` lines for columns that already exist.

    SQLite does not support ``ADD COLUMN IF NOT EXISTS``, so migrations that
    add columns can fail when a previous code path already created the schema
    (e.g. ``ensure_document_store_tables`` running before ``run_migrations``).
    Filtering those statements lets us record the migration while avoiding
    duplicate-column errors.
    """
    existing: dict[str, set[str]] = {}

    def _replace(match: re.Match[str]) -> str:
        table = match.group("table").lower()
        column = match.group("column").lower()
        if table not in existing:
            existing[table] = {c.lower() for c in _columns_in_table(conn, table)}
        if column in existing[table]:
            logger.warning(
                f"Column '{column}' already exists in '{table}'; skipping ADD COLUMN"
            )
            return ""
        return match.group(0)

    return _ADD_COLUMN_RE.sub(_replace, script)


_thread_local = threading.local()
_ensured_dirs: set[str] = set()
_dirs_lock = threading.Lock()


class _PooledConnection(sqlite3.Connection):
    """Thread-local reusable SQLite connection whose ``close()`` releases the lease."""

    _pooled: bool = False
    _in_use: bool = False
    _closed_real: bool = False

    def close(self) -> None:
        if not self._pooled:
            super().close()
            return
        if self._closed_real:
            return
        try:
            self.rollback()
        except sqlite3.Error:
            self._real_close()
            return
        self._in_use = False

    def _real_close(self) -> None:
        if not self._closed_real:
            self._closed_real = True
            self._in_use = False
            super().close()


def close_thread_connection() -> None:
    """Explicitly close the current thread's cached SQLite connection, if any."""
    cached: _PooledConnection | None = getattr(_thread_local, "conn", None)
    if cached is not None:
        cached._real_close()
        _thread_local.conn = None
        _thread_local.conn_key = None


def _configure_connection(conn: sqlite3.Connection, journal_mode: str) -> None:
    conn.row_factory = sqlite3.Row
    # Configure SQLite concurrency/integrity. The journal mode is controlled by
    # settings so it can be matched to the filesystem. In Docker, the DB lives
    # on a named volume (supports WAL). For local dev, WAL is the default.
    # Only change journal mode if it differs from the desired mode. Setting
    # journal_mode on every connection is wasteful (it's a persistent DB-level
    # property, not per-connection) and can fail if the mode change requires
    # exclusive access (e.g. WAL→DELETE needs to checkpoint and remove sidecar
    # files). If the DB is already in the desired mode, skip the PRAGMA.
    current_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
    if current_mode.lower() != journal_mode.lower():
        conn.execute(f"PRAGMA journal_mode={journal_mode};")
    # Wait up to 5000ms if the db is locked
    conn.execute("PRAGMA busy_timeout=5000;")
    # Safe with WAL, improves performance
    conn.execute("PRAGMA synchronous=NORMAL;")
    # Enable foreign keys
    conn.execute("PRAGMA foreign_keys=ON;")


def get_db_path() -> str:
    db_path = get_settings().DATABASE_URL
    if db_path.startswith("sqlite:///"):
        # Strip sqlite:/// prefix
        db_path = db_path[10:]
    if db_path == ":memory:":
        return db_path

    # Ensure directory exists once per unique parent path
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent not in _ensured_dirs:
        with _dirs_lock:
            if parent not in _ensured_dirs:
                os.makedirs(parent, exist_ok=True)
                _ensured_dirs.add(parent)
    elif not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    return db_path


def _file_identity(abs_path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(abs_path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _open_configured_connection(
    db_path: str,
    journal_mode: str,
    *,
    factory: type[sqlite3.Connection] | None = None,
) -> sqlite3.Connection:
    if factory is not None:
        conn = sqlite3.connect(db_path, check_same_thread=False, factory=factory)
    else:
        conn = sqlite3.connect(db_path, check_same_thread=False)
    try:
        _configure_connection(conn, journal_mode)
    except Exception:
        conn.close()
        raise
    return conn


def get_connection() -> sqlite3.Connection:
    db_path = get_db_path()
    settings = get_settings()
    journal_mode = settings.SQLITE_JOURNAL_MODE
    if db_path == ":memory:":
        return _open_configured_connection(db_path, journal_mode)

    abs_path = os.path.abspath(db_path)
    journal_lower = journal_mode.lower()
    cached: _PooledConnection | None = getattr(_thread_local, "conn", None)
    cached_key = getattr(_thread_local, "conn_key", None)

    if cached is not None:
        file_id = _file_identity(abs_path)
        key = (abs_path, journal_lower, file_id)
        if cached._closed_real or file_id is None or cached_key != key:
            if not cached._in_use:
                cached._real_close()
            else:
                cached._pooled = False
            _thread_local.conn = None
            _thread_local.conn_key = None
            cached = None
        elif not cached._in_use:
            cached._in_use = True
            return cached
        else:
            # Nested get_connection() on the same thread while outer lease is active:
            # return an isolated one-off connection so transactions never collide.
            return _open_configured_connection(db_path, journal_mode)

    pooled = _open_configured_connection(db_path, journal_mode, factory=_PooledConnection)
    assert isinstance(pooled, _PooledConnection)
    pooled._pooled = True
    pooled._in_use = True
    _thread_local.conn = pooled
    _thread_local.conn_key = (abs_path, journal_lower, _file_identity(abs_path))
    return pooled

def run_migrations():
    """Runs pending .sql migrations from the migrations directory."""
    conn = get_connection()
    try:
        # Ensure migrations table exists
        conn.execute('''
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        
        # Get applied migrations
        cursor = conn.cursor()
        cursor.execute("SELECT version FROM schema_migrations")
        applied = {row['version'] for row in cursor.fetchall()}
        
        migrations_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "migrations")
        if not os.path.exists(migrations_dir):
            logger.warning(f"Migrations directory not found at {migrations_dir}")
            return
            
        # Get available migrations, sorted by filename
        migration_files = sorted([f for f in os.listdir(migrations_dir) if f.endswith(".sql")])
        
        for file in migration_files:
            if not _MIGRATION_FILENAME_RE.match(file):
                logger.error(f"Ignoring migration with invalid filename: {file}")
                continue
            if file not in applied:
                logger.info(f"Applying migration {file}...")
                with open(os.path.join(migrations_dir, file), 'r') as f:
                    script = _skip_existing_add_columns(conn, f.read())

                # Run the migration (may be a no-op if every ADD COLUMN was skipped)
                cursor.executescript(script)
                # Record it
                cursor.execute("INSERT OR IGNORE INTO schema_migrations (version) VALUES (?)", (file,))
                conn.commit()
                logger.info(f"Successfully applied {file}.")
                
    except Exception as e:
        logger.error(f"Migration failed: {e}")
        conn.rollback()
        raise
    finally:
        conn.close()
