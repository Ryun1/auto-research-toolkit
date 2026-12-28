"""The measurement display is part of the measurement contract (H2).

`cmd_measure` printed the objective with `,.0f`, so a sub-1 objective -- a
time in ms, a ratio -- rendered as `1`: a display 1000x off that masks
pass/fail against the target. The first real domain hit this on day one
(bench_ms 0.701 printed `objective=1`).
"""
import json

import pytest

from autoresearch import cli

MEASURE = """\
import json, os, sys, time
record = {
    "schema": "ar-run-1", "id": "fmt0701", "session": os.environ["AR_SESSION"],
    "status": "ok", "started": time.time(), "finished": time.time(),
    "metrics": {"ops": 1.0, "peak": 0.701},
    "config": {}, "provenance": {"source": "display test"},
    "outputs": [], "cost": {}, "notes": "",
}
json.dump(record, sys.stdout)
print()
"""


def test_measure_prints_a_sub1_objective_without_rounding_away(sandbox, capsys):
    """The toy objective is round(ops) * peak = 1 * 0.701 = 0.701; the old
    `,.0f` printed `objective=1`."""
    # cli.main reloads the domain from disk, so the command is overridden by
    # replacing the script, not by mutating the loaded config.
    measure = sandbox.paths.root / "bin" / "measure"
    measure.write_text("#!/usr/bin/env python3\n" + MEASURE)
    measure.chmod(0o755)
    assert cli.main(["--domain", str(sandbox.paths.root), "measure"]) == 0
    out = capsys.readouterr().out
    assert "objective=0.701" in out, out
    assert "objective=1" not in out


def test_a_target_of_millions_is_not_scientific_notation(sandbox, capsys):
    """The same lesson cuts the other way: the naive sub-1 fix (`,.4g`
    everywhere) rendered a 6,000,000 target as `6e+06`."""
    (sandbox.paths.runs / "seed.jsonl").write_text(json.dumps({
        "schema": "ar-run-1", "id": "seed", "session": "seed", "entry": "Q1",
        "status": "ok", "started": 0.0, "finished": 0.0,
        "metrics": {"ops": 1.0, "peak": 0.701},
        "config": {}, "provenance": {"source": "display test"},
        "outputs": [], "cost": {}, "notes": ""}))
    assert cli.main(["--domain", str(sandbox.paths.root), "budget"]) == 0
    out = capsys.readouterr().out
    assert "best objective 0.701 vs target 6,000,000" in out, out


def test_measure_passes_domain_flags_through_without_a_separator():
    """falcon H1: `ar measure --entry Q55 --patch X` refused `--patch` as an
    unknown argument; only `-- --patch X` reached the domain command."""
    for argv in (["measure", "--entry", "Q55", "--patch", "p"],
                 ["--domain", "d", "measure", "--entry=Q55", "--patch", "p"],
                 # the claim token is a valued global flag too, and the form
                 # AGENTS.md teaches: it must not hide the verb
                 ["--claim-token", "t", "measure", "--entry", "Q55", "--patch", "p"],
                 ["measure", "--entry", "Q55", "--", "--patch", "p"]):
        args = cli.build_parser().parse_args(cli._measure_passthrough(argv))
        assert args.entry == "Q55" and args.rest == ["--patch", "p"], argv
    # measure's own help is still measure's, and other verbs are untouched
    assert cli._measure_passthrough(["measure", "--help"]) == ["measure", "--help"]
    assert cli._measure_passthrough(["board"]) == ["board"]
    # "measure" as another verb's argument is not the measure verb
    for argv in (["entry", "new", "measure", "--parent", "Q1"],
                 ["--session", "s", "close", "Q1", "refuted", "--summary",
                  "measure", "--memo", "m"]):
        assert cli._measure_passthrough(argv) == argv


def test_measure_keeps_a_claim_token_placed_after_domain_flags():
    """starks H10 (#61): `measure --entry C9 --k 3 --claim-token T` sent the
    token past the supplied `--`, and the domain's measure refused it. The
    unclaimed-row warning teaches appending it, so it must land wherever it
    sits in the domain's tail."""
    for tail in (["--claim-token", "T"], ["--claim-token=T"]):
        for argv in (["measure", "--entry", "C9", "--k", "3", *tail],
                     ["measure", "--entry", "C9", "--k", "3", *tail, "--j", "1"],
                     ["--domain", "d", "measure", "--entry", "C9", "--k", "3", *tail]):
            args = cli.build_parser().parse_args(cli._measure_passthrough(argv))
            assert args.claim_token == "T", argv
            assert args.entry == "C9", argv
            assert args.rest == ["--k", "3", *(["--j", "1"] if "--j" in argv else [])], argv
    # a `--` the user typed means "the rest is the domain's": a domain that
    # wants a literal --claim-token still gets one
    for argv in (["measure", "--entry", "C9", "--", "--claim-token", "T"],
                 ["measure", "--entry", "C9", "--k", "3", "--", "--claim-token", "T"]):
        args = cli.build_parser().parse_args(cli._measure_passthrough(argv))
        assert args.rest[-2:] == ["--claim-token", "T"], argv
        assert args.claim_token != "T", argv


