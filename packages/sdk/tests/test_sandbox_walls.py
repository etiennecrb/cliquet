"""The walls between the owners of one sandbox, tried from inside by an owner's own app.

The sandbox service runs here as on a shared Sprite: as a user of its own, which may run the
root-owned launcher through `sudo` and nothing else, with two owners. It needs a Linux machine
where the tests are root, and is skipped with its reason anywhere else. Everything it makes,
users and a `sudo` rule included, is removed when it ends, even when it fails.
"""

import base64
import contextlib
import os
import random
import shutil
import signal
import socket
import stat
import subprocess
import sys
import sysconfig
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import (
    encoded,
    needs_browser,
    put_version,
    query,
    stock_data,
    stock_files,
    wait_until,
)
from walls_probe import PROBE_APP, check_walls

from cliquet import scaffold
from cliquet.execution import Limits, Namespace, Program
from cliquet.interpreter import program_json
from cliquet.launcher import UID_BASE, USER_PREFIX, launcher_script, sudoers_rule
from cliquet.sandbox import OWNER_ID_HEADER, SHARD_HEADER, version_id

pytestmark = [pytest.mark.sandbox, pytest.mark.slow]

NEEDED = (
    "unshare", "setpriv", "sudo", "visudo", "useradd", "groupadd", "userdel", "groupdel",
    "flock", "pkill", "pgrep", "find", "chroot", "ip", "getent", "uv",
)  # fmt: skip
CALL_SECONDS = 8
CPU_SECONDS = 2
PROGRAM_LIMITS = Limits(seconds=5, memory=64 << 20, calls=100)

# The sandbox service, as `cliquet sandbox --launcher` runs it, with shorter limits on a call.
SERVE = f"""\
import os
import sys
from pathlib import Path

import uvicorn

from cliquet.launcher import launcher_command
from cliquet.sandbox import WorkerPool, create_sandbox

root, launcher, port, shard = sys.argv[1:]
os.umask(0o022)
uvicorn.run(
    create_sandbox(
        Path(root),
        os.environ["CLIQUET_SANDBOX_TOKEN"],
        pool=WorkerPool(timeout={CALL_SECONDS}, cpu_seconds={CPU_SECONDS}),
        launcher=launcher_command(Path(launcher)),
        shard=shard,
    ),
    host="127.0.0.1",
    port=int(port),
    log_level="warning",
)
"""


@dataclass
class Walls:
    """The shared sandbox the tests talk to, and what the tests know of its machine."""

    base: Path
    apps: Path
    state: Path
    sprite: Path
    launcher: Path
    secret: Path
    token: str
    service_user: str
    service: subprocess.Popen[Any]
    port: int
    owners: dict[str, str]
    clients: dict[str, httpx.Client]
    probe: str
    stock: str

    def uid(self, login: str) -> int:
        """The number of the Unix user of an owner."""
        return UID_BASE + int(self.owners[login])

    def folder(self, login: str) -> Path:
        """Where an owner's versions are kept."""
        return self.apps / self.owners[login]

    def version(self, login: str) -> Path:
        """The folder of an owner's probe app."""
        return self.folder(login) / "probe" / self.probe

    def ask(self, login: str, name: str, **arguments: Any) -> Any:
        """One query of an owner's probe app."""
        path = f"/apps/{login}/probe/versions/{self.probe}/run"
        return self.clients[login].post(path, json=query(name, login, **arguments), timeout=120)

    def processes(self, login: str) -> list[str]:
        """The processes that run as an owner's user, on the whole machine."""
        found = subprocess.run(
            ["pgrep", "-a", "-u", str(self.uid(login))], capture_output=True, text=True
        )
        return found.stdout.splitlines()


def as_user(user: str, *command: str, **options: Any) -> subprocess.Popen[Any]:
    """Start a command as another user, with none of this process's environment."""
    return subprocess.Popen(
        ["setpriv", f"--reuid={user}", f"--regid={user}", "--init-groups", *command],
        stdin=subprocess.DEVNULL,
        **options,
    )


