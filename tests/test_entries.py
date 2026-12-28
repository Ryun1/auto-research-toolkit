import pytest
import yaml

from autoresearch.entries import Entry, Result
from autoresearch.errors import SchemaError, TransitionError
from autoresearch.states import default_machine
from conftest import make_entry


def result(**over):
    data = dict(verdict="confirmed", memo="inbox/m.md", at="2026-08-31T00:00:00+00:00",
                session="s")
    data.update(over)
    return Result(**data)


def test_ids_are_filenames_so_duplicates_cannot_exist(store):
    """H79: ids allocated by reading a shared document meant two branches took
    the same id and the loser was renumbered after every citation was written."""
    make_entry(store, "Q1")
    make_entry(store, "Q2")
    assert store.duplicates() == []
    assert store.next_id("Q") == "Q3"


def test_transition_requires_a_reason_where_the_machine_says_so(store):
    m = default_machine()
    e = make_entry(store)
    e.apply(m, "in-progress", who="s", why="claimed")
    with pytest.raises(TransitionError, match="requires a reason"):
        e.apply(m, "queued", who="s", why="   ")


def test_closing_requires_evidence_that_exists(store, sandbox):
    m = default_machine()
    e = make_entry(store)
    e.apply(m, "in-progress", who="s", why="c")
    with pytest.raises(TransitionError, match="does not exist"):
        e.apply(m, "confirmed", who="s", result=result(),
                memo_exists=lambda p: False)
    e.apply(m, "confirmed", who="s", result=result(), memo_exists=lambda p: True)
    assert e.status == "confirmed"


def test_refutation_requires_a_closure_kind(store):
    m = default_machine()
    e = make_entry(store)
    e.apply(m, "in-progress", who="s", why="c")
    with pytest.raises(TransitionError, match="requires closure_kind"):
        e.apply(m, "refuted", who="s", result=result(verdict="refuted"),
                memo_exists=lambda p: True)


def test_slope_closure_requires_a_reopen_condition(store):
    """H136: a `slope` closure with no re-open condition is a permanent closure
    wearing a temporary label, and 7 of 18 were."""
    m = default_machine()
    e = make_entry(store)
    e.apply(m, "in-progress", who="s", why="c")
    with pytest.raises(TransitionError, match="re-open condition"):
        e.apply(m, "refuted", who="s", memo_exists=lambda p: True,
                result=result(verdict="refuted", closure_kind="slope"))
    e.apply(m, "refuted", who="s", memo_exists=lambda p: True,
            result=result(verdict="refuted", closure_kind="slope",
                          reopen_condition="measured 30-45 peak only"))
    assert e.result.closure_kind == "slope"


def test_mechanism_closure_needs_no_reopen_condition(store):
    m = default_machine()
    e = make_entry(store)
    e.apply(m, "in-progress", who="s", why="c")
    e.apply(m, "refuted", who="s", memo_exists=lambda p: True,
            result=result(verdict="refuted", closure_kind="mechanism"))
    assert e.status == "refuted"


def test_reopen_archives_the_old_result_rather_than_leaving_it(store):
    """H137: reopen left the old Result in place and the linter then refused the
    entry it had just created."""
    m = default_machine()
    e = make_entry(store)
    e.apply(m, "in-progress", who="s", why="c")
    e.apply(m, "confirmed", who="s", result=result(summary="it worked"),
            memo_exists=lambda p: True)
    e.apply(m, "queued", who="curator", why="premise discharged")
    assert e.result is None
    assert any(ev.kind == "result-archived" and "it worked" in ev.detail
               for ev in e.history)


def test_relabel_keeps_the_verdict(store):
    """H133: correcting a label used to require reopening an entry whose verdict
    was not in doubt."""
    m = default_machine()
    e = make_entry(store)
    e.apply(m, "in-progress", who="s", why="c")
    e.apply(m, "refuted", who="s", memo_exists=lambda p: True,
            result=result(verdict="refuted", closure_kind="mechanism"))
    e.relabel("cell", who="curator", why="one point, not a range",
              reopen_condition="a second point outside the band")
    assert e.status == "refuted" and e.result.closure_kind == "cell"
    assert e.result.reopen_condition == "a second point outside the band"
    assert any(ev.kind == "relabel" for ev in e.history)


