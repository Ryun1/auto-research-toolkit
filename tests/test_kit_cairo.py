"""The cairo kit, against real snforge 0.59 output.

The fixtures are unedited logs (temp paths aside) from the falcon1024 and
mldsa87 season baselines, and a deliberately failing test. The numbers they
assert are the ones those domains' ledgers already hold, so the kit is held to
reproducing what the hand-written parsers measured.
"""
import json
import pathlib
import subprocess
import sys

import pytest

from autoresearch.kits import cairo
from autoresearch.kits.cairo import KitError

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "snforge"


def log(name):
    return (FIXTURES / f"{name}.log").read_text()


# -- parsing: the numbers the domains already recorded ----------------------

def test_falcon_baseline_reproduces_its_documented_gas():
    """falcon1024 scores Sierra gas: gas17 = verify - baseline = 144,846,064."""
    tests = cairo.parse_snforge(log("falcon-bench"))
    assert len(tests) == 17 and not cairo.failures(tests)
    verify = cairo.gas(tests, "bench_verify_falcon_1024", "sierra")
    base = cairo.gas(tests, "bench_baseline_falcon_1024", "sierra")
    assert verify - base == 144_846_064


def test_mldsa_baseline_reproduces_its_ledger_row():
    """mldsa87 scores L2 gas: validate - baseline = 401,268,185, ledger row
    6061af29acef; setup gas 2,383,918,128 on the same row."""
    tests = cairo.parse_snforge(log("mldsa-accounts"))
    assert (cairo.gas(tests, "bench_validate_ml_dsa_87")
            - cairo.gas(tests, "bench_baseline_ml_dsa_87")) == 401_268_185
    assert cairo.gas(tests, "bench_setup_ml_dsa_87") == 2_383_918_128


def test_l2_and_sierra_gas_are_read_separately():
    """They agree only where a test makes no syscalls; an account's validate
    pays for its syscalls in L2 gas, so a domain must say which it is scored in."""
    tests = cairo.parse_snforge(log("mldsa-accounts"))
    assert cairo.gas(tests, "bench_validate_ml_dsa_87", "l2") == 2_785_489_633
    assert cairo.gas(tests, "bench_validate_ml_dsa_87", "sierra") == 2_077_165_633
    falcon = cairo.parse_snforge(log("falcon-bench"))
    assert all(t.l2_gas == t.sierra_gas for t in falcon.values())   # no syscalls

    without = cairo.parse_snforge(log("failing").replace("sierra gas:", "sierra:"))
    with pytest.raises(KitError, match="no sierra gas"):
        cairo.gas(without, "zz_passes", "sierra")


def test_a_failing_test_is_reported_with_its_failure_text():
    tests = cairo.parse_snforge(log("failing"))
    assert cairo.failures(tests) == ["zz_asserts"]
    assert "MISMATCH" in tests["zz_asserts"].failure
    assert tests["zz_passes"].l2_gas == 13_840
    with pytest.raises(KitError, match="zz_asserts failed"):
        cairo.gas(tests, "zz_asserts")


# -- parsing: the silent failures it exists to make loud ---------------------

def test_a_result_the_parser_missed_is_refused_not_dropped():
    """Lose one `[PASS]` line -- what a format change does to a regex -- and the
    count no longer matches snforge's own summary."""
    text = log("falcon-bench").replace(
        "[PASS] pqbench_falcon_1024_integrationtest::vectors::key_short",
        "[OK] pqbench_falcon_1024_integrationtest::vectors::key_short")
    with pytest.raises(KitError, match="17 passed / 0 failed but 16 / 0"):
        cairo.parse_snforge(text)


def test_a_gas_field_that_moved_is_an_error_not_a_none():
    text = log("mldsa-accounts").replace("l2_gas: ~", "l2: ~")
    tests = cairo.parse_snforge(text)
    with pytest.raises(KitError, match="reported no l2 gas"):
        cairo.gas(tests, "bench_validate_ml_dsa_87")


