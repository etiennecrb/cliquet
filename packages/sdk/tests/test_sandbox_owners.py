"""What the sandbox's protocol says of owners: their ID, their shard, their removal and
their share of the warm workers. `test_sandbox_walls.py` checks the walls themselves, as root.
"""

import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

import anyio.to_thread
import pytest
from conftest import LIMITS_APP, needs_prlimit, query, wait_until
from starlette.testclient import TestClient

from cliquet import sandbox, scaffold
from cliquet.limited import CAN_LIMIT_MEMORY
from cliquet.sandbox import (
    OWNER_ID_HEADER,
    SHARD_HEADER,
    Launched,
    Started,
    Starter,
    WorkerPool,
    create_sandbox,
    runs,
)
from cliquet.sandbox.owners import Owners
from cliquet.sandbox.processes import DIRECT, FILE_SIZE_LIMIT, STOP_SECONDS, Refusal, run_limited
from cliquet.sandbox.versions import sdk_id

VERSION = "a" * 16
RUN = f"/versions/{VERSION}/run"


def stand_in(tmp_path: Path, fails: bool = False) -> list[str]:
    """A launcher's verbs with no wall behind them, for a machine where nobody is root: it
    keeps each owner's folder by ID, and runs a start's command as it is."""
    script = tmp_path / "stand-in"
    base = tmp_path / "launched"
    script.write_text(
        f"""#!/bin/bash
base={base}
echo "$1 $2" >> "$base.asked"
if [ -e "$base.fails" ]; then echo "no such user: cliquet" >&2; exit 1; fi
case $1 in
open) mkdir -p "$base/apps/$2" && echo "$base/apps/$2" ;;
remove) rm -rf "$base/apps/$2" ;;
enter)
	shift 2
	"$@" <&0 &
	child=$!
	trap 'kill -KILL "$child"' TERM
	wait "$child" 2>/dev/null
	status=$?
	if kill -0 "$child" 2>/dev/null; then
		wait "$child" 2>/dev/null
		status=$?
	fi
	exit "$status"
	;;
esac
"""
    )
    script.chmod(0o755)
    if fails:
        Path(f"{base}.fails").touch()
    return [str(script)]


def asked(tmp_path: Path) -> list[str]:
    """What the stand-in launcher was asked, a line per call: the verb and the ID."""
    return (tmp_path / "launched.asked").read_text().splitlines()


def test_a_sandbox_without_a_launcher_ignores_the_owner_s_id(tmp_path: Path) -> None:
    with TestClient(create_sandbox(tmp_path / "root")) as client:
        for sent in ({}, {OWNER_ID_HEADER: "7"}, {OWNER_ID_HEADER: "not an id"}):
            answer = client.post(f"/apps/sam/stock{RUN}", json={}, headers=sent)
            assert (answer.status_code, answer.json()) == (404, {"error": "unknown version"})
        assert "launcher" not in client.get("/health").json()
    assert not (tmp_path / "root" / "apps").exists()


def test_a_sandbox_with_a_launcher_needs_the_owner_s_id(tmp_path: Path) -> None:
    launcher = stand_in(tmp_path)
    with TestClient(create_sandbox(tmp_path / "root", launcher=launcher)) as client:
        assert client.get("/health").json()["launcher"] is True
        for sent in ({}, {OWNER_ID_HEADER: "sam"}, {OWNER_ID_HEADER: "07"}, {OWNER_ID_HEADER: ""}):
            for refused in (
                client.post(f"/apps/sam/stock{RUN}", json={}, headers=sent),
                client.put(f"/apps/sam/stock/versions/{VERSION}", json={}, headers=sent),
                client.delete("/apps/sam/stock", headers=sent),
                client.delete("/owners/sam", headers=sent),
            ):
                # A 400, which the server reads as the sandbox's failure, not the app's.
                assert refused.status_code == 400, refused.text
                assert "needs" in refused.json()["error"]
                assert "numeric ID in the x-sandbox-owner-id header" in refused.json()["error"]
        assert not (tmp_path / "launched.asked").exists(), "the launcher was asked all the same"
        # A name that is no login or app is refused first, as ever.
        assert client.post(f"/apps/Sam/stock{RUN}", json={}).status_code == 404


