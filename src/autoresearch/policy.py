"""Never-rules as data, enforced generically.

In the harness this core is derived from, the two rules that protect what leaves
the machine -- never `git add -A` in the public clone, and never run the
submission command -- were prose in an agent brief plus bespoke hook code plus a
deny list in a harness-specific settings file. Three encodings of one rule.

Two entries say what that costs. **H89: nothing asserted either pre-commit hook
refuses anything, so deleting rule 1's enforcement left the whole gate green.**
And H31: nothing asserted the public clone's hook was even installed. A rule
whose enforcement can be deleted without a test failing is a comment.

So policy here is declarative, lives in `domain.toml`, is enforced by one engine,
and every rule ships with a negative test proving it refuses something. The
policy carries its own `selftest()` for exactly that reason: `ar validate` runs
it, and a policy that refuses nothing is itself a failure.

Rule kinds:

* `forbidden_paths`   -- globs that may never be staged or committed here
* `never_push_remotes`-- remotes that must never be pushed to, at all
* `human_only`        -- commands only a person may run; agents are refused
* `spend_ceiling`     -- money above this needs a person, per the human gates
"""
from __future__ import annotations

import copy
import fnmatch
import posixpath
import re
import shlex
from dataclasses import dataclass, field

from .errors import ConfigError, PolicyError

#: A URL inside a token. Its `//` and `..` belong to a server, not to a disk;
#: `bin/x://y` is a path, so a scheme does not start after a slash.
_URL = re.compile(r"(?<![\w/+.-])[A-Za-z][A-Za-z0-9+.-]*://")
#: What precedes the path in `--out=a//b` and `OUT=a//b`.
_ASSIGNED = re.compile(r"-[^/=]*=|[A-Za-z_]\w*=")


def _spellings(token: str) -> tuple[str, str, str]:
    """`token` with its path written the short way, so that `bin//submit`,
    `bin/./submit` and `bin/x/../submit` are one: bare (`bin/submit`), with a
    leading `./` where the token has one, and with a `./` on any relative
    path. A regex may be anchored on the `./` that was typed; a literal
    `./bin/submit` also means `bin/submit`, but `./b*` does not mean `bash`.
    By name only: nothing is resolved through a symlink."""
    if "/" not in token or _URL.search(token):
        return token, token, token
    assigned = _ASSIGNED.match(token)
    head = assigned.group() if assigned else ""
    path = re.sub("/+", "/", token[len(head):])
    bare = posixpath.normpath(path) if path else ""
    dotted = bare if path.startswith("/") else f"./{bare}"
    return (head + bare, head + (dotted if path.startswith("./") else bare),
            head + dotted)


def _respell(tokens) -> list[str]:
    """The three `_spellings` of a whole command."""
    each = [_spellings(token) for token in tokens]
    return [" ".join(spelling[i] for spelling in each) for i in range(3)]


def _reads(command: str, pattern: str) -> bool:
    """Whether `command` is `pattern`, starts with it or matches it as a glob,
    ignoring case."""
    command, pattern = command.casefold(), pattern.casefold()
    return (fnmatch.fnmatchcase(command, pattern)
            or f"{command} ".startswith(f"{pattern} "))


def _regex_error(pattern: str) -> str | None:
    """Why `pattern` is not a regex, or None when it is one."""
    try:
        re.compile(pattern)
    except (re.error, OverflowError) as exc:    # `a{99999999999}` overflows
        return str(exc)
    return None


def _regex_hits(pattern: str, forms, flags: int = 0) -> bool:
    """Whether the regex reading of `pattern` matches any of `forms`. A glob
    such as `*/deploy` is not a regex and has no such reading: raising here
    crashed every command the rule does not match."""
    return (_regex_error(pattern) is None
            and any(re.search(pattern, form, flags) for form in forms))


#: Where a name in a command may start and end. `*/deploy` names `bin/deploy;ls`
#: and `bin/deploy>log`, not `bin/deployer`, `bin/deploy-all` or
#: `bin/deploy.md`; a glob ending in `/`, a space or `)` has nothing to end.
_NAME_STARTS = r"(?<![\w.+-])"
_NAME_ENDS = r"(?:(?<![\w.+-])|(?![\w.+/-]))"
#: What a glob is made of: a `**/` that is a whole path component, stars, a
#: `[set]`, and text. An unclosed `[` is text, as `fnmatch` has it.
_GLOB = re.compile(r"(?<![^/\s])\*\*/|\*+|\[!?\]?[^\]]*\]|[^*\[]+|\[")


