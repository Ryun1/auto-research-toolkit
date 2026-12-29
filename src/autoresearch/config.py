"""Loading and validating a domain.

A domain supplies exactly four things; everything else is core-owned:

1. **Measurement** -- a command that runs one experiment and emits a validated
   run record. (`commands.measure`)
2. **Goal and constants** -- metrics, objective, target and derived values, as a
   typed goal rather than a table in a document. (`goal.yaml`)
3. **Safety policy** -- forbidden paths, never-push remotes, human-only commands,
   spend ceiling, declared as data. (`[policy]`)
4. **Knowledge** -- the guides agents read to form good hypotheses, and the map
   of closed directions ranking uses as a hard exclusion filter. (`knowledge`,
   and the distilled skills under `[skills]`)

Everything is validated at load: unknown top-level keys are refused, every
expression's free names must resolve, every state machine must be total, and
every policy rule must demonstrably refuse something. The point is that a
misconfigured domain fails *before* an iteration is spent, not during one.
"""
from __future__ import annotations

import math
import os
import pathlib
import re
import tomllib
from dataclasses import dataclass, field

import yaml

from .errors import ConfigError
from .escalate import RemoteClass
from .gates import Gate
from .gates import definitions as gate_definitions
from .goal import Goal
from .hardware import Requirement
from .lanes import Lanes
from .policy import Policy
from .rank import RISK
from .states import StateMachine, default_machine

#: Placeholders a `[brain]` command may carry. Validated at load: a misspelled
#: placeholder discovered mid-iteration is a scout that ran without its prompt.
BRAIN_PLACEHOLDERS = {"role", "prompt_file", "workspace", "cost_file"}

CONFIG_NAME = "domain.toml"

#: default cadence for the distil phase: every N iterations. Not every one --
#: a librarian asked to distil after a single verdict writes a skill that says
#: what one entry already says, and the record already says it better.
DISTIL_EVERY = 5

_TOP_LEVEL = {"domain", "state", "tracks", "lanes", "policy", "budgets",
              "commands", "knowledge", "coordinator", "hardware", "remote",
              "skills", "upstream", "brain", "plugins", "session",
              "challenge", "evaluator", "holdout", "render", "domains"}

#: Option keys a `[brain]` table may carry for the built-in TypeSafe brain
#: (`value = "typesafe"`), beyond `default` / role names / `authorize_spend`.
#: An unrecognized `typesafe_*` key is refused at load, not ignored -- a
#: misspelled price is a cost meter that silently reads zero.
TYPESAFE_BRAIN_KEYS = {"typesafe_model", "typesafe_url",
                       "typesafe_input_per_mtok", "typesafe_output_per_mtok"}

#: `timeout_seconds` is the one non-typesafe `[brain]` option: a per-ask
#: ceiling for every backend built from the table (the subprocess ceiling for
#: commands, the HTTP ceiling for the built-in brain). A wedged backend
#: command must surface as a phase failure with its stderr named, not freeze
#: the dispatch phase. 0 disables the ceiling (the pre-ceiling behavior);
#: negative or non-numeric values are refused at load, fail-closed like the
#: rest of the table.


@dataclass
class Track:
    """One work queue. The original harness ran two -- research and harness debt
    -- deliberately separated so "an agent booting into research work should
    never read harness debt as a lead on the score". That separation is a domain
    decision, so tracks are a list rather than a hardcoded pair."""
    id: str
    prefix: str
    title: str
    view: str
    machine: StateMachine
    description: str = ""
    #: the prose document this track's records were (or will be) migrated from.
    #: Distinct from `view` so a staged cutover can render beside the live
    #: document instead of over it.
    migrate_from: str = ""
    #: the track's hypothesis tree drawn from the records: a generated mermaid
    #: view (`render.graph_view`), written by `ar render` and checked byte-identical
    #: by `ar validate` like any other view. Empty (the default) disables it --
    #: not every track wants a picture, and an unconfigured check must not fail.
    graph_view: str = ""
    #: entries on this track are defects against the harness itself, so each
    #: must carry the evidence that makes it reproducible by someone who has
    #: never seen this project: `core`, `repro` and `observed` (entries.py).
    #: `ar validate` refuses an entry missing them, `ar harness export` refuses
    #: to publish one, and ingest upstream skips one -- each naming the field.
    requires_defect_evidence: bool = False
    gates: list[Gate] = field(default_factory=list)

    def __post_init__(self):
        self.machine.required_gates = tuple(g.name for g in self.gates if g.required)

    def is_id(self, entry_id: str) -> bool:
        return entry_id.startswith(self.prefix) and entry_id[len(self.prefix):].isdigit()