def test_a_build_that_never_ran_tests_is_refused():
    with pytest.raises(KitError, match="no `Tests:` summary"):
        cairo.parse_snforge("error: could not compile `pq_accounts`\n")


def test_two_tests_with_one_name_are_refused():
    text = log("falcon-bench").replace("vectors::key_short", "bench::bench_verify_falcon_1024")
    with pytest.raises(KitError, match="two tests named 'bench_verify_falcon_1024'"):
        cairo.parse_snforge(text)


def test_a_test_that_did_not_run_is_named():
    tests = cairo.parse_snforge(log("failing"))
    with pytest.raises(KitError, match="bench_verify_x did not run"):
        cairo.gas(tests, "bench_verify_x")


# -- the submit rules --------------------------------------------------------

SURFACE = ["crates/falcon_1024/src/*.cairo", "crates/ntt/src/*.cairo"]
FORBIDDEN = ["*/fixtures*"]


def diff(path, body="+    let x = 1;\n", old=None, new=None):
    return (f"diff --git a/{path} b/{path}\n"
            f"--- {old or 'a/' + path}\n+++ {new or 'b/' + path}\n"
            f"@@ -1,0 +1,1 @@\n{body}")


@pytest.mark.parametrize("patch, reason", [
    (diff("crates/falcon_1024/src/ntt.cairo"), None),
    (diff("crates/ntt/src/deep/mod.cairo"), None),
    (diff("crates/falcon_1024/src/new.cairo", old="/dev/null"), None),          # added
    (diff("crates/falcon_1024/src/a.cairo", "+#[cfg(test)]\n"), None),
    (diff("crates/falcon_1024/tests/bench.cairo"), "outside the edit surface"),
    (diff("crates/falcon_1024/src/fixtures.cairo"), "outside the edit surface"),
    (diff("crates/falcon_1024/src/lib.rs"), "outside the edit surface"),
    (diff("crates/falcon_1024/src/a.cairo", new="/dev/null"), "deletes or renames"),
    (diff("crates/falcon_1024/src/../../../etc.cairo"), "escapes the repository"),
    (diff("crates/falcon_1024/src/a.cairo", "+#[cfg(feature: 'x')]\n"), "cfg other than"),
    ("rename from crates/falcon_1024/src/a.cairo\n", "deletes or renames"),
])
def test_check_patch(patch, reason):
    got = cairo.check_patch(patch, SURFACE, FORBIDDEN)
    assert (got is None) if reason is None else (reason in got), got


def test_check_patch_refuses_an_oversized_patch():
    patch = diff("crates/ntt/src/a.cairo", "+" + "x" * 300_000 + "\n")
    assert "bytes >" in cairo.check_patch(patch, SURFACE)


# -- a patch that passes changes no forbidden file ----------------------------
#
# Each form below was applied by git 2.55 to a file the check had not seen, or
# is one git refuses today and the kit does not leave to it.

V = "src/verifier/v.cairo"
EDIT = "@@ -1 +1 @@\n-old\n+new\n"


def headers(old, new=None, hunk=EDIT):
    return f"--- {old}\n+++ {new or old}\n{hunk}"


def git_diff(path, *details, to=None):
    return "\n".join([f"diff --git a/{path} b/{to or path}", *details, ""])