def _glob_regex(pattern: str, starts: str, ends: str, anywhere: bool) -> str:
    """The glob `pattern` as a regex for `re.match`, for a name that `starts`
    and `ends` there. `*` crosses a `/`, as in `fnmatch`, and `**/` may also
    stand for no directory: `bin/**/deploy` names `bin/deploy`.

    What stands between two stars is taken where it first occurs, once
    (`(?>`), as `fnmatch.translate` does: a long command costs no backtracking."""
    chunks = [""]
    for token in _GLOB.findall(pattern):
        if token.startswith("*"):
            chunks.append(starts if token.endswith("/") else "")
        else:                   # its end anchor is `\\Z`, or `\\z` from 3.14
            chunks[-1] += re.sub(r"\\[Zz]$", "", fnmatch.translate(token))
    first, rest = ("", chunks) if anywhere else (chunks[0], chunks[1:])
    if not rest:
        return f"(?s:{first}{ends})"
    *middle, last = rest
    return ("(?s:" + first + "".join(f"(?>.*?{chunk})" for chunk in middle)
            + f".*?{last}{ends})")


def _glob_in_command(pattern: str, forms) -> bool:
    """Whether a glob that is not a regex names something in a command, given
    in every spelling the other readings use, wherever it stands and whatever
    follows it. Case is counted and ignored in turn, as for a regex."""
    tokens = re.sub("['\"]", "", pattern).split()
    each = [_spellings(token) for token in tokens]
    patterns = {pattern, " ".join(tokens),
                # `./b**` must not become `b**`, which names `bash`.
                " ".join(bare if "/" in bare else typed for bare, typed, _ in each),
                " ".join(explicit for *_, explicit in each)}
    forms = {" ".join(form.split()) for form in forms}
    regexes = [_glob_regex(spelled, _NAME_STARTS, _NAME_ENDS, anywhere=True)
               for spelled in patterns]
    return any(re.match(regex, form, flags) for regex in regexes
               for form in forms for flags in (0, re.IGNORECASE))


def _glob_in_path(pattern: str, forms) -> bool:
    """Whether a glob that is not a regex names a path or a directory above
    it, from the repository's root."""
    pattern = re.sub("/+", "/", re.sub(r"^(?:\.?/+)+", "", pattern)).rstrip("/")
    regexes = [_glob_regex(spelled, "(?<![^/])", "(?:/|$)", anywhere=False)
               for spelled in {pattern, _spellings(pattern)[0]}]
    return any(re.match(regex, form, flags) for regex in regexes
               for form in {*forms, *(posixpath.normpath(f) for f in forms if f)}
               for flags in (0, re.IGNORECASE))


@dataclass(frozen=True)
class Rule:
    kind: str
    pattern: str
    reason: str
    #: an input this rule MUST refuse. Optional, but the honest way to make a
    #: rule testable: a synthesised probe cannot always be derived from a
    #: pattern that is a regex, a glob, or both at once.
    example: str = ""

    def probes(self) -> tuple:
        """Inputs the selftest tries. The first that is refused proves the rule
        does something; if none is, the rule refuses nothing and is reported.

        An earlier version synthesised exactly one probe by replacing `*` with
        `x`, which for a regex pattern like `ecdsafail\\s+submit` produced a
        probe the rule could not match -- and reported a WORKING rule as broken.
        That is the H138 shape in miniature: a false alarm trains the reader to
        skip the real ones. Declare `example` when in doubt.

        A pattern that is not a regex is no proof of itself: `bin/(submit|send`
        equals its own text and refuses nothing anyone types. It is tried only
        as the glob it is read as, with the wildcards filled in and without the
        punctuation that only means something to a regex."""
        if self.example:
            return (self.example,)
        pattern = self.pattern
        if self.regex_error():
            filled = re.sub(r"\[([^]])[^]]*\]", r"\1", pattern)
            probe = re.sub(r"[\\()|^$+{}[]", "", re.sub(r"[*?]", "x", filled))
            # Nobody types or stages `a/secrets/`, but what is in it.
            return (probe + "x" if probe.endswith("/") else probe,)
        return tuple(dict.fromkeys([
            pattern,
            pattern.replace("*", "x"),
            pattern.replace(r"\s+", " ").replace(r"\s*", "").replace("*", "x"),
            re.sub(r"\\[sdw][+*?]?", " ", pattern).replace("*", "x").strip(),
        ]))

    def regex_error(self) -> str | None:
        """Why the pattern has no regex reading, for a kind that has one."""
        if self.kind == "never_push_remotes":
            return None         # a glob only
        return _regex_error(self.pattern)

    def describe(self) -> str:
        return f"[{self.kind}] {self.pattern} -- {self.reason}"