@dataclass
class Upstream:
    """Where the core comes from, for `ar harness check` and
    `ar harness update`. Defaults are recovered from pip's own install record;
    a fork or a mirror is a one-line domain decision here, and `ref` names the
    branch or tag to follow -- pin it to a tag to make updates opt-in.

    `min_core` is the version floor this domain's records assume. The first
    field domain pinned reopen conditions to "reinstall >= the fix commit" and
    verified the install by hand -- a copied (non-editable) install lags its
    checkout silently, and a stale install resurrects fixed defects. Declare
    the floor and `ar doctor` / `ar validate` enforce it."""
    url: str = ""
    ref: str = ""
    min_core: str = ""

    @classmethod
    def from_dict(cls, spec: dict) -> Upstream:
        unknown = set(spec) - {"url", "ref", "min_core"}
        if unknown:
            raise ConfigError(
                f"[upstream] has unknown key(s) {sorted(unknown)}; "
                f"known: ['url', 'ref', 'min_core']")
        url = spec.get("url", "")
        if not isinstance(url, str):
            raise ConfigError(f"upstream.url must be a string, got {url!r}")
        ref = spec.get("ref", "")
        if not isinstance(ref, str):
            raise ConfigError(f"upstream.ref must be a string, got {ref!r}")
        min_core = spec.get("min_core", "")
        if not isinstance(min_core, str):
            raise ConfigError(
                f"upstream.min_core must be a string, got {min_core!r}")
        return cls(url=url, ref=ref, min_core=min_core)


@dataclass
class Challenge:
    """A public challenge's shared intel: its leaderboard, its published
    measurement policy, the research graph other solvers left behind.

    Declares a source; `ar challenge pull|show|check|target` reads it, and
    the generator/judge/scout briefs gain a `challenge` block. Empty `source`
    means no challenge: the verbs refuse and the loop is byte-identical.

    The loop itself never fetches. `orient` reads the cache only; the one
    refresher is the moving-target probe (`ar challenge target`, which the
    domain's `bin/probe-target` wraps), because `Target.resolve` already TTLs
    its probe and a second refresh path would disagree with the first about
    what "fresh" means. There are still two windows in a row: the probe may
    read a snapshot up to this table's `refresh_seconds` old, and its answer
    then stands for the goal target's own `refresh_seconds`, so the record on
    the board can be as old as the two added together.
    """
    source: str = ""
    #: overrides the adapter's default page
    url: str = ""
    #: which of the challenge's boards (yukon runs pinning and subset)
    benchmark: str = ""
    #: fetch-if-stale window for `pull` / `target`; check flags a snapshot
    #: older than four windows
    refresh_seconds: float = 1800.0
    #: one GET's timeout; offline fails loudly in a minute, never hangs a probe
    timeout_seconds: float = 60.0

    @classmethod
    def from_dict(cls, spec: dict) -> Challenge:
        unknown = set(spec) - {"source", "url", "benchmark",
                               "refresh_seconds", "timeout_seconds"}
        if unknown:
            raise ConfigError(
                f"[challenge] has unknown key(s) {sorted(unknown)}; "
                f"known: ['source', 'url', 'benchmark', 'refresh_seconds', "
                f"'timeout_seconds']")
        source = spec.get("source", "")
        if not isinstance(source, str):
            raise ConfigError(f"challenge.source must be a string, got {source!r}")
        url = spec.get("url", "")
        if not isinstance(url, str):
            raise ConfigError(f"challenge.url must be a string, got {url!r}")
        benchmark = spec.get("benchmark", "")
        if not isinstance(benchmark, str):
            raise ConfigError(
                f"challenge.benchmark must be a string, got {benchmark!r}")
        out = {}
        for key, default in (("refresh_seconds", 1800.0),
                             ("timeout_seconds", 60.0)):
            raw = spec.get(key, default)
            if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw <= 0:
                raise ConfigError(f"challenge.{key} must be a positive number, got {raw!r}")
            out[key] = float(raw)
        return cls(source=source, url=url, benchmark=benchmark,
                   refresh_seconds=out["refresh_seconds"],
                   timeout_seconds=out["timeout_seconds"])


@dataclass
class Skills:
    """Where a domain's distilled skills live, and how big one may get.

    Distinct from `knowledge`, which is a hand-written list of guide paths.
    A skill is written by the loop, cites the entries that back it, and is
    checked against the record -- so it needs a directory core owns the shape
    of rather than a path list a human maintains.

    `dir` defaults under `docs/` rather than `guides/` for a lane reason: the
    shipped findings pattern matches `docs/` and not `guides/`, so a distil
    phase writing into `guides/` would put a scaffolding-lane file on every
    branch that also carries findings, and `Lanes.explain` refuses a mixed
    branch (H51). A distilled skill is derived from findings and publishes
    with them.
    """
    dir: str = "docs/skills"
    #: body line limit, following the 500-line ceiling in the skill-authoring
    #: guidance this format borrows. A skill nobody finishes reading is a
    #: guide with extra steps.
    max_lines: int = 500

    @classmethod
    def from_dict(cls, spec: dict) -> Skills:
        unknown = set(spec) - {"dir", "max_lines"}
        if unknown:
            raise ConfigError(
                f"[skills] has unknown key(s) {sorted(unknown)}; "
                f"known: ['dir', 'max_lines']")
        dir_ = spec.get("dir", "docs/skills")
        if not isinstance(dir_, str) or not dir_ or dir_.startswith("/") or ".." in dir_:
            raise ConfigError(
                f"skills.dir must be a relative path inside the domain, got {dir_!r}")
        raw = spec.get("max_lines", 500)
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            raise ConfigError(f"skills.max_lines must be a positive integer, got {raw!r}")
        return cls(dir=dir_, max_lines=raw)