def test_an_owner_s_folder_is_kept_by_id_and_belongs_to_one_login(tmp_path: Path) -> None:
    launcher = stand_in(tmp_path)
    sam, eve = {OWNER_ID_HEADER: "7"}, {OWNER_ID_HEADER: "8"}
    with TestClient(create_sandbox(tmp_path / "root", launcher=launcher)) as client:
        first = client.post(f"/apps/sam/stock{RUN}", json={}, headers=sam)
        assert (first.status_code, first.json()) == (404, {"error": "unknown version"})
        folder = tmp_path / "launched" / "apps" / "7"
        assert (folder / ".owner").read_text() == "sam\n"
        assert not (tmp_path / "root" / "apps").exists(), "the versions are kept by ID"
        # Another login with sam's ID would run on sam's versions, as sam's user.
        for mixed_up in (
            client.post(f"/apps/eve/stock{RUN}", json={}, headers=sam),
            client.put(f"/apps/eve/stock/versions/{VERSION}", json={}, headers=sam),
            client.delete("/apps/eve/stock", headers=sam),
            client.delete("/owners/eve", headers=sam),
        ):
            assert mixed_up.status_code == 409, mixed_up.text
            error = mixed_up.json()["error"]
            assert "made owner 7's folder for the login sam, not eve" in error
            assert "send each owner's own ID" in error
        assert folder.is_dir()
        assert client.post(f"/apps/eve/stock{RUN}", json={}, headers=eve).status_code == 404
        assert client.post(f"/apps/sam/stock{RUN}", json={}, headers=sam).status_code == 404
    # The launcher made each owner once, and nothing for the requests it refused.
    assert asked(tmp_path) == ["open 7", "open 8"]
    # Another process of the sandbox finds whose folder it is.
    with TestClient(create_sandbox(tmp_path / "root", launcher=launcher)) as client:
        assert client.post(f"/apps/eve/stock{RUN}", json={}, headers=sam).status_code == 409
        assert client.post(f"/apps/sam/stock{RUN}", json={}, headers=sam).status_code == 404


def test_a_launcher_that_fails_says_what_to_check(tmp_path: Path) -> None:
    launcher = stand_in(tmp_path, fails=True)
    with TestClient(create_sandbox(tmp_path / "root", launcher=launcher)) as client:
        answer = client.post(f"/apps/sam/stock{RUN}", json={}, headers={OWNER_ID_HEADER: "7"})
    assert answer.status_code == 500
    assert answer.json()["error"] == (
        "the launcher failed to open owner 7: no such user: cliquet. Check on the sandbox's "
        "machine that the launcher is installed, that its setup ran, and that the sandbox's "
        "user may run it with sudo."
    )


def test_removing_an_owner_removes_their_versions_and_leaves_the_others(tmp_path: Path) -> None:
    root = tmp_path / "root"
    for login in ("sam", "eve"):
        (root / "apps" / login / "stock" / VERSION).mkdir(parents=True)
    with TestClient(create_sandbox(root)) as client:
        assert client.delete("/owners/Sam").status_code == 404
        removed = client.delete("/owners/sam", headers={OWNER_ID_HEADER: "ignored here"})
        assert (removed.status_code, removed.json()) == (200, {})
        assert client.delete("/owners/sam").status_code == 200, "removing twice is no error"
    assert sorted(path.name for path in (root / "apps").iterdir()) == ["eve"]


