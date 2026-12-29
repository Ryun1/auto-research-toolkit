"""Measuring a Cairo patch with Scarb and Starknet Foundry (snforge).

A kit is vendored, not imported: `ar kit sync` copies this file into the domain
as `bin/cairokit.py`, and `[evaluator] kits = ["cairo"]` makes core hash it
with the rest of the evaluator. So it runs under whatever `python3` runs
`bin/measure`, imports nothing outside the standard library, and is edited
here and synced -- never edited in a domain.

Three domains (falcon1024, mldsa87, SLH-DSA-128) measured the same upstream
with three copies of this logic, and each fix stayed in the domain that found
it. What is here, and the incident each piece exists for:

* `parse_snforge` -- refuses a log whose `[PASS]`/`[FAIL]` lines do not add up
  to snforge's own `Tests:` summary. A regex that stops matching after a format
  change returns fewer rows, not an error.
* `check_patch` -- the hosted submit rules as far as a diff shows them. A header
  it does not fully understand is a refusal: `git apply` may understand it.
* `apply_patch` -- `git apply` inside an enclosing repository resolves paths
  from that repository's root and silently skips every file (SLH-DSA-128 H3),
  so discovery is fenced off and the result is proven by a reverse check.
* `declare_sizes` / `over_caps` -- an account over Starknet's declare caps
  cannot be deployed, so its gas is not a result (mldsa87 H4). falcon1024
  recorded seven such rows as `ok`.
* `audited_libfuncs` -- the upstream builds the account with `experimental`
  libfuncs; the challenges declare it with `audited` ones, so a patch can pass
  locally and fail to declare.
* `Sandbox` -- other people's patches build and run only inside Docker, with no
  network.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import unicodedata
from dataclasses import dataclass
from pathlib import Path

KIT = "cairo"

#: Starknet's declare limits: Sierra class bytes and CASM bytecode felts.
MAX_CLASS_BYTES = 4_089_446
MAX_CASM_FELTS = 81_920

#: The hosted patch size limit the PQ verifier challenges share.
MAX_PATCH_BYTES = 256 * 1024


class KitError(Exception):
    """A measurement that cannot be trusted. Report it; never score it."""


# -- snforge output ---------------------------------------------------------

@dataclass
class TestResult:
    name: str                       # the test function, `bench_verify_x`
    path: str                       # the full path snforge printed
    passed: bool
    l2_gas: int | None = None       # from the `[PASS] ... (l2_gas: ~N)` header
    sierra_gas: int | None = None   # from `sierra gas: N` (--detailed-resources)
    failure: str = ""               # the text under a `[FAIL]` line


_HEADER = re.compile(r"^\[(PASS|FAIL)\] (\S+)(?: \((.*)\))?\s*$")
_L2 = re.compile(r"\bl2_gas: ~?(\d+)")
_SIERRA = re.compile(r"^\s+sierra gas: (\d+)\s*$")
_SUMMARY = re.compile(r"^Tests: (\d+) passed, (\d+) failed")
_BLOCK_END = re.compile(r"^(Running \d+ test|Tests: |Failures:|Collected \d+ test)")


def parse_snforge(log: str) -> dict[str, TestResult]:
    """Every test snforge reported, by function name.

    Raises KitError when the log has no `Tests:` summary (the build failed, or
    snforge never ran), when the parsed results do not add up to it, or when
    two tests share a function name, since callers look tests up by name."""
    tests: dict[str, TestResult] = {}
    passed = failed = 0
    summaries = 0
    current: TestResult | None = None
    for line in log.splitlines():
        header = _HEADER.match(line)
        if header:
            verdict, path, resources = header.groups()
            name = path.rsplit("::", 1)[-1]
            if name in tests:
                raise KitError(f"two tests named {name!r} ({tests[name].path}, {path}); "
                               "look them up by path or rename one")
            l2 = _L2.search(resources or "")
            current = tests[name] = TestResult(
                name=name, path=path, passed=verdict == "PASS",
                l2_gas=int(l2.group(1)) if l2 else None)
            continue
        summary = _SUMMARY.match(line)
        if summary:
            summaries += 1
            passed += int(summary.group(1))
            failed += int(summary.group(2))
        if _BLOCK_END.match(line):
            current = None
            continue
        if current is None:
            continue
        sierra = _SIERRA.match(line)
        if sierra and current.passed:
            current.sierra_gas = int(sierra.group(1))
        elif not current.passed and line.strip():
            current.failure += line.strip() + "\n"
    if not summaries:
        raise KitError("no `Tests:` summary in the snforge output: the build failed "
                       "or snforge did not run\n" + log[-1500:])
    got_pass = sum(t.passed for t in tests.values())
    got_fail = len(tests) - got_pass
    if (got_pass, got_fail) != (passed, failed):
        raise KitError(f"snforge reported {passed} passed / {failed} failed but "
                       f"{got_pass} / {got_fail} were parsed: its output format "
                       "has changed, and a partial parse is not a measurement")
    return tests


def gas(tests: dict[str, TestResult], name: str, kind: str = "l2") -> int:
    """One passing test's gas. `kind` is "l2" or "sierra"; the challenges
    differ, so the caller says which one it is scored in."""
    if kind not in ("l2", "sierra"):
        raise ValueError(f"gas kind must be 'l2' or 'sierra', not {kind!r}")
    test = tests.get(name)
    if test is None:
        raise KitError(f"{name} did not run")
    if not test.passed:
        raise KitError(f"{name} failed:\n{test.failure}")
    value = test.l2_gas if kind == "l2" else test.sierra_gas
    if value is None:
        raise KitError(f"{name} reported no {kind} gas"
                       + (" (run snforge with --detailed-resources)"
                          if kind == "sierra" else ""))
    return value


def failures(tests: dict[str, TestResult]) -> list[str]:
    return [name for name, test in tests.items() if not test.passed]


# -- the patch ---------------------------------------------------------------

def _matches(path: str, patterns) -> bool:
    return any(fnmatch.fnmatchcase(path, p) for p in patterns)


#: Characters HFS+ leaves out when it compares names.
_IGNORED_IN_NAMES = dict.fromkeys(
    [*range(0x200C, 0x2010), *range(0x202A, 0x202F), *range(0x206A, 0x2070), 0xFEFF])


def _spelling(path: str) -> str:
    """Equal for any two spellings of a path that a disk may open as one file:
    macOS disks ignore case and Unicode composition. Composed, so that a `?` in
    a glob still stands for one accented letter."""
    path = unicodedata.normalize("NFD", path.translate(_IGNORED_IN_NAMES))
    return unicodedata.normalize("NFC", path.casefold())


# The headers `git diff` writes for an added or edited text file, and those of a
# plain `diff -u` between a/ and b/. git quotes a name with a control character,
# a quote or a backslash, so an unquoted one has none of them.
_NAME = r'[^\x00-\x1f\x7f"\\]+'
_TIME = (r"(?:\t(?:[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?"
         r"(?: [+-][0-9]{4})?)?)?")
_GIT_HEADER = re.compile(rf"diff --git a/({_NAME}) b/\1")
_GIT_DETAIL = re.compile(r"(?:new file|old|new) mode 100(?:644|755)"
                         r"|index [0-9a-f]+\.\.[0-9a-f]+(?: 100(?:644|755))?")
_OLD_FILE = re.compile(rf"--- (?:a/({_NAME})|/dev/null){_TIME}")
_NEW_FILE = re.compile(rf"\+\+\+ b/({_NAME}){_TIME}")
_HUNK = re.compile(r"@@ -[0-9]+(?:,([0-9]{1,9}))? \+[0-9]+(?:,([0-9]{1,9}))? @@")
_REMOVAL = re.compile(r"deleted file mode |rename (?:from|to|old|new) |\+\+\+ /dev/null")
# git reads a file dated to the epoch as one that does not exist.
_EPOCH = re.compile(r"\t(?:1969-12-31|1970-01-01) ")
# What may not stand where only prose may: git skips a commit message or a mail
# signature there, and so does the kit.
_STRAY = re.compile(r"diff --|--- |\+\+\+ |@@|GIT binary patch|Binary files |Files .* differ$"
                    r"|(?:old|new|new file) mode |copy (?:from|to) "
                    r"|(?:dis)?similarity index |index [0-9a-f]+[.,]")


def _parse(patch: str) -> tuple[list[str], list[list[tuple[str, str]]]]:
    """The path each file section names, and each hunk's new text as (mark, line)
    pairs: `+` a line it adds, ` ` one it keeps, `-` and no text one it removes.
    Read as `git apply` reads them: by line feeds only, and by each hunk's own
    line counts, so a removed `-- x` is not a header. Raises KitError on any
    header that is not an addition or an edit of one text file under one name."""
    lines = patch.split("\n")
    if not lines[-1]:
        lines.pop()
    paths: list[str] = []
    hunks: list[list[tuple[str, str]]] = []
    at = 0

    def line() -> str:
        return lines[at] if at < len(lines) else ""

    def refuse(why: str):
        if _REMOVAL.match(line()):
            why = "patch deletes or renames a file"
        raise KitError(f"{why} (patch line {at + 1}: {line()[:200]!r})")

    while at < len(lines):
        names = set()
        in_git = line().startswith("diff --git ")
        if in_git:
            header = _GIT_HEADER.fullmatch(line())
            if not header:
                if any(_REMOVAL.match(later) for later in lines[at + 1:at + 5]):
                    refuse("patch deletes or renames a file")
                refuse("not a header for one plainly named file")
            names.add(header.group(1))
            at += 1
            while _GIT_DETAIL.fullmatch(line()):
                at += 1
        elif not line().startswith("--- "):
            if _STRAY.match(line()) or _REMOVAL.match(line()):
                refuse("not a file header this check understands")
            at += 1
            continue
        if line().startswith("--- "):
            old = _OLD_FILE.fullmatch(line())
            if not old:
                refuse("not a file header this check understands")
            at += 1
            new = _NEW_FILE.fullmatch(line())
            if not new:
                refuse("not a file header this check understands")
            if _EPOCH.search(line()):
                refuse("patch deletes or renames a file")
            names |= {name for name in (old.group(1), new.group(1)) if name}
            if len(names) > 1:
                refuse(f"one file header names {sorted(names)}")
            # Without a `diff --git` line git takes a date after a space, too,
            # as no part of the name.
            if not in_git and " " in new.group(1):
                refuse("a name with a space needs a `diff --git` header")
            at += 1
            if not _HUNK.match(line()):
                refuse("a file header with no hunk")
        paths += names
        # The marks that may not follow in this section: git joins what comes after
        # a `\ No newline` marker to the line before it, in the next hunk too.
        ended = last = ""
        while _HUNK.match(line()):
            left = [int(count or 1) for count in _HUNK.match(line()).groups()]
            hunks.append([])
            at += 1
            while any(left):
                mark = line()[:1] or " "
                if at == len(lines) or mark not in " -+\\":
                    refuse("a hunk that ends before its line counts")
                left[0] -= mark in " -"
                left[1] -= mark in " +"
                if min(left) < 0:
                    refuse("a hunk that does not match its line counts")
                if mark in ended:
                    refuse("a line after the end of the file")
                if mark == "\\":
                    ended += " " if last == "-" else " +"
                else:
                    hunks[-1].append((mark, "" if mark == "-" else line()[1:]))
                    last = mark
                at += 1
            if line().startswith("\\ "):
                ended += " " if last == "-" else " +"
                at += 1
    return paths, hunks


def touched(patch: str) -> list[str]:
    """Every path the patch names, once, so every path it changes. Raises KitError
    where that cannot be said: a caller never compares a list missing one."""
    return list(dict.fromkeys(_parse(patch)[0]))


# Cairo's tokens as far as finding an attribute needs them. A comment runs to the
# line feed; a string of either quote may span lines.
_TOKEN = re.compile(r"""//[^\n]*|"(?:\\.|[^"\\])*"?|'(?:\\.|[^'\\])*'?|\w+|\S""", re.S)
_CFG_TEST = ["#", "[", "cfg", "(", "test", ")", "]"]
# An attribute that needs no reading on: any other name, or `cfg(test)`, in one piece.
_PLAIN = re.compile(r"#\[(?:(?!cfg\b)\w|cfg\(test\)\])")
# What only a cfg says, of the words that can stand inside one.
_IN_CFG = re.compile(r"\bcfg(?: \(|$)|\b(?:not|and|or) \(|\b(?:feature|target|gas) : ['\"]")


