"""Pulling improvements: check, update, and the rollback that makes it safe.

The network is faked with local git repositories, so every gate here runs the
real git plumbing. The two properties under test are the ones that make an
automated upgrade honest: only NEW validation problems roll an upgrade back,
and what lands is always the resolved SHA, never a moving ref name.
"""
import json
import pathlib
import subprocess
from importlib import metadata

import pytest

from autoresearch import upstream as up
from autoresearch.cli import main as ar
from autoresearch.config import Upstream
from autoresearch.errors import AutoresearchError
from autoresearch.policy import PolicyError, Rule
from autoresearch.upstream import Install, UpdatePlan


def git(*args, cwd):
    proc = subprocess.run(["git", "-C", str(cwd), *args],
                          capture_output=True, text=True, check=True)
    return proc.stdout.strip()


@pytest.fixture
def upstream_repo(tmp_path):
    """A real git repository standing in for the remote."""
    repo = tmp_path / "core-repo"
    repo.mkdir()
    git("init", "-b", "main", cwd=repo)



    def commit(message):
        (repo / "f.txt").write_text(message + "\n")
        git("add", ".", cwd=repo)
        git("-c", "user.email=t@t", "-c", "user.name=t",
            "commit", "-m", message, cwd=repo)
        return git("rev-parse", "HEAD", cwd=repo)

    first = commit("first release")
    return repo, commit, first


@pytest.fixture
def upstream(toy, upstream_repo):
    repo, _, _ = upstream_repo
    toy.upstream = Upstream(url=str(repo), ref="main")
    return toy


def plan_for(toy, commit, monkeypatch=None, **install_kw):
    """A plan against the fixture's upstream, with `installed` pinned to a
    commit of our choosing rather than whatever the test venv really has."""
    def fake():
        return Install(version="0.1.0", commit=commit,
                       url="https://example.invalid/autoresearch", **install_kw)
    if monkeypatch is not None:
        monkeypatch.setattr(up, "installed", fake)
        return up.plan_update(toy)
    real, up.installed = up.installed, fake
    try:
        return up.plan_update(toy)
    finally:
        up.installed = real

def commit_orphan(repo, message):
    """A commit on a disconnected root: reachable from nowhere on main."""
    git("checkout", "--orphan", "diverged", cwd=repo)
    # --orphan keeps the index; force so the staged parent file does not
    # block emptying the worktree.
    git("rm", "-r", "--quiet", "--force", ".", cwd=repo)
    (repo / "fork.txt").write_text(message + "\n")
    git("add", ".", cwd=repo)
    git("-c", "user.email=t@t", "-c", "user.name=t",
        "commit", "-m", message, cwd=repo)
    sha = git("rev-parse", "HEAD", cwd=repo)
    git("checkout", "--quiet", "main", cwd=repo)
    git("branch", "-D", "diverged", cwd=repo)
    return sha


# -- the plan ---------------------------------------------------------------

def test_a_commit_behind_head_is_behind_and_shows_what_changed(upstream, upstream_repo):
    repo, commit, first = upstream_repo
    second = commit("Ranking: fix the reserve ordering")
    plan = plan_for(upstream, first)
    assert plan.behind and plan.head == second
    assert plan.changelog and "Ranking: fix the reserve ordering" in plan.changelog


def test_the_head_commit_is_up_to_date(upstream, upstream_repo):
    repo, commit, first = upstream_repo
    plan = plan_for(upstream, first)
    assert not plan.behind and plan.changelog is None


def test_a_missing_ref_is_a_loud_error_not_an_up_to_date(upstream, toy):
    toy.upstream = Upstream(url=str(upstream.upstream.url), ref="nope")
    with pytest.raises(AutoresearchError, match="no branch or tag"):
        plan_for(toy, "0" * 40)


