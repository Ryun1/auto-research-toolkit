"""`ar relocate` -- pointer-preserving evidence relocation (QSB H32).

`ar validate` warns on every oversized inbox file, but a bare `mv` dangles the
recorded pointers (closed entries' `result.memo`, open entries' `sources`),
and a dangling memo is the H74/H117 failure class the close gate refuses. The
command moves the file AND rewrites every recorded pointer, atomically per
record, then re-renders the views so validate follows clean.
"""
import json

import pytest

from autoresearch import cli
from conftest import close, make_entry


def _ar(sandbox, *args):
    return cli.main(["--domain", str(sandbox.paths.root), "--session", "s",
                     *args])


@pytest.fixture
def corpus(sandbox, store):
    """One oversized inbox file, cited by an open entry's sources and a closed
    entry's result memo."""
    (sandbox.paths.memos / "q24-swarm.json").write_text(
        json.dumps({"hits": 1, "blob": "x" * 128 * 1024}))
    make_entry(store, "Q1", sources=["inbox/q24-swarm.json"])
    q2 = close(sandbox, store, make_entry(store, "Q2"))
    # conftest.close writes its own default memo; the corpus under test cites
    # the oversized file from the closed entry's result memo.
    q2.result.memo = "inbox/q24-swarm.json"
    store.save(q2)
    return sandbox


def test_relocation_moves_the_file_and_rewrites_every_pointer(corpus, store,
                                                              capsys):
    assert _ar(corpus, "relocate", "inbox/q24-swarm.json",
               "--why", "oversized terminal evidence") == 0

    assert not (corpus.paths.memos / "q24-swarm.json").exists()
    moved = corpus.paths.root / "data/artifacts/inbox/q24-swarm.json"
    assert moved.exists()
    assert json.loads(moved.read_text())["hits"] == 1

    open_entry = store.load("Q1")
    assert open_entry.sources == ["data/artifacts/inbox/q24-swarm.json"]
    closed_entry = store.load("Q2")
    assert closed_entry.result.memo == "data/artifacts/inbox/q24-swarm.json"
    event = closed_entry.history[-1]
    assert event.kind == "relocate"
    assert "result.memo" in event.detail
    assert "oversized" in event.detail

    out = capsys.readouterr().out
    assert "rewrote 2 pointer(s)" in out


def test_relocated_pointers_validate_clean_with_no_inbox_warning(corpus):
    """The H32 bar: validate runs with zero inbox-size warnings AND every
    recorded memo pointer still resolves."""
    from autoresearch.validate import inbox_warnings

    assert len(inbox_warnings(corpus)) == 1
    assert _ar(corpus, "relocate", "inbox/q24-swarm.json",
               "--why", "oversized") == 0
    assert inbox_warnings(corpus) == []
    assert _ar(corpus, "validate") == 0


def test_relocation_refuses_a_missing_reason_or_missing_file(corpus, capsys):
    # argparse owns the required flag: a missing --why never reaches the
    # command, and the in-function reason guard is belt-and-braces.
    with pytest.raises(SystemExit):
        _ar(corpus, "relocate", "inbox/q24-swarm.json")
    assert _ar(corpus, "relocate", "inbox/nope.json", "--why", "why") == 2
    assert "no such file" in capsys.readouterr().err
    assert (corpus.paths.memos / "q24-swarm.json").exists()


def test_relocation_refuses_paths_outside_the_inbox(corpus, capsys):
    artifacts = corpus.paths.root / "data/artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "kept.json").write_text("{}")
    assert _ar(corpus, "relocate", "data/artifacts/kept.json",
               "--why", "why") == 2
    assert "not under the inbox" in capsys.readouterr().err


def test_relocation_refuses_a_destination_still_in_the_inbox(corpus, capsys):
    assert _ar(corpus, "relocate", "inbox/q24-swarm.json",
               "--to", "inbox/renamed.json", "--why", "why") == 2
    assert "still inside the inbox" in capsys.readouterr().err
    assert (corpus.paths.memos / "q24-swarm.json").exists()


def test_relocation_refuses_an_existing_destination(corpus, capsys):
    (corpus.paths.root / "data/artifacts/inbox").mkdir(parents=True)
    (corpus.paths.root / "data/artifacts/inbox/q24-swarm.json").write_text("{}")
    assert _ar(corpus, "relocate", "inbox/q24-swarm.json",
               "--why", "why") == 2
    assert "destination exists" in capsys.readouterr().err
    assert (corpus.paths.memos / "q24-swarm.json").exists()


def test_relocation_refuses_a_destination_outside_the_root(corpus, capsys):
    assert _ar(corpus, "relocate", "inbox/q24-swarm.json",
               "--to", "../outside.json", "--why", "why") == 2
    assert "escapes the domain root" in capsys.readouterr().err
    assert (corpus.paths.memos / "q24-swarm.json").exists()


# -- where evidence may be moved to, and how its name is spelled ---------------

def _refused(corpus, store, capsys, *args):
    """What the verb said, having moved nothing and rewritten nothing."""
    before = {p: p.read_bytes() for p in store.dir.iterdir() if p.is_file()}
    capsys.readouterr()
    assert _ar(corpus, "relocate", *args, "--why", "why") == 2
    assert (corpus.paths.memos / "q24-swarm.json").exists()
    assert {p: p.read_bytes() for p in store.dir.iterdir() if p.is_file()} == before
    return capsys.readouterr().err


@pytest.fixture
def wide(corpus):
    """The corpus with a findings lane over everything."""
    toml = corpus.paths.root / "domain.toml"
    text = toml.read_text()
    toml.write_text(text.replace(corpus.lanes.findings_pattern, ".*"))
    assert toml.read_text() != text
    return corpus


@pytest.mark.parametrize("dest", [
    "state/entries/Q9.yaml", "state/ENTRIES/Q9.yaml", "state/claims/x",
    "state/promotions/row.json", "state/attempts/x/record.json",
    "state/usage.jsonl", "state/challenge/snapshot.json", "data/runs/x.jsonl",
    ".git/hooks/pre-commit", ".ar/target.json", ".ar/sessions/raven.json",
    "DOMAIN.toml/x", "GOAL.yaml/x", "bin/measure/x", "bin/probe-target/x"])
def test_relocation_never_lands_on_what_the_coordinator_owns(
        wide, store, capsys, dest):
    """`--to state/entries/Q9.yaml` moved the memo into the entry store, where
    the next read crashed on it."""
    said = _refused(wide, store, capsys, "inbox/q24-swarm.json", "--to", dest)
    assert "overlaps coordinator state" in said


@pytest.mark.parametrize("dest", ["docs/log/Harness Debt.md", "docs/log/HARNESS debt.md"])
def test_relocation_never_lands_on_a_generated_view(corpus, store, capsys, dest):
    """The re-render that ends the verb wrote the view over the evidence it had
    just moved there: 128 KiB gone, exit 0, inside the stock lane."""
    said = _refused(corpus, store, capsys, "inbox/q24-swarm.json", "--to", dest)
    assert "overlaps coordinator state" in said


