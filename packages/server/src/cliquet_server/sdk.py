"""The SDK's folder the server builds apps against, written from the installed SDK if need be.

A sandbox installs the SDK from a folder, never from a package index. A checkout has one, and
`CLIQUET_SDK_PATH` can name another. A server installed as a package has neither: it writes the
installed SDK into its data directory, with the `pyproject.toml`, `README.md` and `LICENSE` a
build needs, which a wheel keeps only as metadata.
"""

import contextlib
import json
import re
import shutil
import tempfile
from importlib.metadata import distribution
from pathlib import Path

import cliquet
from cliquet.manifest import SDK_DISTRIBUTION
from cliquet.scaffold import sdk_files, sdk_folder

# What packages/sdk/pyproject.toml builds with: a wheel doesn't say. A test keeps them equal.
BUILD_SYSTEM = '[build-system]\nrequires = ["uv_build>=0.13,<0.14"]\nbuild-backend = "uv_build"\n'


def installed_sdk_files() -> dict[str, bytes]:
    """The installed SDK's files by path, as `sdk_files` reads them from the SDK's folder."""
    installed = distribution(SDK_DISTRIBUTION)
    meta = installed.metadata
    licences = meta.get_all("License-File") or []
    required, extras = _requirements(meta.get_all("Requires-Dist") or [])
    pyproject = "\n".join(
        [
            "[project]",
            f"name = {json.dumps(meta['Name'])}",
            f"version = {json.dumps(meta['Version'])}",
            f"description = {json.dumps(meta['Summary'])}",
            'readme = "README.md"',
            f"license = {json.dumps(meta['License-Expression'])}",
            f"license-files = {json.dumps(licences)}",
            f"requires-python = {json.dumps(meta['Requires-Python'])}",
            f"dependencies = {json.dumps(required)}",
            "",
            "[project.optional-dependencies]",
            *(f"{extra} = {json.dumps(wanted)}" for extra, wanted in extras.items()),
            "",
            BUILD_SYSTEM,
            "[tool.uv.build-backend]",
            'module-name = "cliquet"',
            "",
        ]
    )
    files = {
        "pyproject.toml": pyproject.encode(),
        "README.md": str(meta.json.get("description", "")).encode(),
        "LICENSE": (installed.read_text("licenses/LICENSE") or "").encode(),
    }
    package = Path(cliquet.__file__).parent
    for path in sorted(package.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            files[f"src/cliquet/{path.relative_to(package).as_posix()}"] = path.read_bytes()
    return files


def _requirements(listed: list[str]) -> tuple[list[str], dict[str, list[str]]]:
    """The SDK's requirements as its metadata lists them, split into those it always needs and
    those of each extra, such as `interpreter`'s Monty."""
    required: list[str] = []
    extras: dict[str, list[str]] = {}
    for requirement in listed:
        found = _OF_EXTRA.fullmatch(requirement)
        if found is None:
            required.append(requirement)
        else:
            extras.setdefault(found["extra"], []).append(found["requirement"])
    return required, extras


# A requirement of one extra only, as metadata writes it: `pydantic-monty==1.7.0 ; extra ==
# 'interpreter'`.
_OF_EXTRA = re.compile(r"(?P<requirement>[^;]+?)\s*;\s*extra\s*==\s*['\"](?P<extra>[\w.-]+)['\"]")


def server_sdk(data_dir: Path) -> Path:
    """The SDK's folder to build apps against: `CLIQUET_SDK_PATH`, the checkout's, or else the
    installed SDK written into `data_dir / "sdk"`, written again whenever it changed."""
    found = sdk_folder()
    if found is not None:
        return found
    folder = Path(data_dir).absolute() / "sdk"
    files = installed_sdk_files()
    with contextlib.suppress(OSError):
        if sdk_files(folder) == files:
            return folder
    # Written beside it, then swapped in: a folder is never seen half written.
    folder.parent.mkdir(parents=True, exist_ok=True)
    written = Path(tempfile.mkdtemp(prefix=".sdk-", dir=folder.parent))
    for name, content in files.items():
        (written / name).parent.mkdir(parents=True, exist_ok=True)
        (written / name).write_bytes(content)
    old = written.with_name(f"{written.name}-old")
    if folder.exists():
        folder.rename(old)
    written.rename(folder)
    shutil.rmtree(old, ignore_errors=True)
    return folder