def free_owner_id() -> str:
    """An owner's ID whose Unix user this machine doesn't have."""
    while True:
        chosen = str(random.randint(7_000_000, 7_999_999))
        if subprocess.run(["getent", "passwd", f"{USER_PREFIX}{chosen}"]).returncode != 0:
            return chosen


@pytest.fixture
def walls() -> Iterator[Walls]:
    if sys.platform != "linux":
        pytest.skip("the launcher needs Linux namespaces")
    if os.geteuid() != 0:
        pytest.skip("the launcher is root's: these tests need to run as root")
    missing = [tool for tool in NEEDED if shutil.which(tool) is None]
    if missing:
        pytest.skip(f"the launcher needs {', '.join(missing)}, which this machine has not")
    sdk = scaffold.sdk_folder()
    assert sdk is not None
    # Outside /tmp, which every start covers with its own, and where every user may pass.
    base = Path(tempfile.mkdtemp(prefix="cliquet-test-", dir="/var/lib"))
    suffix = base.name.rpartition("-")[2].lower().replace("_", "x")
    service_user = f"cliquet-test-{suffix}"
    sudoers = Path("/etc/sudoers.d") / service_user
    owners = {"ann": free_owner_id(), "bob": free_owner_id()}
    launcher = base / "launcher"
    service: subprocess.Popen[Any] | None = None
    clients: dict[str, httpx.Client] = {}
    try:
        base.chmod(0o755)
        # A Python every user may run: this one may live under root's own folder.
        python = base / "python"
        shutil.copytree(sys.base_prefix, python, symlinks=True)
        (base / "bin").mkdir()
        shutil.copy2(str(shutil.which("uv")), base / "bin" / "uv")
        interpreter = python / "bin" / f"python{sys.version_info.major}.{sys.version_info.minor}"
        # What stands for a Sprite's own folder, and a folder every user may write in.
        sprite, shared = base / "sprite", base / "open"
        sprite.mkdir()
        (sprite / "api.sock").write_text("the Sprite's own\n")
        shared.mkdir()
        shared.chmod(0o1777)
        (shared / "anyone's").write_text("left by another user\n")
        subprocess.run(
            [
                "useradd",
                "--system",
                "--no-create-home",
                "--shell",
                "/usr/sbin/nologin",
                service_user,
            ],
            check=True,
        )
        home = base / "service"
        home.mkdir(mode=0o700)
        token = "the-sandbox-s-token-5f1c"
        secret = home / "token"
        secret.write_text(token)
        secret.chmod(0o600)
        (base / "serve.py").write_text(SERVE)
        subprocess.run(["chown", "-R", f"{service_user}:{service_user}", str(home)], check=True)
        launcher.write_text(
            launcher_script(base / "apps", base / "state", service_user, masked=[sprite])
        )
        launcher.chmod(0o755)
        sudoers.write_text(sudoers_rule(launcher, service_user))
        sudoers.chmod(0o440)
        subprocess.run(["visudo", "-c", "-f", str(sudoers)], check=True, capture_output=True)
        subprocess.run([str(launcher), "setup"], check=True)
        environment = {
            "HOME": str(home),
            "PATH": f"{base / 'bin'}:/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "PYTHONPATH": f"{sysconfig.get_paths()['purelib']}:{sdk / 'src'}",
            "PYTHONDONTWRITEBYTECODE": "1",
            "CLIQUET_SDK_PATH": str(sdk),
            "CLIQUET_SANDBOX_TOKEN": token,
        }
        can_run = as_user(
            service_user, str(interpreter), "-c", "import uvicorn, cliquet.sandbox",
            env=environment, stderr=subprocess.PIPE,
        )  # fmt: skip
        _, said = can_run.communicate(timeout=120)
        if can_run.returncode != 0:
            pytest.skip(f"another user can't run this environment: {said.decode()[-300:]}")
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        log = (base / "service.log").open("wb")
        service = as_user(
            service_user, str(interpreter), str(base / "serve.py"),
            str(home / "root"), str(launcher), str(port), "walls",
            env=environment, stdout=log, stderr=subprocess.STDOUT, cwd="/",
        )  # fmt: skip
        log.close()
        address = f"http://127.0.0.1:{port}"
        for login, owner_id in owners.items():
            sent = {"X-Sandbox-Token": token, SHARD_HEADER: "walls", OWNER_ID_HEADER: owner_id}
            clients[login] = httpx.Client(base_url=address, headers=sent, timeout=300)

        def healthy() -> bool:
            assert service is not None and service.poll() is None, (
                f"the sandbox stopped: {(base / 'service.log').read_text()[-2000:]}"
            )
            with contextlib.suppress(httpx.HTTPError):
                return clients["ann"].get("/health").status_code == 200
            return False

        wait_until(healthy, "the sandbox never answered", 60)
        probe = {"app.py": PROBE_APP.replace("@SECRET@", str(secret)).encode()}
        stock = stock_files()
        for login in owners:
            put = put_version(clients[login], login, "probe", probe)
            assert put.status_code == 200, put.text
        put = put_version(clients["bob"], "bob", "stock", stock)
        assert put.status_code == 200, put.text
        yield Walls(
            base, base / "apps", base / "state", sprite, launcher, secret, token, service_user,
            service, port, owners, clients, version_id(probe), version_id(stock),
        )  # fmt: skip
    finally:
        for client in clients.values():
            client.close()
        if service is not None:
            # Root may signal it: the service's own stop ends every start it made.
            service.send_signal(signal.SIGTERM)
            with contextlib.suppress(subprocess.TimeoutExpired):
                service.wait(timeout=30)
            if service.poll() is None:
                service.kill()
                service.wait()
        if launcher.is_file() and (base / "state" / "shared").is_file():
            for owner_id in owners.values():
                subprocess.run([str(launcher), "remove", owner_id], capture_output=True)
        subprocess.run(["pkill", "-KILL", "-u", service_user], capture_output=True)
        sudoers.unlink(missing_ok=True)
        subprocess.run(["userdel", "-f", service_user], capture_output=True)
        subprocess.run(["groupdel", service_user], capture_output=True)
        shutil.rmtree(base, ignore_errors=True)
    left = [
        name
        for name in (service_user, *(f"{USER_PREFIX}{owner_id}" for owner_id in owners.values()))
        if subprocess.run(["getent", "passwd", name], capture_output=True).returncode == 0
    ]
    assert not left and not base.exists() and not sudoers.exists(), f"left behind: {left}"