def test_removing_an_owner_goes_through_the_launcher(tmp_path: Path) -> None:
    launcher = stand_in(tmp_path)
    sam, eve = {OWNER_ID_HEADER: "7"}, {OWNER_ID_HEADER: "8"}
    with TestClient(create_sandbox(tmp_path / "root", launcher=launcher)) as client:
        for login, sent in (("sam", sam), ("eve", eve)):
            assert (
                client.post(f"/apps/{login}/stock{RUN}", json={}, headers=sent).status_code == 404
            )
        assert client.delete("/owners/sam", headers=sam).status_code == 200
        apps = tmp_path / "launched" / "apps"
        assert sorted(path.name for path in apps.iterdir()) == ["8"]
        assert asked(tmp_path) == ["open 7", "open 8", "remove 7"]
        # An owner the sandbox never saw is removed all the same: the server may ask twice.
        assert client.delete("/owners/zoe", headers={OWNER_ID_HEADER: "9"}).status_code == 200
        assert asked(tmp_path)[-2:] == ["open 9", "remove 9"]
        # The folder is gone, and with it the login it was made for.
        assert client.post(f"/apps/ann/stock{RUN}", json={}, headers=sam).status_code == 404
        assert (apps / "7" / ".owner").read_text() == "ann\n"


def test_a_request_that_found_an_owner_before_their_removal_starts_nothing(
    tmp_path: Path,
) -> None:
    owners = Owners(stand_in(tmp_path), "sdk")
    found = owners.of("7", "sam")
    pool = WorkerPool()
    owners.remove("7", "sam", pool)
    # Its start would have the launcher make their user and folder again.
    with pytest.raises(Refusal) as refused:
        found.starter.start([sys.executable, "-c", "pass"], memory=None, cpu=None)
    assert refused.value.status == 409
    assert refused.value.error == (
        "owner 7 was removed from this sandbox while the request waited, and nothing was "
        "started. Make the call again if the owner is still meant to be here."
    )
    with pytest.raises(Refusal):
        pool.request(tmp_path, {"op": "manifest"}, sys.executable, found.starter)
    assert asked(tmp_path) == ["open 7", "remove 7"]
    # A request that comes after the removal opens them again, and starts.
    again = owners.of("7", "sam")
    started = again.starter.start([sys.executable, "-c", "pass"], memory=None, cpu=None)
    assert started.code(30) == 0
    started.stop()
    assert asked(tmp_path) == ["open 7", "remove 7", "open 7", "enter 7"]


def test_writing_a_version_leaves_the_owner_s_folder_to_the_launcher(tmp_path: Path) -> None:
    # The launcher makes it for the owner's group alone to read: the versions below it are
    # for their user to read.
    owner = tmp_path / "7"
    owner.mkdir()
    owner.chmod(0o750)
    version = owner / "stock" / VERSION
    for name in ("app.py", "tests/test_stock.py"):
        sandbox.versions._replace(version / name, b"pass\n", owner)
    assert stat.S_IMODE(owner.stat().st_mode) == 0o750
    for folder in (owner / "stock", version, version / "tests"):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o755, folder
    for name in ("app.py", "tests/test_stock.py"):
        assert stat.S_IMODE((version / name).stat().st_mode) == 0o644, name


def test_a_sandbox_told_its_shard_refuses_a_request_for_another(tmp_path: Path) -> None:
    with TestClient(create_sandbox(tmp_path / "root", shard="shard-3")) as client:
        health = client.get("/health")
        assert health.status_code == 200 and health.json()["shard"] == "shard-3"
        for sent, said in (
            ({}, "names no shard in the x-sandbox-shard header"),
            ({SHARD_HEADER: "shard-4"}, "names shard shard-4"),
            ({SHARD_HEADER: "SHARD-3"}, "names shard SHARD-3"),
        ):
            for refused in (
                client.post(f"/apps/sam/stock{RUN}", json={}, headers=sent),
                client.put("/wheels/x-1-py3-none-any.whl", content=b"", headers=sent),
                client.delete("/owners/sam", headers=sent),
            ):
                assert refused.status_code == 421, refused.text
                assert refused.json()["error"] == (
                    f"this sandbox is shard shard-3, and the request {said}: nothing was done. "
                    "Send each owner's requests to the sandbox of the shard the owner was given."
                )
        right = client.post(f"/apps/sam/stock{RUN}", json={}, headers={SHARD_HEADER: "shard-3"})
        assert (right.status_code, right.json()) == (404, {"error": "unknown version"})
    with TestClient(create_sandbox(tmp_path / "other")) as client:
        # A sandbox told no shard takes every request, whatever shard it names.
        assert "shard" not in client.get("/health").json()
        named = client.post(f"/apps/sam/stock{RUN}", json={}, headers={SHARD_HEADER: "shard-4"})
        assert named.status_code == 404


def test_the_token_is_checked_before_the_shard(tmp_path: Path) -> None:
    with TestClient(create_sandbox(tmp_path / "root", token="secret", shard="shard-3")) as client:
        assert client.post(f"/apps/sam/stock{RUN}", json={}).status_code == 401
        known = client.post(f"/apps/sam/stock{RUN}", json={}, headers={"X-Sandbox-Token": "secret"})
        assert known.status_code == 421


class Recorded(Started):
    """A start that runs nothing: it is alive until stopped."""

    def __init__(self) -> None:
        self.stopped = False

    def alive(self) -> bool:
        """Whether it was not stopped yet."""
        return not self.stopped

    def stop(self) -> None:
        """Note the stop."""
        self.stopped = True


class Of(Starter):
    """Stands for the way one owner's code is started."""

    def __init__(self, owner: str | None) -> None:
        self.owner = owner


def pool_of_recorded_workers(monkeypatch: pytest.MonkeyPatch, **limits: int) -> WorkerPool:
    clock = iter(range(1, 10_000))

    def start(folder: Path, python: str, starter: Starter, cpu_seconds: int) -> Any:
        unused: Any = None  # nothing reads a recorded worker's pipes
        return sandbox.pool._Warm(
            folder, python, starter.owner, Recorded(), unused, unused, threading.Lock(), next(clock)
        )

    monkeypatch.setattr(sandbox.pool, "_start", start)
    return WorkerPool(**limits)


def warm(pool: WorkerPool) -> list[str]:
    return sorted(str(folder) for folder in pool._workers)


def stopped(worker: Any) -> None:
    """Wait until a worker the pool let go of is stopped, in the background."""
    wait_until(lambda: not worker.started.alive(), "the worker let go of was never stopped")


def test_an_owner_s_warm_workers_are_capped_and_their_least_used_goes_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = pool_of_recorded_workers(monkeypatch, limit=2, total=5)
    sam, eve = Of("7"), Of("8")
    first = pool._worker(Path("/sam/a"), "python", sam)
    pool._worker(Path("/sam/b"), "python", sam)
    pool._worker(Path("/eve/a"), "python", eve)
    # Sam's third stops sam's least recently used, and none of eve's.
    pool._worker(Path("/sam/c"), "python", sam)
    assert warm(pool) == ["/eve/a", "/sam/b", "/sam/c"]
    stopped(first)
    # A worker already warm is given again, and nothing stops.
    assert pool._worker(Path("/sam/b"), "python", sam).started.alive()
    assert warm(pool) == ["/eve/a", "/sam/b", "/sam/c"]


def test_calls_that_start_one_version_at_once_leave_no_worker_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two calls want the version's worker, and a third wants another build of the version as
    # soon as the first call has started its own.
    pool, folder, sam = pool_of_recorded_workers(monkeypatch), Path("/sam/a"), Of("7")
    start, came, beginning, made = sandbox.pool._start, [], [], []

    class Gate:
        """The version's gate, which says who came to it. The first to pass lets go of it only
        once the third call has let go of the worker it started."""

        def __init__(self) -> None:
            self.lock = threading.Lock()

        def __enter__(self) -> None:
            came.append(threading.current_thread())
            self.lock.acquire()

        def __exit__(self, *raised: object) -> None:
            wait_until(lambda: pool._workers.get(folder) is not made[0], "the third never came")
            self.lock.release()

    def slowly(folder: Path, python: str, starter: Starter, cpu_seconds: int) -> Any:
        beginning.append(python)
        if len(beginning) == 1:
            wait_until(lambda: len(came) == 2, "the second call never came to the gate")
        else:
            both = "neither the last call came to the gate, nor another start began"
            wait_until(lambda: len(came) > 2 or len(beginning) == 3, both)
        made.append(start(folder, python, starter, cpu_seconds))
        return made[-1]

    monkeypatch.setattr(sandbox.pool, "_start", slowly)
    monkeypatch.setitem(cast(Any, pool)._starting, folder, Gate())
    with ThreadPoolExecutor() as threads:
        calls = [threads.submit(pool._worker, folder, "old", sam) for _ in range(2)]
        wait_until(lambda: folder in pool._workers, "the first worker never started")
        calls.append(threads.submit(pool._worker, folder, "new", sam))
        for call in calls:
            call.result(timeout=30)
    pool.close()
    for worker in made:
        stopped(worker)


def test_the_sandbox_s_warm_workers_are_capped_over_all_owners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = pool_of_recorded_workers(monkeypatch, limit=2, total=3)
    oldest = pool._worker(Path("/sam/a"), "python", Of("7"))
    pool._worker(Path("/eve/a"), "python", Of("8"))
    pool._worker(Path("/eve/b"), "python", Of("8"))
    # The sandbox is full, and ann has none of her own to stop: the least recently used goes.
    pool._worker(Path("/ann/a"), "python", Of("9"))
    assert warm(pool) == ["/ann/a", "/eve/a", "/eve/b"]
    stopped(oldest)
    # Eve has her two: her own least recently used goes, whatever the others' age.
    pool._worker(Path("/eve/c"), "python", Of("8"))
    assert warm(pool) == ["/ann/a", "/eve/b", "/eve/c"]
    pool.stop_under(Path("/eve"))
    assert warm(pool) == ["/ann/a"]


def test_a_sandbox_without_a_launcher_caps_its_workers_as_it_always_did(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = pool_of_recorded_workers(monkeypatch)
    assert (pool.limit, pool.total) == (6, 40)
    for number in range(8):
        pool._worker(Path(f"/owner-{number}/app"), "python", DIRECT)
    # Six in all, whoever they belong to: one sandbox, one owner.
    assert warm(pool) == [f"/owner-{number}/app" for number in range(2, 8)]


def test_a_worker_let_go_of_stops_once_its_call_is_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Behind a launcher a stop takes a while: no other owner's call waits for it.
    pool = pool_of_recorded_workers(monkeypatch, limit=1, total=5, idle_seconds=60)
    busy = pool._worker(Path("/sam/a"), "python", Of("7"))
    idle = pool._worker(Path("/eve/a"), "python", Of("8"))
    with busy.lock:
        pool._worker(Path("/sam/b"), "python", Of("7"))
        assert warm(pool) == ["/eve/a", "/sam/b"], "a worker let go of still counts"
        assert busy.started.alive(), "a worker was stopped during its call"
        # One unused for longer than its idle time goes too, without a wait.
        now = time.monotonic()
        pool._workers[Path("/sam/b")].used = now
        idle.used = now - 120
        pool._expire()
        assert warm(pool) == ["/sam/b"]
        stopped(idle)
    stopped(busy)


@pytest.mark.parametrize("launched", [False, True], ids=["direct", "launched"])
def test_a_start_gets_its_limits_and_its_folder(tmp_path: Path, launched: bool) -> None:
    code = (
        "import json, os, resource, sys\n"
        "limits = ('AS', 'CPU', 'FSIZE', 'CORE')\n"
        "soft = [resource.getrlimit(getattr(resource, 'RLIMIT_' + one))[0] for one in limits]\n"
        "print(json.dumps([os.getcwd(), *soft, sys.stdin.read()]))"
    )
    starter = Launched(stand_in(tmp_path), "7") if launched else DIRECT
    ended, out, _ = run_limited(
        [sys.executable, "-c", code],
        tmp_path,
        30,
        sandbox.MEMORY_LIMIT,
        10_000,
        starter=starter,
        given=b"given",
    )
    assert ended == 0
    cwd, memory, cpu, file_size, core, given = json.loads(out)
    assert (cwd, cpu, file_size, core, given) == (
        str(tmp_path),
        30,
        FILE_SIZE_LIMIT,
        0,
        "given",
    )
    assert memory == sandbox.MEMORY_LIMIT or not CAN_LIMIT_MEMORY
    if launched:
        assert starter.owner == "7"
        assert asked(tmp_path) == ["enter 7"]


def test_an_owner_s_id_is_checked_before_anything_is_started(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="digits only"):
        Launched(stand_in(tmp_path), "7; id")


def test_a_start_through_a_launcher_is_stopped_whatever_it_does(tmp_path: Path) -> None:
    deaf = (
        "import signal, sys\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "print('ready', flush=True)\n"
        "while True:\n    pass\n"
    )
    started = Launched(stand_in(tmp_path), "7").start(
        [sys.executable, "-c", deaf], memory=None, cpu=None
    )
    assert started.process.stdout is not None
    assert started.process.stdout.readline() == b"ready\n"
    child = int(subprocess.check_output(["pgrep", "-P", str(started.process.pid)]).split()[0])
    asked_at = time.monotonic()
    started.stop()
    assert time.monotonic() - asked_at < STOP_SECONDS
    assert started.process.returncode is not None
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)