def test_relabel_to_cell_without_a_reopen_condition_is_refused(store):
    """falcon1024 H1 (#27): --reopen-condition was accepted and discarded, so a
    relabel produced a cell closure the close path would have refused."""
    m = default_machine()
    e = make_entry(store)
    e.apply(m, "in-progress", who="s", why="c")
    e.apply(m, "refuted", who="s", memo_exists=lambda p: True,
            result=result(verdict="refuted", closure_kind="mechanism"))
    with pytest.raises(TransitionError, match="reopen-condition"):
        e.relabel("cell", who="c", why="one point")
    assert e.result.closure_kind == "mechanism"


def test_relabel_requires_a_reason(store):
    m = default_machine()
    e = make_entry(store)
    e.apply(m, "in-progress", who="s", why="c")
    e.apply(m, "refuted", who="s", memo_exists=lambda p: True,
            result=result(verdict="refuted", closure_kind="mechanism"))
    with pytest.raises(TransitionError, match="requires a reason"):
        e.relabel("cell", who="c", why="")


def test_history_is_append_only_across_a_save_load_cycle(store):
    m = default_machine()
    e = make_entry(store)
    e.apply(m, "in-progress", who="s", why="c")
    store.save(e)
    back = store.load(e.id)
    back.apply(m, "queued", who="s", why="released")
    store.save(back)
    assert [ev.kind for ev in store.load(e.id).history] == [
        "queued->in-progress", "in-progress->queued"]


def test_unknown_field_is_refused(store):
    with pytest.raises(SchemaError, match="unknown field"):
        Entry.from_dict({"id": "Q1", "track": "r", "title": "t", "surprise": 1})


def test_malformed_id_is_reported(store):
    with pytest.raises(SchemaError, match="not <PREFIX><digits>"):
        _ = Entry(id="nope", track="r", title="t").number  # noqa: B018 -- property raises


def test_entry_creation_rejects_unknown_track(sandbox, store, capsys):
    from autoresearch import cli

    args = ["--domain", str(sandbox.paths.root), "entry", "new",
            "--track", "bogus", "Example"]
    assert cli.main(args) == 2
    assert "bogus" in capsys.readouterr().err
    assert store.all() == []
    assert cli.main([*args[:-2], "research", "Example"]) == 0
    assert [(entry.track, entry.title) for entry in store.all()] == [
        ("research", "Example")]


@pytest.mark.parametrize("state", ["pending", "failed", "blocked"])
@pytest.mark.parametrize("verdict", ["confirmed", "fixed"])
def test_incomplete_required_gate_cannot_close(state, verdict):
    from autoresearch.gates import Gate
    machine = default_machine({verdict: {"requires_evidence": True}})
    entry = Entry("Q1", "research", "candidate", status="in-progress",
                  gates=[Gate("correctness", state)])
    with pytest.raises(TransitionError, match="required gates"):
        entry.apply(machine, verdict, "s", result=result(verdict=verdict))
    assert entry.status == "in-progress" and entry.result is None


def test_domain_required_gate_cannot_be_omitted_or_made_optional():
    from autoresearch.gates import Gate
    machine = default_machine()
    machine.required_gates = ("correctness", "target")
    entry = Entry("Q1", "research", "candidate", status="in-progress",
                  gates=[Gate("correctness", "passed", ["evidence.json"])])
    with pytest.raises(TransitionError, match="required gates"):
        entry.apply(machine, "confirmed", "s", result=result())
    entry.gates.append(Gate("target", required=False))
    with pytest.raises(TransitionError, match="required gates"):
        entry.apply(machine, "confirmed", "s", result=result())
    entry.gates[1] = Gate("target", "passed", ["target.json"], required=False)
    entry.apply(machine, "confirmed", "s", result=result())
    assert entry.status == "confirmed"


