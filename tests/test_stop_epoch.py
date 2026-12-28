"""The stop decision reads one moment. Orient resolves the target when an
iteration starts and the decision is taken when it ends, often hours later; a
benchmark or a public record that moved in between set new rows against an old
target. A false goal-met ends a paid campaign, and a missed one pays for
another iteration, so both directions are pinned here, through `run_iteration`.
"""
import json
import pathlib
import signal
import subprocess
import sys
import time

import pytest

from autoresearch import board, budget, cli, epochs, evaluator, external, holdout, render
from autoresearch.budget import BUDGET, MET, RUNNING
from autoresearch.config import DomainConfig
from autoresearch.driver.brain import Role, ScriptedBrain
from autoresearch.driver.loop import UNDECIDED, Coordinator, read_history
from autoresearch.entries import Store
from autoresearch.runs import RunRecord, append
from autoresearch.target_store import TargetStore
from conftest import make_entry
from test_stop_gates import IDLE


@pytest.fixture
def root(sandbox):
    """A benchmark at revision v1 (`rev`) whose target is whatever `answer`
    holds; the probe fails while there is no answer."""
    root = sandbox.paths.root
    toml = root / "domain.toml"
    toml.write_text(toml.read_text().replace(
        "[commands]\n", '[commands]\nbenchmark_revision = "bin/revision"\n'))
    _script(root, "bin/revision", "cat rev")
    _script(root, "bin/probe-target", "echo x >> bin/probes\ncat answer")
    (root / "rev").write_text("v1\n")
    (root / "answer").write_text("100\n")
    epochs._REVISIONS.clear()
    yield root
    epochs._REVISIONS.clear()


def _script(root, name, body):
    path = root / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


def _row(config, ops, revision="v1", run_id="r1", session="s", entry="Q1"):
    append(config.paths.runs / f"{session}.jsonl", RunRecord(
        id=run_id, metrics={"ops": ops, "peak": 1.0}, session=session, entry=entry,
        provenance={"host": "local", "evaluator_sha": evaluator.identity(config),
                    "benchmark_revision": revision}))


def _iterate(config, during=lambda: None, probe=True):
    """One iteration; `during` runs inside it, after orient, an hour long as
    far as the 60 s revision memo is concerned."""
    def generate(_brief):
        during()
        epochs._REVISIONS.clear()
        return []
    config.coordinator["generators_per_iteration"] = 1
    loop = Coordinator(config, ScriptedBrain({**IDLE, Role.GENERATOR: generate}),
                       probe_target=cli._make_probe(config) if probe else None)
    it = loop.run_iteration(1)
    recorded = json.loads((config.paths.iterations / "0001.json").read_text())
    assert (recorded["stop"], recorded["target"]) == (it.stop, it.target)
    assert read_history(config.paths.iterations)[0].stop_detail == it.stop_detail
    return it


def _with_holdout(root, body, table=""):
    _script(root, "bin/holdout", body + """
echo '{"schema": "ar-run-1", "id": "h", "session": "holdout", "status": "ok",\
 "metrics": {"ops": 1.0, "peak": 1.0}, "provenance": {"host": "h"}}'""")
    toml = root / "domain.toml"
    toml.write_text(toml.read_text().replace(
        "[commands]\n", '[commands]\nholdout = "bin/holdout"\n') + table)
    return DomainConfig.load(root)


def _oriented(it):
    return next(line for line in it.phases[0].detail if line.startswith("target="))


# -- the benchmark moves during the iteration ------------------------------------

def test_new_epoch_rows_are_not_met_against_the_old_epochs_target(root):
    config = DomainConfig.load(root)

    def during():
        (root / "rev").write_text("v2\n")
        (root / "answer").write_text("7\n")
        _row(config, 50.0, "v2")
    it = _iterate(config, during)
    assert it.stop == RUNNING and it.objective == 50.0
    assert it.target == 7.0 and _oriented(it) == "target=100.0"
    assert "7.0" in it.stop_detail and "100.0" in it.stop_detail


def test_a_win_against_the_new_epochs_target_is_not_missed(root):
    (root / "answer").write_text("7\n")
    config = DomainConfig.load(root)

    def during():
        (root / "rev").write_text("v2\n")
        (root / "answer").write_text("100\n")
        _row(config, 50.0, "v2")
    it = _iterate(config, during)
    assert it.stop == MET and it.target == 100.0


