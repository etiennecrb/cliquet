"""The limits the sandbox puts on each process that runs app code."""

import base64
import io
import os
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from conftest import (
    HEADER,
    LIMITS_APP,
    encoded,
    needs_browser,
    needs_prlimit,
    put_version,
    query,
    stock_data,
    stock_files,
    wait_until,
)
from starlette.testclient import TestClient

from cliquet import sandbox
from cliquet.limited import CAN_LIMIT_MEMORY
from cliquet.limits import MAX_DATA
from cliquet.sandbox import Direct, Started, WorkerPool, create_sandbox, version_id
from cliquet.sandbox.processes import run_limited

pytestmark = [pytest.mark.sandbox, pytest.mark.slow]

needs_memory_limit = pytest.mark.skipif(
    not CAN_LIMIT_MEMORY, reason="this platform can't lower a process's memory"
)
"""macOS refuses every memory limit: `setrlimit` raises ValueError for each of them."""

NOW = datetime(2026, 11, 13, 9, 0, tzinfo=ZoneInfo("Europe/Paris")).isoformat()
SAM = {"id": "sam", "role": None}


@pytest.fixture
def app_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "limits"
    folder.mkdir()
    (folder / "app.py").write_text(LIMITS_APP)
    return folder


def held_while(call: Any) -> tuple[Any, int]:
    """What `call()` answers, and the most memory Python allocated meanwhile, in bytes.

    Measured from now, so an earlier test that used more can't hide what this one holds.
    """
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        start = tracemalloc.get_traced_memory()[0]
        answer = call()
        return answer, tracemalloc.get_traced_memory()[1] - start
    finally:
        tracemalloc.stop()


def state_of(pid: int) -> str | None:
    """The state `ps` gives the process, `Z` for a zombie; None when it is gone."""
    if Path("/proc/self").exists():
        try:
            return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
        except FileNotFoundError:
            return None
    # macOS keeps no /proc, and `ps` is on both.
    found = subprocess.run(["ps", "-o", "state=", "-p", str(pid)], capture_output=True, text=True)
    return found.stdout.strip() or None


def is_gone(pid: int) -> bool:
    """Whether the process is gone: stopped, or a zombie, which only its parent can reap."""
    return state_of(pid) in (None, "Z", "X")


def test_a_worker_has_an_empty_environment(
    app_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLIQUET_SANDBOX_TOKEN", "the-sandbox-s-secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "a-cloud-key")
    pool = WorkerPool()
    try:
        answer = pool.request(app_folder, query("environment"), python=sys.executable)
    finally:
        pool.close()
    # macOS's CoreFoundation adds one of its own to every process it starts.
    names = [name for name in answer["result"] if name != "__CF_USER_TEXT_ENCODING"]
    assert names == ["HOME", "LANG", "PATH", "TMPDIR"]


@needs_memory_limit
def test_a_worker_that_eats_memory_is_stopped(app_folder: Path) -> None:
    pool = WorkerPool()
    try:
        answer = pool.request(app_folder, query("eat", megabytes=1500), python=sys.executable)
        assert answer["error"]["kind"] == "failed"
        assert "memory" in answer["error"]["message"]
        assert len(pool._workers) == 0
        again = pool.request(app_folder, query("eat", megabytes=10), python=sys.executable)
        assert again["result"] == 10 * 1024 * 1024
    finally:
        pool.close()


@needs_prlimit
def test_a_worker_that_spins_is_stopped(tmp_path: Path) -> None:
    files = {"app.py": LIMITS_APP.encode()}
    version = version_id(files)
    pool = WorkerPool(timeout=20, cpu_seconds=2)
    sandbox = create_sandbox(tmp_path / "root", pool=pool)
    answers: list[Any] = []
    with TestClient(sandbox) as client:
        assert put_version(client, "sam", "limits", files).status_code == 200
        started = time.monotonic()
        thread = threading.Thread(
            target=lambda: answers.append(
                client.post(f"/apps/sam/limits/versions/{version}/run", json=query("spin"))
            )
        )
        thread.start()
        healths = 0
        while thread.is_alive():
            assert client.get("/health").status_code == 200
            healths += 1
            thread.join(timeout=0.2)
        elapsed = time.monotonic() - started
    assert healths > 1
    assert elapsed < 10
    error = answers[0].json()["error"]
    assert error["kind"] == "failed"
    assert "CPU" in error["message"]