@pytest.mark.parametrize("gates", [
    [{"name": "check"}, {"name": "check"}],
    [{"name": "check", "state": "successful"}],
    [{"name": "check", "state": "passed"}],
    [{"name": "check", "state": "passed", "evidence": [" "]}],
    [{"name": "check", "required": "false"}],
])
def test_invalid_gate_records_are_refused(gates):
    with pytest.raises(SchemaError):
        Entry.from_dict({"id": "Q1", "track": "research", "title": "t", "gates": gates})


def test_legacy_entry_is_readable_but_not_validated_ready():
    entry = Entry.from_dict({"id": "Q1", "track": "research", "title": "old"})
    assert entry.readiness == "unconfigured"
    assert entry.context.describe() == "unscoped"


def test_closure_scope_and_mechanisms_survive_amendment_and_reopen(store):
    from autoresearch.entries import Applicability
    entry = make_entry(store, context=Applicability(source_revision="old", hardware="RTX"),
                       mechanisms=["old-premise"], status="in-progress")
    entry.apply(default_machine(), "refuted", "s",
                result=result(verdict="refuted", closure_kind="mechanism"))
    entry.context.source_revision = "new"
    entry.mechanisms.append("new-premise")
    store.save(entry)
    entry = store.load(entry.id)
    assert entry.result.applicability.source_revision == "old"
    assert entry.closure_mechanisms() == ["old-premise"]
    entry.apply(default_machine(), "queued", "s", why="new source")
    store.save(entry)
    archived = next(e.snapshot for e in store.load(entry.id).history
                    if e.kind == "result-archived")
    assert archived["applicability"]["source_revision"] == "old"
    assert archived["mechanisms"] == ["old-premise"]


def test_closure_cannot_broaden_explicit_entry_scope():
    from autoresearch.entries import Applicability
    entry = Entry("Q1", "research", "t", status="in-progress",
                  context=Applicability(hardware="RTX"))
    with pytest.raises(TransitionError, match="broaden"):
        entry.apply(default_machine(), "confirmed", "s",
                    result=result(applicability=Applicability()))
    entry.apply(default_machine(), "confirmed", "s", result=result(
        applicability=Applicability(hardware="RTX", workload="uniform16")))
    assert entry.result.applicability.workload == "uniform16"


def test_a_non_string_prose_list_item_is_refused_at_the_record(store):
    """A YAML `key: value` line in a sources/supersedes/related list collapses
    to a mapping. The reader must refuse it loudly, naming the entry field --
    not let it load and crash a renderer three layers away with a bare
    TypeError, with nothing pointing back at the record that caused it."""
    from autoresearch.errors import SchemaError
    from conftest import make_entry
    with pytest.raises(SchemaError, match="entry.sources"):
        make_entry(store, sources=["a plain string", {"key": "value"}])
    with pytest.raises(SchemaError, match="entry.supersedes"):
        make_entry(store, supersedes=[{"id": "Q0"}])
    with pytest.raises(SchemaError, match="entry.mechanisms"):
        make_entry(store, mechanisms=["ok", ""])


def test_all_reuses_the_parse_for_unchanged_files(store, monkeypatch):
    """`all()` runs ~n+k+6 times per coordinator iteration plus once per
    `next_id`; re-parsing every file each call is the cost the per-file
    signature cache exists to remove."""
    from autoresearch import entries as entries_mod
    make_entry(store, "Q1")
    make_entry(store, "Q2")
    assert [e.id for e in store.all()] == ["Q1", "Q2"]
    parses = []
    real_safe_load = entries_mod.yaml.safe_load

    def counting(text):
        parses.append(text)
        return real_safe_load(text)

    monkeypatch.setattr(entries_mod.yaml, "safe_load", counting)
    assert [e.id for e in store.all()] == ["Q1", "Q2"]
    assert parses == []  # unchanged files: nothing re-parsed


