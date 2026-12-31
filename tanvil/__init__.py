"""Public entry points for the Tanvil research package."""

from importlib import import_module
import sys
from types import ModuleType

# The console entry point imports this package before it can isolate stdout.
_LAZY = {
    **dict.fromkeys(("DataError", "DataLimits", "MarketData", "load", "demo_market"), ".data"),
    **dict.fromkeys(("with_options", "option_chain", "option_risk", "option_features", "option_study"), ".options"),
    "Expr": ".expr", "F": ".expr", "attribution": ".attribution", "report": ".report",
    "prepare_market": ".sdk", "compile_factor": ".expr",
    **dict.fromkeys(("evaluate", "evaluate_batch", "factor_values", "factor_analysis", "optimize"), ".sdk"),
    "factor_diagnostics": ".diagnostics", "sync": "._sync", "overlay_features": "._overlay",
    "save_diagnostic": "._diagnostic_file", "ResearchMemory": "._memory",
    **dict.fromkeys(("lock_holdout", "list_holdouts", "evaluate_holdout", "unlock_holdout"), "._holdout"),
    "Session": ".session", "walk_forward": ".validation", "purged_cv": ".validation",
    **dict.fromkeys(("deflated_sharpe", "dsr", "pbo"), ".stats"),
}
__all__ = list(_LAZY) + ["__version__"]


class _Package(ModuleType):
    """Keep the two public functions callable even when their submodule loads first."""

    def __setattr__(self, name, value):
        if name in ("report", "attribution") and isinstance(value, ModuleType):
            value = getattr(value, name)
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _Package


def __getattr__(name):
    if name == "__version__":
        from importlib.metadata import version
        value = version("tanvil")
        globals()[name] = value
        return value
    if name not in _LAZY:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(_LAZY[name], __name__), name)
    globals()[name] = value
    return value