@pytest.mark.parametrize("patch, reason", [
    (git_diff(V, "index 3367afd..3e75765 100644", "GIT binary patch", "literal 4",
              "LcmZQzWMT#Y01f~L", "", "literal 4", "LcmZQzWMT#Y01f~L", ""), "'GIT binary patch'"),
    (git_diff("src/a.cairo", "Binary files a/src/a.cairo and b/src/a.cairo differ"),
     "'Binary files"),
    (git_diff("src/a.cairo", f"index {'1' * 40}..{'2' * 40} 100644",
              "Files a/src/a.cairo and b/src/a.cairo differ"), "'Files a/"),
    (git_diff("src/verifier/n.cairo", "new file mode 100644", "index 0000000..e69de29"),
     "outside the edit surface"),
    (git_diff(V, "old mode 100644", "new mode 100755"), "outside the edit surface"),
    (git_diff("src/a.cairo", "similarity index 100%", "copy from src/a.cairo",
              "copy to src/verifier/n.cairo", to="src/verifier/n.cairo"), "'diff --git"),
    (git_diff("src/a.cairo", "similarity index 100%", "copy from src/a.cairo",
              "copy to src/verifier/n.cairo"), "'similarity index"),
    (git_diff("src/a.cairo", "rename to src/verifier/n.cairo"), "deletes or renames"),
    (git_diff(V, "similarity index 100%", f"rename old {V}", "rename new src/n.cairo",
              to="src/n.cairo"), "deletes or renames"),
    (git_diff("src/a.cairo", "deleted file mode 100644"), "deletes or renames"),
    (headers(f'"a/{V}"', f'"b/{V}"'), "understands"),
    (git_diff("src/my dir/fixtures.cairo") + headers(
        "a/src/my dir/fixtures.cairo\t", "b/src/my dir/fixtures.cairo\t"),
     "outside the edit surface"),
    (headers(f" a/{V}", f" b/{V}"), "understands"),             # two spaces
    (headers(f"src/{V}"), "understands"),                       # git strips one component
    (headers("a/src/x\tverifier\t2026-01-01 00:00:00 +0000",
             "b/src/x\tverifier\t2026-01-01 00:00:00 +0000"), "understands"),
    (headers("a/src/a.cairo 2026-01-01 00:00:00 +0000",
             "b/src/a.cairo 2026-01-01 00:00:00 +0000"), "name with a space"),
    (headers("a/src/a.cairo", "b/src/a.cairo\t1970-01-01 00:00:00 +0000",
             "@@ -1 +0,0 @@\n-old\n"), "deletes or renames"),
    (git_diff(V) + headers("a/src/a.cairo", "b/src/a.cairo"), "one file header names"),
    (git_diff("src/a.cairo") + headers(f"a/{V}", f"b/{V}"), "one file header names"),
    (headers("a/src/a.cairo", "b/src/b.cairo"), "one file header names"),
    (git_diff("src/l", "new file mode 120000") + headers(
        "/dev/null", "b/src/l", "@@ -0,0 +1 @@\n+verifier\n\\ No newline at end of file\n")
     + headers("a/src/l/v.cairo", "b/src/l/v.cairo"), "'new file mode 120000'"),
    (git_diff("src/sub", "new file mode 160000"), "'new file mode 160000'"),
    (headers("a/src/./a.cairo", "b/src/./a.cairo"), "not a plain repository path"),
    (headers("a/src//verifier/v.cairo", "b/src//verifier/v.cairo"),
     "not a plain repository path"),
    (headers("a//src/a.cairo", "b//src/a.cairo"), "escapes the repository"),
    (headers("/dev/null", "b/src/a.cairo/..NamedFork/rsrc", "@@ -0,0 +1 @@\n+x\n"),
     "not a plain repository path"),
    ((git_diff("src/a.cairo") + headers("a/src/a.cairo", "b/src/a.cairo"))
     .replace("\n", "\r\n"), "\\r'"),
    ("junk " + git_diff(V) + headers(f"a/{V}", f"b/{V}"), "outside the edit surface"),
    (EDIT + headers("a/src/a.cairo", "b/src/a.cairo"), "'@@ -1 +1 @@'"),
    (headers("a/src/a.cairo", "b/src/a.cairo", ""), "no hunk"),
    (headers("a/src/a.cairo", "b/src/a.cairo", "@@ -1,2 +1,2 @@\n-old\n+new\n"),
     "before its line counts"),
    (headers("a/src/a.cairo", "b/src/a.cairo", "@@ -1 +1 @@\n-old\n-old\n+new\n"),
     "does not match its line counts"),
])
def test_a_header_that_reaches_another_file_is_refused_and_named(patch, reason):
    got = cairo.check_patch(patch, ["src/*"], ["src/verifier/*", "*/fixtures*"])
    assert got and reason in got, got


