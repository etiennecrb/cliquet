import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from cliquet.scaffold import sdk_files
from cliquet_server import sdk as sdk_module
from cliquet_server.sdk import installed_sdk_files, server_sdk

from .server_helpers import APPS, SDK

REPO = SDK.parents[1]


def test_the_written_pyproject_agrees_with_the_sdk_s() -> None:
    # What installing the SDK from its folder reads: written from the installed metadata.
    written = installed_sdk_files()
    mine = tomllib.loads(written["pyproject.toml"].decode())
    theirs = tomllib.loads((SDK / "pyproject.toml").read_text())
    keys = (
        "name",
        "version",
        "requires-python",
        "dependencies",
        "optional-dependencies",
        "license",
    )
    for key in keys:
        assert mine["project"][key] == theirs["project"][key], key
    assert mine["build-system"] == theirs["build-system"]
    assert mine["tool"]["uv"]["build-backend"] == theirs["tool"]["uv"]["build-backend"]
    assert written["README.md"] == (SDK / "README.md").read_bytes()
    code = {name: content for name, content in sdk_files(SDK).items() if name.startswith("src/")}
    assert {name: content for name, content in written.items() if name.startswith("src/")} == code


def test_the_sdk_is_written_into_the_data_directory_without_a_folder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sdk_module, "sdk_folder", lambda: None)
    folder = server_sdk(tmp_path)
    assert folder == tmp_path / "sdk"
    assert sdk_files(folder) == installed_sdk_files()
    # Kept as it is while it is the same, and written again whole once it changed.
    kept = (folder / "src" / "cliquet" / "__init__.py").stat().st_ino
    assert server_sdk(tmp_path) == folder
    assert (folder / "src" / "cliquet" / "__init__.py").stat().st_ino == kept
    (folder / "src" / "cliquet" / "__init__.py").write_text("# changed\n")
    (folder / "src" / "cliquet" / "gone.py").write_text("")
    assert server_sdk(tmp_path) == folder
    assert sdk_files(folder) == installed_sdk_files()
    assert sorted(path.name for path in tmp_path.iterdir()) == ["sdk"]


def test_a_given_sdk_folder_wins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CLIQUET_SDK_PATH", str(tmp_path / "mine"))
    assert server_sdk(tmp_path / "data") == tmp_path / "mine"
    monkeypatch.delenv("CLIQUET_SDK_PATH")
    assert server_sdk(tmp_path / "data") == SDK
    assert not (tmp_path / "data").exists()


def _run(command: list[str], cwd: Path, env: dict[str, str]) -> str:
    done = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout


@pytest.mark.slow
@pytest.mark.sandbox
def test_a_server_installed_from_its_wheels_builds_an_app(tmp_path: Path) -> None:
    # The server and its SDK as `uvx` installs them from git: wheels, without a checkout.
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("CLIQUET_", "VIRTUAL_ENV", "UV_PROJECT"))
    }
    dist, venv, empty = tmp_path / "dist", tmp_path / "venv", tmp_path / "empty"
    empty.mkdir()
    _run(["uv", "build", "--all-packages", "--wheel", "-q", "-o", str(dist)], REPO, env)
    _run(["uv", "venv", "-q", "--python", sys.executable, str(venv)], empty, env)
    wheels = [str(path) for path in sorted(dist.glob("*.whl"))]
    _run(
        ["uv", "pip", "install", "-q", "--python", str(venv / "bin" / "python"), *wheels],
        empty,
        env,
    )
    data = tmp_path / "data"
    command = [str(venv / "bin" / "cliquet-server"), "import", str(APPS / "stock")]
    command += ["--owner", "etienne", "--email", "etienne@example.com"]
    out = _run(command, empty, {**env, "CLIQUET_DATA_DIR": str(data)})
    assert "/apps/etienne/stock" in out
    # Built against the SDK the server wrote, with the checkout's licence.
    assert (data / "sdk" / "LICENSE").read_bytes() == (SDK / "LICENSE").read_bytes()
    assert (data / "sdk" / "src" / "cliquet" / "__init__.py").is_file()
    # The builder reads its examples from the installed package: no checkout holds them.
    script = (
        "from cliquet_server.builder.core import EXAMPLES, Builder\n"
        "builder = Builder.__new__(Builder)\n"  # read_example needs no apps nor settings
        "for example in EXAMPLES:\n"
        "    assert 'tests/' in builder.read_example(example), example\n"
        "print(builder.read_example('meeting-rooms', 'app.py'))\n"
    )
    source = _run([str(venv / "bin" / "python"), "-c", script], empty, env)
    assert "App(" in source and "tool.uv.sources" not in source
