"""The coordinator loop and the seam where a model plugs into it.

The names below load on first use (PEP 562). Every verb reads `brain.Role` to
check a domain's `[brain]` table, and importing any submodule runs this file:
importing them here made `ar policy` pay for the whole coordinator and its
thread pools.
"""
import importlib

_SOURCES = {
    "Brain": "brain",
    "CostLedger": "brain",
    "ProcessBrain": "brain",
    "Role": "brain",
    "RoutingBrain": "brain",
    "ScriptedBrain": "brain",
    "build_brain": "brain",
    "Coordinator": "loop",
    "Iteration": "loop",
}
_SUBMODULES = ("brain", "loop")

__all__ = [*_SOURCES, *_SUBMODULES]


def __getattr__(name):
    if name in _SUBMODULES:
        return importlib.import_module(f".{name}", __name__)
    if name not in _SOURCES:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(f".{_SOURCES[name]}", __name__), name)
    globals()[name] = value     # bound once, as an ordinary import would be
    return value


def __dir__():
    return sorted({*globals(), *__all__})