def test_relocation_asks_the_shared_set(corpus, store, capsys, monkeypatch):
    from autoresearch import owned
    monkeypatch.setattr(owned, "paths", lambda config: (
        config.paths.root / "data/artifacts/marker",))
    assert "overlaps coordinator state" in _refused(
        corpus, store, capsys, "inbox/q24-swarm.json",
        "--to", "data/artifacts/marker/x")


def test_relocation_refuses_a_destination_outside_the_findings_lane(
        corpus, store, capsys):
    said = _refused(corpus, store, capsys, "inbox/q24-swarm.json",
                    "--to", "guides/q24.json")
    assert "guides/q24.json is outside the findings lane" in said
    assert corpus.lanes.findings_pattern in said


def test_the_default_destination_is_held_to_the_lane_too(corpus, store, capsys):
    toml = corpus.paths.root / "domain.toml"
    toml.write_text(toml.read_text().replace("data/artifacts|", ""))
    said = _refused(corpus, store, capsys, "inbox/q24-swarm.json")
    assert "data/artifacts/inbox/q24-swarm.json is outside the findings lane" in said


@pytest.mark.parametrize("dest", ["INBOX/sub/x.json", "Inbox/x.json"])
def test_the_inbox_is_the_inbox_under_every_spelling(wide, store, capsys, dest):
    assert "still inside the inbox" in _refused(
        wide, store, capsys, "inbox/q24-swarm.json", "--to", dest)


def test_a_destination_below_a_file_is_refused_before_the_move(
        corpus, store, capsys):
    (corpus.paths.root / "docs/note.md").write_text("a file")
    assert "docs/note.md is a file" in _refused(
        corpus, store, capsys, "inbox/q24-swarm.json", "--to", "docs/note.md/x.json")


def test_a_source_outside_the_root_is_refused_by_name(corpus, store, capsys):
    (corpus.paths.root.parent / "elsewhere.json").write_text("{}")
    assert "../elsewhere.json is not under the inbox" in _refused(
        corpus, store, capsys, "../elsewhere.json")


@pytest.fixture
def folding(corpus):
    """The corpus on a disk that ignores case; skips on one that does not."""
    if not (corpus.paths.root / "INBOX").exists():
        pytest.skip("this disk tells INBOX from inbox")
    return corpus


@pytest.mark.parametrize("source", ["inbox/Q24-swarm.json", "INBOX/q24-swarm.json"])
def test_a_source_spelled_another_way_still_carries_its_pointers(
        folding, store, source):
    """`Path.resolve` keeps the caller's case, so the file moved while every
    pointer to it was left behind."""
    assert _ar(folding, "relocate", source, "--why", "oversized") == 0
    moved = "data/artifacts/inbox/q24-swarm.json"
    assert store.load("Q1").sources == [moved]
    assert store.load("Q2").result.memo == moved
    assert [p.name for p in (folding.paths.root / "data/artifacts/inbox").iterdir()] \
        == ["q24-swarm.json"]


def test_a_pointer_spelled_another_way_is_rewritten_with_the_rest(folding, store):
    entry = store.load("Q1")
    entry.sources = ["Inbox/Q24-swarm.json", "./inbox/q24-swarm.json"]
    store.save(entry)
    assert _ar(folding, "relocate", "inbox/q24-swarm.json", "--why", "why") == 0
    assert store.load("Q1").sources == ["data/artifacts/inbox/q24-swarm.json"] * 2


def test_a_destination_is_recorded_as_its_directories_are_named(folding, store):
    """A pointer to `docs/LOG/` opens here and dangles in a Linux checkout."""
    assert _ar(folding, "relocate", "inbox/q24-swarm.json",
               "--to", "docs/LOG/q24.json", "--why", "why") == 0
    assert store.load("Q1").sources == ["docs/log/q24.json"]


def test_a_folding_disk_is_asked_what_it_calls_a_file(tmp_path, monkeypatch):
    """The same on a disk that tells the names apart: a hard link stands in for
    the second spelling, and the listing leaves it out as a Mac's would."""
    from autoresearch import relocate
    (tmp_path / "inbox").mkdir()
    (tmp_path / "inbox/x.md").write_text("m")
    other = tmp_path / "inbox/X.md"
    if not other.exists():
        other.hardlink_to(tmp_path / "inbox/x.md")
        monkeypatch.setattr(relocate.os, "listdir", {
            tmp_path: ["inbox"], tmp_path / "inbox": ["x.md"]}.__getitem__)
    assert relocate._on_disk(tmp_path, other) == tmp_path / "inbox/x.md"


def test_two_files_that_differ_by_case_are_not_confused(corpus, store):
    """On Linux `inbox/Q24-swarm.json` is another file, and its pointers stay."""
    other = corpus.paths.memos / "Q24-swarm.json"
    if other.exists():
        pytest.skip("this disk holds one file under both names")
    other.write_text("{}")
    entry = store.load("Q1")
    entry.sources = ["inbox/Q24-swarm.json"]
    store.save(entry)
    assert _ar(corpus, "relocate", "inbox/q24-swarm.json", "--why", "why") == 0
    assert store.load("Q1").sources == ["inbox/Q24-swarm.json"]


def test_a_pointer_into_another_domain_is_not_taken_for_this_ones(corpus, store):
    """A member cites its umbrella's `../../inbox/<name>`; the leading dots were
    stripped, so relocating the member's own file rewrote that pointer too."""
    entry = store.load("Q1")
    entry.sources = ["../../inbox/q24-swarm.json"]
    store.save(entry)
    assert _ar(corpus, "relocate", "inbox/q24-swarm.json", "--why", "why") == 0
    assert store.load("Q1").sources == ["../../inbox/q24-swarm.json"]


def test_a_generated_view_is_not_evidence(corpus, store, capsys):
    """`ar validate` warns about a large `inbox/INDEX.md` as about any file."""
    assert _ar(corpus, "render") == 0
    index = corpus.paths.memos / "INDEX.md"
    before = index.read_bytes()
    assert "is a generated view" in _refused(corpus, store, capsys, "inbox/INDEX.md")
    assert index.read_bytes() == before


# -- a run that dies is finished by running it again ---------------------------

MOVED = "data/artifacts/inbox/q24-swarm.json"
RUN = ("relocate", "inbox/q24-swarm.json", "--why", "oversized")


class Crash(BaseException):
    """The process is gone: nothing between here and the test may handle it."""


def _steps(monkeypatch, crash_at=None, torn=False):
    """Count each act that changes the disk; die right before the `crash_at`-th.
    `torn` dies halfway through writing it instead, where that is possible."""
    import os
    import pathlib
    import shutil

    from autoresearch import render
    done = []

    def watch(owner, name, half=None):
        real = getattr(owner, name)

        def act(*args, **kwargs):
            done.append(name)
            if len(done) == crash_at:
                if torn and half is not None:
                    half(*args)
                raise Crash(name)
            if crash_at is not None and len(done) > crash_at:
                raise Crash(name)               # a dead process cleans up nothing
            return real(*args, **kwargs)
        monkeypatch.setattr(owner, name, act)

    watch(shutil, "copy2", lambda src, dst: pathlib.Path(dst).write_bytes(
        pathlib.Path(src).read_bytes()[:100]))
    for name in ("fsync", "link", "replace"):
        watch(os, name)
    for name in ("mkdir", "write_text", "unlink"):
        watch(pathlib.Path, name)
    watch(render, "write_views")
    return done