@pytest.mark.parametrize("path", [
    "src/VERIFIER/v.cairo", "SRC/verifier/v.cairo", "src/Caf\u00e9.cairo",
    "src/cafe\u0301.cairo", "src/CAFE\u0301.cairo", "src/veri\u200cfier/v.cairo",
    "src/fixture\u017f.cairo",
])
def test_a_forbidden_file_is_forbidden_under_every_spelling(path):
    """macOS opens each of these as the forbidden file (the zero-width one on
    HFS+), and the answer does not depend on the disk that is asked."""
    forbidden = ["src/verifier/*", "src/caf?.cairo", "*/Fixtures*"]
    assert cairo.check_patch(headers(f"a/{path}", f"b/{path}"), ["*"], forbidden)


def test_the_surface_matches_as_written():
    patch = headers("a/SRC/a.cairo", "b/SRC/a.cairo")
    assert "outside the edit surface" in cairo.check_patch(patch, ["src/*"])


def test_two_spellings_of_one_path_are_refused():
    """On macOS the second overwrites the first; Linux builds both."""
    patch = "".join(headers("/dev/null", f"b/src/{name}.cairo", "@@ -0,0 +1 @@\n+x\n")
                    for name in ("n", "N"))
    assert "src/n.cairo and src/N.cairo are one file" in cairo.check_patch(patch, ["src/*"])


def test_a_cfg_is_found_where_git_sees_the_line():
    """Only a line feed ends a patch line, and `+++` can be an added line."""
    for line in ("let x = 1;\x0c#[cfg(feature: 'x')]", "++ #[cfg(feature: 'x')]"):
        patch = headers("a/src/a.cairo", "b/src/a.cairo", f"@@ -0,0 +1 @@\n+{line}\n")
        assert "cfg other than" in cairo.check_patch(patch, ["src/*"])


def cfg_check(body):
    """check_patch on one hunk of an existing file with this body."""
    marks = [line[:1] for line in body.splitlines()]
    old, new = (sum(m in keep for m in marks) for keep in (" -", " +"))
    patch = headers("a/src/a.cairo", "b/src/a.cairo", f"@@ -9,{old} +9,{new} @@\n{body}")
    return cairo.check_patch(patch, ["src/*"])


# Scarb 2.18.0 was seen to compile the item below each `live` form in some builds
# and not in others. The rest do not condition it, and are refused all the same.
@pytest.mark.parametrize("body", [
    "+#[cfg(feature: 'x')]\n",                                          # live
    "+#[ cfg(feature: 'x')]\n",                                         # live
    "+#[cfg (feature: 'x')]\n",                                         # live
    "+# [\tcfg\r(feature: 'x')]\n",                                     # live
    "+#[cfg(feature: \"x\")]\n",                                        # live
    "+#[cfg(not(test))]\n",                                             # live
    "+#[cfg(test, feature: 'x')]\n",                                    # live
    "+#[cfg(test)] #[cfg(feature: 'x')]\n",                             # live
    "+#[\n+cfg\n+(\n+feature\n+:\n+'x'\n+)\n+]\n",                      # live
    "+#[ // a\n+cfg( /// b )]\n+feature: 'x')]\n",                      # live
    "+fn s() -> felt252 { '//' } #[cfg(feature: 'x')]\n",               # live
    "+fn s() -> felt252 { '\\'//' } #[cfg(feature: 'x')]\n",            # live
    " fn s() -> felt252 { 'a\n+//' } #[cfg(feature: 'x')]\n",           # live
    "+//' } #[cfg(feature: 'x')]\n",               # live, if a string is open above
    " #[cfg(\n+    feature: 'x'\n )]\n",                                 # live
    " #[\n-inline\n+cfg(feature: 'x')\n ]\n",                           # live
    " #[cfg(\n-    test,\n     feature: 'x'\n )]\n",                      # live
    "+#[cfg(test), cfg(feature: 'x')]\n",
    "+// once behind #[cfg(feature: 'x')]\n",      # the hosted check may read raw lines
    "+#[cfg( test )]\n",
    "+#[cfg]\n",
])
def test_a_cfg_is_refused_however_it_is_laid_out(body):
    got = cfg_check(body + " fn f() {}\n")
    assert got and got.startswith("cfg other than cfg(test): "), got