@dataclass
class Policy:
    forbidden_paths: list[Rule] = field(default_factory=list)
    never_push_remotes: list[Rule] = field(default_factory=list)
    human_only: list[Rule] = field(default_factory=list)
    spend_ceiling: float | None = None
    currency: str = "USD"

    # -- checks ----------------------------------------------------------

    def check_paths(self, paths) -> None:
        """Refuse a staged/committed path set touching anything forbidden.

        Matched as a glob and, if that never hits, as a regex -- the same
        dual reading check_command gives human_only, so a rule written as a
        regex is enforced, not silently inert (H24). A glob that is not a
        regex (`*/secrets`) also refuses what lies inside what it names, as
        the regex `secrets` does.

        Only a leading `./` is dropped from a path, so that `.env` is refused
        as `.env`. The path without any leading dot or slash is tried as well:
        a `docs/x` rule has always refused `../docs/x`.
        """
        hits = []
        for path in paths:
            norm = re.sub(r"^(?:\./+)+", "", str(path))
            forms = tuple(dict.fromkeys([norm, str(path).lstrip("./")]))
            for rule in self.forbidden_paths:
                inside = rule.pattern.rstrip("*").rstrip("/") + "/"
                if (any(fnmatch.fnmatch(form, rule.pattern)
                        or form.startswith(inside) for form in forms)
                        or _regex_hits(rule.pattern, forms)
                        or (rule.regex_error() is not None
                            and _glob_in_path(rule.pattern, forms))):
                    hits.append((norm, rule))
        if hits:
            raise PolicyError(
                "refused by forbidden_paths:\n" + "\n".join(
                    f"  {p}\n      {r.describe()}" for p, r in hits))

    def check_push(self, remote: str, url: str = "") -> None:
        for rule in self.never_push_remotes:
            if fnmatch.fnmatch(remote, rule.pattern) or (
                    url and fnmatch.fnmatch(url, rule.pattern)):
                raise PolicyError(
                    f"refused: push to {remote!r}"
                    + (f" ({url})" if url else "") + f"\n  {rule.describe()}")

    def check_command(self, command) -> None:
        """Refuse a human-only command, including an attempt to route around it.

        Matching is on the normalised token stream, so `ecdsafail  submit` and
        `ecdsafail submit --yes` are both caught; and the raw string is checked
        too, so a rule written as a regex can catch an alias or a wrapper script.
        The brief this generalises spells the evasion out -- "no aliases, no
        scripts that call it" -- so the check must not be a bare equality test.
        A glob that is not a regex (`*/deploy`) is searched for in the command
        in its place (`_glob_in_command`): `bin/deploy --now` and `bin/deploy;ls`
        run what it names.

        A rule also holds for the other spellings of its command: with paths
        shortened (`_spellings`) and case ignored, since macOS runs `bin/SUBMIT`
        as `bin/submit`. Both are done on every platform, because a domain
        moves between them. The accepted cost is that Linux also refuses a
        command that differs from a human-only one only by case, and every
        platform one that differs only by the case of a flag (`-F`, `-f`).

        This closes routes around a rule; it is not a sandbox. What a command
        runs in its turn -- `sh -c`, a variable, a symlink, a wrapper script --
        is not looked into.
        """
        raw = command if isinstance(command, str) else " ".join(map(str, command))
        try:
            tokens = shlex.split(raw)
        except ValueError:
            tokens = raw.split()
        normalised = " ".join(tokens)
        bare, typed, explicit = _respell(tokens)
        for rule in self.human_only:
            if (fnmatch.fnmatch(normalised, rule.pattern)
                    or normalised.startswith(rule.pattern + " ")
                    or normalised == rule.pattern
                    or _reads(bare, rule.pattern)
                    or _reads(explicit, _respell(rule.pattern.split())[2])
                    # Not folded into the next line: a pattern such as `[^a]`
                    # matches less when case is ignored.
                    or _regex_hits(rule.pattern, [raw])
                    or _regex_hits(rule.pattern, [raw, bare, typed],
                                   re.IGNORECASE)
                    or (rule.regex_error() is not None
                        and _glob_in_command(rule.pattern, (
                            raw, normalised, bare, typed, explicit)))):
                raise PolicyError(
                    f"refused: {raw!r} is human-only.\n  {rule.describe()}\n"
                    "  An agent may prepare and recommend this action, never take it.")

    def check_spend(self, amount: float, note: str = "") -> None:
        if self.spend_ceiling is None:
            return
        if amount > self.spend_ceiling:
            raise PolicyError(
                f"refused: {amount:.2f} {self.currency} exceeds the "
                f"{self.spend_ceiling:.2f} {self.currency} ceiling a person must "
                f"approve{(' -- ' + note) if note else ''}")

    # -- proof that it refuses something (invariant 3) --------------------

    def selftest(self) -> list[str]:
        """Every declared rule must demonstrably refuse at least one input.

        This is the direct answer to H89. A rule that refuses nothing -- because
        its pattern is wrong, or because its enforcement was deleted -- reports
        here rather than passing quietly.
        """
        def report(kind, check, hint=""):
            for rule in getattr(self, kind):
                # The rule alone, or another one's refusal would pass for its.
                alone = copy.copy(self)
                setattr(alone, kind, [rule])
                for probe in filter(None, rule.probes()):
                    try:
                        check(alone, probe)
                    except PolicyError:
                        break
                else:
                    error = rule.regex_error()
                    failures.append(
                        f"{kind} rule refuses nothing: {rule.describe()}"
                        + (f"  (not a valid regex: {error}; read as a glob "
                           "only. Fix it, or declare `example`)"
                           if error else hint))

        failures: list[str] = []
        regex = "  (declare `example` if the pattern is a regex)"
        # A path is staged from the repository's root: `/docs` and `../docs`
        # would prove a rule by a path that never comes.
        report("forbidden_paths", lambda p, x: p.check_paths(
            [re.sub(r"^(?:\.{0,2}/+)+", "", x)]), regex)
        report("never_push_remotes", lambda p, x: p.check_push(x))
        report("human_only", lambda p, x: p.check_command(x), regex)
        if self.spend_ceiling is not None:
            try:
                self.check_spend(self.spend_ceiling + 0.01)
            except PolicyError:
                pass
            else:
                failures.append(
                    "spend_ceiling refuses nothing: the ceiling is declared "
                    "but enforcement deleted or never wired")
        return failures

    def describe(self) -> str:
        rules = (self.forbidden_paths + self.never_push_remotes + self.human_only)
        lines = [f"{len(rules)} rule(s) declared"]
        lines += [f"  {r.describe()}" for r in rules]
        if self.spend_ceiling is not None:
            lines.append(f"  [spend_ceiling] {self.spend_ceiling} {self.currency} "
                         "-- above this, a person approves")
        return "\n".join(lines)

    # -- construction ----------------------------------------------------

    @classmethod
    def from_dict(cls, data: dict) -> Policy:
        def rules(key):
            out = []
            for spec in data.get(key) or []:
                if isinstance(spec, str):
                    raise ConfigError(
                        f"policy.{key} entry {spec!r} has no reason. Every "
                        "never-rule states why, or the next agent deletes it.")
                try:
                    pattern, reason = spec["pattern"], spec["reason"]
                except KeyError as exc:
                    raise ConfigError(
                        f"policy.{key} entry is missing {exc}: {spec!r}") from exc
                # An empty pattern is not a disabled rule, it is a rule that
                # matches EVERYTHING -- `re.search("", x)` is always a hit. A
                # never-rule that refuses every command is as broken as one that
                # refuses none, and it fails in the direction nobody tests for.
                if not str(pattern).strip():
                    raise ConfigError(
                        f"policy.{key} entry has an empty pattern, which matches "
                        f"every input rather than none: {spec!r}")
                out.append(Rule(kind=key, pattern=pattern, reason=reason,
                                example=str(spec.get("example", ""))))
            return out

        ceiling = data.get("spend_ceiling")
        return cls(
            forbidden_paths=rules("forbidden_paths"),
            never_push_remotes=rules("never_push_remotes"),
            human_only=rules("human_only"),
            spend_ceiling=None if ceiling is None else float(ceiling),
            currency=data.get("currency", "USD"))
