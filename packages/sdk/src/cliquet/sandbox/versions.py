"""The versions of apps the sandbox keeps: what names one, the wheels it needs, and its build.

A version is a folder with the app's code and an environment of its own, made once, offline, from
the wheels the server sent. It is built once `.ready.json` says so, with the app's manifest.
"""

import base64
import binascii
import hashlib
import json
import shutil
import stat
import subprocess
import sys
import threading
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from cliquet import scaffold
from cliquet.files import LOCK, MIGRATION, VERSION_KINDS, kind_of, versioned
from cliquet.limited import limit
from cliquet.manifest import sdk_source_problem
from cliquet.scaffold import ScaffoldError, set_sdk_source
from cliquet.store import write_atomically
from cliquet.wheels import UV_SECONDS, sha256_problem, wheel_name_problem

from .pool import WorkerPool
from .processes import FILE_SIZE_LIMIT, LAUNCHER_ENVIRONMENT, MEMORY_LIMIT, Refusal, Starter


def version_id(files: dict[str, bytes]) -> str:
    """The id of a version: a hash of its code, 16 hex characters."""
    digest = hashlib.sha256()
    for name in sorted(name for name in files if versioned(name)):
        content = files[name]
        digest.update(name.encode())
        digest.update(b"\0")
        digest.update(str(len(content)).encode())
        digest.update(b"\0")
        digest.update(content)
    return digest.hexdigest()[:16]


def bundle_of(folder: Path) -> dict[str, bytes]:
    """The files of the app in `folder` that make a version, by path."""
    root = Path(folder)
    # A version's files are at the top of the folder or in `tests/`: never deeper, or in data.
    found = [path for top in (root, root / "tests") if top.is_dir() for path in top.iterdir()]
    names = (path.relative_to(root).as_posix() for path in found if path.is_file())
    return {
        name: (root / name).read_bytes() for name in sorted(names) if kind_of(name) in VERSION_KINDS
    }


class WheelStore:
    """The wheels the server sent, by file name, each checked against its hash once."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self._checked: dict[str, str] = {}
        self._lock = threading.Lock()

    def has(self, name: str, digest: str) -> bool:
        """Whether the wheel is here, with that hash."""
        path = self.folder / name
        if not path.is_file():
            return False
        with self._lock:
            if self._checked.get(name) == digest:
                return True
        found = hashlib.sha256(path.read_bytes()).hexdigest()
        with self._lock:
            self._checked[name] = found
        return found == digest

    def put(self, name: str, digest: str, content: bytes) -> str | None:
        """Keep a wheel if it matches its hash. Returns why not, or None."""
        if hashlib.sha256(content).hexdigest() != digest:
            return f"{name} doesn't match its hash: it was not kept"
        write_atomically(self.folder / name, content)
        with self._lock:
            self._checked[name] = digest
        return None


def _wanted(body: dict[str, Any]) -> list[tuple[str, str]]:
    """The wheels a version needs, as (name, sha256). Raises `Refusal` for a list that isn't
    one."""
    listed = body.get("wheels")
    if not isinstance(listed, list):
        raise Refusal(422, "there is no wheels list: the server sends the wheels a version needs")
    wanted = []
    for item in listed:
        if not isinstance(item, dict):
            raise Refusal(422, 'each wheel is {"name": ..., "sha256": ...}')
        name, digest = str(item.get("name", "")), str(item.get("sha256", ""))
        problem = wheel_name_problem(name) or sha256_problem(digest)
        if problem is not None:
            raise Refusal(422, problem)
        wanted.append((name, digest))
    return wanted


@dataclass(frozen=True)
class Building:
    """What every build of a version takes: the SDK and its hash, the pool whose worker reads
    the manifest, and the wheels the server sent."""

    sdk: Path | None
    built_for: str
    pool: WorkerPool
    wheels: WheelStore


def put_version(
    building: Building,
    lock_for: Callable[[Path], threading.Lock],
    starter: Starter,
    folder: Path,
    body: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    """Build a version from its files and the wheels it needs, unless it was, and answer its
    manifest and its lock, the wheels it lacks, or its problems. Raises `Refusal` when it can't
    be built."""
    version = folder.name
    with lock_for(folder):
        files = body.get("files")
        if not isinstance(files, dict):
            raise Refusal(422, "there is no files mapping")
        bundle: dict[str, bytes] = {}
        for name, text in files.items():
            if not isinstance(name, str) or kind_of(name) not in VERSION_KINDS:
                raise Refusal(422, f"not a file of a version: {name}")
            bundle[name] = unbase64(name, text)
        if "app.py" not in bundle:
            raise Refusal(422, "there is no app.py")
        found = version_id(bundle)
        if found != version:
            raise Refusal(422, f"these files are version {found}, not {version}")
        return _build(building, starter, folder, bundle, body)


def unbase64(name: str, text: Any) -> bytes:
    """A file's content, which every request carries in base64."""
    try:
        return base64.b64decode(text, validate=True)
    except binascii.Error, ValueError, TypeError:
        raise Refusal(422, f"{name} is not base64") from None


