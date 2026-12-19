"""Imports handlers the way Lambda does: once per execution environment."""

import importlib.util
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType

from twice.config import ConfigError
from twice.recorder import is_project_file

_entry_modules: dict[tuple[Path, str], ModuleType] = {}
_modules_added_by_loads: set[str] = set()


def load_handler(
    entry_file: Path,
    function: str,
    fresh: bool,
    instance: str = "warm",
    project_root: Path | None = None,
) -> Callable:
    """Return the handler function, importing its module when needed.

    A fresh load stands for a new execution environment: the handler's own helper
    modules are imported again too. Installed libraries, and modules imported
    before the first load, stay as they are. Without `fresh`, the module that
    `instance` loaded last is used again.
    """
    key = (entry_file, instance)
    if fresh or key not in _entry_modules:
        _forget_modules_of_earlier_loads()
        _entry_modules[key] = _import_entry(
            entry_file, project_root or entry_file.parent
        )
    module = _entry_modules[key]
    if not hasattr(module, function):
        raise ConfigError(f"{entry_file} has no function {function!r}")
    return getattr(module, function)


def _forget_modules_of_earlier_loads() -> None:
    for name in _modules_added_by_loads:
        sys.modules.pop(name, None)
    _modules_added_by_loads.clear()


def _import_entry(entry_file: Path, project_root: Path) -> ModuleType:
    folder = str(entry_file.parent)
    # First in line, because another handler's folder can hold a helper module
    # with the same name.
    if folder in sys.path:
        sys.path.remove(folder)
    sys.path.insert(0, folder)

    # The same name each time, as on Lambda: Powertools makes it a part of the key
    # under which it knows a request.
    name = f"_twice_{entry_file.stem}"
    spec = importlib.util.spec_from_file_location(name, entry_file)
    module = importlib.util.module_from_spec(spec)
    with noting_imports(project_root):
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return module


@contextmanager
def noting_imports(project_root: Path) -> Iterator[None]:
    """Make the next fresh load import again what is imported in this block.

    A handler can also import a helper module while it handles a message.
    """
    modules_before = set(sys.modules)
    try:
        yield
    finally:
        _modules_added_by_loads.update(
            added
            for added in sys.modules.keys() - modules_before
            if _is_project_module(sys.modules[added], project_root.resolve())
        )


def _is_project_module(module: ModuleType, project_root: Path) -> bool:
    # A folder without __init__.py is a module with no file, only a search path.
    locations = [getattr(module, "__file__", None)] + list(
        getattr(module, "__path__", [])
    )
    return any(
        location and is_project_file(location, project_root) for location in locations
    )
