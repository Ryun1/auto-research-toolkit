"""A member is its umbrella's member however the path to it is spelled.

`ar --domain DOMAINS/a measure` on a macOS disk opened `domains/a` and ran it
as a domain with no umbrella: `Path.resolve()` keeps the caller's case, the
root was compared by name, and the umbrella's `human_only` rules did not apply.
"""
import json
import os
import pathlib
import re
import types

import pytest

from autoresearch import cli, members
from autoresearch.config import DomainConfig
from autoresearch.errors import ConfigError
from autoresearch.members import Workspace
from conftest import MEMBERS, member_domain

RULE = ('\n[[policy.human_only]]\npattern = "bin/measure"\n'
        'reason = "the umbrella says a person measures"\n')


@pytest.fixture
def ruled(tmp_path):
    """An umbrella whose rule its members `domains/a` and `domains/b` do not
    repeat."""
    root = member_domain(tmp_path / "umb", name="umb", extra=MEMBERS + RULE)
    member_domain(root / "domains" / "a", ("A", "B"), name="a")
    member_domain(root / "domains" / "b", ("C", "D"), name="b")
    return root


@pytest.fixture
def respelled(ruled, monkeypatch):
    """`SPELLED` is a second name of `domains` that `Path.resolve()` keeps, as
    it keeps `DOMAINS` on a macOS disk. The comparison still asks the disk."""
    (ruled / "SPELLED").symlink_to("domains")
    monkeypatch.setattr(pathlib.Path, "resolve", lambda self, strict=False:
                        pathlib.Path(os.path.abspath(self)))
    return ruled / "SPELLED"


def _patterns(config):
    return [r.pattern for r in config.policy.human_only]


def _measure_is_refused(member, capsys):
    assert cli.main(["--domain", str(member), "--session", "s", "measure"]) == 2
    assert "'bin/measure' is human-only" in capsys.readouterr().err


def test_a_respelled_member_keeps_its_umbrellas_rules(respelled, capsys):
    config = DomainConfig.load(respelled / "a")
    assert "bin/measure" in _patterns(config)
    assert config.umbrella_root == respelled.parent
    _measure_is_refused(respelled / "a", capsys)


def test_the_real_disk_decides_whether_two_cases_are_one_directory(ruled, capsys):
    other = ruled / "DOMAINS" / "a"
    if not other.exists():
        pytest.skip("this disk is case-sensitive")
    assert "bin/measure" in _patterns(DomainConfig.load(other))
    _measure_is_refused(other, capsys)


def test_a_directory_differing_only_by_case_is_its_own(ruled):
    """On a case-sensitive disk `DOMAINS/a` is another domain, and names are
    not folded into making it a member."""
    if (ruled / "DOMAINS").exists():
        pytest.skip("this disk ignores case")
    other = member_domain(ruled / "DOMAINS" / "a", ("X", "Y"))
    config = DomainConfig.load(other)
    assert config.umbrella_root is None
    assert Workspace.for_domain(config).root == other


def test_discovery_from_a_respelled_cwd_keeps_the_rules(respelled, monkeypatch):
    monkeypatch.chdir(respelled / "a")
    monkeypatch.setattr(pathlib.Path, "cwd", lambda: respelled / "a")
    from autoresearch.config import discover
    assert "bin/measure" in _patterns(DomainConfig.load(discover()))


def test_a_symlink_to_a_member_keeps_the_rules(ruled, tmp_path):
    (tmp_path / "link").symlink_to(ruled / "domains" / "a")
    assert "bin/measure" in _patterns(DomainConfig.load(tmp_path / "link"))


def test_a_respelled_member_is_one_domain_of_its_workspace(respelled, capsys):
    config = DomainConfig.load(respelled / "a")
    ws = Workspace.for_domain(config)
    assert ws.root == respelled.parent
    assert list(ws.members) == ["domains/a", "domains/b"]
    assert ws.members["domains/a"] is config        # the caller's object
    loaded = Workspace.load(respelled.parent)       # a copy, spelled as the glob
    assert loaded.path_of(config) == "domains/a"
    assert members.foreign_owner(loaded, config, "A1") is None
    assert members.foreign_owner(loaded, config, "C1")[0] == "domains/b"
    assert [r["path"] for r in members.rows(loaded, current=config)
            if r["current"]] == ["domains/a"]


def test_domains_show_takes_a_member_by_any_spelling(respelled, capsys):
    assert cli.main(["--domain", str(respelled.parent), "domains", "show",
                     "SPELLED/a", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["path"] == "domains/a"


def test_two_globs_reaching_one_directory_are_one_member(respelled):
    toml = respelled.parent / "domain.toml"
    toml.write_text(toml.read_text().replace(
        '"domains/*"', '"domains/*", "SPELLED/a"'))
    assert list(Workspace.load(respelled.parent).members) == [
        "domains/a", "domains/b"]


def test_a_respelled_nested_member_is_refused(respelled):
    toml = respelled.parent / "domain.toml"
    toml.write_text(toml.read_text().replace(
        '"domains/*"', '"domains/*", "SPELLED/a/inner"'))
    member_domain(respelled / "a" / "inner", ("X", "Y"))
    with pytest.raises(ConfigError,
                       match="SPELLED/a/inner is inside member domains/a"):
        Workspace.load(respelled.parent)


def test_a_member_linked_through_a_respelled_umbrella_is_inside_it(
        ruled, tmp_path, monkeypatch):
    """`resolve()` gives a link's target in the link's own spelling, which may
    not be the one the umbrella was opened by."""
    other = tmp_path / "other-spelling"
    other.symlink_to(ruled)
    labs = member_domain(ruled / "labs" / "x", ("X", "Y"))
    monkeypatch.setattr(pathlib.Path, "resolve", lambda self, strict=False:
                        pathlib.Path(os.path.abspath(self)))
    assert members.below(labs, other) == pathlib.Path("labs/x")
    assert members.below(other, ruled) == pathlib.Path()
    assert members.below(tmp_path, ruled) is None


@pytest.mark.parametrize("rel, relation", [
    ("SPELLED/a/sub", "is inside member domains/a"),
    ("SPELLED", "contains member domains/a")])
def test_init_member_refuses_nesting_by_any_spelling(
        respelled, capsys, rel, relation):
    before = sorted(respelled.parent.rglob("*"))
    assert cli.main(["--domain", str(respelled.parent), "init",
                     "--member", rel, "--prefix", "Z"]) == 2
    assert relation in capsys.readouterr().err
    assert sorted(respelled.parent.rglob("*")) == before


def test_init_member_sees_a_respelled_directory_is_covered(respelled, capsys):
    toml = respelled.parent / "domain.toml"
    before = toml.read_bytes()
    assert cli.main(["--domain", str(respelled.parent), "init",
                     "--member", "SPELLED/c", "--prefix", "Z"]) == 0
    assert toml.read_bytes() == before


@pytest.mark.parametrize("error", [PermissionError, FileNotFoundError, OSError])
def test_a_directory_that_cannot_be_compared_refuses_the_load(
        ruled, monkeypatch, error):
    """"Cannot tell" read as "no umbrella" would drop the rules silently."""
    sibling = ruled / "domains" / "a"

    def stat(path):
        if path == sibling:
            raise error("no answer")
        return os.stat(path)

    monkeypatch.setattr(members, "os", types.SimpleNamespace(stat=stat))
    with pytest.raises(ConfigError, match=(
            rf"cannot tell which directory {re.escape(str(sibling))} is")):
        DomainConfig.load(ruled / "domains" / "b")
