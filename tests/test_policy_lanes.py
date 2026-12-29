import re

import pytest

from autoresearch.errors import ConfigError, PolicyError
from autoresearch.lanes import FINDINGS, SCAFFOLDING, Lanes
from autoresearch.policy import Policy

SPEC = {
    "forbidden_paths": [{"pattern": "clone/*", "reason": "origin is a public fork"}],
    "never_push_remotes": [{"pattern": "*public-fork*", "reason": "never leaves the machine"}],
    "human_only": [{"pattern": "thing submit", "reason": "irreversible, person-only"}],
    "spend_ceiling": 20,
}


def test_every_declared_rule_refuses_something():
    """H89 directly: nothing asserted the hooks refused anything, so deleting
    the enforcement left the gate green."""
    assert Policy.from_dict(SPEC).selftest() == []


def test_selftest_catches_enforcement_that_was_deleted():
    """H89 exactly: a commit deleted rule 1's enforcement and the whole gate
    stayed green, because nothing asserted the guard refused anything. Here the
    enforcement is removed and the selftest must notice."""
    p = Policy.from_dict(SPEC)
    p.check_command = lambda command: None          # enforcement deleted
    p.check_paths = lambda paths: None
    failures = p.selftest()
    assert any("human_only rule refuses nothing" in f for f in failures)
    assert any("forbidden_paths rule refuses nothing" in f for f in failures)


def test_selftest_catches_deleted_spend_enforcement():
    """The selftest proved three rule kinds but never the spend ceiling, so
    deleting check_spend left `ar policy` green (the H89 class again)."""
    class Deleted(Policy):
        def check_spend(self, amount, note=""):
            return None

    failures = Deleted(spend_ceiling=5.0).selftest()
    assert any("spend_ceiling" in f for f in failures)


def test_regex_forbidden_path_rule_refuses_real_paths():
    """A regex-shaped forbidden_paths rule was inert in enforcement yet passed
    the selftest, because probes() offers the pattern itself and fnmatch
    matched it against itself. check_paths now honors regexes like
    check_command does (H24)."""
    p = Policy.from_dict({"forbidden_paths": [
        {"pattern": r"secrets/.*\.env", "reason": "keys never leave"}]})
    with pytest.raises(PolicyError, match="forbidden_paths"):
        p.check_paths(["secrets/prod.env"])
    assert p.selftest() == []


def test_empty_pattern_is_refused_because_it_matches_everything():
    """An empty pattern reads as "disabled" and behaves as "refuse everything":
    re.search("", x) always hits. It fails in the direction nobody tests for."""
    with pytest.raises(ConfigError, match="matches every input"):
        Policy.from_dict({"human_only": [{"pattern": "", "reason": "oops"}]})


@pytest.mark.parametrize("command", [
    "thing submit",
    "thing  submit",            # normalised token stream
    "thing submit --yes",
    ["thing", "submit"],
])
def test_human_only_refuses_the_command_and_its_variants(command):
    with pytest.raises(PolicyError, match="human-only"):
        Policy.from_dict(SPEC).check_command(command)


def test_human_only_allows_unrelated_commands():
    Policy.from_dict(SPEC).check_command("thing status")


def _refuses(pattern, command):
    policy = Policy.from_dict({"human_only": [{"pattern": pattern, "reason": "r"}]})
    try:
        policy.check_command(command)
    except PolicyError:
        return True
    return False


@pytest.mark.parametrize("command", [
    "bin/submit", "./bin/submit", "/abs/bin/submit", "python bin/submit --yes",
    "bin/SUBMIT", "BIN/submit --yes", "bin//submit", "bin/./submit",
    "bin/x/../submit", ".//bin/submit", "./x/..//Bin/./Submit --yes",
    "/abs//bin/x/../submit", "env OUT=x bin//submit", "run --with=bin//submit",
    "'bin//submit'", ["bin//submit", "--yes"],
])
def test_human_only_refuses_every_spelling_of_a_path(command):
    """`bin/SUBMIT` runs `bin/submit` on a macOS disk, and `bin//submit` does
    everywhere; the rule was matched by the exact text of the command."""
    assert _refuses("bin/submit", command)


