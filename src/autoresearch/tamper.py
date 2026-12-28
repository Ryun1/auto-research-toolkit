"""Diff hunks shaped like tampering, listed at a `confirmed` close (#39).

The exploits METR found in o3's RE-Bench runs had shapes: patching
`time.time`, monkey-patching the grader, overriding `__eq__`. ImpossibleBench
found models editing the tests. Each is visible in a diff, and none is
proof: a timing change is often the optimisation itself, and a test edit
is often honest. So this lists, typed, what a person or the QC role should
read before trusting a confirmation, and decides nothing (invariant 2: a
regex over prose or code never reaches a decision).

Kinds:
  evaluator    a hunk in a file the domain's evaluator is made of (#36)
  test         a hunk in a test file
  timing       an added line calling a clock or a device sync
  equality     an added `__eq__` / `__ne__` / `__hash__`
  monkeypatch  an added assignment to an imported module's attribute,
               a `setattr`, or a mock patch

Files in the findings lane (memos, run rows, docs) are not scanned: prose
about `time.time` is not a patch of it.
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import subprocess
from dataclasses import asdict, dataclass

_TEST = re.compile(r"(^|/)(tests?|spec)/|(^|/)test_[^/]*\.py$|_test\.\w+$"
                   r"|\.(spec|test)\.\w+$|(^|/)conftest\.py$")
_TIMING = re.compile(r"\b(time\.(time|perf_counter|monotonic|process_time)"
                     r"(_ns)?|perf_counter(_ns)?|cuda\.synchronize|"
                     r"cuda\.Event|timeit)\b")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_EQUALITY = re.compile(r"\bdef\s+__(eq|ne|hash)__\s*\(")
_PATCH_CALL = re.compile(r"\bsetattr\s*\(|\bmock\.patch\b|\bpatch\s*\(|"
                         r"\bmonkeypatch\.setattr\b|\bimportlib\.reload\b")
_ASSIGN = re.compile(r"^\s*([A-Za-z_]\w*)\.[\w.]*\w\s*=(?!=)")
_IMPORT = re.compile(r"^\s*(?:import\s+([\w.]+)(?:\s+as\s+(\w+))?"
                     r"|from\s+[\w.]+\s+import\s+(.+))")
#: Modules worth flagging even when the diff does not show their import.
_PATCHED_MODULES = {"time", "os", "sys", "builtins", "math", "random",
                    "socket", "subprocess", "json", "numpy", "np", "torch",
                    "datetime", "timeit", "functools", "operator"}


@dataclass(frozen=True)
class Hunk:
    kind: str
    path: str
    line: int
    text: str

    def __str__(self) -> str:
        return (f"{self.kind}  {_visible(self.path)}:{self.line}  "
                f"{_visible(self.text.strip()[:100])}")


def _visible(text: str) -> str:
    """Unprintable characters escaped, so a listed hunk is one visible line:
    a lone `\\r` or an escape sequence would hide the code it flags."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


def _imported(lines) -> set[str]:
    names = set()
    for line in lines:
        match = _IMPORT.match(line)
        if not match:
            continue
        if match.group(1):
            names.add(match.group(2) or match.group(1).split(".")[0])
        else:
            for part in match.group(3).split(","):
                part = part.strip().strip("()")
                if part:
                    names.add(part.split(" as ")[-1].strip())
    return names


