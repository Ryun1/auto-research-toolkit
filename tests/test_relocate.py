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
