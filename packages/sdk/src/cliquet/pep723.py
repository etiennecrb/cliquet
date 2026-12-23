"""An app's `# /// script` block (PEP 723): what it depends on, and where uv takes the SDK from.

The SDK isn't on a package index, and a package there with its name isn't this SDK. So whatever
runs uv for an app checks its block here first, and its lock, and gives uv `uv_environment`.
"""

import json
import os
import re
import tomllib
from pathlib import Path
from typing import Any

from cliquet import __version__

_SCRIPT_BLOCK = re.compile(
    r"(?m)^# /// (?P<type>[a-zA-Z0-9-]+)$\s(?P<content>(^#(| .*)$\s)+)^# ///$"
)
# The SDK's distribution. Its import is `cliquet`.
SDK_DISTRIBUTION = "cliquet-sdk"
_REQUIREMENT_NAME = re.compile(r"^\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)")


def read_script_metadata(source: str) -> dict[str, Any] | None:
    """Parse the PEP 723 `script` block of a source file, or return None if it has none.

    Raises `ValueError` for a block that isn't TOML, or whose dependencies or settings for uv
    aren't what uv reads, so its readers find a list and tables there.
    """
    blocks = [m for m in _SCRIPT_BLOCK.finditer(source) if m.group("type") == "script"]
    if len(blocks) > 1:
        raise ValueError("there is more than one `# /// script` block")
    if not blocks:
        return None
    lines = blocks[0].group("content").splitlines(keepends=True)
    meta = tomllib.loads("".join(line[2:] if line.startswith("# ") else line[1:] for line in lines))
    dependencies = meta.get("dependencies", [])
    if not isinstance(dependencies, list) or not all(isinstance(d, str) for d in dependencies):
        raise ValueError(f'dependencies must be a list of strings, such as ["{sdk_pin()}"]')
    table: Any = meta
    for name in ("tool", "tool.uv", "tool.uv.sources"):
        table = table.get(name.rpartition(".")[2], {})
        if not isinstance(table, dict):
            raise ValueError(f"{name} must be a table, as `[tool.uv.sources]` is")
    return meta


def sdk_pin() -> str:
    """The dependency an app written for this SDK pins, such as `cliquet-sdk>=0.1.2,<0.2`."""
    major, minor = (int(part) for part in __version__.split(".")[:2])
    return f"{SDK_DISTRIBUTION}>={__version__},<{major}.{minor + 1}"


def sdk_source_problem(source: str, sdk: Path | None) -> str | None:
    """Why uv could take the SDK of this `app.py` from a package index, or None if it can't.

    The SDK isn't on an index, and a package there with its name isn't this SDK. So
    the block must depend on `cliquet-sdk`, give it a plain `path` source, and not depend on
    `cliquet`. Nor may it have another `[tool.uv]` setting, such as `no-sources`, or a direct
    reference: a server refuses them. `sdk` is the local SDK's folder, for the line the message
    asks to add.
    """
    try:
        meta = read_script_metadata(source)
    except (ValueError, tomllib.TOMLDecodeError) as e:
        return f"app.py's `# /// script` block can't be read: {e}"
    if meta is None:
        return (
            "app.py has no `# /// script` block, so uv can't find the SDK. Start the file with "
            f'one that depends on "{sdk_pin()}", with a local source for it.'
        )
    names = required_names(meta)
    # Named after the import, but on PyPI it is somebody else's package.
    if "cliquet" in names:
        return (
            "app.py depends on `cliquet`, a package on PyPI that isn't this SDK. "
            f'Depend on "{sdk_pin()}" instead, with a local source for it.'
        )
    if SDK_DISTRIBUTION not in names:
        return (
            "app.py doesn't depend on the SDK. Add "
            f'"{sdk_pin()}" to the dependencies of its `# /// script` block.'
        )
    settings = _uv_settings(meta)
    sources = settings.get("sources", {})
    entries = [
        value for key, value in sources.items() if _requirement_name(key) == SDK_DISTRIBUTION
    ]
    # A path, and `editable` at most: a `marker` or an `extra` sends uv to an index where it fails.
    entry = entries[0] if len(entries) == 1 else None
    if isinstance(entry, dict) and "path" in entry and set(entry) <= {"path", "editable"}:
        return _elsewhere_problem(meta)
    folder = json.dumps(str(sdk)) if sdk is not None else '"/path/to/cliquet/packages/sdk"'
    # `cliquet` would fill in the folder itself, had it found one.
    unknown = (
        " Or set CLIQUET_SDK_PATH to the SDK's folder." if sdk is None and not settings else ""
    )
    return (
        f"app.py gives `{SDK_DISTRIBUTION}` no local folder, so uv would look for it on a "
        "package index, where the SDK isn't published. Add "
        f"`# {SDK_DISTRIBUTION} = {{ path = {folder}, editable = true }}` under "
        f"`# [tool.uv.sources]` in its `# /// script` block.{unknown}"
    )