def _ahead(text: str, marks: str) -> tuple[list[int], list[int], list[int]]:
    """For each place in a hunk's new text, read as code from there on: where the
    next token starts, where the next `#` or `]` is, and where the next line the
    patch changed is; len(text) for none. Found once for all places, from the end:
    a scan from each `#` reads what follows many of them once for each."""
    none = line = len(text)
    token, close, change = ([none] * (none + 1) for _ in range(3))
    # Where a string open at the next place ends, and one open at the place after it.
    single = single1 = double = double1 = none
    for at in range(none - 1, -1, -1):
        char = text[at]
        change[at] = change[at + 1] if marks[at] == " " else at
        if char == "\n":
            line = at
        if text.startswith("//", at):
            token[at], close[at] = token[line], close[line]
        else:
            token[at] = token[at + 1] if char.isspace() else at
            close[at] = (at if char in "#]" else close[single] if char == "'"
                         else close[double] if char == '"' else close[at + 1])
        single, single1 = (at + 1 if char == "'" else single1 if char == "\\" else single), single
        double, double1 = (at + 1 if char == '"' else double1 if char == "\\" else double), double
    return token, close, change


def _other_cfg(hunk: list[tuple[str, str]]) -> str | None:
    """Why a hunk makes or changes a cfg that is not `cfg(test)`, or None.

    Cairo 2.18 has one such form, `#[cfg(...)]` with any whitespace and comments
    between its tokens; `cfg_attr`, `cfg!` and a second attribute in the same
    brackets do not compile."""
    # The hosted check is not visible and may match raw lines, so the literal form
    # is refused wherever a line adds it: in a comment, and as `#[cfg( test )]`.
    for mark, line in hunk:
        if mark == "+" and re.search(r"#\[cfg\((?!test\))", line):
            return f"cfg other than cfg(test): {line.strip()}"

    text = "".join(line + "\n" for _, line in hunk)
    marks = "".join(mark * (len(line) + 1) for mark, line in hunk)

    def shown(at: int, end: int) -> str:
        return " ".join(text[at:end].split())[:200]

    def cfg(at: int) -> tuple[int, str]:
        """Where the attribute at this `#` ends, and why it is refused if the patch
        changed any of it: "" for `cfg(test)` or no cfg."""
        end = at
        for i, word in enumerate(_CFG_TEST):
            start = token[end]
            after = start + len(word)
            if start == len(text) and i < 3:
                return start, "an attribute the hunk cuts off may be a cfg"
            if not text.startswith(word, start) or (
                    word.isalpha() and re.match(r"\w", text[after:after + 1])):
                if i < 3:
                    return start, ""
                return min(close[end] + 1, len(text)), "cfg other than cfg(test)"
            end = after
        return end, ""

    signs: list[int] = []
    begin = 0
    for _, line in hunk:
        # A hunk does not show whether it starts inside a string, so only a `//`
        # with no quote before the `#` is sure to be a comment.
        comment = re.match("[^'\"]*?(//[^'\"]*)", line)
        for sign in re.finditer("#", line):
            hidden = comment and comment.start(1) < sign.start() < comment.end()
            if not hidden and not _PLAIN.match(line, sign.start()):
                signs.append(begin + sign.start())
        begin += len(line) + 1
    if signs:
        token, close, change = _ahead(text, marks)
    for at in signs:
        end, why = cfg(at)
        if why and change[at] < end:
            return f"{why}: {shown(at, end)}"

    # The hunk may start inside an attribute. Then its first tokens are all ones a
    # cfg can hold, up to a `]` that an item follows or to the end of the hunk.
    words = []
    end = len(text)
    rest = (m for m in _TOKEN.finditer(text) if not m.group().startswith("//"))
    for part in rest:
        word = part.group()
        if not re.match(r"""[\w'":,()]""", word):
            item = next(rest, None)
            if word != "]" or item and not re.match(r"[^\W\d]|#", item.group()):
                return None
            end = part.end()
            break
        words.append(word[0] if word[0] in "'\"" else word)
    if _IN_CFG.search(" ".join(words)) and marks[:end].strip(" "):
        return f"an attribute that opens before the hunk may be a cfg: {shown(0, end)}"
    return None


