"""Pointer-preserving relocation of oversized inbox evidence (QSB H32).

`ar validate` warns on every inbox file past 64 KiB with the standing advice
that terminal evidence belongs in `data/artifacts/` -- but until now the core
offered no way to act on the warning. A bare `mv` dangles every recorded
pointer: closed entries' `result.memo` and open entries' `sources` fields cite
the inbox path, the generated views repeat them, and `ar validate` then fails
on a memo that no longer exists (the H74/H117 failure class the close gate
exists to prevent).

So the move is a state surgery with one writer, like every other mutation:
check every refusal up front, move the file, rewrite each recorded pointer
through the entry store (atomic replace, history event per entry), regenerate
the views. Closed entries are rewritten too -- the verdict's evidence memo
changes location, never content, and the history event keeps that accountable.
"""
from __future__ import annotations

import os
import pathlib
import shutil

from . import owned, render
from .entries import Event, Store, _now
from .errors import AutoresearchError
from .runs import _overlaps, _spelling, _spellings, validate_output_path


def _normalize(pointer: str) -> str:
    """`./inbox/x` is `inbox/x`; `../../inbox/x` is another domain's file."""
    return str(pathlib.PurePosixPath(pointer.strip()))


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


def relocate(config, source: str, dest: str | None, session: str, why: str) -> dict:
    """Move one inbox file into the findings lane and rewrite its pointers."""
    if not why or not why.strip():
        raise AutoresearchError(
            "relocation is a state surgery on recorded pointers; pass --why")
    root = config.paths.root
    src = (root / source).resolve()
    if not src.exists():
        raise AutoresearchError(f"no such file: {source}")
    if not src.is_file():
        raise AutoresearchError(f"not a regular file: {source}")
    src = _on_disk(root, src)
    inbox = _on_disk(root, config.paths.memos.resolve())
    if not _under(src, inbox):
        raise AutoresearchError(
            f"{source} is not under the inbox "
            f"({config.paths.memos}); only handoff-queue evidence is relocated "
            "-- findings-lane paths need no relocation")
    if dest is None:
        dest = f"data/artifacts/inbox/{src.name}"
    target = (root / dest).resolve()
    if not _under(target, root.resolve()):
        raise AutoresearchError(f"{dest} escapes the domain root")
    target = _on_disk(root, target)
    new_rel = target.relative_to(root).as_posix()
    if target.exists():
        raise AutoresearchError(f"destination exists: {new_rel}")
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
    if src == target:
        raise AutoresearchError("source and destination are the same file")

    store = Store(config.paths.entries)
    entries = store.all()
    old_rel = src.relative_to(root).as_posix()
    spelled = _spelling(pathlib.Path(old_rel))

    def cites(pointer: str) -> bool:
        """The record may spell the file another way than the disk does. Then
        the disk is asked, since on Linux that is another file."""
        name = _normalize(pointer)
        return name == old_rel or (
            _spelling(pathlib.Path(name)) == spelled
            and (root / name).exists() and src.samefile(root / name))

    touched: list[tuple[object, list[str]]] = []
    pointer_count = 0
    for entry in entries:
        fields: list[str] = []
        if any(cites(p) for p in entry.sources):
            entry.sources = [new_rel if cites(p) else p for p in entry.sources]
            fields.append("sources")
        if entry.result is not None and cites(entry.result.memo):
            entry.result.memo = new_rel
            fields.append("result.memo")
        if fields:
            pointer_count += len(fields)
            touched.append((entry, fields))

    # Past every refusal: move, then rewrite, then re-render. Each entry save
    # is an atomic replace, so a crash mid-rewrite leaves whole records --
    # worst case the file moved while some pointers still cite the old path,
    # which `ar validate` names loudly (a missing memo) rather than silently.
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(target))
    for entry, fields in touched:
        entry.history.append(Event(
            _now(), "relocate", session,
            f"{old_rel} -> {new_rel} ({', '.join(fields)}): {why}"))
        entry.updated = _now()
        store.save(entry)
    render.write_views(config, store.all())
    return {"from": old_rel, "to": new_rel,
            "pointers": pointer_count,
            "entries": sorted(e.id for e, _ in touched)}


def _command(args):
    from .cli import _load
    config = _load(args)
    result = relocate(config, args.file, args.to, args.session, args.why)
    print(f"moved {result['from']} -> {result['to']}")
    print(f"rewrote {result['pointers']} pointer(s) across "
          f"{len(result['entries'])} entry(ies): "
          + (", ".join(result["entries"]) if result["entries"] else "none"))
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