def test_all_picks_up_a_hand_edited_file(store, sandbox):
    """Entries are written by other processes too (`ar entry new` from
    native dispatch): a file changed outside the Store re-parses on the next
    read, because the (size, mtime_ns) signature is re-stat'ed every call."""
    make_entry(store, "Q1")
    assert [e.title for e in store.all()] == ["Q1 title"]
    path = sandbox.paths.entries / "Q1.yaml"
    path.write_text(path.read_text().replace("Q1 title", "hand-edited"))
    assert [e.title for e in store.all()] == ["hand-edited"]


def test_a_removed_file_leaves_no_ghost_row(store, sandbox):
    make_entry(store, "Q1")
    make_entry(store, "Q2")
    assert [e.id for e in store.all()] == ["Q1", "Q2"]
    (sandbox.paths.entries / "Q2.yaml").unlink()
    assert [e.id for e in store.all()] == ["Q1"]


def test_save_refreshes_the_cache(store):
    """A save re-stats the written file, so the next `all()` serves the saved
    content and never the pre-save row."""
    make_entry(store, "Q1")
    entry = store.load("Q1")
    entry.title = "rewritten"
    store.save(entry)
    assert [e.title for e in store.all()] == ["rewritten"]


def test_an_unparsable_file_raises_on_every_call_and_is_never_cached(store, sandbox):
    """A refusal path must not become a cache miss: the error is re-raised on
    every read until the file is fixed or removed, and the good rows beside it
    stay readable throughout."""
    from autoresearch.errors import SchemaError
    make_entry(store, "Q1")
    (sandbox.paths.entries / "Q2.yaml").write_text("{ not yaml: [")
    with pytest.raises(SchemaError, match="Q2.yaml"):
        store.all()
    with pytest.raises(SchemaError, match="Q2.yaml"):
        store.all()
    (sandbox.paths.entries / "Q2.yaml").unlink()
    assert [e.id for e in store.all()] == ["Q1"]


# -- evidence classes (pvfast-stwo-simd H10) ---------------------------------


def test_an_unknown_evidence_class_is_refused_at_the_record():
    with pytest.raises(SchemaError, match="evidence_class"):
        result(evidence_class="vibes")



def test_set_evidence_class_records_the_reclassification(store, sandbox):
    """The escape hatch is one writer with one typed field: the verdict is
    untouched, the reason is mandatory, and the change lands in history."""
    entry = make_entry(store, "Q1")
    entry.result = result()
    entry.status = "confirmed"
    store.save(entry)

    loaded = store.load("Q1")
    loaded.set_evidence_class("official", who="s", why="evaluator-owned numbers")
    store.save(loaded)

    reread = store.load("Q1")
    assert reread.result.evidence_class == "official"
    assert reread.result.verdict == "confirmed"
    event = reread.history[-1]
    assert event.kind == "evidence-class"
    # A reclassification records where it came from, and "unlabelled" is
    # a real starting state now that the flag has no default (QSB H87).
    assert "-> official" in event.detail
    assert "evaluator-owned" in event.detail


def test_set_evidence_class_refuses_without_a_result_or_a_reason(store):
    entry = make_entry(store, "Q1")
    with pytest.raises(TransitionError, match="no result"):
        entry.set_evidence_class("census", who="s", why="because")
    entry.result = result()
    with pytest.raises(TransitionError, match="reason"):
        entry.set_evidence_class("census", who="s", why="  ")
    with pytest.raises(TransitionError, match="not in"):
        entry.set_evidence_class("vibes", who="s", why="why not")


def test_scaffold_must_be_a_boolean():
    """This field decides whether a run row is a finding, so a value that
    merely reads as false is a finding the record silently reclassified."""
    with pytest.raises(SchemaError, match="scaffold"):
        Entry(id="Q1", track="research", title="t", scaffold="yes")


def _write_record(path, **over):
    """Another session's bytes, written without going through this Store --
    the way a second session in the same checkout writes."""
    record = {"id": "Q1", "track": "research", "title": "theirs",
              "status": "queued"}
    record.update(over)
    path.write_text(yaml.safe_dump(record, sort_keys=False))