def _state(config, store):
    return ({e.id: (e.sources, e.result and e.result.memo) for e in store.all()},
            {p.relative_to(config.paths.root).as_posix(): p.read_bytes()
             for folder in ("inbox", "docs", "data")
             for p in (config.paths.root / folder).rglob("*")
             if p.is_file() and not p.name.endswith(".tmp")})


def _count_steps(corpus):
    with pytest.MonkeyPatch.context() as patch:
        done = _steps(patch)
        assert _ar(corpus, *RUN) == 0
    return done


@pytest.mark.parametrize("torn", [False, True])
def test_a_rerun_finishes_a_run_that_died_at_any_step(corpus, store, tmp_path, torn):
    """The file was moved first, so a run that died between two entries left the
    rest citing nothing, and the rerun said "no such file"."""
    import shutil

    from autoresearch.config import DomainConfig
    from autoresearch.entries import Store
    root, blob = corpus.paths.root, (corpus.paths.memos / "q24-swarm.json").read_bytes()
    assert _ar(corpus, "render") == 0
    shutil.copytree(root, tmp_path / "fresh")
    names = _count_steps(corpus)
    done = _state(corpus, store)
    assert {"copy2", "link", "replace", "write_views", "unlink"} <= set(names)

    for step in range(1, len(names) + 1):
        again = tmp_path / f"run{step}"
        shutil.copytree(tmp_path / "fresh", again)
        config = DomainConfig.load(again)
        entries = Store(config.paths.entries)
        with pytest.MonkeyPatch.context() as patch:
            _steps(patch, step, torn)
            with pytest.raises(Crash):
                _ar(config, *RUN)
        # Dead: every pointer opens the evidence, whole.
        for entry in entries.all():
            for pointer in [*entry.sources, *([entry.result.memo] if entry.result else [])]:
                assert (again / pointer).read_bytes() == blob, (step, names[step - 1])
        for lock in (again / "state/.locks").glob("*"):
            lock.unlink()                       # each is stealable in two minutes
        assert _ar(config, *RUN) == 0, (step, names[step - 1])
        assert _state(config, entries) == done, (step, names[step - 1])
        assert _ar(config, "validate") == 0


def test_a_peer_holding_an_entry_leaves_every_pointer_open(
        corpus, store, capsys, monkeypatch):
    from autoresearch import claims
    from autoresearch.entries import Store
    real = Store.save

    def save(self, entry, force=False):
        if entry.id == "Q2":
            raise claims.ClaimError("lock Q2.lock held by a peer")
        return real(self, entry, force)

    monkeypatch.setattr(Store, "save", save)
    assert _ar(corpus, *RUN) == 2
    said = capsys.readouterr().err
    assert "held by a peer" in said and "run the same command again" in said
    assert store.load("Q1").sources == [MOVED]
    assert store.load("Q2").result.memo == "inbox/q24-swarm.json"
    assert (corpus.paths.root / MOVED).read_bytes() \
        == (corpus.paths.memos / "q24-swarm.json").read_bytes()
    monkeypatch.undo()
    assert _ar(corpus, *RUN) == 0
    assert store.load("Q2").result.memo == MOVED
    assert not (corpus.paths.memos / "q24-swarm.json").exists()


def test_a_pointer_filed_while_the_verb_runs_is_rewritten(corpus, store, monkeypatch):
    from autoresearch.entries import Store
    real, filed = Store.save, []

    def save(self, entry, force=False):
        path = real(self, entry, force)
        if not filed:
            filed.append(1)
            make_entry(Store(self.dir), "Q3", sources=["inbox/q24-swarm.json"])
        return path

    monkeypatch.setattr(Store, "save", save)
    assert _ar(corpus, *RUN) == 0
    assert store.load("Q3").sources == [MOVED]


def test_a_source_that_changes_meanwhile_is_kept(corpus, store, capsys, monkeypatch):
    from autoresearch import render
    source, real = corpus.paths.memos / "q24-swarm.json", render.write_views

    def write_views(*args, **kwargs):
        source.write_text("a peer wrote this")
        return real(*args, **kwargs)

    monkeypatch.setattr(render, "write_views", write_views)
    assert _ar(corpus, *RUN) == 2
    assert "changed while it was being moved" in capsys.readouterr().err
    assert source.read_text() == "a peer wrote this"
    monkeypatch.undo()
    (corpus.paths.root / MOVED).write_text(source.read_text())
    assert _ar(corpus, *RUN) == 0
    assert (corpus.paths.root / MOVED).read_text() == "a peer wrote this"


@pytest.mark.parametrize("removed", ["inbox/q24-swarm.json", MOVED])
def test_a_file_removed_by_a_peer_meanwhile_is_a_message(
        corpus, store, capsys, monkeypatch, removed):
    import shutil

    from autoresearch import render
    root, real = corpus.paths.root, render.write_views

    def write_views(*args, **kwargs):
        (root / removed).unlink()
        return real(*args, **kwargs)

    monkeypatch.setattr(render, "write_views", write_views)
    assert _ar(corpus, *RUN) == 2
    said = capsys.readouterr().err
    assert f"{removed} was removed by somebody else while" in said
    monkeypatch.undo()
    if removed == MOVED:
        assert f"copy inbox/q24-swarm.json to {MOVED} and run" in said
        shutil.copy(root / "inbox/q24-swarm.json", root / MOVED)
    assert _ar(corpus, *RUN) == 0
    assert store.load("Q2").result.memo == MOVED and (root / MOVED).is_file()
    assert _ar(corpus, "validate") == 0


def test_a_source_a_peer_moved_first_is_a_message(corpus, store, capsys, monkeypatch):
    """Two runs at once: the other one finished between the look and the read."""
    from autoresearch import relocate
    root = corpus.paths.root
    (root / MOVED).parent.mkdir(parents=True)
    (root / MOVED).write_bytes((root / "inbox/q24-swarm.json").read_bytes())
    real = relocate.filecmp.cmp

    def cmp(source, target, shallow):
        source.unlink()
        return real(source, target, shallow=shallow)

    monkeypatch.setattr(relocate.filecmp, "cmp", cmp)
    assert _ar(corpus, *RUN) == 2
    assert "was removed by somebody else" in capsys.readouterr().err