@pytest.mark.parametrize("pattern, command", [
    ("bin/sub*", "bin//SUBMIT"),                         # glob
    ("*/submit", "a/x/../SUBMIT"),
    ("./bin/submit", "bin/submit --yes"),                # literal, as written
    ("bin//submit", "bin/submit"),
    ("BIN/Submit", "bin/submit"),
    (r"^bin/submit\s+--now$", "./bin//SUBMIT --now"),    # regex
    (r"^\./bin/submit\b", ".//bin/Submit"),
    (r"bin/(submit|publish)", "bin/./publish"),
    ("gh issue create", "GH issue create"),              # no path at all
    ('--title "x"$', 'gh --TITLE "x"'),                  # only the raw text has quotes
])
def test_each_reading_of_a_rule_holds_for_every_spelling(pattern, command):
    assert _refuses(pattern, command)


def test_ignoring_case_drops_no_refusal():
    """`[^a]bin` refuses `Abin` when case counts and not when it is ignored."""
    assert _refuses("[^a]bin", "Abin")


@pytest.mark.parametrize("command", [
    # what the scaffold and README show
    "bin/measure", "bin/score", "bin/probe-target", "python -u bin/probe.py",
    "uv run bin/probe.py", "bin/ar board", "bin/ar measure --candidate ../toy-session-x",
    "ar close H1 fixed --memo inbox/m.md --summary 'fixed in a//b'",
    "ar --domain ./domains/a validate", "ar init . --name widgets",
    'pip install "autoresearch @ git+https://github.com/Ryun1/auto-research-toolkit@main"',
    # a URL is not a path on this disk, alone or as a value
    "curl https://host/x/../../bin/submit-form", "fetch --url=https://host/a//b/../../submit",
    "bin/submitter", "bin/submit-dry-run/../measure", "bash bootstrap.sh",
])
@pytest.mark.parametrize("pattern", [
    "bin/submit --final", r"^bin/submit(\s|$)", "./b*/submit", "/bin/submit",
    "submit", "gh issue create"])
def test_a_rule_does_not_refuse_ordinary_commands(pattern, command):
    """Whatever today's reading of the exact text allows, no respelling of an
    ordinary command makes refused."""
    if not re.search(pattern, command):
        assert not _refuses(pattern, command)


def test_a_url_keeps_its_spelling():
    """Collapsed, `https://h/a/../submit` would read as `https:/h/submit`."""
    assert not _refuses(r"https:/h", "curl https://h/a/../submit")
    assert not _refuses(r"^curl --url=x$", "curl --url=https://h/../../x")


def test_the_dot_of_a_glob_is_not_dropped():
    """`./b*` is a program in this directory, never `bash`."""
    assert not _refuses("./b*", "bash x")
    assert _refuses("./b*", "./b.sh")


@pytest.mark.parametrize("pattern, refused, allowed", [
    ("*/deploy", ["bin/deploy", "bin//DEPLOY", "a/b/deploy", "bin/deploy --now",
                  "./deploy --now", "sudo bin/x/../deploy a b"],
     ["deploy", "bin/deployer", "bin/deployer --now", "ls bin"]),
    ("*/deploy *", ["bin/deploy --now"], ["bin/deployer"]),
    ("**/x/[ab]", ["bin/x/a"], ["bin/x/c"]),
])
def test_a_glob_that_is_not_a_regex_is_read_as_a_glob(pattern, refused, allowed):
    """`*/deploy` raised `re.error` on every command it does not match."""
    for command in refused:
        assert _refuses(pattern, command)
    for command in allowed:
        assert not _refuses(pattern, command)


@pytest.mark.parametrize("pattern", [
    "*/deploy", "**/deploy", "./**/deploy", "*//deploy", "*/./deploy",
    "*/x/../deploy", "/**/deploy", "**/bin/**/deploy", "?*/deploy", "*/[dD]eploy"])
@pytest.mark.parametrize("command", [
    "bin/deploy", "./bin/deploy", "bin//deploy", "bin/./deploy", "BIN/DEPLOY",
    "bin/x/../deploy", "/abs/bin/deploy", "sudo ./bin/deploy", "env X=1 bin/deploy",
    "'bin/deploy'", 'bash -c "bin/deploy; ls"', 'bash -c "bin//deploy  --now"'])