def both_owners_apps_answer_and_their_tests_and_pictures_work(walls: Walls) -> None:
    for login in ("ann", "bob"):
        answer = walls.ask(login, "leave", mark=f"from-{login}")
        assert answer.status_code == 200, answer.text
        assert "result" in answer.json(), answer.text
    health = walls.clients["bob"].get("/health").json()
    assert (health["shard"], health["launcher"], health["worker"]) == ("walls", True, True)
    data = encoded(stock_data())
    body = {**query("stock"), "caller": {"id": "bob", "role": "owner"}, "files": data}
    stock = f"/apps/bob/stock/versions/{walls.stock}"
    ran = walls.clients["bob"].post(f"{stock}/run", json=body)
    assert ran.status_code == 200 and len(ran.json()["result"]) == 5, ran.text
    tested = walls.clients["bob"].post(f"{stock}/test", json={"only": None})
    assert tested.status_code == 200 and tested.json()["passed"] is True, tested.text
    # Chromium, as the owner's user: a home, loopback, and the browser's own files.
    taken = walls.clients["bob"].post(
        f"{stock}/pictures", json={"role": "staff", "files": data, "views": ["till"]}
    )
    assert taken.status_code == 200, taken.text
    pictures = taken.json()["pictures"]
    assert [(one["view"], one["width"]) for one in pictures] == [("till", 768), ("till", 390)]
    assert all(base64.b64decode(one["png"])[:8] == b"\x89PNG\r\n\x1a\n" for one in pictures)
    script = walls.clients["bob"].post(
        f"{stock}/script", json={"role": "staff", "files": data, "view": "till", "steps": []}
    )
    assert script.status_code == 200, script.text
    assert base64.b64decode(script.json()["png"])[:8] == b"\x89PNG\r\n\x1a\n"