@pytest.mark.sandbox
@pytest.mark.slow
@needs_prlimit
def test_a_worker_behind_a_launcher_that_spins_is_reported_as_ever(tmp_path: Path) -> None:
    folder = tmp_path / "limits"
    folder.mkdir()
    (folder / "app.py").write_text(LIMITS_APP)
    asking = Launched(stand_in(tmp_path), "7")
    pool = WorkerPool(timeout=20, cpu_seconds=1)
    try:
        memory = pool.request(folder, query("memory_limit"), sys.executable, asking)["result"]
        assert memory == sandbox.MEMORY_LIMIT or not CAN_LIMIT_MEMORY
        started = time.monotonic()
        answer = pool.request(folder, query("spin"), sys.executable, asking)
        assert time.monotonic() - started < 10
        # The launcher's shell says 128 plus the signal's number: the sandbox reads it as ever.
        assert answer["error"] == {
            "kind": "failed",
            "message": "the call used more than 1 seconds of CPU, and was stopped",
        }
        assert len(pool._workers) == 0
    finally:
        pool.close()
    assert signal.SIGXCPU == 24


def test_the_sandbox_opens_no_file_a_preview_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A preview is app code. It once printed the paths of its pictures, which the sandbox
    # then read: as another user than the app's, it would have read them with its own rights.
    root = tmp_path / "root"
    folder = root / "apps" / "sam" / "stock" / VERSION
    folder.mkdir(parents=True)
    ready = {
        "manifest": {},
        "python": sys.executable,
        "sdk": sdk_id(scaffold.sdk_folder()),
    }
    (folder / ".ready.json").write_text(json.dumps(ready))
    secret = tmp_path / "till-768.png"
    secret.write_bytes(b"the sandbox's own")
    said = [f"{secret}\n".encode()]

    def run(command: list[str], *rest: Any) -> tuple[int, bytes, bytes]:
        return 0, said[0], b""

    monkeypatch.setattr(runs, "find_browser", lambda: None)
    monkeypatch.setattr(runs, "run_limited", run)
    with TestClient(create_sandbox(root)) as client:
        named = client.post(f"/apps/sam/stock/versions/{VERSION}/pictures", json={"files": {}})
        assert (named.status_code, named.json()) == (200, {"pictures": []})
        # Nor one named in the answer itself: a picture is the bytes the preview sent.
        said[0] = json.dumps({"pictures": [{"view": "till", "file": str(secret)}]}).encode()
        again = client.post(f"/apps/sam/stock/versions/{VERSION}/pictures", json={"files": {}})
        assert (again.status_code, again.json()) == (200, {"pictures": []})
        script = client.post(
            f"/apps/sam/stock/versions/{VERSION}/script",
            json={"files": {}, "view": "till", "steps": []},
        )
        assert (script.status_code, script.json()) == (
            422,
            {"error": "the preview wrote no result"},
        )
    assert not (root / "tmp").exists()


def a_built_version(root: Path) -> Path:
    """The folder of a version of sam's that the sandbox takes as built, though nothing was."""
    folder = root / "apps" / "sam" / "stock" / VERSION
    folder.mkdir(parents=True)
    ready = {"python": sys.executable, "sdk": sdk_id(scaffold.sdk_folder())}
    (folder / ".ready.json").write_text(json.dumps(ready))
    return folder