def check_patch(patch: str, surface, forbidden=(),
                max_bytes: int = MAX_PATCH_BYTES) -> str | None:
    """The submit rules a diff can show. Returns the first violation, or None.

    `surface` and `forbidden` are fnmatch globs over repository paths, where
    `*` also crosses `/`: `crates/x/src/*.cairo` is every Cairo file under it.
    Files may be added and edited, each in one section of the patch, never
    deleted or renamed, and no `cfg` attribute other than `cfg(test)` may be
    added or edited, however it is laid out: the test runner would compile other
    code than the account.

    None means `apply_patch` changes only files on the surface, none of them
    forbidden, on any disk. So `forbidden` also covers the spellings macOS opens
    as the same file, and is not asked of the disk: a patch gets one answer on
    Linux and macOS. The surface matches as written."""
    size = len(patch.encode())
    if size > max_bytes:
        return f"patch is {size} bytes > {max_bytes}"
    try:
        paths, hunks = _parse(patch)
    except KitError as exc:
        return str(exc)
    spelled: dict[str, str] = {}
    for path in paths:
        parts = path.split("/")
        if path.startswith("/") or ".." in parts:
            return f"{path} escapes the repository"
        # macOS opens `x/..namedfork/rsrc` as a second stream of the file x.
        if "" in parts or "." in parts or "..namedfork" in _spelling(path).split("/"):
            return f"{path} is not a plain repository path"
        if (_matches(path, forbidden) or not _matches(path, surface)
                or _matches(_spelling(path), [_spelling(p) for p in forbidden])):
            return f"{path} is outside the edit surface {list(surface)}"
        other = spelled.get(_spelling(path))
        # git applies a second section to what the first one left, so neither shows
        # the file as it ends: the second can delete what kept a cfg apart.
        if other == path:
            return f"{path} is named by two file sections"
        if other:
            return f"{other} and {path} are one file on macOS and two on Linux"
        spelled[_spelling(path)] = path
    return next(filter(None, map(_other_cfg, hunks)), None)


