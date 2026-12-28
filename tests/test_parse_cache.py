"""The on-disk parse cache answers one question -- have these exact bytes been
parsed before -- and a wrong or broken answer must never reach a record.

Each `_fresh_process()` forgets what this process read, as the next `ar` verb
starts out.
"""
import datetime as dt
import hashlib
import itertools
import json
import multiprocessing
import os
import pathlib
import sqlite3
import subprocess
import threading
from types import SimpleNamespace

import pytest
import yaml

from autoresearch import cli, entries, merge, parsecache
from autoresearch.entries import Store
from autoresearch.errors import SchemaError
from conftest import make_entry


@pytest.fixture
def parses(monkeypatch):
    """Every strict YAML parse, as the text that was parsed."""
    seen = []
    real = yaml.load

    def counting(text, Loader):
        if Loader is merge._StrictLoader:
            seen.append(text)
        return real(text, Loader=Loader)

    monkeypatch.setattr(yaml, "load", counting)
    return seen


@pytest.fixture
def filled(sandbox, store, parses):
    """Three entries, read once by an earlier process."""
    for name in ("Q1", "Q2", "Q3"):
        make_entry(store, name, hypothesis=f"{name} holds", tags=["a"])
    _fresh_process()
    store.all()
    _fresh_process()
    del parses[:]
    return store


def _fresh_process():
    entries._ENTRY_CACHE.clear()


def _db(store) -> pathlib.Path:
    return store.dir.parent / ".cache" / f"entries-{merge.PARSE_FORMAT}.sqlite3"


def _sql(store, statement, *args):
    db = sqlite3.connect(_db(store))
    try:
        rows = db.execute(statement, args).fetchall()
        db.commit()
        return rows
    finally:
        db.close()


def _names(store) -> list[str]:
    return [n for n, in _sql(store, "select name from entries order by name")]


def _poison(store, name="Q1.yaml", **changes):
    """A row the cache itself would accept, saying what the file does not."""
    digest = hashlib.sha256((store.dir / name).read_bytes()).hexdigest()
    document = yaml.safe_load((store.dir / name).read_text())
    cache = parsecache.ParseCache(_db(store).parent, writable=True)
    cache.put(name, digest, {**document, **changes})
    cache.flush({p.name for p in store.dir.glob("*.yaml")})


def _titles(store) -> dict:
    return {e.id: e.title for e in store.all()}


def _ar(sandbox, *args) -> int:
    return cli.main(["--domain", str(sandbox.paths.root), "--session", "s", *args])


# -- a hit ---------------------------------------------------------------------

def test_a_second_process_parses_nothing(filled, parses):
    warm = [e.to_dict() for e in filled.all()]
    assert parses == []
    assert warm == [filled.load(name).to_dict() for name in ("Q1", "Q2", "Q3")]


def test_a_second_verb_parses_nothing(filled, sandbox, parses, capsys):
    assert _ar(sandbox, "entry", "list") == 0
    assert "Q3" in capsys.readouterr().out
    assert parses == []


def test_every_caller_gets_its_own_objects(filled):
    for _ in range(2):                     # from disk, then from memory
        first, second = filled.all()[0], filled.all()[0]
        first.tags.append("mine")
        first.history.clear()
        assert second.tags == ["a"] and filled.all()[0].tags == ["a"]


def test_a_hit_is_still_held_to_the_fields_this_core_knows(filled, parses):
    """The document is cached, not the entry: a record from a newer core is
    refused on every read, not only on the one that parsed it."""
    path = filled.path("Q2")
    path.write_text(path.read_text() + "from_the_future: 1\n")
    said = []
    for _ in range(2):
        _fresh_process()
        _, problems = filled.read_all()
        said.append(problems)
    assert len(parses) == 1
    assert said[0] == said[1] and "unknown field(s) ['from_the_future']" in said[0][0]


def test_a_save_after_a_hit_is_guarded(filled, parses):
    """H71/H16: an entry built from the cache is registered with the signature
    of the bytes on disk, so a peer's write in between still refuses it."""
    mine = filled.all()[0]
    assert parses == []
    path = filled.path("Q1")
    theirs = path.read_text().replace("Q1 holds", "Q1 fails")
    path.write_text(theirs)
    mine.title = "mine"
    with pytest.raises(SchemaError, match="changed on disk"):
        filled.save(mine)
    assert path.read_text() == theirs


