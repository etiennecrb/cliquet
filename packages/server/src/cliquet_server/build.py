"""Which build of the server this install is, which `/healthz` and `--version` name, and when
its code was written, which tells the bridge whether a server it finds is older."""

import hashlib
import json
from datetime import UTC, datetime
from functools import cache
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from typing import NamedTuple

import cliquet
import cliquet_server


class Build(NamedTuple):
    """A build: its id, and when its code was written, to the second."""

    id: str
    built_at: datetime


@cache
def this_build() -> Build:
    """This install's build, read once per process."""
    roots = (Path(cliquet_server.__file__).parent, Path(cliquet.__file__).parent)
    return read_build(roots, _commit())


def read_build(roots: tuple[Path, ...], commit: str | None) -> Build:
    """The build of the code in the package folders `roots`: the git commit it was installed
    from, if any, else a hash of its `.py` files. Either way, it was written when the newest of
    those files was: on an install, when uv unpacked it; in a checkout, the latest edit."""
    files = sorted(
        (path.relative_to(root.parent).as_posix(), path)
        for root in roots
        for path in root.rglob("*.py")
    )
    newest = max((path.stat().st_mtime for _, path in files), default=0)
    built_at = datetime.fromtimestamp(int(newest), UTC)
    if commit is not None:
        return Build(commit[:12], built_at)
    digest = hashlib.sha256()
    for name, path in files:
        content = path.read_bytes()
        digest.update(f"{name}\0{len(content)}\0".encode() + content)
    return Build(digest.hexdigest()[:12], built_at)


def _commit() -> str | None:
    """The git commit the server was installed from, as uv records it for an install from a
    git repository, such as `uvx --from git+…`: None for any other install."""
    try:
        text = distribution("cliquet-server").read_text("direct_url.json")
    except PackageNotFoundError:
        return None
    commit = json.loads(text or "{}").get("vcs_info", {}).get("commit_id")
    return commit if isinstance(commit, str) and commit else None
