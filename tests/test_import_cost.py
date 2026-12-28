"""A verb loads only what it uses.

Every `ar` command is a fresh process, and an agent runs hundreds of them. The
CLI imported the whole coordinator and an HTTP client before parsing one flag,
because `config` reads `driver.brain.Role` and `driver/__init__` imported the
loop. Each check runs in a subprocess: this process has long since loaded it all.
"""
import json
import pkgutil
import subprocess
import sys

import pytest

import autoresearch
from autoresearch import driver

HEAVY = ["autoresearch.driver.loop", "concurrent.futures", "importlib.metadata",
         "ssl", "statistics", "urllib.request"]


def _python(code, *argv):
    proc = subprocess.run([sys.executable, "-c", code, *argv],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def _loaded_after(body, *argv):
    """Which HEAVY modules `body` loaded, on top of what Python itself did."""
    out = _python(f"import json, sys\n{body}\n"
                  "print(json.dumps(sorted(sys.modules)))", *argv)
    return sorted(set(json.loads(out.splitlines()[-1])) & set(HEAVY)), out


def test_building_the_parser_loads_no_heavy_module():
    heavy, _ = _loaded_after("from autoresearch import cli; cli.build_parser()")
    assert heavy == []


def test_a_light_verb_loads_no_heavy_module(sandbox):
    heavy, out = _loaded_after(
        "from autoresearch.cli import main\n"
        "assert main(['--domain', sys.argv[1], 'policy']) == 0",
        str(sandbox.paths.root))
    assert len(out.splitlines()) > 1      # the verb ran and said something
    assert heavy == []


@pytest.mark.parametrize("name", [
    "Brain", "CostLedger", "ProcessBrain", "Role", "RoutingBrain", "ScriptedBrain",
    "build_brain", "Coordinator", "Iteration", "brain", "loop"])
def test_the_driver_package_still_offers_its_names(name):
    """Each in its own process: the first use is the one that can fail."""
    _python(f"from autoresearch.driver import {name}")
    _python(f"import autoresearch.driver as d; d.{name}; assert {name!r} in dir(d)")


def test_the_driver_package_refuses_an_unknown_name():
    with pytest.raises(AttributeError, match="no attribute 'Coordinater'"):
        driver.Coordinater      # noqa: B018
    with pytest.raises(ImportError):
        from autoresearch.driver import Coordinater  # noqa: F401


def test_every_module_imports_first():
    """A deferred import can hide a cycle until some other module goes first."""
    names = [m.name for m in pkgutil.iter_modules(autoresearch.__path__, "autoresearch.")
             if m.name != "autoresearch.__main__"]
    code = ("import importlib, sys\n"
            "for name in sys.argv[1:]:\n"
            "    for m in [m for m in sys.modules if m.split('.')[0] == 'autoresearch']:\n"
            "        del sys.modules[m]\n"
            "    importlib.import_module(name)\n")
    _python(code, *names, "autoresearch.driver.brain", "autoresearch.driver.loop")
