import json
import sqlite3
import time
from collections.abc import Callable, Generator
from contextlib import closing, contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS collections (name TEXT PRIMARY KEY, changed_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS records (
    name TEXT NOT NULL, key TEXT NOT NULL, seq INTEGER NOT NULL, body TEXT NOT NULL, PRIMARY KEY (name, key)
);
"""
DOCUMENT_KEY = ""
LEGACY_DIR = "pre-sqlite"
BUSY_SECONDS = 30

RowKey = Callable[[dict], str]


# When a write happens; tests set the clock here.
def _now() -> float:
    return time.time()


# The SQLite file behind one story or voice folder: named records, each one document or a list of rows, and when each
# last changed. A row collection named in row_keys holds one row per key, kept where it was first saved; any other is
# replaced whole. Nothing is created until something is written, so looking at a folder never leaves a database behind.
class RecordDb:
    def __init__(self, path: Path, row_keys: dict[str, RowKey]):
        self.path = path
        self.row_keys = row_keys
        self._connection: sqlite3.Connection | None = None

    def _connect(self, create: bool) -> sqlite3.Connection | None:
        if self._connection is None and (create or self.path.exists()):
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._connection = sqlite3.connect(self.path, timeout=BUSY_SECONDS, isolation_level=None, check_same_thread=False)
            self._connection.execute("PRAGMA journal_mode=WAL")
            self._connection.executescript(SCHEMA)
        return self._connection

    # One write as a transaction; the viewer and a pass's process can both be writing, so each waits its turn.
    @contextmanager
    def _writing(self) -> Generator[sqlite3.Connection]:
        db = self._connect(create=True)
        assert db is not None
        db.execute("BEGIN IMMEDIATE")
        try:
            yield db
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")

    def _query(self, sql: str, args: tuple = ()) -> list[tuple]:
        db = self._connect(create=False)
        return db.execute(sql, args).fetchall() if db else []

    def names(self) -> list[str]:
        return [name for (name,) in self._query("SELECT name FROM collections ORDER BY name")]

    def changed_at(self, name: str) -> float | None:
        found = self._query("SELECT changed_at FROM collections WHERE name = ?", (name,))
        return found[0][0] if found else None

    def has(self, name: str) -> bool:
        return self.changed_at(name) is not None

    def remove(self, name: str):
        with self._writing() as db:
            db.execute("DELETE FROM records WHERE name = ?", (name,))
            db.execute("DELETE FROM collections WHERE name = ?", (name,))

    def remove_row(self, name: str, key: str):
        with self._writing() as db:
            db.execute("DELETE FROM records WHERE name = ? AND key = ?", (name, key))
            _touch(db, name, _now())

    # Each collection as (name, rows, bytes of body, when it last changed), by name.
    def stats(self) -> list[tuple[str, int, int, float]]:
        return self._query("SELECT c.name, COUNT(r.key), COALESCE(SUM(LENGTH(r.body)), 0), c.changed_at FROM collections c "
                           "LEFT JOIN records r ON r.name = c.name GROUP BY c.name ORDER BY c.name")

    # One statement on a read-only connection, so nothing typed into the debug page can change the records: its columns
    # and up to `limit` rows.
    def inspect(self, sql: str, params: tuple = (), limit: int = 500) -> tuple[list[str], list[tuple]]:
        if not self.path.exists():
            raise ValueError(f"{self.path.name} doesn't exist yet: nothing has been saved in this folder.")
        with closing(sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True, timeout=BUSY_SECONDS)) as db:
            try:
                cursor = db.execute(sql, params)
                return [c[0] for c in cursor.description or []], cursor.fetchmany(limit)
            except sqlite3.Error as e:
                raise ValueError(f"SQLite says: {e}. The tables are collections(name, changed_at) and "
                                 "records(name, key, seq, body), and the page only reads.") from None

    # A collection's rows as (key, body), in the order they were first saved.
    def rows(self, name: str) -> list[tuple[str, str]]:
        return [(key, body) for key, body in self._query("SELECT key, body FROM records WHERE name = ? ORDER BY seq", (name,))]

    def document(self, name: str) -> str | None:
        found = self._query("SELECT body FROM records WHERE name = ? AND key = ?", (name, DOCUMENT_KEY))
        return found[0][0] if found else None

    def put_document(self, name: str, body: str):
        with self._writing() as db:
            _replace(db, name, [(DOCUMENT_KEY, body)], _now())

    def replace_rows(self, name: str, bodies: list[str]):
        with self._writing() as db:
            _replace(db, name, [(self._key(name, body, n), body) for n, body in enumerate(bodies)], _now())

    def save_row(self, name: str, body: str):
        if name not in self.row_keys:
            raise ValueError(f"{name} has no row key, so its rows can only be written whole. Add it to the row keys.")
        with self._writing() as db:
            _upsert(db, name, self._key(name, body, None), body)
            _touch(db, name, _now())

    # A row's key from its own fields, or its position for a collection written whole. A row that isn't JSON keeps its
    # position, so it's still stored and reported as unreadable rather than lost.
    def _key(self, name: str, body: str, position: int | None) -> str:
        if name not in self.row_keys:
            return str(position)
        try:
            return self.row_keys[name](json.loads(body))
        except (ValueError, KeyError, TypeError, AttributeError):
            return f"unreadable-{position}"

    # Takes in a folder's record files from before the database, each with its file's time as when it last changed, so
    # what's out of date stays out of date. The files then move to pre-sqlite/ instead of being deleted. Another process
    # that got here first wins, and the files are left to it.
    def import_files(self, root: Path, names: list[str]) -> bool:
        with self._writing() as db:
            if db.execute("SELECT 1 FROM collections LIMIT 1").fetchone():
                return False
            for name in names:
                path = root / name
                text = path.read_text(encoding="utf-8")
                if ".jsonl" in name:
                    lines = [line for line in text.splitlines() if line.strip()]
                    for n, line in enumerate(lines):
                        _upsert(db, name, self._key(name, line, n), line)
                else:
                    _replace(db, name, [(DOCUMENT_KEY, text)], path.stat().st_mtime)
                _touch(db, name, path.stat().st_mtime)
        for name in names:
            moved = root / LEGACY_DIR / name
            moved.parent.mkdir(parents=True, exist_ok=True)
            (root / name).replace(moved)
        return True


def _upsert(db: sqlite3.Connection, name: str, key: str, body: str):
    db.execute(
        "INSERT INTO records (name, key, seq, body) "
        "VALUES (?, ?, (SELECT COALESCE(MAX(seq), -1) + 1 FROM records WHERE name = ?), ?) "
        "ON CONFLICT (name, key) DO UPDATE SET body = excluded.body",
        (name, key, name, body),
    )


def _replace(db: sqlite3.Connection, name: str, rows: list[tuple[str, str]], changed_at: float):
    db.execute("DELETE FROM records WHERE name = ?", (name,))
    db.executemany("INSERT INTO records (name, key, seq, body) VALUES (?, ?, ?, ?)",
                   [(name, key, n, body) for n, (key, body) in enumerate(rows)])
    _touch(db, name, changed_at)


def _touch(db: sqlite3.Connection, name: str, changed_at: float):
    db.execute("INSERT INTO collections (name, changed_at) VALUES (?, ?) "
               "ON CONFLICT (name) DO UPDATE SET changed_at = excluded.changed_at", (name, changed_at))
