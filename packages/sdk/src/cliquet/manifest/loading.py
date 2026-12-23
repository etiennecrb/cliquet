"""Load an app's module from its file."""

import importlib.util
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

from cliquet.app import App
from cliquet.errors import AppError, Problem


@dataclass(frozen=True)
class LoadedApp:
    """An app, with the module and the file it was read from."""

    app: App
    module: ModuleType
    path: Path
    source: str


def load_app(path: str | Path, module_name: str = "app") -> LoadedApp:
    """Import an app module from its file, under `module_name`.

    Tests import the same file as `app`. Loading reuses that module when it is already
    imported, so the harness and the tests share the same functions.
    """
    path = Path(path).resolve()
    source = path.read_text()
    module = sys.modules.get(module_name)
    if module is not None:
        loaded_from = getattr(module, "__file__", None)
        if loaded_from is None or Path(loaded_from).resolve() != path:
            message = (
                f"the module name {module_name!r} is already used by {loaded_from}. "
                "Load this app under another name."
            )
            raise AppError([Problem(str(path), message)])
    else:
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            raise AppError([Problem(str(path), "this file can't be imported as a module")])
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            del sys.modules[module_name]
            raise
    apps = list({id(v): v for v in vars(module).values() if isinstance(v, App)}.values())
    if len(apps) != 1:
        found = "none" if not apps else ", ".join(a.name for a in apps)
        message = f'define exactly one App, such as `shop = App("shop", ...)` (found {found})'
        raise AppError([Problem(path.name, message)])
    return LoadedApp(apps[0], module, path, source)