NO_FILES = "there is no files mapping"
NO_THEME = 'theme must be "light" or "dark"'


@pytest.mark.parametrize(
    ("route", "body", "problem"),
    [
        ("", {"wheels": 3}, NO_FILES),
        ("", {"files": {"a.exe": "!", "app.py": "!"}}, "not a file of a version: a.exe"),
        ("", {"files": {"app.py": "!"}}, "app.py is not base64"),
        ("", {"files": {"app.py": 3}}, "app.py is not base64"),
        ("", {"files": {}}, "there is no app.py"),
        ("/pictures", {"views": 3, "theme": "blue"}, NO_FILES),
        ("/pictures", {"files": {"a.txt": "!"}, "views": 3}, "a.txt is not base64"),
        ("/pictures", {"files": {}, "views": 3, "theme": "blue"}, "views must be a list or null"),
        ("/pictures", {"files": {}, "views": None, "theme": "blue"}, NO_THEME),
        ("/script", {"view": 3, "steps": 3, "theme": "blue"}, NO_FILES),
        ("/script", {"files": {"a.txt": 3}, "view": 3}, "a.txt is not base64"),
        ("/script", {"files": {}, "steps": 3, "theme": "blue"}, "there is no view"),
        ("/script", {"files": {}, "view": "till", "theme": "blue"}, "steps must be a list"),
        ("/script", {"files": {}, "view": "till", "steps": [], "theme": ["dark"]}, NO_THEME),
    ],
)
def test_the_first_thing_wrong_in_a_request_about_a_version_is_said(
    tmp_path: Path, route: str, body: dict[str, Any], problem: str
) -> None:
    a_built_version(tmp_path / "root")
    asked, unknown = (f"/apps/sam/stock/versions/{one}{route}" for one in (VERSION, "b" * 16))
    with TestClient(create_sandbox(tmp_path / "root")) as client:
        method = "POST" if route else "PUT"
        refused = client.request(method, asked, json=body)
        assert (refused.status_code, refused.json()) == (422, {"error": problem})
        if route:
            missing = client.post(unknown, json=body)
            assert (missing.status_code, missing.json()) == (404, {"error": "unknown version"})


def test_a_preview_is_told_what_the_request_asks_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = []

    def preview(*given: Any) -> tuple[int, str, str]:
        asked.append(given)
        return 1, "", "no picture"

    monkeypatch.setattr(runs, "_run_preview", preview)
    folder = a_built_version(tmp_path / "root")
    version = f"/apps/sam/stock/versions/{VERSION}"
    files = {"stock.csv": "", "days/a.json": "e30="}
    with TestClient(create_sandbox(tmp_path / "root")) as client:
        for route, body in (
            ("pictures", {"role": 7, "views": ["till", 8], "theme": "dark"}),
            ("pictures", {}),
            ("script", {"role": "staff", "view": "till", "steps": [{}], "width": 400}),
            ("script", {"view": "till", "steps": []}),
        ):
            answer = client.post(f"{version}/{route}", json={"files": files, **body})
            assert (answer.status_code, answer.json()) == (422, {"error": "no picture"})
    piped = [str(folder), "--piped", "--theme"]
    script = {"view": "till", "width": 400, "steps": [{}]}
    assert [given[1:5] for given in asked] == [
        (
            [*piped, "dark", "--role", "7", "--view", "till", "--view", "8"],
            folder,
            180,
            {"files": files},
        ),
        ([*piped, "light"], folder, 180, {"files": files}),
        ([*piped, "light", "--role", "staff"], folder, 120, {"files": files, "script": script}),
        (
            [*piped, "light"],
            folder,
            120,
            {"files": files, "script": {"view": "till", "width": 768, "steps": []}},
        ),
    ]
    assert {(given[0], given[5]) for given in asked} == {(sys.executable, DIRECT)}


def with_threads(client: TestClient, count: int) -> None:
    """Leave the sandbox this many of the 40 threads that do what its routes ask."""

    def leave() -> None:
        anyio.to_thread.current_default_thread_limiter().total_tokens = count

    assert client.portal is not None
    client.portal.call(leave)


