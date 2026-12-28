"""Pulling improvements: how a project moves its core forward.

The toolkit is installed as a pinned dependency and upgraded deliberately --
that is a decision worth making on day one, because closure semantics and the
ranking formula live here, and a record written under one core should be
readable under the next. This module makes "deliberately" cheap enough to
actually happen, for a person or for an agent told to keep the project current:

* `plan_update` compares what is installed against upstream and, when there is
  something to take, shows what changed between the two commits.
* `apply_update` installs the resolved head SHA, regenerates the views and
  validates. Two properties make that safe rather than optimistic:
  - the views are re-rendered *before* validating, because a new core may
    render differently and a stale view must not read as a broken upgrade;
  - a rollback fires only when validation found problems that were **not
    there before the upgrade**. A project with an incomplete defect entry
    pre-dating the update must still be able to take a core fix.
* Every upgrade writes a memo into `inbox/` -- from-version, to-version, the
  changelog -- because "every code path that observes something must write it
  to the record", and an environment change is something the record should
  know about.

The install source comes from pip's own `direct_url.json`; a domain can point
`[upstream]` at a fork or mirror instead. Publishing upstream stays human-only
(the defects half of this, in `defects.py`); pulling is safe to automate
precisely because it validates and can undo itself.
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass

from .errors import AutoresearchError

DEFAULT_UPSTREAM = "https://github.com/Ryun1/auto-research-toolkit"
DEFAULT_REF = "main"
#: network operations get a timeout, so an offline machine fails loudly in a
#: minute rather than hanging an agent's session
TIMEOUT_SECONDS = 60


# -- what is installed ------------------------------------------------------

@dataclass(frozen=True)
class Install:
    version: str
    commit: str | None = None
    url: str | None = None
    #: the branch or tag pip was pointed at, when the install recorded one
    ref: str | None = None
    editable: bool = False
    #: src/ had uncommitted changes when this core was built (or, editable,
    #: has them now): the commit alone does not name the code
    dirty: bool = False
    #: tags pointing at `commit`, when known
    tags: tuple[str, ...] = ()

    def stamp(self) -> str:
        """What a record should say wrote it (#62).

        The bare version only for a clean build of the commit tagged
        `v<version>`. Anything else -- a checkout between releases, a dirty
        tree -- names its commit as a PEP 440 local segment, so
        `0.13.0+g7b9d0da` can never pass for 0.13.0. With no commit known
        there is nothing to add, and the version is all there is."""
        if not self.commit:
            return self.version
        release = f"v{self.version}" in self.tags or self.ref == f"v{self.version}"
        if release and not self.dirty:
            return self.version
        return (f"{self.version}+g{self.commit[:7]}"
                + (".dirty" if self.dirty else ""))


def _checkout_version(url: str | None) -> str | None:
    """The version the checkout itself declares, for an editable install.

    pip writes dist metadata once, at install time, and an editable install
    points at a working tree that keeps moving: this repository's pyproject
    says 0.9.0 while its own venv still reports 0.5.0. For a source install the
    working tree is the truth, so read it -- and only it (sig.golf H20).
    """
    if not url or not url.startswith("file://"):
        return None
    pyproject = pathlib.Path(url.removeprefix("file://")) / "pyproject.toml"
    try:
        text = pyproject.read_text()
    except OSError:
        return None
    match = re.search(r'^version\s*=\s*"([^"]+)"', text, re.M)
    return match.group(1) if match else None


def _build_info() -> dict | None:
    """What setup.py recorded about the checkout this core was built from, or
    None (an sdist build, an editable install, a build without git)."""
    try:
        from . import _build
    except ImportError:
        return None
    return {"commit": getattr(_build, "COMMIT", None) or None,
            "dirty": bool(getattr(_build, "DIRTY", False)),
            "tags": tuple(getattr(_build, "TAGS", ()) or ())}


def _checkout_state(url: str | None) -> dict | None:
    """HEAD, dirtiness and tags of an editable install's checkout, read now:
    the tree keeps moving after pip ran, so only the live state names it."""
    if not url or not url.startswith("file://"):
        return None
    root = url.removeprefix("file://")
    try:
        # A tree inside some other repository is not a checkout of its own;
        # that repository's HEAD would name the wrong code.
        top = _git(["-C", root, "rev-parse", "--show-toplevel"]).strip()
        if pathlib.Path(top).resolve() != pathlib.Path(root).resolve():
            return None
        commit = _git(["-C", root, "rev-parse", "HEAD"]).strip()
        dirty = bool(_git(["-C", root, "status", "--porcelain", "--", "src",
                           "pyproject.toml", "setup.py"]).strip())
        tags = tuple(_git(["-C", root, "tag", "--points-at", "HEAD"]).split())
    except (AutoresearchError, OSError):
        return None
    return {"commit": commit or None, "dirty": dirty, "tags": tags}


def installed() -> Install:
    """Read the install from pip's own metadata. There is exactly one source
    of truth for where this core came from, and pip already wrote it.

    pip records a commit only for a `git+` install; a local directory install
    falls back to what setup.py stamped at build time, and an editable one to
    its checkout's live HEAD (#62)."""
    from importlib import metadata

    try:
        dist = metadata.distribution("autoresearch")
    except metadata.PackageNotFoundError:
        raise AutoresearchError(
            "autoresearch is not installed in this environment; "
            "`ar` is running from somewhere unexpected") from None
    commit = url = ref = None
    editable = False
    raw = dist.read_text("direct_url.json")
    if raw:
        data = json.loads(raw)
        url = data.get("url")
        vcs = data.get("vcs_info") or {}
        commit = vcs.get("commit_id")
        ref = vcs.get("requested_revision")
        editable = bool((data.get("dir_info") or {}).get("editable"))
    declared = _checkout_version(url) if editable else None
    state = _checkout_state(url) if editable else _build_info()
    dirty, tags = False, ()
    # A build record about some other commit says nothing about this one.
    if state and state["commit"] and (commit is None or commit == state["commit"]):
        commit, dirty, tags = state["commit"], state["dirty"], state["tags"]
    return Install(version=declared or dist.version or "unknown", commit=commit,
                   url=url, ref=ref, editable=editable, dirty=dirty, tags=tags)


def version_tuple(version: str) -> tuple[int, ...] | None:
    """`("0", "2", "0")` for "0.2.0"; None when any component is not purely
    numeric (a dev suffix or a hash), which means 'cannot compare' rather than
    'oldest' -- a floor must never silently pass a version it cannot read.

    A PEP 440 local segment (`0.13.0+g7b9d0da`, a build between releases) is
    ignored: it names a commit, not a version, and refusing it would make
    `min_core` refuse every dev install."""
    parts = version.strip().split("+", 1)[0].split(".")
    if not parts or not all(p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def min_core_problem(config, install: Install | None = None) -> str | None:
    """Why the installed core is below the domain's declared floor, or None.

    A non-comparable version is itself a problem: the floor exists because a
    stale copied install resurrects fixed defects, and 'probably fine' is how
    a stale install survives a check."""
    floor = getattr(getattr(config, "upstream", None), "min_core", "")
    if not floor:
        return None
    try:
        install = install or installed()
    except AutoresearchError as exc:
        return str(exc)
    have, want = version_tuple(install.version), version_tuple(floor)
    if have is None or want is None:
        return (f"installed core {install.version!r} cannot be compared "
                f"against min_core {floor!r} (components must be numeric)")
    if have < want:
        return (f"installed core {install.version} is below this domain's "
                f"min_core {floor}; a stale install resurrects fixed "
                "defects -- reinstall: pip install -U <core>")
    return None


def doctor(config) -> tuple[list[str], list[str]]:
    """Read-only environment diagnosis: `(lines, problems)`.

    The first real domain ran a copied (non-editable) install whose staleness
    was only discoverable by md5-comparing site-packages against the
    checkout, and pinned reopen conditions to 'reinstall >= the fix commit'
    by hand. This makes the identity the record sees explicit and enforces
    the domain's declared floor, if it declares one. Exit non-zero iff there
    are problems, so a scheduled run can watch it."""
    lines: list[str] = []
    problems: list[str] = []
    try:
        inst = installed()
        lines.append(f"core:      {inst.stamp()}"
                     + ("  (editable install)" if inst.editable
                        else "  (copied install)")
                     + (f"\n           from {inst.url}" if inst.url else ""))
        lines.append("commit:    "
                     + (inst.commit[:12] + ("  (uncommitted changes in src/)"
                                            if inst.dirty else "")
                        if inst.commit else
                        "unknown (no git metadata at install or build time)"))
    except AutoresearchError as exc:
        lines.append("core:      unidentified")
        problems.append(str(exc))
        inst = None
    import autoresearch
    # `__file__` is None for a package loaded through an editable-import
    # hook; fall back to the package path so the line never reads "None".
    mod = getattr(autoresearch, "__file__", None)
    if not mod:
        paths = list(getattr(autoresearch, "__path__", []) or ["?"])
        mod = paths[0]
    lines.append(f"module:    {mod}")
    lines.append(f"python:    {sys.executable}")
    floor = getattr(config.upstream, "min_core", "")
    if floor:
        lines.append(f"min_core:  {floor}  (declared in [upstream])")
    else:
        lines.append("min_core:  (not declared; declare one in "
                     "[upstream] to have staleness refused)")
    if inst is not None:
        problem = min_core_problem(config, inst)
        if problem:
            problems.append(problem)
        problems += editable_problems(inst)
    return lines, problems


def editable_problems(inst: Install) -> list[str]:
    """Why an editable core is not a fixed thing this domain can name.

    Several domains ran one editable checkout while other sessions edited it:
    every `bin/ar` call failed mid-pass on a SyntaxError in a half-written
    file, and `min_core = "0.9.0"` pinned nothing because 0.9.0 was what the
    *uncommitted* tree reported (provably.fast, sig.golf). A record produced
    on such a core cannot say which code produced it.
    """
    if not inst.editable or not (inst.url or "").startswith("file://"):
        return []
    root = inst.url.removeprefix("file://")
    try:
        dirty = _git(["-C", root, "status", "--porcelain", "--", "src",
                      "pyproject.toml"]).strip()
        tags = set(_git(["-C", root, "tag", "--list"]).split())
    except AutoresearchError:
        return []        # not a git checkout: nothing to say about its state
    out = []
    if dirty:
        out.append(f"editable core at {root} has uncommitted changes in src/ "
                   f"({len(dirty.splitlines())} path(s)): another session may "
                   "be mid-edit, and records made now name no commit -- "
                   "commit there, or install a tagged release")
    if f"v{inst.version}" not in tags:
        out.append(f"editable core declares {inst.version}, which no tag "
                   f"v{inst.version} names: a min_core pin on it pins nothing "
                   "-- tag the release, or install one")
    return out


def upstream_url(config, ref: str | None = None) -> tuple[str, str]:
    """Where to pull from: the domain's `[upstream]` table if it declares one,
    else where pip says this core was installed from. The override exists so a
    fork or a mirror is a one-line domain decision."""
    up = getattr(config, "upstream", None)
    if up is not None and up.url:
        return up.url, ref or up.ref or DEFAULT_REF
    inst = installed()
    if (inst.url and not inst.editable
            and inst.url.startswith(("http://", "https://", "git+", "ssh://", "git@"))):
        return inst.url.removeprefix("git+"), ref or inst.ref or DEFAULT_REF
    if inst.editable:
        source = inst.url or "a local checkout"
        raise AutoresearchError(
            f"autoresearch is installed editable from {source}; there is "
            "nothing to pull here -- update that checkout and reinstall, or "
            "declare an [upstream] url in domain.toml to pull from a fixed "
            "remote")
    raise AutoresearchError(
        "cannot tell where this core came from: no [upstream] table in "
        "domain.toml, and the install recorded no source url. Declare one:\n\n"
        "  [upstream]\n"
        f"  url = \"{DEFAULT_UPSTREAM}\"\n"
        f"  ref  = \"{DEFAULT_REF}\"")


# -- talking to upstream ------------------------------------------------------

def _git(args, timeout: float = TIMEOUT_SECONDS) -> str:
    try:
        proc = subprocess.run(["git", *args], capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise AutoresearchError(
            f"git {args[0]} timed out after {TIMEOUT_SECONDS}s; "
            "is the machine offline?") from exc
    if proc.returncode != 0:
        raise AutoresearchError(
            f"git {args[0]} failed ({proc.returncode}): "
            f"{proc.stderr.strip()[:300]}")
    return proc.stdout


def remote_head(url: str, ref: str = DEFAULT_REF) -> str | None:
    """The commit upstream's `ref` points at, following a tag if the ref names
    one. None means the remote has no such ref -- which is a configuration
    error the caller reports, not an empty result to guess past."""
    out = _git(["ls-remote", url, f"refs/heads/{ref}", f"refs/tags/{ref}",
                f"refs/tags/{ref}^{{}}"])
    peeled = None
    for line in out.splitlines():
        sha, _, name = line.partition("\t")
        if name == f"refs/heads/{ref}":
            return sha
        if name == f"refs/tags/{ref}^{{}}":
            peeled = sha
    if peeled:
        return peeled
    for line in out.splitlines():
        sha, _, name = line.partition("\t")
        if name == f"refs/tags/{ref}":
            return sha
    return None


def remote_tags(url: str) -> dict[str, str]:
    """Every tag upstream, peeled where annotated, so a version compare is
    comparing commits rather than objects."""
    out = _git(["ls-remote", "--tags", url])
    tags: dict[str, str] = {}
    for line in out.splitlines():
        sha, _, name = line.partition("\t")
        name = name.removeprefix("refs/tags/").removeprefix("^{}")
        if name:
            tags[name] = sha
    return tags


def _pull_status(url: str, ref: str, local: str,
                 limit: int = 30) -> tuple[str, str, str | None]:
    """Compare a local commit against a remote ref, with one clone.

    Returns `(head, relation, changelog)`. The relation is one of `same`,
    `behind`, `diverged` (both commits known, neither containing the other)
    or `unpushed` (the clone never saw our commit at all, so the ancestry
    question cannot even be asked). Only `behind` has anything to pull, and
    only `same` is "up to date": reporting the other two as current is a claim
    the comparison did not earn (sig.golf H15 -- a checkout whose commit
    upstream has never seen printed "up to date" beside a different upstream
    head, which is the reading that stops someone looking).

    A clone is needed either way, so the ancestry check and the changelog come
    out of the same one.
    """
    with tempfile.TemporaryDirectory(prefix="ar-upstream-") as tmp:
        clone = pathlib.Path(tmp) / "upstream"
        subprocess.run(
            ["git", "clone", "--quiet", "--no-checkout", url, str(clone)],
            capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=True)
        head = None
        for candidate in (f"refs/remotes/origin/{ref}",
                          f"refs/tags/{ref}^{{}}",    # annotated: peel to commit
                          f"refs/tags/{ref}"):       # lightweight: the tag is it
            proc = subprocess.run(
                ["git", "-C", str(clone), "rev-parse", "--verify", "--quiet",
                 candidate],
                capture_output=True, text=True, timeout=TIMEOUT_SECONDS)
            if proc.returncode == 0:
                head = proc.stdout.strip().splitlines()[0]
                break
        if head is None:
            raise AutoresearchError(
                f"upstream {url} has no branch or tag named {ref!r}; "
                "check the [upstream] table or pass --ref")
        if local == head:
            return head, "same", None
        ancestor = subprocess.run(
            ["git", "-C", str(clone), "merge-base", "--is-ancestor",
             local, head], capture_output=True, text=True,
            timeout=TIMEOUT_SECONDS)
        if ancestor.returncode != 0:
            # 1: both commits are known and neither contains the other.
            # 128: the clone never saw our commit -- it was never pushed.
            # Neither is something to pull, and neither is "up to date".
            relation = "diverged" if ancestor.returncode == 1 else "unpushed"
            return head, relation, None
        log = subprocess.run(
            ["git", "-C", str(clone), "log", "--oneline", "--no-decorate",
             f"{local}..{head}"],
            capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=True)
    lines = [line for line in log.stdout.splitlines() if line.strip()]
    shown = lines[:limit]
    tail = f"\n  ... and {len(lines) - len(shown)} more" if len(lines) > limit else ""
    body = "\n".join(f"  {line}" for line in shown) + tail
    return head, "behind", body or None


def changelog(url: str, old: str, new: str, limit: int = 30) -> str | None:
    """What changed between two commits, best effort.

    Needs a clone, so offline it degrades to None: the check that found the
    update must not fail because the summary of it could not be fetched."""
    try:
        with tempfile.TemporaryDirectory(prefix="ar-upstream-") as tmp:
            clone = pathlib.Path(tmp) / "upstream"
            subprocess.run(
                ["git", "clone", "--quiet", "--no-checkout", url, str(clone)],
                capture_output=True, text=True, timeout=TIMEOUT_SECONDS,
                check=True)
            log = subprocess.run(
                ["git", "-C", str(clone), "log", "--oneline", "--no-decorate",
                 f"{old}..{new}"],
                capture_output=True, text=True, timeout=TIMEOUT_SECONDS,
                check=True)
        lines = [line for line in log.stdout.splitlines() if line.strip()]
        if not lines:
            return None
        shown = lines[:limit]
        tail = f"\n  ... and {len(lines) - len(shown)} more" if len(lines) > limit else ""
        return "\n".join(f"  {line}" for line in shown) + tail
    except (subprocess.SubprocessError, AutoresearchError, OSError):
        return None


def _vkey(version: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", version) or [0])


def latest_tag(tags: dict[str, str]) -> str | None:
    versioned = [t for t in tags if re.match(r"^v?\d+(\.\d+)*$", t)]
    return max(versioned, key=_vkey) if versioned else None


# -- the plan ----------------------------------------------------------------

@dataclass
class UpdatePlan:
    install: Install
    url: str
    ref: str
    head: str
    #: How the local commit relates to the upstream ref: `same`, `behind`,
    #: `diverged` (both known, neither contains the other) or `unpushed` (the
    #: clone never saw our commit). Only `behind` has anything to pull, and
    #: only `same` is "up to date" -- the other two say so out loud, because
    #: they are the cases where "up to date" is a claim the comparison did not
    #: earn (sig.golf H15).
    relation: str = "same"
    changelog: str | None = None
    #: for an editable checkout, the commit the checkout itself is on --
    #: distinct from install.commit, which only a pip-recorded git install has
    local: str | None = None

    @property
    def behind(self) -> bool:
        """True only when upstream contains our commit and has moved past it."""
        return self.relation == "behind"

    def summary(self) -> str:
        inst = self.install
        if inst.editable:
            state = f" (editable from {inst.url})"
        elif inst.commit:
            state = f" @ {inst.commit[:12]}"
        else:
            state = " (not git-pinned)"
        local = f" @ {self.local[:12]}" if self.local else ""
        return (f"installed   core {inst.version}{state}{local}\n"
                f"upstream    {self.url}  {self.ref} @ {self.head[:12]}")


def _editable_head(inst: Install) -> str | None:
    """The HEAD of an editable checkout, so a source install can still be
    compared against upstream. None when the checkout cannot be read."""
    if not inst.url or not inst.url.startswith("file://"):
        return None
    path = pathlib.Path(inst.url.removeprefix("file://"))
    if not path.is_dir():
        return None
    try:
        # .strip(): rev-parse emits a trailing newline, and an unstripped SHA
        # compares unequal to the ls-remote one -- behind-always, forever.
        return _git(["-C", str(path), "rev-parse", "HEAD"]).strip() or None
    except AutoresearchError:
        return None


def plan_update(config, ref: str | None = None) -> UpdatePlan:
    """Compare the install against upstream. Raises when upstream cannot be
    reached or the declared ref does not exist there -- a plan that silently
    compared nothing would read as 'up to date'."""
    inst = installed()
    url, ref = upstream_url(config, ref)
    commit = inst.commit or (_editable_head(inst) if inst.editable else None)
    if commit:
        # The ancestry property is not editable-path-only: a pip install
        # pinned to a commit upstream does not contain must not read as an
        # update. The clone this path does anyway resolves the ref.
        head, relation, log = _pull_status(url, ref, commit)
    else:
        # Not a git install (a version pin from a package index, say):
        # compare against the newest tag, the only honest comparable.
        head = remote_head(url, ref)
        if head is None:
            raise AutoresearchError(
                f"upstream {url} has no branch or tag named {ref!r}; "
                "check the [upstream] table or pass --ref")
        newest = latest_tag(remote_tags(url))
        relation = ("behind" if newest is not None
                    and _vkey(newest) > _vkey(inst.version) else "same")
        log = None
    return UpdatePlan(install=inst, url=url, ref=ref, head=head,
                      relation=relation, changelog=log,
                      local=commit if inst.editable else None)


# -- applying it --------------------------------------------------------------

def pip_command(url: str, commit: str) -> list[str]:
    """Pinned to the resolved SHA, never to a moving ref name: what lands must
    be what was checked, or 'deliberately' means nothing."""
    prefix = "git+file://" if url.startswith("/") else "git+"
    return [sys.executable, "-m", "pip", "install", "--force-reinstall",
            f"autoresearch @ {prefix}{url}@{commit}"]


def _pip_install(cmd: list[str]) -> str:
    """Run pip, then ask a fresh interpreter what landed -- this process still
    has the old modules loaded, so asking it would report the past."""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=TIMEOUT_SECONDS * 5)
        probe = subprocess.run(
            [sys.executable, "-c",
             "from autoresearch.skills import core_version; print(core_version())"],
            capture_output=True, text=True, timeout=TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise AutoresearchError(
            f"pip did not finish within {TIMEOUT_SECONDS * 5}s; is the "
            "machine offline? The install may be partial") from exc
    if proc.returncode != 0:
        raise AutoresearchError(
            f"pip install failed ({proc.returncode}):\n"
            f"{proc.stderr.strip()[-800:]}")
    if probe.returncode != 0:
        raise AutoresearchError(
            f"the upgraded core does not import ({probe.returncode}):\n"
            f"{probe.stderr.strip()[-500:]}")
    return probe.stdout.strip()


def _verify(config) -> list[str]:
    """Re-render, then validate, in a fresh interpreter.

    Returns one string per problem line; render failures read as problems too.
    This never raises for a failing domain -- a failing domain is exactly the
    evidence the rollback decision needs."""
    def run(*args: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                # --domain is a global option: after the verb, argparse
                # refuses it, and every upgrade read as broken (starks H2).
                [sys.executable, "-m", "autoresearch.cli",
                 "--domain", str(config.paths.root), *args],
                capture_output=True, text=True, timeout=TIMEOUT_SECONDS * 5)
        except subprocess.TimeoutExpired:
            # A wedged verify must not escape as a traceback: the caller needs
            # a problem list to roll back on, not an exception to die on with
            # the new core already installed.
            return subprocess.CompletedProcess(
                args, returncode=124, stdout="",
                stderr=f"timed out after {TIMEOUT_SECONDS * 5}s")

    problems: list[str] = []
    render = run("render")
    if render.returncode != 0:
        problems.append(f"render failed ({render.returncode}): "
                        f"{render.stderr.strip()[-400:]}")
    validate = run("validate")
    if validate.returncode != 0:
        body = (validate.stdout + "\n" + validate.stderr).strip()
        problems += [line for line in body.splitlines() if line.strip()] or \
            [f"validate failed ({validate.returncode}) with no output"]
    return problems


@dataclass
class UpdateResult:
    ok: bool
    rolled_back: bool
    detail: list[str]


def apply_update(config, plan: UpdatePlan, *, installer=None, verifier=None) -> UpdateResult:
    """Install the plan's head, re-render, validate, and only roll back when
    the upgrade made validation worse.

    `installer` and `verifier` are injectable so the sequence is testable
    without pip or a network: the installer takes the pip command and returns
    the freshly installed core version; the verifier takes the config and
    returns the problem list. Defaults do the real thing."""
    if plan.install.commit == plan.head:
        return UpdateResult(ok=True, rolled_back=False,
                            detail=[f"already at {plan.head[:12]}"])
    if plan.install.editable:
        raise AutoresearchError(
            "this core is installed editable from "
            f"{plan.install.url or 'a local checkout'}; pip has nothing to "
            "replace. Pull that checkout and reinstall -- or declare a "
            "non-editable pin when the project is not being developed "
            "alongside the core.")

    installer = installer or _pip_install
    verifier = verifier or _verify
    detail: list[str] = []

    # A human-gated domain refuses before anything runs -- including before
    # the pre-check below, which regenerates the views.
    config.policy.check_command(" ".join(pip_command(plan.url, plan.head)))

    # The pre-check is what makes "only new problems roll back" possible.
    before = set(verifier(config))
    if before:
        detail.append(f"{len(before)} validation problem(s) existed before the "
                      "upgrade; they do not block it and are not caused by it")

    # The installer reports what actually landed, from a fresh interpreter --
    # this process still has the old modules loaded and would report the past.
    new_version, failure = None, None
    try:
        new_version = installer(pip_command(plan.url, plan.head))
        detail.append(f"installed core {new_version} @ {plan.head[:12]} "
                      f"from {plan.url} ({plan.ref})")
        after = verifier(config)
    except AutoresearchError as exc:
        # An upgrade that cannot even complete is the strongest possible new
        # problem; it goes through the same rollback decision as any other.
        failure = exc
        after = []
    new_problems = [p for p in after if p not in before]
    if failure and not new_problems:
        new_problems = [f"the upgrade could not be completed: {failure}"]
    if new_problems:
        detail += new_problems
        rolled = _rollback(config, plan, installer, verifier, detail,
                           len(new_problems))
        return UpdateResult(ok=False, rolled_back=rolled, detail=detail)

    detail.append("re-rendered and validated clean under the new core")
    memo = _write_memo(config, plan, new_version)
    detail.append(f"wrote {memo.relative_to(config.paths.root)}")
    return UpdateResult(ok=True, rolled_back=False, detail=detail)


def _rollback(config, plan: UpdatePlan, installer, verifier, detail: list[str],
              new_problem_count: int) -> bool:
    """Put the previous core back and re-render with it. Returns whether the
    project was actually restored -- a rollback that silently failed would be
    a failure that reads as a result, the shape this harness exists to kill."""
    if not plan.install.commit:
        detail.append(
            "the upgrade introduced new problem(s) and the previous install "
            "recorded no commit to roll back to; reinstall the version you had")
        return False
    try:
        installer(pip_command(plan.url, plan.install.commit))
        verifier(config)   # re-render with the core that owns the views
    except AutoresearchError as exc:
        detail.append(
            f"ROLLBACK FAILED: the project may be left on the upgraded core. "
            f"Reinstall it by hand: pip install --force-reinstall "
            f"autoresearch @ git+{plan.url}@{plan.install.commit} ({exc})")
        return False
    detail.append(
        f"rolled back to core {plan.install.version} "
        f"@ {plan.install.commit[:12]}: the upgrade introduced "
        f"{new_problem_count} new problem(s). Fix upstream or here before "
        "taking it; the record is unchanged.")
    return True


def _write_memo(config, plan: UpdatePlan, new_version: str) -> pathlib.Path:
    """The record learns that the core moved. An environment change observed
    and not written is the H39 shape: reproducible by nobody, later."""
    date = dt.datetime.now(dt.UTC).date().isoformat()
    path = config.paths.memos / f"core-update-{date}-{plan.head[:12]}.md"
    old = plan.install
    lines = [
        f"# Core updated: {old.version}"
        + (f" ({old.commit[:12]})" if old.commit else "") +
        f" -> {new_version} ({plan.head[:12]})",
        "",
        f"- date: {_now()}",
        f"- source: {plan.url} ({plan.ref})",
        "",
        "Records written before this update were written by the previous core",
        "and stand as they are; validation accepts them as they were found.",
        "",
    ]
    if plan.changelog:
        lines += ["## What changed", "", plan.changelog, ""]
    config.paths.memos.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines))
    return path


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
