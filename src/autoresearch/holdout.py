"""A holdout the search never sees (#38).

`confirm_independently` accepted any second `ok` row from another session or
entry, and that row was scored by the very metric the search optimised: it
guarded against one lucky execution, not against overfitting to the
evaluator. AIRA_2 keeps final selection off the search signal (fixed splits,
labels hidden from the agent); ShinkaEvolve splits public from private
metrics; Self-Harness accepts an edit only after held-out regression tests.

A domain declares `[commands] holdout`: a command that, given the search row
to judge in `$AR_HOLDOUT_ROW` (JSON), emits one ar-run-1 row with the goal's
metrics on data the search never saw, plus any private ones. Core:

* consults it only when a win is on the table -- the stop decision, the
  independent confirmation, and an explicit `ar holdout check` (and, with
  `on_promotion`, whenever the frontier has a best and the target is known)
  -- never from a read verb;
* keeps the rows and verdicts in coordinator state (`.ar/holdout/`), which no
  slot receives, and strips the holdout files out of every slot;
* shows only pass/fail and the consultation count -- no brief, board line or
  memo carries a holdout value;
* meters consultations per epoch against `max_consults`, because every peek
  leaks a little of the holdout. One config is consulted once per epoch.

A pass is `goal.is_met` on the holdout row, or `[holdout] pass_when`, an
expression over the holdout row's metrics, `objective`, `target` and
`search` (the judged row's objective).
"""
from __future__ import annotations

import json
import pathlib
import subprocess
from dataclasses import dataclass

from . import expr
from .errors import AutoresearchError, ConfigError

KEYS = {"files", "pass_when", "max_consults", "on_promotion"}


@dataclass(frozen=True)
class Settings:
    files: tuple[str, ...] = ()
    pass_when: str | None = None
    max_consults: int | None = None
    on_promotion: bool = False

    @classmethod
    def from_dict(cls, spec) -> Settings:
        unknown = set(spec) - KEYS
        if unknown:
            raise ConfigError(f"[holdout] has unknown key(s) {sorted(unknown)}; "
                              f"known: {sorted(KEYS)}")
        names = spec.get("files", [])
        if not isinstance(names, list) or not all(
                isinstance(n, str) and n and not pathlib.PurePosixPath(n).is_absolute()
                and ".." not in pathlib.PurePosixPath(n).parts for n in names):
            raise ConfigError("[holdout] files must be paths relative to the "
                              "domain root")
        pass_when = spec.get("pass_when")
        if pass_when is not None:
            if not isinstance(pass_when, str) or not pass_when.strip():
                raise ConfigError("[holdout] pass_when must be an expression")
            expr.names(pass_when)                # a syntax error fails at load
        cap = spec.get("max_consults")
        if cap is not None and (not isinstance(cap, int) or cap < 1):
            raise ConfigError("[holdout] max_consults must be a positive integer")
        on_promotion = spec.get("on_promotion", False)
        if not isinstance(on_promotion, bool):
            raise ConfigError("[holdout] on_promotion must be true or false")
        return cls(tuple(names), pass_when, cap, on_promotion)


def declared(config) -> bool:
    return "holdout" in config.commands


def files(config) -> list[str]:
    """What a slot must never receive: the holdout command's own script and
    every `[holdout] files` path."""
    if not declared(config):
        return []
    root = config.paths.root
    from .evaluator import script_token
    script = script_token(root, config.commands["holdout"])
    return list(dict.fromkeys(([script] if script else []) + list(config.holdout.files)))


def _ledger(config) -> pathlib.Path:
    return config.paths.holdout / "consults.jsonl"


def _records(config) -> list[dict]:
    path = _ledger(config)
    if not path.exists():
        return []
    out = []
    for n, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except ValueError as exc:
            # Never skipped: a dropped line is an uncounted peek.
            raise AutoresearchError(f"{path}: line {n} is not JSON ({exc}); "
                                    "repair it by hand") from exc
    return out


def _epoch(config) -> list[str]:
    from .epochs import current_key
    return list(current_key(config))