def test_a_time_the_file_does_not_state_is_the_same_on_every_scan(store, monkeypatch):
    """`created` and `updated` default to now. One process must not see a
    different now on each scan, whether the document came from the file, from
    the cache on disk or from memory."""
    start, ticks = dt.datetime(2026, 1, 1, tzinfo=dt.UTC), itertools.count()
    # Under `_now`, which the dataclass bound when it was made.
    monkeypatch.setattr(entries, "dt", SimpleNamespace(UTC=dt.UTC, datetime=SimpleNamespace(
        now=lambda tz: start + dt.timedelta(seconds=next(ticks)))))
    store.dir.mkdir(parents=True, exist_ok=True)
    store.path("Q1").write_text("id: Q1\ntrack: research\ntitle: t\n")
    for _ in range(2):                     # parsed, then read from disk
        _fresh_process()
        first, second, third = (store.all()[0] for _ in range(3))
        assert (first.created, first.updated) == (second.created, second.updated) \
            == (third.created, third.updated)
    assert next(ticks) > 0                 # the clock really was asked


# -- a miss --------------------------------------------------------------------

def test_an_edit_of_the_same_size_and_mtime_is_parsed(filled, parses):
    path = filled.path("Q1")
    before = path.stat()
    path.write_text(path.read_text().replace("Q1 title", "Q1 other"))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_size == before.st_size
    assert _titles(filled)["Q1"] == "Q1 other"
    assert len(parses) == 1


def test_another_parser_or_encoding_is_a_miss(filled, parses, monkeypatch):
    monkeypatch.setattr(yaml, "__version__", "0.0")
    filled.all()
    assert len(parses) == 3


def test_the_row_of_a_removed_entry_is_dropped(filled):
    filled.path("Q2").unlink()
    filled.all()
    assert _names(filled) == ["Q1.yaml", "Q3.yaml"]


def test_a_file_that_does_not_parse_is_never_cached(filled, parses):
    filled.path("Q4").write_text("id: Q4\nid: Q4\n")
    for n in (1, 2):
        _fresh_process()
        _, problems = filled.read_all()
        assert "duplicate key 'id'" in problems[0] and len(parses) == n
    assert "Q4.yaml" not in _names(filled)


@pytest.mark.parametrize("document", [
    {"at": dt.date(2026, 1, 1)}, {1: "a"}, {True: "a"}, {None: "a"},
    {"a": float("nan")}, {"a": float("inf")}, {"a": b"x"}, {"a": {"b"}},
    {"a": [("k", 1)]}, {"a": "\ud83d\ude00"}])
def test_a_document_json_would_change_is_not_frozen(document):
    assert parsecache.freeze(document) is None


@pytest.mark.parametrize("document", [
    None, {}, {"a": 1, "b": 1.0, "c": True, "d": -0.0, "e": 10**30, "f": 0.1},
    {"z": [1, [None, "\u2014 \U0001f600"]], "a": {"1": "x"}}])
def test_a_frozen_document_reads_back_exactly(document):
    assert repr(json.loads(parsecache.freeze(document))) == repr(document)


def test_a_typed_value_survives_the_second_read(filled, parses):
    """An unquoted date is a date to YAML and a string to JSON."""
    path = filled.path("Q1")
    path.write_text(path.read_text().replace("title: Q1 title", "title: 2026-01-01"))
    for _ in range(2):
        _fresh_process()
        assert _titles(filled)["Q1"] == dt.date(2026, 1, 1)
    assert len(parses) == 2
    kept = dict(_sql(filled, "select name, document from entries"))
    assert "2026-01-01" not in kept["Q1.yaml"]


# -- what must not trust it, or write it ---------------------------------------

def test_validate_neither_reads_nor_writes_it(filled, sandbox, capsys):
    _ar(sandbox, "render")
    capsys.readouterr()
    status = _ar(sandbox, "validate")
    clean = capsys.readouterr().out
    _poison(filled, title="", status="no-such-status")
    before = _db(filled).read_bytes()
    _fresh_process()
    # The poison is live: a verb that trusts the cache reads it, and leaves it
    # in this process's memory for validate to be tempted by.
    assert _titles(filled)["Q1"] == ""
    assert _ar(sandbox, "validate") == status
    assert capsys.readouterr().out == clean
    assert _db(filled).read_bytes() == before


def test_validate_does_not_create_it(sandbox, store, capsys):
    make_entry(store, "Q1")
    _ar(sandbox, "validate")
    assert not _db(store).parent.exists()