@pytest.mark.parametrize("body", [
    " fn f() {}\n+#\n",
    " fn f() {}\n+#[\n+// why\n",
    "+cfg(feature: 'x')\n ]\n fn f() {}\n",
    "+    feature: 'x'\n )]\n fn f() {}\n",
    "+    not(\n     test\n     )\n )]\n #[inline]\n",
    "     test,\n+    target: 'lib',\n",
])
def test_an_attribute_the_hunk_shows_part_of_is_refused_if_it_may_be_a_cfg(body):
    got = cfg_check(body)
    assert got and "may be a cfg" in got, got


@pytest.mark.parametrize("body", [
    "+#[cfg(test)]\n+mod tests {}\n",
    "+#[ cfg( // only here\n+test ) ]\n+mod tests {}\n",
    " #[cfg(feature: 'x')]\n+#[inline]\n fn f() {}\n",
    " #[cfg(\n     feature: 'x'\n )]\n fn f() {\n+    g();\n }\n",
    "     feature: 'x'\n )]\n fn f() {\n+    g();\n }\n",
    "+let n = 'a'; // lead #\n fn f() {}\n",
    "+let s = \"## a #[b] #\";\n",
    "+#[derive(Copy, Drop)]\n+struct S { cfg: u8 }\n",
    "+#[should_panic(expected: 'cfg')]\n",
    "+#[derive(\n+    Copy,\n",
    "     Copy,\n+    Drop,\n )]\n struct S {}\n",
    "+let cfg = config();\n+let s = ntt(s1, @cfg);\n",
    "+fn cfg(x: u8) -> u8 { x }\n+let y = cfg(1);\n",
    "+    a,\n+    f(b, c)\n ];\n let x = 1;\n",
    "     test,\n+    gas,\n     feature,\n",
    "+    not(a, b)];\n",
    "-#[cfg(feature: 'x')]\n fn f() {}\n",
])
def test_code_that_adds_no_other_cfg_is_not_refused(body):
    assert cfg_check(body) is None


NO_NEWLINE = "\\ No newline at end of file\n"


@pytest.mark.parametrize("hunks", [
    f"@@ -2 +2,3 @@\n fn b() {{}}\n+#[cf\n{NO_NEWLINE}+g(feature: 'x')] fn f() {{}}\n",
    f"@@ -2 +2,2 @@\n fn b() {{}}\n+#[cf\n{NO_NEWLINE}@@ -3,0 +4 @@\n+g(feature: 'x')] fn f() {{}}\n",
    f"@@ -2 +2,2 @@\n+#[cf\n{NO_NEWLINE}-fn b() {{}}\n{NO_NEWLINE}+g(feature: 'x')] fn f() {{}}\n",
    f"@@ -1,2 +1 @@\n-fn a() {{}}\n{NO_NEWLINE} fn b() {{}}\n",
])
def test_nothing_follows_the_end_of_the_file(hunks):
    """git joins the lines around the marker, across hunks too: the kit would see
    `#[cf` and `g(feature: 'x')]` where the file has a cfg."""
    assert "after the end of the file" in cairo.check_patch(
        headers("a/src/a.cairo", "b/src/a.cairo", hunks), ["src/*"])


