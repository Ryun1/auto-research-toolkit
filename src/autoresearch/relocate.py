"""Pointer-preserving relocation of oversized inbox evidence (QSB H32).

`ar validate` warns on every inbox file past 64 KiB with the standing advice
that terminal evidence belongs in `data/artifacts/` -- but until now the core
offered no way to act on the warning. A bare `mv` dangles every recorded
pointer: closed entries' `result.memo` and open entries' `sources` fields cite
the inbox path, the generated views repeat them, and `ar validate` then fails
on a memo that no longer exists (the H74/H117 failure class the close gate
exists to prevent).

So the move is a state surgery with one writer, like every other mutation:
check every refusal up front, copy the file, rewrite each recorded pointer
through the entry store (atomic replace, history event per entry), regenerate
the views, and only then remove the source. Until that last step the evidence
lies under both names and every pointer, old or new, opens it; a run that dies
anywhere is finished by running the same command again. Closed entries are
rewritten too -- the verdict's evidence memo changes location, never content,
and the history event keeps that accountable.

A pointer is often a path inside a longer text (`inbox/x.md:12`,
`a.md; inbox/x.md section 3`). The path is replaced where it stands and the
rest is kept. What still cites the old path after that -- prose, run rows,
documents, another domain's record -- is not this verb's to edit, so it is
named.
"""
from __future__ import annotations

import ast
import datetime as dt
import filecmp
import os
import pathlib
import re
import shutil
import subprocess
import unicodedata

from . import owned, render
from .config import CONFIG_NAME
from .entries import Event, Store, _now
from .errors import AutoresearchError
from .runs import _overlaps, _spelling, _spellings, validate_output_path

#: What may stand right before a path inside a longer text. Not `:`, since
#: `HEAD:inbox/x.md` and `host:inbox/x.md` are not the file in this tree.
_BEFORE = re.compile(r"""[\s;,"'`(\[{<|]""")
#: And right after it: `x.md:12`, `x.md#h`, `x.md)`, the full stop of a
#: sentence. Anything else may continue the name: `x.md.bak`, `x.md~`.
_AFTER = r"""[;,:#"'`)\]}>|]|\.?$|\.(?=[\s;,:"'`)\]}>|])"""
#: Citations that are only named may stand after more, and before more.
_BEFORE_NAMED = re.compile(r"[^\w./~-]")
_AFTER_NAMED = r"(?![\w/~-]|\.\w)"
_STRING = r"""(?:'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")"""
_VALUE = rf"(?:{_STRING}|\[(?:{_STRING}(?:, {_STRING})*)?\]|[^\s,()'\"\[\]]+)"
#: One change of an amend event: `sources += ['a']`, or `sources=['a'] (was [])`
#: as older cores wrote it.
_CHANGE = re.compile(rf"([\w.]+)(=| \+= | -= )({_VALUE})(?: \(was ({_VALUE})\))?", re.DOTALL)
#: What a domain, this one or another of the workspace, keeps for itself.
_KEPT_FOR_ITSELF = frozenset({".ar", ".cache", ".locks"})
#: How far back a path that ends here can begin.
_REACH = 1024


def _under(path: pathlib.Path, ancestor: pathlib.Path) -> bool:
    try:
        path.relative_to(ancestor)
        return True
    except ValueError:
        return False


def _on_disk(root: pathlib.Path, path: pathlib.Path) -> pathlib.Path:
    """`path` below `root` as the disk spells it, as far as it exists.

    On a disk that ignores case `inbox/X.md` opens `inbox/x.md`, and
    `Path.resolve` keeps the caller's spelling. A pointer compared with that
    spelling matches nothing, and one written with it dangles on Linux."""
    if not _under(path, root):
        return path
    current = root
    for part in path.relative_to(root).parts:
        found = current / part
        if found.exists() and part not in (names := os.listdir(current)):
            wanted = _spelling(pathlib.Path(part))
            found = next((current / n for n in names
                          if _spelling(pathlib.Path(n)) == wanted
                          and found.samefile(current / n)), None)
            if found is None:
                raise AutoresearchError(
                    f"{part!r} in {current} has another name on this disk; "
                    "spell the path as the directory lists it")
        current = found
    return current


