"""One read of the store per verb.

On 1,542 entries `ar validate` scanned the store seven times and parsed every
file twice, `ar budget` scanned three times and `ar board` twice; a cold read
took each file's bytes three times. These count parses, scans and reads, and
pin what one read must not change: which file is named, what is refused, and
that a write landing during a read is never lost.
"""
import json
import pathlib

import pytest
import yaml

from autoresearch import cli, entries, epochs, merge, runs, validate
from autoresearch.entries import Store
from autoresearch.errors import SchemaError
from autoresearch.runs import RunRecord, append
from conftest import close, make_entry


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
def scans(monkeypatch):
    seen = []
    real = Store._scan
    monkeypatch.setattr(Store, "_scan",
                        lambda self, *a: seen.append(self.dir) or real(self, *a))
    return seen


@pytest.fixture
def corpus(sandbox, store):
    """Three entries, one closed, and a row in each of two epochs."""
    for name in ("Q1", "Q2", "Q3"):
        make_entry(store, name, hypothesis=f"{name} holds")
    close(sandbox, store, store.load("Q3"))
    for n, sha in enumerate(("old", epochs.current_key(sandbox)[0])):
        append(sandbox.paths.runs / "runs.jsonl", RunRecord(
            id=f"r{n}", metrics={"ops": 9.0 - n, "peak": 1.0}, session="s",
            entry="Q3", provenance={"host": "x", "evaluator_sha": sha}))
    assert _ar(sandbox, "render") == 0
    entries._ENTRY_CACHE.clear()         # as a fresh CLI starts
    return sandbox


def _ar(config, *args) -> int:
    return cli.main(["--domain", str(config.paths.root), "--session", "s", *args])


def test_validate_scans_once_and_parses_each_entry_once(corpus, parses, scans, capsys):
    _ar(corpus, "validate")
    assert "checked 3 entries" in capsys.readouterr().out
    assert len(scans) == 1
    assert len(parses) == 3


@pytest.mark.parametrize("verb", ["board", "budget"])
def test_a_frontier_verb_scans_the_store_once(corpus, scans, verb, capsys):
    assert _ar(corpus, verb) == 0
    out = capsys.readouterr().out
    assert "best objective 8" in out if verb == "budget" else "Previous epochs" in out
    assert len(scans) == 1


@pytest.mark.parametrize("verb", ["board", "budget"])
def test_a_frontier_verb_still_refuses_a_malformed_store(corpus, verb, capsys):
    """`all()` refuses where `read_all()` skips: one scan must not turn a verb
    that stops on a broken file into one that answers without it."""
    (corpus.paths.entries / "Q2.yaml").write_text("id: [unclosed\n")
    assert _ar(corpus, verb) != 0
    assert "Q2.yaml" in capsys.readouterr().err


@pytest.mark.parametrize("after", ["entries", "runs"])
@pytest.mark.parametrize("verb", ["board", "budget"])
def test_a_scaffold_row_filed_between_the_two_reads_is_never_best(
        corpus, store, verb, after, monkeypatch, capsys):
    """sig.golf H4: the entries are read once and judge every row, so a peer
    that files a wiring check and its run straight after either read must not
    leave the row on the frontier with no owner to exclude it."""
    filed = []

    def peer():
        if not filed:
            filed.append(1)
            make_entry(Store(corpus.paths.entries), "Q9", scaffold=True)
            append(corpus.paths.runs / "peer.jsonl", RunRecord(
                id="wire", metrics={"ops": 1.0, "peak": 1.0}, session="peer",
                entry="Q9", provenance={
                    "host": "x", "evaluator_sha": epochs.current_key(corpus)[0]}))

    def then_peer(real):
        def read(*a, **kw):
            out = real(*a, **kw)
            peer()
            return out
        return read

    if after == "entries":
        monkeypatch.setattr(Store, "all", then_peer(Store.all))
    else:
        for name in ("read_all", "read_with_skipped"):
            monkeypatch.setattr(runs, name, then_peer(getattr(runs, name)))
    assert _ar(corpus, verb, "--json") == 0
    best = json.loads(capsys.readouterr().out)["best"]
    assert filed and (best["objective"] if verb == "board" else best) == 8