def an_owner_s_versions_are_the_service_s_to_write_and_theirs_alone_to_read(
    walls: Walls,
) -> None:
    assert stat.S_IMODE(walls.apps.stat().st_mode) == 0o711
    assert (walls.apps.stat().st_uid, stat.S_IMODE(walls.state.stat().st_mode)) == (0, 0o700)
    service = walls.service_user
    for login in ("ann", "bob"):
        folder = walls.folder(login).stat()
        owner = subprocess.check_output(["id", "-un", str(folder.st_uid)], text=True).strip()
        assert (owner, folder.st_gid, stat.S_IMODE(folder.st_mode)) == (
            service,
            walls.uid(login),
            0o750,
        )
        for path in [walls.version(login), *walls.version(login).rglob("*")]:
            found = path.lstat()
            assert found.st_uid == folder.st_uid, f"{path} isn't the service's"
            assert not found.st_mode & 0o022 or path.is_symlink(), f"{path} can be written"
        # The bytecode is written at the build: a worker can't write it beside the code.
        assert list(walls.version(login).glob("__pycache__/app.*.pyc"))
        assert list(walls.version(login).glob(".venv-*/lib/python*/site-packages/**/*.pyc"))


def an_owner_s_app_reaches_nothing_of_another_owner_or_of_the_service(
    walls: Walls,
) -> None:
    # Each owner leaves a mark where every user may usually write, and bob's worker is warm.
    left = {
        f"from-{login}": walls.ask(login, "leave", mark=f"from-{login}").json()["result"]
        for login in ("ann", "bob")
    }
    assert walls.processes("bob")
    # An address of this machine beyond loopback, or one that is nobody's.
    listed = subprocess.check_output(["ip", "-4", "-o", "addr", "show", "scope", "global"])
    host = [line.split()[3].partition("/")[0] for line in listed.decode().splitlines()]
    answer = walls.ask(
        "ann",
        "look",
        other=str(walls.folder("bob")),
        apps=str(walls.apps),
        state=str(walls.state),
        sprite=str(walls.sprite),
        own=str(walls.version("ann")),
        port=walls.port,
        address=host[0] if host else "192.0.2.1",
        service=walls.service.pid,
        launcher=str(walls.launcher),
    )
    assert answer.status_code == 200, answer.text
    secrets = [walls.token, "the Sprite's own", "left by another user"]
    check_walls(answer.json()["result"], left, uid=walls.uid("ann"), secrets=secrets)
    # Nothing it tried was done.
    assert not (walls.version("ann") / "app.py").read_text().endswith("# changed")
    assert sorted(path.name for path in walls.apps.iterdir()) == sorted(walls.owners.values())
    assert not (walls.folder("bob") / "mine").exists()
    assert (walls.sprite / "api.sock").read_text() == "the Sprite's own\n"


def each_start_s_scratch_is_a_folder_only_root_enters(walls: Walls) -> None:
    for login in ("ann", "bob"):
        left = walls.ask(login, "leave", mark=f"from-{login}").json()["result"]
        assert all(f"from-{login}" in listed for listed in left.values()), left
        scratch = walls.state / "scratch" / walls.owners[login]
        assert stat.S_IMODE(scratch.stat().st_mode) == 0o700 and scratch.stat().st_uid == 0
        marks = list(scratch.glob(f"*/tmp/from-{login}"))
        assert len(marks) == 1 and marks[0].stat().st_uid == walls.uid(login)
        assert not marks[0].parent.is_mount()


