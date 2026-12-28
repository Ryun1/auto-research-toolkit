"""H15: the record surface could not be corrected, filed or retired in place.

Three defects, one entry surface:

* `amend` reached every prose field except the ones that make the record a
  record. `--parent`, `--source` and `--mechanism` had no writer, so a
  mis-parented entry had to be closed and re-filed -- burning an id and
  appending a refutation that was never true, because there was no honest
  terminal state for "this was filed twice".
* `entry new` defaulted `--track` to `research` and read the defect track's
  own `requires_defect_evidence` rule nowhere at filing time. So a harness
  defect filed without `--track` landed on the research track, where an agent
  booting into research reads it as a lead on the score, and a defect filed
  with `--track harness` sat in the queue carrying nothing reproducible.
* An entry retired because a sibling covers it had no terminal state, stayed
  actionable, and was re-ranked every iteration.

The fix is deliberately small: writers where there were none, validation
before the record exists, and one status that means "retired, not refuted".
"""
import datetime as dt

import pytest

from autoresearch import cli
from autoresearch.rank import rank
from conftest import close, make_entry, memo


def root_of(sandbox):
    return ["--domain", str(sandbox.paths.root), "--session", "s"]


# -- amend reaches the record's own fields ---------------------------------


def test_amend_corrects_a_mis_parented_entry(sandbox, store, capsys):
    """The live shape: Q271 was filed with --parent Q266 when the intended
    parent was Q269, and the only correction available was prose."""
    make_entry(store, "Q1")
    make_entry(store, "Q2")
    make_entry(store, "Q3")
    assert cli.main([*root_of(sandbox), "entry", "amend", "Q2",
                     "--parent", "Q3"]) == 0
    assert "parent" in capsys.readouterr().out
    assert store.load("Q2").parent == "Q3"


def test_amend_refuses_a_parent_that_does_not_exist(sandbox, store, capsys):
    make_entry(store, "Q2")
    assert cli.main([*root_of(sandbox), "entry", "amend", "Q2",
                     "--parent", "Q99"]) == 2
    assert "no such entry" in capsys.readouterr().err
    assert store.load("Q2").parent == "", "a refused re-parent changes nothing"


def test_amend_refuses_a_parent_on_another_track(sandbox, store, capsys):
    make_entry(store, "H1", track="harness", title="a defect")
    make_entry(store, "Q1")
    assert cli.main([*root_of(sandbox), "entry", "amend", "Q1",
                     "--parent", "H1"]) == 2
    assert "stays on its parent's track" in capsys.readouterr().err
    assert store.load("Q1").parent == ""


def test_amend_adds_sources_and_mechanisms_without_dropping_the_ones_there(
        sandbox, store, capsys):
    """A list written blind is how one session's list loses another's: the
    exclusion vocabulary and the citations are typed fields, not prose."""
    make_entry(store, "Q1", sources=["inbox/first.md"], mechanisms=["m1"])
    assert cli.main([*root_of(sandbox), "entry", "amend", "Q1",
                     "--source", "inbox/second.md",
                     "--mechanism", "m2"]) == 0
    saved = store.load("Q1")
    assert saved.sources == ["inbox/first.md", "inbox/second.md"]
    assert saved.mechanisms == ["m1", "m2"]
    event = saved.history[-1]
    assert "sources +=" in event.detail and "mechanisms +=" in event.detail


def test_amending_a_closed_entry_s_mechanisms_moves_what_its_closure_excludes(
        sandbox, store, capsys):
    """mldsa87 H6: the closure snapshots the entry's mechanisms, and `rank`
    excludes by the snapshot. An amend on a closed entry changed only the
    entry's list, so a coarse tag corrected away kept excluding every entry
    that shared it, while the record read as corrected."""
    q40 = make_entry(store, "Q40", mechanisms=["hash", "design"])
    close(sandbox, store, q40, verdict="refuted", closure_kind="mechanism")
    make_entry(store, "Q37", impact=1.0, mechanisms=["design"])
    assert any(s.entry_id == "Q37" and "refuted by Q40" in s.excluded
               for s in rank(store.all(), sandbox).excluded)

    amend = [*root_of(sandbox), "entry", "amend", "Q40",
             "--drop-mechanism", "hash", "--drop-mechanism", "design",
             "--mechanism", "keccak-rotation"]
    assert cli.main(amend) == 2                     # a verdict's reach: say why
    assert "--why" in capsys.readouterr().err
    assert cli.main([*amend, "--why", "only the rotation was tested"]) == 0

    saved = store.load("Q40")
    assert saved.closure_mechanisms() == ["keccak-rotation"]
    assert "was ['hash', 'design']" in saved.history[-1].detail
    assert [s.entry_id for s in rank(store.all(), sandbox).scored] == ["Q37"]


