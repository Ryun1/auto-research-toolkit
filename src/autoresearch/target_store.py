"""The last probed target, kept on disk so `refresh_seconds` means what it says.

goal.yaml declares a moving target "probed at most every refresh_seconds", but
the value was held on the in-memory `Target` only, so every `ar board` and
`ar budget` paid for a probe -- often a network call -- of its own, and two
readers a second apart could compare against two different numbers.

The value lives in `.ar/target.json` beside the last benchmark revision, and
every reader that may use it goes through `Target.resolve`. The target decides
when a campaign stops, so this file is never trusted further than the
declaration allows: a reading counts only under the key it was taken with and
inside `refresh_seconds`, and anything unreadable is no cache, not an error. A
probe that fails still refuses; it never falls back to the value here.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import pathlib
import secrets
import tempfile

from .evaluator import script_token
from .goal import Reading


def _finite(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


class TargetStore:
    """`.ar/target.json` for one domain. `writable=False` is `ar ui`'s, which
    promises to write nothing: it reads what the CLI stored and keeps its own
    probes in memory."""

    def __init__(self, config, writable: bool = True):
        self.root = config.paths.root
        self.challenge = config.challenge
        self.path = self.root / ".ar" / "target.json"
        self.writable = writable

    def key(self, source: str) -> str:
        """What a reading depends on, as one digest: the command, the bytes of
        the script it names, the domain root (a copied domain brings its `.ar/`
        along, and its probe may read the copy's own files), and which
        [challenge] board is followed -- the documented probe is `exec ar
        challenge target`, so repointing that table changes the number while
        the command and the script stay the same."""
        script = script_token(self.root, source)
        digest = ""
        if script:
            try:
                digest = hashlib.sha256((self.root / script).read_bytes()).hexdigest()
            except OSError:
                # Content that cannot be compared matches nothing.
                digest = secrets.token_hex()
        c = self.challenge
        parts = [str(self.root.resolve()), source, script, digest,
                 c.source, c.url, c.benchmark]
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()

    def load(self) -> Reading | None:
        try:
            data = json.loads(self.path.read_text())
            key, value, at = data["key"], data["value"], data["at"]
            if isinstance(key, str) and _finite(value) and _finite(at):
                return Reading(key, float(value), float(at))
        except (OSError, ValueError, KeyError, TypeError, OverflowError,
                RecursionError):
            pass
        return None

    def save(self, reading: Reading) -> None:
        if not self.writable:
            return
        # Atomic replace: a board in another terminal must never read half a
        # number, which can still parse as one.
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=".target-", dir=self.path.parent)
            try:
                with os.fdopen(fd, "w") as stream:
                    json.dump({"key": reading.key, "value": reading.value,
                               "at": reading.at}, stream)
                    stream.write("\n")
                os.replace(temporary, self.path)
            finally:
                pathlib.Path(temporary).unlink(missing_ok=True)
        except OSError:
            pass                     # the next reader probes, as it would have