@dataclass
class Paths:
    root: pathlib.Path
    entries: pathlib.Path
    claims: pathlib.Path
    runs: pathlib.Path
    memos: pathlib.Path
    iterations: pathlib.Path
    workspaces: pathlib.Path
    #: one receipt per row `ar measure` recorded against a candidate (#36).
    #: Coordinator state, outside every workspace: a slot cannot hold the
    #: proof that its own rows were measured.
    receipts: pathlib.Path
    #: the holdout's rows and verdicts (#38): coordinator state no slot
    #: receives, so the search never reads a holdout value.
    holdout: pathlib.Path
    #: the goal file `[domain] goal` names
    goal: pathlib.Path


@dataclass
class DomainConfig:
    name: str
    paths: Paths
    goal: Goal
    lanes: Lanes
    policy: Policy
    tracks: dict[str, Track]
    commands: dict[str, str]
    budgets: dict[str, float]
    knowledge: list[str] = field(default_factory=list)
    #: where distilled skills live. Always present -- a domain that declares no
    #: [skills] table gets the default directory, which may not exist yet; an
    #: absent directory reads as zero skills, never as an error.
    skills: Skills = field(default_factory=Skills)
    coordinator: dict = field(default_factory=dict)
    #: which backend serves each role. `"typesafe"` names the built-in
    #: TypeSafe (Jev) brain; a list of strings is a command run per the
    #: ProcessBrain contract in `driver/brain.py`.
    #: Validated at load -- an unknown role or placeholder
    #: here is a loop that cannot start, so say so before anything spends.
    brain: dict = field(default_factory=dict)
    #: share of each shortlist aimed at novel branches: entries with no
    #: `parent`, i.e. new territory rather than refinement of work already in
    #: the record. The default is the neutral 50/50 stance. Typed rather than
    #: left in the `coordinator` dict because it is a risk appetite and it
    #: reaches a float multiplication in `Ranking.shortlist` -- discovering a
    #: misspelled value mid-iteration costs a run.
    risk: float = RISK
    #: maximum lineage depth of a filed branch: a child at greater depth is
    #: refused at filing, not discovered at dispatch. 0 disables the cap.
    tree_max_depth: int = 3
    #: maximum children filed against one parent. Siblings are the drafts of a
    #: search step -- the part exchanges. 0 disables the cap.
    tree_max_children: int = 4
    #: when this many of a parent's children have closed `refuted` (as
    #: experiment dispositions) and none has closed `confirmed`, the parent is
    #: stagnant: its remaining children are excluded from ranking by a hard
    #: filter, and filing a new child of it is refused. A stalled lineage
    #: costs full dispatch price forever otherwise (CodeScientist's finding:
    #: stuck search paths need a termination rule, not patience). 0 disables.
    branch_stagnation: int = 0
    #: valid run rows a `confirmed` experiment closure demands in the ledger
    #: before it is accepted. 1 keeps the historical contract (the harvest step
    #: already refuses a measured verdict whose evidence never landed); 2 or
    #: more demands replication -- a discovery one noisy or fabricated run
    #: closed forever is the CodeScientist failure (arXiv 2503.22708: several
    #: discoveries that passed review died on replication). 0 disables.
    confirm_runs: int = 1
    #: run the distil phase every N iterations; 0 turns it off. Typed out of the
    #: coordinator dict for the same reason as `risk`: it decides
    #: whether a phase runs at all, and discovering it was misspelled mid-loop
    #: costs the iteration that would have distilled.
    distil_every: int = DISTIL_EVERY
    #: how dispatch hands work out. `"worker"` (default) runs workers in this
    #: process through the brain; `"native"` reserves each card through the
    #: external handoff and leaves the work to the surrounding harness's own
    #: subagents -- no model dispatch, no API spend, verdicts applied by
    #: `ar external complete`. Validated at load: a misspelled mode is a loop
    #: that silently became a different loop.
    dispatch: str = "worker"
    #: domain tooling the core loads by name. Each entry names an importable
    # module (resolved with the domain root on `sys.path`, so a package living
    # beside `domain.toml` works) exposing `register_cli(subparsers, config)`;
    # the module's subcommands run through the same policy engine as every
    # core verb. Declared here because qsbtools reached the same extension by
    # composing `build_parser()` privately -- an undeclared seam is one every
    # domain re-invents, differently.
    plugins: tuple[str, ...] = ()
    #: parent directory for `ar session` worktrees. `None` means a sibling of
    # the domain root (the shape the field harness converged on: a session
    # worktree sits beside the checkout it came from, where a human can see
    # it); a relative path resolves against the domain root, an absolute path
    # is used as-is. Declared because `discover()` exists precisely because
    # path-of-execution-dependent layout (H19) made the same command do
    # different things from different directories.
    session_parent: str | None = None
    #: hours a session worktree may sit idle before `ar session prune` offers
    # it for destruction. A settle window, not a TTL: prune only proposes;
    # nothing is destroyed without the destroy path's own guards.
    session_settle_hours: float = 24.0
    #: what each experiment class needs of the machine, checked before it runs
    hardware: dict = field(default_factory=dict)
    #: rentable classes, each costed only if someone measured its ratio
    remote: list = field(default_factory=list)
    #: where the core comes from, for `ar harness check` / `update`
    upstream: Upstream = field(default_factory=Upstream)
    #: the public challenge this domain chases, when it chases one
    challenge: Challenge = field(default_factory=Challenge)
    #: `[evaluator] files`: what a run is scored by (#36). None means the
    #: measure command's own script -- see `evaluator.files`.
    evaluator_files: tuple[str, ...] | None = None
    #: `[evaluator] kits`: shared measurement code vendored into the domain by
    #: `ar kit sync`; each one's copy is part of the evaluator (see kits/).
    evaluator_kits: tuple[str, ...] = ()
    #: `[holdout]`: the held-out check a win must pass (#38); see holdout.py.
    holdout: object = None
    #: `[render] stale_views`: whether a generated view behind its records
    #: fails `ar validate` ("problem", the default -- invariant 1) or is a
    #: warning `ar render` fixes ("warning", for multi-session trees, #24)
    stale_views: str = "problem"
    #: `[domains] members`: globs, relative to this domain.toml, naming the
    #: member domains this one is the umbrella of (#63). Empty for a domain
    #: that is not an umbrella; see members.py.
    members: tuple[str, ...] = ()
    description: str = ""
    #: where each inherited key came from, `"umbrella"` or `"member"`, keyed
    #: `<table>.<key>` (see inherit.py). Empty outside a workspace and for
    #: the umbrella itself.
    sources: dict[str, str] = field(default_factory=dict)
    #: the umbrella this domain inherited from, if it is a member (#64)
    umbrella_root: pathlib.Path | None = None

    # -- lookup -----------------------------------------------------------

    def track_for(self, entry_id: str) -> Track:
        for track in self.tracks.values():
            if track.is_id(entry_id):
                return track
        raise ConfigError(
            f"no track owns entry id {entry_id!r}; prefixes are "
            f"{sorted(t.prefix for t in self.tracks.values())}")

    def command(self, name: str) -> str:
        try:
            return self.commands[name]
        except KeyError:
            raise ConfigError(
                f"domain {self.name!r} declares no `{name}` command; "
                f"declared: {sorted(self.commands)}") from None

    def budget(self, name: str, default=None):
        value = self.budgets.get(name, default)
        if value is None:
            raise ConfigError(
                f"domain {self.name!r} declares no budget {name!r}; "
                f"declared: {sorted(self.budgets)}")
        return value

    # -- validation -------------------------------------------------------

    def check(self) -> list[str]:
        """Every problem found, rather than the first. A validator that stops at
        the first failure makes a misconfigured domain take N runs to fix."""
        problems = []
        for track in self.tracks.values():
            try:
                track.machine.check_total()
            except ConfigError as exc:
                problems.append(f"track {track.id!r}: {exc}")
        problems += [f"policy: {f}" for f in self.policy.selftest()]
        for required in ("measure",):
            if required not in self.commands:
                problems.append(f"commands.{required} is required and missing")
        for name, rel in self.commands.items():
            target = self.paths.root / rel.split()[0]
            if not target.exists():
                problems.append(
                    f"commands.{name} points at {rel!r}, which does not exist")
        for rel in self.knowledge:
            if not (self.paths.root / rel).exists():
                problems.append(f"knowledge path {rel!r} does not exist")
        skills_dir = self.paths.root / self.skills.dir
        if skills_dir.exists() and not skills_dir.is_dir():
            problems.append(
                f"skills.dir {self.skills.dir!r} exists and is not a directory")
        prefixes = [t.prefix for t in self.tracks.values()]
        if len(set(prefixes)) != len(prefixes):
            problems.append(
                f"two tracks share an id prefix {prefixes}; entry ids would be "
                "ambiguous and the wrong track would answer for them")
        # A required gate no track defines would hold the loop open forever --
        # should_stop would run with the stop refused and nothing able to pass
        # it. Checked here because Goal cannot see the tracks at load.
        gate_names = {g.name for t in self.tracks.values() for g in t.gates}
        for name in self.goal.required_gates:
            if name not in gate_names:
                problems.append(
                    f"goal.required_gates names {name!r}, which no track's "
                    f"[[tracks.gates]] defines; declared: "
                    f"{sorted(gate_names) or '(none)'}")
        # The member globs resolve against the filesystem, so the workspace
        # is checked here, not at parse time -- from the umbrella and from
        # every member, since a prefix a member shares with a sibling makes
        # the member's own ids ambiguous too.
        from .members import Workspace, rules_not_applied, unparseable_ancestors
        try:
            Workspace.for_domain(self)
        except ConfigError as exc:
            problems.append(f"domains: {exc}")
        problems += [f"domains: {p}"
                     for p in (*unparseable_ancestors(self.paths.root),
                               *rules_not_applied(self))]
        if self.challenge.source:
            # Lazy: keeps the config module's import graph free of the
            # adapters, which need only `errors`.
            from .challenge import ADAPTERS
            if self.challenge.source not in ADAPTERS:
                problems.append(
                    f"challenge.source {self.challenge.source!r} is not a "
                    f"known adapter; known: {', '.join(sorted(ADAPTERS))}")
        return problems

    # -- construction -----------------------------------------------------

    @classmethod
    def load(cls, root) -> DomainConfig:
        given = _as_reached(root)
        root = pathlib.Path(root).resolve()
        config_path = root / CONFIG_NAME
        if not config_path.exists():
            raise ConfigError(
                f"no {CONFIG_NAME} at {root}. A domain is a directory containing "
                f"{CONFIG_NAME}; run `ar init` to scaffold one.")
        with config_path.open("rb") as fh:
            data = tomllib.load(fh)

        # H135: an unrecognised key must never read as a successful run of what
        # you meant. The same applies to config as to flags.
        unknown = set(data) - _TOP_LEVEL
        if unknown:
            raise ConfigError(
                f"{CONFIG_NAME} has unknown top-level table(s) {sorted(unknown)}; "
                f"known: {sorted(_TOP_LEVEL)}")

        # A member inherits its umbrella's shared tables (#64), merged before
        # any table is parsed so every check below sees the effective config.
        # Lazy: members imports this module.
        from . import inherit, members
        sources: dict[str, str] = {}
        umbrella_root = None
        members.refuse_outside_member(given, root)
        found = members.umbrella_raw(root)
        if found is not None:
            umbrella_root, umbrella_data = found
            data, sources = inherit.merge(umbrella_data, data)

        domain = data.get("domain") or {}
        name = domain.get("name")
        if not name:
            raise ConfigError(f"{CONFIG_NAME} must set domain.name")
        # H135's shape in config form: `plugins = [...]` typed under [domain]
        # is a valid [domain] key to TOML and an invisible one to the loader --
        # the seam reads as absent and every plugin verb is an invalid choice.
        misplaced = sorted({"plugins", "session"} & set(domain))
        if misplaced:
            raise ConfigError(
                f"{misplaced} belong at the top level of {CONFIG_NAME}, not "
                f"inside [domain] -- a seam declared in the wrong table reads "
                f"as no seam at all. Move {misplaced} above the [domain] table.")

        state = data.get("state") or {}
        goal_rel = domain.get("goal", "goal.yaml")
        paths = Paths(
            root=root,
            entries=root / state.get("entries", "state/entries"),
            claims=root / state.get("claims", "state/claims"),
            runs=root / state.get("runs", "data/runs"),
            memos=root / state.get("memos", "inbox"),
            iterations=root / state.get("iterations", "state/iterations"),
            workspaces=root / state.get("workspaces", ".ar/workspaces"),
            receipts=root / state.get("receipts", ".ar/receipts"),
            holdout=root / state.get("holdout", ".ar/holdout"),
            goal=root / goal_rel)

        if not paths.goal.exists():
            raise ConfigError(f"domain.goal points at {goal_rel!r}, which does not exist")
        goal = Goal.from_dict(yaml.safe_load(paths.goal.read_text()) or {})

        raw_tracks = data.get("tracks") or []
        if not raw_tracks:
            raise ConfigError(f"{CONFIG_NAME} declares no [[tracks]]")
        tracks = {}
        for spec in raw_tracks:
            try:
                tid, prefix = spec["id"], spec["prefix"]
            except KeyError as exc:
                raise ConfigError(f"a track is missing {exc}: {spec!r}") from exc
            machine = (StateMachine.from_dict(spec["states"]) if "states" in spec
                       else default_machine(spec.get("terminal")))
            tracks[tid] = Track(
                id=tid, prefix=prefix,
                title=spec.get("title", tid),
                view=spec.get("view", f"docs/{tid}.md"),
                machine=machine,
                gates=gate_definitions(spec.get("gates", [])),
                description=spec.get("description", ""),
                migrate_from=spec.get("migrate_from", ""),
                graph_view=spec.get("graph_view", ""),
                requires_defect_evidence=bool(spec.get(
                    "requires_defect_evidence", False)))

        coordinator = dict(data.get("coordinator") or {})
        lanes_spec = data.get("lanes") or {}
        if "findings" not in lanes_spec:
            raise ConfigError(
                "lanes.findings is required: the boundary is default-deny, and "
                "leaving it implicit is how a findings path silently became "
                "unpublishable (H51)")

        return cls(
            name=name,
            description=domain.get("description", ""),
            paths=paths,
            goal=goal,
            lanes=Lanes(lanes_spec["findings"]),
            policy=Policy.from_dict(data.get("policy") or {}),
            tracks=tracks,
            commands=dict(data.get("commands") or {}),
            budgets={k: float(v) for k, v in (data.get("budgets") or {}).items()},
            knowledge=list(data.get("knowledge") or []),
            skills=Skills.from_dict(dict(data.get("skills") or {})),
            coordinator=coordinator,
            brain=_brain_spec(data.get("brain")),
            risk=_risk(coordinator),
            tree_max_depth=_tree_count(coordinator, "tree_max_depth", 3,
                                       "lineage depth"),
            tree_max_children=_tree_count(coordinator, "tree_max_children", 4,
                                          "sibling"),
            branch_stagnation=_tree_count(coordinator, "branch_stagnation", 0,
                                          "refuted branches"),
            confirm_runs=_tree_count(coordinator, "confirm_runs", 1,
                                     "valid run rows"),
            distil_every=_distil_every(coordinator),
            dispatch=_dispatch_mode(coordinator),
            plugins=_plugins(data),
            session_parent=_session(data.get("session") or {})["parent"],
            session_settle_hours=_session(data.get("session") or {})["settle_hours"],
            hardware={name: Requirement.from_dict(name, spec)
                      for name, spec in (data.get("hardware") or {}).items()},
            remote=[RemoteClass.from_dict(spec)
                    for spec in (data.get("remote") or [])],
            upstream=Upstream.from_dict(dict(data.get("upstream") or {})),
            challenge=Challenge.from_dict(dict(data.get("challenge") or {})),
            evaluator_files=_evaluator_files(data.get("evaluator") or {}),
            evaluator_kits=_evaluator_kits(data.get("evaluator") or {}),
            members=_members(data.get("domains")),
            holdout=_holdout(data.get("holdout") or {}),
            stale_views=_stale_views(data.get("render") or {}),
            sources=sources,
            umbrella_root=umbrella_root)