def _elsewhere_problem(meta: dict[str, Any]) -> str | None:
    """Why the block would send uv elsewhere than PyPI and the SDK's folder, or None.

    A server's uv runs with its network and its files, so an app may not choose an index, a
    folder of wheels, a direct URL for a library, or to skip its sources. Its `sources` are
    replaced anyway.
    """
    settings = sorted(key for key in _uv_settings(meta) if key != "sources")
    if settings:
        return (
            f"app.py's [tool.uv] sets {', '.join(settings)}. Cliquet takes the SDK from its folder "
            "and every other library from PyPI: remove those settings."
        )
    for dependency in meta.get("dependencies", []):
        if "@" in str(dependency).split(";", 1)[0]:
            return (
                f"app.py depends on {dependency!r}, a direct reference. Cliquet takes every "
                "library from PyPI: depend on it by name and version."
            )
    return None


def lock_source_problem(lock: str) -> str | None:
    """Why uv could install the SDK from elsewhere than a folder by this `app.py.lock`, or None.

    uv installs what a lock says while its requirements match the block's, whatever source it
    gives a package. So a lock written while uv skipped the sources would take the SDK from an
    index.
    """
    try:
        packages = tomllib.loads(lock).get("package", [])
    except tomllib.TOMLDecodeError as e:
        return f"app.py.lock can't be read: {e}. Remove it, and uv writes it again."
    for package in packages if isinstance(packages, list) else [packages]:
        name = package.get("name") if isinstance(package, dict) else None
        if not isinstance(name, str) or _requirement_name(name) != SDK_DISTRIBUTION:
            continue
        source = package.get("source")
        if not isinstance(source, dict) or not {"editable", "directory"} & set(source):
            return (
                f"app.py.lock takes `{SDK_DISTRIBUTION}` from elsewhere than a local folder, "
                "such as a package index. Remove app.py.lock, and uv writes it again."
            )
    return None


# What makes uv take the SDK from an index whatever the block says: skipping its sources, or a
# configuration file that does. Any uv.toml or pyproject.toml uv finds counts, the app's folder's
# included, so uv reads none.
_SKIPPING_SOURCES = ("UV_NO_SOURCES", "UV_NO_SOURCES_PACKAGE", "UV_CONFIG_FILE")


def uv_environment() -> dict[str, str]:
    """This process's environment for uv, without what could make it take the SDK elsewhere."""
    kept = {key: value for key, value in os.environ.items() if key not in _SKIPPING_SOURCES}
    return kept | {"UV_NO_CONFIG": "1"}


def without_uv_settings(source: str) -> bool:
    """Whether app.py's `# /// script` block has no `[tool.uv]` settings, as the server keeps it.

    Its SDK has no source then. `cliquet` gives uv a copy that names the SDK's folder.
    """
    try:
        meta = read_script_metadata(source)
    except ValueError, tomllib.TOMLDecodeError:
        return False
    return meta is not None and not _uv_settings(meta)


def _uv_settings(meta: dict[str, Any]) -> dict[str, Any]:
    return meta.get("tool", {}).get("uv", {})


def required_names(meta: dict[str, Any]) -> set[str]:
    """The packages a script block depends on, by their names as uv compares them."""
    return {_requirement_name(one) for one in meta.get("dependencies", [])}


def _requirement_name(requirement: str) -> str:
    match = _REQUIREMENT_NAME.match(requirement)
    return re.sub(r"[-_.]+", "-", match.group(1)).lower() if match else ""
