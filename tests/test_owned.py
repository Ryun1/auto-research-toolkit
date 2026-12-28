"""One set of paths that no worker output, evidence import or relocation writes.

The loop, `ar external complete` and `ar evidence import` each kept a list of
their own, and the lists disagreed: with a findings lane wide enough, the
domain's config, its goal, a person's release of a suspect row, the attempts
ledger and the session records were all accepted as destinations.
"""
import pathlib
from types import SimpleNamespace

import pytest

from autoresearch import attempts, cli, external, owned
from autoresearch.budget import iteration_budget
from autoresearch.bundles import pack
from autoresearch.config import DomainConfig
from autoresearch.driver.brain import Reply, ScriptedBrain
from autoresearch.driver.loop import Coordinator, Iteration
from autoresearch.lanes import Lanes
from autoresearch.runs import RunRecord, validate_output_path
from autoresearch.workspaces import Pool
from conftest import append_measured, make_entry

#: What a route could write before the set was shared, in the domain `wide` makes.
NEWLY_OWNED = [
    "domain.toml",
    "docs/objective.yaml",                 # the goal file, as configured
    ".git",                                # a worktree's is a file
    ".git/hooks/pre-commit",
    ".ar/sessions/raven.json",
    ".ar/target.json",
    ".ar/benchmark-revision.json",
    "state/promotions/row.json",           # a person's release of a suspect row
    "state/attempts/x/record.json",
    "state/usage.jsonl",
    "state/challenge/snapshot.json",
    "bin/score",                           # [commands]
    "bin/probe-target",                    # the goal's target source
    "bin/brain.py",                        # [brain]
    "toytools.py",                         # [plugins], and a package in its place
    "toytools/__init__.py",
]

VERIFIED = {"reread": True, "claims_checked": ["the result"]}


@pytest.fixture
def wide(sandbox):
    """The toy domain with a lane over everything, a goal file elsewhere, a
    brain command and a plugin."""
    root = sandbox.paths.root
    (root / "goal.yaml").rename(root / "docs/objective.yaml")
    (root / "bin/brain.py").write_text("print('{}')\n")
    (root / "toytools.py").write_text("def register_cli(subparsers, config): pass\n")
    toml = root / "domain.toml"
    text = toml.read_text().replace('goal = "goal.yaml"', 'goal = "docs/objective.yaml"')
    text = text.replace(f'findings = "{sandbox.lanes.findings_pattern}"', 'findings = ".*"')
    toml.write_text('plugins = ["toytools"]\n' + text
                    + '\n[brain]\ndefault = ["python", "bin/brain.py"]\n')
    config = DomainConfig.load(root)
    assert config.lanes.findings_pattern == ".*"
    return config


def _craft(workspace, name):
    """The worker's file at `name`, unlike whatever the domain has there."""
    path = pathlib.Path(workspace) / name
    if path.parent.is_file():
        path.parent.unlink()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("crafted")


def _worker(field):
    def route(config, store, tmp_path, name):
        entry = make_entry(store, store.next_id("Q"), impact=1.0)

        class Brain:
            def ask(self, role, brief, *, workspace=None):
                memo = pathlib.Path(workspace) / "inbox/result.md"
                memo.parent.mkdir(exist_ok=True)
                memo.write_text("measured")
                _craft(workspace, name)
                row = RunRecord(id=f"row-{entry.id}", entry=entry.id,
                                session=f"it1-{entry.id}",
                                metrics={"ops": 30, "peak": 2},
                                provenance={"source": "worker"},
                                outputs=[name] if field == "outputs" else [])
                append_measured(config, pathlib.Path(workspace) / "data/runs/new.jsonl", row)
                return Reply(role=role, data={
                    "verdict": "confirmed", "runs": 1, "summary": "ops 30",
                    "memo": name if field == "memo" else "inbox/result.md",
                    "verification": VERIFIED})

        it = Iteration(n=1)
        with Pool(config, "owned-test") as pool:
            Coordinator(config, Brain()).dispatch(
                it, [SimpleNamespace(entry_id=entry.id, terms={})],
                iteration_budget(config), pool)
        return "\n".join(it.phases[0].detail)
    return route