def _stale_views(spec) -> str:
    unknown = set(spec) - {"stale_views"}
    if unknown:
        raise ConfigError(f"[render] has unknown key(s) {sorted(unknown)}; "
                          "known: ['stale_views']")
    value = spec.get("stale_views", "problem")
    if value not in ("problem", "warning"):
        raise ConfigError(f"[render] stale_views must be \"problem\" or "
                          f"\"warning\", got {value!r}")
    return value


def _holdout(spec):
    from .holdout import Settings
    return Settings.from_dict(spec)


def _evaluator_files(spec) -> tuple[str, ...] | None:
    """`[evaluator] files`: the files a run is scored by (#36). Absent means
    the measure command's own script. Paths are relative to the domain root."""
    unknown = set(spec) - {"files", "kits"}
    if unknown:
        raise ConfigError(f"[evaluator] has unknown key(s) {sorted(unknown)}; "
                          "known: ['files', 'kits']")
    if "files" not in spec:
        return None
    names = spec["files"]
    if (not isinstance(names, list) or not names
            or not all(isinstance(n, str) and n for n in names)):
        raise ConfigError("[evaluator] files must be a non-empty list of paths "
                          "relative to the domain root")
    for name in names:
        path = pathlib.PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts:
            raise ConfigError(f"[evaluator] file {name!r} must be relative to "
                              "the domain root and stay inside it")
    return tuple(names)