# -- the public record moves within one epoch ------------------------------------

@pytest.mark.parametrize("before, after, stop", [(100, 7, RUNNING), (7, 100, MET)])
def test_a_target_that_moved_within_the_epoch_is_read_again(root, before, after, stop):
    (root / "answer").write_text(f"{before}\n")
    config = DomainConfig.load(root)
    config.goal.target.refresh_seconds = 0.0
    _row(config, 50.0)
    it = _iterate(config, lambda: (root / "answer").write_text(f"{after}\n"))
    assert it.stop == stop and it.target == after
    assert _oriented(it) == f"target={before}.0"


def test_refresh_seconds_still_governs_the_probe(root):
    config = DomainConfig.load(root)
    it = _iterate(config, lambda: (root / "answer").write_text("7\n"))
    assert it.target == 100.0 and it.stop_detail == ""
    assert (root / "bin/probes").read_text() == "x\n"


# -- the second reading fails ----------------------------------------------------

def test_a_failed_probe_in_the_same_epoch_keeps_orients_target(root):
    config = DomainConfig.load(root)
    config.goal.target.refresh_seconds = 0.0
    _row(config, 50.0)
    it = _iterate(config, (root / "answer").unlink)
    assert it.stop == MET and it.target == 100.0
    assert "target probe failed" in it.stop_detail


def test_a_failed_probe_in_a_new_epoch_leaves_no_target(root):
    config = DomainConfig.load(root)

    def during():
        (root / "rev").write_text("v2\n")
        (root / "answer").unlink()
        _row(config, 50.0, "v2")
    it = _iterate(config, during)
    assert it.stop == RUNNING and it.target is None
    assert "target probe failed" in it.stop_detail and "100.0" in it.stop_detail


def test_a_failed_probe_falls_back_to_a_newer_stored_reading(root):
    """`ar board` read 7 after orient read 100, and both are past
    `refresh_seconds` when the probe fails."""
    config = DomainConfig.load(root)
    config.goal.target.refresh_seconds = 0.0
    _row(config, 50.0)

    def during():
        (root / "answer").write_text("7\n")
        other = DomainConfig.load(root)
        other.goal.target.refresh_seconds = 0.0
        assert cli._probe_target(other) == 7.0
        (root / "answer").unlink()
    it = _iterate(config, during)
    assert it.stop == RUNNING and it.target == 7.0
    assert "target probe failed" in it.stop_detail and "stands: 7.0" in it.stop_detail


def _store_old(root, value="100", days=60):
    """What `ar board` stored that long ago, in the epoch that holds now."""
    (root / "answer").write_text(f"{value}\n")
    assert cli._probe_target(DomainConfig.load(root)) == float(value)
    path = root / ".ar/target.json"
    stored = json.loads(path.read_text())
    path.write_text(json.dumps({**stored, "at": time.time() - days * 86400}))


def test_an_old_stored_reading_does_not_stand_for_a_probe_that_never_answered(root):
    _store_old(root)
    (root / "answer").unlink()
    config = DomainConfig.load(root)
    _row(config, 50.0)
    it = _iterate(config)
    assert it.stop == RUNNING and it.target is None
    assert "target probe failed" in it.stop_detail


def test_an_old_stored_reading_does_not_stand_in_an_epoch_orient_did_not_read(root):
    """Orient read 7 under v2; the benchmark went back to v1, last read 60 days
    ago."""
    _store_old(root)
    old = (root / ".ar/target.json").read_text()
    (root / "rev").write_text("v2\n")
    (root / "answer").write_text("7\n")
    epochs._REVISIONS.clear()
    config = DomainConfig.load(root)
    _row(config, 50.0)

    def during():
        (root / "rev").write_text("v1\n")
        (root / "answer").unlink()
        (root / ".ar/target.json").write_text(old)
    it = _iterate(config, during)
    assert _oriented(it) == "target=7.0"
    assert it.stop == RUNNING and it.target is None and it.objective == 50.0


def test_an_earlier_iterations_reading_does_not_stand_either(root):
    """The coordinator itself read 100, an iteration ago; the probe has failed
    ever since and nothing was stored."""
    config = DomainConfig.load(root)
    config.goal.target.refresh_seconds = 0.0
    loop = Coordinator(config, ScriptedBrain(IDLE), probe_target=cli._make_probe(config))
    assert loop.run_iteration(1).target == 100.0
    (root / ".ar/target.json").write_text("")
    (root / "answer").unlink()
    _row(config, 50.0)
    it = loop.run_iteration(2)
    assert it.stop == RUNNING and it.target is None


