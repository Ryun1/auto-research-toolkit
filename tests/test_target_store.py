"""`refresh_seconds` holds across processes: one probe serves every reader until
the reading ages out or what it depends on changes. The target decides when a
campaign stops, so each way a stored value could be wrong has a test."""
import datetime as dt
import json
import math
import shutil
import subprocess
import sys
import time

import pytest

from autoresearch import cli, epochs, evaluator
from autoresearch.config import DomainConfig
from autoresearch.driver.loop import Coordinator
from autoresearch.errors import AutoresearchError
from autoresearch.goal import Target
from autoresearch.target_store import TargetStore
from autoresearch.ui.api import Api
from toy_brain import ToyBrain

#: Prints 1001, 1002, ... and so counts its own runs. The count sits outside
#: the script, which must keep its bytes between runs.
PROBE = """#!{python}
import pathlib
log = pathlib.Path(__file__).with_name("probe-count")
n = int(log.read_text()) + 1 if log.exists() else 1
log.write_text(str(n))
print(1000 + n)
"""


@pytest.fixture
def root(sandbox):
    (sandbox.paths.root / "bin/probe-target").write_text(
        PROBE.format(python=sys.executable))
    return sandbox.paths.root


def _probes(root):
    count = root / "bin/probe-count"
    return int(count.read_text()) if count.exists() else 0


def _read(root, **kwargs):
    """The target as a new process sees it: a freshly loaded config."""
    return cli._probe_target(DomainConfig.load(root), **kwargs)


def _stored(root):
    return json.loads((root / ".ar/target.json").read_text())


def _rewrite(root, **changes):
    (root / ".ar/target.json").write_text(json.dumps({**_stored(root), **changes}))


def _edit(path, old, new):
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


def test_two_processes_probe_once(root):
    for _ in range(2):
        proc = subprocess.run(
            [sys.executable, "-m", "autoresearch", "--domain", str(root),
             "board", "--json"], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout)["target"] == 1001.0
    assert _probes(root) == 1


def test_board_budget_loop_and_ui_share_one_reading(root, capsys):
    assert cli.main(["--domain", str(root), "board"]) == 0
    assert cli.main(["--domain", str(root), "budget"]) == 0
    capsys.readouterr()
    config = DomainConfig.load(root)
    loop = Coordinator(config, ToyBrain(config), probe_target=cli._make_probe(config))
    assert loop._target() == 1001.0
    assert Api(DomainConfig.load(root)).get("board")["target"] == 1001.0
    assert _probes(root) == 1


def test_the_loops_probe_serves_the_board(root):
    config = DomainConfig.load(root)
    loop = Coordinator(config, ToyBrain(config), probe_target=cli._make_probe(config))
    assert loop._target() == 1001.0 and _read(root) == 1001.0
    assert _probes(root) == 1


def test_a_running_process_follows_a_newer_stored_reading(root):
    """`ar ui` probed first and cannot store; the board then probed. Both must
    show the board's number, not one each until the older ages out."""
    ui = DomainConfig.load(root)
    assert cli._probe_target(ui, writable=False) == 1001.0
    assert _read(root) == 1002.0
    assert cli._probe_target(ui, writable=False) == 1002.0
    assert _probes(root) == 2


def test_a_coordinator_without_a_probe_still_records_no_target(root):
    assert _read(root) == 1001.0
    config = DomainConfig.load(root)
    assert Coordinator(config, ToyBrain(config))._target() is None


@pytest.mark.parametrize("age, probes", [(299, 1), (300, 2), (301, 2), (-1, 2)])
def test_a_reading_stands_for_refresh_seconds_and_no_longer(root, age, probes):
    """The toy declares 300. A timestamp in the future has no known age."""
    _read(root)
    at = _stored(root)["at"]
    config = DomainConfig.load(root)
    value = config.goal.target.resolve(
        cli._make_probe(config), now=at + age, store=TargetStore(config))
    assert value == 1000 + probes and _probes(root) == probes


def test_an_adopted_reading_keeps_its_own_age(root):
    """A long-running process that read the stored value at age 200 must not
    count it as new: it would serve it to age 500."""
    _read(root)
    at = _stored(root)["at"]
    config = DomainConfig.load(root)

    def resolve(age):
        return config.goal.target.resolve(
            cli._make_probe(config), now=at + age, store=TargetStore(config))
    assert resolve(200) == 1001.0
    assert resolve(301) == 1002.0


