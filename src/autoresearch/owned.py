"""What no worker output, evidence import or relocation may write.

The findings lane says where evidence may land, and a domain draws it as wide
as it likes: one real lane covers all of `state/`. These paths stay the
coordinator's whatever the lane says, because each one decides what runs, what
a row is worth, or who approved it.

The set was three hand-kept tuples -- the loop's, `ar external complete`'s and
the evidence import's -- and they drifted: one protected the attempts, none the
domain's own config or the releases a person signs with `ar promote`. It is
kept once, here, and every route that writes a file somebody else named asks
for it.
"""
from __future__ import annotations

import pathlib

from . import attempts, challenge, evaluator, holdout, runs, usage
from .config import CONFIG_NAME
from .entries import Store


def paths(config) -> tuple[pathlib.Path, ...]:
    """Every path `runs.validate_output_path` must keep an output off: the
    path itself, anything inside it, and any directory around it."""
    p, root = config.paths, config.paths.root
    store = Store(p.entries)
    # Once each: a kit, a command and the evaluator often name one script, and
    # every file of an import is compared with the whole set.
    return tuple(dict.fromkeys((
        # What the domain is: its config, its goal, the checkout holding both.
        # `.git` is a file in a worktree, and its hooks run on every commit.
        root / CONFIG_NAME, p.goal, root / ".git",
        # The record, and what is kept beside it. A promotion is a person's
        # release of a suspect row; attempts and usage are the spend meters.
        p.entries, *store.private, runs.promotions_dir(store), p.claims,
        p.runs, p.iterations, attempts.directory(config), usage.path(config),
        # The fetched record a target probe answers from.
        challenge.snapshot_path(root).parent,
        # Session records, the stored target and the last benchmark revision
        # are all in `.ar/`; these three may be configured to lie elsewhere.
        root / ".ar", p.workspaces, p.receipts, p.holdout,
        # What scores the next worker (#36), what no slot may hold (#38), and
        # the rest of the domain's code the core runs.
        *(root / name for name in (*evaluator.files(config),
                                   *holdout.files(config), *_code(config))))))


def _code(config) -> list[str]:
    """The domain's own code the core runs besides the evaluator: the script
    of each command, target probe and brain, and each plugin's module."""
    commands = [*config.commands.values(), config.goal.target.source or "",
                *(" ".join(spec) for spec in config.brain.values()
                  if isinstance(spec, list))]
    scripts = [evaluator.script_token(config.paths.root, command)
               for command in commands]
    modules = [name.split(".")[0] for name in config.plugins]
    # Both shapes a module may take, whichever exists: a package planted
    # beside `tools.py` would be imported in its place.
    return [*filter(None, scripts), *modules, *(f"{name}.py" for name in modules)]