def test_a_cold_read_takes_the_bytes_once(corpus, store, monkeypatch):
    reads = []
    real = pathlib.Path.open

    def counting(self, mode="r", *a, **kw):
        if self.suffix == ".yaml" and "w" not in mode:
            reads.append(self.name)
        return real(self, mode, *a, **kw)

    monkeypatch.setattr(pathlib.Path, "open", counting)
    store.all()
    store.load("Q1")
    assert sorted(reads) == ["Q1.yaml", "Q1.yaml", "Q2.yaml", "Q3.yaml"]


def test_a_write_during_a_cold_read_is_not_overwritten(corpus, store, monkeypatch):
    """H71/H16: what `save` compares is what was read, so a peer's write that
    lands between the stat and the read, or straight after it, still refuses."""
    path = store.path("Q1")
    real = pathlib.Path.read_bytes
    theirs = path.read_text().replace("Q1 holds", "Q1 fails")

    for before in (True, False):
        original = path.read_text()
        entries._ENTRY_CACHE.clear()

        def racing(self, before=before):
            if self != path:
                return real(self)
            monkeypatch.setattr(pathlib.Path, "read_bytes", real)
            if before:
                path.write_text(theirs)
                return real(self)
            raw = real(self)
            path.write_text(theirs)
            return raw

        monkeypatch.setattr(pathlib.Path, "read_bytes", racing)
        mine = next(e for e in store.all() if e.id == "Q1")
        assert mine.hypothesis == ("Q1 fails" if before else "Q1 holds")
        mine.title = "mine"
        with pytest.raises(SchemaError, match="changed on disk"):
            store.save(mine)
        assert path.read_text() == theirs
        path.write_text(original)


def test_a_file_edited_after_the_residue_pass_is_parsed_again(corpus, store, parses):
    """The handed-over document stands only for the text it was built from."""
    parsed = {}
    assert merge.residue_problems(corpus, parsed) == []
    path = store.path("Q1")
    path.write_text(path.read_text().replace("Q1 holds", "Q1 fails"))
    del parses[:]
    found, problems = store.read_all(parsed)
    assert problems == [] and len(parses) == 1
    assert {e.id: e.hypothesis for e in found}["Q1"] == "Q1 fails"


def test_bytes_the_residue_pass_replaced_are_not_handed_over(corpus, store):
    """The residue pass reads with replacement characters; the store's read is
    strict, and must stay so rather than accept the substituted document."""
    path = store.path("Q1")
    path.write_bytes(path.read_bytes().replace(b"Q1 holds", b"Q1 \xff"))
    parsed = {}
    merge.residue_problems(corpus, parsed)
    with pytest.raises(UnicodeDecodeError):
        store.read_all(parsed)


def test_a_cold_read_keeps_universal_newlines(corpus, store):
    path = store.path("Q1")
    text = path.read_text().replace("Q1 holds", '"one\n\n  two"')
    path.write_bytes(text.replace("\n", "\r\n").encode())
    assert store.load("Q1").hypothesis == "one\ntwo"
    assert store.load("Q1").to_dict() == {
        e.id: e for e in store.all()}["Q1"].to_dict()


def test_no_check_changes_the_shared_entries(corpus, monkeypatch, capsys):
    """Every check of one validate reads the same objects."""
    shared = []
    real = validate.citation_warnings          # the last check to run

    def last(config):
        shared.extend(e.to_dict() for e in handed[0])
        return real(config)

    handed = []
    real_lineage = validate.lineage_warnings
    monkeypatch.setattr(validate, "lineage_warnings",
                        lambda c, e: handed.append(e) or real_lineage(c, e))
    monkeypatch.setattr(validate, "citation_warnings", last)
    _ar(corpus, "validate", "--json")
    json.loads(capsys.readouterr().out)
    assert shared == [e.to_dict() for e in Store(corpus.paths.entries).all()]


@pytest.mark.parametrize("text, key", [
    ("title: a\ntitle: b\n", "'title'"),
    ("title: a\n\"title\": b\n", "'title'"),
    ("title: a\n!!str title: b\n", "'title'"),
    ("1: a\n0x1: b\n", "1"),
    ("yes: a\ntrue: b\n", "True"),
    ("out:\n  - {k: 1, k: 2}\n", "'k'"),
])
def test_a_repeated_key_is_refused_however_it_is_written(text, key):
    with pytest.raises(merge.DuplicateKey, match=f"duplicate key {key} at line"):
        yaml.load(text, Loader=merge._StrictLoader)


def test_keys_that_only_look_alike_are_not_duplicates():
    assert yaml.load("1: a\n'1': b\n", Loader=merge._StrictLoader) == {1: "a", "1": "b"}