def test_a_version_only_install_compares_against_tags(upstream, upstream_repo,
                                                     monkeypatch):
    repo, _, _ = upstream_repo
    git("tag", "v0.1.0", cwd=repo)
    git("tag", "v0.2.0", cwd=repo)
    monkeypatch.setattr(up, "installed", lambda: Install(version="0.1.0"))
    assert up.plan_update(upstream).behind, "0.1.0 with v0.2.0 tagged must read as behind"
    monkeypatch.setattr(up, "installed", lambda: Install(version="0.2.0"))
    assert not up.plan_update(upstream).behind


def test_a_diverged_noneditable_install_has_nothing_to_pull(upstream, upstream_repo,
                                                           monkeypatch):
    """The ancestry property is not editable-path-only: a pip install pinned
    to a commit upstream main does not contain (a fork SHA, rewritten
    history) is not 'behind', and must not read as an update."""
    repo, commit, first = upstream_repo
    second = commit("second release")
    orphan = commit_orphan(repo, "fork-only work")
    assert orphan != first and orphan != second
    plan = plan_for(upstream, orphan, monkeypatch)
    assert plan.head == second
    assert not plan.behind and plan.changelog is None
    assert plan.relation != "same", \
        "a diverged checkout is not 'up to date', whatever else it is"


def test_an_editable_install_says_so_instead_of_guessing(toy, monkeypatch):
    toy.upstream = Upstream()
    monkeypatch.setattr(up, "installed", lambda: Install(
        version="0.1.0", editable=True, url="file:///some/checkout"))
    with pytest.raises(AutoresearchError, match="editable"):
        up.upstream_url(toy)


def test_a_domain_with_no_source_at_all_is_told_how_to_fix_it(toy, monkeypatch):
    toy.upstream = Upstream()
    monkeypatch.setattr(up, "installed", lambda: Install(version="0.1.0"))
    with pytest.raises(AutoresearchError, match=r"\[upstream\]"):
        up.upstream_url(toy)


def test_pip_lands_on_the_resolved_sha_not_the_ref_name():
    cmd = up.pip_command("https://github.com/x/y", "abc123")
    assert cmd[-1] == "autoresearch @ git+https://github.com/x/y@abc123"
    local = up.pip_command("/some/local/repo", "abc123")
    assert local[-1] == "autoresearch @ git+file:///some/local/repo@abc123"


# -- applying it --------------------------------------------------------------

class FakeInstaller:
    def __init__(self):
        self.commands = []

    def __call__(self, cmd):
        self.commands.append(cmd)
        return "9.9.9"


def make_plan(upstream_repo, old_commit, behind=True):
    repo, _, _ = upstream_repo
    return UpdatePlan(
        install=Install(version="0.1.0", commit=old_commit,
                        url=str(repo), ref="main"),
        url=str(repo), ref="main", head="f" * 40,
        relation="behind" if behind else "same")


def test_a_clean_upgrade_records_itself_in_the_inbox(sandbox, upstream_repo):
    repo, _, first = upstream_repo
    installer = FakeInstaller()

    def verifier(config):
        return []

    result = up.apply_update(sandbox, make_plan(upstream_repo, first),
                             installer=installer, verifier=verifier)
    assert result.ok and not result.rolled_back
    assert len(installer.commands) == 1
    assert installer.commands[0][-1].endswith("@" + "f" * 40), \
        "what lands is the resolved SHA, not a moving ref name"
    memos = list(sandbox.paths.memos.glob("core-update-*.md"))
    assert len(memos) == 1, "an upgrade the record does not know about is H39"
    body = memos[0].read_text()
    assert "0.1.0" in body and "9.9.9" in body and str(repo) in body


def test_only_NEW_problems_roll_an_upgrade_back(sandbox, upstream_repo):
    """A project with an incomplete defect entry pre-dating the upgrade must
    still be able to take a core fix: the same problems before and after are
    not the upgrade's fault."""
    repo, _, first = upstream_repo
    installer = FakeInstaller()

    def verifier(config):
        return ["H1: missing repro -- an opinion, not a record"]

    result = up.apply_update(sandbox, make_plan(upstream_repo, first),
                             installer=installer, verifier=verifier)
    assert result.ok
    assert len(installer.commands) == 1, "a pre-existing problem must not roll back"
    assert list(sandbox.paths.memos.glob("core-update-*.md")), \
        "the upgrade happened, so the record says so"


def test_a_new_problem_rolls_back_to_the_recorded_commit(sandbox, upstream_repo):
    repo, _, first = upstream_repo
    installer = FakeInstaller()
    calls = []

    def verifier(config):
        calls.append(1)
        return [] if len(calls) == 1 else ["Ranking: the rank formula crashed"]

    result = up.apply_update(sandbox, make_plan(upstream_repo, first),
                             installer=installer, verifier=verifier,
                             )
    assert not result.ok and result.rolled_back
    assert len(installer.commands) == 2, "upgrade, then rollback"
    assert installer.commands[1][-1].endswith(f"@{first}"), \
        "rollback lands on the commit the project had, exactly"
    assert not list(sandbox.paths.memos.glob("core-update-*.md")), \
        "a rolled-back upgrade must not read as one that happened"
    assert any("rolled back" in d for d in result.detail)


def test_a_rolled_back_upgrade_re_renders_with_the_old_core(sandbox, upstream_repo):
    """The views were just re-rendered by the new core; the rollback owns the
    views again, so the verifier must run a third time or the project is left
    with a generated document its own validator refuses."""
    repo, _, first = upstream_repo
    calls = []

    def verifier(config):
        calls.append(1)
        return []

    up.apply_update(sandbox, make_plan(upstream_repo, first),
                    installer=FakeInstaller(), verifier=verifier)
    assert len(calls) == 2
    calls.clear()

    def failing_verifier(config):
        calls.append(1)
        return [] if len(calls) == 1 else ["new problem after upgrade"]

    up.apply_update(sandbox, make_plan(upstream_repo, first),
                    installer=FakeInstaller(), verifier=failing_verifier)
    assert len(calls) == 3, "rollback re-renders before handing back"


def test_the_upgrade_respects_human_only_policy(sandbox, upstream_repo):
    """`ar harness update` runs a pip install, so a domain that gates pip
    behind a human gates upgrades behind a human -- one engine, no special
    case for the update path."""
    repo, _, first = upstream_repo
    sandbox.policy.human_only.append(Rule(
        kind="human_only", pattern="pip install",
        reason="this project upgrades its core only when a person decides to",
        example="pip install autoresearch"))
    installer = FakeInstaller()
    with pytest.raises(PolicyError, match="human-only"):
        up.apply_update(sandbox, make_plan(upstream_repo, first),
                        installer=installer, verifier=lambda config: [])
    assert installer.commands == [], "the gate fires before anything is installed"


def test_already_at_head_is_a_no_op_without_an_install(sandbox, upstream_repo):
    repo, _, first = upstream_repo
    plan = make_plan(upstream_repo, first, behind=False)
    plan.head = first
    installer = FakeInstaller()
    result = up.apply_update(sandbox, plan, installer=installer,
                             verifier=lambda config: [])
    assert result.ok and installer.commands == []


# -- the command surface ------------------------------------------------------

def test_check_exit_codes_are_machine_readable(toy, monkeypatch, capsys):
    class FakePlan:
        install = Install(version="0.1.0", commit="a" * 40)
        url = "https://example.invalid/x"
        ref = "main"
        head = "b" * 40
        relation = "behind"
        changelog = "  abc123 Ranking: something"

        @property
        def behind(self):
            return self.relation == "behind"

        def summary(self):
            return "installed   core 0.1.0 @ aaaaaaaaaaaa\nupstream    x main @ bbbbbbbbbbbb"

    monkeypatch.setattr(up, "plan_update", lambda config, ref=None: FakePlan())
    assert ar(["--domain", str(toy.paths.root), "harness", "check"]) == 1
    assert "update available" in capsys.readouterr().out

    FakePlan.relation = "same"
    assert ar(["--domain", str(toy.paths.root), "harness", "check"]) == 0
    assert "up to date" in capsys.readouterr().out

    FakePlan.relation = "unpushed"
    assert ar(["--domain", str(toy.paths.root), "harness", "check"]) == 0
    out = capsys.readouterr().out
    assert "up to date" not in out
    assert "never pushed" in out


def test_an_editable_checkout_is_compared_by_its_own_head(upstream, upstream_repo,
                                                         monkeypatch, tmp_path):
    """A source checkout (this repository, for one) has a git HEAD, so the
    honest comparison is that commit against upstream -- not a shrug."""
    repo, commit, first = upstream_repo
    second = commit("Budgets: spend a meter that was declared")
    # the project's checkout: a clone left one commit behind upstream
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "clone", "--quiet", str(repo), str(checkout)],
                   check=True, capture_output=True)
    git("checkout", "--quiet", first, cwd=checkout)
    monkeypatch.setattr(up, "installed", lambda: Install(
        version="0.1.0", editable=True, url="file://" + str(checkout)))
    plan = up.plan_update(upstream)
    assert plan.behind and plan.head == second
    assert plan.changelog and "Budgets: spend a meter" in plan.changelog


def test_a_checkout_ahead_of_origin_has_nothing_to_pull(upstream, upstream_repo,
                                                       monkeypatch, tmp_path):
    """The inverse false alarm: a checkout ahead of origin must not read as
    'update available' pointing backwards. This repository, mid-development,
    is exactly that case."""
    repo, commit, first = upstream_repo
    commit("Budgets: spend a meter that was declared")   # the checkout takes this; origin does not
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "clone", "--quiet", "--bare", str(repo),
                    str(origin)], check=True, capture_output=True)
    git("update-ref", "refs/heads/main", first, cwd=origin)
    checkout = tmp_path / "checkout"
    subprocess.run(["git", "clone", "--quiet", str(repo), str(checkout)],
                   check=True, capture_output=True)
    upstream.upstream = Upstream(url=str(origin), ref="main")
    monkeypatch.setattr(up, "installed", lambda: Install(
        version="0.1.0", editable=True, url="file://" + str(checkout)))
    plan = up.plan_update(upstream)
    assert plan.head == first
    assert not plan.behind
    # whichever of the two, depending on whether the origin clone still holds
    # the object: a local clone hardlinks it, a fetched one does not. What it
    # must never be is "same" -- that is the "up to date" this repo's own
    # checkout used to be told while upstream sat at a different commit.
    assert plan.relation in {"diverged", "unpushed"}


def test_update_refuses_to_pip_replace_an_editable_checkout(sandbox, upstream_repo):
    repo, _, first = upstream_repo

    def verifier(config):
        return []

    plan = UpdatePlan(
        install=Install(version="0.1.0", editable=True,
                        url="file://" + str(repo)),
        url=str(repo), ref="main", head="f" * 40, relation="behind")
    with pytest.raises(AutoresearchError, match="editable"):
        up.apply_update(sandbox, plan, installer=FakeInstaller(),
                        verifier=verifier)


def test_an_upgrade_that_cannot_even_install_rolls_back(sandbox, upstream_repo):
    """pip failing mid-upgrade (or the new core refusing to import) is the
    strongest possible new problem, and it must reach the same rollback the
    validation failures get -- not escape as a traceback with the project
    stranded on whichever core pip left behind."""
    repo, _, first = upstream_repo

    class FlakyInstaller:
        def __init__(self):
            self.commands = []

        def __call__(self, cmd):
            self.commands.append(cmd)
            if len(self.commands) == 1:
                raise AutoresearchError("pip install failed (1): no network")
            return "0.1.0"

    installer = FlakyInstaller()

    def verifier(config):
        return []

    result = up.apply_update(sandbox, make_plan(upstream_repo, first),
                             installer=installer, verifier=verifier)
    assert not result.ok
    assert len(installer.commands) == 2, "the old core is put back"
    assert installer.commands[1][-1].endswith(f"@{first}")
    assert any("rolled back" in d for d in result.detail)
    assert not list(sandbox.paths.memos.glob("core-update-*.md"))


def test_a_rollback_that_fails_is_reported_not_swallowed(sandbox, upstream_repo):
    """A rollback that silently fails would be a failure that reads as a
    result; if the old core cannot be put back, the operator is told, with
    the exact command to run."""
    repo, _, first = upstream_repo

    def always_fail(cmd):
        raise AutoresearchError("no network")

    calls = []

    def verifier(config):
        calls.append(1)
        return [] if len(calls) == 1 else ["new problem after upgrade"]

    result = up.apply_update(sandbox, make_plan(upstream_repo, first),
                             installer=always_fail, verifier=verifier)
    assert not result.ok and not result.rolled_back
    assert any("ROLLBACK FAILED" in d and first[:12] in d for d in result.detail)


def test_a_tag_ref_resolves_on_the_editable_path(upstream, upstream_repo,
                                                 monkeypatch):
    """`ref` may name a tag; the clone-based path must resolve it the same way
    the ls-remote path does, or an editable project pinned to a tag gets 'no
    such ref' for a ref that plainly exists."""
    repo, commit, first = upstream_repo
    second = commit("Ranking: a fix worth tagging")
    git("tag", "v0.1.0", cwd=repo)
    tmp_clone(repo, first, monkeypatch)
    upstream.upstream = Upstream(url=str(repo), ref="v0.1.0")
    plan = up.plan_update(upstream)
    assert plan.behind and plan.head == second


def tmp_clone(repo, at, monkeypatch):
    import tempfile
    checkout = pathlib.Path(tempfile.mkdtemp()) / "checkout"
    subprocess.run(["git", "clone", "--quiet", str(repo), str(checkout)],
                   check=True, capture_output=True)
    git("checkout", "--quiet", at, cwd=checkout)
    monkeypatch.setattr(up, "installed", lambda: Install(
        version="0.1.0", editable=True, url="file://" + str(checkout)))
    return checkout


def test_the_scaffold_ships_an_upstream_table(tmp_path):
    from autoresearch.config import DomainConfig
    from autoresearch.scaffold import init
    init(tmp_path / "d", name="d")
    config = DomainConfig.load(tmp_path / "d")
    assert config.upstream.url.startswith("https://")
    assert config.upstream.ref == "main"


# -- which version IS this core (sig.golf H20) --------------------------------

class _FakeDist:
    """pip's own metadata, as written at install time."""

    def __init__(self, version, direct_url):
        self.version = version
        self._direct_url = direct_url

    def read_text(self, name):
        return self._direct_url if name == "direct_url.json" else None


def test_an_editable_install_reports_the_version_in_the_checkout(tmp_path,
                                                                  monkeypatch):
    """pip writes dist metadata once; an editable install points at a working
    tree that keeps moving. The tree is the truth -- this repository's pyproject
    says 0.9.0 while its venv still reports 0.5.0."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "pyproject.toml").write_text(
        '[project]\nname = "autoresearch"\nversion = "9.9.9"\n')
    monkeypatch.setattr(metadata, "distribution", lambda name: _FakeDist(
        "0.1.0", json.dumps({"url": f"file://{checkout}",
                             "dir_info": {"editable": True}})))
    assert up.installed().version == "9.9.9"


def test_a_wheel_install_still_reports_what_pip_recorded(tmp_path, monkeypatch):
    """Only an editable install has a checkout to read; a wheel's metadata is
    the only source there is."""
    monkeypatch.setattr(metadata, "distribution", lambda name: _FakeDist(
        "0.1.0", json.dumps({"url": "https://example.invalid/x.tar.gz"})))
    assert up.installed().version == "0.1.0"


def test_an_editable_checkout_without_a_pyproject_falls_back(tmp_path,
                                                             monkeypatch):
    monkeypatch.setattr(metadata, "distribution", lambda name: _FakeDist(
        "0.1.0", json.dumps({"url": f"file://{tmp_path}/gone",
                             "dir_info": {"editable": True}})))
    assert up.installed().version == "0.1.0"


def test_doctor_refuses_a_dirty_or_untagged_editable_core(tmp_path):
    """Sessions crashed on a half-edited shared core, and a min_core of 0.9.0
    pinned nothing because only the uncommitted tree said 0.9.0."""
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True,
                       capture_output=True)
    (tmp_path / "src").mkdir()
    (tmp_path / "pyproject.toml").write_text('version = "1.2.0"\n')
    (tmp_path / "src" / "m.py").write_text("x = 1\n")
    git("init", "-q")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "init",
        "--allow-empty")
    git("add", "-A")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "c")
    inst = Install(version="1.2.0", url=f"file://{tmp_path}", editable=True)
    assert [p for p in up.editable_problems(inst) if "no tag" in p]
    git("tag", "v1.2.0")
    assert up.editable_problems(inst) == []
    (tmp_path / "src" / "m.py").write_text("x = (\n")
    assert [p for p in up.editable_problems(inst) if "uncommitted" in p]
    # a copied install is not this check's business
    assert up.editable_problems(Install(version="1.2.0")) == []


def test_verify_runs_the_real_cli_against_the_domain(sandbox):
    """Every other upgrade test fakes `_verify`; this one runs it. With
    `--domain` after the verb argparse refused the call, so every upgrade
    rolled itself back on a clean domain (starks H2)."""
    problems = up._verify(sandbox)
    assert not [p for p in problems if "unrecognized arguments" in p], problems
    assert not [p for p in problems if p.startswith("render failed")], problems


# -- a build between releases names its commit (#62) -------------------------

SHA = "7b9d0da" + "1" * 33


def test_a_directory_install_stamps_the_commit_setup_py_recorded(monkeypatch):
    """`pip install /path/to/checkout` writes `dir_info` and no `vcs_info`, so
    pip records no commit. starks H10-H12 were filed as `core: 0.12.0` by a
    core built after 0.12.0 -- the build record is what names it."""
    from autoresearch.skills import core_version
    monkeypatch.setattr(metadata, "distribution", lambda name: _FakeDist(
        "0.13.0", json.dumps({"url": "file:///src/core", "dir_info": {}})))
    monkeypatch.setattr(up, "_build_info", lambda: {
        "commit": SHA, "dirty": False, "tags": ()})
    assert up.installed().commit == SHA
    assert core_version() == "0.13.0+g7b9d0da"


def test_a_dirty_build_says_so(monkeypatch):
    from autoresearch.skills import core_version
    monkeypatch.setattr(metadata, "distribution", lambda name: _FakeDist(
        "0.13.0", json.dumps({"url": "file:///src/core", "dir_info": {}})))
    monkeypatch.setattr(up, "_build_info", lambda: {
        "commit": SHA, "dirty": True, "tags": ("v0.13.0",)})
    assert core_version() == "0.13.0+g7b9d0da.dirty"


def test_a_clean_release_build_still_says_just_the_version(monkeypatch):
    from autoresearch.skills import core_version
    monkeypatch.setattr(metadata, "distribution", lambda name: _FakeDist(
        "0.13.0", json.dumps({"url": "file:///src/core", "dir_info": {}})))
    monkeypatch.setattr(up, "_build_info", lambda: {
        "commit": SHA, "dirty": False, "tags": ("v0.13.0",)})
    assert core_version() == "0.13.0"
    # a tag for some other version does not make this build that release
    monkeypatch.setattr(up, "_build_info", lambda: {
        "commit": SHA, "dirty": False, "tags": ("v0.12.0",)})
    assert core_version() == "0.13.0+g7b9d0da"


def test_a_git_install_of_the_release_tag_stamps_the_version(monkeypatch):
    monkeypatch.setattr(metadata, "distribution", lambda name: _FakeDist(
        "0.13.0", json.dumps({"url": "https://example.invalid/core",
                              "vcs_info": {"vcs": "git", "commit_id": SHA,
                                           "requested_revision": "v0.13.0"}})))
    monkeypatch.setattr(up, "_build_info", lambda: None)
    assert up.installed().stamp() == "0.13.0"


def test_a_git_install_ignores_a_build_record_for_another_commit(monkeypatch):
    monkeypatch.setattr(metadata, "distribution", lambda name: _FakeDist(
        "0.13.0", json.dumps({"url": "https://example.invalid/core",
                              "vcs_info": {"vcs": "git", "commit_id": SHA}})))
    monkeypatch.setattr(up, "_build_info", lambda: {
        "commit": "f" * 40, "dirty": True, "tags": ("v0.13.0",)})
    inst = up.installed()
    assert (inst.commit, inst.dirty) == (SHA, False)
    assert inst.stamp() == "0.13.0+g7b9d0da"


def test_no_commit_anywhere_leaves_the_bare_version(monkeypatch):
    monkeypatch.setattr(metadata, "distribution", lambda name: _FakeDist(
        "0.13.0", json.dumps({"url": "file:///src/core", "dir_info": {}})))
    monkeypatch.setattr(up, "_build_info", lambda: None)
    assert up.installed().stamp() == "0.13.0"


def test_an_editable_install_reads_its_checkout_now(tmp_path, monkeypatch):
    """The tree moves after pip ran: HEAD, dirtiness and tags come from it."""
    def g(*args):
        return git(*args, cwd=tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "pyproject.toml").write_text('version = "1.2.0"\n')
    (tmp_path / "src" / "m.py").write_text("x = 1\n")
    g("init", "-q")
    g("add", "-A")
    g("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "c")
    head = g("rev-parse", "HEAD")
    monkeypatch.setattr(metadata, "distribution", lambda name: _FakeDist(
        "0.1.0", json.dumps({"url": f"file://{tmp_path}",
                             "dir_info": {"editable": True}})))
    assert up.installed().stamp() == f"1.2.0+g{head[:7]}"
    g("tag", "v1.2.0")
    assert up.installed().stamp() == "1.2.0"
    (tmp_path / "src" / "m.py").write_text("x = 2\n")
    assert up.installed().stamp() == f"1.2.0+g{head[:7]}.dirty"
    # a plain directory inside it is not a checkout of its own
    inner = tmp_path / "inner"
    inner.mkdir()
    assert up._checkout_state(f"file://{inner}") is None


def test_setup_py_records_the_checkout_it_builds(tmp_path, monkeypatch):
    """The build step's git reading, against a real repository. setuptools is
    stubbed: the test venv does not carry it, and only `git_state` is tested."""
    import importlib.util
    import shutil
    import sys
    import types
    fake = types.ModuleType("setuptools")
    fake.setup = lambda **kw: None
    build_py_mod = types.ModuleType("setuptools.command.build_py")
    build_py_mod.build_py = type("build_py", (), {})
    monkeypatch.setitem(sys.modules, "setuptools", fake)
    monkeypatch.setitem(sys.modules, "setuptools.command",
                        types.ModuleType("setuptools.command"))
    monkeypatch.setitem(sys.modules, "setuptools.command.build_py", build_py_mod)
    root = pathlib.Path(__file__).resolve().parent.parent
    shutil.copy(root / "setup.py", tmp_path / "setup.py")
    spec = importlib.util.spec_from_file_location("setup_under_test",
                                                  tmp_path / "setup.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.git_state() is None          # not a checkout: an sdist build
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "m.py").write_text("x = 1\n")
    git("init", "-q", cwd=tmp_path)
    git("add", "-A", cwd=tmp_path)
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "c",
        cwd=tmp_path)
    git("tag", "v1.0.0", cwd=tmp_path)
    state = mod.git_state()
    assert state == {"commit": git("rev-parse", "HEAD", cwd=tmp_path),
                     "dirty": False, "tags": ("v1.0.0",)}
    (tmp_path / "src" / "m.py").write_text("x = 2\n")
    assert mod.git_state()["dirty"] is True