def test_a_glob_names_a_command_wherever_it_stands(pattern, command):
    """A regex is open at both ends; the glob had to match the whole command."""
    for rest in ("", " --now", ";ls", "; ls", "&&ls", ">log", "|tee", ")"):
        assert _refuses(pattern, command + rest)


@pytest.mark.parametrize("command", [
    "bin/deployer", "bin/deployer --now", "bin/deploy-all", "bin/deploy.md",
    "bin/deploy_all;ls", "bin/redeploy", "bin/deploy/run", "ls bin", "deployer"])
@pytest.mark.parametrize("pattern", ["*/deploy", "**/deploy", "./**/deploy"])
def test_a_glob_does_not_name_a_longer_name(pattern, command):
    assert not _refuses(pattern, command)


@pytest.mark.parametrize("pattern, command", [
    ("**/deploy  --prod", "bin/deploy --prod x"), ("*/deploy '*'", "bin/deploy x"),
    ("bin/**/deploy", "bin/deploy --now"), ("**/deploy", "deploy --now"),
    ("*/deploy --env=", "bin/deploy --env=prod"), ("*/[!d]eploy", "bin/Deploy;ls"),
    ("./b**", "cd x; ./bar")])
def test_a_glob_is_respelled_as_a_command_is(pattern, command):
    assert _refuses(pattern, command)


def test_the_dot_of_a_glob_with_two_stars_is_not_dropped():
    assert not _refuses("./b**", "bash x")


def _stops(pattern, path):
    policy = Policy.from_dict({"forbidden_paths": [{"pattern": pattern, "reason": "r"}]})
    try:
        policy.check_paths([path])
    except PolicyError:
        return True
    return False


@pytest.mark.parametrize("pattern, path", [
    ("*/secrets", "a/secrets/key"), ("*/secrets", "a/b/secrets"),
    ("**/secrets/", "a/secrets/key"), ("**/secrets/", "secrets/key"),
    ("**/secrets/*", "secrets/key"), ("a/**/b", "a/b/c"), ("./**/secrets", "a/secrets/k"),
    ("*.env", ".env"), (".env", ".env"), ("*.env", "./.env"), ("*.env", "a/.env"),
    (r"^\.github/", ".github/x"), ("*.pem", "a//b/../k.pem"), ("*.pem", "k.PEM"),
    ("*/./secrets", "a/secrets/key"), ("*/x/../secrets", "a/./secrets"),
    # Refused before a leading dot was kept, and still.
    ("docs/x", "../docs/x"), ("docs/x", ".docs/x"), ("env", ".env"),
    ("docs/*", "/docs/x"), ("*.pem", "../k.pem")])
def test_a_forbidden_path_is_refused_with_what_lies_inside(pattern, path):
    assert _stops(pattern, path)


@pytest.mark.parametrize("pattern, path", [
    ("*/secrets", "a/secrets.md"), ("*/secrets", "secrets"), ("*/secrets", "a/mysecrets"),
    ("**/secrets/", "a/secretsmanager/x"), ("*.pem", "a.pem.md"), ("a/**/b", "a/bc")])
def test_a_forbidden_glob_does_not_name_a_longer_name(pattern, path):
    assert not _stops(pattern, path)


@pytest.mark.parametrize("pattern", ["/docs", "../docs", "./docs"])
def test_a_path_nobody_stages_does_not_prove_a_rule(pattern):
    """Matched from the repository's root, `/docs` never comes."""
    assert "refuses nothing" in Policy.from_dict({"forbidden_paths": [
        {"pattern": pattern, "reason": "r"}]}).selftest()[0]


def test_a_glob_that_is_not_a_regex_does_not_hide_the_next_rule():
    policy = Policy.from_dict({"human_only": [
        {"pattern": "*/deploy", "reason": "r"},
        {"pattern": r"^send\s", "reason": "the second rule"}]})
    with pytest.raises(PolicyError, match="the second rule"):
        policy.check_command("send it")


def test_a_forbidden_glob_that_is_not_a_regex_is_read_as_a_glob():
    policy = Policy.from_dict({"forbidden_paths": [
        {"pattern": "*.pem", "reason": "keys"}]})
    policy.check_paths(["src/a.py"])
    with pytest.raises(PolicyError, match="keys/a.pem"):
        policy.check_paths(["src/a.py", "keys/a.pem"])
    assert policy.selftest() == []