def test_a_pointer_filed_before_the_file_goes_is_rewritten(
        corpus, store, capsys, monkeypatch):
    """The search ran between the last rewrite and the removal, 15 seconds on a
    large record; what was filed meanwhile dangled and the run said "moved"."""
    from autoresearch import render
    from autoresearch.entries import Store
    real, filed = render.write_views, []

    def write_views(*args, **kwargs):
        if not filed:
            filed.append(1)
            make_entry(Store(store.dir), "Q3", sources=["inbox/q24-swarm.json:3"])
        return real(*args, **kwargs)

    monkeypatch.setattr(render, "write_views", write_views)
    assert _ar(corpus, *RUN) == 0
    assert "rewrote 3 pointer(s) across 3" in capsys.readouterr().out
    assert store.load("Q3").sources == [f"{MOVED}:3"]
    assert _ar(corpus, "validate") == 0


@pytest.mark.parametrize("gone", [False, True])
def test_a_new_file_of_the_name_keeps_its_own_pointers(
        corpus, store, capsys, monkeypatch, gone):
    """A peer wrote another file there right after the removal, and cited it."""
    from autoresearch import relocate
    source, act = corpus.paths.memos / "q24-swarm.json", "_check_moved" if gone else "_remove"
    if gone:
        _moved_by_an_older_core(corpus, store)
    real = getattr(relocate, act)

    def then_a_peer(*args):
        real(*args)
        source.write_text("a new file")
        make_entry(store, "Q3", sources=[X])

    monkeypatch.setattr(relocate, act, then_a_peer)
    assert _ar(corpus, *RUN) == 0
    out = capsys.readouterr().out
    left = "Q2, Q3" if gone else "Q3"
    assert f"a new {X} was written meanwhile, so what these cite is left as it is: {left}" in out
    assert store.load("Q3").sources == [X] and source.read_text() == "a new file"


def test_the_search_comes_after_the_move_and_cannot_fail_it(
        corpus, store, capsys, monkeypatch):
    from autoresearch import relocate

    def broken(*args):
        assert not (corpus.paths.memos / "q24-swarm.json").exists()
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(relocate, "_still_citing", broken)
    assert _ar(corpus, *RUN) == 0
    out = capsys.readouterr().out
    assert "moved inbox/q24-swarm.json" in out
    assert "not searched for the old path (PermissionError" in out


def test_a_late_pointer_a_peer_has_locked_has_a_way_out(corpus, store, capsys, monkeypatch):
    import shutil

    from autoresearch import claims, render
    from autoresearch.entries import Store
    save, views = Store.save, render.write_views

    def write_views(*args, **kwargs):
        make_entry(Store(store.dir), "Q3", sources=["inbox/q24-swarm.json"])
        monkeypatch.setattr(Store, "save", locked)
        return views(*args, **kwargs)

    def locked(self, entry, force=False):
        raise claims.ClaimError("lock Q3.lock held by a peer")

    monkeypatch.setattr(render, "write_views", write_views)
    assert _ar(corpus, *RUN) == 2
    assert f"copy {MOVED} back to inbox/q24-swarm.json and run" in capsys.readouterr().err
    monkeypatch.undo()
    assert Store.save is save
    shutil.copy(corpus.paths.root / MOVED, corpus.paths.memos / "q24-swarm.json")
    assert _ar(corpus, *RUN) == 0
    assert store.load("Q3").sources == [MOVED]


def _no_links(monkeypatch, meanwhile=lambda target: None):
    from autoresearch import relocate

    def link(source, target):
        meanwhile(target)
        raise OSError(45, "Operation not supported")
    monkeypatch.setattr(relocate.os, "link", link)


def test_a_disk_without_hard_links_still_moves_the_file(corpus, store, monkeypatch):
    """exFAT refuses `link`; a plain move works there."""
    blob = (corpus.paths.memos / "q24-swarm.json").read_bytes()
    with monkeypatch.context() as patch:
        _no_links(patch)
        assert _ar(corpus, *RUN) == 0
    assert (corpus.paths.root / MOVED).read_bytes() == blob
    assert [p.name for p in (corpus.paths.root / MOVED).parent.iterdir()] == ["q24-swarm.json"]


def test_without_hard_links_a_file_that_appeared_is_not_replaced(
        corpus, store, capsys, monkeypatch):
    with monkeypatch.context() as patch:
        _no_links(patch, lambda target: target.write_text("a peer's"))
        assert "could not copy" in _refused(corpus, store, capsys, *RUN[1:2])
    assert (corpus.paths.root / MOVED).read_text() == "a peer's"


def test_a_copy_left_by_a_dead_run_is_named_and_kept(corpus, capsys):
    left = corpus.paths.root / "data/artifacts/inbox/.relocate.123.tmp"
    left.parent.mkdir(parents=True)
    left.write_text("half")
    assert _ar(corpus, *RUN) == 0
    assert "data/artifacts/inbox/.relocate.123.tmp" in capsys.readouterr().out
    assert left.read_text() == "half"


def test_a_source_that_cannot_be_removed_is_reported(corpus, store, capsys, monkeypatch):
    import pathlib
    source, real = corpus.paths.memos / "q24-swarm.json", pathlib.Path.unlink

    def unlink(self, missing_ok=False):
        if self.name == source.name:
            raise PermissionError(1, "Operation not permitted")
        return real(self, missing_ok=missing_ok)

    monkeypatch.setattr(pathlib.Path, "unlink", unlink)
    assert _ar(corpus, *RUN) == 2
    assert "could not be removed" in capsys.readouterr().err
    monkeypatch.undo()
    assert _ar(corpus, *RUN) == 0
    assert not source.exists() and store.load("Q2").result.memo == MOVED


def test_a_copy_that_fails_changes_nothing(corpus, store, capsys, monkeypatch):
    from autoresearch import relocate

    def full(source, target):
        target.write_text("half")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(relocate.shutil, "copy2", full)
    assert "No space left" in _refused(corpus, store, capsys, *RUN[1:2])
    assert list((corpus.paths.root / "data/artifacts/inbox").iterdir()) == []


def test_a_destination_that_appears_meanwhile_is_never_replaced(
        corpus, store, capsys, monkeypatch):
    from autoresearch import relocate
    real = relocate.shutil.copy2

    def copy2(source, temporary):
        (corpus.paths.root / MOVED).write_text("a peer's")
        return real(source, temporary)

    monkeypatch.setattr(relocate.shutil, "copy2", copy2)
    _refused(corpus, store, capsys, *RUN[1:2])
    assert (corpus.paths.root / MOVED).read_text() == "a peer's"


# -- the source is gone: what proves the destination is the moved file ---------

BEFORE, MOVE, AFTER = (f"2026-0{month}-01T00:00:00+00:00" for month in (2, 3, 4))


def _moved_by_an_older_core(corpus, store, event=True):
    """What a core that moved first leaves when it dies after one entry: Q1 is
    rewritten, Q2 still cites the old path."""
    from autoresearch.entries import Event
    target = corpus.paths.root / MOVED
    target.parent.mkdir(parents=True)
    (corpus.paths.memos / "q24-swarm.json").rename(target)
    for entry in store.all():
        entry.created = BEFORE
        if entry.id == "Q1":
            entry.sources = [MOVED]
            if event:
                entry.history.append(Event(
                    MOVE, "relocate", "s", f"inbox/q24-swarm.json -> {MOVED} (sources): why"))
        store.save(entry)


