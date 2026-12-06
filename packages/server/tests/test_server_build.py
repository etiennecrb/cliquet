"""The build that `/healthz` and `--version` name: the git commit of an install from git, or a
hash of the code, and when the code was written."""

import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from cliquet_server import build
from cliquet_server.build import read_build, this_build

COMMIT = "ed222ff0d477cbcf029f9ecd0e3d112028244df4"


@pytest.fixture(autouse=True)
def fresh() -> Iterator[None]:
    """Read the build again in each test, and once more after it, as the process would."""
    this_build.cache_clear()
    yield
    this_build.cache_clear()


class Installed:
    """An install's metadata, with `direct_url.json` as uv writes it."""

    def __init__(self, direct_url: dict[str, object] | None) -> None:
        self.direct_url = direct_url

    def read_text(self, name: str) -> str | None:
        assert name == "direct_url.json"
        return None if self.direct_url is None else json.dumps(self.direct_url)


def installed(monkeypatch: pytest.MonkeyPatch, direct_url: dict[str, object] | None) -> None:
    """Have the server's install record `direct_url`."""
    monkeypatch.setattr(build, "distribution", lambda name: Installed(direct_url))


def test_an_install_from_git_is_its_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    # As `uvx --from git+…` records it.
    installed(
        monkeypatch,
        {
            "url": "https://github.com/etiennecrb/cliquet",
            "vcs_info": {"vcs": "git", "commit_id": COMMIT},
            "subdirectory": "packages/server",
        },
    )
    assert this_build().id == COMMIT[:12]


@pytest.mark.parametrize(
    "direct_url",
    [{"url": "file:///home/sam/cliquet/packages/server", "dir_info": {"editable": True}}, None],
)
def test_any_other_install_is_a_hash_of_its_code(
    monkeypatch: pytest.MonkeyPatch, direct_url: dict[str, object] | None
) -> None:
    installed(monkeypatch, direct_url)
    found = this_build()
    assert found.id != COMMIT[:12] and len(found.id) == 12
    assert int(found.id, 16) >= 0
    # Once per process.
    assert this_build() is found


def _package(root: Path, files: dict[str, str]) -> Path:
    """A package folder with `files`, by path."""
    for name, content in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(content)
    return root


def test_the_hash_follows_the_code_and_only_the_code(tmp_path: Path) -> None:
    server = _package(tmp_path / "one" / "cliquet_server", {"app.py": "a = 1\n"})
    sdk = _package(tmp_path / "one" / "cliquet", {"__init__.py": "", "sub/x.py": "x = 1\n"})
    first = read_build((server, sdk), None).id
    # The same code elsewhere is the same build.
    copy = _package(tmp_path / "two" / "cliquet_server", {"app.py": "a = 1\n"})
    copied = _package(tmp_path / "two" / "cliquet", {"__init__.py": "", "sub/x.py": "x = 1\n"})
    assert read_build((copy, copied), None).id == first
    # Compiled files and other files aren't the code.
    _package(server, {"__pycache__/app.cpython-314.pyc": "compiled", "page.html": "<p>"})
    assert read_build((server, sdk), None).id == first
    # Any `.py` file of either package is.
    (sdk / "sub" / "x.py").write_text("x = 2\n")
    assert read_build((server, sdk), None).id != first
    # With a commit, the build is the commit's, whatever the code.
    assert read_build((server, sdk), COMMIT).id == COMMIT[:12]


def test_a_build_was_written_when_its_newest_code_was(tmp_path: Path) -> None:
    server = _package(tmp_path / "cliquet_server", {"app.py": "", "cli.py": ""})
    sdk = _package(tmp_path / "cliquet", {"__init__.py": ""})
    newest = datetime(2026, 12, 1, 9, 30, 15, tzinfo=UTC)
    for path, at in [
        (server / "app.py", datetime(2026, 11, 2, tzinfo=UTC)),
        (server / "cli.py", newest),
        (sdk / "__init__.py", datetime(2026, 11, 30, tzinfo=UTC)),
    ]:
        os.utime(path, (at.timestamp(), at.timestamp() + 0.7))
    # A compiled file written later, as Python writes one on import, doesn't count.
    _package(server, {"__pycache__/app.cpython-314.pyc": "compiled"})
    assert read_build((server, sdk), None).built_at == newest
    assert read_build((server, sdk), COMMIT).built_at == newest


def test_a_folder_without_code_is_a_build_too(tmp_path: Path) -> None:
    empty = read_build((tmp_path,), None)
    assert empty.built_at == datetime.fromtimestamp(0, UTC) and len(empty.id) == 12