class _Pointers:
    """The texts that name one file of the domain, `src`.

    A text names it when the path in it leads there from `base`, however it is
    spelled: absolute, `inbox/../inbox/x.md`, through an inbox that is a link."""

    def __init__(self, src: pathlib.Path):
        self.src, self.spelled = src, _spelling(src)
        self.spaced = re.search(r"\s", str(src)) is not None
        self.known: dict[tuple[pathlib.Path, str], bool] = {}
        name = "|".join(sorted({re.escape(unicodedata.normalize(form, src.name))
                                for form in ("NFC", "NFD")}))
        # After a name with no suffix a space may be part of a longer one:
        # `inbox/run notes.md` is not `inbox/run`.
        after = _AFTER + (r"|\s" if src.suffix else r"|\n")
        self.whole = re.compile(f"(?:{name})(?={after})", re.IGNORECASE)
        self.named = re.compile(f"(?:{name}){_AFTER_NAMED}", re.IGNORECASE)
        try:
            beside = os.listdir(src.parent)
        except OSError:                         # moved, and its directory gone
            beside = []
        short = src.name.casefold()             # `X.md` beside it is no longer
        self.longer = tuple(other for other in map(str.casefold, beside)
                            if other != short and other.startswith(short))

    def leads_here(self, path: pathlib.Path, or_may: bool = False) -> bool:
        """The record may spell the file another way than the disk does. Then
        the disk is asked, since on Linux that is another file. With `or_may`,
        a spelling that names nothing on the disk counts too."""
        try:
            found = path.resolve()
            return found == self.src or (_spelling(found) == self.spelled and (
                or_may and not found.exists() or found.samefile(self.src)))
        except (OSError, ValueError, RuntimeError):     # a loop, a NUL, too long
            return False

    @staticmethod
    def _starts(before, text: str, at: int, spaced: bool = True) -> list[int]:
        """Where a path that runs up to the name at `at` may begin, the
        longest path first. Unless `spaced`, it has no space in it."""
        floor = max(0, at - _REACH)
        if not spaced:
            floor += max((m.end() for m in re.finditer(r"\s", text[floor:at])), default=0)
        return [*([floor] if floor == 0 or not spaced else []),
                *(m.end() for m in before.finditer(text, floor, at))]

    def _is_longer(self, text: str, at: int) -> bool:
        """A file beside this one is called `x.md:12` or `x.md copy`."""
        return bool(self.longer) and text[at:at + 256].casefold().startswith(self.longer)

    def _start(self, text: str, match, base: pathlib.Path) -> int | None:
        starts = self._starts(_BEFORE, text, match.start())
        paths = {start: base / text[start:match.end()] for start in starts}
        for start in starts:
            if _exists(paths[start]):
                # `old inbox/x.md` is a file in `old inbox/` where there is one.
                return start if self.leads_here(paths[start]) else None
        return next((start for start in reversed(starts)
                     if self.leads_here(paths[start])), None)

    def rewrite(self, text: str, base: pathlib.Path, new: str) -> tuple[str, int]:
        """`text` with each path to the file replaced, and how many were."""
        kept, text = text, text.strip()
        out, done, count = [], 0, 0
        for match in self.whole.finditer(text):
            if self._is_longer(text, match.start()):
                continue
            start = self._start(text, match, base)
            if start is not None and start >= done:
                out += [text[done:start], new]
                done, count = match.end(), count + 1
        return ("".join([*out, text[done:]]), count) if count else (kept, 0)

    def cited(self, text: str, bases) -> bool:
        """Whether `text` names the file at all, in a form that is rewritten
        or not. A wrong yes costs a line of output, never a pointer.

        A record says one path thousands of times, so each is looked up once,
        and without the prose before it, which is never the same twice."""
        def leads_here(base, name):
            if (base, name) not in self.known:
                self.known[base, name] = self.leads_here(base / name, or_may=True)
            return self.known[base, name]

        return any(
            leads_here(base, text[start:match.end()])
            for match in self.named.finditer(text)
            if not self._is_longer(text, match.start())
            for start in self._starts(_BEFORE_NAMED, text, match.start(), self.spaced)
            for base in bases)