def test_a_worker_s_children_die_with_it(app_folder: Path) -> None:
    pool = WorkerPool()
    try:
        pid = pool.request(app_folder, query("child"), python=sys.executable)["result"]
        assert not is_gone(pid)
        pool.stop(app_folder)
        wait_until(lambda: is_gone(pid), "the worker's child outlived it", 10)
    finally:
        pool.close()


def test_a_worker_that_died_leaves_nothing_once_another_answers(app_folder: Path) -> None:
    # As when the kernel kills it for the memory of the whole machine, between two calls.
    pool = WorkerPool()
    try:
        child = pool.request(app_folder, query("child"), python=sys.executable)["result"]
        (warm,) = pool._workers.values()
        died, scratch = warm.started, warm.started._tmp
        assert scratch is not None and scratch.is_dir()
        died.process.kill()
        wait_until(lambda: not died.alive(), "the worker outlived a kill")
        again = pool.request(app_folder, query("environment"), python=sys.executable)
        assert "PATH" in again["result"]
        wait_until(lambda: not scratch.exists(), "a dead worker's folder was left", 10)
        wait_until(lambda: is_gone(child), "a dead worker's child outlived it", 10)
        assert died.process.returncode is not None, "a dead worker was never reaped"
    finally:
        pool.close()


def test_a_worker_is_stopped_whatever_its_app_left_behind(app_folder: Path) -> None:
    # A process in a session of its own outlives the worker, and holds its outputs open.
    pool = WorkerPool()
    left = pool.request(app_folder, query("child", apart=True), python=sys.executable)["result"]
    closing = threading.Thread(target=pool.close, daemon=True)
    try:
        closing.start()
        closing.join(10)
        assert not closing.is_alive(), "the stop waits for a process it can't stop"
    finally:
        os.kill(left, signal.SIGKILL)
        closing.join(10)


def test_a_worker_that_doesn_t_read_its_request_is_stopped_in_time(app_folder: Path) -> None:
    # A pipe holds 64 KB: the rest of a larger request waits for the worker to read it.
    (app_folder / "app.py").write_text(HEADER + "import time\n\ntime.sleep(20)\n")
    request = {**query("environment"), "files": encoded({"notes.txt": b"x" * 200_000})}
    pool = WorkerPool(timeout=1)
    try:
        answer = pool.request(app_folder, request, python=sys.executable)
    finally:
        pool.close()
    assert answer["error"]["message"] == "the call took more than 1 seconds"


def test_a_command_that_doesn_t_read_what_it_is_given_is_stopped_in_time(tmp_path: Path) -> None:
    # Nor does a process that got away, which holds the other end of the pipe too.
    left = tmp_path / "left"
    code = (
        "import subprocess, time\n"
        "nowhere = {'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL}\n"
        "left = subprocess.Popen(['sleep', '300'], start_new_session=True, **nowhere)\n"
        "open('left', 'w').write(str(left.pid))\n"
        "time.sleep(300)"
    )

    class OnceLeft(Direct):
        def start(self, command: list[str], **limits: Any) -> Started:
            started = super().start(command, **limits)
            wait_until(lambda: left.is_file() and left.read_text() != "", "nothing was left")
            return started

    command, given = [sys.executable, "-c", code], b"x" * 200_000
    with ThreadPoolExecutor() as threads:
        running = threads.submit(
            run_limited, command, tmp_path, 1, None, 100, starter=OnceLeft(), given=given
        )
        try:
            ended, _, _ = running.result(timeout=40)
        finally:
            os.kill(int(left.read_text()), signal.SIGKILL)
    assert ended is None


class ReadLate(Direct):
    """Starts a process whose standard error nobody gets to read before the process is stopped,
    as when the thread that reads it is held up."""

    def start(self, command: list[str], **limits: Any) -> Started:
        """Start `command`, with what it writes held back."""
        started = super().start(command, **limits)
        stop, stopped = started.stop, threading.Event()

        class Late(io.BufferedReader):
            def read1(self, size: int = -1, /) -> bytes:
                assert stopped.wait(30)
                return super().read1(size)

        def stop_then_read() -> None:
            stop()
            stopped.set()

        started.process.stderr = Late(cast(Any, started.process.stderr).detach())
        cast(Any, started).stop = stop_then_read
        return started