def test_the_record_of_the_move_finishes_what_an_older_core_left(corpus, store, capsys):
    _moved_by_an_older_core(corpus, store)
    make_entry(store, "Q3", created=BEFORE, sources=["inbox/q24-swarm.json:12"])
    assert _ar(corpus, *RUN) == 0
    assert "already moved" in capsys.readouterr().out
    assert store.load("Q2").result.memo == MOVED
    assert store.load("Q3").sources == [f"{MOVED}:12"]
    assert _ar(corpus, "validate") == 0
    assert _ar(corpus, *RUN) == 0               # and again, with nothing left


def test_a_gone_file_cited_in_another_case_is_named(corpus, store, capsys):
    """No disk can say any more whether `Q24` is the same file."""
    _moved_by_an_older_core(corpus, store)
    make_entry(store, "Q3", created=BEFORE, sources=["inbox/Q24-swarm.json"])
    assert _ar(corpus, *RUN) == 0
    assert "Q3 (sources)" in capsys.readouterr().out


def _refuses_the_gone_source(corpus, store, capsys, *cited_by):
    before = {p: p.read_bytes() for p in store.dir.glob("*.yaml")}
    capsys.readouterr()
    assert _ar(corpus, *RUN) == 2
    said = capsys.readouterr().err
    assert "no such file: inbox/q24-swarm.json" in said
    assert f"Still cited by {', '.join(cited_by)}." in said
    assert "copy it back to inbox/q24-swarm.json" in said
    assert {p: p.read_bytes() for p in store.dir.glob("*.yaml")} == before


def test_a_bare_move_is_not_guessed_at_and_the_remedy_works(corpus, store, capsys):
    """A file at the destination proves nothing: it may be any other."""
    import shutil
    _moved_by_an_older_core(corpus, store, event=False)
    _refuses_the_gone_source(corpus, store, capsys, "Q2")
    shutil.copy(corpus.paths.root / MOVED, corpus.paths.memos / "q24-swarm.json")
    assert _ar(corpus, *RUN) == 0
    assert store.load("Q2").result.memo == MOVED
    assert _ar(corpus, "validate") == 0


@pytest.mark.parametrize("newer", ["filed", "amended", "amended by an older core", "closed"])
def test_a_pointer_newer_than_the_move_is_not_taken_for_the_moved_file(
        corpus, store, capsys, newer):
    """The name was used again after the move, and that later file is lost."""
    from autoresearch.entries import Event
    _moved_by_an_older_core(corpus, store)
    entry = store.load("Q2")
    if newer == "closed":
        entry.result.at = AFTER
    else:
        entry.result.memo = MOVED
        entry.sources = ["inbox/q24-swarm.json"]
        if newer == "filed":
            entry.created = AFTER
        else:
            entry.history.append(Event(
                AFTER, "amend", "s",
                "set sources += ['inbox/q24-swarm.json']" if newer == "amended" else
                "set sources=['inbox/q24-swarm.json'] (was [])"))
    store.save(entry)
    _refuses_the_gone_source(corpus, store, capsys, "Q2")


def test_a_move_to_another_place_proves_nothing_about_this_one(corpus, store, capsys):
    _moved_by_an_older_core(corpus, store)
    entry = store.load("Q1")
    entry.history[-1].detail = entry.history[-1].detail.replace(MOVED, "docs/other.json")
    store.save(entry)
    _refuses_the_gone_source(corpus, store, capsys, "Q2")


def _reused(corpus, store):
    """An older core moved the first file and left Q3's `x:12` behind; the name
    is in use again, and Q4 cites the file of today."""
    _moved_by_an_older_core(corpus, store)
    entry = store.load("Q2")
    entry.result.memo = MOVED
    store.save(entry)
    make_entry(store, "Q3", created=BEFORE, sources=["inbox/q24-swarm.json:12"])
    make_entry(store, "Q4", created=AFTER, sources=["inbox/q24-swarm.json"])
    (corpus.paths.memos / "q24-swarm.json").write_text("another file")


SECOND = ("inbox/q24-swarm.json", "--to", "docs/second.json")


def test_a_later_file_of_the_same_name_keeps_the_old_pointers_out(corpus, store, capsys):
    """Moving today's x must not carry an old pointer to a file it never meant."""
    _reused(corpus, store)
    said = _refused(corpus, store, capsys, *SECOND)
    assert f"was moved to {MOVED} on 2026-03-01, and Q3 may cite it" in said
    assert "Q3: 'inbox/q24-swarm.json:12'" in said and "a memo" not in said and "Q4" not in said
    assert _ar(corpus, "entry", "amend", "Q3", "--drop-source", "inbox/q24-swarm.json:12",
               "--source", f"{MOVED}:12") == 0
    assert _ar(corpus, "relocate", *SECOND, "--why", "why") == 0
    assert store.load("Q4").sources == ["docs/second.json"]


def test_a_source_that_means_todays_file_is_added_again(corpus, store, capsys):
    """The other half of that remedy: the record then shows it to be newer."""
    _reused(corpus, store)
    pointer = "inbox/q24-swarm.json:12"
    assert "is dropped and added as it is" in _refused(corpus, store, capsys, *SECOND)
    assert _ar(corpus, "entry", "amend", "Q3", "--drop-source", pointer,
               "--source", pointer) == 0
    assert _ar(corpus, "relocate", *SECOND, "--why", "why") == 0
    assert store.load("Q3").sources == ["docs/second.json:12"]


def test_a_memo_that_means_the_earlier_file_has_a_remedy_too(corpus, store, capsys):
    """`ar entry amend` cannot change a memo; the message named nothing else."""
    _reused(corpus, store)
    entry = store.load("Q2")
    entry.result.memo, entry.result.at = "inbox/q24-swarm.json", BEFORE
    store.save(entry)
    said = _refused(corpus, store, capsys, *SECOND)
    assert "a memo (Q2), with `ar close <id> --reopen --reopen-reason context" in said
    assert "--superseded-by" not in said
    assert f"--memo {MOVED} --summary" in said
    assert _ar(corpus, "close", "Q2", "--reopen", "--reopen-reason", "context",
               "--why", "its memo is the first file") == 0
    assert "`ar claim <id>`" in said and _ar(corpus, "claim", "Q2") == 0
    assert _ar(corpus, "close", "Q2", "confirmed", "--memo", MOVED,
               "--evidence-class", "census", "--summary", "it held") == 0
    assert _ar(corpus, "entry", "amend", "Q3", "--drop-source", "inbox/q24-swarm.json:12",
               "--source", f"{MOVED}:12") == 0
    assert _ar(corpus, "relocate", *SECOND, "--why", "why") == 0
    assert store.load("Q2").result.memo == MOVED
    assert _ar(corpus, "validate") == 0