def _exists(path: pathlib.Path) -> bool:
    try:
        return path.exists()
    except (OSError, ValueError):               # too long, a NUL: names no file
        return False


def _same(source: pathlib.Path, target: pathlib.Path) -> bool:
    """Byte for byte, and read now: the last look before the source goes."""
    filecmp.clear_cache()
    try:
        return target.is_file() and filecmp.cmp(source, target, shallow=False)
    except FileNotFoundError:
        if source.exists():
            return False
        raise AutoresearchError(
            f"{source} was removed by somebody else while it was being moved; run "
            "the same command again, which says what is left to do") from None


def _copy(source: pathlib.Path, target: pathlib.Path) -> None:
    """The whole file under its new name or nothing there, and never over a
    file that appeared meanwhile: a link does not replace one."""
    temporary = target.with_name(f".relocate.{os.getpid()}.tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(source, temporary)
            with temporary.open("rb") as stream:
                os.fsync(stream.fileno())       # the source is about to go
            try:
                os.link(temporary, target)
            except FileExistsError:
                raise
            except OSError:                     # a disk with no hard links
                if os.path.lexists(target):
                    raise
                os.rename(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    except OSError as exc:
        raise AutoresearchError(
            f"could not copy {source} to {target} ({exc}); no pointer was "
            "changed and nothing was removed") from exc


def _repoint(entry, pointers: _Pointers, root: pathlib.Path, new: str) -> dict[str, int]:
    """Point `entry` at the new path, in memory: each field changed, and the
    number of pointers in it."""
    fields = {}
    rewritten = [pointers.rewrite(text, root, new) for text in entry.sources]
    if count := sum(n for _, n in rewritten):
        entry.sources, fields["sources"] = [text for text, _ in rewritten], count
    if entry.result is not None:
        memo, count = pointers.rewrite(entry.result.memo or "", root, new)
        if count:
            entry.result.memo, fields["result.memo"] = memo, count
    return fields


def _when(value, last: bool = False) -> dt.datetime:
    """A time of the record. YAML makes a date of an unquoted `2026-04-01`; it
    began at midnight and, for `last`, lasted all day."""
    try:
        at = dt.datetime.fromisoformat(str(value))
    except ValueError:
        raise AutoresearchError(
            f"{value!r} in the record is not a time, so it does not show which "
            "file a pointer means") from None
    if last and len(str(value)) <= len("2026-04-01"):
        at += dt.timedelta(days=1)
    return at if at.tzinfo else at.replace(tzinfo=dt.UTC)


def _moves(entries, old: str) -> list[tuple[dt.datetime, str]]:
    """When this verb moved a file called `old`, and to where, first to last."""
    head = f"{old} -> "
    return sorted(
        (_when(event.at), re.split(r" \((?=sources|result\.memo)",
                                   event.detail[len(head):])[0])
        for entry in entries for event in entry.history
        if event.kind == "relocate" and event.detail.startswith(head))


def _citing(entry, pointers: _Pointers, root: pathlib.Path) -> list[tuple[str, str]]:
    """Each pointer to the file in `entry`: its field, and the text it is in."""
    memo = entry.result.memo or "" if entry.result is not None else ""
    return [(field, text) for field, text in
            (*(("sources", source) for source in entry.sources), ("result.memo", memo))
            if pointers.rewrite(text, root, "")[1]]


def _added(detail: str) -> set[str] | None:
    """The sources an amend added, or None where its text cannot be read."""
    out, at = set(), len("set ")
    while detail.startswith("set ") and (change := _CHANGE.match(detail, at)):
        name, how, value, was = change.groups()
        if name == "sources" and how != " -= ":
            try:
                out |= set(ast.literal_eval(value)) - set(ast.literal_eval(was or "[]"))
            except (ValueError, SyntaxError):
                return None
        at = change.end()
        if at == len(detail) or detail.startswith(": ", at):        # and the reason
            return out
        if not detail.startswith(", ", at):
            return None
        at += len(", ")
    return None


def _is_newer(entry, field: str, text: str, moved: dt.datetime, name: str) -> bool | None:
    """Whether the pointer `text` was recorded after `moved`, and so means a
    later file of the same name. None where the record does not show it.

    Asked of one pointer, never of a field: an amend that corrects `x.md:12`
    says nothing of the `x.md:40` beside it."""
    if field == "result.memo":
        first, last = _when(entry.result.at), _when(entry.result.at, last=True)
    else:
        first, last = _when(entry.created), _when(entry.created, last=True)
        amends = [event.detail for event in entry.history
                  if event.kind == "amend" and _when(event.at) >= moved]
        added = [_added(detail) for detail in amends]
        if any(text in sources for sources in added if sources):
            return True
        if first <= moved and any(sources is None and name in detail
                                  for sources, detail in zip(added, amends, strict=True)):
            return None
    return True if first > moved else False if last <= moved else None


def _check_moved(entries, citing, source, src, target, old: str, new: str) -> None:
    """The source is gone: refuse unless the record proves `new` is the file
    its pointers mean.

    This verb removes a source last, so pointers to a missing one were left by
    a core that moved first, by a bare `mv`, or by a peer since. The bytes at
    `new` do not say where they came from. The `relocate` events do: each says
    where `old` went and when, and a pointer older than the first of them means
    the file that went there."""
    missing = f"no such file: {source}"
    if not target.is_file():
        raise AutoresearchError(missing)
    moves = _moves(entries, old)
    if moves and moves[0][1] == new:
        citing = [(entry, found) for entry, found in citing
                  if any(_is_newer(entry, *pointer, moves[0][0], src.name) is not False
                         for pointer in found)]
        if not citing:
            return
    if not citing:
        raise AutoresearchError(
            f"{missing}\nNo entry cites it. If it was moved to {new}, which "
            "exists, nothing is left to do.")
    raise AutoresearchError(
        f"{missing}\nStill cited by {', '.join(e.id for e, _ in citing)}. "
        f"{new} exists, but nothing in the record shows that it is the file "
        "they mean.\n"
        f"If it is, copy it back to {old} and run this again: the pointers are "
        f"rewritten and the copy removed. If not, restore {old}, e.g. from git.")


def _refuse_other_bytes(entries, target, old: str, new: str) -> None:
    """Something else is at the destination: a file nobody meant to touch, or
    this file, copied by a run that died and edited since."""
    if target.is_dir():
        raise AutoresearchError(f"destination exists: {new} is a directory")
    moves = [when for when, where in _moves(entries, old) if where == new]
    raise AutoresearchError(
        f"destination exists: {new}, and it does not hold the bytes of {old}.\n"
        + (f"The record says that {old} was moved there on {moves[0]:%Y-%m-%d}. "
           if moves else "")
        + f"If a run that was interrupted began this relocation, one of the two "
        "was edited since: copy the one to keep over the other and run this "
        f"again. If {old} is another file, pass --to another path")


def _check_reused(entries, citing, root, src, target, old: str, new: str) -> None:
    """The source is there: refuse where a pointer may mean an earlier file of
    this name. A core that knew no `inbox/x.md:12` left such pointers behind
    when it moved `inbox/x.md`; they are not about the `inbox/x.md` of today."""
    moves = _moves(entries, old)
    if not target.exists() and any(where == new for _, where in moves):
        raise AutoresearchError(
            f"an earlier {old} was moved to {new}, which the record cites and "
            f"which is gone. If {old} is that file, copy it to {new} and run this "
            "again; if not, pass --to another path")
    if not moves or moves[0][1] == new or _same(src, root / moves[0][1]):
        return
    when, where = moves[0]
    doubtful = [(entry, field, text) for entry, found in citing for field, text in found
                if not _is_newer(entry, field, text, when, src.name)]
    if not doubtful:
        return
    ids = dict.fromkeys(entry.id for entry, _, _ in doubtful)
    said = [
        f"The record says that {old} was moved to {where} on {when:%Y-%m-%d}, and "
        f"{', '.join(ids)} may cite it from before that. "
        + ("The two files now differ." if (root / where).is_file() else
           f"{where} is gone: restore it first, e.g. from git."),
        "If that relocation was interrupted and one of the two was edited since, "
        "copy the one to keep over the other and run this again with "
        f"--to {where}.",
        f"If {old} is another file, first point each of these at the file it means:"]
    if sources := [f"    {entry.id}: {text!r}" for entry, field, text in doubtful
                   if field == "sources"]:
        said += [
            "  a source, with `ar entry amend <id> --drop-source <old> --source "
            f"<new>`; one that means today's {old} is dropped and added as it is",
            *sources]
    if memos := [entry for entry, field, _ in doubtful if field == "result.memo"]:
        said.append(
            f"  a memo ({', '.join(entry.id for entry in memos)}), with `ar close <id> "
            "--reopen --reopen-reason context --why ...`, `ar claim <id>`, then `ar "
            f"close <id> <verdict> --memo {where} --summary ...`")
        if retired := [entry.id for entry in memos if entry.status == "superseded"]:
            said.append(f"    {', '.join(retired)}: the verdict `superseded` also needs "
                        "`--superseded-by <the entry that replaced it>`")
    raise AutoresearchError("\n".join(said))


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict | list | tuple):
        for item in value.values() if isinstance(value, dict) else value:
            yield from _strings(item)


def _files_naming(top: pathlib.Path, name: str) -> list[pathlib.Path] | None:
    """The files below `top` that hold `name`, of those git tracks or would
    add; None where git cannot say."""
    forms = sorted({unicodedata.normalize(form, name) for form in ("NFC", "NFD")})
    try:
        proc = subprocess.run(
            ["git", "grep", "-lzIiF", "--untracked",
             *(part for form in forms for part in ("-e", form))],
            cwd=top, capture_output=True)
    except OSError:                             # no git on this machine
        return None
    if proc.returncode not in (0, 1):           # not a checkout
        return None
    return sorted(top / os.fsdecode(n) for n in proc.stdout.split(b"\0") if n)


def _still_citing(config, entries, pointers: _Pointers) -> tuple[list[str], str]:
    """What names the old path once every pointer is rewritten: the entries'
    other text, then each file of the workspace with its lines. And why the
    files were not searched, where they were not.

    An entry's `relocate` events name it for good, and are how a later run
    knows where it went; the views are rendered from the entries."""
    root = config.paths.root
    out, texts, past = [], [], []
    for entry in entries:
        data = entry.to_dict()
        data["history"] = [event for event in data.get("history", [])
                           if event["kind"] != "relocate"]
        fields = [name for name, value in data.items()
                  if any(pointers.cited(text, (root,)) for text in _strings(value))]
        if fields == ["history"]:
            past.append(entry.id)
        elif fields:
            texts.append(f"{entry.id} ({', '.join(fields)})")
    if texts:
        out.append(f"the text of {', '.join(texts)}")
    if past:                    # append-only, so there is nothing to do about it
        out.append(f"the history of {', '.join(past)}")
    skipped = [config.paths.entries, pointers.src,
               *(root / view for view in render.view_paths(config))]
    top = config.umbrella_root or root
    found = _files_naming(top, pointers.src.name)
    for path in found or []:
        if (any(_under(path, other) for other in skipped)
                or not _KEPT_FOR_ITSELF.isdisjoint(path.relative_to(top).parts)):
            continue
        # A document links from where it stands, a record from its domain.
        domain = next((folder for folder in path.parents
                       if (folder / CONFIG_NAME).is_file() or folder == top), top)
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        lines = [str(n) for n, line in enumerate(text.split("\n"), 1)
                 # In JSON a line break before the path is written `\n`.
                 if pointers.cited(re.sub(r"\\[nrt]", "  ", line), (domain, path.parent))]
        if lines:
            more = f" and {len(lines) - 5} more" if len(lines) > 5 else ""
            out.append(f"{os.path.relpath(path, root)}:{','.join(lines[:5])}{more}")
    inbox = config.paths.memos
    out += [f"{os.path.relpath(path, root)} (a link to it)"
            for path in sorted(inbox.rglob("*"))
            if path.is_symlink() and pointers.leads_here(path)]
    return out, "" if found is not None else f"{top} is not a git checkout"


def relocate(config, source: str, dest: str | None, session: str, why: str) -> dict:
    """Move one inbox file into the findings lane and rewrite its pointers, or
    finish a run that was interrupted doing so."""
    if not why or not why.strip():
        raise AutoresearchError(
            "relocation is a state surgery on recorded pointers; pass --why")
    root = config.paths.root
    src = (root / source).resolve()
    gone = not src.exists()
    if not gone and not src.is_file():
        raise AutoresearchError(f"not a regular file: {source}")
    src = _on_disk(root, src)
    inbox = _on_disk(root, config.paths.memos.resolve())
    if not _under(src, inbox):
        raise AutoresearchError(
            f"no such file: {source}" if gone else
            f"{source} is not under the inbox "
            f"({config.paths.memos}); only handoff-queue evidence is relocated "
            "-- findings-lane paths need no relocation")
    if not gone and any(src == _on_disk(root, (root / view).resolve())
                        for view in render.view_paths(config)):
        raise AutoresearchError(
            f"{source} is a generated view, not evidence: the next render "
            "writes it again")
    if dest is None:
        dest = f"data/artifacts/inbox/{src.name}"
    target = (root / dest).resolve()
    if not _under(target, root.resolve()):
        raise AutoresearchError(f"{dest} escapes the domain root")
    target = _on_disk(root, target)
    new_rel = target.relative_to(root).as_posix()
    # The same bytes under the new name are an interrupted run's copy.
    store = Store(config.paths.entries)
    # An inbox that is a link out of the domain is cited by the link's name.
    listed = config.paths.memos / src.relative_to(inbox)
    old = src if _under(src, root) else listed
    old_rel = (old.relative_to(root) if _under(old, root) else old).as_posix()
    if not gone and target.exists() and not _same(src, target):
        _refuse_other_bytes(store.all(), target, old_rel, new_rel)
    # Folded, not asked of the disk: the destination does not exist yet, and
    # `INBOX/` made beside `inbox/` on Linux is one directory on a Mac.
    if _overlaps(_spellings(target), _spellings(inbox)):
        raise AutoresearchError(
            "destination is still inside the inbox; relocation that stays in "
            "the handoff queue re-runs the same warning on every validate")
    if config.lanes.classify(new_rel) != "findings":
        raise AutoresearchError(
            f"{new_rel} is outside the findings lane, where evidence is "
            "published from; pass --to a path inside it\n"
            + config.lanes.explain([new_rel]))
    # The rule a worker's output and an evidence import answer to.
    validate_output_path(root, new_rel, config.lanes, owned.paths(config))
    nearest = next(p for p in target.parents if p.exists())
    if not nearest.is_dir():
        raise AutoresearchError(
            f"{nearest.relative_to(root)} is a file, so nothing can be moved "
            "below it")

    pointers = _Pointers(src)
    entries = store.all()
    citing = [(entry, found) for entry in entries
              if (found := _citing(entry, pointers, root))]
    if gone:
        _check_moved(entries, citing, source, src, target, old_rel, new_rel)
    else:
        _check_reused(entries, citing, root, src, target, old_rel, new_rel)
        if not target.exists():
            _copy(src, target)

    # Past every refusal: rewrite, then re-render, then remove the source.
    left = []

    def rewrite(hint: str, removed: bool) -> dict[str, int]:
        """Every pointer the store holds now, and how many in each entry. Once
        the source is `removed`, a file of its name is another one, and who
        cites it now may mean that: looked at before each save."""
        done = {}
        for entry in store.all():
            fields = _repoint(entry, pointers, root, new_rel)
            if not fields:
                continue
            if removed and src.exists():
                left.append(entry.id)
                continue
            entry.history.append(Event(
                _now(), "relocate", session,
                f"{old_rel} -> {new_rel} ({', '.join(fields)}): {why}"))
            entry.updated = _now()
            try:
                store.save(entry)
            except AutoresearchError as exc:
                raise AutoresearchError(
                    f"{exc}\nNot every pointer to {old_rel} is rewritten yet; "
                    f"{hint}") from exc
            done[entry.id] = sum(fields.values())
        return done

    again = "run the same command again to finish"
    counts = rewrite(again if gone else f"the file is kept under both names: {again}",
                     removed=gone)
    render.write_views(config, store.all(), leaving=listed)
    if not gone:
        _remove(src, target, old_rel, new_rel)
        # What a peer filed since the first pass read the store cites a file
        # that was there. This pass is short, unlike the search below.
        if late := rewrite(f"the file is moved: copy {new_rel} back to {old_rel} "
                           f"and {again}", removed=True):
            counts = {id: counts.get(id, 0) + late.get(id, 0) for id in {**counts, **late}}
            render.write_views(config, store.all())
    try:
        still, unsearched = _still_citing(config, store.all(), pointers)
    except Exception as exc:        # the move is done, whatever the search meets
        still, unsearched = [], f"{type(exc).__name__}: {exc}"
    return {"from": old_rel, "to": new_rel, "moved": not gone,
            "pointers": sum(counts.values()), "entries": sorted(counts),
            "left": left, "citing": still, "unsearched": unsearched,
            "leftover": [path.relative_to(root).as_posix()
                         for path in sorted(target.parent.glob(".relocate.*.tmp"))]}


def _remove(src: pathlib.Path, target: pathlib.Path, old: str, new: str) -> None:
    """Remove the source, if both files are still what was copied."""
    again = "run the same command again to finish"
    if _same(src, target):
        try:
            src.unlink(missing_ok=True)
        except OSError as exc:
            raise AutoresearchError(
                f"{old} could not be removed ({exc}). The record cites the copy "
                f"at {new}; {again}") from exc
        return
    if not target.is_file():
        raise AutoresearchError(
            f"{new} was removed by somebody else while {old} was being moved, and "
            f"the record cites it: copy {old} to {new} and {again}")
    raise AutoresearchError(
        f"{old} changed while it was being moved, or {new} did, so both are kept. "
        f"The record cites {new}: copy the one to keep over the other and {again}")


def _command(args):
    from .cli import _load
    config = _load(args)
    result = relocate(config, args.file, args.to, args.session, args.why)
    print(f"{'moved' if result['moved'] else 'already moved'} "
          f"{result['from']} -> {result['to']}")
    print(f"rewrote {result['pointers']} pointer(s) across "
          f"{len(result['entries'])} entry(ies): "
          + (", ".join(result["entries"]) if result["entries"] else "none"))
    if result["left"]:
        print(f"a new {result['from']} was written meanwhile, so what these cite is "
              f"left as it is: {', '.join(result['left'])}")
    if result["citing"]:
        print(f"not rewritten, still citing {result['from']}:")
        for line in result["citing"]:
            print(f"  {line}")
    if result["unsearched"]:
        print("run rows and documents were not searched for the old path "
              f"({result['unsearched']})")
    if result["leftover"]:
        print("left by a run of this verb that died, or is still running: "
              + ", ".join(result["leftover"]))
    return 0


def register_parser(subparsers):
    parser = subparsers.add_parser(
        "relocate",
        help="move oversized inbox evidence into the findings lane, "
             "rewriting every recorded pointer")
    parser.add_argument("file", help="path under inbox/, relative to the domain root")
    parser.add_argument("--to",
                        help="destination relative to the domain root "
                             "(default: data/artifacts/inbox/<name>)")
    parser.add_argument("--why", required=True,
                        help="a relocation without a reason is an untraceable "
                             "state surgery")
    parser.set_defaults(func=_command)