def test_orients_own_reading_may_be_older_than_the_iteration(root):
    """Orient took it from the store, inside `refresh_seconds`."""
    assert cli._probe_target(DomainConfig.load(root)) == 100.0
    config = DomainConfig.load(root)
    _row(config, 50.0)

    def during():
        (root / "answer").unlink()
        config.goal.target.refresh_seconds = 0.0
    it = _iterate(config, during)
    assert it.stop == MET and it.target == 100.0


def test_a_reading_of_another_epoch_is_no_fallback(root):
    """The stored reading is v2's; the benchmark went back to v1, orient's."""
    config = DomainConfig.load(root)
    _row(config, 50.0)

    def during():
        (root / "rev").write_text("v2\n")
        (root / "answer").write_text("7\n")
        epochs._REVISIONS.clear()
        assert cli._probe_target(DomainConfig.load(root)) == 7.0
        (root / "rev").write_text("v1\n")
        (root / "answer").unlink()
        config.goal.target.refresh_seconds = 0.0
    it = _iterate(config, during)
    assert it.stop == MET and it.target == 100.0


def test_a_retried_decision_keeps_the_reading_its_first_attempt_took(root, monkeypatch):
    """The probe answers 7 once, the epoch check after it fails, and the probe
    fails the second time. Nothing could be stored, as in a read-only `.ar/`."""
    monkeypatch.setattr(TargetStore, "save", lambda self, reading: None)
    config = DomainConfig.load(root)
    config.goal.target.refresh_seconds = 0.0
    _row(config, 50.0)

    def during():
        _script(root, "bin/probe-target",
                "echo x >> pn\n[ $(wc -l < pn) -gt 1 ] && exit 1\necho 7")
        _script(root, "bin/revision",
                "if [ -f pn ] && [ ! -f once ]; then touch once; exit 1; fi\ncat rev")
    it = _iterate(config, during)
    assert it.stop == RUNNING and it.target == 7.0


def test_without_a_target_the_holdout_is_not_consulted(root):
    """Nothing passes against no target, so an `on_promotion` peek would only
    use up `max_consults` and file a failure."""
    config = _with_holdout(root, ":", "\n[holdout]\non_promotion = true\nmax_consults = 1\n")

    def during():
        (root / "rev").write_text("v2\n")
        (root / "answer").unlink()
        _row(config, 50.0, "v2")
    it = _iterate(config, during)
    assert it.stop == RUNNING and it.target is None and it.objective == 50.0
    assert holdout.consults(config) == 0


def test_a_target_that_is_not_a_number_has_not_moved(root):
    (root / "answer").write_text("nan\n")
    config = DomainConfig.load(root)
    it = Coordinator(config, ScriptedBrain(IDLE),
                     probe_target=cli._make_probe(config)).run_iteration(1)
    assert it.stop == RUNNING and it.stop_detail == ""


def test_an_epoch_that_cannot_be_read_is_no_goal_met(root):
    """Every other read falls back to the last known revision (#46); a win is
    not declared on one."""
    config = DomainConfig.load(root)
    _row(config, 50.0)
    it = _iterate(config, (root / "rev").unlink)
    assert it.stop == RUNNING and it.target is None and it.objective == 50.0
    assert "epoch cannot be read" in it.stop_detail


def test_with_no_last_known_revision_the_iteration_is_still_recorded(root, monkeypatch):
    config = DomainConfig.load(root)
    _row(config, 50.0)

    def during():
        (root / "rev").unlink()
        (root / ".ar/benchmark-revision.json").unlink()
    for name in ("curate", "distil", "qc"):     # each reads the epoch itself
        monkeypatch.setattr(Coordinator, name, lambda self, it, budget: None)
    it = _iterate(config, during)
    assert it.stop == RUNNING and it.target is None and it.objective is None
    assert "epoch cannot be read" in it.stop_detail


def test_the_other_exits_still_fire_without_a_target(root):
    config = DomainConfig.load(root)
    config.budgets["domain_max_runs"] = 1
    _row(config, 50.0)
    it = _iterate(config, (root / "rev").unlink)
    assert it.stop == BUDGET and "epoch cannot be read" in it.stop_detail