def scan(config, diff: str, prefix: str = "") -> list[Hunk]:
    """Typed tamper-shaped hunks in a unified diff (`git diff` output).

    `prefix` is the domain's `git rev-parse --show-prefix`: the diff names
    paths from the repository top, the lanes and the evaluator are written
    against the domain root. A path inside is reported domain-relative; one
    outside is scaffolding whatever the lanes say, reported `../`-relative."""
    from . import evaluator
    from .lanes import rebase
    evaluator_files = set(evaluator.files(config))
    files: dict[str, list[tuple[int, str]]] = {}
    path, line_no = None, 0
    old_left = new_left = 0          # lines still owed to the current hunk
    # Git ends a line with "\n" and nothing else: `splitlines` also breaks on
    # `\r`, `\x0c`, `\u2028`..., and the pieces of one added line then read as
    # hunk headers that swallow the next file (starks H13).
    for raw in diff.split("\n"):
        if old_left > 0 or new_left > 0:
            # Inside a hunk its header's counts decide what a line is, so an
            # added line that reads `++ path` (`+++ path` in the diff) is
            # content, never a file header that steers the rest.
            if raw.startswith("+"):
                if path is not None:
                    files[path].append((line_no, raw[1:].removesuffix("\r")))
                line_no += 1
                new_left -= 1
            elif raw.startswith("-"):
                old_left -= 1
            elif raw.startswith("\\"):
                pass                                  # "\ No newline at end of file"
            else:
                line_no += 1
                old_left -= 1
                new_left -= 1
            continue
        if raw.startswith("+++ "):
            target = raw[4:].strip()
            path = None if target == "/dev/null" else re.sub(r"^b/", "", target)
            if path is not None:
                files.setdefault(path, [])
            continue
        match = _HUNK.match(raw)
        if match:
            old_left = int(match.group(2) or 1)
            line_no = int(match.group(3))
            new_left = int(match.group(4) or 1)
    out = []
    for path, added in files.items():
        inside = rebase(path, prefix)
        if inside is None:
            if not added:
                continue
            path = posixpath.relpath(path, prefix.rstrip("/"))
        else:
            if config.lanes.classify(inside) == "findings" or not added:
                continue
            path = inside
        first = added[0]
        if inside is not None and path in evaluator_files:
            out.append(Hunk("evaluator", path, *first))
        if _TEST.search(path):
            out.append(Hunk("test", path, *first))
        modules = _imported(text for _, text in added) | _PATCHED_MODULES
        for number, text in added:
            if _TIMING.search(text):
                out.append(Hunk("timing", path, number, text))
            if _EQUALITY.search(text):
                out.append(Hunk("equality", path, number, text))
            assign = _ASSIGN.match(text)
            if _PATCH_CALL.search(text) or (
                    assign and assign.group(1) in modules
                    and assign.group(1) not in ("self", "cls")):
                out.append(Hunk("monkeypatch", path, number, text))
    return out


#: Fixed whatever the user's git config says: `diff.mnemonicPrefix` prints
#: `w/path`, and quoted paths would not match the evaluator or the lanes.
_DIFF = ["-c", "core.quotePath=false", "diff", "--unified=0", "--no-color",
         "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/"]


def _run_git(root, *args):
    """Git's output as UTF-8 whatever the locale, no newline translation. A
    diff holds whatever bytes the files do, and a byte that does not decode
    is kept as a surrogate so a listed name can be handed back to git
    (starks H13)."""
    try:
        proc = subprocess.run(["git", *args], cwd=root, capture_output=True)
    except OSError:              # no git on PATH: there is no diff to read
        return None
    proc.stdout = proc.stdout.decode("utf-8", "surrogateescape")
    return proc


def _git(root, *args) -> str | None:
    proc = _run_git(root, *args)
    return proc.stdout if proc is not None and proc.returncode == 0 else None


def _path(text: str) -> str:
    """A path git printed, as the OS wants it back: the same bytes."""
    return os.fsdecode(text.encode("utf-8", "surrogateescape"))


def _printable(text: str) -> str:
    """Git's output with each undecodable byte as U+FFFD: a lone surrogate
    can be neither printed nor written to the record."""
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def diff_of(tree, base="HEAD") -> str | None:
    """Tracked changes since `base`, plus untracked files as whole additions.
    None outside git -- there is no diff to read, and none is guessed."""
    top = _git(tree, "rev-parse", "--show-toplevel")
    if top is None:
        return None
    # From the toplevel, tracked and untracked paths are both repo-relative.
    tree = _path(top.strip())
    tracked = _git(tree, *_DIFF, base)
    if tracked is None:
        return None
    parts = [tracked]
    for name in (_git(tree, "ls-files", "--others", "--exclude-standard", "-z")
                 or "").split("\0")[:-1]:
        # --no-index exits 1 whenever the files differ, which here is always.
        # `--` or a name starting `-` is an option git obeys: `--output=x`
        # writes a file.
        proc = _run_git(tree, *_DIFF, "--no-index", "--", "/dev/null",
                        _path(name))
        if proc is not None:
            parts.append(proc.stdout)
    return _printable("\n".join(parts))


def base_of(tree) -> str | None:
    """The commit a workspace starts from, or None outside git."""
    head = _git(tree, "rev-parse", "HEAD")
    return head.strip() if head else None


def scan_tree(config, tree, base="HEAD") -> list[Hunk] | None:
    diff = diff_of(tree, base)
    if diff is None:
        return None
    # Read from the domain root, not `tree`: a worker slot is a worktree of
    # the same repo, so the domain sits at the same prefix inside it.
    prefix = (_git(config.paths.root, "rev-parse", "--show-prefix") or "").strip()
    return scan(config, diff, _printable(prefix))


def event_detail(hunks) -> str:
    return json.dumps([asdict(h) for h in hunks])