@pytest.mark.parametrize("kind", ["human_only", "forbidden_paths"])
@pytest.mark.parametrize("pattern", [
    "bin/(submit|send", "bin/(submit|send *", r"*\.pem", "bin/[submit",
    "bin/[z-a]", "+submit", "submit{99999999999999999999}"])
def test_a_broken_regex_that_refuses_nothing_is_reported(kind, pattern):
    """It equals its own text, which nobody types: that proved it before."""
    spec = {"pattern": pattern, "reason": "r"}
    failures = Policy.from_dict({kind: [spec]}).selftest()
    assert len(failures) == 1
    assert f"{kind} rule refuses nothing" in failures[0]
    assert "not a valid regex" in failures[0]


@pytest.mark.parametrize("pattern", ["*/deploy", "*/deploy *", "**/x/[ab]",
                                     "*.pem", "?*/a", "*/[!a]b", "**/x/"])
def test_a_working_glob_is_not_reported(pattern):
    for kind in ("human_only", "forbidden_paths"):
        assert Policy.from_dict(
            {kind: [{"pattern": pattern, "reason": "r"}]}).selftest() == []


def test_an_example_settles_whether_a_glob_works():
    def failures(example):
        return Policy.from_dict({"human_only": [{
            "pattern": "*/deploy (prod)*(", "reason": "r",
            "example": example}]}).selftest()
    assert failures("bin/deploy (prod) (") == []
    assert "refuses nothing" in failures("bin/deploy prod")[0]


def test_another_rules_refusal_does_not_prove_a_rule():
    policy = Policy.from_dict({"human_only": [
        {"pattern": "submit", "reason": "works"},
        {"pattern": "bin/(submit|send", "reason": "broken"}]})
    failures = policy.selftest()
    assert len(failures) == 1 and "-- broken" in failures[0]


def test_forbidden_path_refused():
    with pytest.raises(PolicyError, match="forbidden_paths"):
        Policy.from_dict(SPEC).check_paths(["clone/results.tsv"])


def test_push_to_never_push_remote_refused():
    with pytest.raises(PolicyError, match="refused"):
        Policy.from_dict(SPEC).check_push("origin", "git@github.com:x/public-fork.git")


def test_spend_ceiling():
    p = Policy.from_dict(SPEC)
    p.check_spend(19.99)
    with pytest.raises(PolicyError, match="ceiling"):
        p.check_spend(20.01)


def test_a_rule_without_a_reason_is_refused():
    """A never-rule with no stated reason is one the next agent deletes."""
    with pytest.raises(ConfigError, match="no reason"):
        Policy.from_dict({"forbidden_paths": ["clone/*"]})


def test_lanes_default_deny():
    lanes = Lanes("^(data/runs|inbox|docs|state)/")
    assert lanes.classify("inbox/memo.md") == FINDINGS
    assert lanes.classify("bin/close") == SCAFFOLDING
    assert lanes.classify("newtoplevel/x") == SCAFFOLDING     # default-deny


def test_mixed_branch_is_detected_and_explained():
    lanes = Lanes("^(inbox)/")
    assert lanes.is_mixed(["inbox/a.md", "bin/b"])
    assert "MIXED" in lanes.explain(["inbox/a.md", "bin/b"])
    assert not lanes.is_mixed(["inbox/a.md", "inbox/b.md"])


def test_bad_regex_is_refused_at_load():
    with pytest.raises(ConfigError, match="not a valid regex"):
        Lanes("^(unclosed")


def test_the_shipped_domain_does_not_publish_per_machine_state(toy):
    """The claim lock is a single-filesystem primitive: its holder and pid mean
    nothing on another machine, and committing it hands the next machine a lock
    it cannot diagnose. A `state/` prefix in the findings lane published it."""
    assert toy.lanes.classify("state/entries/Q1.yaml") == FINDINGS
    assert toy.lanes.classify("state/iterations/0001.json") == FINDINGS
    assert toy.lanes.classify("state/claims/lock") == SCAFFOLDING