def test_git_and_the_scans_built_on_it_do_not_see_it(filled, sandbox):
    from autoresearch import validate
    root = sandbox.paths.root

    def git(*args):
        return subprocess.run(["git", *args], cwd=root, capture_output=True,
                              text=True, check=True).stdout

    git("init", "-q")
    git("config", "user.email", "t@example.invalid")
    git("config", "user.name", "t")
    # The cache is there before the first `add`, and the domain's own
    # .gitignore says nothing about it.
    assert ".cache" not in [line.strip("/").rsplit("/", 1)[-1] for line in
                            (root / ".gitignore").read_text().splitlines()
                            if not line.startswith("#")]
    git("add", "-A")
    git("commit", "-qm", "base")
    assert _db(filled).exists()
    assert ".cache" not in git("ls-files")
    make_entry(filled, "Q4")
    filled.all()
    assert git("status", "--porcelain", "--untracked-files=all").split() \
        == ["??", "state/entries/Q4.yaml"]
    assert ".cache" not in validate.git_warnings(sandbox)[0]


def test_an_emptied_ignore_file_is_written_again(filled):
    ignore = _db(filled).parent / ".gitignore"
    assert ignore.read_text() == "*\n"
    ignore.write_text("")                  # a crash between create and write
    make_entry(filled, "Q4")
    _fresh_process()
    filled.all()
    assert ignore.read_text() == "*\n"


@pytest.mark.parametrize("theirs", [{".gitignore": "tmp/\n"}, {"notes.txt": "mine"}])
def test_a_cache_directory_that_is_somebody_elses_is_left_alone(
        tmp_path, parses, theirs):
    """Entries at `dom/entries` put the cache at `dom/.cache`, which another
    tool may already own. A `*` written there would hide its files from git."""
    directory = tmp_path / "dom" / ".cache"
    directory.mkdir(parents=True)
    for name, text in theirs.items():
        (directory / name).write_text(text)
    store = Store(tmp_path / "dom" / "entries")
    make_entry(store, "Q1")
    for n in (1, 2):
        _fresh_process()
        assert _titles(store) == {"Q1": "Q1 title"} and len(parses) == n
    assert {p.name: p.read_text() for p in directory.iterdir()} == theirs


def test_a_read_only_store_uses_it_and_changes_nothing(filled, parses):
    path = filled.path("Q1")
    path.write_text(path.read_text().replace("Q1 title", "Q1 new title"))
    filled.path("Q2").unlink()

    def tree():
        return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in [filled.dir.parent, *filled.dir.parent.rglob("*")]}

    before = tree()
    reader = Store(filled.dir, cache="ro")
    assert _titles(reader) == {"Q1": "Q1 new title", "Q3": "Q3 title"}
    assert len(parses) == 1
    assert tree() == before


# -- a file that is broken, busy or out of reach -------------------------------