def _failing_measure(sandbox, capsys, body, *flags):
    """Run `ar measure` on a script that ends in exit 1; return what it said,
    having checked that it recorded nothing."""
    measure = sandbox.paths.root / "bin" / "measure"
    measure.write_text("#!/usr/bin/env python3\nimport json, sys\n"
                       + body + "\nsys.exit(1)\n")
    measure.chmod(0o755)
    before = {p: p.read_text() for p in sandbox.paths.runs.glob("*.jsonl")}
    assert cli.main(["--domain", str(sandbox.paths.root), "measure", *flags]) != 0
    assert {p: p.read_text() for p in sandbox.paths.runs.glob("*.jsonl")} == before
    return capsys.readouterr().err


def test_a_failed_measure_shows_the_row_it_printed(sandbox, capsys):
    """starks H14: an `invalid` row on stdout with exit 1 printed
    `measure failed (1) entry=C103 : ` and nothing else."""
    err = _failing_measure(
        sandbox, capsys,
        "print('building')\n"
        "print(json.dumps({'status': 'invalid', 'notes': 'no theorem Bound.main'}))",
        "--entry", "C103")
    assert ("measure failed (1) entry=C103: "
            "status invalid: no theorem Bound.main\n") in err, err


def test_a_failed_measure_shows_plain_stdout_from_its_end(sandbox, capsys):
    err = _failing_measure(
        sandbox, capsys, "print('early ' + 'x' * 600 + ' lake: build failed')")
    assert "measure failed (1): x" in err, err
    assert "lake: build failed" in err
    assert "early" not in err


def test_a_failed_measure_with_only_stderr_reads_as_before(sandbox, capsys):
    err = _failing_measure(sandbox, capsys, "sys.stderr.write('boom\\n')")
    assert "measure failed (1): boom\n" in err, err


def test_a_failed_measure_shows_stdout_then_stderr(sandbox, capsys):
    err = _failing_measure(
        sandbox, capsys,
        "print(json.dumps({'status': 'invalid', 'notes': ['a', 'b']}))\n"
        "sys.stderr.write('Traceback: boom\\n')")
    assert ("measure failed (1): status invalid: ['a', 'b']\n"
            "Traceback: boom\n") in err, err


def test_a_silent_measure_failure_says_so(sandbox, capsys):
    err = _failing_measure(sandbox, capsys, "pass")
    assert "measure failed (1): no output on stdout or stderr\n" in err, err


@pytest.mark.parametrize("line", ["[1, 2]", "42", '{"ops": 1}'])
def test_a_last_line_that_is_not_a_row_is_shown_as_text(sandbox, capsys, line):
    err = _failing_measure(sandbox, capsys, f"print({line!r})")
    assert f"measure failed (1): {line}\n" in err, err


def test_a_long_note_is_cut(sandbox, capsys):
    err = _failing_measure(
        sandbox, capsys,
        "print(json.dumps({'status': 'invalid', 'notes': 'n' * 600}))")
    assert "status invalid: " + "n" * 500 + "\n" in err, err


def test_a_failed_measure_shows_stdout_that_is_not_utf8(sandbox, capsys):
    """A build log with a stray byte raised UnicodeDecodeError here, losing
    the reason along with it."""
    err = _failing_measure(
        sandbox, capsys, r"sys.stdout.buffer.write(b'bad \xca\xfe bytes\n')")
    assert "measure failed (1): bad \ufffd\ufffd bytes\n" in err, err


def test_stderr_that_is_not_utf8_does_not_cost_a_good_row(sandbox):
    measure = sandbox.paths.root / "bin" / "measure"
    measure.write_text("#!/usr/bin/env python3\n" + MEASURE
                       + r"sys.stderr.buffer.write(b'warn \xca\xfe\n')" + "\n")
    measure.chmod(0o755)
    assert cli.main(["--domain", str(sandbox.paths.root), "measure"]) == 0
    assert any('"fmt0701"' in p.read_text()
               for p in sandbox.paths.runs.glob("*.jsonl"))


@pytest.mark.parametrize("row,said", [
    ({"notes": "no theorem Bound.main"}, "no theorem Bound.main"),
    ({"status": "invalid"}, "status invalid"),
])
def test_a_row_with_one_of_status_and_notes_shows_that_one(sandbox, capsys, row, said):
    err = _failing_measure(sandbox, capsys, f"print(json.dumps({row!r}))")
    assert f"measure failed (1): {said}\n" in err, err