def test_a_fresh_session_that_loads_an_entry_by_id_is_guarded(sandbox, store):
    """sig.golf H16: `save`'s optimistic-concurrency guard compares against a
    cache that only a save (or `all()`) filled, so a by-id verb in a fresh
    process -- which is `ar entry amend`, `close`, `claim`, `reprice`, `gates`
    -- had nothing to compare and wrote unguarded. Eight concurrent amends all
    reported success and two corrections were destroyed with no error."""
    from autoresearch.entries import _ENTRY_CACHE
    path = sandbox.paths.entries / "Q1.yaml"
    _write_record(path)
    _ENTRY_CACHE.clear()      # this process starts empty, as a fresh CLI does
    mine = store.load("Q1")   # the by-id read under test
    _write_record(path, title="theirs, later")
    mine.title = "mine"
    with pytest.raises(SchemaError, match="changed on disk"):
        store.save(mine)
    assert store.load("Q1").title == "theirs, later"


def test_two_writes_of_the_same_size_are_not_the_same_signature(sandbox, store):
    """sig.golf H16, second half: size+mtime cannot see two concurrent records
    of equal length written inside one filesystem timestamp granularity -- six
    writers, four events, two corrections gone. The digest is what tells those
    two records apart, so the refusal still fires."""
    import os

    from autoresearch.entries import _signature
    make_entry(store, "Q1", hypothesis="aaa")
    path = store.path("Q1")
    first = _signature(path)
    path.write_text(path.read_text().replace("aaa", "bbb"))
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, first[1]))   # same size, same mtime
    second = _signature(path)
    assert second[0] == first[0] and second[1] == first[1]
    assert second[2] != first[2]
    # and the guard sees it: a stale copy cannot overwrite the newer bytes
    stale = Entry(id="Q1", track="research", title="Q1 title", hypothesis="aaa")
    with pytest.raises(SchemaError, match="changed on disk"):
        store.save(stale)


