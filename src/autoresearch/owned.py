"""What no worker output, evidence import or relocation may write.

The findings lane says where evidence may land, and a domain draws it as wide
as it likes: one real lane covers all of `state/`. These paths stay the
coordinator's whatever the lane says, because each one decides what runs, what
a row is worth or who approved it, is read by agents as instructions, or is
rewritten by the next render.

The set was three hand-kept tuples -- the loop's, `ar external complete`'s and
the evidence import's -- and they drifted: one protected the attempts, none the
domain's own config or the releases a person signs with `ar promote`. It is
kept once, here, and every route that writes a file somebody else named asks
for it.

Not covered: `.claude/`, `.github/`, and a module planted where a plugin's own
imports would find it first.
"""
from __future__ import annotations

import dataclasses
import pathlib
import re
import stat

from . import attempts, challenge, evaluator, holdout, members, render, runs, usage
from .config import CONFIG_NAME
from .entries import Store

#: a program that runs the script a later token names
_INTERPRETER = re.compile(r"(python|pypy)[\d.]*|(ba|z)?sh|env|uv|node|perl|ruby")


def paths(config) -> tuple[pathlib.Path, ...]:
    """Every path `runs.validate_output_path` must keep an output off: the
    path itself, anything inside it, and any directory around it.

    Never raises on a config that loads: a harvest would lose its evidence to
    a mistake `ar validate` is there to name."""
    p, root = config.paths, config.paths.root
    store = Store(p.entries)
    record = (p.entries, p.claims, p.runs, p.iterations)
    evidence = (p.memos, root / "data/artifacts")
    views = [root / view for view in render.view_paths(config)
             if isinstance(view, str)]
    # `scored` is what scores the next worker (#36) and what no slot may hold (#38).
    scored, scripts = ([root / name for name in names] for names in _code(config))
    # Once each: a kit, a command and the evaluator often name one script, and
    # every file of an import is compared with the whole set.
    return tuple(dict.fromkeys((
        # What the domain is: its config, its goal, the checkout holding both.
        # `.git` is a file in a worktree, and its hooks run on every commit.
        root / CONFIG_NAME, p.goal, root / ".git",
        # The record, and what is kept beside it. A promotion is a person's
        # release of a suspect row; attempts and usage are the spend meters.
        *record, *store.private, runs.promotions_dir(store),
        attempts.directory(config), usage.path(config),
        # The fetched record a target probe answers from.
        challenge.snapshot_path(root).parent,
        # Session records, the stored target and the last benchmark revision
        # are all in `.ar/`; these three may be configured to lie elsewhere.
        root / ".ar", p.workspaces, p.receipts, p.holdout, *scored,
        *_leaving_open(evidence, (
            *views,
            # The rest of the domain's code the core runs.
            *scripts, *_code_dirs([*scored, *scripts], root,
                                  (*record, *views, *evidence)),
            # Agents load a skill as instructions, and `skills.write` is what
            # checks one against the record.
            root / config.skills.dir,
            # A member is a domain of its own, with a record of its own.
            *_members(config))))))


def _leaving_open(evidence, settings) -> list[pathlib.Path]:
    """`settings` without a path that is, or lies around, a place evidence goes.

    One odd setting -- `view = ""`, `skills.dir = "INBOX"` or a link to the
    inbox, `members = ["*"]` -- would refuse every memo and artifact. Compared
    as an output is, so what would close the directory is what is dropped. Only
    settings are asked: the record's own directories, and what the evaluator
    and the holdout list, are owned wherever they lie."""
    open_ = [runs._spellings(path) for path in evidence]
    return [path for path in settings
            if not any(inner[:len(outer)] == outer
                       for place in open_
                       for inner, outer in zip(place, runs._spellings(path),
                                               strict=True))]


def _code(config) -> tuple[list[str], list[str]]:
    """What the evaluator and the holdout list, then the scripts of each
    command, target probe and brain and each plugin's module, all relative to
    the domain root."""
    root = config.paths.root
    commands = {name: command for name, command in config.commands.items()
                if isinstance(command, str)}
    argvs = [command.split() for command in commands.values()]
    if isinstance(config.goal.target.source, str):
        argvs.append(config.goal.target.source.split())
    argvs += [spec for spec in config.brain.values() if isinstance(spec, list)]
    modules = [name.split(".")[0] for name in config.plugins]
    return ([*_listed(evaluator.files, config, commands),
             *_listed(holdout.files, config, commands)],
            [*(token for argv in argvs for token in _scripts(root, argv)),
             # Both shapes a module may take, whichever exists: a package
             # planted beside `tools.py` would be imported in its place.
             *modules, *(f"{name}.py" for name in modules)])


def _listed(files, config, commands) -> list[str]:
    """What `files` names, or nothing when a token of a command cannot even be
    looked up; `_scripts` reads the same commands and skips such a token."""
    try:
        return files(dataclasses.replace(config, commands=commands))
    except (OSError, ValueError):
        return []


def _scripts(root, argv) -> list[str]:
    """The tokens of `argv` that name a file in `root`, there or not yet.

    `evaluator.script_token` stops at the first file, which is the interpreter
    in `.venv/bin/python bin/reply.py`, and never sees a script that is still
    missing, which is the one a worker's output could supply. Its answer is
    part of the evaluator's identity, so this is a reading of its own.

    A directory is never taken: `--out data/runs` would refuse the evidence. A
    missing name with no suffix may be either, so it is taken only where the
    script goes: before any script is found, and not as an option's value."""
    out, found, before = [], False, ""
    for token in argv:
        path, option, before = pathlib.Path(token), before.startswith("--"), token
        if path.is_absolute() or ".." in path.parts or not path.parts:
            continue
        try:
            mode = (root / path).stat().st_mode
        except (FileNotFoundError, NotADirectoryError):
            mode = None
        except (OSError, ValueError):       # too long, a NUL: names no file
            continue
        there = mode is not None
        if token.endswith("/") or there and stat.S_ISDIR(mode):
            continue
        if not there and not path.suffix and ("/" not in token or found or option):
            continue
        out.append(token)
        found = found or not _INTERPRETER.fullmatch(path.name)
    return out


def _holds(folder, paths) -> bool:
    return any(path.is_relative_to(folder) for path in paths)


def _code_dirs(code, root, evidence) -> list[pathlib.Path]:
    """The directory of each script that exists. Python looks beside a script
    for what it imports, so `bin/argparse.py` runs inside `bin/measure` in
    place of the standard module, and the evaluator's identity stays the same.

    Not a directory where evidence also goes: a generator kept in `data/` must
    not close `data/artifacts/`. Nor for a data file among the arguments."""
    out = []
    for path in code:
        folder = path.parent
        if folder == root or _holds(folder, evidence):
            continue
        try:
            with path.open("rb") as stream:
                if path.suffix == ".py" or stream.read(2) == b"#!":
                    out.append(folder)
        except (OSError, ValueError):
            continue
    return out


def _members(config) -> list[pathlib.Path]:
    """Each member's directory, found as `members` finds it but not loaded: a
    sibling's broken config is no reason to refuse this domain's evidence."""
    root, out = config.paths.root, []
    for pattern in config.members:
        try:
            out += members._expand(root, [pattern], strict=False).values()
        except OSError:
            # One it may not look inside: whatever the glob matches is kept.
            out += [p for p in root.glob(pattern) if p.is_dir() and p != root]
    return out