def _external(field):
    def route(config, store, tmp_path, name):
        config.dispatch = "native"
        entry = make_entry(store, store.next_id("Q"))
        it = Iteration(n=1)
        coordinator = Coordinator(config, ScriptedBrain({}))
        with Pool(config, "coordinator") as pool:
            coordinator.dispatch(it, [SimpleNamespace(entry_id=entry.id, terms={})],
                                 iteration_budget(config), pool)
        identity = it.attempt_ids[0]
        workspace = pathlib.Path(attempts.load(config, identity)["workspace"])
        _craft(workspace, name)
        append_measured(config, workspace / "data/runs/new.jsonl", RunRecord(
            id=f"row-{entry.id}", entry=entry.id, session="coordinator",
            metrics={"ops": 30, "peak": 2}, provenance={"source": "worker"},
            outputs=[name] if field == "outputs" else []))
        try:
            external.complete(config, identity, "coordinator", {
                "verdict": "inconclusive", "runs": 1, "summary": "ops 30",
                "verification": VERIFIED,
                **({"memo": name} if field == "memo" else {})})
        except Exception as exc:
            return str(exc)
        return "completed"
    return route


def _evidence_import(config, store, tmp_path, name):
    source = tmp_path / "source"
    source.mkdir(exist_ok=True)
    (source / "proof.txt").write_text("proof")
    archive = tmp_path / "handoff.zip"
    if not archive.exists():
        pack(source, ["proof.txt"], archive)
    args = SimpleNamespace(domain=str(config.paths.root), session="s",
                           evidence_command="import", archive=str(archive), into=name)
    parser = cli.build_parser()
    func = parser.parse_args(["evidence", "import", str(archive), "--into", name]).func
    try:
        func(args)
    except Exception as exc:
        return str(exc)
    return "imported"


#: Every way a file somebody else named reaches the domain, as a function that
#: tries `name` and returns what was said about it.
ROUTES = {
    "worker output": _worker("outputs"),
    "worker memo": _worker("memo"),
    "external output": _external("outputs"),
    "external memo": _external("memo"),
    "evidence import": _evidence_import,
}


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("name", NEWLY_OWNED)
def test_no_route_writes_what_decides_a_run_a_row_or_an_approval(
        wide, tmp_path, route, name):
    from autoresearch.entries import Store
    target = wide.paths.root / name
    before = target.read_bytes() if target.is_file() else None

    said = ROUTES[route](wide, Store(wide.paths.entries), tmp_path, name)

    assert f"output overlaps coordinator state: '{name}" in said
    if before is not None:
        assert target.read_bytes() == before
    else:
        assert not target.is_file() or b"crafted" not in target.read_bytes()


@pytest.mark.parametrize("route", ROUTES)
def test_every_route_asks_the_shared_set(wide, tmp_path, monkeypatch, route):
    """A path only the shared set knows is refused, so a route that goes back
    to a list of its own fails here before the lists have drifted."""
    from autoresearch.entries import Store
    monkeypatch.setattr(owned, "paths", lambda config: (
        config.paths.root / "data/artifacts/marker",))
    said = ROUTES[route](wide, Store(wide.paths.entries), tmp_path,
                         "data/artifacts/marker/x")
    assert "overlaps coordinator state" in said
    assert not (wide.paths.root / "data/artifacts/marker").exists()


@pytest.mark.parametrize("name", [
    "inbox/result.md", "data/artifacts/dump.jsonl", "docs/notes.md",
    "state/mined-notes.txt", "bin/other", "toytools.md"])
def test_evidence_still_lands_everywhere_else(wide, name):
    assert validate_output_path(wide.paths.root, name, Lanes(".*"), owned.paths(wide))


def test_paths_configured_away_from_their_defaults_are_owned(sandbox):
    """`[state]` may move the workspaces, receipts and holdout out of `.ar/`,
    and the claims decide where the attempts and the usage ledger live."""
    root = sandbox.paths.root
    toml = root / "domain.toml"
    toml.write_text(toml.read_text().replace("[state]", (
        '[state]\nworkspaces = "pool"\nreceipts = "proof"\nholdout = "sealed"')).replace(
            '"state/claims"', '"coord/claims"').replace(
            '"state/entries"', '"record/entries"'))
    held = set(owned.paths(DomainConfig.load(root)))
    assert {root / name for name in (
        "pool", "proof", "sealed", ".ar", "coord/claims", "coord/attempts",
        "coord/usage.jsonl", "record/entries", "record/promotions",
        "record/.cache", "record/.locks")} <= held