def test_the_age_counts_from_before_the_probe_ran(root):
    config = DomainConfig.load(root)
    seen = []

    def probe(command):
        seen.append(time.time())
        return 5.0
    config.goal.target.resolve(probe, store=TargetStore(config))
    assert _stored(root)["at"] <= seen[0]


def test_refresh_seconds_is_read_from_the_goal_as_it_is_now(root):
    _read(root)
    _rewrite(root, at=time.time() - 100)
    _edit(root / "goal.yaml", "refresh_seconds: 300", "refresh_seconds: 50")
    assert _read(root) == 1002.0


def test_an_edited_script_is_probed_again(root):
    _read(root)
    _edit(root / "bin/probe-target", "1000 + n", "2000 + n")
    assert _read(root) == 2002.0


def test_an_edited_script_is_probed_again_inside_one_process(root):
    config = DomainConfig.load(root)
    cli._probe_target(config)
    _edit(root / "bin/probe-target", "1000 + n", "2000 + n")
    assert cli._probe_target(config) == 2002.0


def test_a_changed_command_is_probed_again(root):
    _read(root)
    _edit(root / "goal.yaml", "source: bin/probe-target",
          "source: bin/probe-target --other")
    assert _read(root) == 1002.0


def test_a_command_with_no_script_in_the_domain_is_keyed_on_itself(root):
    outside = root.parent / "probe.py"
    outside.write_text("print(7)\n")
    _edit(root / "goal.yaml", "source: bin/probe-target",
          f"source: {sys.executable} {outside}")
    assert _read(root) == 7.0
    outside.write_text("raise SystemExit('ran again')\n")
    assert _read(root) == 7.0


def test_a_repointed_challenge_is_probed_again(root):
    """The documented probe is `exec ar challenge target`: the board it follows
    is named in domain.toml, not in the command or the script."""
    toml = root / "domain.toml"
    base = toml.read_text()
    toml.write_text(base + '\n[challenge]\nsource = "yukon"\nbenchmark = "pinning"\n')
    assert _read(root) == 1001.0 and _read(root) == 1001.0
    toml.write_text(base + '\n[challenge]\nsource = "yukon"\nbenchmark = "subset"\n')
    assert _read(root) == 1002.0


def test_a_copied_domain_does_not_inherit_the_reading(root):
    """Umbrella members have their own roots and files; a copy made with its
    `.ar/` has the file too, and must still read its own target."""
    _read(root)
    copy = root.parent / "copy"
    shutil.copytree(root, copy)
    assert _read(copy) == 1002.0
    assert _read(root) == 1001.0


@pytest.mark.parametrize("body", [
    b"", b"{", b"[]", b"null", b"\xff\xfe", b'{"value": 5}'])
def test_a_corrupt_file_is_no_cache(root, body):
    _read(root)
    (root / ".ar/target.json").write_bytes(body)
    assert _read(root) == 1002.0
    assert _stored(root)["value"] == 1002.0, "the corrupt file was not replaced"


@pytest.mark.parametrize("field, value", [
    ("value", math.nan), ("value", math.inf), ("value", "5"), ("value", True),
    ("value", None), ("value", 10 ** 400), ("at", math.nan), ("at", "now"),
    ("key", None)])
def test_a_field_that_is_not_what_was_written_is_no_cache(root, field, value):
    _read(root)
    _rewrite(root, **{field: value})
    assert _read(root) == 1002.0


def test_an_unwritable_place_is_no_cache(root):
    """A file where `.ar/` would go fails every write, whoever runs this."""
    (root / ".ar").write_text("in the way")
    assert _read(root) == 1001.0 and _read(root) == 1002.0
    config = DomainConfig.load(root)
    assert cli._probe_target(config) == cli._probe_target(config) == 1003.0


def test_a_write_leaves_only_the_file(root):
    _read(root)
    assert [p.name for p in (root / ".ar").iterdir()] == ["target.json"]