# -- the benchmark moves while the decision is being read ------------------------

def test_a_move_between_two_reads_of_the_decision_is_seen(root):
    """v1's row against the target the probe read just after the move. The
    revision memo still says v1, so only a fresh reading can tell."""
    (root / "answer").write_text("7\n")
    config = DomainConfig.load(root)
    config.goal.target.refresh_seconds = 0.0
    _row(config, 50.0)
    it = _iterate(config, lambda: _script(
        root, "bin/probe-target", "echo v2 > rev\necho 100"))
    assert it.stop == RUNNING
    assert it.target == 100.0 and it.objective is None, "v2 has no rows yet"


def test_an_epoch_that_never_holds_still_gives_no_goal_met(root):
    config = DomainConfig.load(root)
    _row(config, 50.0)
    it = _iterate(config, lambda: _script(
        root, "bin/revision", "echo x >> n\nwc -l < n"))
    assert it.stop == RUNNING and it.target is None
    assert "epoch moved" in it.stop_detail


def test_the_confirming_row_is_of_the_same_epoch_as_the_best(root, monkeypatch):
    """v1's best, confirmed by v2's only row, when the benchmark moves after
    the best is read and before the confirming rows are."""
    config = DomainConfig.load(root)
    config.goal.confirm_independently = True
    _row(config, 50.0, "v1", "old", session="a", entry="Q1")
    _row(config, 60.0, "v2", "new", session="b", entry="Q2")
    gates = Coordinator._unmet_required_gates

    def moved(self, best):
        (root / "rev").write_text("v2\n")
        epochs._REVISIONS.clear()
        return gates(self, best)
    monkeypatch.setattr(Coordinator, "_unmet_required_gates", moved)
    it = _iterate(config)
    assert it.stop == RUNNING and it.objective == 60.0
    assert "independent confirmation" in it.stop_detail


def test_a_holdout_run_the_benchmark_moved_under_is_no_win(root):
    """Its verdict belongs to the epoch it began in: filed under the new one,
    it would pass a config nobody checked there."""
    config = _with_holdout(root, "echo v2 > rev")
    _row(config, 50.0)
    it = _iterate(config)
    assert it.stop == RUNNING and it.objective is None
    [consult] = [json.loads(line) for line in
                 (config.paths.holdout / "consults.jsonl").read_text().splitlines()]
    assert consult["passed"] is True and consult["epoch"][1] == "v1"


# -- what does not change --------------------------------------------------------

def test_a_fixed_target_keeps_the_last_known_revision(root):
    """A number in goal.yaml belongs to no epoch, so a flaky revision command
    does not take its goal-met away (#46)."""
    goal = root / "goal.yaml"
    text = goal.read_text().replace(
        "  target:\n    source: bin/probe-target\n    moving: true\n"
        "    refresh_seconds: 300\n", "  target: {value: 100}\n")
    assert "value: 100" in text
    goal.write_text(text)
    config = DomainConfig.load(root)
    _row(config, 50.0)
    it = _iterate(config, (root / "rev").unlink)
    assert it.stop == MET and it.target == 100.0


def test_a_loop_without_a_probe_records_no_target_and_says_nothing_new(root):
    config = DomainConfig.load(root)
    _row(config, 50.0)
    it = _iterate(config, probe=False)
    assert (it.stop, it.stop_detail, it.target) == (RUNNING, "", None)


# -- the record is written before the decision -----------------------------------

INTERRUPTED = """
import signal, sys
sys.path.insert(0, sys.argv[1])
signal.signal(signal.SIGINT, signal.default_int_handler)  # a background shell ignores it
from autoresearch import cli
from autoresearch.config import DomainConfig
from autoresearch.driver.brain import Reply, ScriptedBrain
from autoresearch.driver.loop import Coordinator
from test_stop_gates import IDLE

class Paid(ScriptedBrain):
    def ask(self, role, brief, **kwargs):
        reply = super().ask(role, brief, **kwargs)
        return Reply(role, reply.data, cost_usd=0.5)

config = DomainConfig.load(sys.argv[2])
config.goal.target.refresh_seconds = 0.0
Coordinator(config, Paid(IDLE), probe_target=cli._make_probe(config)).run_iteration(1)
"""