def _evaluator_kits(spec) -> tuple[str, ...]:
    """`[evaluator] kits`: names from `autoresearch.kits.KITS`. An unknown name
    is refused at load: a kit nothing can sync is an evaluator file that
    silently never arrives."""
    from .kits import KITS
    names = spec.get("kits", [])
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise ConfigError("[evaluator] kits must be a list of kit names")
    unknown = [n for n in names if n not in KITS]
    if unknown:
        raise ConfigError(f"[evaluator] kits {unknown} unknown; this core "
                          f"ships {sorted(KITS)}")
    if len(set(names)) != len(names):
        raise ConfigError("[evaluator] kits names a kit twice")
    return tuple(names)


def _brain_spec(data) -> dict:
    """Read and check the top-level `brain` table.

    Keys are `default`, a role name, `authorize_spend`, `timeout_seconds`, or
    one of `TYPESAFE_BRAIN_KEYS`; values are `"typesafe"` (the built-in
    TypeSafe/Jev brain), a non-empty list of strings -- the command the
    ProcessBrain contract runs -- or, for
    `authorize_spend` and the `typesafe_*` options, a bool / string / number
    per key. `timeout_seconds` is a nonnegative number (0 disables the
    per-ask ceiling). The built-in brain can incur API charges and is
    fail-closed:
    without `authorize_spend = true`, a domain naming it is refused at load,
    because a default that can spend without saying so is a bill waiting to
    happen.
    """
    from .driver.brain import Role

    spec = {}
    for key, value in dict(data or {}).items():
        if key == "authorize_spend":
            if not isinstance(value, bool):
                raise ConfigError(
                    f"brain.authorize_spend: must be true or false, got {value!r}")
            spec[key] = value
            continue
        if key in TYPESAFE_BRAIN_KEYS:
            if key in ("typesafe_model", "typesafe_url") \
                    and (not isinstance(value, str) or not value.strip()):
                raise ConfigError(f"brain.{key}: must be a non-empty string")
            if key.endswith("_per_mtok") \
                    and (isinstance(value, bool)
                         or not isinstance(value, (int, float)) or value < 0):
                raise ConfigError(
                    f"brain.{key}: must be a nonnegative number of US dollars "
                    f"per million tokens, got {value!r}")
            spec[key] = value
            continue
        if key.startswith("typesafe_"):
            raise ConfigError(
                f"brain.{key}: unknown typesafe option; allowed: "
                f"{sorted(TYPESAFE_BRAIN_KEYS)}")
        if key == "timeout_seconds":
            # `not value >= 0` also refuses nan, which `value < 0` would
            # wave through; `isfinite` refuses inf, which passes that check
            # and then crashes urlopen with an uncaught OverflowError.
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not value >= 0 or not math.isfinite(value)):
                raise ConfigError(
                    f"brain.timeout_seconds: must be a finite nonnegative "
                    f"number of seconds, 0 to disable, got {value!r}")
            spec[key] = float(value)
            continue
        if key != "default" and key not in Role.ALL:
            raise ConfigError(
                f"brain.{key}: not a role; keys are 'default' or one of "
                f"{', '.join(Role.ALL)}")
        if value == "typesafe":
            spec[key] = value
            continue
        if (not isinstance(value, list) or not value
                or not all(isinstance(part, str) for part in value)):
            raise ConfigError(
                f"brain.{key}: must be \"typesafe\", or a "
                f"non-empty list of strings, got {value!r}")
        unknown = ({match for part in value
                    for match in re.findall(r"\{(\w+)\}", part)}
                   - BRAIN_PLACEHOLDERS)
        if unknown:
            raise ConfigError(
                f"brain.{key}: unknown placeholder(s) {sorted(unknown)}; "
                f"allowed: {sorted(BRAIN_PLACEHOLDERS)}")
        spec[key] = [str(part) for part in value]
    return spec