@pytest.mark.parametrize("hunk, after", [
    (f"@@ -2 +2,2 @@\n-fn b() {{}}\n{NO_NEWLINE}+fn c() {{}}\n+fn d() {{}}\n",
     "fn c() {}\nfn d() {}\n"),
    (f"@@ -2 +2,2 @@\n-fn b() {{}}\n{NO_NEWLINE}+fn b() {{}}\n+fn c() {{}}\n{NO_NEWLINE}",
     "fn b() {}\nfn c() {}"),
    (f"@@ -1,2 +1,2 @@\n-fn a() {{}}\n+fn c() {{}}\n fn b() {{}}\n{NO_NEWLINE}",
     "fn b() {}"),
])
def test_a_file_that_ends_without_a_newline_passes_and_lands(tmp_path, hunk, after):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.cairo").write_text("fn a() {}\nfn b() {}")
    patch = headers("a/src/a.cairo", "b/src/a.cairo", hunk)
    assert cairo.check_patch(patch, ["src/*"]) is None
    assert cairo.apply_patch(tmp_path, patch) is None
    assert (tmp_path / "src" / "a.cairo").read_text().endswith("}\n" + after)


@pytest.mark.parametrize("body", [
    "+//#\n" * 52_000,
    "+" + "//#" * 40_000 + "\n" + "+//\n" * 30_000,
    "+x\n " + "#[cfg(\\\"" * 32_000 + "\n",
    " // #[ cfg (\n" * 10_000 + "+" + "a " * 60_000 + "\n",
    "+//#\n" * 26_000 + " [cfg(" + "a " * 60_000 + "\n",
], ids=["comments", "one-line", "strings", "commented-cfgs", "shared-tail"])
def test_the_time_to_read_a_patch_grows_with_its_size(body):
    """At the size cap a check takes under a second of CPU time. One that reads on
    from each `#` takes minutes; the child is killed after 20 s of CPU, which a
    busy machine does not use up."""
    marks = [line[:1] for line in body.split("\n")[:-1]]
    old, new = (sum(m in keep for m in marks) for keep in (" -", " +"))
    patch = headers("a/src/a.cairo", "b/src/a.cairo", f"@@ -9,{old} +9,{new} @@\n{body}")
    assert 200_000 < len(patch) <= cairo.MAX_PATCH_BYTES
    child = ("import resource, sys; resource.setrlimit(resource.RLIMIT_CPU, (20, 20)); "
             "sys.path.insert(0, sys.argv[1]); import cairo; "
             "cairo.check_patch(sys.stdin.read(), ['src/*'])")
    done = subprocess.run([sys.executable, "-c", child, str(pathlib.Path(cairo.__file__).parent)],
                          input=patch, text=True, capture_output=True)
    assert done.returncode == 0, done.stderr or "over 20 s of CPU time"


def test_a_file_named_by_two_sections_is_refused():
    """git applies both: the first is harmless, the second only deletes, and the
    file they leave has a live cfg (built with Scarb 2.18.0)."""
    first = ("@@ -1 +1,8 @@\n+#[\n+inline\n+\n+\n+\n+cfg(feature: 'x')]\n"
             "+fn f() {}\n fn ok() {}\n")
    second = "@@ -2,2 +2 @@\n-inline\n \n"
    parts = [headers("a/src/a.cairo", "b/src/a.cairo", hunk) for hunk in (first, second)]
    assert [cairo.check_patch(part, ["src/*"]) for part in parts] == [None, None]
    assert "two file sections" in cairo.check_patch("".join(parts), ["src/*"])


def test_touched_lists_each_path_once_or_raises():
    patch = (headers("a/src/a.cairo", "b/src/a.cairo") + headers("/dev/null", "b/src/n.cairo")
             + headers("a/src/a.cairo", "b/src/a.cairo"))
    assert cairo.touched(patch) == ["src/a.cairo", "src/n.cairo"]
    assert cairo.touched("") == []
    with pytest.raises(KitError, match="GIT binary patch"):
        cairo.touched(git_diff(V, "GIT binary patch"))


