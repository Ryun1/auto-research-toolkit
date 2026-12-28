"""The stop decision reads one moment. Orient resolves the target when an
iteration starts and the decision is taken when it ends, often hours later; a
benchmark or a public record that moved in between set new rows against an old
target. A false goal-met ends a paid campaign, and a missed one pays for
another iteration, so both directions are pinned here, through `run_iteration`.
"""
import json

import pytest

from autoresearch import cli, epochs, evaluator
from autoresearch.budget import BUDGET, MET, RUNNING
from autoresearch.config import DomainConfig
from autoresearch.driver.brain import Role, ScriptedBrain
from autoresearch.driver.loop import Coordinator, read_history
from autoresearch.runs import RunRecord, append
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


def test_the_confirming_row_is_of_the_same_epoch_as_the_best(root):
    config = DomainConfig.load(root)
    config.goal.confirm_independently = True
    _row(config, 50.0, "v1", "old", session="a", entry="Q1")

    def during():
        (root / "rev").write_text("v2\n")
        _row(config, 60.0, "v2", "new", session="b", entry="Q2")
    it = _iterate(config, during)
    assert it.stop == RUNNING and "independent confirmation" in it.stop_detail


def test_a_holdout_run_the_benchmark_moved_under_is_no_win(root):
    """Its verdict belongs to the epoch it began in: filed under the new one,
    it would pass a config nobody checked there."""
    _script(root, "bin/holdout", """echo v2 > rev
echo '{"schema": "ar-run-1", "id": "h", "session": "holdout", "status": "ok",\
 "metrics": {"ops": 1.0, "peak": 1.0}, "provenance": {"host": "h"}}'""")
    toml = root / "domain.toml"
    toml.write_text(toml.read_text().replace(
        "[commands]\n", '[commands]\nholdout = "bin/holdout"\n'))
    config = DomainConfig.load(root)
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