def test_a_process_that_can_t_start_leaves_no_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with pytest.raises(ValueError, match="null"):
        Direct().start([sys.executable, "a view\0"], memory=None, cpu=None)
    assert list(tmp_path.iterdir()) == []


def test_the_end_of_what_a_process_wrote_is_kept_however_late_it_is_read(tmp_path: Path) -> None:
    command = ["/bin/sh", "-c", "head -c 60000 /dev/zero >&2"]
    code, _, err = run_limited(command, tmp_path, 30, None, 1 << 20, starter=ReadLate())
    assert (code, len(err)) == (0, 60000)


def test_a_worker_that_stopped_says_its_last_prints_however_late_they_are_read(
    app_folder: Path,
) -> None:
    (app_folder / "app.py").write_text(HEADER + 'raise RuntimeError("no such luck")\n')
    pool = WorkerPool()
    try:
        answer = pool.request(app_folder, query("child"), sys.executable, ReadLate())
    finally:
        pool.close()
    message = answer["error"]["message"]
    assert message.startswith("the worker stopped during the call, with code 1. Its last prints: ")
    assert message.endswith("RuntimeError: no such luck\n")


@pytest.mark.parametrize(
    ("source", "why"),
    [('raise RuntimeError("no such luck")\n', "no such luck"), ("", "define exactly one App")],
    ids=["it crashes", "it has no app"],
)
def test_why_an_app_can_t_load_is_told_however_large_its_data_is(
    app_folder: Path, source: str, why: str
) -> None:
    (app_folder / "app.py").write_text(HEADER + source)
    pool, told = WorkerPool(), []
    try:
        # A pipe holds 64 KB: the worker ends before it reads the whole of a larger request.
        for size in (10, 200_000):
            request = {**query("environment"), "files": encoded({"notes.txt": b"x" * size})}
            told.append(pool.request(app_folder, request, python=sys.executable)["error"])
    finally:
        pool.close()
    assert why in str(told[0])
    assert told[1] == told[0]


@pytest.mark.parametrize(
    "line", ["9" * 5000, "[" * 200_000], ids=["a number too long", "lists too deep"]
)
def test_a_line_that_can_t_be_read_is_no_answer(app_folder: Path, line: str) -> None:
    # Only a hostile app finds the worker's own pipe, and writes there.
    (app_folder / "app.py").write_text(
        f"{HEADER}import os\n\n"
        "for pipe in range(3, 10):\n"
        "    try:\n"
        f"        os.write(pipe, b'{line[0]}' * {len(line)} + b'\\n')\n"
        "    except OSError:\n"
        "        pass\n"
    )
    pool = WorkerPool()
    try:
        answer = pool.request(app_folder, query("environment"), python=sys.executable)
    finally:
        pool.close()
    assert answer == {"error": {"kind": "failed", "message": "the worker stopped"}}


def test_a_large_answer_is_refused(app_folder: Path) -> None:
    pool = WorkerPool()
    try:
        assert pool.request(app_folder, query("large", megabytes=1), python=sys.executable)
        answer, grown = held_while(
            lambda: pool.request(app_folder, query("large", megabytes=64), python=sys.executable)
        )
        assert answer["error"]["kind"] == "failed"
        assert "too large" in answer["error"]["message"]
        assert grown < 60 * 1024 * 1024
        assert len(pool._workers) == 0
    finally:
        pool.close()


def test_an_answer_of_too_many_values_is_refused_before_it_is_read(app_folder: Path) -> None:
    pool = WorkerPool()
    try:
        assert pool.request(app_folder, query("many", values=3), python=sys.executable) == {
            "result": [[], [], []]
        }
        answer, grown = held_while(
            lambda: pool.request(app_folder, query("many", values=3_000_000), sys.executable)
        )
    finally:
        pool.close()
    assert answer["error"] == {
        "kind": "failed",
        "message": "the answer was too large: more than 2,000,000 values. Return less, or "
        "split the call.",
    }
    assert grown < 60 * 1024 * 1024


def test_answers_to_no_request_are_not_kept(app_folder: Path, tmp_path: Path) -> None:
    # A worker that answers its first request, then writes 100 lines of 1 MB that nobody reads.
    worker = tmp_path / "worker"
    worker.write_text(
        f"#!{sys.executable} -IS\nimport json, sys\n"
        'print(json.dumps({"id": json.loads(input())["id"], "result": "done"}), flush=True)\n'
        "for _ in range(100):\n    print('x' * (1 << 20))\n"
    )
    worker.chmod(0o755)
    pool = WorkerPool()
    try:

        def asked() -> Any:
            answer = pool.request(app_folder, query("size"), python=str(worker))
            (warm,) = pool._workers.values()
            wait_until(lambda: not warm.started.alive(), "the worker still writes")
            return answer

        answer, grown = held_while(asked)
    finally:
        pool.close()
    assert answer == {"result": "done"}
    assert grown < 16 * 1024 * 1024


def test_a_worker_s_prints_are_bounded(app_folder: Path, capfd: pytest.CaptureFixture[str]) -> None:
    pool = WorkerPool()
    try:
        assert pool.request(app_folder, query("shout", megabytes=1), python=sys.executable)
        answer, grown = held_while(
            lambda: pool.request(app_folder, query("shout", megabytes=100), python=sys.executable)
        )
        assert answer["result"] == "done"
        assert grown < 32 * 1024 * 1024
        warm = next(iter(pool._workers.values()))
        assert 0 < len(warm.prints.kept()) <= 64 * 1024
    finally:
        pool.close()
    assert len(capfd.readouterr().err) < 64 * 1024


def test_a_large_file_is_refused(app_folder: Path) -> None:
    pool = WorkerPool()
    body = {
        "op": "call",
        "caller": SAM,
        "now": NOW,
        "name": "write_big",
        "arguments": {"megabytes": 100},
        "files": {"notes.txt": ""},
    }
    try:
        answer = pool.request(app_folder, body, python=sys.executable)
    finally:
        pool.close()
    assert answer["error"]["kind"] == "failed"
    assert "64 MB" in answer["error"]["message"]


def test_a_call_may_rewrite_as_much_data_as_a_draft_holds(app_folder: Path) -> None:
    # So a migration can rewrite all the data of an app just published: the change fits one
    # answer, and the worker's memory holds the data, its base64 and the answer at once.
    megabytes = MAX_DATA >> 20
    assert megabytes << 20 == MAX_DATA
    pool = WorkerPool()
    body = {
        "op": "call",
        "caller": SAM,
        "now": NOW,
        "name": "write_big",
        "arguments": {"megabytes": megabytes},
        "files": {"notes.txt": base64.b64encode(b"y" * MAX_DATA).decode()},
    }
    try:
        answer = pool.request(app_folder, body, python=sys.executable)
    finally:
        pool.close()
    assert "error" not in answer, answer["error"]
    assert base64.b64decode(answer["changes"]["notes.txt"]) == b"z" * MAX_DATA


def test_a_ready_version_starts_without_uv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = stock_files()
    version = version_id(files)
    sandbox = create_sandbox(tmp_path / "root")
    data = encoded(stock_data())
    body = {**query("stock"), "caller": {"id": "sam", "role": "owner"}, "files": data}
    with TestClient(sandbox) as client:
        put = put_version(client, "sam", "stock", files)
        assert put.status_code == 200, put.text
        sandbox.state.pool.close()
        uv = shutil.which("uv")
        assert uv is not None
        without = os.pathsep.join(
            part
            for part in os.environ["PATH"].split(os.pathsep)
            if part and not (Path(part) / "uv").exists()
        )
        monkeypatch.setenv("PATH", without)
        assert shutil.which("uv") is None
        answer = client.post(f"/apps/sam/stock/versions/{version}/run", json=body)
    assert answer.status_code == 200
    assert len(answer.json()["result"]) == 5


