"""Run records: the only thing that counts as a measurement.

The record this generalises has an entire failure class about results escaping
the ledger, and it is worth stating plainly because the fix is structural:

* `bin/harvest` was *documented* as the guard against a worktree vanishing with
  its data, but read only one file name, so a driver writing its own layout was
  outside the net -- 470 MB of a completed corpus survived by 11 hours of luck
  (H142).
* Undeclared dumps were invisible to harvesting (H64); the source behind a
  *confirmed* result lived only in a gitignored checkout (H39); a row could not
  say its builder had been patched, so one group could destroy a pooled
  analysis (H37, H63).
* Harvest destinations collided across sessions, so two sessions' rows
  overwrote each other (H100, H129).
* And four rows claimed a passing status with **zero** of the metric being
  optimised -- which would score as a perfect result -- because validation did
  not check that a passing run measured anything (H134).

So a result is not produced by convention and then collected. It is **returned**
through this schema, by a domain command, or it is not evidence. `metrics` must
carry every metric the goal declares, `outputs` must declare every artefact the
run produced, and `provenance` must identify what was actually built.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import pathlib
import re
import shutil
import time
import unicodedata
import uuid
from dataclasses import dataclass, field

from .errors import AutoresearchError, SchemaError

# Deliberately NOT "run-v1": the first domain to adopt this core already has a
# `schemas/run-v1.schema.json` of its own, with entirely different required
# keys. Two different schemas under one name invites appending a core record
# straight into that corpus and producing a row its own validator rejects,
# under a name that says it should pass.
SCHEMA = "ar-run-1"
OK, FAILED, INVALID = "ok", "failed", "invalid"
STATUSES = (OK, FAILED, INVALID)


def _objective_is_zero(goal, metrics) -> bool:
    try:
        return goal.objective_value(metrics) == 0
    except AutoresearchError:
        return False


@dataclass
class RunRecord:
    metrics: dict[str, float]
    session: str
    entry: str | None = None
    status: str = OK
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    schema: str = SCHEMA
    started: float = field(default_factory=time.time)
    finished: float | None = None
    config: dict = field(default_factory=dict)
    provenance: dict = field(default_factory=dict)
    outputs: list[str] = field(default_factory=list)
    cost: dict = field(default_factory=dict)
    notes: str = ""

    # -- validation -------------------------------------------------------

    def validate(self, goal=None) -> None:
        problems = self.problems(goal)
        if problems:
            raise SchemaError(
                f"run record {self.id} is invalid:\n  - " + "\n  - ".join(problems))

    def problems(self, goal=None, *, superseded=False) -> list[str]:
        """`superseded` marks a row from an earlier measurement epoch: a
        metric the goal declared since could not have been measured then."""
        out = []
        if self.schema != SCHEMA:
            out.append(f"schema is {self.schema!r}, expected {SCHEMA!r}"
                       + (" -- 'run-v1' is a different, domain-owned schema"
                          if self.schema == "run-v1" else ""))
        if self.status not in STATUSES:
            out.append(f"status {self.status!r} not in {STATUSES}")
        if not self.session:
            out.append("session is empty -- a row that cannot name its author "
                       "cannot be audited (H22)")
        for name, value in self.metrics.items():
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                out.append(f"metric {name!r} is {value!r}, not a number")
        if goal is not None:
            missing = set(goal.metrics) - set(self.metrics)
            if missing and self.status == OK and not superseded:
                out.append(
                    f"status is {OK!r} but declared metric(s) {sorted(missing)} "
                    "are absent -- a passing run must measure what the goal is "
                    "about (H134)")
            # H134 directly: a passing run whose optimised metrics are all zero
            # would score as perfect, and did, four times.
            present = {k: self.metrics[k] for k in goal.metrics if k in self.metrics}
            if self.status == OK and present and all(v == 0 for v in present.values()):
                out.append(
                    "status is 'ok' but every goal metric is zero; this scores as "
                    "a perfect result and is almost certainly a run that did "
                    "nothing (H134). Mark it 'invalid' or explain it in notes.")
            # A product objective is zero when *one* factor is: `round(T) * Q`
            # with T=0 scored a perfect 0 past the all-zero test (ecdsa H169).
            elif (self.status == OK and goal.direction == "minimise"
                  and not goal.allow_degenerate_target
                  and not missing and _objective_is_zero(goal, self.metrics)):
                out.append(
                    "status is 'ok' but the objective evaluates to zero, a "
                    "perfect score; a factor of it measured nothing (H169). "
                    "Mark it 'invalid' or explain it in notes.")
        if not self.provenance:
            out.append("provenance is empty -- a measurement with no record of "
                       "what was built cannot be reproduced or trusted (H37/H63)")
        return out

    # -- io ---------------------------------------------------------------

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> RunRecord:
        known = {f.name for f in dataclasses.fields(cls)}
        unknown = set(data) - known
        if unknown:
            raise SchemaError(
                f"run record has unknown field(s) {sorted(unknown)}; known: "
                f"{sorted(known)}. A field nobody reads is a measurement nobody "
                "will find.")
        return cls(**data)


def append(path, record: RunRecord) -> pathlib.Path:
    """Append one record to a session-owned JSONL file.

    Session-owned is the concurrency model: one writer per path, so two sessions
    can never interleave. The name is the session's, never a basename derived
    from a directory -- that fallback collided across sessions and silently
    overwrote rows (H100, H129).
    """
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(json.dumps(record.to_dict(), sort_keys=True) + "\n")
    return path


def closure_evidence(records, entry_id: str, min_ok: int) -> list[str]:
    """Valid run rows backing a `confirmed` closure, or the refusal.

    Counted by row id: two rows from the same worker are two executions, which
    is the point -- this guard is against ONE noisy or fabricated measurement
    closing an entry forever, not against proxy overfitting (that is the
    stop-level `confirm_independently`, which demands a different session or
    entry; arXiv 2507.02554 §5.3). The domain decides what makes
    re-measurement honest -- a fresh seed, a new split -- and states it in the
    entry; the core enforces only that more than one execution said so
    (CodeScientist, arXiv 2503.22708: discoveries that survived paper review
    died on replication with more samples).
    """
    ok = [r for r in records if r.entry == entry_id and r.status == OK]
    if len(ok) >= min_ok:
        return []
    return [f"confirmed requires {min_ok} valid run row(s) for {entry_id} in "
            f"the ledger; holds {len(ok)} -- run the measurement again, or "
            "lower coordinator.confirm_runs if one row really is enough"]


def faithfulness_problems(records, entry, goal, detail_anchors=()) -> list[str]:
    """Mechanical memo-vs-ledger faithfulness for a closed experiment entry.

    The failure this names is documented, not hypothetical: AgentRxiv's agents
    fabricated plausible results (arXiv 2503.18102), and CodeScientist found
    experiments whose paper claimed a discovery the code never produced
    (arXiv 2503.22708). Both are checkable against records the loop already
    retains, so they are checked mechanically, before any model is asked.

    Two checks, both over the TYPED summary the coordinator stores -- never a
    regex over the memo's free prose (failure class 3.2: prose parsed by
    regex reaches a decision), and only on `confirmed` verdicts. A legitimate
    refutation may hold only `invalid`/`failed` rows -- a configuration that
    measured but failed its validity gates still decided the bar (the source
    corpus's Tier-2 finding: three outcomes, not two) -- so demanding `ok`
    rows for a `no` would cry wolf.
    1. the entry has at least one valid run row in the ledger, OR retained
       `run_detail` legs on a settled external report (scratch benches whose
       evidence lives in retained artifacts, pvfast-stwo-simd H11);
    2. every non-trivial number in `result.summary` traces to an anchor --
       a metric value of one of the entry's rows, that row's objective value,
       the row count, a number retained in a settled `run_detail` leg, or
       arithmetic (difference/ratio) over two matched values. A number
       matching nothing is named.

    Scoping by `result.evidence_class` (pvfast-stwo-simd H10): `official`
    results carry evaluator-owned numbers measured on an external pinned host
    -- no local row can or should back them -- and `census` results are
    deliberately measurement-free. Both skip the mechanical checks entirely
    (their memo still had to exist to close); `ledger`, the default, is
    everything above.
    """
    if (entry.result is None or entry.result.disposition != "experiment"
            or entry.result.verdict != "confirmed"):
        return []
    if entry.result.evidence_class in ("official", "census"):
        return []
    rows = [r for r in records if r.entry == entry.id and r.status == OK]
    anchors = [a for a in detail_anchors if isinstance(a, float) or isinstance(a, int)]
    if not rows and not anchors:
        return [f"{entry.id}: verdict closed with no valid run row in the "
                "ledger and no settled external run_detail -- a summary "
                "nothing measured backs is not evidence"]
    out: list[str] = []
    anchor: set[float] = set()
    for a in anchors:
        anchor.add(abs(float(a)))
    for row in rows:
        anchor.update(abs(float(v)) for v in row.metrics.values())
        try:
            anchor.add(abs(goal.objective_value(row.metrics)))
        except Exception:
            pass
    if rows:
        anchor.add(float(len(rows)))
    summary = entry.result.summary
    # A comparison sentence names its baseline -- "objective 3,553,792 = -8.9%
    # on the confirmed 3,899,520" -- and the net reads decimals only, so the
    # baseline was invisible, the percentage had no pair of anchors to be
    # arithmetic over, and an honest improvement read as fabricated (sig.golf
    # H8: three ledger-backed closures, ten standing findings). A
    # comma-grouped number that matches a retained row's objective value IS
    # that baseline and joins the arithmetic pool, so the percentage is
    # verified rather than waived; one that matches nothing is left alone,
    # exactly as every other unchecked integer already is.
    ledger_objectives: set[float] = set()
    for record in records:
        if record.status != OK:
            continue
        try:
            ledger_objectives.add(abs(goal.objective_value(record.metrics)))
        except Exception:
            pass
    compare = set(anchor)
    for token in re.findall(r"\d{1,3}(?:,\d{3})+", summary):
        value = abs(float(token.replace(",", "")))
        if any(_tolerates(value, o) for o in ledger_objectives):
            compare.add(value)
    # A decimal inside a longer dotted run is part of an identifier, not a
    # measurement: `leanprover/lean4:v4.31.0` is a build tag, and reading a
    # number out of it put a version string on trial for fabrication
    # (sig.golf H8). Tokenise the whole dotted run and keep only two-group
    # decimals -- one point, one fraction -- which is every number anyone
    # writes as a measurement.
    for token in re.findall(r"\d+(?:\.\d+)+(?:[eE][+-]?\d+)?", summary):
        if token.split("e")[0].split("E")[0].count(".") != 1:
            continue
        value = abs(float(token))
        if value == 0.0:
            continue
        if any(_tolerates(value, a) for a in anchor):
            continue
        # The worker contract promises "the arithmetic from those numbers to
        # the verdict" (worker contract item 3): a difference, ratio, or
        # percentage change of two matched anchors is that arithmetic, so it
        # is accepted -- anything else cannot be traced to a measurement.
        if any(_tolerates(value, d)
               for a in compare for b in compare if a is not b
               for d in (a - b,
                         a / b if b else None,
                         (a / b - 1) * 100 if b else None,
                         (1 - a / b) * 100 if b else None)
               if d is not None):
            continue
        # Untraceable and untraceable-but-pre-registered are different
        # findings, and only the QC role (or a person) can tell which one they
        # are looking at. The number stays named either way; what changes is
        # whether the record says it was written down before the run
        # (sig.golf H23: every standing finding in this domain is a formula or a
        # fraction that its own prediction already stated).
        pre_registered = _pre_registered(entry, value)
        suffix = ("" if not pre_registered else
                  f" -- but it is stated in this entry's own {pre_registered}, "
                  f"which was written before the run")
        out.append(
            f"{entry.id}: summary number {token} matches no retained run row "
            f"metric, objective value, settled run_detail figure, or "
            f"arithmetic over them ({len(rows)} row(s), "
            f"{len(anchors)} run_detail figure(s) retained){suffix}")
    return out


def _pre_registered(entry, value: float) -> str:
    """Which of the entry's own fields already stated this number, if any.

    Compared by value with the net's tolerance, not token for token: a summary
    *reports*, so it rounds the figure its prediction stated exactly
    ("0.66391" predicted, "0.664" reported), and a clause that only fires on an
    identical spelling stays silent on the commonest shape (sig.golf H23).
    """
    for name in ("prediction", "bar"):
        for other in _numbers(getattr(entry, name, "")):
            if _tolerates(value, float(other)):
                return name
    return ""


def _numbers(text: str) -> list[str]:
    """The decimal numbers a typed field states, extracted as the net extracts.

    Compared by value with the net's own tolerance rather than token for token: a
    summary *reports*, so it rounds the figure its prediction stated exactly
    ("0.66391" predicted, "0.664" reported), and a clause that only fires on an
    identical spelling stays silent on the most common shape (sig.golf H23).
    """
    return re.findall(r"\d+\.\d+(?:[eE][+-]?\d+)?", text or "")


def _tolerates(value: float, anchor: float, rel: float = 5e-3) -> bool:
    """A summary number is a rounded REPORT of the ledger's number, not a
    byte-copy: workers write `3.01` for a ledger `3.014` and `16.7%` for a
    ratio of `0.16667`. Half a percent of relative slack absorbs ordinary
    rounding while still refusing a number invented from nothing (a
    fabrication is not `0.5%` off a real measurement -- and if it is, the QC
    model sees the named number and judges it)."""
    if anchor == 0:
        return value == 0
    return abs(value - anchor) <= rel * max(abs(value), abs(anchor))


def best_run(records, goal):
    """The best valid measurement, in whichever direction the goal wants.

    Returns `(objective_value, record)`, or None if no row is both `ok` and
    readable against this goal. Rows that cannot be scored are skipped rather
    than counted as zero -- a metric that reads as absent must not read as a
    perfect result (H134).

    This exists because the board, `ar budget` and the coordinator's stop
    decision each had their own copy of this loop and all three hardcoded `<`.
    A `direction: maximise` domain was therefore shown its *worst* row as its
    best, and the coordinator fed that row to `should_stop`, so the goal-met
    exit could never be reached.
    """
    best = None
    for record in records:
        if record.status != OK or record.problems(goal):
            continue
        try:
            value = goal.objective_value(record.metrics)
        except AutoresearchError:
            continue
        if best is None or goal.better(value, best[0]):
            best = (value, record)
    return best


def frontier(store, records, goal, entries=None):
    """`(best, excluded)` -- the record's frontier, and the best row left out.

    A row whose owning entry is declared `scaffold` is a wiring check: its
    number is real, its row belongs on the board, and it is not a finding about
    the hypothesis. Reading it as one is how a domain's headline number becomes
    a fixture for good (sig.golf H4: a wiring check at objective 4,768 outranked
    a real scheme at 3,899,520, so a 15x improvement never appeared).

    One resolver, because the board, the budget and the loop each deriving their
    own is how they came to answer different questions about one record (the H2
    shape). `excluded` is `(objective, record, reason)` for the best row left
    out (see `exclusion_reason`), so a
    caller can *name* what it dropped: a row that vanishes without a word reads
    as a frontier that did not move.

    `entries` is the store, when the caller has already read it: a verb that
    ranks several epochs reads the entries once, and every epoch is judged
    against the same ones. They must have been read AFTER `records`, or a row
    filed in between has no owner here and cannot be excluded as scaffold.
    """
    best, left_out, why, _suspect = _admit(store, records, goal, entries)
    excluded = best_run(left_out, goal)
    if excluded is not None:
        excluded = (*excluded, why[id(excluded[1])])
    return best, excluded


def standing(store, records, goal) -> dict[str, tuple[str, str]]:
    """Per row id, `(kind, reason)`: how the frontier treats each row of
    `records` (one epoch's). `kind` is the row's own status when it is not
    `ok`; for an `ok` row it is `excluded` (left out by a constraint, or a
    gain inside the noise floor), `suspect` (held for a second session,
    #39) or `ok`. The reasons are `frontier`'s own, so a view that lists
    rows cannot disagree with the board about which one it dropped."""
    _best, _left_out, why, suspect = _admit(store, records, goal)
    out = {}
    for record in records:
        if record.status != OK:
            out[record.id] = (record.status, record.notes or "")
        elif id(record) in suspect:
            out[record.id] = ("suspect", why[id(record)])
        elif id(record) in why:
            out[record.id] = ("excluded", why[id(record)])
        else:
            out[record.id] = (OK, "")
    return out


def _admit(store, records, goal, entries=None):
    """`(best, left_out, why, suspect)`: the frontier's one classification.
    `why` maps `id(record)` to the reason it was left out; `suspect` holds
    the ids of rows waiting on a second session."""
    findings, left_out, why, suspect = [], [], {}, set()
    entries = entry_index(store, entries)
    for record in records:
        reason = exclusion_reason(store, record, goal, entries)
        if reason:
            why[id(record)] = reason
            left_out.append(record)
        else:
            findings.append(record)
    if goal.noise.method == "none" and goal.suspect.k is None:
        best = best_run(findings, goal)
    else:
        # #37: groups by config, and a gain inside the floor does not move
        # the frontier. #39: a gain far past it, or far past every step so
        # far, waits for a second session. Both are named like any other
        # exclusion.
        from . import noise
        incumbent, held, suspects = noise.admit(
            goal, scored_rows(findings, goal), promoted(store))
        best = incumbent.representative(goal) if incumbent else None
        for group, reason in held + suspects:
            for _, record in group.scored:
                why[id(record)] = reason
                left_out.append(record)
        suspect = {id(r) for group, _ in suspects for _, r in group.scored}
    return best, left_out, why, suspect


def source_of(record) -> str | None:
    """Which measurement source a row came from, for counting independent
    ones (#43): core's `provenance.measured_by` -- a slot or a proven claim
    -- or None for an `unclaimed` row, which is no second source. A row from
    before the stamp is told apart by session and entry, as it always was."""
    provenance = record.provenance if isinstance(record.provenance, dict) else {}
    if "measured_by" not in provenance:
        return f"legacy:{record.session}/{record.entry}"
    by = provenance["measured_by"]
    return None if by in ("unclaimed", None, "") else str(by)


def started_at(record) -> float:
    """A row's start as a number for ordering. The measure script writes
    `started`; a string or null there must not crash every reader that
    orders rows (review of #40) -- it sorts first, as if unknown."""
    value = record.started
    return float(value) if isinstance(value, (int, float)) \
        and not isinstance(value, bool) else 0.0


def confirmation_rows(store, records, goal, entries=None) -> list[RunRecord]:
    """The rows `independent_confirmation` may read: frontier-eligible, and
    not held as suspect (#39) -- a row the frontier will not believe is not
    a second measurement of anything. `entries` as `frontier` takes it."""
    entries = entry_index(store, entries)
    eligible = [r for r in records
                if exclusion_reason(store, r, goal, entries) is None]
    if goal.suspect.k is None:
        return eligible
    from . import noise
    _, _, suspects = noise.admit(goal, scored_rows(eligible, goal), promoted(store))
    held = {id(r) for unit, _ in suspects for _, r in unit.scored}
    return [r for r in eligible if id(r) not in held]


def scored_rows(records, goal) -> list[tuple[float, RunRecord]]:
    """`(objective, record)` for every row `best_run` would consider."""
    out = []
    for record in records:
        if record.status != OK or record.problems(goal):
            continue
        try:
            out.append((goal.objective_value(record.metrics), record))
        except AutoresearchError:
            continue
    return out


def entry_index(store, entries=None) -> dict | None:
    """Every readable entry by id, read once (#46). `exclusion_reason` loaded
    the owning entry from disk per row -- 13,000 YAML parses, about 50 s, on
    a qsb-sized ledger for every frontier read. An unreadable file is simply
    absent, which is what a failed load meant there too. `entries` already
    read by the caller are indexed as they are, not read again."""
    if entries is not None:
        return {entry.id: entry for entry in entries}
    read_all = getattr(store, "read_all", None)
    if read_all is None:
        return None              # a load-only store: fall back to per-row loads
    return {entry.id: entry for entry in read_all()[0]}


def exclusion_reason(store, record, goal, entries=None) -> str | None:
    """Why a row may not stand on the frontier, or None if it may.

    Three ways, each named on the board: its entry is scaffold (sig.golf H4);
    the row itself declares `config.scaffold` -- a cost bench owned by a real
    finding (sig.golf H41); or it fails a goal constraint -- over the scorer's
    size cap, a reduced-width toy (falcon H2, ecdsa H168; #9).
    """
    entry = None
    if record.entry and entries is not None:
        entry = entries.get(record.entry)
    elif record.entry:
        try:
            entry = store.load(record.entry)
        except Exception:        # unreadable evidence is no evidence
            entry = None
    if entry is not None and getattr(entry, "scaffold", False):
        return f"scaffold entry {record.entry} -- a wiring check is not a finding"
    if (record.config or {}).get("holdout") is True:
        return "holdout row -- held-out evidence never stands on the frontier"
    if (record.config or {}).get("scaffold") is True:
        return "row declares config.scaffold -- a bench, not a finding"
    failed = goal.violated(record.metrics, record.config)
    if failed:
        return f"fails goal constraint `{failed}`"
    return None


def read_all(directory, strict: bool = False) -> list[RunRecord]:
    """Every core record under `directory`.

    A corpus reader that skips a malformed row silently is how a corpus grows
    rows nobody can explain -- so `strict=True` raises with the file and line
    named. But a domain adopting this core arrives with a corpus written to its
    own older schema (this one had 9,443 such rows), and refusing to start until
    every historical row is rewritten is not a real option. So the default is to
    read what is ours and **report what was not**: use `read_with_skipped` when
    the count matters, which is anywhere it is displayed.
    """
    return read_with_skipped(directory, strict)[0]


def _file_signature(path: pathlib.Path) -> tuple[int, int]:
    stat = path.stat()
    return (stat.st_size, stat.st_mtime_ns)


#: Per-file read cache: `(resolved directory, strict)` -> `resolved file path` ->
#: `((size, mtime_ns), records, skipped)`. `read_all` runs 3-5 times per
#: coordinator iteration, and re-parsing every JSONL each time dominated large
#: corpora. The signature is re-stat'ed per file on every call, so an append --
#: the only write rows ever get, one writer per session file (H100, H129) --
#: or any other change re-parses the whole file on the next read. A read replaces
#: its own directory's table and no other, so readers of two directories do not
#: evict each other. `strict` is part of the key: a file whose foreign rows were
#: skipped under the default reader must not satisfy a strict reader that has to
#: raise on them. Parsed errors are never cached -- a malformed line raises on
#: every call until the row is fixed. The cached records are handed out as-is: rows are read-only
#: evidence, and every writer in this codebase goes through `append`, never
#: through a record read back from disk.
_RUNS_CACHE: dict[tuple[str, bool], dict[str, tuple[tuple[int, int], list, int]]] = {}


def _read_runs_file(path: pathlib.Path, strict: bool) -> tuple[list, int]:
    """One file under the `read_with_skipped` rules: valid rows out, the
    refusal (if any) named with file and line."""
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        lineno = exc.object.count(b"\n", 0, exc.start) + 1
        raise SchemaError(f"{path}:{lineno}: {exc}") from exc
    out, skipped = [], 0
    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SchemaError(f"{path}:{lineno}: {exc}") from exc
        if not isinstance(payload, dict):
            if strict:
                raise SchemaError(f"{path}:{lineno}: run record must be a JSON object")
            skipped += 1
            continue
        if not strict and payload.get("schema") != SCHEMA:
            skipped += 1        # a foreign row: not ours to interpret
            continue
        try:
            out.append(RunRecord.from_dict(payload))
        except (SchemaError, TypeError) as exc:
            if strict:
                raise SchemaError(f"{path}:{lineno}: {exc}") from exc
            skipped += 1
    return out, skipped


def read_with_skipped(directory, strict: bool = False) -> tuple[list, int]:
    """`(records, skipped)`. The count is never dropped on the floor: a reader
    that says "12 rows" when it saw 9,455 is the ambiguity H81/H96 are about."""
    directory = pathlib.Path(directory)
    scope = (str(directory.resolve()), strict)
    if not directory.exists():
        _RUNS_CACHE.pop(scope, None)
        return [], 0
    out, skipped = [], 0
    paths = [(str(p.resolve()), p) for p in sorted(directory.glob("*.jsonl"))]
    # Prune deleted files so a same-signature recreation cannot resurrect
    # ghost rows: the signature describes bytes, not existence. The table is
    # found by the directory that listed a file, not by where the file resolves,
    # so a symlinked run file is pruned with the rest. `ar ui` reads from several
    # threads: build a new table by lookup, never iterate a shared one.
    known = _RUNS_CACHE.get(scope, {})
    _RUNS_CACHE[scope] = files = {key: known[key] for key, _ in paths if key in known}
    for key, path in paths:
        sig = _file_signature(path)
        cached = files.get(key)
        if cached is None or cached[0] != sig:
            cached = files[key] = (sig, *_read_runs_file(path, strict))
        out.extend(cached[1])
        skipped += cached[2]
    return out, skipped


def snapshot(directory) -> dict:
    """Remember inherited bytes, not just IDs: workers may only append evidence."""
    directory = pathlib.Path(directory)
    return {p.relative_to(directory): (p.stat().st_size, _digest(p))
            for p in directory.rglob("*.jsonl")}


#: Whole-file digest cache, keyed by resolved path:
#: `((size, mtime_ns), digest)`. `snapshot` runs once per worker per iteration
#: and re-hashes every inherited file whose bytes are, in practice, identical
#: across workers and iterations. The signature is re-stat'ed per call, so
#: only the hashing of unchanged bytes is avoided; the returned
#: `(st_size, digest)` structure is untouched. A truncated digest -- `size`
#: below the file's length -- describes a prefix the signature does not
#: capture, so it is computed and never cached.
_DIGEST_CACHE: dict[str, tuple[tuple[int, int], bytes]] = {}


def _digest(path, size=None):
    sig = _file_signature(path)
    # A size beyond the file's length reads to EOF, exactly like `None`.
    whole = size is None or size >= sig[0]
    key = str(path.resolve())
    cached = _DIGEST_CACHE.get(key) if whole else None
    if cached is not None and cached[0] == sig:
        return cached[1]
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while size is None or size > 0:
            chunk = stream.read(65536 if size is None else min(65536, size))
            if not chunk:
                break
            digest.update(chunk)
            if size is not None:
                size -= len(chunk)
    if whole:
        _DIGEST_CACHE[key] = (sig, digest.digest())
    return digest.digest()


#: Characters HFS+ leaves out when it compares names: `ent\u200cries` opens
#: `entries` there.
_IGNORED_IN_NAMES = dict.fromkeys(
    [*range(0x200C, 0x2010), *range(0x202A, 0x202F), *range(0x206A, 0x2070), 0xFEFF])


def _spelling(path: pathlib.Path) -> tuple[str, ...]:
    """`path`'s components, equal for any two spellings a disk may open as one.

    macOS disks ignore case and Unicode composition, so `state/ENTRIES` is
    `state/entries` there. The disk is not asked: a protected directory may not
    exist yet, which is when a planted cache is dangerous, and a domain moves
    between Linux and macOS. The accepted cost is that Linux also refuses an
    output that differs from a protected path only by spelling. A trailing dot
    or space names another file on these disks, so it is kept.
    """
    def fold(part):
        part = unicodedata.normalize("NFD", part.translate(_IGNORED_IN_NAMES))
        return unicodedata.normalize("NFD", part.casefold())
    return tuple(fold(part) for part in path.parts)


def _spellings(path: pathlib.Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """`path` as written and resolved. Both are compared: `BIN/measure` overlaps
    a `bin/measure` that is a symlink out of the domain, also on a disk where
    only the exact name resolves through the link."""
    return _spelling(path), _spelling(path.resolve())


def _overlaps(target, owned) -> bool:
    """Either path is the other or inside it, by whole components. Both are
    `_spellings`, so one output is resolved once for the whole owned set."""
    return any(a[:len(b)] == b[:len(a)] for a, b in zip(target, owned, strict=True))


def validate_output_path(root, name, lanes, protected=()) -> pathlib.Path:
    """Resolve a findings destination without crossing owned-state boundaries.

    Shared by ordinary retention and atomic evidence imports. Does not write or
    require the output to exist; callers must also validate every child path.
    """
    root = pathlib.Path(root)
    relative = pathlib.Path(name)
    if (relative.is_absolute() or ".." in relative.parts or not relative.parts
            or lanes.classify(relative.as_posix()) != "findings"):
        raise SchemaError(f"unsafe or non-findings output {name!r}")
    target = root / relative
    spellings = _spellings(target)
    if any(_overlaps(spellings, _spellings(pathlib.Path(path))) for path in protected):
        raise SchemaError(f"output overlaps coordinator state: {name!r}")
    if not target.resolve().is_relative_to(root.resolve()):
        raise SchemaError(f"output escapes owned root: {target}")
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise SchemaError(f"symlink output is not owned: {current}")
    return target


def retain_output(workspace, root, name, lanes, protected=()) -> None:
    """Copy declared findings without following links or replacing owned files."""
    workspace, root = pathlib.Path(workspace), pathlib.Path(root)
    source = validate_output_path(workspace, name, lanes)
    target = validate_output_path(root, name, lanes, protected)
    if source.is_dir():
        for child in sorted(source.iterdir()):
            retain_output(workspace, root,
                          child.relative_to(workspace).as_posix(), lanes, protected)
        return
    if not source.is_file():
        raise SchemaError(f"declared output is missing or not a file: {source}")
    if target.exists():
        if not target.is_file() or _digest(source) != _digest(target):
            raise SchemaError(f"output collision at {target}")
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation: a second worker must never replace the first's audit.
    with source.open("rb") as incoming, target.open("xb") as outgoing:
        shutil.copyfileobj(incoming, outgoing)


@dataclass
class Harvest:
    records: list[RunRecord] = field(default_factory=list)
    consumed: int = 0
    problems: list[str] = field(default_factory=list)


def harvest(directory, before, destination, *, workspace, root, goal, lanes,
            receipts, protected=()) -> Harvest:
    """Retain appended records and their declared local outputs before teardown.

    Bad rows stay in the workspace for audit, never become manufactured records.
    Callers serialize harvests and retain the workspace when problems are present.

    A row is admitted only against a receipt in `receipts` that `ar measure
    --candidate` wrote when it recorded that exact row (#36). Without one, a
    line the worker appended by hand and a measurement were indistinguishable
    -- "only toolkit-recorded rows are measurement evidence" was a sentence in
    the brief, and nothing read it.
    """
    from . import evaluator
    directory, destination = pathlib.Path(directory), pathlib.Path(destination)
    result = Harvest()
    existing = {}
    for record in read_all(destination):
        if record.id in existing and existing[record.id] != record.to_dict():
            raise SchemaError(f"conflicting existing run ID {record.id!r}")
        existing[record.id] = record.to_dict()
    paths = {p.relative_to(directory): p for p in directory.rglob("*.jsonl")}
    for relative in before.keys() - paths.keys():
        result.problems.append(f"inherited run file disappeared: {relative}")
    for relative, path in sorted(paths.items()):
        size, digest = before.get(relative, (0, None))
        if (not path.resolve().is_relative_to(workspace.resolve())
                or path.is_symlink()):
            result.problems.append(f"run file escapes owned workspace: {path}")
            continue
        if digest is not None and (path.stat().st_size < size
                                   or _digest(path, size) != digest):
            result.problems.append(f"inherited run file was rewritten: {path}")
            continue
        with path.open("rb") as stream:
            stream.seek(size)
            for lineno, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                result.consumed += 1
                try:
                    payload = json.loads(line)
                    if not isinstance(payload, dict) or not {
                            "id", "schema", "session", "metrics", "provenance"
                    } <= payload.keys():
                        raise SchemaError("missing explicit run identity or evidence fields")
                    record = RunRecord.from_dict(payload)
                    if not isinstance(record.id, str) or not record.id:
                        raise SchemaError("run ID must be a nonempty string")
                    if (not isinstance(record.metrics, dict)
                            or not isinstance(record.provenance, dict)
                            or not isinstance(record.session, str)):
                        raise SchemaError("metrics/provenance must be objects and session a string")
                    record.validate(goal)
                    unreceipted = evaluator.receipt_problem(receipts, record,
                                                            workspace)
                    if unreceipted:
                        raise SchemaError(unreceipted)
                    if not isinstance(record.outputs, list) or not all(
                            isinstance(name, str) for name in record.outputs):
                        raise SchemaError("outputs must be a list of local paths")
                    if record.id in existing:
                        if existing[record.id] != record.to_dict():
                            raise SchemaError(f"run ID collision: {record.id!r}")
                        continue
                    for name in record.outputs:
                        retain_output(workspace, root, name, lanes, protected)
                    destination.mkdir(parents=True, exist_ok=True)
                    target = destination / f"harvest-{uuid.uuid4().hex}.jsonl"
                    temporary = target.with_suffix(".tmp")
                    try:
                        temporary.write_text(json.dumps(record.to_dict(), sort_keys=True) + "\n")
                        os.link(temporary, target)
                    finally:
                        temporary.unlink(missing_ok=True)
                    existing[record.id] = record.to_dict()
                    result.records.append(record)
                except (OSError, ValueError, TypeError, AttributeError, SchemaError) as exc:
                    result.problems.append(f"{path}: appended row {lineno}: {exc}")
    return result


def noise_problems(config, store, records, entry_id) -> list[str]:
    """Why a `confirmed` closure of `entry_id` does not clear the goal's noise
    floor (#37): the current epoch's frontier rows only, scaffold and
    constraint exclusions applied, so the baseline is the one the board shows."""
    goal = config.goal
    if goal.noise.method == "none":
        return []
    from . import epochs, noise
    entries = entry_index(store)
    rows = [r for r in epochs.current_rows(config, records)
            if exclusion_reason(store, r, goal, entries) is None]
    return noise.confirmation_problems(goal, scored_rows(rows, goal), entry_id)


def promotions_dir(store) -> pathlib.Path:
    """Where `ar promote` records a person's release of a suspect row (#39):
    beside the entry store, so every frontier reader finds the same set."""
    return pathlib.Path(store.dir).parent / "promotions"


def promoted(store) -> frozenset:
    directory = promotions_dir(store)
    if not directory.is_dir():
        return frozenset()
    return frozenset(path.stem for path in directory.glob("*.json"))