def export(repo, commit: str, dest) -> Path:
    """A clean tree of `commit` from `repo` (git archive: local edits and
    untracked files never leak in)."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    archive = subprocess.run(["git", "-C", str(repo), "archive", commit],
                             check=True, capture_output=True)
    subprocess.run(["tar", "-x", "-C", str(dest)], input=archive.stdout, check=True)
    return dest


def _respelled(tree: Path, path: str) -> bool:
    """Whether this disk opens `path` under a name spelled another way."""
    for part in path.split("/"):
        if not os.path.lexists(tree / part):
            return False
        if part not in os.listdir(tree):
            return True
        tree = tree / part
    return False


def apply_patch(tree, patch: str) -> str | None:
    """Apply `patch` in `tree`. Returns an error, or None once the patch is
    proven applied. An empty patch is the unchanged baseline."""
    if not patch.strip():
        return None
    tree = Path(tree)
    # A tree inside another repository: git apply resolves the patch from
    # that repository's root and skips every file without an error (H3).
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(tree.resolve().parent)}
    # Without a `new file mode` line git reads `--- /dev/null` as the tree's own
    # dev/null, and moves that file to the new name.
    if (tree / "dev" / "null").exists() and re.search(r"^--- /dev/null", patch, re.M):
        return "the tree has a file dev/null, which git takes `--- /dev/null` to mean"
    # On macOS an edit of src/A.cairo lands in src/a.cairo and renames it; on
    # Linux it fails. The paths are git's own reading; a patch it cannot read
    # lists none and fails below.
    listed = subprocess.run(["git", "apply", "--numstat", "-z", "-"], cwd=tree,
                            input=patch.encode(), capture_output=True, env=env)
    for row in listed.stdout.split(b"\0")[:-1]:
        path = os.fsdecode(row.split(b"\t", 2)[2])
        if _respelled(tree, path):
            return f"{path} is another spelling of a path that is in the tree"
    done = subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], cwd=tree,
                          input=patch, text=True, capture_output=True, env=env)
    if done.returncode:
        return "git apply: " + done.stderr[-500:]
    check = subprocess.run(["git", "apply", "--reverse", "--check", "-"], cwd=tree,
                           input=patch, text=True, capture_output=True, env=env)
    if check.returncode:
        return "the patch did not land: git apply reported success but it does not reverse"
    return None


# -- the declared account ----------------------------------------------------

ACCOUNTS_TOML = "pq-accounts/contracts/Scarb.toml"
_LIBFUNCS = re.compile(r'^(allowed-libfuncs-list\.name\s*=\s*)"(\w+)"', re.M)


def audited_libfuncs(tree, toml: str = ACCOUNTS_TOML) -> None:
    """Build the account the way the challenges declare it: audited libfuncs.

    The upstream ships `experimental`, so a local build accepts a libfunc the
    hosted build refuses. falcon1024 and mldsa87 built that way; SLH-DSA-128's
    preflight switched it. Raises if the setting is not there, since a
    replacement that matches nothing is a switch that silently never happens."""
    path = Path(tree) / toml
    text = path.read_text() if path.is_file() else ""
    if not _LIBFUNCS.search(text):
        raise KitError(f"no allowed-libfuncs-list.name in {toml}; cannot "
                       "require audited libfuncs")
    path.write_text(_LIBFUNCS.sub(r'\1"audited"', text))


def declare_sizes(tree, package: str, contract: str,
                  target: str = "target/dev") -> dict[str, int]:
    """`class_bytes` and `casm_felts` of `scarb build`'s output for one contract."""
    base = Path(tree) / target
    sierra = base / f"{package}_{contract}.contract_class.json"
    casm = base / f"{package}_{contract}.compiled_contract_class.json"
    if not sierra.is_file() or not casm.is_file():
        raise KitError(f"scarb build produced no {package}_{contract} class "
                       f"in {target}; is casm = true set for the contract target?")
    return {"class_bytes": sierra.stat().st_size,
            "casm_felts": len(json.loads(casm.read_text())["bytecode"])}