@pytest.mark.browser
@needs_browser
def test_tests_and_pictures_still_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLIQUET_SANDBOX_TOKEN", "the-sandbox-s-secret")
    files = stock_files()
    version = version_id(files)
    data = encoded(stock_data())
    root = tmp_path / "root"
    with TestClient(create_sandbox(root)) as client:
        put = put_version(client, "sam", "stock", files)
        assert put.status_code == 200, put.text
        tested = client.post(f"/apps/sam/stock/versions/{version}/test", json={"only": None})
        pictures = client.post(
            f"/apps/sam/stock/versions/{version}/pictures",
            json={"role": "staff", "files": data, "views": ["till"]},
        )
    assert tested.status_code == 200
    assert tested.json()["passed"] is True, tested.json()["output"]
    assert pictures.status_code == 200, pictures.text
    assert [picture["view"] for picture in pictures.json()["pictures"]] == ["till", "till"]
    # The pictures came back on the preview's pipe: the sandbox keeps no folder for them.
    assert not (root / "tmp").exists()


@needs_prlimit
def test_a_worker_has_a_cpu_limit(app_folder: Path) -> None:
    pool = WorkerPool()
    try:
        limited = pool.request(app_folder, query("cpu_limit"), python=sys.executable)
    finally:
        pool.close()
    assert limited["result"] > 0


@needs_prlimit
def test_a_worker_allows_itself_each_call_s_cpu(app_folder: Path) -> None:
    # The worker raises its own limit before each call: the sandbox needs no right over it.
    pool = WorkerPool(cpu_seconds=7)
    try:
        first = pool.request(app_folder, query("cpu_limit"), python=sys.executable)
        again = pool.request(app_folder, query("cpu_limit"), python=sys.executable)
    finally:
        pool.close()
    # Seven seconds more than the CPU it had used: about one second, to load the app.
    assert 7 <= first["result"] <= again["result"] < 20


def test_a_worker_without_prlimit_has_no_cpu_limit(
    app_folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without prlimit, the limit couldn't be raised before each call: the worker gets none.
    monkeypatch.delattr(resource, "prlimit", raising=False)
    pool = WorkerPool()
    try:
        free = pool.request(app_folder, query("cpu_limit"), python=sys.executable)
    finally:
        pool.close()
    assert free["result"] == resource.RLIM_INFINITY


def test_a_worker_that_crashes_is_not_asked_again(app_folder: Path, tmp_path: Path) -> None:
    notes = tmp_path / "notes.txt"
    pool = WorkerPool()
    try:
        answer = pool.request(app_folder, query("crash", path=str(notes)), python=sys.executable)
    finally:
        pool.close()
    assert answer["error"]["kind"] == "failed"
    assert "memory" in answer["error"]["message"]
    assert notes.read_text() == "called\n"


def test_a_process_is_reaped_only_after_its_group_is_killed() -> None:
    process = subprocess.Popen(["true"], start_new_session=True)
    assert sandbox.processes._wait_unreaped(process, 10) == 0
    # Still a zombie: its id, and so its group's, can't be given to another process yet.
    assert state_of(process.pid) == "Z"
    sandbox.processes._terminate(process)
    assert process.returncode == 0
    assert is_gone(process.pid)


def test_a_migration_too_large_to_send_back_says_what_to_do(app_folder: Path) -> None:
    (app_folder / "migrate.py").write_text(
        "from pathlib import Path\n\n\n"
        "def migrate() -> None:\n"
        '    """Write more than one answer carries back."""\n'
        '    Path("notes.txt").write_bytes(b"z" * (30 * 1024 * 1024))\n'
    )
    pool = WorkerPool()
    try:
        answer = pool.request(
            app_folder, {"op": "migrate", "caller": SAM, "files": {}}, python=sys.executable
        )
    finally:
        pool.close()

    assert answer["error"]["kind"] == "failed"
    assert answer["error"]["message"] == (
        "the migration's answer was too large: one answer carries back at most 21 MB of "
        "changed data, and an app keeps no more. If the app holds more, migrate part of the "
        "files in this version, and the rest in the next one"
    )


def test_a_change_too_large_to_send_back_says_what_to_do(app_folder: Path) -> None:
    pool = WorkerPool()
    try:
        answer = pool.request(
            app_folder,
            {
                "op": "call",
                "caller": SAM,
                "now": NOW,
                "name": "write_big",
                "arguments": {"megabytes": 30},
                "files": {},
            },
            python=sys.executable,
        )
    finally:
        pool.close()

    assert answer["error"]["kind"] == "failed"
    assert answer["error"]["message"] == (
        "the answer was too large: more than 32 MB. Return less or split the call, and if a "
        "data file is the cause, bring it under 21 MB in one change or remove it."
    )
