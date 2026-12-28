"""The parse of each entry file, kept on disk between processes.

Every `ar` verb is its own process, and on a store of 1,542 entries nearly all
of a read was YAML: 1.3 s of CPU to rebuild documents that had not changed.
`Store` reads and digests the bytes of every file on every scan, as it always
did; this only answers "have these exact bytes been parsed before".

What it holds is the raw document `merge.checked_load` returned, never an
entry: `Entry.from_dict` still runs on every hit, so a record a newer core
wrote is refused by an older one whichever of them parsed it (#45).

It is derived, and nothing may depend on it. `state/.cache/` ignores itself, so
git, `ar session` and the tamper scan never see it; `ar validate` neither reads
nor writes it; and any trouble with the file -- locked, corrupt, read-only, a
full disk -- means the YAML is parsed, with no word said.
"""
from __future__ import annotations

import hashlib
import io
import json
import pathlib

import yaml

from . import merge

#: Seconds to wait for a peer's commit, which takes milliseconds. Past that,
#: parsing is the better use of the time.
BUSY_SECONDS = 0.25


def freeze(document) -> str | None:
    """`document` as JSON text that reads back as exactly the same document,
    or None for one JSON would change: a date, a key that is not a string, a
    non-finite number."""
    try:
        text = json.dumps(document, allow_nan=False)
        return text if _same(json.loads(text), document) else None
    except (TypeError, ValueError, RecursionError):
        return None


def _same(a, b) -> bool:
    """Equal in type as well as value, all the way down: `==` takes 1 for True
    and for 1.0, and a record field that changes type on its second read is a
    different record. Key order counts too, because views render in it."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return list(a) == list(b) and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(map(_same, a, b))
    return a == b


class ParseCache:
    """One store's cache for one scan: `get`, `put`, then one `flush`.

    The file is opened when the first document is asked for, so a scan the
    process can answer from memory costs nothing. A read never opens it for
    writing; `writable=False` (`ar ui`) also drops every `put`."""

    def __init__(self, directory: pathlib.Path, writable: bool):
        self.dir = directory
        self.path = directory / f"entries-{merge.PARSE_FORMAT}.sqlite3"
        self.writable = writable
        self._rows: dict[str, tuple] | None = None
        self._new: list[tuple] = []
        # The same bytes are another text under another locale, and could be
        # another document under another PyYAML or without libyaml.
        self._parser = " ".join((yaml.__version__, merge._SafeBase.__name__,
                                 io.TextIOWrapper(io.BytesIO()).encoding))

    def get(self, name: str, digest: str) -> str | None:
        """The frozen document parsed from the file `name` holding the bytes
        whose full sha256 is `digest`."""
        if self._rows is None:
            self._rows = self._load()
        stored, seal, document = self._rows.get(name, (None, None, None))
        if stored != digest or seal != self._seal(name, digest, document):
            return None
        return document

    def put(self, name: str, digest: str, document) -> str | None:
        """Keep a document that was just parsed, for `flush` to write. Returns
        it frozen, or None when it cannot be, and is then not kept."""
        frozen = freeze(document)
        if self.writable and frozen is not None:
            self._new.append((name, digest, self._seal(name, digest, frozen), frozen))
        return frozen

    def flush(self, listed: set[str]) -> None:
        """Write what this scan parsed, and drop the rows of files that are no
        longer in the store (`listed` is every name the scan saw).

        A peer that scanned an older version may write its row over a newer
        one; the digest then misses, and the next scan puts it right."""
        gone = [(name,) for name in self._rows or () if name not in listed]
        if not self.writable or not (self._new or gone):
            return
        try:
            if not self._claim_directory():
                return
        except (OSError, ValueError):
            return

        def write(db):
            # No rollback journal and no fsync: a write cut short costs a
            # parse, and `_seal` and `_discard` are how it is noticed. A
            # journal left behind would be a second file for a slot copy to
            # trip over, and one a read-only reader could not clear.
            db.execute("pragma journal_mode = memory")
            db.execute("pragma synchronous = off")
            db.execute("create table if not exists entries (name text primary key, "
                       "digest text, seal text, document text) without rowid")
            db.executemany("insert or replace into entries values (?, ?, ?, ?)",
                           self._new)
            db.executemany("delete from entries where name = ?", gone)
            db.commit()
        self._run("rwc", write)

    def _claim_directory(self) -> bool:
        """Make the directory and have it ignore itself, before a database is
        in it for git to see. False when it is somebody else's: entries kept at
        `dom/entries` put this at `dom/.cache`, a name other tools use too, and
        a `*` written there would hide their files."""
        self.dir.mkdir(exist_ok=True)
        ignore = self.dir / ".gitignore"
        said = ignore.read_text() if ignore.exists() else ""
        if said == "*\n":
            return True
        # Empty or absent is a crash between the two writes only if nothing
        # but a cache of ours is here.
        if said or any(p != ignore and not p.match("entries-*.sqlite3")
                       for p in self.dir.iterdir()):
            return False
        ignore.write_text("*\n")
        return True

    def _load(self) -> dict[str, tuple]:
        try:
            if not self.path.exists():
                return {}
        except OSError:                     # a directory it may not look into
            self.writable = False
            return {}
        return self._run("ro", lambda db: {
            name: (digest, seal, document) for name, digest, seal, document
            in db.execute("select name, digest, seal, document from entries")}) or {}

    def _seal(self, name, digest, document) -> str:
        """Binds a row to its file, its bytes and its parser. SQLite does not
        checksum pages, and a document damaged on disk must not become an entry
        a verb then edits and saves over the real one."""
        return hashlib.sha256(
            f"{self._parser}\n{name}\n{digest}\n{document}".encode(
                errors="surrogateescape")).hexdigest()

    def _run(self, mode: str, work):
        """`work(connection)`, or None for any failure at all."""
        try:
            import sqlite3
        except ImportError:                 # a Python built without it
            self.writable = False
            return None
        db = None
        try:
            db = sqlite3.connect(f"{self.path.absolute().as_uri()}?mode={mode}",
                                 uri=True, timeout=BUSY_SECONDS)
            # Damaged text must fail its seal, not the whole read.
            db.text_factory = lambda raw: raw.decode("utf-8", "replace")
            return work(db)
        except sqlite3.Error as exc:
            # SQLITE_ERROR is a table that is missing or not ours, and a short
            # read is a page the file ends inside: writes cut short, which would
            # otherwise never be repaired. Any other I/O error is the disk's.
            code = getattr(exc, "sqlite_errorcode", None) or 0
            damaged = code == sqlite3.SQLITE_IOERR_SHORT_READ or code & 0xff in (
                sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_ERROR)
        except (OSError, ValueError):       # ValueError: a name SQLite cannot store
            damaged = False
        finally:
            if db is not None:
                db.close()
        if damaged and self.writable:
            self._discard()
        else:
            # Whatever refused this will refuse the write too: do not wait for
            # it twice.
            self.writable = False
        return None

    def _discard(self) -> None:
        """Remove a file that is not a database any more, so the next write
        starts a new one."""
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            self.writable = False