def test_previews_hold_up_no_other_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    begun, go_on = [], threading.Event()

    def preview(*asked: Any) -> tuple[int, str, str]:
        begun.append(asked)
        assert go_on.wait(30)
        return 0, '{"pictures": []}', ""

    a_built_version(tmp_path / "root")
    monkeypatch.setattr(runs, "_run_preview", preview)
    pictures = f"/apps/sam/stock/versions/{VERSION}/pictures"
    app = create_sandbox(tmp_path / "root")
    with TestClient(app) as client, ThreadPoolExecutor(4) as threads:
        with_threads(client, 2)
        try:
            asked = [threads.submit(client.post, pictures, json={"files": {}}) for _ in range(3)]
            wait_until(lambda: len(begun) == 2, "no two previews began")
            assert threads.submit(client.delete, "/apps/sam/rooms").result(10).json() == {}
            # The third waits for its turn: each is a browser.
            assert len(begun) == 2
        finally:
            go_on.set()
        assert [one.result().json() for one in asked] == [{"pictures": []}] * 3


def test_health_answers_whatever_the_calls_take(tmp_path: Path) -> None:
    begun, go_on = threading.Event(), threading.Event()

    class Busy(WorkerPool):
        """A pool whose workers take their time to stop."""

        def stop_under(self, folder: Path) -> None:
            begun.set()
            assert go_on.wait(30)

    app = create_sandbox(tmp_path / "root", pool=Busy())
    with TestClient(app) as client, ThreadPoolExecutor(2) as threads:
        with_threads(client, 1)
        try:
            deleted = threads.submit(client.delete, "/apps/sam/stock")
            assert begun.wait(30)
            assert threads.submit(client.get, "/health").result(10).json()["ok"] is True
        finally:
            go_on.set()
        assert deleted.result().json() == {}


def test_pictures_too_large_to_answer_are_said_to_be(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A preview that answers more than the sandbox keeps, here 1,000 bytes: its pictures
    # would come back cut, and none would be found.
    root = tmp_path / "root"
    folder = root / "apps" / "sam" / "stock" / VERSION
    folder.mkdir(parents=True)
    pictures = [{"view": "till", "width": 768, "height": 900, "png": "A" * 2000}]
    preview = tmp_path / "preview"
    answer = json.dumps({"pictures": pictures})
    preview.write_text(f"#!{sys.executable} -IS\nimport sys\nsys.stdout.write({answer!r})\n")
    preview.chmod(0o755)
    ready = {"manifest": {}, "python": str(preview), "sdk": sdk_id(scaffold.sdk_folder())}
    (folder / ".ready.json").write_text(json.dumps(ready))
    monkeypatch.setattr(runs, "find_browser", lambda: None)
    monkeypatch.setattr(runs, "_PREVIEW_ANSWER", 1000)
    with TestClient(create_sandbox(root)) as client:
        for route, body in (
            ("pictures", {"files": {}}),
            ("script", {"files": {}, "view": "till", "steps": []}),
        ):
            answer = client.post(f"/apps/sam/stock/versions/{VERSION}/{route}", json=body)
            # A 500, which the server reads as the sandbox's failure, not the app's.
            assert (answer.status_code, answer.json()) == (
                500,
                {
                    "error": "the pictures were too large: more than 1,000 bytes in all, so "
                    "none was kept. Take pictures of fewer views at once, or of a shorter view."
                },
            )
        monkeypatch.setattr(runs, "_PREVIEW_ANSWER", 10_000)
        taken = client.post(f"/apps/sam/stock/versions/{VERSION}/pictures", json={"files": {}})
        assert taken.status_code == 200 and taken.json()["pictures"] == pictures
        # Nor is an answer read that would take far more memory than its text.
        monkeypatch.setattr("cliquet.limits.MAX_VALUES", 5)
        taken = client.post(f"/apps/sam/stock/versions/{VERSION}/pictures", json={"files": {}})
        assert taken.status_code == 500 and "too large" in taken.json()["error"]