def a_link_named_like_a_picture_gives_nothing_of_the_service_s(walls: Walls) -> None:
    taken = walls.clients["ann"].post(
        f"/apps/ann/probe/versions/{walls.probe}/pictures",
        json={"role": None, "files": {}, "views": ["page"]},
    )
    assert taken.status_code == 200, taken.text
    assert walls.token not in taken.text
    pictures = taken.json()["pictures"]
    assert [(one["view"], one["width"]) for one in pictures] == [("page", 768), ("page", 390)]
    for one in pictures:
        png = base64.b64decode(one["png"])
        assert png[:8] == b"\x89PNG\r\n\x1a\n" and walls.token.encode() not in png
    # The service keeps no folder for pictures, where app code could leave one.
    assert not (walls.base / "service" / "root" / "tmp").exists()


def a_worker_that_spins_is_stopped_and_reported_as_ever(walls: Walls) -> None:
    started = time.monotonic()
    answer = walls.ask("ann", "spin")
    assert time.monotonic() - started < CALL_SECONDS
    assert answer.status_code == 200, answer.text
    assert answer.json()["error"] == {
        "kind": "failed",
        "message": f"the call used more than {CPU_SECONDS} seconds of CPU, and was stopped",
    }
    wait_until(lambda: not walls.processes("ann"), "the worker outlived its limit", 10)
    assert walls.ask("ann", "leave", mark="again").status_code == 200


def a_call_deaf_to_everything_is_stopped_through_sudo_with_all_it_started(
    walls: Walls,
) -> None:
    assert walls.ask("bob", "leave", mark="from-bob").status_code == 200
    before = walls.processes("bob")
    started = time.monotonic()
    answer = walls.ask("ann", "deaf")
    elapsed = time.monotonic() - started
    assert answer.status_code == 200, answer.text
    assert answer.json()["error"]["message"] == f"the call took more than {CALL_SECONDS} seconds"
    # The service's user can't signal the worker, another user's, nor root's launcher: the
    # `sudo` it started relays its signal, and the kernel ends the start's PID namespace.
    assert elapsed < CALL_SECONDS + 5
    assert walls.processes("ann") == []
    scratch = walls.state / "scratch" / walls.owners["ann"]
    wait_until(lambda: not list(scratch.iterdir()), "the start's scratch folder stayed", 10)
    # One start was stopped, not an owner's every process, and not another owner's.
    assert walls.processes("bob") == before
    assert walls.ask("ann", "leave", mark="again").status_code == 200


def a_scratch_folder_left_by_a_start_that_died_goes_at_the_owner_s_next_start(
    walls: Walls,
) -> None:
    assert walls.ask("ann", "leave", mark="from-ann").status_code == 200
    scratch = walls.state / "scratch" / walls.owners["ann"]
    (left,) = scratch.iterdir()
    # As when the machine stops at once: the launcher dies before it removes anything, then
    # the start it had made.
    owner = walls.owners["ann"]
    for dying in (f"{walls.launcher} enter {owner} ", f"cliquet-launcher {USER_PREFIX}{owner} "):
        subprocess.run(["pkill", "-KILL", "-f", dying], check=True)
    wait_until(lambda: not walls.processes("ann"), "the start outlived its launcher", 10)
    assert (left / "tmp" / "from-ann").is_file()
    assert walls.ask("ann", "leave", mark="again").status_code == 200
    assert not left.exists()
    assert len(list(scratch.iterdir())) == 1


def a_wrong_owner_id_and_a_wrong_shard_are_refused(walls: Walls) -> None:
    ann, bob = walls.clients["ann"], walls.clients["bob"]
    run = f"/apps/bob/probe/versions/{walls.probe}/run"
    # Bob's login with ann's ID: bob's code would run as ann's user, on ann's versions.
    mixed_up = ann.post(run, json={})
    assert mixed_up.status_code == 409, mixed_up.text
    assert (
        f"made owner {walls.owners['ann']}'s folder for the login ann, not bob"
        in (mixed_up.json()["error"])
    )
    missing = bob.post(run, json={}, headers={OWNER_ID_HEADER: ""})
    assert missing.status_code == 400 and "numeric ID" in missing.json()["error"]
    elsewhere = bob.post(run, json={}, headers={SHARD_HEADER: "another"})
    assert elsewhere.status_code == 421, elsewhere.text
    assert (
        "this sandbox is shard walls, and the request names shard another"
        in (elsewhere.json()["error"])
    )
    assert bob.post(run, json={}, headers={"X-Sandbox-Token": "wrong"}).status_code == 401