def test_an_interrupted_final_probe_does_not_lose_the_iteration(root):
    """The probe has no timeout. A person stops one that hangs, and the spend
    of the finished work is rebuilt from this record and nothing else."""
    _script(root, "bin/probe-target",
            "[ -f asked ] && { touch hanging; exec sleep 60; }\ntouch asked\necho 100")
    process = subprocess.Popen(
        [sys.executable, "-c", INTERRUPTED, str(pathlib.Path(__file__).parent), str(root)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 90
        while not (root / "hanging").exists():
            assert process.poll() is None, process.communicate()[1]
            assert time.monotonic() < deadline
            time.sleep(0.05)
        process.send_signal(signal.SIGINT)
        _, err = process.communicate(timeout=30)
    finally:
        process.kill()
    assert "KeyboardInterrupt" in err

    record = json.loads((root / "state/iterations/0001.json").read_text())
    assert (record["stop"], record["stop_detail"]) == (RUNNING, UNDECIDED)
    assert record["finished"] and record["cost_usd"] > 0
    # Every reader takes it, and the next loop goes on from it.
    config = DomainConfig.load(root)
    assert budget.recorded_usage(config)["money"] == record["cost_usd"]
    assert UNDECIDED in render.board_document(board.snapshot(config, target=100.0))
    loop = Coordinator(config, ScriptedBrain(IDLE))
    assert loop.domain_budget["money"].spent == record["cost_usd"]
    assert [it.n for it in loop.run(1)] == [2]
    assert budget.recorded_usage(config)["money"] == record["cost_usd"]


def test_an_error_in_the_decision_does_not_lose_the_iteration(root, monkeypatch):
    config = DomainConfig.load(root)

    def broken(*args, **kwargs):
        raise RuntimeError("the decision broke")
    monkeypatch.setattr(budget, "should_stop", broken)
    with pytest.raises(RuntimeError, match="decision broke"):
        _iterate(config)
    [it] = read_history(config.paths.iterations)
    assert (it.n, it.stop, it.stop_detail) == (1, RUNNING, UNDECIDED)


# -- a native handoff takes no decision -------------------------------------------

def _handoff(root):
    config = DomainConfig.load(root)
    config.dispatch = "native"
    config.goal.target.refresh_seconds = 0.0
    make_entry(Store(config.paths.entries), "Q1")
    return config


def test_a_handoff_runs_nothing_for_a_decision_nobody_uses(root):
    """One write, orient's target and objective, and after orient neither the
    probe, the revision command nor the holdout."""
    _with_holdout(root, "echo x >> consulted", "\n[holdout]\non_promotion = true\n")
    config = _handoff(root)
    _row(config, 50.0)

    def during():
        _script(root, "bin/revision", "echo x >> revisions\ncat rev")
    writes = []
    record = Coordinator._record
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Coordinator, "_record",
                      lambda self, it: (writes.append(it.stop), record(self, it)))
        it = _iterate(config, during)
    assert writes == ["native-handoff"]
    assert it.stop_detail == ("1 assignment(s) outstanding: settle with `ar external "
                              "complete`, then run `ar loop` again")
    assert (it.target, it.objective) == (100.0, 50.0) and it.finished
    assert (root / "bin/probes").read_text() == "x\n"
    assert not (root / "consulted").exists() and not (root / "revisions").exists()


def test_a_handoff_cancelled_at_once_still_ends_the_loop(root):
    """The reservation stays charged, and only a new loop's meters know it. One
    that carried on after the settlement ran past `domain_max_runs`."""
    config = _handoff(root)
    config.budgets["domain_max_runs"] = 1
    record = Coordinator._record

    def then_cancel(self, it):
        record(self, it)
        if not cancelled:
            cancelled.append(it.attempt_ids[0])
            external.cancel(config, it.attempt_ids[0], "coordinator", "abandoned",
                            confirm_inactive=True)
    cancelled = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Coordinator, "_record", then_cancel)
        [it] = Coordinator(config, ScriptedBrain(IDLE),
                           probe_target=cli._make_probe(config)).run(4)
    assert it.stop == "native-handoff"
    [recorded] = read_history(config.paths.iterations)
    assert recorded.verdicts == {"Q1": "cancelled"}
    assert recorded.stop_detail.startswith("every assignment settled")

    [again] = Coordinator(config, ScriptedBrain(IDLE),
                          probe_target=cli._make_probe(config)).run(4)
    assert again.n == 2 and again.stop == BUDGET and not again.attempt_ids