@pytest.mark.parametrize("detail,carried", [
    ("set sources=['inbox/q24-swarm.json'] (was [])", True),
    ("set observed='x' (was ''), sources=['a.md', 'inbox/q24-swarm.json'] (was ['a.md'])", True),
    ("set sources += ['inbox/q24-swarm.json']", True),
    # The old pointer was there before, or the amend says nothing of it.
    ("set sources=['inbox/q24-swarm.json', 'a.md'] (was ['inbox/q24-swarm.json'])", False),
    ("set observed='see inbox/q24-swarm.json' (was '')", False),
    ("set sources += ['a.md']", False)])
def test_an_amend_of_any_core_shows_what_it_added(corpus, store, capsys, detail, carried):
    """Older cores wrote `set sources=[...]`; 1,889 such lists are in the real
    records, and only `sources +=` was read."""
    from autoresearch.entries import Event
    _reused(corpus, store)
    entry = store.load("Q3")
    entry.sources = ["inbox/q24-swarm.json"]
    entry.history = [Event(AFTER, "amend", "s", detail)]
    store.save(entry)
    if carried:
        assert _ar(corpus, "relocate", *SECOND, "--why", "why") == 0
        assert store.load("Q3").sources == ["docs/second.json"]
    else:
        assert "Q3: 'inbox/q24-swarm.json'" in _refused(corpus, store, capsys, *SECOND)


def _q3(corpus, store, sources, *details, gone=False):
    """Q3 cites the first file; each of `details` is an amend since the move."""
    from autoresearch.entries import Event
    _reused(corpus, store)
    entry = store.load("Q3")
    entry.sources = sources
    entry.history = [Event(AFTER, "amend", "s", detail) for detail in details]
    store.save(entry)
    if gone:
        (corpus.paths.memos / "q24-swarm.json").unlink()
        entry = store.load("Q4")
        entry.sources = ["a.md"]
        store.save(entry)


X = "inbox/q24-swarm.json"


@pytest.mark.parametrize("sources,detail,doubtful", [
    ([f"{X}:40", f"{MOVED}:12"], f"set sources += ['{MOVED}:12'], sources -= ['{X}:12']",
     [f"{X}:40"]),
    ([X, "inbox/my-q24-swarm.json"], "set sources += ['inbox/my-q24-swarm.json']", [X]),
    ([X, "inbox/sub/q24-swarm.json"], "set sources += ['inbox/sub/q24-swarm.json']", [X]),
    ([f"{X}:12", f"{X}:3"], f"set sources += ['{X}:3']", [f"{X}:12"]),
    ([f"{X}:12", f"{X}:3"], f"set sources=['{X}:12', '{X}:3'] (was ['{X}:12'])", [f"{X}:12"]),
    ([f"{X}:12", MOVED], f"set sources=['{X}:12', '{MOVED}'] (was ['{X}:12'])", [f"{X}:12"]),
    # Prose that looks like a list, and a list nobody can read, show nothing.
    ([X], f"set observed=\"sources += ['{X}']\" (was '')", [X]),
    ([X], f"set sources += ['{X}', ...]", [X]),
    ([X], f"by hand: sources += ['{X}']", [X]),
    (["a[1].md", X], f"set sources += ['a[1].md', '{X}']", []),
    (["it's.md", X], f"set hypothesis += 'n', sources=[\"it's.md\", '{X}'] (was []): why", []),
])
def test_each_pointer_is_judged_by_itself(corpus, store, capsys, sources, detail, doubtful):
    """The file name anywhere in an amend cleared all the entry's sources, and
    the pointer beside it went to the second file without a word."""
    _q3(corpus, store, sources, detail)
    if not doubtful:
        assert _ar(corpus, "relocate", *SECOND, "--why", "why") == 0
        assert store.load("Q3").sources[-1] == "docs/second.json"
        return
    said = _refused(corpus, store, capsys, *SECOND)
    assert [line.strip() for line in said.splitlines() if line.startswith("    ")] \
        == [f"Q3: {text!r}" for text in doubtful]


def test_the_remedy_is_followed_for_one_pointer_at_a_time(corpus, store, capsys):
    """Two old pointers in one entry: correcting the first, as the message says,
    let the second be carried to a file it never meant."""
    _q3(corpus, store, [f"{X}:12", f"{X}:40"])
    for line, others in ((12, [40]), (40, [])):
        said = _refused(corpus, store, capsys, *SECOND)
        assert f"Q3: '{X}:{line}'" in said
        assert all(f"Q3: '{X}:{other}'" in said for other in others)
        assert _ar(corpus, "entry", "amend", "Q3", "--drop-source", f"{X}:{line}",
                   "--source", f"{MOVED}:{line}") == 0
    assert _ar(corpus, "relocate", *SECOND, "--why", "why") == 0
    assert store.load("Q3").sources == [f"{MOVED}:12", f"{MOVED}:40"]
    assert store.load("Q4").sources == ["docs/second.json"]


@pytest.mark.parametrize("sources,detail,carried", [
    ([X, "inbox/sub/q24-swarm.json"], "set sources += ['inbox/sub/q24-swarm.json']", True),
    ([f"{X}:12", f"{X}:3"], f"set sources += ['{X}:3']", False),
    ([X], f"set sources += ['{X}', ...]", False)])
def test_a_gone_file_is_judged_by_each_pointer_too(
        corpus, store, capsys, sources, detail, carried):
    _q3(corpus, store, sources, detail, gone=True)
    if carried:
        assert _ar(corpus, *RUN) == 0
        assert store.load("Q3").sources == [MOVED, "inbox/sub/q24-swarm.json"]
    else:
        _refuses_the_gone_source(corpus, store, capsys, "Q3")


def test_the_memo_of_a_retired_entry_has_a_remedy(corpus, store, capsys):
    """`superseded` is refused without the entry that replaced it."""
    _reused(corpus, store)
    entry = store.load("Q3")
    entry.sources = []
    store.save(entry)
    assert _ar(corpus, "claim", "Q3") == 0
    close_it = ("close", "Q3", "superseded", "--superseded-by", "Q4", "--summary", "covered")
    assert _ar(corpus, *close_it, "--memo", X) == 0
    entry = store.load("Q3")
    entry.result.at = BEFORE
    store.save(entry)
    said = _refused(corpus, store, capsys, *SECOND)
    assert "Q3: the verdict `superseded` also needs `--superseded-by" in said
    assert _ar(corpus, "close", "Q3", "--reopen", "--reopen-reason", "context",
               "--why", "its memo is the first file") == 0
    assert _ar(corpus, "claim", "Q3") == 0
    assert _ar(corpus, *close_it, "--memo", MOVED) == 0
    assert _ar(corpus, "relocate", *SECOND, "--why", "why") == 0
    assert store.load("Q3").result.memo == MOVED


@pytest.mark.parametrize("created,carried", [
    ("2026-02-28", False), ("2026-03-01", False), ("2026-03-02", True)])
def test_a_date_without_a_time_is_a_time(corpus, store, capsys, created, carried):
    """YAML makes a date of it, and the day of the move itself is no proof."""
    _reused(corpus, store)
    path = store.path("Q4")
    path.write_text(path.read_text().replace(f"'{AFTER}'", created, 1))
    entry = store.load("Q3")
    entry.sources = [MOVED]
    store.save(entry)
    assert str(store.load("Q4").created) == created
    if carried:
        assert _ar(corpus, "relocate", *SECOND, "--why", "why") == 0
    else:
        assert "Q4: 'inbox/q24-swarm.json'" in _refused(corpus, store, capsys, *SECOND)