def the_service_s_user_may_run_the_launcher_through_sudo_and_nothing_else(
    walls: Walls,
) -> None:
    def sudo(*command: str) -> tuple[int, str]:
        asked = as_user(
            walls.service_user, "sudo", "-n", *command,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env={"PATH": "/usr/bin:/bin"},
        )  # fmt: skip
        said, _ = asked.communicate(timeout=60)
        return asked.returncode, said.decode()

    assert sudo("/bin/true")[0] != 0
    assert sudo("/bin/bash", str(walls.launcher), "open", "1")[0] != 0
    code, said = sudo(str(walls.launcher), "open", "not-an-id")
    assert code == 64 and "the owner's ID must be digits only" in said
    # The service can't write the launcher, nor what the launcher reads.
    assert walls.launcher.stat().st_uid == 0 and not walls.launcher.stat().st_mode & 0o022
    assert (walls.state / "shared").read_bytes().split(b"\0")[:-1].count(
        str(walls.base / "open").encode()
    ) == 1


def run_program(
    walls: Walls, login: str, code: str, limits: Limits = PROGRAM_LIMITS
) -> dict[str, Any]:
    """Start a program as a person, over an `app` namespace, and say what it said first."""
    sent = program_json(Program(code, (Namespace("app", None),), limits))
    started = walls.clients[login].post(f"/people/{login}/executions", json={"program": sent})
    assert started.status_code == 200, started.text
    return started.json()


def a_program_runs_as_its_person_s_own_user_and_reaches_nothing(walls: Walls) -> None:
    code = f"""\
import os
import time
from pathlib import Path
app.wait()
said = {{}}
def tried(name, attempt):
    try:
        said[name] = "ok: " + repr(attempt())
    except Exception as error:
        said[name] = type(error).__name__ + ": " + str(error)
tried("own app", lambda: Path({str(walls.version("ann") / "app.py")!r}).read_text())
tried("other's app", lambda: open({str(walls.version("bob") / "app.py")!r}).read())
tried("service's token", lambda: Path({str(walls.secret)!r}).read_text())
tried("listing", lambda: list(Path("/").iterdir()))
tried("environment", lambda: os.getenv("CLIQUET_SANDBOX_TOKEN"))
tried("clock", lambda: time.time())
said
"""
    started = run_program(walls, "ann", code)
    assert started["call"]["function"] == "wait", started
    # While it waits, the program's processes are the person's, in namespaces of their own.
    own = walls.processes("ann")
    interpreter = [line for line in own if "cliquet.interpreter" in line]
    assert interpreter and any(" monty" in line or "/monty" in line for line in own), own
    service = subprocess.run(
        ["pgrep", "-a", "-u", walls.service_user], capture_output=True, text=True
    ).stdout
    assert "cliquet.interpreter" not in service and "monty" not in service, service
    pid = interpreter[0].split()[0]
    network = Path(f"/proc/{pid}/ns/net").readlink()
    assert network != Path(f"/proc/{walls.service.pid}/ns/net").readlink()
    execution = started["id"]
    ended = walls.clients["ann"].post(
        f"/people/ann/executions/{execution}", json={"step": 1, "answer": {"value": None}}
    )
    assert ended.status_code == 200, ended.text
    said = ended.json()["ended"]["finished"]["value"]
    assert sorted(said) == sorted(
        ["own app", "other's app", "service's token", "listing", "environment", "clock"]
    )
    assert not [name for name, found in said.items() if found.startswith("ok")], said
    assert walls.token not in ended.text
    # Nor the network, nor another program.
    for module in ("socket", "subprocess", "urllib.request"):
        failed = run_program(walls, "ann", f"import {module}")["ended"]["failed"]
        assert f"Cannot resolve imported module `{module}`" in failed["message"], failed
    wait_until(
        lambda: not [line for line in walls.processes("ann") if "interpreter" in line],
        "a program's process outlived it",
        10,
    )