# -- applying, inside the repository that bit SLH-DSA-128 H3 -----------------

def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    *args], cwd=cwd, check=True, capture_output=True)


def test_a_patch_lands_in_a_tree_nested_inside_another_repository(tmp_path):
    """git apply in a directory under an enclosing repo resolves paths from
    that repo's root and skips them all, exit 0. The kit fences discovery off
    and proves the result."""
    _git(tmp_path, "init", "-q")
    tree = tmp_path / "data" / "tree"
    (tree / "src").mkdir(parents=True)
    (tree / "src" / "a.cairo").write_text("fn a() {}\n")
    patch = ("--- a/src/a.cairo\n+++ b/src/a.cairo\n"
             "@@ -1 +1 @@\n-fn a() {}\n+fn a() { 1 }\n")
    assert cairo.apply_patch(tree, patch) is None
    assert (tree / "src" / "a.cairo").read_text() == "fn a() { 1 }\n"


def test_what_git_writes_for_added_and_edited_files_passes_and_lands(tmp_path):
    """`git diff` and `git format-patch`, of the edits a candidate makes."""
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    _git(repo, "init", "-q")
    for name, text in (("a", "one\n-- two\n\nthree\n"), ("my file", "one\n"),
                       ("crlf", "one\r\ntwo\r\n"), ("mode", "one\n")):
        (repo / "src" / f"{name}.cairo").write_bytes(text.encode())
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    after = {"a": "one\n\nthree\n++ four", "my file": "two\n", "crlf": "one\r\n2\r\n",
             "mode": "two\n", "new": "new\n", "empty": ""}
    for name, text in after.items():
        (repo / "src" / f"{name}.cairo").write_bytes(text.encode())
    (repo / "src" / "mode.cairo").chmod(0o755)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Verify: new rounds\n\nindex the table once")

    for i, cmd in enumerate((["diff", "HEAD~1", "HEAD"],
                             ["format-patch", "--stdout", "HEAD~1"])):
        patch = subprocess.run(["git", *cmd], cwd=repo, check=True,
                               capture_output=True).stdout.decode()
        assert "\n--- two\n" in patch and "\n+++ four\n" in patch
        assert cairo.check_patch(patch, ["src/*"], ["src/verifier/*"]) is None
        assert sorted(cairo.touched(patch)) == sorted(f"src/{n}.cairo" for n in after)
        tree = cairo.export(repo, "HEAD~1", tmp_path / f"tree{i}")
        assert cairo.apply_patch(tree, patch) is None
        assert {p.stem: p.read_bytes().decode() for p in (tree / "src").iterdir()} == after