def test_the_replace_happens_inside_the_write_lock(sandbox, store, monkeypatch):
    """sig.golf H16, third part: comparing a signature and replacing the file
    are two steps, so two writers could both find the file unchanged, both
    pass, and both replace it -- the loser's correction gone, with a success
    message on both sides. The compare and the replace must not interleave."""
    import os
    make_entry(store, "Q1", hypothesis="base")
    seen = {}
    real = os.replace

    def spy(src, dst):
        seen["held"] = (sandbox.paths.entries.parent
                         / ".locks" / "Q1.lock").exists()
        return real(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    store.save(Entry(id="Q1", track="research", title="Q1 title",
                     hypothesis="mine"))
    assert seen["held"] is True
    # and the lock is not left behind: a committed or stale lock would stall
    # the next writer on a machine that is not this one
    assert not (sandbox.paths.entries.parent / ".locks" / "Q1.lock").exists()


def test_a_missing_or_blank_evidence_class_reads_as_unlabelled():
    """A null from a merge must not take the store down (qsb 2026-09-27), and
    must not be stamped with a class it never earned (QSB H87)."""
    assert result(evidence_class=None).evidence_class is None
    assert result(evidence_class="   ").evidence_class is None


def test_a_present_but_wrong_evidence_class_is_still_refused():
    """The tolerance is for a MISSING key, not for a wrong one. If this stopped
    raising, a closure that claimed `official` provenance with none would load
    silently and the gate would be decorative."""
    for bad in ("bogus", "Census", "ledger,official", " census "):
        with pytest.raises(SchemaError, match="evidence_class"):
            result(evidence_class=bad)


def test_a_valid_evidence_class_passes_through_unchanged():
    """The default must not downgrade a closure that DID record its class."""
    for good in ("census", "ledger", "official"):
        assert result(evidence_class=good).evidence_class == good


def test_a_terminal_table_of_only_superseded_keeps_the_verdicts():
    """mldsa87: declaring `superseded` alone replaced the terminal set, so the
    track could no longer confirm or refute. A full table still replaces."""
    tuned = default_machine({"superseded": {"requires_evidence": False}})
    assert {"confirmed", "refuted", "superseded"} <= tuned.terminal_names
    assert tuned.status("superseded").requires_evidence is False
    harness = default_machine({"fixed": {"requires_evidence": True}})
    assert "confirmed" not in harness.terminal_names


def test_all_skips_an_entry_removed_between_listing_and_stat(store, monkeypatch):
    """#31 (QSB H323): a file another session removes after `glob()` listed it
    raised FileNotFoundError out of `all()`, and every store-reading verb died
    on a traceback."""
    import pathlib
    make_entry(store, "Q1")
    make_entry(store, "Q2")
    real_glob = pathlib.Path.glob

    def glob_then_vanish(self, pattern):
        listed = list(real_glob(self, pattern))
        store.path("Q1").unlink()
        return iter(listed)

    monkeypatch.setattr(pathlib.Path, "glob", glob_then_vanish)
    assert [e.id for e in store.all()] == ["Q2"]


def test_all_skips_an_entry_removed_between_stat_and_read(store, monkeypatch):
    """#31: the same window one step later -- the stat succeeded and the read
    found nothing."""
    import pathlib

    from autoresearch import entries as entries_mod
    make_entry(store, "Q1")
    make_entry(store, "Q2")
    entries_mod._ENTRY_CACHE.clear()
    real_read_bytes = pathlib.Path.read_bytes

    def vanish_on_read(self, *a, **kw):
        if self.name == "Q1.yaml":
            self.unlink()
        return real_read_bytes(self, *a, **kw)

    monkeypatch.setattr(pathlib.Path, "read_bytes", vanish_on_read)
    assert [e.id for e in store.all()] == ["Q2"]


def test_a_new_entry_never_overwrites_one_another_session_filed(sandbox, store):
    """#21: `entry new` computed the next id, checked it was free, then saved
    -- three steps. A second session filing the same number in between had
    its entry replaced by this one, with success printed on both sides.
    Creating is exclusive: a filing whose number was taken moves to the next
    free one, and the other session's record is left as it was."""
    make_entry(store, "Q1")
    entry = Entry(id=store.next_id("Q"), track="research", title="mine")
    _write_record(store.path("Q2"), id="Q2", title="theirs")
    path = store.create(entry, renumber=True)
    assert path.name == "Q3.yaml" and entry.id == "Q3"
    assert store.load("Q2").title == "theirs"
    assert store.load("Q3").title == "mine"


def test_a_named_new_entry_is_refused_when_its_id_is_taken(sandbox, store):
    """An id the caller chose (`ar entry new --id`) is not renumbered: it may
    already be cited, so a taken id is a loud refusal, not a quiet move."""
    _write_record(store.path("Q1"), title="theirs")
    with pytest.raises(SchemaError, match="already exists"):
        store.create(Entry(id="Q1", track="research", title="mine"))
    assert store.load("Q1").title == "theirs"


def _file_after_barrier(directory, barrier, out):
    from autoresearch.entries import Entry, Store
    store = Store(directory)
    entry = Entry(id=store.next_id("Q"), track="research", title="racer")
    barrier.wait()           # every filer has computed the same next id
    out.put(store.create(entry, renumber=True).name)


def test_concurrent_filers_each_get_their_own_entry(sandbox, store):
    """#21: two processes filing on one track at once. Every filer computes
    the same next id before any of them writes; each must still end up with
    an entry of its own."""
    import multiprocessing
    context = multiprocessing.get_context("spawn")
    count = 6
    barrier, out = context.Barrier(count), context.Queue()
    workers = [context.Process(target=_file_after_barrier,
                               args=(str(store.dir), barrier, out))
               for _ in range(count)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(60)
        assert worker.exitcode == 0
    names = sorted(out.get(timeout=5) for _ in range(count))
    assert names == sorted(f"Q{n}.yaml" for n in range(1, count + 1))
    assert len(list(store.dir.glob("Q*.yaml"))) == count