def _begun(corpus, monkeypatch):
    """A run that died after its first entry."""
    from autoresearch.entries import Store
    real, saved = Store.save, []

    def save(self, entry, force=False):
        if saved:
            raise Crash
        saved.append(entry.id)
        return real(self, entry, force)

    with monkeypatch.context() as patch:
        patch.setattr(Store, "save", save)
        with pytest.raises(Crash):
            _ar(corpus, *RUN)


@pytest.mark.parametrize("edited", ["inbox/q24-swarm.json", MOVED])
@pytest.mark.parametrize("keep", ["inbox/q24-swarm.json", MOVED])
@pytest.mark.parametrize("elsewhere", [False, True])
def test_an_interrupted_run_whose_files_now_differ_has_a_way_out(
        corpus, store, capsys, monkeypatch, edited, keep, elsewhere):
    """"destination exists" was all it said, with half the pointers rewritten."""
    root = corpus.paths.root
    _begun(corpus, monkeypatch)
    (root / edited).write_text("edited since")
    args = [*RUN[1:2], *(["--to", "docs/other.json"] if elsewhere else [])]
    said = _refused(corpus, store, capsys, *args)
    assert "The record says that inbox/q24-swarm.json was moved" in said
    assert "copy the one to keep over the other and run this again" in said
    assert (f"with --to {MOVED}" in said) is elsewhere
    kept = (root / keep).read_bytes()
    for name in ("inbox/q24-swarm.json", MOVED):
        (root / name).write_bytes(kept)
    assert _ar(corpus, *RUN, "--to", MOVED) == 0
    assert (store.load("Q1").sources, store.load("Q2").result.memo) == ([MOVED], MOVED)
    assert (root / MOVED).read_bytes() == kept
    assert not (root / "inbox/q24-swarm.json").exists()
    assert _ar(corpus, "validate") == 0


def test_a_copy_removed_after_an_interrupted_run_has_a_way_out(
        corpus, store, capsys, monkeypatch):
    import shutil
    root = corpus.paths.root
    _begun(corpus, monkeypatch)
    (root / MOVED).unlink()
    said = _refused(corpus, store, capsys, *RUN[1:2])
    assert f"copy it to {MOVED} and run this again" in said
    shutil.copy(root / "inbox/q24-swarm.json", root / MOVED)
    assert _ar(corpus, *RUN) == 0
    assert store.load("Q2").result.memo == MOVED


def test_another_file_never_takes_the_place_of_a_moved_one(corpus, store, capsys):
    """The moved file was pruned, and its pointers still name where it was."""
    _moved_by_an_older_core(corpus, store)
    (corpus.paths.root / MOVED).unlink()
    (corpus.paths.memos / "q24-swarm.json").write_text("another file")
    assert "pass --to another path" in _refused(corpus, store, capsys, *RUN[1:2])


# -- a path inside a longer text -----------------------------------------------

@pytest.mark.parametrize("before,after", [
    ("inbox/x.md:12", "{}:12"),
    ("inbox/x.md:12-40,55", "{}:12-40,55"),
    ("inbox/x.md#a-heading", "{}#a-heading"),
    ("inbox/x.md::Q315", "{}::Q315"),
    ("inbox/x.md :: section 1c", "{} :: section 1c"),
    ("inbox/x.md s5 (flagged, unresolved)", "{} s5 (flagged, unresolved)"),
    ("a.md; inbox/x.md", "a.md; {}"),
    ("inbox/x.md; docs/b.md; inbox/x.md:3", "{}; docs/b.md; {}:3"),
    ("a head count (inbox/x.md section 3) of the census", "a head count ({} section 3) of the census"),
    ('["inbox/x.md",/tmp/b.md]', '["{}",/tmp/b.md]'),
    ("It is in inbox/x.md.", "It is in {}."),
    ("in inbox/x.md., or in inbox/x.md.; both", "in {}., or in {}.; both"),
    ("ROOT/inbox/x.md", "{}"),
    ("see ROOT/inbox/x.md:3", "see {}:3"),
    ("inbox/../inbox/x.md", "{}"),
    ("./inbox//x.md#h", "{}#h"),
    ("a; docs/../inbox/x.md", "a; {}"),
])
def test_a_path_is_rewritten_where_it_stands(sandbox, store, capsys, before, after):
    """320 sources of one real record name their file inside a longer text, and
    a move left every one of them citing nothing."""
    root = sandbox.paths.root
    (root / "inbox/x.md").write_text("m")
    make_entry(store, "Q1", sources=["docs/a.md", before.replace("ROOT", str(root))])
    assert _ar(sandbox, "relocate", "inbox/x.md", "--why", "why") == 0
    new = "data/artifacts/inbox/x.md"
    assert store.load("Q1").sources == ["docs/a.md", after.replace("{}", new)]
    assert f"rewrote {before.count('x.md')} pointer(s)" in capsys.readouterr().out
    assert _ar(sandbox, "validate") == 0


@pytest.mark.parametrize("memo", [
    "inbox/x.md", "ROOT/inbox/x.md", "./inbox/x.md", "inbox/../inbox/x.md"])
def test_validate_opens_every_memo_that_is_rewritten(sandbox, store, memo):
    entry = close(sandbox, store, make_entry(store, "Q1"))
    (sandbox.paths.memos / "x.md").write_text("m")
    entry.result.memo = memo.replace("ROOT", str(sandbox.paths.root))
    store.save(entry)
    assert _ar(sandbox, "render") == 0 == _ar(sandbox, "validate")
    assert _ar(sandbox, "relocate", "inbox/x.md", "--why", "why") == 0
    assert store.load("Q1").result.memo == "data/artifacts/inbox/x.md"
    assert _ar(sandbox, "validate") == 0


@pytest.mark.parametrize("pointer", [
    "inbox/x.md.bak", "inbox/x.md~", "inbox/x.mdx", "inbox/ax.md", "inbox/sub/x.md",
    "inbox/x.md/part", "data/artifacts/inbox/x.md:3", "other/inbox/x.md",
    "../../inbox/x.md", "domains/b/inbox/x.md:3", "/elsewhere/inbox/x.md",
    "https://host/inbox/x.md", "HEAD:inbox/x.md", "host:inbox/x.md", "x.md",
    "inbox/x.md:7", "inbox/x.md copy", "old inbox/x.md", "a\0b inbox/y.md"])
def test_another_files_pointer_is_left_alone(sandbox, store, pointer):
    root = sandbox.paths.root
    # Three of these are files of their own here, however odd the name.
    (root / "old inbox").mkdir()
    for name in ("inbox/x.md", "inbox/x.md:7", "inbox/x.md copy", "old inbox/x.md"):
        (root / name).write_text(name)
    make_entry(store, "Q1", sources=[pointer])
    assert _ar(sandbox, "relocate", "inbox/x.md", "--why", "why") == 0
    assert store.load("Q1").sources == [pointer]


