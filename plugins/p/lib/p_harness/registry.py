"""Find every adapter module in a package."""
from __future__ import annotations

import importlib
import pkgutil


class RegistryError(RuntimeError):
    """An adapter module does not follow the contract."""


DEFAULT_PACKAGE = "p_harness.adapters"


def discover(package=None):
    """Import each module of package (a dotted name or an imported package;
    default p_harness.adapters), take its ADAPTER, and return them by name."""
    if package is None:
        package = DEFAULT_PACKAGE
    if isinstance(package, str):
        package = importlib.import_module(package)
    adapters = []
    for info in pkgutil.iter_modules(package.__path__):
        module = importlib.import_module(package.__name__ + "." + info.name)
        adapter = getattr(module, "ADAPTER", None)
        if adapter is None:
            raise RegistryError("adapter module %s defines no ADAPTER" % info.name)
        adapters.append(adapter)
    return sorted(adapters, key=lambda adapter: adapter.name)