def test_amend_refuses_a_source_that_is_already_recorded(sandbox, store, capsys):
    """Adding what is there is a no-op the caller should hear about, not a
    silent success that looks like a correction."""
    make_entry(store, "Q1", sources=["inbox/first.md"])
    before = store.load("Q1").history
    assert cli.main([*root_of(sandbox), "entry", "amend", "Q1",
                     "--source", "inbox/first.md"]) == 2
    assert "already recorded" in capsys.readouterr().err
    saved = store.load("Q1")
    assert saved.sources == ["inbox/first.md"] and saved.history == before


def test_amend_drops_a_source_that_is_recorded_but_wrong(sandbox, store, capsys):
    """A list writer that can only add leaves a wrong pointer in the record
    forever, which is the same dead end the missing writer was."""
    make_entry(store, "Q1", sources=["inbox/renamed.md", "inbox/kept.md"])
    assert cli.main([*root_of(sandbox), "entry", "amend", "Q1",
                     "--drop-source", "inbox/renamed.md",
                     "--source", "inbox/current.md"]) == 0
    saved = store.load("Q1")
    assert saved.sources == ["inbox/kept.md", "inbox/current.md"]
    detail = saved.history[-1].detail
    assert "sources -= ['inbox/renamed.md']" in detail
    assert "sources += ['inbox/current.md']" in detail


def test_amend_refuses_to_drop_a_source_that_is_not_there(sandbox, store, capsys):
    make_entry(store, "Q1", sources=["inbox/kept.md"])
    before = store.load("Q1").history
    assert cli.main([*root_of(sandbox), "entry", "amend", "Q1",
                     "--drop-source", "inbox/never.md"]) == 2
    assert "nothing to drop" in capsys.readouterr().err
    saved = store.load("Q1")
    assert saved.sources == ["inbox/kept.md"] and saved.history == before


def test_amend_records_the_value_it_replaced(sandbox, store):
    """An amend is a blind full-value write, so two sessions correcting one
    field inside a minute lose a text silently. The replaced value rides
    along in the event, which is what makes the loss visible without an
    external note to diff against."""
    make_entry(store, "Q1", observed="the first observation")
    assert cli.main([*root_of(sandbox), "entry", "amend", "Q1",
                     "--observed", "the second observation"]) == 0
    detail = store.load("Q1").history[-1].detail
    assert "observed='the second observation'" in detail
    assert "was 'the first observation'" in detail


# -- filing validates before the record exists -----------------------------


def test_entry_new_refuses_without_a_track(sandbox, store):
    """A forgotten --track used to file on the research track, where a defect
    reads to the next agent as a lead on the score."""
    with pytest.raises(SystemExit) as exc:
        cli.main([*root_of(sandbox), "entry", "new", "a defect about the CLI"])
    assert exc.value.code == 2
    assert store.all() == []


def test_entry_new_refuses_a_defect_with_no_evidence(sandbox, store, capsys):
    """The track declares `requires_defect_evidence`; before H15 only
    `ar harness export` and `ar validate` read it, so an unreproducible
    defect could sit in the queue for a whole session."""
    assert cli.main([*root_of(sandbox), "entry", "new", "--track", "harness",
                     "the CLI refuses nothing"]) == 2
    err = capsys.readouterr().err
    assert "requires_defect_evidence" in err
    for field in ("core", "repro", "observed"):
        assert field in err
    assert store.all() == [], "a refused filing writes no record"


def test_a_refused_defect_costs_no_id(sandbox, store, capsys):
    """H15's other half: the refusal happens before anything is written, so
    the number the filing computed is free for the next one."""
    assert cli.main([*root_of(sandbox), "entry", "new", "--track", "harness",
                     "no evidence here"]) == 2
    capsys.readouterr()
    assert cli.main([*root_of(sandbox), "entry", "new", "--track", "harness",
                     "a defect with a repro", "--core", "0.8.0",
                     "--repro", "ar entry new --kind probe x",
                     "--observed", "it was refused after allocating an id"]) == 0
    assert [entry.id for entry in store.all()] == ["H1"]


# -- retirement is a terminal state ----------------------------------------