def _risk(coordinator: dict) -> float:
    """Read and check `[coordinator] risk`.

    Absent means the core default (0.5 -- the neutral 50/50 stance between
    improving the incumbent and pursuing novel branches). Both ends are
    legitimate stances, not degenerate configs: `0` is a domain that wants
    only incumbent refinement, `1` only novel territory."""
    # The reserves this dial replaced. A domain carrying them forward is not
    # a domain that opted out of the dial -- it is a domain that has not seen
    # the migration, and its explore/coverage keys would be silently dead
    # while the 50/50 default took over its ranking. Refused at load, with
    # the migration named, not discovered as a changed ranking mid-loop.
    removed = [k for k in ("explore_fraction", "coverage_fraction")
               if k in coordinator]
    if removed:
        raise ConfigError(
            f"coordinator.{removed[0]} was removed: ranking now splits the "
            "shortlist on the tree -- `[coordinator] risk` (share aimed at "
            "novel branches, entries with no parent; default 0.5) replaces "
            "both fractions, and `tree_max_depth`/`tree_max_children` cap "
            "branch filing. Delete the removed key(s) and set `risk` to the "
            "stance you had tuned toward")
    if "risk" not in coordinator:
        return RISK
    raw = coordinator["risk"]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ConfigError(f"coordinator.risk must be a number, got {raw!r}")
    if not 0.0 <= raw <= 1.0:
        raise ConfigError(
            f"coordinator.risk must be in [0, 1], got {raw!r}; it is a share "
            "of the shortlist, not a probability of anything")
    return float(raw)


