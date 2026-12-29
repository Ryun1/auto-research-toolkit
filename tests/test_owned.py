"""One set of paths that no worker output, evidence import or relocation writes.

The loop, `ar external complete` and `ar evidence import` each kept a list of
their own, and the lists disagreed: with a findings lane wide enough, the
domain's config, its goal, a person's release of a suspect row, the attempts
ledger and the session records were all accepted as destinations.
"""
import pathlib
from types import SimpleNamespace

import pytest

from autoresearch import attempts, cli, evaluator, external, holdout, owned
from autoresearch.budget import iteration_budget
from autoresearch.bundles import pack
from autoresearch.config import DomainConfig
from autoresearch.driver.brain import Reply, ScriptedBrain
from autoresearch.driver.loop import Coordinator, Iteration
from autoresearch.errors import SchemaError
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
    "bin/argparse.py",                     # imported by a script beside it
    "jobs/nightly",                        # [commands], behind an interpreter
    "jobs/target.py",                      # the goal's target source
    "jobs/reply.py",                       # [brain], behind an interpreter
    "sealed/answers.json",                 # [holdout] files
    "docs/log/Hypothesis Queue.md",        # a view the next render overwrites
    "docs/log/Hypothesis Graph.md",
    "docs/skills/a-skill/SKILL.md",        # agents load it as instructions
    "domains/a/domain.toml",               # a member domain, and its record
    "domains/a/state/entries/Q1.yaml",
    "domains/broken/state/entries/Q1.yaml",
    "toytools.py",                         # [plugins], and a package in its place
    "toytools/__init__.py",
]

VERIFIED = {"reread": True, "claims_checked": ["the result"]}


@pytest.fixture
def wide(sandbox):
    """The toy domain with a lane over everything, a goal file elsewhere, two
    members of which one does not parse, a plugin, and commands naming scripts
    nobody has written yet: a file that exists is never replaced, so the missing
    ones are what a worker could supply."""
    root = sandbox.paths.root
    goal = (root / "goal.yaml").read_text()
    (root / "goal.yaml").unlink()
    (root / "docs/objective.yaml").write_text(
        goal.replace("source: bin/probe-target", "source: python jobs/target.py"))
    (root / "lib").mkdir()
    (root / "lib/weights.json").write_text("{}")
    for member, body in (("a", (root / "domain.toml").read_text()), ("broken", "[[[")):
        (root / "domains" / member).mkdir(parents=True)
        (root / "domains" / member / "domain.toml").write_text(body)
    (root / "toytools.py").write_text("def register_cli(subparsers, config): pass\n")
    toml = root / "domain.toml"
    text = toml.read_text().replace('goal = "goal.yaml"', 'goal = "docs/objective.yaml"')
    text = text.replace(f'findings = "{sandbox.lanes.findings_pattern}"', 'findings = ".*"')
    text = text.replace('[commands]\n', (
        '[commands]\nnightly = "env python -u jobs/nightly --out data/new"\n'
        'holdout = "bin/score"\n'))
    toml.write_text('plugins = ["toytools"]\n' + text + """
[brain]
default = [".venv/bin/python", "jobs/reply.py", "{role}"]

[evaluator]
files = ["bin/measure", "lib/weights.json"]
kits = ["cairo"]

[holdout]
files = ["sealed/answers.json"]

[domains]
members = ["domains/*"]
""")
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


def test_the_set_is_the_whole_record_and_everything_that_scores(wide):
    """Named one by one, so a part that leaves the set is noticed. A worker that
    edits the evaluator or a kit loses its slot before anything is retained, so
    no route above can show that an import or a relocation may not either."""
    root, held = wide.paths.root, set(owned.paths(wide))
    assert {root / name for name in (
        "domain.toml", "docs/objective.yaml", ".git", ".ar", ".ar/workspaces",
        ".ar/receipts", ".ar/holdout", "state/entries", "state/claims",
        "state/iterations", "state/promotions", "state/attempts", "state/.cache",
        "state/.locks", "state/usage.jsonl", "state/challenge", "data/runs",
        "bin", "bin/measure", "bin/cairokit.py", "lib/weights.json",
        "sealed/answers.json", "inbox/INDEX.md", "toytools", "toytools.py",
        "docs/skills",
    )} <= held
    assert {root / name for name in (*evaluator.files(wide), *holdout.files(wide))} <= held


@pytest.mark.parametrize("name", ["lib/weights.json", "bin/cairokit.py"])
def test_an_import_never_lands_on_what_scores_a_run(wide, store, tmp_path, name):
    assert "overlaps coordinator state" in _evidence_import(wide, store, tmp_path, name)