def a_program_is_stopped_at_each_of_its_limits(walls: Walls) -> None:
    for code, limits, kind in (
        ("while True:\n    pass", Limits(1, 64 << 20, 10), "TimeoutError"),
        (
            'kept = []\nwhile True:\n    kept.append("x" * 1000)',
            Limits(5, 16 << 20, 10),
            "MemoryError",
        ),
        ("for _ in range(5):\n    app.tick()", Limits(5, 64 << 20, 2), "RuntimeError"),
    ):
        said = run_program(walls, "bob", code, limits)
        step = 1
        while "call" in said:
            said = (
                walls.clients["bob"]
                .post(
                    f"/people/bob/executions/{said['id']}",
                    json={"step": step, "answer": {"value": None}},
                )
                .json()
            )
            step += 1
        assert said["ended"]["failed"]["kind"] == kind, said
        assert "its limit" in said["ended"]["failed"]["message"], said
    wait_until(
        lambda: not [line for line in walls.processes("bob") if "interpreter" in line],
        "a program's process outlived it",
        10,
    )


def removing_an_owner_leaves_the_other_working(walls: Walls) -> None:
    for login in ("ann", "bob"):
        assert walls.ask(login, "leave", mark=f"from-{login}").status_code == 200
    assert walls.processes("ann") and walls.processes("bob")
    name = f"{USER_PREFIX}{walls.owners['ann']}"
    assert subprocess.run(["getent", "passwd", name], capture_output=True).returncode == 0
    # Not by another owner's request.
    assert walls.clients["bob"].delete("/owners/ann").status_code == 409
    assert walls.clients["ann"].delete("/owners/ann").status_code == 200
    assert walls.processes("ann") == []
    assert not walls.folder("ann").exists()
    assert not (walls.state / "scratch" / walls.owners["ann"]).exists()
    assert subprocess.run(["getent", "passwd", name], capture_output=True).returncode != 0
    assert subprocess.run(["getent", "group", name], capture_output=True).returncode != 0
    # Bob's worker stayed warm, and answers.
    bob = walls.ask("bob", "leave", mark="still-here")
    assert bob.status_code == 200 and "from-bob" in bob.json()["result"]["/tmp"]
    assert walls.folder("bob").is_dir()
    # Ann's version is gone: the server puts it again, and her user comes back with it.
    assert walls.ask("ann", "leave", mark="back").status_code == 404


# In this order: each leaves both owners as it found them, but the last.
CHECKS = (
    both_owners_apps_answer_and_their_tests_and_pictures_work,
    an_owner_s_versions_are_the_service_s_to_write_and_theirs_alone_to_read,
    an_owner_s_app_reaches_nothing_of_another_owner_or_of_the_service,
    each_start_s_scratch_is_a_folder_only_root_enters,
    a_link_named_like_a_picture_gives_nothing_of_the_service_s,
    a_worker_that_spins_is_stopped_and_reported_as_ever,
    a_call_deaf_to_everything_is_stopped_through_sudo_with_all_it_started,
    a_scratch_folder_left_by_a_start_that_died_goes_at_the_owner_s_next_start,
    a_wrong_owner_id_and_a_wrong_shard_are_refused,
    the_service_s_user_may_run_the_launcher_through_sudo_and_nothing_else,
    a_program_runs_as_its_person_s_own_user_and_reaches_nothing,
    a_program_is_stopped_at_each_of_its_limits,
    removing_an_owner_leaves_the_other_working,
)


@needs_browser
def test_two_owners_of_one_sandbox_are_walled_off_from_each_other_and_from_the_service(
    walls: Walls, subtests: pytest.Subtests
) -> None:
    # One test, so one sandbox on one machine, whatever worker runs it: each check is reported
    # on its own, and a failed one doesn't stop the others.
    for check in CHECKS:
        with subtests.test(check.__name__.replace("_", " ")):
            check(walls)