@pytest.mark.parametrize("damage", [
    lambda raw: b"not a database at all" * 100,
    lambda raw: raw[:len(raw) // 2],
    lambda raw: raw[:200] + b"\xff" * 3000 + raw[3200:],
    lambda raw: b"",
], ids=["garbage", "truncated", "overwritten", "empty"])
def test_a_corrupt_file_is_replaced(filled, parses, damage):
    path = _db(filled)
    path.write_bytes(damage(path.read_bytes()))
    assert _titles(filled) == {"Q1": "Q1 title", "Q2": "Q2 title", "Q3": "Q3 title"}
    _fresh_process()
    filled.all()                           # a write may be what finds the damage
    _fresh_process()
    del parses[:]
    assert len(filled.all()) == 3 and parses == []


def test_a_file_cut_short_anywhere_is_replaced(sandbox, store, parses):
    """A file that ends inside a page is an I/O error to SQLite, not a corrupt
    database: it was taken for a failing disk, and parsed around for good."""
    for n in range(1, 13):
        make_entry(store, f"Q{n}", hypothesis="word " * 300)
    _fresh_process()
    expected = _titles(store)
    path = _db(store)
    good = path.read_bytes()
    stuck = []
    for cut in range(1, len(good), 311):
        path.write_bytes(good[:-cut])
        for _ in range(3):                 # find it, replace it, use it
            _fresh_process()
            del parses[:]
            assert _titles(store) == expected
        if parses:
            stuck.append(cut)
    assert stuck == []


def test_a_failing_disk_is_not_a_damaged_file(filled, monkeypatch):
    """Only a short read says the file is wrong; any other I/O error must not
    cost a good cache."""
    def failing(*a, **kw):
        exc = sqlite3.OperationalError("disk I/O error")
        exc.sqlite_errorcode = sqlite3.SQLITE_IOERR_READ
        raise exc

    before = _db(filled).read_bytes()
    monkeypatch.setattr(sqlite3, "connect", failing)
    assert len(filled.all()) == 3
    assert _db(filled).read_bytes() == before


def test_a_database_of_another_shape_is_replaced(filled, parses):
    _sql(filled, "drop table entries")
    _sql(filled, "create table entries (other text)")
    for _ in range(3):
        _fresh_process()
        del parses[:]
        assert len(filled.all()) == 3
    assert parses == []


def test_a_row_damaged_on_disk_is_parsed_not_believed(filled, parses):
    """SQLite checksums nothing. The entry a verb edits and saves back must
    not be one a bad page made up."""
    _sql(filled, "update entries set document = replace(document, 'Q1 title', 'Q1 tilte')")
    assert _titles(filled)["Q1"] == "Q1 title"
    assert len(parses) == 1


def test_a_row_under_another_files_name_is_not_believed(filled):
    _sql(filled, "delete from entries where name = 'Q2.yaml'")
    _sql(filled, "update entries set name = 'Q2.yaml' where name = 'Q1.yaml'")
    assert _titles(filled) == {"Q1": "Q1 title", "Q2": "Q2 title", "Q3": "Q3 title"}


def test_a_locked_database_is_asked_once_then_left_alone(filled, parses, monkeypatch):
    holder = sqlite3.connect(_db(filled), isolation_level=None)
    holder.execute("begin exclusive")
    opened = []
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect",
                        lambda *a, **kw: opened.append(kw) or real(*a, **kw))
    try:
        assert len(filled.all()) == 3
    finally:
        holder.close()
    assert len(parses) == 3
    assert [kw["timeout"] for kw in opened] == [parsecache.BUSY_SECONDS]
    assert parsecache.BUSY_SECONDS < 1
    _fresh_process()
    del parses[:]
    assert len(filled.all()) == 3 and parses == []        # nothing was discarded


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes anywhere")
@pytest.mark.parametrize("mode", [0o555, 0o000])
def test_an_unusable_directory_is_no_cache(filled, parses, mode):
    directory = _db(filled).parent
    make_entry(filled, "Q4")
    _fresh_process()
    directory.chmod(mode)
    try:
        assert sorted(_titles(filled)) == ["Q1", "Q2", "Q3", "Q4"]
    finally:
        directory.chmod(0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes anywhere")
def test_an_unwritable_state_directory_is_no_cache(sandbox, store, capfd):
    make_entry(store, "Q1")
    _fresh_process()
    store.dir.parent.chmod(0o555)
    try:
        assert _titles(store) == {"Q1": "Q1 title"}
    finally:
        store.dir.parent.chmod(0o755)
    assert not _db(store).parent.exists()
    assert capfd.readouterr() == ("", "")


def test_a_failed_write_is_silent_and_loses_nothing(filled, monkeypatch):
    """A full disk: the read works, the write does not."""
    real = sqlite3.connect

    def full(database, **kw):
        if "mode=rwc" in str(database):
            raise sqlite3.OperationalError("database or disk is full")
        return real(database, **kw)

    monkeypatch.setattr(sqlite3, "connect", full)
    make_entry(filled, "Q4")
    _fresh_process()
    assert len(filled.all()) == 4
    assert _names(filled) == ["Q1.yaml", "Q2.yaml", "Q3.yaml"]


# -- many at once --------------------------------------------------------------

def _reader(directory, rounds, out):
    bad = 0
    for _ in range(rounds):
        entries._ENTRY_CACHE.clear()
        for entry in Store(directory).all():
            # The writer keeps title and hypothesis equal, in one replace.
            bad += entry.title != entry.hypothesis
    out.put(bad)


def _writer(directory, rounds, out):
    for n in range(rounds):
        store = Store(directory)
        entry = store.load("Q1")
        entry.title = entry.hypothesis = f"version {n}"
        store.save(entry)
    out.put(0)


def test_processes_reading_and_writing_together_never_see_a_wrong_entry(sandbox, store):
    for n in range(1, 21):
        make_entry(store, f"Q{n}", title=f"t{n}", hypothesis=f"t{n}")
    ctx = multiprocessing.get_context("spawn")
    out = ctx.Queue()
    workers = [ctx.Process(target=_reader, args=(store.dir, 15, out)) for _ in range(3)]
    workers.append(ctx.Process(target=_writer, args=(store.dir, 40, out)))
    for w in workers:
        w.start()
    assert [out.get(timeout=120) for _ in workers] == [0, 0, 0, 0]
    for w in workers:
        w.join()
    _fresh_process()
    found = {e.id: e.to_dict() for e in store.all()}
    assert found["Q1"]["title"] == "version 39"
    assert found == {e.id: e.to_dict() for e in Store(store.dir, cache=None).all()}


def test_threads_share_one_file(filled):
    failures = []

    def read():
        for _ in range(10):
            _fresh_process()
            if len(filled.all()) != 3:
                failures.append("short read")

    threads = [threading.Thread(target=read) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert failures == []