def test_the_skills_directory_is_owned_wherever_it_is_configured(sandbox):
    """Absent, moved, or so wide that owning it would close the inbox."""
    root = sandbox.paths.root
    for folder, is_owned in (("docs/skills", True), ("learned/skills", True),
                             (".", False), ("inbox", False)):
        sandbox.skills.dir = folder
        held = owned.paths(sandbox)
        assert (root / folder in held) is is_owned
        assert validate_output_path(root, "inbox/result.md", Lanes(".*"), held)


EVIDENCE = ("inbox/result.md", "data/artifacts/dump.jsonl")


def _open_with(root, edit):
    """The owned set of the domain at `root` with its config edited; both
    places evidence goes must still take a file."""
    toml = root / "domain.toml"
    text = toml.read_text()
    assert edit(text) != text
    toml.write_text(edit(text))
    config = DomainConfig.load(root)
    held = owned.paths(config)
    for name in EVIDENCE:
        assert validate_output_path(root, name, Lanes(".*"), held)
    # The record is owned whatever the setting did, and so are the other views.
    assert {root / name for name in (
        "state/entries", "state/claims", "data/runs", "inbox/INDEX.md",
        "docs/log/Hypothesis Queue.md")} <= set(held)
    return held


@pytest.mark.parametrize("view", [
    "", ".", "inbox", "INBOX", "./inbox/", "data", "data/artifacts", "DATA/Artifacts",
    "docs/../inbox", "..", "to-inbox", "to-inbox/../data"])
def test_a_view_never_closes_where_evidence_goes(sandbox, view):
    """`view = ""` is the domain root: every memo and artifact was refused."""
    root = sandbox.paths.root
    (root / "to-inbox").symlink_to("inbox")
    _open_with(root, lambda text: text.replace(
        'view   = "docs/log/Harness Debt.md"', f'view = "{view}"'))


@pytest.mark.parametrize("folder", ["INBOX", "Data", "to-inbox", "data/artifacts"])
def test_a_skills_directory_never_closes_where_evidence_goes(sandbox, folder):
    root = sandbox.paths.root
    (root / "to-inbox").symlink_to("inbox")
    _open_with(root, lambda text: text.replace(
        'dir       = "docs/skills"', f'dir = "{folder}"'))


@pytest.mark.parametrize("command", [
    "python data/artifacts", "python DATA/artifacts", "python DATA/gen.py"])
def test_a_script_argument_never_closes_where_evidence_goes(sandbox, command):
    """`data/artifacts` does not exist until something lands there, and a
    missing name where the script goes is taken for the script."""
    root = sandbox.paths.root
    (root / "data").mkdir(exist_ok=True)
    (root / "data/gen.py").write_text("")
    assert not (root / "data/artifacts").exists()
    _open_with(root, lambda text: text.replace(
        "[commands]\n", f'[commands]\ngen = "{command}"\n'))


def test_members_that_cannot_be_read_never_close_where_evidence_goes(
        sandbox, monkeypatch):
    """`members = ["*"]` matches the inbox itself, and beside a directory the
    disk will not open the whole match was kept."""
    def refused(*args, **kwargs):
        raise PermissionError("no")
    root = sandbox.paths.root
    (root / "data/artifacts").mkdir(parents=True)
    (root / "other").mkdir()
    monkeypatch.setattr(owned.members, "_expand", refused)
    sandbox.members = ["*"]
    held = owned.paths(sandbox)
    assert root / "other" in held
    for name in EVIDENCE:
        assert validate_output_path(root, name, Lanes(".*"), held)


def test_what_lies_inside_the_inbox_is_still_owned(sandbox):
    root = sandbox.paths.root
    held = _open_with(root, lambda text: text.replace(
        'view   = "docs/log/Harness Debt.md"', 'view = "inbox/debt.md"'))
    with pytest.raises(SchemaError, match="overlaps coordinator state"):
        validate_output_path(root, "inbox/debt.md", Lanes(".*"), held)


@pytest.mark.parametrize("folder", ["data", "data/artifacts", "inbox"])
@pytest.mark.parametrize("table", ["evaluator", "holdout"])
def test_what_scores_a_run_is_owned_whatever_it_holds(sandbox, table, folder):
    """A list that says `data` means it: evidence there could move a score, or
    show a slot the holdout."""
    root = sandbox.paths.root
    toml = root / "domain.toml"
    toml.write_text(toml.read_text().replace(
        "[commands]\n", '[commands]\nholdout = "bin/score"\n')
        + f'\n[{table}]\nfiles = ["{folder}"]\n')
    held = owned.paths(DomainConfig.load(root))
    assert root / folder in held
    with pytest.raises(SchemaError, match="overlaps coordinator state"):
        validate_output_path(root, f"{folder}/new.md", Lanes(".*"), held)


def test_the_records_own_directories_are_owned_wherever_they_lie(sandbox):
    """A setting is dropped, never the record: a domain that keeps its entries
    in the inbox may not have them written by a worker."""
    root = sandbox.paths.root
    toml = root / "domain.toml"
    toml.write_text(toml.read_text().replace('"state/entries"', '"inbox"'))
    assert root / "inbox" in owned.paths(DomainConfig.load(root))