def _tree_count(coordinator: dict, key: str, default: int,
                what: str) -> int:
    """Read and check a tree budget: a non-negative integer, 0 = uncapped."""
    if key not in coordinator:
        return default
    raw = coordinator[key]
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ConfigError(f"coordinator.{key} must be an integer, got {raw!r}")
    if raw < 0:
        raise ConfigError(
            f"coordinator.{key} must be >= 0 (0 disables the {what} cap), "
            f"got {raw}")
    return raw


def _distil_every(coordinator: dict) -> int:
    """Read and check `[coordinator] distil_every`.

    Like `risk`, `0` is a decision -- the domain has turned
    distillation off -- and must not be defaulted back on, so this tests for
    the key rather than for falsiness."""
    if "distil_every" not in coordinator:
        return DISTIL_EVERY
    raw = coordinator["distil_every"]
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise ConfigError(
            f"coordinator.distil_every must be a non-negative integer, got {raw!r}; "
            "0 turns distillation off")
    return raw


DISPATCH_MODES = ("worker", "native")


def _dispatch_mode(coordinator: dict) -> str:
    """Read and check `[coordinator] dispatch`.

    `"worker"` runs this process's brain; `"native"` hands each shortlisted
    card to the surrounding harness's own subagents through the external
    handoff. Anything else is a loop that became a different loop at
    dispatch time -- refused at load instead.
    """
    raw = coordinator.get("dispatch", "worker")
    if raw not in DISPATCH_MODES:
        raise ConfigError(
            f"coordinator.dispatch must be one of {DISPATCH_MODES}, got {raw!r}")
    return raw