def test_superseded_closure_names_its_replacement(sandbox, store, capsys):
    make_entry(store, "Q1")
    make_entry(store, "Q2", hypothesis="the same question, filed twice")
    assert cli.main([*root_of(sandbox), "claim", "Q2", "--why", "retiring it"]) == 0
    assert cli.main([*root_of(sandbox), "close", "Q2", "superseded",
                     "--superseded-by", "Q1",
                     "--memo", memo(sandbox, "inbox/Q2.md"),
                      "--summary", "retired by Q1"]) == 0

    assert "superseded by Q1" in capsys.readouterr().out
    retired = store.load("Q2")
    assert retired.status == "superseded"
    # A retirement is not an experiment, and the disposition is what ranking
    # and the stagnation counters read.
    assert retired.result.disposition == "superseded"
    assert store.load("Q1").supersedes == ["Q2"]
    assert any(event.kind == "superseded" for event in store.load("Q1").history)


def test_superseded_without_a_replacement_is_refused(sandbox, store, capsys):
    """Retirement that names nothing is how a duplicate outlives the entry it
    duplicated: nobody can tell which entry absorbed it."""
    make_entry(store, "Q2")
    assert cli.main([*root_of(sandbox), "claim", "Q2", "--why", "retiring it"]) == 0
    assert cli.main([*root_of(sandbox), "close", "Q2", "superseded",
                     "--memo", memo(sandbox, "inbox/Q2.md")]) == 2
    assert "--superseded-by" in capsys.readouterr().err
    assert store.load("Q2").status == "in-progress"


def test_superseded_by_a_missing_entry_is_refused(sandbox, store, capsys):
    make_entry(store, "Q2")
    assert cli.main([*root_of(sandbox), "claim", "Q2", "--why", "retiring it"]) == 0
    assert cli.main([*root_of(sandbox), "close", "Q2", "superseded",
                     "--superseded-by", "Q99",
                     "--memo", memo(sandbox, "inbox/Q2.md")]) == 2
    assert "Q99" in capsys.readouterr().err
    assert store.load("Q2").status == "in-progress"


def test_superseded_by_is_refused_on_another_closure(sandbox, store, capsys):
    make_entry(store, "Q1")
    make_entry(store, "Q2")
    assert cli.main([*root_of(sandbox), "claim", "Q2", "--why", "closing it"]) == 0
    assert cli.main([*root_of(sandbox), "close", "Q2", "refuted",
                     "--closure", "cell",
                     "--superseded-by", "Q1",
                     "--memo", memo(sandbox, "inbox/Q2.md")]) == 2
    assert "belongs to" in capsys.readouterr().err


def test_a_retired_entry_reopens(sandbox, store, capsys):
    """Every terminal status keeps its reopen edge; a retirement that could
    not be undone would be terminal by omission (H111)."""
    assert "superseded" in sandbox.track_for("Q1").machine.terminal_names
    make_entry(store, "Q1")
    make_entry(store, "Q2")
    assert cli.main([*root_of(sandbox), "claim", "Q2", "--why", "retiring it"]) == 0
    assert cli.main([*root_of(sandbox), "close", "Q2", "superseded",
                     "--superseded-by", "Q1",
                     "--memo", memo(sandbox, "inbox/Q2.md"),
                      "--summary", "retired by Q1"]) == 0

    assert cli.main([*root_of(sandbox), "close", "Q2", "--reopen",
                     "--reopen-reason", "context", "--why",
                     "the sibling it deferred to was refuted"]) == 0
    assert store.load("Q2").status == "queued"


def test_a_retired_sibling_is_not_evidence_against_its_parent(sandbox, store):
    """The consumer-visible half: ranking counts refuted experiment siblings
    to mark a parent stagnant. A retired entry was never an experiment, so it
    must not appear in that tally."""
    from autoresearch import rank

    make_entry(store, "Q1")
    make_entry(store, "Q2", parent="Q1", hypothesis="filed twice")
    assert cli.main([*root_of(sandbox), "claim", "Q2", "--why", "retiring it"]) == 0
    assert cli.main([*root_of(sandbox), "close", "Q2", "superseded",
                     "--superseded-by", "Q1",
                     "--memo", memo(sandbox, "inbox/Q2.md"),
                      "--summary", "retired by Q1"]) == 0

    machine_for = lambda entry_id: sandbox.track_for(entry_id).machine  # noqa: E731
    assert rank.stagnant_parents(store.all(), machine_for, threshold=1) == {}