def test_the_librarian_and_a_person_still_write_skills(sandbox, store):
    """The distil phase and `ar skill distil` write through `skills.write`, which
    checks the skill against the record; a person edits the file. None of them
    is a file somebody else named."""
    from conftest import close
    close(sandbox, store, make_entry(store, "Q1"))
    data = {"write": [{"name": "a-skill", "cites": ["Q1"],
                        "description": "Use when a claim about Q1 might apply.",
                        "body": "# One claim\n\nIt held [Q1].\n"}]}
    brain = ScriptedBrain({"librarian": lambda brief: data})
    phase = Coordinator(sandbox, brain).distil(
        Iteration(n=1), iteration_budget(sandbox), force=True)
    path = sandbox.paths.root / "docs/skills/a-skill/SKILL.md"
    assert path.is_file(), phase.detail
    path.write_text(path.read_text().replace("It held", "It still held"))
    ar = ["--domain", str(sandbox.paths.root), "--session", "s", "skill"]
    assert cli.main([*ar, "check"]) == 0
    assert cli.main([*ar, "link"]) == 0
    assert (sandbox.paths.root / ".claude/skills/a-skill/SKILL.md").is_file()


@pytest.mark.parametrize("command,scripts", [
    ("bin/measure", ["bin/measure"]),
    ("python bin/new.py", ["bin/new.py"]),
    ("python -u bin/new", ["bin/new"]),
    ("env python bin/new", ["bin/new"]),
    ("uv run python bin/new", ["bin/new"]),
    (".venv/bin/python bin/new", [".venv/bin/python", "bin/new"]),
    ("python new.py", ["new.py"]),
    ("bin/measure --out data/runs", ["bin/measure"]),            # exists
    ("bin/measure --out data/new", ["bin/measure"]),             # does not
    ("bin/measure data/new", ["bin/measure"]),
    ("python -m pkg --out data/new", []),
    ("bin/measure data/new/ . .. ../x /abs/x.py", ["bin/measure"]),
    ("bin/measure " + "x/" * 3000 + "y.py", ["bin/measure"]),    # too long to look up
    ("bin/measure a\0b.py", ["bin/measure"]),
])
def test_a_command_names_its_script_and_no_directory(sandbox, command, scripts):
    assert owned._scripts(sandbox.paths.root, command.split()) == scripts


@pytest.mark.parametrize("script,evidence", [
    ("data/gen.py", "data/artifacts/x"), ("inbox/gen.py", "inbox/x.md"),
    ("docs/gen.py", "docs/notes.md"), ("tables/ref.json", "tables/x"),
    ("gen.py", "other.md")])
def test_a_script_kept_among_evidence_does_not_close_the_directory(
        sandbox, script, evidence):
    root = sandbox.paths.root
    (root / script).parent.mkdir(exist_ok=True)
    (root / script).write_text("{}")
    sandbox.commands["gen"] = f"python {script}"
    held = owned.paths(sandbox)
    assert root / script in held
    assert validate_output_path(root, evidence, Lanes(".*"), held)


def test_the_set_is_built_from_any_config_that_loads(sandbox):
    """`ar validate` names these mistakes. A harvest must not die of them, nor
    drop the rest of the set."""
    root = sandbox.paths.root
    toml = root / "domain.toml"
    text = toml.read_text()
    toml.write_text(text.replace('"bin/score"', "3").replace(
        '"bin/measure"', f'"{"x/" * 3000}y"').replace(
        'view   = "docs/log/Harness Debt.md"', "view = 3"))
    held = owned.paths(DomainConfig.load(root))
    assert {root / "state/entries", root / "bin/probe-target"} <= set(held)
    with pytest.raises(SchemaError, match="overlaps coordinator state"):
        validate_output_path(root, "state/entries/Q1.yaml", Lanes(".*"), held)


def test_a_member_the_disk_will_not_open_is_still_owned(wide, monkeypatch):
    def refused(*args, **kwargs):
        raise PermissionError("no")
    monkeypatch.setattr(owned.members, "_expand", refused)
    assert wide.paths.root / "domains/a" in owned.paths(wide)


def test_a_member_still_retains_its_own_evidence(wide):
    """What the umbrella may not write, the member itself may."""
    (wide.paths.root / "domains/a/goal.yaml").write_text(
        (wide.paths.root / "docs/objective.yaml").read_text())
    member = DomainConfig.load(wide.paths.root / "domains/a")
    assert validate_output_path(member.paths.root, "inbox/result.md",
                                member.lanes, owned.paths(member))


@pytest.mark.parametrize("name", [
    "inbox/result.md", "data/artifacts/dump.jsonl", "docs/notes.md",
    "docs/log/notes.md", "state/mined-notes.txt", "jobs/other", "data/new/x",
    "domains/notes.md", "toytools.md"])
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