def _plugins(data) -> tuple[str, ...]:
    """Read and check the top-level `plugins` list.

    Each entry names an importable module that exposes
    `register_cli(subparsers, config)`. Refused here as data problems; import
    and contract failures are refused at load time in `plugins.py`, which is
    the module that resolves the names."""
    raw = data.get("plugins") or ()
    if isinstance(raw, (str, dict)) or not isinstance(raw, (list, tuple)):
        raise ConfigError(
            "plugins must be a list of module names, e.g. plugins = [\"qsbtools\"]")
    names = []
    for item in raw:
        if not isinstance(item, str) or not item or item != item.strip():
            raise ConfigError(
                f"plugin name must be a non-empty module name, got {item!r}")
        if (any(ch.isspace() for ch in item) or item.startswith((".", "-"))
                or "/" in item or "\\" in item):
            raise ConfigError(f"plugin name {item!r} is not a module name")
        names.append(item)
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise ConfigError(f"plugins lists {dupes} more than once")
    return tuple(names)


def _session(data) -> dict:
    """Read and check `[session]`: the worktree parent and the settle window."""
    parent = data.get("parent")
    if parent is not None and (not isinstance(parent, str) or not parent.strip()):
        raise ConfigError(f"session.parent must be a path string, got {parent!r}")
    settle = data.get("settle_hours", 24.0)
    if isinstance(settle, bool) or not isinstance(settle, (int, float)) or settle <= 0:
        raise ConfigError(
            f"session.settle_hours must be a positive number, got {settle!r}")
    return {"parent": parent, "settle_hours": float(settle)}


def _members(raw) -> tuple[str, ...]:
    """`[domains] members`, shape-checked. Every key is refused but `members`:
    a misspelled `member` would read as an umbrella with no members, and each
    member would quietly run alone."""
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ConfigError("[domains] must be a table")
    unknown = set(raw) - {"members"}
    if unknown:
        raise ConfigError(f"[domains] has unknown key(s) {sorted(unknown)}; "
                          "known: ['members']")
    globs = raw.get("members")
    if (not isinstance(globs, list) or not globs
            or not all(isinstance(g, str) and g.strip() for g in globs)):
        raise ConfigError("[domains] members must be a non-empty list of "
                          f"globs relative to {CONFIG_NAME}, got {globs!r}")
    return tuple(g.strip() for g in globs)


def _as_reached(path) -> pathlib.Path:
    """`path` made absolute with its links kept. The directory a shell reached
    through a link has lost the link in `getcwd`; `$PWD` still has it, and is
    believed only while it names that same directory (as `pwd -L` does)."""
    path = pathlib.Path(path)
    if path.is_absolute():
        return path
    here = pathlib.Path.cwd()
    named = os.environ.get("PWD", "")
    try:
        if os.path.isabs(named) and os.path.samefile(named, here):
            here = pathlib.Path(named)
    except OSError:
        pass                    # a stale $PWD names nothing
    return here / path


def discover(start=None) -> pathlib.Path:
    """Nearest enclosing directory containing a domain.toml.

    H19: the original `bin/session` named worktrees relative to wherever it was
    run, so the same command did different things from different directories.
    Anchoring on the config file rather than on the cwd removes that class.
    """
    here = pathlib.Path(start or pathlib.Path.cwd()).resolve()
    for candidate in [here, *here.parents]:
        if (candidate / CONFIG_NAME).exists():
            # Here, because the path returned no longer says how it was reached.
            from .members import refuse_outside_member
            refuse_outside_member(_as_reached(start or ""), candidate)
            return candidate
    raise ConfigError(
        f"no {CONFIG_NAME} in {here} or any parent. Run from inside a domain, "
        f"or pass --domain <path>.")