def over_caps(sizes: dict[str, int]) -> str | None:
    """Why an account cannot be declared, or None."""
    over = [f"{key} {sizes[key]:,} > {cap:,}"
            for key, cap in (("class_bytes", MAX_CLASS_BYTES),
                             ("casm_felts", MAX_CASM_FELTS))
            if sizes[key] > cap]
    return ("over the declare caps: " + ", ".join(over)) if over else None


# -- running the toolchain ---------------------------------------------------

@dataclass
class Sandbox:
    """Docker for code we did not write. No network unless asked for, and the
    tree mounted at /work."""
    image: str
    cache_volume: str = ""
    cache_path: str = "/opt/falcon/scarb-cache"
    memory: str = "6g"
    cpus: str = "4"
    platform: str = "linux/amd64"

    def argv(self, tree, cmd, network: bool = False) -> list[str]:
        args = ["docker", "run", "--rm", "--platform", self.platform,
                "-v", f"{Path(tree).resolve()}:/work", "-w", "/work",
                "--memory", self.memory, "--cpus", self.cpus]
        if self.cache_volume:
            args += ["-v", f"{self.cache_volume}:{self.cache_path}"]
        args += (["-e", "SCARB_OFFLINE=false"] if network
                 else ["--network", "none", "-e", "SCARB_OFFLINE=true"])
        return [*args, self.image, *cmd]


def run(tree, cmd, sandbox: Sandbox | None = None, network: bool = False,
        timeout: int | None = None) -> subprocess.CompletedProcess:
    """`cmd` in `tree`: on the host, or inside `sandbox` when one is given."""
    argv = sandbox.argv(tree, cmd, network) if sandbox else list(cmd)
    return subprocess.run(argv, cwd=None if sandbox else tree, text=True,
                          capture_output=True, timeout=timeout)


def snforge(tree, args, sandbox: Sandbox | None = None,
            timeout: int | None = None) -> tuple[dict[str, TestResult], str]:
    """Run `snforge test <args>` and parse it. Returns (tests, log).

    A failing test is a result the caller reads from `failures`; snforge
    exiting non-zero with every test passing is not, and raises."""
    done = run(tree, ["snforge", "test", *args], sandbox, timeout=timeout)
    log = done.stdout + done.stderr
    tests = parse_snforge(log)
    if done.returncode and not failures(tests):
        raise KitError(f"snforge exited {done.returncode} with no failing test\n"
                       + log[-1500:])
    return tests, log


def versions(cwd, sandbox: Sandbox | None = None) -> dict[str, str]:
    """The toolchain a row was measured with, for its provenance."""
    out = {}
    for tool in ("snforge", "scarb"):
        try:
            done = run(cwd, [tool, "--version"], sandbox, timeout=120)
            out[tool] = (done.stdout.strip().splitlines() or [""])[0]
        except (OSError, subprocess.TimeoutExpired):
            out[tool] = "unavailable"
    return out
