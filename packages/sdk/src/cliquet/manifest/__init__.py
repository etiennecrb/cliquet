"""Load an app module and build its manifest: the JSON the runner relies on.

Building the manifest is also where an app's definition is checked, with the tests beside
it, so every way to build an app checks the same. Every problem is collected, then raised
together in one `AppError`, each saying what to fix.
"""

from .build import build_manifest, manifest_of
from .loading import LoadedApp, load_app
from .names import MAX_TITLE, title_problem
from .schemas import FILE_TOLD, arguments_model, return_adapter

__all__ = [
    "FILE_TOLD",
    "MAX_TITLE",
    "LoadedApp",
    "arguments_model",
    "build_manifest",
    "load_app",
    "manifest_of",
    "return_adapter",
    "title_problem",
]
