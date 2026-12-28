"""Native coordinator handoff. No model dispatch and no sandbox promise.

Assignments reserve a finite run allocation before a workspace is exported.
Completion uses the same harvest and verdict path as core workers. Workspaces
remain retained until an explicit operator recovery; cancellation never deletes
unharvested evidence. Receipts survive interruption between entry and ledger IO.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import shlex
from pathlib import Path

from . import attempts, budget, evaluator, holdout, runs, tamper
from .claims import Claims, Lock
from .entries import Event, Store
from .errors import AutoresearchError
from .workspaces import Pool

OUTPUT_CONTRACT = {
    "verdict": "confirmed|refuted|blocked|inconclusive",
    "memo": "workspace-relative findings path",
    "summary": "what was established against the entry bar",
    "closure_kind": "mechanism|slope|cell (refutations)",
    "reopen_condition": "required for slope/cell",
    "disposition": "optional experiment|superseded|already-shipped; default experiment",
    "evidence_class": "optional ledger|official|census; omitted reads as unlabelled and faces the full checks, as ledger does -- official "
                      "(evaluator-owned numbers) and census (measurement-free work) "
                      "skip the ledger-row replication and faithfulness checks",
    "run_detail": "optional list of retained evidence legs (run, what, result, "
                  "loadavg_1m); a confirmed summary may trace its numbers to the "
                  "figures retained here",
    "applicability": "optional context object: baseline, source_revision, workload, hardware, parameters",
    "runs": "nonnegative integer; retained measurement evidence required",
    "gpu_hours": "finite nonnegative measured usage",
    "verification": {"reread": True, "claims_checked": ["each verified claim"],
                     "corrections": ["each correction"]},
}


def _lock(config, identity, session):
    return Lock(attempts.directory(config) / identity / "handoff.lock", session,
                stale_after=config.budgets.get("claim_lock_stale_seconds", 900))


def _workspace(config, row):
    pool = Pool(config, row["session"])
    receipt = pool.inspect(row["workspace_name"])
    if receipt["holder"] != row["session"] or not receipt["exists"]:
        raise AutoresearchError("assignment workspace is missing or belongs to another owner")
    path = Path(receipt["path"])
    if str(path) != row["workspace"]:
        raise AutoresearchError("assignment workspace identity changed")
    return path


def assign(config, entry_id, session, seconds, max_runs, token=None):
    row = attempts.reserve(config, entry_id, session, seconds, kind="external",
                           units=max_runs, token=token)
    name = "external-" + row["id"]
    with _lock(config, row["id"], session):
        with attempts.claims(config, session)._lock():
            attempts.live_claim(config, row)
            row.update(workspace_name=name, workspace=str(config.paths.workspaces / name))
            attempts.save(config, row)
        pool = Pool(config, session)
        try:
            slot = pool.acquire(name)
            pool.retain(name, "external assignment evidence; recover only after reviewing receipt")
            # Where the worker starts: a confirmed completion's diff since
            # here is scanned for tamper-shaped hunks (#39).
            base = (tamper.base_of(slot.path) if slot.kind == "worktree" else None)
            relative = config.paths.runs.relative_to(config.paths.root)
            before = runs.snapshot(slot.path / relative)
            entry = Store(config.paths.entries).load(entry_id)
            with attempts.claims(config, session)._lock():
                attempts.live_claim(config, row)
                row.update(status="assigned", base=base,
                           snapshot={str(k): [v[0], v[1].hex()] for k, v in before.items()},
                           brief=dataclasses.asdict(entry),
                           scopes={"root": str(slot.path), "workspace": str(slot.path)},
                           # The one way a run counts (#36): measured from the
                           # primary checkout against this workspace, leaving
                           # the receipt `complete` checks for every row.
                           record_command=shlex.join([
                               "ar", "--domain", str(config.paths.root),
                               "--session", session, "measure",
                               "--candidate", str(slot.path),
                               "--entry", entry_id, "--"]),
                           ceiling={"runs": max_runs, "seconds": row["timeout_seconds"],
                                    "expires": (dt.datetime.fromisoformat(row["created"]) +
                                                dt.timedelta(seconds=row["timeout_seconds"])).isoformat()},
                           output_contract=OUTPUT_CONTRACT,
                           policy={"human_only": [dataclasses.asdict(rule) for rule in config.policy.human_only],
                                   "enforcement": "external coordinator must enforce policy; handoff is not a sandbox",
                                   "submissions": "human-gated; no submission is performed by this protocol"})
                attempts.save(config, row)
            return row
        except BaseException as exc:
            # The reservation and any created workspace stay available to cancel/recover.
            with attempts.claims(config, session)._lock():
                row["setup_error"] = str(exc)
                attempts.save(config, row)
            raise


def _receipt(entry, identity, kind):
    for event in reversed(entry.history):
        if event.kind != kind:
            continue
        try:
            data = json.loads(event.detail)
        except (ValueError, TypeError):
            continue
        if data.get("assignment") == identity:
            return data
    return None


def _appended(config, row, workspace, before):
    directory = workspace / config.paths.runs.relative_to(config.paths.root)
    records = []
    for path in sorted(directory.rglob("*.jsonl")):
        if path.is_symlink() or not path.resolve().is_relative_to(workspace.resolve()):
            raise AutoresearchError("run evidence escapes assignment workspace")
        size, digest = before.get(path.relative_to(directory), (0, None))
        if digest is not None and (path.stat().st_size < size or runs._digest(path, size) != digest):
            raise AutoresearchError("inherited run evidence changed")
        with path.open("rb") as stream:
            stream.seek(size)
            for line in stream:
                if not line.strip():
                    continue
                try:
                    record = runs.RunRecord.from_dict(json.loads(line))
                    record.validate(config.goal)
                except (ValueError, TypeError) as exc:
                    raise AutoresearchError(f"malformed assignment evidence: {path}") from exc
                if record.session != row["session"] or record.entry != row["entry"]:
                    raise AutoresearchError("evidence must match assignment entry and session")
                records.append(record)
    if len({r.id for r in records}) != len(records):
        raise AutoresearchError("duplicate run IDs in assignment evidence")
    return directory, records


def _fold_back_verdict(config, identity, entry_id, verdict):
    """Fold an externally-settled verdict into the iteration record that
    dispatched it.

    A handoff iteration otherwise reads `confirmed=0` forever -- the verdict
    was applied in another process, and the yield floor reads only iteration
    records -- so a native loop that is actually repaying its machine time
    gets stopped for yielding nothing. The record is the campaign's ledger:
    updating the entry it dispatched from `assigned` to the settled verdict
    is what makes the record true, not an amendment of it.
    """
    for path in sorted(config.paths.iterations.glob("*.json")):
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            continue          # an unreadable record is refused loudly at startup
        if identity not in (record.get("attempt_ids") or []):
            continue
        verdicts = record.get("verdicts") or {}
        if verdicts.get(entry_id) != "assigned":
            return
        verdicts[entry_id] = verdict
        record["verdicts"] = verdicts
        if record.get("stop") == "native-handoff":
            # The stop line is what the board shows; left as written it kept
            # counting an assignment that was settled or cancelled (#17).
            left = sum(1 for v in verdicts.values() if v == "assigned")
            record["stop_detail"] = (
                f"{left} assignment(s) outstanding: settle with `ar external "
                "complete`, then run `ar loop` again" if left else
                "every assignment settled: run `ar loop` again")
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        try:
            temporary.write_text(json.dumps(record, indent=2, default=str))
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        return


def _refresh_views(config) -> None:
    """Re-write the generated views after complete/cancel mutate an entry.

    Both paths change entry status and claim state through `_apply_verdict`
    or claim release, and `ar validate` refuses a view that disagrees with
    the records -- the same failed-validate-between-mutation-and-read cost
    the CLI's mutating verbs exist to prevent, on the native-dispatch path.
    """
    from . import render
    render.write_views(config, Store(config.paths.entries).all())


def complete(config, identity, session, report):
    """Settle an external assignment: retain its evidence, apply the verdict.

    Transactional by construction: every check that can reject the completion
    -- workspace evidence, usage accounting, harvest, memo retention, run
    allocation -- runs BEFORE the `completing` state and the prepared report
    are persisted. A rejected completion therefore leaves the assignment still
    actionable, and a corrected report simply re-runs this command; the harvest
    and retention steps deduplicate, so a retry never double-retains. A row
    that does reach `completing` (a crash between retention and settlement) is
    recovered by re-running this command with the prepared report, or by
    `external cancel --confirm-inactive`, which refuses only terminal rows.
    The one rejection after the `completing` persist -- a close-gate refusal
    inside verdict application -- applies no verdict: the claim is kept, the
    row reverts to assigned with no receipt written, and a corrected report
    re-runs this command (H9).
    """
    # Loaded here, not at the top: every verb registers this module's parser and
    # only this one needs the coordinator. Before any write, so a failed import
    # cannot strand a row in `completing`.
    from .driver.loop import Coordinator, Phase

    if not isinstance(report, dict):
        raise AutoresearchError("completion report must be a JSON object")
    with _lock(config, identity, session):
        row = attempts.load(config, identity, session)
        if row["kind"] != "external":
            raise AutoresearchError("not an external assignment")
        if row["status"] == "completed":
            if row.get("verdict") == "refused":
                # Legacy H9 poison: a close-gate refusal used to settle the
                # row completed/refused behind a verdict-shaped receipt, which
                # no retry could get past. A refusal applied no verdict, so a
                # corrected report re-opens the row; if the era's refusal also
                # released the claim, live_claim below names it and cancel +
                # re-assign is the protocol path out.
                row.update(status="assigned", verdict=None, report=None)
                attempts.save(config, row)
            elif row.get("report") != report:
                raise AutoresearchError("assignment already completed with a different report")
            else:
                return row
        if row["status"] in attempts.TERMINAL or row["status"] == "cancelling":
            raise AutoresearchError("assignment is not completable")
        if row.get("report") is not None and row["report"] != report:
            raise AutoresearchError("completion already prepared with a different report")
        store = Store(config.paths.entries)
        # A `refused` receipt is legacy poison (pre-H9 refusal path): a
        # refusal applied no verdict, so it must never settle a retry.
        committed = _receipt(store.load(row["entry"]), identity, "external-complete")
        if committed and committed.get("verdict") != "refused":
            return attempts.settle(config, identity, session, "completed",
                                   consumed=row["charged_runs"], run_ids=row["run_ids"],
                                   verdict=committed["verdict"])
        # Read-only validation first (outside the claims lock): nothing below
        # mutates the assignment, so any rejection here leaves it untouched.
        workspace = _workspace(config, row)
        before = {Path(k): (v[0], bytes.fromhex(v[1])) for k, v in row["snapshot"].items()}
        directory, observed = _appended(config, row, workspace, before)
        try:
            reported = budget.usage_number(report.get("runs", 0))
            gpu_hours = budget.usage_number(report.get("gpu_hours", 0))
        except (ValueError, TypeError) as exc:
            raise AutoresearchError(f"invalid completion usage: {exc}") from exc
        if reported != int(reported) or reported > len(observed) or (gpu_hours and not observed):
            raise AutoresearchError("reported usage lacks retained measurement evidence")
        measured_gpu_hours = 0.0
        for record in observed:
            try:
                measured_gpu_hours += budget.usage_number(record.cost.get("gpu_hours", 0))
            except (ValueError, TypeError, AttributeError) as exc:
                raise AutoresearchError(f"invalid measurement GPU usage for {record.id}: {exc}") from exc
        gpu_hours = max(gpu_hours, measured_gpu_hours)
        paths = config.paths
        drifted = evaluator.drift(config, workspace)
        if drifted and not evaluator.may_edit(config, row["entry"]):
            raise AutoresearchError(
                f"the assignment workspace edited the evaluator ({', '.join(drifted)}); "
                "only harness debt may change what scores a run. Evidence retained, "
                "restore the files or cancel")
        protected = (paths.entries, paths.claims, paths.runs, paths.iterations, paths.workspaces,
                     attempts.directory(config), paths.receipts, paths.holdout,
                     *Store(paths.entries).private,
                     *(paths.root / name for name in evaluator.files(config)),
                     *(paths.root / name for name in holdout.files(config)))
        with attempts.claims(config, session)._lock():
            attempts.live_claim(config, row)
            if dt.datetime.now(dt.UTC) > dt.datetime.fromisoformat(row["ceiling"]["expires"]):
                raise AutoresearchError("assignment deadline exhausted; cancel and preserve evidence")
            harvest = runs.harvest(directory, before, paths.runs, workspace=workspace,
                                   root=paths.root, goal=config.goal, lanes=config.lanes,
                                   receipts=paths.receipts, protected=protected)
            if harvest.problems:
                raise AutoresearchError("; ".join(harvest.problems))
            if report.get("memo"):
                runs.retain_output(workspace, paths.root, report["memo"], config.lanes, protected)
            charged = max(1, len(observed), reported)
            if charged > row["reserved_runs"]:
                raise AutoresearchError("assignment exceeded its run allocation; evidence retained, cancel required")
            # Transactional point: the completing state and the prepared report
            # are persisted only now -- past every check that can reject the
            # completion -- so a refusal above leaves the assignment actionable.
            row.update(status="completing", report=report,
                       run_ids=sorted(r.id for r in observed),
                       charged_runs=charged, gpu_hours=gpu_hours)
            attempts.save(config, row)
            # No constructor/model invocation: reuse only the ordinary verdict application.
            coordinator = Coordinator.__new__(Coordinator)
            coordinator.config, coordinator.session = config, session
            coordinator.store = store
            # Pinned to the claim this assignment recorded (#33): the claim's
            # token went to whoever ran `ar claim`, not to this process.
            coordinator.claims = Claims(store, config, session,
                                        pinned={row["entry"]: row["claim_at"]})
            phase = Phase("external-complete")
            hunks = (tamper.scan_tree(config, workspace, row["base"])
                     if report.get("verdict") == "confirmed" and row.get("base")
                     else None)
            verdict = coordinator._apply_verdict_locked(row["entry"], report, phase,
                                                        receipt_id=identity,
                                                        release_on_refuse=False)
            if verdict == "confirmed" and hunks:
                # The claims lock is already held here, so the event is written
                # directly rather than through the coordinator's helper.
                phase.detail.append(f"{row['entry']}: tamper-shaped hunks (for QC "
                                    "and a person to read; they decide nothing):")
                phase.detail.extend(f"{row['entry']}:   {hunk}" for hunk in hunks)
                closed = store.load(row["entry"])
                closed.history.append(Event(attempts.now(), "tamper-scan", session,
                                            tamper.event_detail(hunks)))
                store.save(closed)
            if verdict == "refused":
                # H9: the close gate refused the report; no verdict was
                # applied. The claim is kept and the row returns to assigned
                # without settling, so a corrected report re-runs this command
                # -- the same transactional contract as every earlier check.
                # Settling completed/refused here is what poisoned retries.
                row.update(status="assigned", verdict=None, report=None,
                           detail=phase.detail)
                attempts.save(config, row)
                return row
            row.update(verdict=verdict, detail=phase.detail)
            attempts.save(config, row)
            _fold_back_verdict(config, identity, row["entry"], verdict)
        return attempts.settle(config, identity, session, "completed",
                               consumed=row["charged_runs"], run_ids=row["run_ids"], verdict=verdict)


def cancel(config, identity, session, reason, *, confirm_inactive=False):
    if not reason.strip() or not confirm_inactive:
        raise AutoresearchError("cancel requires a reason and explicit inactive-worker confirmation")
    with _lock(config, identity, session):
        with attempts.claims(config, session)._lock():
            row = attempts.load(config, identity, session)
            if row["kind"] != "external":
                raise AutoresearchError("not an external assignment")
            if row["status"] == "cancelled":
                return row
            if row["status"] in attempts.TERMINAL:
                raise AutoresearchError("assignment already settled")
            owner = attempts.claims(config, session)
            entry = owner.store.load(row["entry"])
            # A `refused` receipt is legacy poison (pre-H9 refusal path): a
            # refusal applied no verdict, so cancel stays a protocol path out.
            committed = _receipt(entry, identity, "external-complete")
            if committed and committed.get("verdict") != "refused":
                raise AutoresearchError("completion already applied; retry complete with its prepared report")
            row.update(status="cancelling", reason=reason)
            attempts.save(config, row)
            if entry.claim and entry.claim.session == session and entry.claim.at == row["claim_at"]:
                owner.release_locked(row["entry"], reason, expected_claim_at=row["claim_at"],
                                     event=Event(attempts.now(), "external-cancel", session,
                                                 json.dumps({"assignment": identity})))
            # A stale assignment may settle its own ledger, never release a successor claim.
            row.update(status="cancelled", finished=attempts.now())
            attempts.save(config, row)
            _fold_back_verdict(config, identity, row["entry"], "cancelled")
            return row


def _command(args):
    config = attempts._config(args)
    if args.external_action == "assign":
        row = assign(config, args.entry, args.session, args.timeout, args.max_runs,
                     token=getattr(args, "claim_token", None))
    elif args.external_action == "complete":
        try:
            report = json.loads(Path(args.report).read_text())
        except (OSError, ValueError) as exc:
            raise AutoresearchError(f"unreadable completion report: {exc}") from exc
        row = complete(config, args.id, args.session, report)
        _refresh_views(config)   # complete applied a verdict: views must match
    elif args.external_action == "cancel":
        row = cancel(config, args.id, args.session, args.reason,
                     confirm_inactive=args.confirm_inactive)
        _refresh_views(config)   # cancel releases the claim: views must follow
    elif args.external_action == "reap":
        row = attempts.reap_assignment(config, args.id, args.session,
                                       ttl_hours=args.ttl_hours,
                                       why=args.why or "")
        print(f"assignment {row['id']} on {row['entry']} REAPED ACROSS SESSIONS "
              f"by {args.session!r} (it belonged to {row.get('reaped_from')!r}): "
              f"{row.get('reason')}")
        _refresh_views(config)
    elif args.external_action == "list":
        # Read-only and across sessions: the board names outstanding
        # assignments, so any session must be able to see which (#17).
        for row in attempts.records(config):
            if row["kind"] == "external" and (args.all or row["status"] not in attempts.TERMINAL):
                print(f"{row['id']}  {row['status']:10} {row['entry']:6} "
                      f"{row['session']}  {row.get('started', '')}")
        return 0
    else:
        # show is read-only, so it is not owner-gated (#17)
        row = attempts.load(config, args.id)
    print(json.dumps(row, indent=2))
    return 0


def register_parser(subparsers):
    parser = subparsers.add_parser("external", help="bounded native coordinator handoff; no model dispatch")
    subs = parser.add_subparsers(dest="external_action", required=True)
    helps = {"assign": "reserve runs and export a workspace for a claimed entry",
             "complete": "settle an assignment from a worker report: harvest, then verdict",
             "cancel": "abandon an assignment; its evidence is retained",
             "show": "one assignment record, as JSON",
             "reap": "free an expired assignment held by another session",
             "list": "open assignments (all sessions)"}
    for action in ("assign", "complete", "cancel", "show", "reap", "list"):
        child = subs.add_parser(action, help=helps[action])
        if action == "list":
            child.add_argument("--all", action="store_true",
                               help="include settled and cancelled assignments")
        elif action == "assign":
            child.add_argument("--entry", required=True, help="the claimed entry")
            child.add_argument("--timeout", type=float, required=True,
                               help="seconds the worker has")
            child.add_argument("--max-runs", type=int, required=True,
                               help="runs reserved for this assignment")
        else:
            child.add_argument("id")
        if action == "complete":
            child.add_argument("--report", required=True,
                               help="path to the worker's JSON report "
                                    "(the worker output contract)")
        if action == "cancel":
            child.add_argument("--reason", required=True,
                               help="why the assignment is abandoned; recorded on the row")
            child.add_argument("--confirm-inactive", action="store_true",
                               help="confirm the worker is not running; this is also the recovery path for an assignment stuck in `completing` (cancel refuses only terminal rows)")
        if action == "reap":
            child.add_argument("--ttl-hours", type=float,
                               help="free an assignment this old even when another session holds it (default: budgets.claim_ttl_hours)")
            child.add_argument("--why",
                               help="why it was reaped; recorded on the row")
        child.set_defaults(func=_command)
