"""Measurement epochs: which rows were measured by the same instrument (#40).

When the benchmark source or the evaluator moved -- four times in one field
campaign -- old rows went on competing with new ones on a single frontier,
and a refutation made under the old evaluator could not be told from a
current one. Closures recorded no revision either (#34), so a move could not
list what it invalidated.

So every row `ar measure` records names what it was measured under: the
evaluator hash core computed (#36), the benchmark revision, the candidate's
source revision and the core version. Every closure is pinned the same way.
An epoch is a distinct `(evaluator_sha, benchmark_revision)` pair in the
ledger, numbered by first appearance. It is derived from the rows and never
stored (invariant 4), so it cannot drift from them.

The frontier, the stop decision and independent confirmation read only the
current epoch: the one the evaluator and benchmark *now* identify. Rows from
older epochs stay on the board under their own heading. Rows that predate
the stamp form an `unpinned` epoch, which is shown and never merged into a
pinned one -- except in a ledger with no stamped rows at all, where it is the
only epoch there is and the frontier reads it as before.

The source revision is stamped but is not part of the key: it moves with
every commit in the candidate tree, including record commits, so it names
where a row was measured, not which instrument measured it.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass, field

from .errors import AutoresearchError

UNPINNED = "unpinned"


def _run(config, name, cwd) -> str:
    """Stdout of a domain-declared command, stripped; checked against policy."""
    command = config.commands[name]
    config.policy.check_command(command)
    from . import evaluator
    argv = command.split()
    if not argv:
        raise AutoresearchError(f"[commands] {name} is empty")
    script = evaluator.script_token(config.paths.root, command)
    argv = [str(config.paths.root / t) if t == script else t for t in argv]
    try:
        proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True)
    except OSError as exc:
        raise AutoresearchError(f"[commands] {name} could not start: {exc}") from exc
    if proc.returncode != 0:
        raise AutoresearchError(
            f"[commands] {name} failed ({proc.returncode}): "
            f"{proc.stderr.strip()[:300]}")
    return proc.stdout.strip()


#: In-process `benchmark_revision` values by domain root: `(value, read at)`.
_REVISIONS: dict = {}
#: How long one reading of the benchmark revision stands (#46). Every board,
#: budget, close and loop read asks; a benchmark moves in days.
REVISION_TTL_SECONDS = 60.0


def benchmark_revision(config) -> str:
    """`[commands] benchmark_revision`, run in the domain root; empty when the
    domain declares none -- the evaluator hash alone then keys the epoch.

    Read at most once a minute per process (#46). A command that fails falls
    back to the last value it gave, said on stderr, so a flaky probe does not
    take `ar board` and the loop down with it; with no last value it is still
    an error -- an epoch is never guessed."""
    import json
    import sys
    try:
        return _read_revision(config)
    except AutoresearchError as exc:
        try:
            value = json.loads(_last_revision(config).read_text())["value"]
        except (OSError, ValueError, KeyError, TypeError):
            raise exc from None
        print(f"ar: {exc}; using the last known benchmark revision {value!r}",
              file=sys.stderr)
        return value


def _last_revision(config):
    return config.paths.root / ".ar" / "benchmark-revision.json"


def _read_revision(config, fresh=False) -> str:
    """The revision the command gives now, or gave within the last minute
    unless `fresh`; it raises when the command fails, with no fallback."""
    if "benchmark_revision" not in config.commands:
        return ""
    import json
    import time
    key = str(config.paths.root)
    hit = _REVISIONS.get(key)
    if hit and not fresh and time.monotonic() - hit[1] < REVISION_TTL_SECONDS:
        return hit[0]
    value = _run(config, "benchmark_revision", config.paths.root)
    _REVISIONS[key] = (value, time.monotonic())
    last = _last_revision(config)
    try:
        last.parent.mkdir(parents=True, exist_ok=True)
        last.write_text(json.dumps({"value": value}) + "\n")
    except OSError:
        pass
    return value


def source_revision(config, tree) -> tuple[str, bool | None]:
    """`(revision, dirty)` of the tree a row was measured in.

    `[commands] source_revision` when declared (run in the tree; it says
    nothing about dirtiness, so `dirty` is None). Otherwise git's HEAD and
    whether tracked files differ from it. Outside git: empty, never guessed.
    """
    if "source_revision" in config.commands:
        return _run(config, "source_revision", tree), None
    try:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tree,
                              capture_output=True, text=True)
        if head.returncode != 0:
            return "", None
        status = subprocess.run(["git", "status", "--porcelain",
                                 "--untracked-files=no"], cwd=tree,
                                capture_output=True, text=True)
    except OSError:                  # no git on PATH
        return "", None
    return head.stdout.strip(), bool(status.stdout.strip())


def current_key(config) -> tuple[str, str]:
    from . import evaluator
    return evaluator.identity(config), benchmark_revision(config)


def known_key(config, fresh=False) -> tuple[str, str] | None:
    """`current_key` for a caller that can do without it: None when the epoch
    cannot be read now. Silent, and it takes no fallback, because the reader
    that needs the epoch asks `current_key` next and says what went wrong; a
    failure here must not add a line to that, or stop a verb before it.
    `fresh` runs the revision command even inside its minute: the stop decision
    has to see a benchmark that moved a second ago."""
    from . import evaluator
    try:
        return evaluator.identity(config), _read_revision(config, fresh)
    except Exception:                # the command is domain input
        return None


def key_of(record) -> tuple[str, str] | None:
    """A row's epoch key, or None for a row that predates the stamp."""
    provenance = record.provenance if isinstance(record.provenance, dict) else {}
    sha = provenance.get("evaluator_sha")
    if not sha:
        return None
    return str(sha), str(provenance.get("benchmark_revision") or "")


def pin_key(pin) -> tuple[str, str] | None:
    if not isinstance(pin, dict) or not pin.get("evaluator_sha"):
        return None
    return str(pin["evaluator_sha"]), str(pin.get("benchmark_revision") or "")


@dataclass
class Epoch:
    label: str                       # "1", "2", ... or "unpinned"
    key: tuple[str, str] | None
    current: bool
    rows: list = field(default_factory=list)

    @property
    def first_seen(self) -> float:
        from .runs import started_at
        return min((started_at(r) for r in self.rows), default=0.0)


def segment(config, records, current=None) -> list[Epoch]:
    """Every epoch in the ledger, unpinned first, then pinned ones by first
    appearance. The current epoch is listed even with no rows yet: an
    evaluator that just changed has an empty frontier, and the board says so."""
    from .runs import started_at
    current = current_key(config) if current is None else current
    groups: dict = {}
    for record in records:
        groups.setdefault(key_of(record), []).append(record)
    pinned = sorted((k for k in groups if k is not None),
                    key=lambda k: min(started_at(r) for r in groups[k]))
    if pinned and current not in groups:
        pinned.append(current)
    out = []
    if None in groups:
        out.append(Epoch(UNPINNED, None, not pinned, groups[None]))
    for n, key in enumerate(pinned, 1):
        out.append(Epoch(str(n), key, key == current, groups.get(key, [])))
    return out


def current_rows(config, records, label=None, current=None) -> list:
    """The rows the frontier may compare: the current epoch's, or the epoch
    `label` names (`ar board --epoch`). `current` is the epoch key of a caller
    that already read it, as `segment` takes it."""
    listed = segment(config, records, current)
    if label is None:
        chosen = [e for e in listed if e.current]
        return chosen[0].rows if chosen else []
    for epoch in listed:
        if epoch.label == str(label):
            return epoch.rows
    raise AutoresearchError(
        f"no epoch {label!r}; this ledger has "
        f"{', '.join(e.label for e in listed) or 'none'} (see `ar epochs`)")


def pin(config, records, entry_id, *, source_revision_override="",
        declared_revision="") -> dict:
    """What a closure was measured under.

    The entry's latest stamped row, when it has one: that is literally the
    instrument and the tree its evidence came from. Otherwise -- a static
    closure, or rows from before the stamp -- the current epoch and core. The
    source revision is the one the closer names (`--source-revision`, or a
    worker's declared applicability), then the row's; never guessed from the
    primary's HEAD, which moves with every record commit.
    """
    from .runs import started_at
    from .skills import core_version
    own = [r for r in records if r.entry == entry_id and key_of(r) is not None]
    if own:
        latest = max(own, key=started_at)
        sha, benchmark = key_of(latest)
        revision = latest.provenance.get("source_revision") or ""
        core = latest.provenance.get("core") or ""
    else:
        sha, benchmark = current_key(config)
        revision, core = "", ""
    return {"evaluator_sha": sha, "benchmark_revision": benchmark,
            "source_revision": (source_revision_override or declared_revision
                                or revision),
            "core": core or core_version()}