def consults(config, epoch=None) -> int:
    """Consultations in the current epoch, or in `epoch`, a key the caller
    already read."""
    epoch = _epoch(config) if epoch is None else list(epoch)
    return sum(1 for r in _records(config) if r["epoch"] == epoch)


@dataclass
class Verdict:
    passed: bool | None          # None: no verdict (not consulted, capped, failed to run)
    reason: str = ""


FAILED = ("the holdout failed on this config; its output is kept under "
          ".ar/holdout/, never shown to the search. `ar holdout check` retries")


def _verdict(record) -> Verdict:
    if record.get("failed"):
        return Verdict(None, FAILED)
    return Verdict(record["passed"], "the holdout confirms it" if record["passed"]
                   else "the holdout does not confirm it")


def _scope(row) -> list:
    """What one verdict covers (#47): the config at a clean source revision.
    Keyed by config alone, two candidates with the same knobs and different
    code shared one verdict; without a clean revision to name the code, the
    entry stands in for it."""
    provenance = row.provenance if isinstance(row.provenance, dict) else {}
    revision = str(provenance.get("source_revision") or "")
    if revision and provenance.get("source_dirty") is False:
        return ["revision", revision]
    return ["entry", revision, row.entry or ""]


def cached(config, row, target, epoch=None) -> Verdict | None:
    """This epoch's last verdict on `row`'s config against `target`, without
    consulting. A pass is a pass against a target, so a moving target is
    judged again rather than read from an older one."""
    from .noise import config_digest
    epoch = _epoch(config) if epoch is None else list(epoch)
    digest = config_digest(row)
    for record in reversed(_records(config)):
        if (record["epoch"] == epoch and record["digest"] == digest
                and record.get("target") == target
                and record.get("scope") == _scope(row)):
            return _verdict(record)
    return None


def _record(config, judged, target, session, epoch, **fields) -> None:
    from .noise import config_digest
    config.paths.holdout.mkdir(parents=True, exist_ok=True)
    with _ledger(config).open("a") as fh:
        fh.write(json.dumps({"epoch": epoch, "digest": config_digest(judged),
                             "judged": judged.id, "target": target,
                             "scope": _scope(judged),
                             "session": session, **fields},
                            sort_keys=True) + "\n")


def consult(config, row, target, session, *, retry=False, epoch=None) -> Verdict:
    """The holdout's verdict on `row`'s config against `target`: this
    epoch's record if one exists, else one consultation -- refused once
    `max_consults` is spent. A run that fails is recorded and counted like
    any peek, and is not re-run until `retry` (`ar holdout check`) asks:
    a stop decision every iteration would otherwise re-run it without
    bound. Its output goes to the ledger only; the verdict says it failed.

    The epoch is read once, before the command runs: a benchmark that moves
    under a long run must not file the verdict in the epoch that follows."""
    epoch = _epoch(config) if epoch is None else list(epoch)
    found = cached(config, row, target, epoch)
    if found is not None and not (retry and found.passed is None):
        return found
    cap = config.holdout.max_consults
    if cap is not None and consults(config, epoch) >= cap:
        raise AutoresearchError(
            f"[holdout] max_consults ({cap}) reached this epoch; every peek "
            "leaks a little of the holdout, so a person decides whether to "
            "raise it")
    command = config.commands["holdout"]
    config.policy.check_command(command)
    argv = command.split()          # run in the domain root: relative paths hold
    try:
        proc = subprocess.run(argv, cwd=config.paths.root, capture_output=True,
                              text=True, env={**_env(), "AR_SESSION": session,
                                              "AR_HOLDOUT_ROW": json.dumps(row.to_dict())})
    except OSError as exc:
        raise AutoresearchError(f"the holdout command could not start: {exc}") from exc
    from .runs import RunRecord
    try:
        if proc.returncode != 0:
            raise ValueError(f"exit {proc.returncode}")
        result = RunRecord.from_dict(json.loads(proc.stdout.strip().splitlines()[-1]))
    except (ValueError, IndexError, TypeError) as exc:
        _record(config, row, target, session, epoch, failed=True, passed=None,
                error=str(exc), stdout=proc.stdout[-2000:], stderr=proc.stderr[-2000:])
        return Verdict(None, FAILED)
    result.config = {**(result.config or {}), "holdout": True}
    passed = _passes(config, result, row, target)
    _record(config, row, target, session, epoch, passed=passed, row=result.to_dict())
    return Verdict(passed, "the holdout confirms it" if passed
                   else "the holdout does not confirm it")


def _passes(config, result, row, target) -> bool:
    goal = config.goal
    if result.status != "ok" or target is None:
        return False
    try:
        if config.holdout.pass_when is None:
            return bool(goal.is_met(result.metrics, target))
        ns = goal.namespace(result.metrics)
        ns.update(objective=goal.objective_value(result.metrics), target=target,
                  search=goal.objective_value(row.metrics))
        return bool(expr.evaluate(config.holdout.pass_when, ns))
    except Exception:             # an unreadable holdout row passes nothing
        return False


def _env():
    import os
    return dict(os.environ)


def stop_reason(config, best, target, *, session=None,
                epoch=None) -> tuple[str | None, bool]:
    """`(reason, passed)` for the stop decision on `best`.

    `reason` is None when there is nothing to hold (no holdout declared, or it
    passed); otherwise why a met target is not yet a win. With a `session`,
    the holdout is consulted if this config has no verdict yet (the loop);
    without one it is only read (`ar budget`, which never peeks). `epoch` is
    the one `best` was read in, when the caller holds it.
    """
    if not declared(config) or best is None:
        return None, False
    row = best[1]
    try:
        verdict = (consult(config, row, target, session, epoch=epoch) if session
                   else cached(config, row, target, epoch))
    except AutoresearchError as exc:
        return f"the holdout gives no verdict: {exc}", False
    if verdict is None:
        cap = config.holdout.max_consults
        if cap is not None and consults(config, epoch) >= cap:
            return (f"the holdout cannot be consulted: [holdout] max_consults "
                    f"({cap}) is spent this epoch, and a person decides "
                    "whether to raise it"), False
        return ("the holdout has not yet consulted on this config; the loop "
                "or `ar holdout check` consults it"), False
    if verdict.passed:
        return None, True
    return verdict.reason, False


def summary(config, best, target) -> dict:
    """What the search may see: the count, the cap and pass/fail."""
    verdict = cached(config, best[1], target) if best else None
    last = (None if verdict is None else "error" if verdict.passed is None
            else "pass" if verdict.passed else "fail")
    return {"consults": consults(config), "max": config.holdout.max_consults,
            "last": last}


def strip(config, slot_path, worktree: bool) -> None:
    """Remove the holdout from a slot. In a worktree the paths are marked
    skip-worktree first, so a worker's `commit -a` cannot record the deletion
    and delete the holdout from the primary on merge."""
    import shutil
    slot_path = pathlib.Path(slot_path)
    names = [n for n in files(config) if (slot_path / n).exists()
             or (slot_path / n).is_symlink()]
    if not names:
        return
    if worktree:
        try:
            tracked = subprocess.run(["git", "ls-files", "-z", "--", *names],
                                     cwd=slot_path, capture_output=True,
                                     text=True).stdout.split("\0")
            tracked = [t for t in tracked if t]
            if tracked:
                subprocess.run(["git", "update-index", "--skip-worktree", "--",
                                *tracked], cwd=slot_path, capture_output=True)
        except OSError:
            pass
    for name in names:
        target = slot_path / name
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)       # a held-out data directory
        else:
            target.unlink()


def tracked_files(config) -> list[str]:
    """Holdout files git tracks. Stripping a slot's working copy hides them
    from a casual read, but a committed file is one `git show HEAD:path`
    away in every worktree -- the holdout must be gitignored to be held out."""
    names = files(config)
    if not names:
        return []
    try:
        proc = subprocess.run(["git", "ls-files", "--", *names],
                              cwd=config.paths.root, capture_output=True, text=True)
    except OSError:
        return []
    return proc.stdout.splitlines() if proc.returncode == 0 else []
