"""One writer per service, private storage, rollback journal and explicit schema."""

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path


def connect(path=":memory:"):
    if path != ":memory:":
        path = Path(path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.parent.stat().st_mode & 0o077 or path.parent.stat().st_uid != os.getuid():
            raise PermissionError("database directory requires owner-only access")
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    db = sqlite3.connect(path, timeout=2)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA secure_delete=ON")
    db.execute("PRAGMA temp_store=MEMORY")
    db.execute("PRAGMA cache_size=-1024")
    db.execute("PRAGMA journal_mode=DELETE")
    page_size = db.execute("PRAGMA page_size").fetchone()[0]
    db.execute(f"PRAGMA max_page_count={30 * 1024 * 1024 // page_size}")
    if db.execute("PRAGMA user_version").fetchone()[0] > 1:
        raise ValueError("database schema newer than this service")
    db.executescript("""
      BEGIN IMMEDIATE;
      CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY);
      INSERT OR IGNORE INTO schema_migrations VALUES (1);
      CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS delivery_transactions(
        token TEXT PRIMARY KEY, request TEXT UNIQUE, public_key TEXT, created REAL NOT NULL,
        state TEXT NOT NULL, held_id INTEGER, next_offset INTEGER, estimated_ms REAL NOT NULL);
      CREATE INDEX IF NOT EXISTS tx_created ON delivery_transactions(created);
      CREATE TABLE IF NOT EXISTS suppression_counts(reason TEXT PRIMARY KEY,n INTEGER NOT NULL);
      PRAGMA user_version=1;
      COMMIT;
    """)
    return db


@contextmanager
def immediate(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise
