"""A domain that an umbrella's globs match never loses the umbrella's rules in
silence: its load is refused, or `ar validate` says so on both sides."""
import os
import shutil
import subprocess
import sys

import pytest

from autoresearch import cli, members
from autoresearch.config import DomainConfig, discover
from autoresearch.errors import ConfigError
from autoresearch.members import Workspace
from conftest import MEMBERS, member_domain

RULE = ('\n[[policy.human_only]]\npattern = "bin/measure"\n'
        'reason = "the umbrella says a person measures"\n')


@pytest.fixture
def ruled(tmp_path):
    root = member_domain(tmp_path / "umb", name="umb", extra=MEMBERS + RULE)
    member_domain(root / "domains" / "a", ("A", "B"), name="a")
    return root


def _problems(root):
    return [p for p in DomainConfig.load(root).check()
            if p.startswith("domains: ")]


# -- a member that links out of the umbrella ----------------------------------

@pytest.fixture
def linked(ruled, tmp_path):
    """`domains/m` links to a domain outside the umbrella."""
    real = member_domain(tmp_path / "elsewhere", ("M", "N"), name="m")
    (ruled / "domains" / "m").symlink_to(real)
    return ruled / "domains" / "m"


def _message(config_root):
    with pytest.raises(ConfigError) as caught:
        Workspace.for_domain(DomainConfig.load(config_root))
    return str(caught.value)


def test_a_member_linking_out_is_refused_as_its_sibling_refuses_it(linked, capsys):
    message = _message(linked)
    assert "which is not inside the umbrella's directory" in message
    assert message == _message(linked.parent / "a")
    assert cli.main(["--domain", str(linked), "--session", "s", "measure"]) == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("cwd, given", [
    (".", "domains/m"), ("domains", "m"), ("domains/a", "../m"),
    ("domains/m", "."), ("domains/m", "../elsewhere"), ("domains/m/bin", "..")])
def test_a_relative_path_to_it_is_refused(linked, monkeypatch, cwd, given):
    """`..` after a link leaves the link's target, as it does for the kernel."""
    here = linked.parent.parent / cwd
    monkeypatch.chdir(here)
    monkeypatch.setenv("PWD", str(here))
    with pytest.raises(ConfigError, match="not inside the umbrella"):
        DomainConfig.load(given)


@pytest.mark.parametrize("below", ["", "bin"])
def test_discovery_from_a_shell_that_followed_the_link_is_refused(
        linked, monkeypatch, below):
    """`getcwd` gives the real directory; `$PWD` is what still has the link."""
    monkeypatch.chdir(linked / below)
    monkeypatch.setenv("PWD", str(linked / below))
    with pytest.raises(ConfigError, match="not inside the umbrella"):
        discover()


def test_a_stale_pwd_is_not_believed(linked, ruled, monkeypatch):
    monkeypatch.chdir(ruled / "domains" / "a")
    for stale in (str(linked), "/no/such/directory", "relative", ""):
        monkeypatch.setenv("PWD", stale)
        assert discover() == ruled / "domains" / "a"
        assert DomainConfig.load(".").umbrella_root == ruled


def test_by_its_real_path_it_loads(linked, tmp_path):
    assert DomainConfig.load(tmp_path / "elsewhere").umbrella_root is None


def test_a_linked_directory_of_members_is_refused(ruled, tmp_path):
    (ruled / "domains").rename(tmp_path / "moved")
    (ruled / "domains").symlink_to(tmp_path / "moved")
    assert "not inside the umbrella" in _message(ruled / "domains" / "a")


def test_a_link_out_that_no_glob_matches_loads(ruled, tmp_path):
    real = member_domain(tmp_path / "elsewhere", ("M", "N"))
    (ruled / "other").symlink_to(real)
    assert DomainConfig.load(ruled / "other").umbrella_root is None


def test_a_member_of_an_umbrella_reached_by_a_link_keeps_its_rules(ruled, tmp_path):
    (tmp_path / "link").symlink_to(ruled)
    (ruled / "domains" / "z").symlink_to("a")
    for path in ("link/domains/a", "link/domains/z", "umb/domains/z"):
        assert DomainConfig.load(tmp_path / path).umbrella_root == ruled


def test_a_path_without_links_costs_no_second_walk(ruled, monkeypatch):
    read = []
    real = members._read_ancestor
    monkeypatch.setattr(members, "_read_ancestor",
                        lambda path: read.append(path) or real(path))
    DomainConfig.load(ruled / "domains" / "a")
    assert read == [ruled / "domain.toml"]


# -- a member that is its own repository --------------------------------------

def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@e.x",
                    "-c", "commit.gpgsign=false",
                    "-c", "protocol.file.allow=always", *args],
                   cwd=cwd, check=True, capture_output=True)


def _commit(root):
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "c")


@pytest.fixture(params=["clone", "submodule", "separate-git-dir"])
def nested(request, ruled, tmp_path):
    """`domains/n` is a domain and a repository of its own."""
    source = member_domain(tmp_path / "source", ("M", "N"), name="n")
    _commit(source)
    _commit(ruled)
    if request.param == "submodule":
        _git(ruled, "submodule", "add", "-q", str(source), "domains/n")
    else:
        extra = ([] if request.param == "clone"
                 else ["--separate-git-dir", str(tmp_path / "git")])
        _git(ruled, "clone", "-q", *extra, str(source), "domains/n")
    return ruled / "domains" / "n"


def test_a_nested_repository_is_reported_on_both_sides(nested, ruled, capsys):
    config = DomainConfig.load(nested)          # loading stays allowed
    assert config.umbrella_root is None
    own, = _problems(nested)
    assert f"the umbrella at {ruled} matches this domain" in own
    assert "NOT applied" in own
    above, = _problems(ruled)
    assert "domains/n matches a member glob" in above and "NOT applied" in above
    assert _problems(ruled / "domains" / "a") == []
    for root in (nested, ruled):
        assert cli.main(["--domain", str(root), "validate"]) == 1
        assert "NOT applied" in capsys.readouterr().out


def test_two_globs_report_a_nested_repository_once(nested, ruled):
    toml = ruled / "domain.toml"
    toml.write_text(toml.read_text().replace(
        '"domains/*"', '"domains/*", "domains/n*"'))
    assert len([p for p in _problems(ruled) if "NOT applied" in p]) == 1


def test_a_session_worktree_is_not_reported(ruled):
    _commit(ruled)
    session = ruled / "domains" / "a-session-s1"
    _git(ruled, "worktree", "add", "-q", str(session))
    for root in (ruled, ruled / "domains" / "a", session,
                 session / "domains" / "a"):
        assert _problems(root) == []


@pytest.mark.parametrize("lost", ["pruned", "moved"])
def test_a_leftover_session_worktree_is_not_reported(ruled, tmp_path, lost):
    _commit(ruled)
    _git(ruled, "worktree", "add", "-q", "domains/a-session-s1")
    if lost == "pruned":
        shutil.rmtree(ruled / ".git" / "worktrees")
    else:
        ruled = ruled.rename(tmp_path / "moved")
    session = ruled / "domains" / "a-session-s1"
    for root in (ruled, session, session / "domains" / "a"):
        assert _problems(root) == []


@pytest.mark.parametrize("kind", ["checkout", "bare", "nested", "pruned"])
def test_a_worktree_of_another_repository_is_reported(ruled, tmp_path, kind):
    """It is a domain, and no part of the repository that holds the umbrella."""
    _commit(ruled)
    source = member_domain(tmp_path / "source", ("M", "N"), name="n")
    _commit(source)
    if kind == "bare":
        _git(tmp_path, "clone", "-q", "--bare", str(source), "bare.git")
        source = tmp_path / "bare.git"
    elif kind == "nested":
        _git(ruled, "clone", "-q", str(source), "domains/n")
        source = ruled / "domains" / "n"
    other = ruled / "domains" / "n-session-s1"
    _git(source, "worktree", "add", "-q", str(other))
    if kind == "pruned":
        shutil.rmtree(source / ".git" / "worktrees")
    own, = _problems(other)
    assert "NOT applied" in own
    assert [p for p in _problems(ruled) if "domains/n-session-s1 matches" in p]


def test_a_checkout_under_an_umbrella_in_no_repository_is_reported(ruled):
    _commit(ruled / "domains" / "a")
    member_domain(ruled / "domains" / "b", ("C", "D"))
    assert "NOT applied" in _problems(ruled / "domains" / "a")[0]
    assert "NOT applied" in _problems(ruled)[0]


def test_an_umbrella_that_is_itself_a_worktree_knows_its_sessions(ruled, tmp_path):
    _commit(ruled)
    _git(ruled, "worktree", "add", "-q", str(tmp_path / "w"))
    _git(tmp_path / "w", "worktree", "add", "-q", "domains/a-session-s1")
    assert _problems(tmp_path / "w") == []


def test_a_git_file_that_leads_nowhere_is_reported(ruled):
    """Nothing says it is a worktree, and the rules are not applied in it."""
    (ruled / "domains" / "a" / ".git").write_text("gitdir: " + "x" * 5000)
    member_domain(ruled / "domains" / "b", ("C", "D"))
    assert "NOT applied" in _problems(ruled / "domains" / "a")[0]


def test_an_umbrella_its_own_glob_reaches_is_not_reported(ruled):
    toml = ruled / "domain.toml"
    toml.write_text(toml.read_text().replace(
        '"domains/*"', '"domains/*", "domains/.."'))
    _commit(ruled)
    assert _problems(ruled) == []


def test_a_repository_no_umbrella_matches_is_not_reported(ruled):
    other = member_domain(ruled / "other", ("M", "N"))
    _commit(other)
    assert _problems(other) == []


# -- a directory of members that cannot be listed -----------------------------

@pytest.fixture
def shut():
    """Make a directory enterable and not listable, for one test."""
    done = []

    def shut(path):
        path.chmod(0o111)
        done.append(path)
        if os.access(path, os.R_OK):
            pytest.skip("this user lists every directory")
    yield shut
    for path in done:
        path.chmod(0o755)


def test_members_that_cannot_be_listed_are_reported_on_both_sides(ruled, shut):
    member_domain(ruled / "domains2" / "x", ("X", "Y"))
    toml = ruled / "domain.toml"
    toml.write_text(toml.read_text().replace('"domains/*"', '"domains*/*"'))
    shut(ruled / "domains")
    # `domains2/x` still matches, so nothing else is wrong with the glob.
    above, = _problems(ruled)
    assert f"{ruled / 'domains'} cannot be listed (Permission denied)" in above
    config = DomainConfig.load(ruled / "domains" / "a")
    assert config.umbrella_root is None
    own, = _problems(ruled / "domains" / "a")
    assert "cannot be listed" in own and "NOT applied" in own
    assert _problems(ruled / "domains2" / "x") == []


def test_a_member_a_glob_names_needs_no_listing(ruled, shut):
    toml = ruled / "domain.toml"
    toml.write_text(toml.read_text().replace('"domains/*"', '"domains/a"'))
    shut(ruled / "domains")
    assert _problems(ruled) == _problems(ruled / "domains" / "a") == []
    assert "bin/measure" in [r.pattern for r in DomainConfig.load(
        ruled / "domains" / "a").policy.human_only]


@pytest.mark.parametrize("pattern", [
    "domains/*", "domains/a", "*/a", "*/*/bin", "domains/../domains/a", "**",
    "**/bin", "domains/**/x", "domains/**/bin", "domains/a/", "./domains/a", "none/*",
    "none", "domain.toml/*", "domains/[ab]", "**/domains/**/entries", "domains/ln/*"])
def test_a_glob_matches_what_pathlib_matches(ruled, pattern):
    (ruled / "domains" / "ln").symlink_to("a")
    assert members._glob(ruled, pattern) == sorted(
        {p for p in ruled.glob(pattern) if p.is_dir()})


@pytest.mark.skipif(sys.version_info >= (3, 13), reason="a valid glob from 3.13")
def test_a_glob_pathlib_refuses_is_refused_by_name(ruled):
    toml = ruled / "domain.toml"
    toml.write_text(toml.read_text().replace('"domains/*"', '"none/**x"'))
    with pytest.raises(ConfigError, match="is not a valid glob"):
        Workspace.load(ruled)


@pytest.mark.parametrize("pattern, said", [
    (".", "is not a valid glob"), ("./", "is not a valid glob"),
    ("domains/" + "x" * 300, "matches no directory")])
def test_a_glob_that_can_match_no_member_is_refused_by_name(ruled, pattern, said):
    toml = ruled / "domain.toml"
    toml.write_text(toml.read_text().replace("domains/*", pattern))
    with pytest.raises(ConfigError, match=said):
        Workspace.load(ruled)


def test_an_unlistable_directory_beside_a_domain_is_not_its_problem(ruled, shut):
    other = member_domain(ruled / "other", ("M", "N"))
    shut(ruled / "domains")
    assert _problems(other) == []


@pytest.mark.parametrize("pattern, reported", [
    ("domains/*", ["domains"]), ("*/a", []), ("**/a", ["domains"]),
    ("**", ["domains"]), ("domains/a/*", []), ("/abs/*", [])])
def test_only_what_a_glob_lists_is_looked_at(ruled, shut, pattern, reported):
    shut(ruled / "domains")
    assert [path.relative_to(ruled).as_posix()
            for path, _ in members._unlistable(ruled, [pattern])] == reported