def _build(
    building: Building,
    starter: Starter,
    folder: Path,
    bundle: dict[str, bytes],
    body: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    """Make the version in `folder` from its `bundle` and the wheels `body` lists, unless it was
    made from just these, and answer as `put_version` does."""
    sdk, wheels, pool = building.sdk, building.wheels, building.pool
    # An owner's own user reads the version, and can't write it: the sandbox writes all of it,
    # the bytecode a worker would otherwise leave beside the code included.
    shared = starter.runs_apart
    # The owner's folder, whose mode is the launcher's to set: what is below it is shared.
    shared_under = folder.parents[1] if shared else None
    folder.mkdir(parents=True, exist_ok=True)
    # A worker reads migrate.py afresh for each migration, so it is no part of the build.
    _replace(folder / MIGRATION, bundle.get(MIGRATION), shared_under)
    known = _ready(folder)
    try:
        wanted = _wanted(body)
    except Refusal:
        if known is None:
            raise
        # Without a wheels list, a version already built answers from its build, as it can.
        return _built(folder, known["manifest"])
    built_from = _built_from(bundle, wanted)
    if known is not None and known.get("built_from") == built_from:
        return _built(folder, known["manifest"])
    # Built by an older sandbox, from another lock, or its Python is gone: build it again,
    # beside the build that serves meanwhile, which goes only once the new one works.
    if sdk is None:
        # Without a local SDK, uv would look for it on a package index.
        raise Refusal(
            500, "this sandbox has no SDK folder to install apps against: set CLIQUET_SDK_PATH"
        )
    source = _installed_against(sdk, bundle["app.py"])
    # The same code as the build that serves, so these leave it as it was.
    for name, content in {**bundle, "app.py": source}.items():
        if name not in (MIGRATION, LOCK):
            _replace(folder / name, content, shared_under)
    missing = [name for name, digest in wanted if not wheels.has(name, digest)]
    if missing:
        return {"missing": missing}, 409
    env = folder / f".venv-{built_from[:16]}"
    serving = None if known is None else Path(known["python"]).parents[1]
    for old in [*folder.glob(".venv-*"), folder / ".venv"]:
        if old not in (env, serving):
            shutil.rmtree(old, ignore_errors=True)
    python = _environment(env, sdk, wheels.folder, [name for name, _ in wanted], shared)
    if shared:
        _compile(python, "-l", str(folder), str(folder / "tests"))
    answer = pool.request(folder, {"op": "manifest"}, python=python, starter=starter)
    if "error" in answer:
        pool.stop(folder)
        error = answer["error"]
        if error["kind"] != "app_error":
            raise Refusal(422, error["message"])
        problems = [f"{p['where']}: {p['message']}" for p in error["problems"]]
        return {"problems": problems}, 422
    manifest = answer["result"]
    # A lock left from an earlier put must not be answered as this build's.
    _replace(folder / LOCK, bundle.get(LOCK))
    ready = {
        "manifest": manifest,
        "python": python,
        "sdk": building.built_for,
        "built_from": built_from,
    }
    write_atomically(folder / ".ready.json", (json.dumps(ready) + "\n").encode())
    return _built(folder, manifest)


def _built(folder: Path, manifest: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """The answer to a version that is built: its manifest and its lock."""
    return {"manifest": manifest, "lock": _lock_text(folder)}, 200


def _installed_against(sdk: Path, code: bytes) -> bytes:
    """An app's code, with the SDK it installs set to the sandbox's own. Raises `Refusal` for
    code that installs another."""
    try:
        source = set_sdk_source(code.decode(), sdk)
    except ScaffoldError as error:
        raise Refusal(422, str(error)) from None
    problem = sdk_source_problem(source, sdk)
    if problem is not None:
        raise Refusal(422, problem)
    return source.encode()


def _built_from(bundle: dict[str, bytes], wanted: list[tuple[str, str]]) -> str:
    """A hash of the lock and the wheels a version was put with: what its environment holds.

    The version id hashes the code only, and the server may lock the same code again.
    """
    digest = hashlib.sha256()
    lock = bundle.get(LOCK, b"")
    digest.update(f"{len(lock)}\0".encode() + lock)
    for name, sha256 in sorted(wanted):
        digest.update(f"{name}\0{sha256}\0".encode())
    return digest.hexdigest()


def _replace(path: Path, content: bytes | None, shared_under: Path | None = None) -> None:
    """Write `path` whole, so a reader never sees half of it, or remove it when None. With
    `shared_under`, the owner's folder, another user than the sandbox's reads it, and the
    folders on the way to it below that one, which keeps its own mode."""
    if content is None:
        path.unlink(missing_ok=True)
    elif not path.is_file() or path.read_bytes() != content:
        write_atomically(path, content)
    if shared_under is not None and content is not None:
        path.chmod(0o644)
        # The app, the version and its tests, never the owner's folder, which only their
        # group may read.
        for below in path.relative_to(shared_under).parents[:-1]:
            (shared_under / below).chmod(0o755)


def _compile(python: str, *where: str, seconds: int = 60) -> None:
    """Write the bytecode of the code `where` names, compileall's arguments, with a version's
    own Python, which only reads it: nothing here runs it. Without its site either, so that
    no `.pth` file of the version's libraries runs as the sandbox's user. A file that doesn't
    compile is left to the worker, which says why."""
    with suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run(
            [python, "-I", "-S", "-m", "compileall", "-q", *where],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=seconds,
            env=LAUNCHER_ENVIRONMENT,
            preexec_fn=partial(limit, MEMORY_LIMIT, seconds, FILE_SIZE_LIMIT),
        )


def _environment(
    env: Path, sdk: Path, wheels: Path, names: list[str], compiled: bool = False
) -> str:
    """Make a version's environment in `env` from the wheels the server sent, offline, with its
    libraries' bytecode when `compiled`, and return its Python. Raises `Refusal` when it can't
    be made. Nothing here reaches a package index."""
    shutil.rmtree(env, ignore_errors=True)
    command = ["uv", "venv", "--quiet", "--offline", "--python", sys.executable, str(env)]
    _run_uv(command, "make the app's environment")
    python = env / "bin" / "python"
    command = ["uv", "pip", "install", "--quiet", "--offline", "--no-index", "--no-deps"]
    command += ["--find-links", str(wheels), "--python", str(python)]
    command += [str(wheels / name) for name in names]
    command += ["--editable", str(sdk)]
    _run_uv(command, "install the app's libraries")
    if compiled:
        # Not with uv's --compile-bytecode, which runs this Python with its site, and so the
        # `.pth` files of the libraries, as the sandbox's user.
        _compile(str(python), str(env), seconds=300)
        # Read by the owner's own user, which must find nothing there to write: uv leaves a
        # lock file that every user may write.
        for path in env.rglob("*"):
            mode = path.lstat().st_mode
            if mode & 0o022 and not stat.S_ISLNK(mode):
                path.chmod(stat.S_IMODE(mode) & ~0o022)
    return str(python)


def _run_uv(command: list[str], what: str) -> None:
    """Run uv to do `what`. Raises `Refusal`, which says why it couldn't."""
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=UV_SECONDS)
    except subprocess.TimeoutExpired:
        raise Refusal(422, f"uv can't {what}: it took more than {UV_SECONDS} seconds") from None
    if done.returncode != 0:
        raise Refusal(422, f"uv can't {what}: {done.stderr.strip()}")


def sdk_id(sdk: Path | None) -> str:
    """A hash of the SDK's code: what a version's environment and manifest were made with."""
    return "" if sdk is None else scaffold.sdk_code_hash(sdk)


def forget_builds(builds: Iterable[Path], built_for: str) -> None:
    """Forget the versions built with another SDK, each by its `.ready.json` in `builds`, so
    the server puts them again.

    The SDK changes in place: a version built with the old one has the old SDK's
    dependencies, and the manifest the old SDK read.
    """
    for ready in builds:
        try:
            found = json.loads(ready.read_text())
        except OSError, ValueError:
            found = None
        if not isinstance(found, dict) or found.get("sdk") != built_for:
            ready.unlink(missing_ok=True)


def _ready(folder: Path) -> dict[str, Any] | None:
    """What `.ready.json` says of a built version: its manifest and Python, or None."""
    try:
        ready = json.loads((folder / ".ready.json").read_text())
    except OSError, ValueError:
        return None
    if not isinstance(ready, dict) or not isinstance(ready.get("python"), str):
        return None
    return ready if Path(ready["python"]).is_file() else None


def built_version(folder: Path) -> dict[str, Any]:
    """What `.ready.json` says of a version, refused as unknown when it isn't built here."""
    ready = _ready(folder)
    if ready is None:
        raise Refusal(404, "unknown version")
    return ready


def _lock_text(folder: Path) -> str:
    path = folder / LOCK
    return base64.b64encode(path.read_bytes()).decode() if path.is_file() else ""