def test_an_edit_lands_only_under_the_name_the_tree_has(tmp_path, monkeypatch):
    """macOS applies an edit of src/A.cairo to src/a.cairo and renames it; Linux
    has no such file. Neither is the patch applied."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.cairo").write_text("old\n")
    assert cairo.apply_patch(tmp_path, headers("a/src/A.cairo", "b/src/A.cairo"))
    assert [p.name for p in (tmp_path / "src").iterdir()] == ["a.cairo"]
    assert (tmp_path / "src" / "a.cairo").read_text() == "old\n"

    # The same on a disk that tells the two apart: it opens a name it does not list.
    listdir = cairo.os.listdir
    monkeypatch.setattr(cairo.os, "listdir", lambda d: [
        name.replace("a.cairo", "A.cairo") for name in listdir(d)])
    assert "another spelling" in cairo.apply_patch(
        tmp_path, headers("a/src/a.cairo", "b/src/a.cairo"))
    assert (tmp_path / "src" / "a.cairo").read_text() == "old\n"


def test_an_added_file_does_not_take_the_place_of_a_file_named_dev_null(tmp_path):
    (tmp_path / "dev").mkdir()
    (tmp_path / "dev" / "null").write_text("old\n")
    patch = git_diff("src/n.cairo") + headers("/dev/null", "b/src/n.cairo")
    assert cairo.check_patch(patch, ["src/*"]) is None
    assert "dev/null" in cairo.apply_patch(tmp_path, patch)
    assert (tmp_path / "dev" / "null").read_text() == "old\n"


def test_a_patch_that_does_not_apply_says_so(tmp_path):
    (tmp_path / "a.cairo").write_text("fn b() {}\n")
    patch = "--- a/a.cairo\n+++ b/a.cairo\n@@ -1 +1 @@\n-fn a() {}\n+fn a() { 1 }\n"
    assert cairo.apply_patch(tmp_path, patch).startswith("git apply:")


def test_export_takes_the_commit_not_the_working_tree(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "a.cairo").write_text("committed\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    (repo / "a.cairo").write_text("edited, never committed\n")
    (repo / "stray.cairo").write_text("untracked\n")
    out = cairo.export(repo, "HEAD", tmp_path / "out")
    assert (out / "a.cairo").read_text() == "committed\n"
    assert not (out / "stray.cairo").exists()


# -- the declare caps ---------------------------------------------------------

def _account(tree, class_bytes, casm_felts):
    target = tree / "target" / "dev"
    target.mkdir(parents=True)
    (target / "pq_accounts_A.contract_class.json").write_bytes(b"x" * class_bytes)
    (target / "pq_accounts_A.compiled_contract_class.json").write_text(
        json.dumps({"bytecode": ["0x0"] * casm_felts}))


def test_an_account_at_the_caps_is_declarable(tmp_path):
    _account(tmp_path, cairo.MAX_CLASS_BYTES, cairo.MAX_CASM_FELTS)
    sizes = cairo.declare_sizes(tmp_path, "pq_accounts", "A")
    assert sizes == {"class_bytes": 4_089_446, "casm_felts": 81_920}
    assert cairo.over_caps(sizes) is None


def test_one_byte_over_either_cap_is_not_a_result():
    """falcon1024 recorded cad820c90290 as ok at 4,090,517 class bytes."""
    assert "class_bytes 4,090,517 > 4,089,446" in cairo.over_caps(
        {"class_bytes": 4_090_517, "casm_felts": 77_000})
    assert "casm_felts 81,921" in cairo.over_caps(
        {"class_bytes": 1_000, "casm_felts": 81_921})


def test_a_missing_class_names_the_build_setting(tmp_path):
    with pytest.raises(KitError, match="casm = true"):
        cairo.declare_sizes(tmp_path, "pq_accounts", "A")


def test_the_account_is_built_with_audited_libfuncs(tmp_path):
    toml = tmp_path / "pq-accounts" / "contracts" / "Scarb.toml"
    toml.parent.mkdir(parents=True)
    toml.write_text('[[target.starknet-contract]]\nallowed-libfuncs-list.name = "experimental"\n')
    cairo.audited_libfuncs(tmp_path)
    assert 'allowed-libfuncs-list.name = "audited"' in toml.read_text()


def test_a_libfunc_switch_with_nothing_to_switch_is_refused(tmp_path):
    toml = tmp_path / "pq-accounts" / "contracts" / "Scarb.toml"
    toml.parent.mkdir(parents=True)
    toml.write_text("[[target.starknet-contract]]\n")
    with pytest.raises(KitError, match="cannot require audited"):
        cairo.audited_libfuncs(tmp_path)


# -- the sandbox --------------------------------------------------------------

def test_the_sandbox_has_no_network_unless_asked(tmp_path):
    box = cairo.Sandbox(image="img:1", cache_volume="cache")
    argv = box.argv(tmp_path, ["snforge", "test"])
    assert argv[argv.index("--network") + 1] == "none"
    assert "SCARB_OFFLINE=true" in argv and argv[-3:] == ["img:1", "snforge", "test"]
    assert "--network" not in box.argv(tmp_path, ["scarb", "fetch"], network=True)