def test_a_failed_probe_refuses_and_never_serves_the_old_value(root, capsys):
    _read(root)
    (root / "bin/probe-target").write_text(
        "#!/bin/sh\necho 'probe broke' >&2\nexit 3\n")
    # Under the broken script's own key, so only its age rules the value out.
    key = TargetStore(DomainConfig.load(root)).key("bin/probe-target")
    _rewrite(root, key=key, at=time.time() - 301)
    before = _stored(root)
    with pytest.raises(AutoresearchError, match=r"failed \(3\): probe broke"):
        _read(root)
    assert _stored(root) == before
    assert cli.main(["--domain", str(root), "board", "--json"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["target"] is None
    assert err.startswith("(target unavailable: ")


def test_a_probe_that_prints_nan_is_not_stored(root):
    (root / "bin/probe-target").write_text("#!/bin/sh\necho nan\n")
    assert math.isnan(_read(root))
    assert not (root / ".ar/target.json").exists()


def test_the_ui_reads_the_stored_target_and_never_writes_it(root):
    assert Api(DomainConfig.load(root)).get("board")["target"] == 1001.0
    assert not (root / ".ar").exists()
    assert _read(root) == 1002.0
    before = (root / ".ar/target.json").read_bytes()
    assert Api(DomainConfig.load(root)).get("board")["target"] == 1002.0
    _rewrite(root, at=0)
    stale = (root / ".ar/target.json").read_bytes()
    assert Api(DomainConfig.load(root)).get("board")["target"] == 1003.0
    assert (root / ".ar/target.json").read_bytes() == stale != before


def test_challenge_target_stays_live(root, capsys):
    """A domain's probe may call this verb, so it neither reads nor writes the
    stored value."""
    _read(root)
    before = _stored(root)
    for expected in ("1002", "1003"):
        assert cli.main(["--domain", str(root), "challenge", "target"]) == 0
        assert capsys.readouterr().out.strip() == expected
    assert _stored(root) == before


def test_a_fixed_value_never_touches_the_file(root, monkeypatch):
    _edit(root / "goal.yaml", "source: bin/probe-target\n    moving: true\n"
          "    refresh_seconds: 300", "value: 42")
    monkeypatch.setattr(TargetStore, "key", None)
    monkeypatch.setattr(TargetStore, "load", None)
    assert _read(root) == 42.0
    assert not (root / ".ar").exists()


def test_with_no_probe_an_old_reading_is_not_served():
    from autoresearch.errors import GoalError
    target = Target(source="bin/probe", refresh_seconds=60)
    assert target.resolve(lambda _: 5.0, now=0) == 5.0
    assert target.resolve(now=59) == 5.0
    with pytest.raises(GoalError, match="needs a probe"):
        target.resolve(now=60)


# -- the measurement epoch -------------------------------------------------------

@pytest.fixture
def versioned(root):
    """A benchmark whose target moves with its revision: 100 under v1, 7 after."""
    _edit(root / "domain.toml", "[commands]\n",
          '[commands]\nbenchmark_revision = "cat rev"\n')
    (root / "rev").write_text("v1\n")
    (root / "bin/probe-target").write_text(
        "#!/bin/sh\necho x >> bin/probes\n"
        "case $(cat rev) in v1) echo 100;; *) echo 7;; esac\n")
    epochs._REVISIONS.clear()
    yield root
    epochs._REVISIONS.clear()


def _move_benchmark(root):
    (root / "rev").write_text("v2\n")
    epochs._REVISIONS.clear()             # a new process, or a minute later


def test_a_new_epoch_is_not_met_against_the_old_epochs_target(versioned, capsys):
    """The false win: rows measured under v2, judged against v1's target."""
    from autoresearch.runs import RunRecord, append
    assert cli.main(["--domain", str(versioned), "board"]) == 0
    _move_benchmark(versioned)
    config = DomainConfig.load(versioned)
    sha, revision = epochs.current_key(config)
    append(config.paths.runs / "s.jsonl", RunRecord(
        id="r1", metrics={"ops": 50.0, "peak": 1.0}, session="s", entry="Q1",
        provenance={"host": "local", "evaluator_sha": sha,
                    "benchmark_revision": revision}))
    capsys.readouterr()
    assert cli.main(["--domain", str(versioned), "budget"]) == 0
    out = capsys.readouterr().out
    assert "goal-met" not in out and "running" in out


def test_a_running_process_probes_again_in_a_new_epoch(versioned):
    config = DomainConfig.load(versioned)
    loop = Coordinator(config, ToyBrain(config), probe_target=cli._make_probe(config))
    assert loop._target() == loop._target() == 100.0
    assert (versioned / "bin/probes").read_text() == "x\n"
    _move_benchmark(versioned)
    assert loop._target() == 7.0


def test_an_edited_evaluator_is_a_new_epoch(root):
    config = DomainConfig.load(root)
    _read(root)
    script = root / evaluator.files(config)[0]
    script.write_text(script.read_text() + "\n# moved\n")
    assert _read(root) == 1002.0


@pytest.mark.parametrize("last_known", [True, False])
def test_an_unknown_epoch_is_no_cache_and_adds_no_output(
        versioned, capsys, monkeypatch, last_known):
    """A revision command that fails still falls back, or refuses, exactly as
    it does for a goal with a fixed target, which never asks for a key."""
    if last_known:
        _read(versioned)
        before = _stored(versioned)
    epochs._REVISIONS.clear()
    (versioned / "rev").unlink()
    probes = versioned / "bin/probes"
    probes.write_text("")
    _edit(versioned / "bin/probe-target", "case $(cat rev) in v1) echo 100;; *) echo 7;; esac",
          "echo 100")

    def output():
        code = cli.main(["--domain", str(versioned), "board"])
        out, err = capsys.readouterr()
        return code, out, err
    first, second = output(), output()
    assert first == second and probes.read_text() == "x\nx\n"
    if last_known:
        assert first[0] == 0 and "using the last known benchmark revision" in first[2]
        assert _stored(versioned) == before
    else:
        assert first[0] == 2 and "[commands] benchmark_revision failed" in first[2]
        assert not (versioned / ".ar/target.json").exists()
    monkeypatch.setattr(cli, "_probe_target", lambda config: 100.0)
    assert output() == first


# -- a pull, and a race ----------------------------------------------------------

def test_a_pull_that_fetches_shows_on_the_next_board(root, monkeypatch, capsys):
    from autoresearch import challenge
    toml = root / "domain.toml"
    toml.write_text(toml.read_text() + '\n[challenge]\nsource = "yukon"\n')
    record = [100.0]
    monkeypatch.setattr(challenge, "_fetch", lambda url, timeout: "")
    monkeypatch.setitem(challenge._PARSE, "yukon", lambda url, text, benchmark:
                        challenge.Snapshot(
                            source="yukon", challenge="c", url=url,
                            fetched_at=dt.datetime.now(dt.UTC).isoformat(),
                            record=challenge.Record(record[0])))
    monkeypatch.setattr(cli, "_make_probe", lambda config, env=None: (
        lambda command: challenge.target_value(
            *cli._challenge_params(config), config.paths.root)))

    def pull(*flags):
        assert cli.main(["--domain", str(root), "challenge", "pull", *flags]) == 0
        return capsys.readouterr().out
    pull()
    assert _read(root) == 100.0
    record[0] = 50.0
    assert ": cached" in pull()
    assert (root / ".ar/target.json").exists(), "nothing was fetched"
    assert ": fetched" in pull("--force")
    assert _read(root) == 50.0


def test_dropping_the_reading_is_never_an_error(root):
    store = TargetStore(DomainConfig.load(root))
    store.drop()
    (root / ".ar/target.json").mkdir(parents=True)
    store.drop()


def test_a_slow_older_probe_does_not_replace_a_newer_reading(root):
    config = DomainConfig.load(root)
    now = time.time()

    def slow(command):
        fast = DomainConfig.load(root)
        fast.goal.target.resolve(lambda _: 50.0, now=now - 5, store=TargetStore(fast))
        return 100.0
    config.goal.target.resolve(slow, now=now - 10, store=TargetStore(config))
    assert _stored(root)["value"] == 50.0
    assert _read(root) == 50.0


@pytest.mark.parametrize("changes", [{"at": 1000}, {"at": -5, "key": "another"}])
def test_a_later_reading_that_is_future_or_foreign_is_replaced(root, changes):
    """Both are dated after this probe began; neither says anything about it."""
    _read(root)
    now = time.time()
    _rewrite(root, **{**changes, "at": now + changes["at"]})
    config = DomainConfig.load(root)
    config.goal.target.resolve(lambda _: 5.0, now=now - 10, store=TargetStore(config))
    assert _stored(root)["value"] == 5.0