def test_superseded_by_an_outside_record(sandbox, store, capsys):
    """mldsa87 H1 (#11): entries made moot by a hosted record had no honest
    terminal state, so curators closed them `refuted`."""
    make_entry(store, "Q2")
    assert cli.main([*root_of(sandbox), "claim", "Q2", "--why", "retiring it"]) == 0
    assert cli.main([*root_of(sandbox), "close", "Q2", "superseded",
                     "--superseded-by", "hosted:mk_916c7bcc",
                     "--memo", memo(sandbox, "inbox/Q2.md"),
                     "--summary", "the hosted frontier landed this lever"]) == 0
    assert "superseded by hosted:mk_916c7bcc" in capsys.readouterr().out
    retired = store.load("Q2")
    assert retired.status == "superseded"
    assert "hosted:mk_916c7bcc" in retired.history[-1].detail


# -- a dated note is appended, never a replacement (starks H16) -------------


def _append(sandbox, note, *extra, entry="Q1"):
    return cli.main([*root_of(sandbox), "entry", "amend", entry,
                     "--append-note", note, *extra])


def _stamped(note):
    return f"[{dt.datetime.now(dt.UTC).date().isoformat()} s] {note}"


def test_append_note_keeps_the_old_text_and_stamps_the_note(sandbox, store,
                                                            capsys):
    """starks H16: `--hypothesis` replaces, so a curator appending a premise
    note had to pass the whole old text back, and one overwrote two entries."""
    old = "premise:\n\n  - indented, with  two spaces and a µ"
    make_entry(store, "Q1", hypothesis=old + " \n\n")
    assert _append(sandbox, "  the bound moved\n") == 0
    assert store.load("Q1").hypothesis == f"{old}\n\n{_stamped('the bound moved')}"
    assert "hypothesis" in capsys.readouterr().out


def test_two_appended_notes_stack_in_order(sandbox, store):
    make_entry(store, "Q1", hypothesis="old")
    assert _append(sandbox, "first") == 0
    assert _append(sandbox, "second") == 0
    assert store.load("Q1").hypothesis == (
        f"old\n\n{_stamped('first')}\n\n{_stamped('second')}")


def test_append_note_to_an_empty_hypothesis_adds_no_blank_line(sandbox, store):
    make_entry(store, "Q1", hypothesis="")
    assert _append(sandbox, "first") == 0
    assert store.load("Q1").hypothesis == _stamped("first")


def test_the_append_event_holds_the_note_and_not_the_old_text(sandbox, store):
    make_entry(store, "Q1", hypothesis="a very long old premise")
    assert _append(sandbox, "new fact") == 0
    event = store.load("Q1").history[-1]
    assert event.kind == "amend"
    assert event.detail == f"set hypothesis += {_stamped('new fact')!r}"


def test_the_append_event_records_why_beside_other_field_amends(sandbox, store):
    make_entry(store, "Q1", hypothesis="old")
    assert _append(sandbox, "new fact", "--title", "renamed",
                   "--why", "the premise changed") == 0
    saved = store.load("Q1")
    assert saved.title == "renamed"
    detail = saved.history[-1].detail
    assert "title='renamed'" in detail
    assert f"hypothesis += {_stamped('new fact')!r}" in detail
    assert detail.endswith(": the premise changed")


@pytest.mark.parametrize("note, extra, message", [
    ("", [], "needs text"),
    (" \n\t", [], "needs text"),
    ("n", ["--hypothesis", "replacement"], "--hypothesis replaces"),
    ("n", ["--hypothesis", ""], "--hypothesis replaces"),
    ("n", ["--summary", "s", "--why", "w"], "pass them alone"),
    ("n", ["--reopen-condition", "r", "--why", "w"], "pass them alone"),
    ("n", ["--evidence-class", "census", "--why", "w"], "pass it alone"),
])
def test_a_refused_append_leaves_the_file_unchanged(sandbox, store, capsys,
                                                    note, extra, message):
    q1 = make_entry(store, "Q1", hypothesis="old")
    close(sandbox, store, q1, verdict="refuted", closure_kind="mechanism")
    path = sandbox.paths.entries / "Q1.yaml"
    before = path.read_bytes()
    assert _append(sandbox, note, *extra) == 2
    assert message in capsys.readouterr().err
    assert path.read_bytes() == before


def test_append_note_on_a_closed_entry_leaves_the_closure_alone(sandbox, store):
    q1 = make_entry(store, "Q1", hypothesis="old")
    close(sandbox, store, q1, verdict="refuted", closure_kind="mechanism")
    was = store.load("Q1")
    assert _append(sandbox, "seen again since") == 0
    saved = store.load("Q1")
    assert saved.hypothesis == f"old\n\n{_stamped('seen again since')}"
    assert saved.status == was.status
    assert saved.result == was.result