def test_a_file_that_differs_by_case_does_not_hide_the_pointers(tmp_path, monkeypatch):
    """A listing of `x.md` and `X.md`, which only Linux can hold."""
    from autoresearch import relocate
    (tmp_path / "x.md").write_text("m")
    monkeypatch.setattr(relocate.os, "listdir", lambda path: ["x.md", "X.md"])
    pointers = relocate._Pointers(tmp_path.resolve() / "x.md")
    assert pointers.rewrite("x.md:3", tmp_path.resolve(), "new.md") == ("new.md:3", 1)


def test_a_name_with_no_suffix_may_go_on_after_a_space(sandbox, store, capsys):
    (sandbox.paths.memos / "run").write_text("m")
    texts = ["inbox/run notes.md", "inbox/run:3", "inbox/run\nnext"]
    make_entry(store, "Q1", sources=texts)
    assert _ar(sandbox, "relocate", "inbox/run", "--why", "why") == 0
    new = "data/artifacts/inbox/run"
    assert store.load("Q1").sources == ["inbox/run notes.md", f"{new}:3", f"{new}\nnext"]
    assert "Q1 (sources)" in capsys.readouterr().out


@pytest.mark.parametrize("inside", [True, False])
def test_an_inbox_that_is_a_link_keeps_its_pointers(sandbox, store, capsys, tmp_path, inside):
    """The file resolved through the link matched no recorded pointer, and an
    inbox kept outside the domain was a traceback."""
    root = sandbox.paths.root
    real = root / "kept/in" if inside else tmp_path / "shared"
    real.mkdir(parents=True)
    (root / "inbox").rmdir()
    (root / "inbox").symlink_to(real)
    (root / "inbox/x.md").write_text("m")
    make_entry(store, "Q1", sources=["inbox/x.md", f"{real}/x.md", "inbox/x.md:3"])
    assert _ar(sandbox, "relocate", "inbox/x.md", "--why", "why") == 0
    new = "data/artifacts/inbox/x.md"
    assert store.load("Q1").sources == [new, new, f"{new}:3"]
    assert (root / new).read_text() == "m" and not (real / "x.md").exists()
    old = "kept/in/x.md" if inside else "inbox/x.md"
    assert f"moved {old} -> {new}" in capsys.readouterr().out
    assert _ar(sandbox, "validate") == 0


# -- what still cites the old path is named ------------------------------------

def _checkout(root):
    import subprocess
    subprocess.run(["git", "init", "-q", str(root)], check=True)


@pytest.mark.parametrize("git", [True, False])
def test_what_is_not_rewritten_is_named(corpus, store, capsys, git):
    from autoresearch.entries import Event
    from autoresearch.runs import RunRecord, append
    root = corpus.paths.root
    if git:
        _checkout(root)
    entry = store.load("Q1")
    entry.hypothesis = "As inbox/q24-swarm.json shows."
    store.save(entry)
    make_entry(store, "Q5", hypothesis="inbox/q24-swarm.json again")
    for name in ("Q3", "Q4"):
        make_entry(store, name, history=[Event(
            BEFORE, "amend", "s", "set sources += ['inbox/q24-swarm.json']")])
    for number, said in enumerate(({"outputs": ["inbox/q24-swarm.json"]}, {},
                                   {"notes": "see\ninbox/q24-swarm.json"})):
        append(root / "data/runs/r.jsonl", RunRecord(
            id=f"row{number}", entry="Q1", session="s",
            metrics={"ops": 1, "peak": 1}, **said))
    (root / "docs/note.md").write_text(
        "one\n[it](../inbox/q24-swarm.json)\ninbox/q24-swarm.json.bak\n")
    (root / "inbox/other.md").write_text("beside q24-swarm.json, at HEAD:inbox/q24-swarm.json")
    (root / "docs/new.md").write_text(f"already {MOVED}\n")
    (root / "inbox/latest").symlink_to("q24-swarm.json")
    before = {p: p.read_bytes() for p in (root / "docs/note.md", root / "data/runs/r.jsonl")}
    capsys.readouterr()

    assert _ar(corpus, *RUN) == 0

    named = capsys.readouterr().out.split("still citing inbox/q24-swarm.json:\n")[1]
    assert {line.strip() for line in named.splitlines()} == {
        "the text of Q1 (hypothesis), Q5 (hypothesis)", "the history of Q3, Q4",
        "inbox/latest (a link to it)",
        # Without git there is no list of files to search, and it says so.
        *(("docs/note.md:2", "data/runs/r.jsonl:1,3", "inbox/other.md:1") if git else
          ("run rows and documents were not searched for the old path "
           f"({root} is not a git checkout)",))}
    assert {p: p.read_bytes() for p in before} == before


def test_each_path_is_looked_up_once(corpus, store, monkeypatch):
    """A ledger that says one path in every row took 15 seconds to search."""
    from autoresearch import relocate
    root, asked = corpus.paths.root, []
    pointers = relocate._Pointers((corpus.paths.memos / "q24-swarm.json").resolve())
    real = pointers.leads_here
    monkeypatch.setattr(pointers, "leads_here",
                        lambda path, **kw: asked.append(path) or real(path, **kw))
    for row in range(50):
        assert pointers.cited(f"row {row} of the ledger says inbox/q24-swarm.json", (root,))
        assert not pointers.cited(f"row {row}, old/q24-swarm.json", (root,))
    assert len(asked) == len(set(asked)) < 10


def test_nothing_is_named_when_nothing_cites_the_old_path(corpus, capsys):
    _checkout(corpus.paths.root)
    assert _ar(corpus, *RUN) == 0
    assert "still citing" not in capsys.readouterr().out


def test_another_domains_record_is_named_from_a_member(sandbox, store, capsys):
    """The umbrella's memo pointer dangles when a member moves its file, and
    only the umbrella may write its own record."""
    from autoresearch.config import DomainConfig
    root = sandbox.paths.root
    _checkout(root)
    text = (root / "domain.toml").read_text()
    member = root / "domains/a"
    for folder in ("inbox", "state/entries", "data/runs"):
        (member / folder).mkdir(parents=True)
    (member / "domain.toml").write_text(text)
    (member / "goal.yaml").write_text((root / "goal.yaml").read_text())
    (root / "domain.toml").write_text(text + '\n[domains]\nmembers = ["domains/*"]\n')
    (member / "inbox/x.md").write_text("m")
    (root / "inbox/x.md").write_text("the umbrella's own")
    make_entry(store, "Q1", sources=["domains/a/inbox/x.md"])
    make_entry(store, "Q2", sources=["inbox/x.md"])
    assert _ar(DomainConfig.load(member), "relocate", "inbox/x.md", "--why", "why") == 0
    out = capsys.readouterr().out
    assert "../../state/entries/Q1.yaml:" in out and "Q2" not in out
    assert store.load("Q1").sources == ["domains/a/inbox/x.md"]
