import io
import logging
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from cliquet.execution import Answer, Call, Finished, Limits, Namespace, Program, Returned
from cliquet.launcher import SERVICE, UID_BASE, USER_PREFIX, launcher_script, sudoers_rule
from cliquet.sandbox import version_id
from cliquet.scaffold import sdk_code_hash
from cliquet_server.apps import Apps, StartFault
from cliquet_server.db import LOGIN, Database, SandboxInfo, Shard
from cliquet_server.executor import (
    SandboxAway,
    SandboxClient,
    SandboxError,
    SandboxFault,
    WrongShard,
    encoded,
)
from cliquet_server.executor.archive import SdkArchive, sdk_archive
from cliquet_server.executor.common import ExecResult
from cliquet_server.executor.sprite_setup import (
    BUILD_POLICY,
    LAUNCHER,
    LAUNCHER_PATH,
    LAUNCHER_STATE,
    OWNERS,
    RESOURCES_POLICY,
    SERVICE_HOME,
    SETUP,
    SETUP_POLICY,
    START_SANDBOX,
    SUDOERS,
)
from cliquet_server.executor.sprites import COLD_AFTER, WAKE_TIMEOUT, SpritesExecutor, shared_name
from cliquet_server.executor.sprites_api import SpritesApi, parse_exec
from cliquet_server.identity import login_problem
from cliquet_server.interpreter import SandboxInterpreter
from cliquet_server.limiter import Once
from cliquet_server.settings import Settings, SettingsError

from .server_helpers import (
    PROBE_APP,
    SDK,
    SPRITES_NOW,
    FakeSandboxes,
    FakeSprites,
    checked,
    example_code,
    example_data,
    host,
    one_unexpected,
    ready_sandbox,
    sdk_copy,
    sent,
    sprite_url,
    sprites_executor,
    walls_probe,
)

NOW = SPRITES_NOW
# Every Sprite's sandbox is faked: a test against a real Sprite sets `real`.
pytestmark = pytest.mark.usefixtures("sandboxes")


def test_parse_exec() -> None:
    assert parse_exec(b"\x02err\n\x01out\n\x03\x03") == ExecResult(3, "out\n", "err\n")
    assert parse_exec(b"\x01a\x01b\x02c\x03\x00") == ExecResult(0, "ab", "c")
    assert parse_exec(b"\x01a") == ExecResult(-1, "a", "")


def test_the_api_sends_what_sprites_expects() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/exec"):
            return httpx.Response(200, content=b"\x01ok\n\x03\x00")
        return httpx.Response(200, json={"path": "/x", "size": 1, "mode": "644"})

    api = SpritesApi("the-token", transport=httpx.MockTransport(handler))
    result = api.exec("s", ["bash", "-lc", "echo hi"], env={"A": "1"})
    assert result == ExecResult(0, "ok\n", "")
    request = seen[-1]
    assert request.method == "POST"
    assert request.url.path == "/v1/sprites/s/exec"
    assert request.url.params.get_list("cmd") == ["bash", "-lc", "echo hi"]
    assert request.url.params.get_list("env") == ["A=1"]
    assert request.headers["authorization"] == "Bearer the-token"
    api.write("s", "/home/sprite/x", b"bytes")
    assert seen[-1].method == "PUT"
    assert seen[-1].url.path == "/v1/sprites/s/fs/write"
    assert seen[-1].url.params["path"] == "/home/sprite/x"
    assert seen[-1].content == b"bytes"
    api.set_policy("s", "network", {"rules": [{"action": "deny", "domain": "*"}]})
    assert seen[-1].method == "POST"
    assert seen[-1].url.path == "/v1/sprites/s/policy/network"
    assert seen[-1].read() == b'{"rules":[{"action":"deny","domain":"*"}]}'
    assert api.policy("s", "resources") == {"path": "/x", "size": 1, "mode": "644"}
    assert seen[-1].method == "GET"
    assert seen[-1].url.path == "/v1/sprites/s/policy/resources"
    with pytest.raises(ValueError, match="privileges"):
        api.set_policy("s", "privileges", {})
    api.close()


def test_a_new_sprite_has_time_to_answer() -> None:
    # A new Sprite answered its first calls after more than httpx's default of 5 s.
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/exec"):
            return httpx.Response(200, content=b"\x03\x00")
        return httpx.Response(200, json={"name": "s", "url": "https://s"})

    api = SpritesApi("the-token", transport=httpx.MockTransport(handler))
    api.create("s")
    api.set_policy("s", "network", {"rules": []})
    api.exec("s", ["true"], timeout=30)
    api.close()

    made, policy, ran = (request.extensions["timeout"] for request in seen)
    assert made["read"] == policy["read"] == 60
    assert made["connect"] == 10
    # A call that says how long it waits keeps it.
    assert ran["read"] == 30


def test_a_missing_sprite_is_none() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/missing"):
            return httpx.Response(404)
        return httpx.Response(500, content=b"it broke")

    api = SpritesApi("the-token", transport=httpx.MockTransport(handler))
    assert api.get("missing") is None
    with pytest.raises(SandboxError) as error:
        api.get("broken")
    assert "the-token" not in str(error.value)
    api.close()


def test_a_file_that_sprites_lost_is_sent_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sprites answered 502 to the first file sent to a new Sprite, which it had just made."""
    waits: list[float] = []
    monkeypatch.setattr(time, "sleep", waits.append)
    statuses = [502, 502, 200]
    asked: list[tuple[str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append((request.url.params["path"], request.content))
        return httpx.Response(statuses.pop(0))

    api = SpritesApi("the-token", transport=httpx.MockTransport(handler))
    api.write("s", "/home/sprite/x", b"bytes")
    assert asked == [("/home/sprite/x", b"bytes")] * 3 and waits == [1.0, 4.0]
    # The third time, it is Sprites' failure.
    statuses += [502, 502, 502]
    with pytest.raises(SandboxError, match="Sprites answered 502 to PUT /v1/sprites/s/fs/write"):
        api.write("s", "/home/sprite/x", b"bytes")
    # As at once for any other, and for a refusal.
    statuses += [500]
    with pytest.raises(SandboxError, match="Sprites answered 500 to PUT"):
        api.write("s", "/home/sprite/x", b"bytes")
    assert statuses == [] and len(asked) == 7
    api.close()


def test_a_command_that_sprites_lost_is_not_run_again() -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(502)

    api = SpritesApi("the-token", transport=httpx.MockTransport(handler))
    with pytest.raises(SandboxError, match="Sprites answered 502 to POST /v1/sprites/s/exec"):
        api.exec("s", ["bash", "setup.sh"])
    assert asked == ["/v1/sprites/s/exec"]
    api.close()


def test_a_page_in_place_of_sprites_answer_is_its_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, html="<h1>Back soon</h1>")

    api = SpritesApi("the-token", transport=httpx.MockTransport(handler))
    with pytest.raises(SandboxError, match="Sprites answered POST /v1/sprites with no JSON"):
        api.create("s")
    api.close()


def test_the_archive_is_the_sdk_alone() -> None:
    first = sdk_archive(SDK)
    assert sdk_archive(SDK) == first
    with tarfile.open(fileobj=io.BytesIO(first), mode="r:gz") as archive:
        names = set(archive.getnames())
        pyproject = archive.extractfile("pyproject.toml")
        assert pyproject is not None
        text = pyproject.read().decode()
    assert {
        "pyproject.toml",
        "README.md",
        "LICENSE",
        "src/cliquet/__init__.py",
        "src/cliquet/worker/pipe.py",
    } <= names
    assert "tool.uv.workspace" not in text
    assert not any(name.startswith(("server/", "tests/")) for name in names)
    assert not any("__pycache__" in name for name in names)


def test_the_setup_scripts_are_bash_and_install_what_the_walls_need(tmp_path: Path) -> None:
    for name, script in (("setup", SETUP), ("start", START_SANDBOX), ("launcher", LAUNCHER)):
        path = tmp_path / name
        path.write_text(script)
        checked = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
        assert checked.returncode == 0, f"{name}: {checked.stderr}"
        assert script.startswith("#!/bin/bash\n") and script.endswith("\n")
    # The setup stops at its first failure, and takes the shard as its one argument.
    assert "set -euo pipefail" in SETUP and "shard=$1" in SETUP
    for step in (
        # The Sprite's own user is root's equal: its home is closed to the owners.
        'chmod 0700 "$sent"',
        # The sandbox's user, its home, and the token, which only it reads.
        'useradd --system --user-group --no-create-home --home-dir "$home"',
        "--shell /usr/sbin/nologin cliquet",
        'install -d -o cliquet -g cliquet -m 0700 "$home"',
        'install -o cliquet -g cliquet -m 0600 "$sent/sandbox-token" "$home/token"',
        # What every owner reads and none writes: uv, Python, the SDK, the venv, the browser.
        'install -d -o root -g root -m 0755 "$installed" "$installed/bin"',
        'install -o root -g root -m 0755 "$uv" "$installed/bin/uv"',
        "export UV_PYTHON_INSTALL_DIR=$installed/python",
        "uv python install 3.14",
        'tar -xzf "$sent/cliquet-sdk.tar.gz" -C "$installed/sdk" --no-same-owner',
        'uv venv --python 3.14 "$installed/venv"',
        # Monty, which runs agents' programs, in the sandbox's own environment.
        '-e "$installed/sdk[interpreter]"',
        "--compile-bytecode",
        '"$installed/venv/bin/python" -m compileall -q "$installed/sdk/src"',
        "PLAYWRIGHT_BROWSERS_PATH=$installed/browsers",
        "playwright install --with-deps chromium",
        # The launcher, root's, and the one rule that lets the sandbox's user run it.
        'install -o root -g root -m 0755 "$sent/cliquet-launcher" /opt/cliquet/bin/launcher',
        'install -o root -g root -m 0440 "$sent/cliquet-sudoers" /etc/sudoers.d/cliquet.new',
        "visudo -cf /etc/sudoers.d/cliquet.new",
        "mv -f /etc/sudoers.d/cliquet.new /etc/sudoers.d/cliquet",
        # Nothing there is left for an owner's user to write, a lock file of uv's included.
        'chmod -R go-w "$installed"',
        # The shard the Sprite is told it is.
        """printf '%s\\n' "$shard" > "$installed/shard\"""",
        "/opt/cliquet/bin/launcher setup",
    ):
        assert step in SETUP, step
    # The launcher lists the folders every user may write in once everything is installed,
    # and the token the server sent is gone from where it arrived.
    assert SETUP.index("playwright install") < SETUP.index("/opt/cliquet/bin/launcher setup")
    assert SETUP.index("visudo -cf") < SETUP.index("mv -f /etc/sudoers.d")
    assert 'rm -f "$sent/sandbox-token"' in SETUP.split("launcher setup")[1]
    # The sandbox starts as its own user, through sudo, with the launcher and its shard.
    for line in (
        'if [ "$(id -un)" != cliquet ]; then',
        "exec sudo -n -u cliquet /opt/cliquet/bin/start-sandbox",
        "export CLIQUET_SDK_PATH=/opt/cliquet/sdk",
        "export PLAYWRIGHT_BROWSERS_PATH=/opt/cliquet/browsers",
        "export PATH=/opt/cliquet/bin:/usr/local/bin:/usr/bin:/bin",
        "export UV_CACHE_DIR=/var/lib/cliquet/service/uv-cache",
        "token=$(cat /var/lib/cliquet/service/token)",
        "shard=$(cat /opt/cliquet/shard)",
        "exec /opt/cliquet/venv/bin/python -m cliquet.cli sandbox --host 0.0.0.0 --port 8080",
        "--root /var/lib/cliquet/service/sandbox --launcher /opt/cliquet/bin/launcher "
        '--shard "$shard"',
    ):
        assert line in START_SANDBOX, line
    # The launcher keeps each owner's folder where every owner passes, and its state apart.
    assert (
        launcher_script(Path("/var/lib/cliquet/apps"), Path("/var/lib/cliquet/state"), "cliquet")
        == LAUNCHER
    )
    assert "apps=/var/lib/cliquet/apps\n" in LAUNCHER and "for masked in /.sprite;" in LAUNCHER
    assert sudoers_rule(Path("/opt/cliquet/bin/launcher"), "cliquet") == SUDOERS
    assert SUDOERS == "cliquet ALL=(root) NOPASSWD: /opt/cliquet/bin/launcher\n"


@pytest.mark.skipif(shutil.which("visudo") is None, reason="needs visudo")
def test_the_sudo_rule_is_one_sudo_reads(tmp_path: Path) -> None:
    rule = tmp_path / "cliquet"
    rule.write_text(SUDOERS)
    rule.chmod(0o440)
    checked = subprocess.run(["visudo", "-cf", str(rule)], capture_output=True, text=True)
    assert checked.returncode == 0, checked.stdout + checked.stderr


def test_a_shared_sprite_s_name_is_no_login_s_and_no_other_database_s() -> None:
    names = {shared_name("cliquet-") for _ in range(50)}
    assert len(names) == 50
    for name in names:
        tail = name.removeprefix("cliquet-")
        assert re.fullmatch(r"shard-[0-9a-f]{34}", tail)
        # No login is that long, so no owner's own Sprite, `<prefix><login>`, has the name.
        assert login_problem(tail) is not None and not LOGIN.fullmatch(tail)


def test_a_new_owner_gets_a_sprite(database: Database) -> None:
    api = FakeSprites()
    executor = sprites_executor(api, database)
    client = executor.sandbox("etienne")
    kinds = [call[0] for call in api.calls]
    assert kinds == [
        "destroy",
        "create",
        "set_policy",
        "set_policy",
        "policy",
        "policy",
        "exec",
        *["write"] * 6,
        "exec",
        "exec",
        "set_policy",
        "policy",
    ]
    info = database.sandbox("etienne")
    assert info is not None
    assert info.name == "cliquet-etienne"
    assert info.url == sprite_url("cliquet-etienne")
    assert info.ready_at == NOW
    assert info.sdk == sdk_code_hash(SDK)
    assert sent(client)["authorization"] == "Bearer the-sprites-token"
    assert sent(client)["x-sandbox-token"] == info.token
    executor.close()


def test_a_sprite_is_set_up_by_root_and_told_its_shard(database: Database) -> None:
    api = FakeSprites()
    executor = sprites_executor(api, database)
    client = executor.sandbox("etienne")
    # What the setup installs arrives in the home of the Sprite's own user.
    assert [path for kind, path in api.calls if kind == "write"] == [
        "/home/sprite/cliquet-sdk.tar.gz",
        "/home/sprite/sandbox-token",
        "/home/sprite/cliquet-launcher",
        "/home/sprite/cliquet-sudoers",
        "/home/sprite/cliquet-start-sandbox",
        "/home/sprite/cliquet-setup.sh",
    ]
    ran = [command for kind, command in api.calls if kind == "exec"]
    # Root runs the setup, with the Sprite's name as its shard, then the Sprite's service
    # starts the sandbox, which becomes its own user.
    assert ran[1] == ["sudo", "-n", "bash", "/home/sprite/cliquet-setup.sh", "cliquet-etienne"]
    assert ran[2][:4] == ["sprite-env", "services", "create", "cliquet-sandbox"]
    assert ran[2][4:8] == ["--cmd", "/bin/bash", "--args", "/opt/cliquet/bin/start-sandbox"]
    # Every call names the owner by their ID, and the shard.
    person = database.person_by_login("etienne")
    assert person is not None
    assert sent(client)["x-sandbox-owner-id"] == str(person.id)
    assert sent(client)["x-sandbox-shard"] == "cliquet-etienne"
    executor.close()


@pytest.mark.parametrize("said", ["no launcher", "another shard", "nothing of them"])
def test_a_sprite_without_its_walls_or_its_shard_is_refused(
    database: Database, sandboxes: FakeSandboxes, said: str
) -> None:
    api = FakeSprites()
    if said == "no launcher":
        sandboxes.launcher = False
    elif said == "another shard":
        sandboxes.shard = "cliquet-someone-else"
    else:
        sandboxes.answer = ["an", "older", "sandbox"]
    executor = sprites_executor(api, database)
    with pytest.raises(SandboxFault, match="doesn't say that it is that shard") as refused:
        executor.sandbox("etienne")
    assert "user of their own" in str(refused.value)
    # It is not ready, and no version was put: the network is cut only for one that is used.
    shard = database.shard("etienne")
    assert shard is not None and shard.ready_at is None
    assert ("set_policy", ("network", BUILD_POLICY)) not in api.calls
    # The next call sets it up anew, under the same name.
    sandboxes.launcher, sandboxes.shard, sandboxes.answer = True, None, {"ok": True}
    executor.sandbox("etienne")
    assert api.made() == ["cliquet-etienne", "cliquet-etienne"]
    again = database.shard("etienne")
    assert again is not None and again.id == shard.id and again.ready_at == NOW
    executor.close()


def test_a_sprite_gets_its_policies_first(database: Database) -> None:
    api = FakeSprites()
    executor = sprites_executor(api, database)
    executor.sandbox("etienne")
    first_use = next(i for i, call in enumerate(api.calls) if call[0] in ("write", "exec"))
    before = api.calls[:first_use]
    assert ("set_policy", ("network", SETUP_POLICY)) in before
    assert ("set_policy", ("resources", RESOURCES_POLICY)) in before
    assert ("policy", "network") in before and ("policy", "resources") in before
    last_exec = max(i for i, call in enumerate(api.calls) if call[0] == "exec")
    assert api.calls[last_exec + 1 :] == [
        ("set_policy", ("network", BUILD_POLICY)),
        ("policy", "network"),
    ]
    assert api.policies == {"network": BUILD_POLICY, "resources": RESOURCES_POLICY}
    assert BUILD_POLICY == {"rules": [{"action": "deny", "domain": "*"}]}
    assert SETUP_POLICY["rules"][-1] == {"action": "deny", "domain": "*"}
    executor.close()


def test_a_ready_sandbox_is_used_as_it_is(database: Database) -> None:
    database.save_sandbox(ready_sandbox())
    api = FakeSprites()
    executor = sprites_executor(api, database)
    client = executor.sandbox("etienne")
    # The wake probe reads the Sprite's state, and nothing is made or destroyed for it.
    assert api.calls == [("get", "cliquet-etienne")]
    assert sent(client)["authorization"] == "Bearer the-sprites-token"
    assert sent(client)["x-sandbox-token"] == "sandbox-token"
    assert host(client) == "cliquet-etienne.sprites.example"
    executor.close()


@pytest.mark.parametrize("answer", [["not", "an", "answer"], {"ok": True}])
def test_a_health_answer_that_is_not_one_does_not_fail_the_call(
    database: Database,
    caplog: pytest.LogCaptureFixture,
    sandboxes: FakeSandboxes,
    answer: Any,
) -> None:
    database.save_sandbox(ready_sandbox())
    api = FakeSprites()
    sandboxes.answer = answer
    executor = sprites_executor(api, database)
    with caplog.at_level(logging.INFO, logger="cliquet_server.executor.sprites"):
        client = executor.sandbox("etienne")
    lines = [record.getMessage() for record in caplog.records]
    assert len(lines) == 1
    assert lines[0].endswith("didn't say whether its worker ran")
    assert sent(client)["x-sandbox-token"] == "sandbox-token"
    executor.close()


@pytest.mark.parametrize(
    ("worker", "said"), [(False, "worker started"), (True, "worker was running")]
)
def test_a_sprite_that_may_be_cold_says_its_state_and_its_wake(
    database: Database,
    caplog: pytest.LogCaptureFixture,
    sandboxes: FakeSandboxes,
    worker: bool,
    said: str,
) -> None:
    database.save_sandbox(ready_sandbox())
    api = FakeSprites()
    api.state = "cold"
    sandboxes.answer = {"ok": True, "worker": worker}
    executor = sprites_executor(api, database)
    with caplog.at_level(logging.INFO, logger="cliquet_server.executor.sprites"):
        executor.sandbox("etienne")
    lines = [record.getMessage() for record in caplog.records]
    assert len(lines) == 1
    assert re.fullmatch(rf"sandbox cliquet-etienne: cold, awake in \d+\.\d s, {said}", lines[0])
    assert ("get", "cliquet-etienne") in api.calls
    # The probe waits less than a call does: the caller waits behind it.
    assert sandboxes.timeouts == [WAKE_TIMEOUT]
    executor.close()


def test_a_probe_follows_the_last_use_of_the_sandbox(
    database: Database, caplog: pytest.LogCaptureFixture, sandboxes: FakeSandboxes
) -> None:
    database.save_sandbox(ready_sandbox())
    api = FakeSprites()
    api.state = "cold"
    now = time.monotonic()
    executor = sprites_executor(api, database, wakes=Once(COLD_AFTER, clock=lambda: now))
    with caplog.at_level(logging.INFO, logger="cliquet_server.executor.sprites"):
        executor.sandbox("etienne")
        # A call just after asks nothing: the Sprite is known warm.
        executor.sandbox("etienne")
    assert len(api.calls) == 1
    assert sandboxes.timeouts == [WAKE_TIMEOUT]
    # Past the window, the next call looks again.
    now += COLD_AFTER + 1
    with caplog.at_level(logging.INFO, logger="cliquet_server.executor.sprites"):
        executor.sandbox("etienne")
    assert len(api.calls) == 2
    assert sandboxes.timeouts == [WAKE_TIMEOUT, WAKE_TIMEOUT]
    assert len(caplog.records) == 2
    executor.close()


def test_a_new_sprite_logs_no_wake_line(
    database: Database, caplog: pytest.LogCaptureFixture, sandboxes: FakeSandboxes
) -> None:
    api = FakeSprites()
    executor = sprites_executor(api, database)
    with caplog.at_level(logging.INFO, logger="cliquet_server.executor.sprites"):
        executor.sandbox("etienne")
        executor.sandbox("etienne")
    # A Sprite just set up was just used, so nothing reads its state or probes its wake: the
    # one question it was asked is whether it is its shard, with its walls.
    assert not any(call[0] == "get" for call in api.calls)
    assert sandboxes.timeouts == [None]
    assert not any("awake" in record.getMessage() for record in caplog.records)
    executor.close()


@pytest.mark.parametrize("state_read", ["failing", "unreadable"])
def test_an_unknown_sprite_state_is_said_and_the_call_goes_on(
    database: Database,
    caplog: pytest.LogCaptureFixture,
    state_read: str,
) -> None:
    database.save_sandbox(ready_sandbox())
    api = FakeSprites()
    api.get_fails = True
    api.get_answers = state_read != "unreadable"
    executor = sprites_executor(api, database)
    with caplog.at_level(logging.INFO, logger="cliquet_server.executor.sprites"):
        client = executor.sandbox("etienne")
    lines = [record.getMessage() for record in caplog.records]
    assert len(lines) == 1
    assert lines[0].startswith("sandbox cliquet-etienne: state unknown, awake in ")
    assert sent(client)["x-sandbox-token"] == "sandbox-token"
    executor.close()


def test_a_sprite_that_sprites_no_longer_has_is_set_up_again(
    database: Database, caplog: pytest.LogCaptureFixture, sandboxes: FakeSandboxes
) -> None:
    # Destroyed by hand, or the token now names another organisation: Sprites answers 404.
    database.save_sandbox(ready_sandbox())
    api = FakeSprites()
    api.missing = True
    executor = sprites_executor(api, database)
    with caplog.at_level(logging.INFO, logger="cliquet_server.executor.sprites"):
        client = executor.sandbox("etienne")
    # The probe finds it gone, then the Sprite's lock asks again, so that it is set up once.
    assert api.calls[:4] == [
        ("get", "cliquet-etienne"),
        ("get", "cliquet-etienne"),
        ("destroy", "cliquet-etienne"),
        ("create", "cliquet-etienne"),
    ]
    info = database.sandbox("etienne")
    assert info is not None
    assert info.ready_at == NOW
    assert info.token != "sandbox-token"
    assert sent(client)["x-sandbox-token"] == info.token
    warnings = [record.getMessage() for record in caplog.records if record.levelname == "WARNING"]
    assert warnings == ["sandbox cliquet-etienne: Sprites no longer has it, setting it up again"]
    # A missing Sprite has no wake to probe: the new one is asked what it is, once.
    assert sandboxes.timeouts == [None]
    # The new Sprite is used as it is from then on.
    api.calls.clear()
    assert executor.sandbox("etienne") is client
    assert api.calls == []
    executor.close()


def test_a_sprite_destroyed_while_in_use_is_set_up_again_at_the_next_probe(
    database: Database,
) -> None:
    database.save_sandbox(ready_sandbox())
    api = FakeSprites()
    api.state = "warm"
    now = time.monotonic()
    executor = sprites_executor(api, database, wakes=Once(COLD_AFTER, clock=lambda: now))
    first = executor.sandbox("etienne")
    api.missing = True
    # Within the probe's window, nothing is read: the client stays.
    assert executor.sandbox("etienne") is first
    assert ("create", "cliquet-etienne") not in api.calls
    now += COLD_AFTER + 1
    # The same client, which the owner's started apps hold, now speaks to the new Sprite.
    assert executor.sandbox("etienne") is first
    assert ("create", "cliquet-etienne") in api.calls
    info = database.sandbox("etienne")
    assert info is not None
    assert sent(first)["x-sandbox-token"] == info.token != "sandbox-token"
    executor.close()


def test_a_call_that_can_t_reach_the_sprite_has_it_looked_for(database: Database) -> None:
    database.save_sandbox(ready_sandbox())
    api = FakeSprites()
    api.state = "warm"
    executor = sprites_executor(api, database)
    client = executor.sandbox("etienne")
    api.missing = True
    # What a started app's call does when the Sprite doesn't answer as a sandbox.
    assert client._lost is not None
    client._lost()
    checked("cliquet-etienne")
    assert ("create", "cliquet-etienne") in api.calls
    assert executor.sandbox("etienne") is client
    info = database.sandbox("etienne")
    assert info is not None
    assert sent(client)["x-sandbox-token"] == info.token != "sandbox-token"
    # A call failing again soon after looks for nothing more.
    made = api.calls.count(("create", "cliquet-etienne"))
    client._lost()
    checked("cliquet-etienne")
    assert api.calls.count(("create", "cliquet-etienne")) == made
    executor.close()


def test_a_sprite_that_is_there_is_kept_when_a_call_fails(database: Database) -> None:
    database.save_sandbox(ready_sandbox())
    api = FakeSprites()
    api.state = "warm"
    executor = sprites_executor(api, database)
    client = executor.sandbox("etienne")
    assert client._lost is not None
    client._lost()
    checked("cliquet-etienne")
    assert ("create", "cliquet-etienne") not in api.calls
    assert sent(client)["x-sandbox-token"] == "sandbox-token"
    executor.close()


@pytest.mark.parametrize("said", ["another shard", "no launcher"])
def test_a_sprite_that_answers_as_another_sandbox_is_set_up_again(
    database: Database, sandboxes: FakeSandboxes, caplog: pytest.LogCaptureFixture, said: str
) -> None:
    # The server's route is stale: the Sprite at the address it holds refused a call as meant
    # for another shard, as a Sprite set up for another server does.
    database.save_sandbox(ready_sandbox())
    api = FakeSprites()
    api.state = "warm"
    executor = sprites_executor(api, database)
    client = executor.sandbox("etienne")
    if said == "another shard":
        sandboxes.shard = "cliquet-someone-else"
    else:
        sandboxes.launcher = False
    health, sandboxes.health = sandboxes.health, lambda client, timeout: answered(client, timeout)

    def answered(asking: Any, timeout: float | None) -> Any:
        found = health(asking, timeout)
        # The Sprite made anew answers as itself.
        sandboxes.shard, sandboxes.launcher = None, True
        return found

    assert client._lost is not None
    with caplog.at_level(logging.WARNING, logger="cliquet_server.executor.sprites"):
        client._lost()
        checked("cliquet-etienne")
    assert [record.getMessage() for record in caplog.records] == [
        "sandbox cliquet-etienne: it answers as another sandbox, setting it up again"
    ]
    assert api.made() == ["cliquet-etienne"]
    # The same client speaks to the new one, with its new token.
    info = database.sandbox("etienne")
    assert info is not None
    assert sent(client)["x-sandbox-token"] == info.token != "sandbox-token"
    executor.close()


def test_a_deleted_account_s_sprite_is_not_looked_for(database: Database) -> None:
    database.save_sandbox(ready_sandbox())
    api = FakeSprites()
    api.state = "warm"
    executor = sprites_executor(api, database)
    client = executor.sandbox("etienne")
    executor.destroy("etienne")
    api.missing = True
    assert client._lost is not None
    client._lost()
    checked("cliquet-etienne")
    assert ("create", "cliquet-etienne") not in api.calls
    executor.close()


def test_a_probe_that_gets_no_answer_does_not_fail_the_call(
    database: Database, caplog: pytest.LogCaptureFixture, sandboxes: FakeSandboxes
) -> None:
    database.save_sandbox(ready_sandbox())
    api = FakeSprites()
    sandboxes.error = SandboxAway("the sandbox took more than 10 seconds")
    executor = sprites_executor(api, database)
    with caplog.at_level(logging.INFO, logger="cliquet_server.executor.sprites"):
        client = executor.sandbox("etienne")
    lines = [record.getMessage() for record in caplog.records]
    assert len(lines) == 1
    assert lines[0].startswith("sandbox cliquet-etienne: state unknown, no answer in ")
    assert lines[0].endswith(
        "the sandbox took more than 10 seconds. The caller's own call wakes it."
    )
    assert sent(client)["x-sandbox-token"] == "sandbox-token"
    executor.close()


def test_a_new_sdk_means_a_new_sprite(database: Database) -> None:
    old = SandboxInfo("etienne", "cliquet-etienne", "https://sprite.example", "keep-me", "old", NOW)
    database.save_sandbox(old)
    api = FakeSprites()
    executor = sprites_executor(api, database)
    executor.sandbox("etienne")
    kinds = [call[0] for call in api.calls]
    assert kinds[:2] == ["destroy", "create"]
    assert ("set_policy", ("network", SETUP_POLICY)) in api.calls
    assert api.policies["network"] == BUILD_POLICY
    # It keeps its token: a server that still runs the SDK before goes on speaking to it.
    info = database.sandbox("etienne")
    assert info is not None and info.token == "keep-me" and info.ready_at == NOW
    assert info.url == sprite_url("cliquet-etienne")
    executor.close()


@pytest.mark.parametrize(
    ("changed", "kept"),
    [
        ("src/cliquet/renderer/cliquet.css", True),
        ("src/cliquet/renderer/screen.js", True),
        ("src/cliquet/worker/engine.py", False),
        ("pyproject.toml", False),
    ],
)
def test_only_new_sdk_code_means_a_new_sprite(
    database: Database, tmp_path: Path, changed: str, kept: bool
) -> None:
    # Set up for this SDK, which a deploy then changes.
    database.save_sandbox(ready_sandbox())
    api = FakeSprites()
    executor = sprites_executor(api, database, sdk_root=sdk_copy(tmp_path, changed))
    executor.sandbox("etienne")
    assert (("create", "cliquet-etienne") not in api.calls) == kept
    executor.close()


def test_a_ready_sprite_named_with_another_prefix_is_set_up_again(database: Database) -> None:
    api = FakeSprites()
    executor = sprites_executor(api, database)
    wanted = sdk_code_hash(SDK)
    ready = SandboxInfo("etienne", "other-etienne", "https://sprite.example", "t", wanted, NOW)
    database.save_sandbox(ready)
    executor.sandbox("etienne")
    assert api.calls[:2] == [("destroy", "other-etienne"), ("destroy", "cliquet-etienne")]
    executor.close()


def test_an_old_sprite_named_with_another_prefix_is_removed(database: Database) -> None:
    old = SandboxInfo("etienne", "other-etienne", "https://sprite.example", "keep-me", "old", NOW)
    database.save_sandbox(old)
    api = FakeSprites()
    executor = sprites_executor(api, database)
    executor.sandbox("etienne")
    assert api.calls[:3] == [
        ("destroy", "other-etienne"),
        ("destroy", "cliquet-etienne"),
        ("create", "cliquet-etienne"),
    ]
    info = database.sandbox("etienne")
    assert info is not None and info.name == "cliquet-etienne"
    assert [shard.name for shard in database.shards()] == ["cliquet-etienne"]
    executor.close()


def test_the_archive_is_built_once_for_every_owner(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cliquet_server.executor import archive

    built: list[Path] = []

    def counted(root: Path) -> bytes:
        built.append(root)
        return sdk_archive(root)

    monkeypatch.setattr(archive, "sdk_archive", counted)
    ready = ready_sandbox("ready")
    database.save_sandbox(ready)
    api = FakeSprites()
    executor = sprites_executor(api, database, sdk=SdkArchive(SDK))
    owners = ["etienne", "camille", "ready"]
    with ThreadPoolExecutor(len(owners)) as pool:
        list(pool.map(executor.sandbox, owners))
    assert built == [SDK]
    assert ("create", "cliquet-etienne") in api.calls
    assert ("create", "cliquet-camille") in api.calls
    assert ("create", "cliquet-ready") not in api.calls
    executor.close()


def test_a_ready_sprite_builds_no_archive(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cliquet_server.executor import archive

    def refused(root: Path) -> bytes:
        pytest.fail("the archive was built for a Sprite that was ready")

    monkeypatch.setattr(archive, "sdk_archive", refused)
    database.save_sandbox(ready_sandbox())
    executor = sprites_executor(FakeSprites(), database, sdk=SdkArchive(SDK))
    executor.sandbox("etienne")
    executor.close()


@pytest.mark.parametrize("problem", ["broken", "altered"])
@pytest.mark.parametrize("kind", ["network", "resources"])
def test_a_policy_that_fails_leaves_no_sandbox(database: Database, problem: str, kind: str) -> None:
    api = FakeSprites()
    setattr(api, problem, kind)
    executor = sprites_executor(api, database)
    with pytest.raises(SandboxError, match=kind):
        executor.sandbox("etienne")
    info = database.sandbox("etienne")
    assert info is not None and info.ready_at is None
    assert not any(call[0] in ("write", "exec") for call in api.calls)
    executor.close()


def test_a_build_policy_that_fails_leaves_no_sandbox(database: Database) -> None:
    api = FakeSprites()
    real = api.set_policy

    def set_policy(name: str, kind: str, body: dict[str, Any]) -> None:
        if body == BUILD_POLICY:
            raise SandboxError("Sprites answered 500 to POST /v1/sprites/x/policy/network")
        real(name, kind, body)

    api.set_policy = set_policy  # type: ignore[method-assign]
    executor = sprites_executor(api, database)
    with pytest.raises(SandboxError, match="network"):
        executor.sandbox("etienne")
    info = database.sandbox("etienne")
    assert info is not None and info.ready_at is None
    executor.close()


def test_destroying_an_owner_s_sandbox_removes_its_sprite_and_sets_up_none(
    database: Database, sandboxes: FakeSandboxes
) -> None:
    # The Sprite its record names goes, whatever its prefix was then.
    old = ready_sandbox()
    database.save_sandbox(SandboxInfo("etienne", "other-etienne", old.url, "t", old.sdk, NOW))
    api = FakeSprites()
    executor = sprites_executor(api, database)
    executor.destroy("etienne")
    assert api.calls == [("destroy", "other-etienne")]
    assert database.shards() == [] and database.sandbox("etienne") is None
    # The client of one set up is closed and forgotten: the next call sets one up again.
    client = executor.sandbox("etienne")
    api.calls.clear()
    executor.destroy("etienne")
    assert api.calls == [("destroy", "cliquet-etienne")]
    assert client._closed
    assert database.shards() == []
    assert executor.sandbox("etienne") is not client
    # With no record, the Sprite named for them goes: one whose record was forgotten.
    api.calls.clear()
    executor.destroy("sam")
    assert api.calls == [("destroy", "cliquet-sam")]
    # A Sprite of one's own is destroyed whole, so it is asked to remove nobody.
    assert sandboxes.removals == []
    with pytest.raises(ValueError, match="not a login"):
        executor.destroy("../etienne")
    executor.close()


def test_a_sprite_set_up_for_a_deleted_account_is_destroyed(database: Database) -> None:
    api = FakeSprites()
    executor = sprites_executor(api, database)
    real = database.shard_set_up

    def deleted_meanwhile(shard_id: int, url: str, sdk: str, now: datetime) -> Shard | None:
        # As the command line's own executor does, beside the server's.
        database.close_account("etienne", NOW)
        sprites_executor(FakeSprites(), database).destroy("etienne")
        return real(shard_id, url, sdk, now)

    database.create_app("etienne", "shop", NOW)
    database.shard_set_up = deleted_meanwhile  # type: ignore[method-assign]
    with pytest.raises(SandboxFault, match="account was deleted"):
        executor.sandbox("etienne")
    assert api.calls[-1] == ("destroy", "cliquet-etienne")
    assert database.sandbox("etienne") is None and database.shards() == []
    executor.close()


def test_a_deleted_account_gets_no_sprite(database: Database) -> None:
    database.create_app("etienne", "shop", NOW)
    database.close_account("etienne", NOW)
    api = FakeSprites()
    executor = sprites_executor(api, database)
    with pytest.raises(SandboxFault, match="account was deleted, so no sandbox is set up"):
        executor.sandbox("etienne")
    assert api.calls == [] and database.shards() == []
    executor.close()


def test_a_failed_setup_is_said(database: Database) -> None:
    api = FakeSprites()
    api.setup_code = 1
    api.setup_output = "it went boom"
    executor = sprites_executor(api, database)
    with pytest.raises(SandboxError, match="boom"):
        executor.sandbox("etienne")
    # Its record names the Sprite that was made, and says it isn't ready.
    info = database.sandbox("etienne")
    assert info is not None and (info.name, info.ready_at) == ("cliquet-etienne", None)
    executor.close()


def test_a_failed_setup_is_logged_once_as_unexpected(
    settings: Settings, database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    api = FakeSprites()
    api.setup_code = 1
    api.setup_output = "it went boom"
    apps = Apps(settings, database, sprites_executor(api, database), clock=lambda: NOW)
    with pytest.raises(SandboxError, match="boom"), apps.sandbox("etienne"):
        pass
    record = one_unexpected(caplog)
    assert record.name == "cliquet_server.apps"
    assert record.getMessage().startswith(
        "unexpected: etienne's sandbox didn't start: setting up the sandbox failed: it went boom"
    )
    apps.close()


def test_a_sprites_call_that_raises_is_logged_once_as_unexpected(
    settings: Settings,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    api = FakeSprites()
    # Sprites answers a Sprite without its URL: not a `SandboxError`, but Cliquet's failure all
    # the same, told in Cliquet's own words.
    monkeypatch.setattr(api, "create", lambda name: {})
    apps = Apps(settings, database, sprites_executor(api, database), clock=lambda: NOW)
    with (
        pytest.raises(StartFault, match=r"the server failed to start it \(KeyError\)"),
        apps.sandbox("etienne"),
    ):
        pass
    record = one_unexpected(caplog, KeyError)
    assert record.getMessage() == "unexpected: etienne's sandbox didn't start: 'url'"
    apps.close()


def test_a_sandbox_that_doesn_t_start_at_boot_is_logged_once_as_unexpected(
    settings: Settings, database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    api = FakeSprites()
    api.setup_code = 1
    api.setup_output = "it went boom"
    # An owner whose sandbox an older SDK set up: the warm-up sets it up again.
    database.save_sandbox(SandboxInfo("sam", "cliquet-sam", "http://sam", "t", "a" * 64, NOW))
    database.note_apps_used("sam", NOW)
    apps = Apps(settings, database, sprites_executor(api, database), clock=lambda: NOW)
    for owner in apps.warm_up():
        owner.result(timeout=60)
    record = one_unexpected(caplog)
    assert record.getMessage().startswith("unexpected: sam's sandbox didn't start: ")
    assert not [one for one in caplog.records if one.levelno == logging.WARNING]
    apps.close()


def test_sprites_needs_its_token() -> None:
    with pytest.raises(SettingsError, match="CLIQUET_SPRITES_TOKEN"):
        Settings.from_env({"CLIQUET_EXECUTOR": "sprites"})


real_sprite = pytest.mark.skipif(
    not (os.environ.get("CLIQUET_TEST_SPRITES") and os.environ.get("CLIQUET_SPRITES_TOKEN")),
    reason="needs a real Sprite: set CLIQUET_TEST_SPRITES=1 and CLIQUET_SPRITES_TOKEN",
)
"""Each test with it creates a `cliquet-test-…` Sprite, and destroys it even when it fails."""


def _shown_steps() -> logging.Handler:
    """Show the executor's steps to whoever reads a real Sprite's run."""
    import sys

    steps = logging.getLogger("cliquet_server")
    shown = logging.StreamHandler(sys.stdout)
    steps.addHandler(shown)
    steps.setLevel(logging.INFO)
    return shown


@real_sprite
def test_a_real_sprite_runs_an_app(database: Database, sandboxes: FakeSandboxes) -> None:
    import base64

    # This test needs the sandbox's own answers, not the fake ones.
    sandboxes.real = True

    token = os.environ["CLIQUET_SPRITES_TOKEN"]
    prefix = f"cliquet-test-{secrets.token_hex(4)}-"
    api = SpritesApi(token)
    executor = SpritesExecutor(api, database, token, prefix=prefix, sdk_root=SDK)
    name = f"{prefix}etienne"
    started = time.monotonic()
    shown = _shown_steps()
    try:
        client = executor.sandbox("etienne")
        print(f"setup took {time.monotonic() - started:.1f}s")
        # An owner alone on a Sprite has the walls too: their code never runs as the sandbox.
        health = client.health()
        assert (health["launcher"], health["shard"]) == (True, name)
        code = example_code()
        version = version_id(code)
        built = client.put_version("etienne", "shop", version, code)
        assert built.manifest["name"] == "shop"
        files = {key: base64.b64encode(content).decode() for key, content in example_data().items()}
        request = {
            "op": "query",
            "caller": {"id": "t", "role": "owner"},
            "now": NOW.isoformat(),
            "name": "stock",
            "arguments": {},
            "files": files,
        }
        assert len(client.run("etienne", "shop", version, request)["result"]) == 5

        # The policies read back as set, and app code can't reach the network.
        assert api.policy(name, "network") == BUILD_POLICY
        assert api.policy(name, "resources") == RESOURCES_POLICY
        shots = client.pictures("etienne", "shop", version, "staff", example_data(), ["till"])
        assert [shot.view for shot in shots] == ["till", "till"]
        probe = {"app.py": PROBE_APP.encode(), "instructions.md": b"Tries the network.\n"}
        probe_version = version_id(probe)
        client.put_version("etienne", "probe", probe_version, probe)
        reached = client.run(
            "etienne",
            "probe",
            probe_version,
            {**request, "caller": {"id": "t", "role": None}, "name": "reach", "files": {}},
        )
        print(f"example.com from app code: {reached}")
        assert reached["result"]["dns"].startswith("gaierror")
        assert not reached["result"]["https"].startswith("answered")
        assert not reached["result"]["pypi"].startswith("answered")

        # Printed for whoever reads the run: how long does a run take on a Sprite that went cold?
        cold = False
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            sprite = api.get(name)
            if sprite is not None and sprite["status"] == "cold":
                cold = True
                break
            time.sleep(5)
        woken = time.monotonic()
        assert len(client.run("etienne", "shop", version, request)["result"]) == 5
        print(f"run after {'cold' if cold else 'waiting'}: {time.monotonic() - woken:.1f}s")

        # Each executor owns its API client: closing it must not close the one used here.
        again = SpritesExecutor(SpritesApi(token), database, token, prefix=prefix, sdk_root=SDK)
        assert again.sandbox("etienne").health()["ok"] is True
        again.close()
    finally:
        logging.getLogger("cliquet_server").removeHandler(shown)
        try:
            api.destroy(name)
        finally:
            executor.close()


@real_sprite
def test_a_real_sprite_keeps_two_owners_apart(database: Database, sandboxes: FakeSandboxes) -> None:
    import json

    sandboxes.real = True
    token = os.environ["CLIQUET_SPRITES_TOKEN"]
    # A shared Sprite's name is random after the prefix: no two runs pick the same.
    prefix = "cliquet-test-"
    api = SpritesApi(token)
    executor = SpritesExecutor(
        api, database, token, prefix=prefix, owners_per_sprite=2, sdk_root=SDK
    )
    shown = _shown_steps()

    def ask(client: SandboxClient, login: str, query: str, **arguments: Any) -> Any:
        request = {
            "op": "query",
            "caller": {"id": login, "role": None},
            "now": NOW.isoformat(),
            "name": query,
            "arguments": arguments,
            "files": {},
        }
        answer = client.run(login, "probe", version, request)
        assert "result" in answer, answer
        return answer["result"]

    try:
        ann = executor.sandbox("ann")
        bob = executor.sandbox("bob")
        shard = database.shard("ann")
        assert shard is not None and shard.logins == ("ann", "bob")
        name = shard.name
        assert name.startswith("cliquet-test-shard-")
        ann_id, bob_id = (shard.owner_id(login) for login in ("ann", "bob"))
        assert ann_id is not None and bob_id is not None
        health = ann.health()
        assert (health["launcher"], health["shard"]) == (True, name)

        walls = walls_probe()
        probe = {"app.py": walls.PROBE_APP.replace("@SECRET@", f"{SERVICE_HOME}/token").encode()}
        version = version_id(probe)
        for login, client in (("ann", ann), ("bob", bob)):
            client.put_version(login, "probe", version, probe)
        # Each leaves a mark in every place all users may usually write in.
        left = {
            "from-ann": ask(ann, "ann", "leave", mark="from-ann"),
            "from-bob": ask(bob, "bob", "leave", mark="from-bob"),
        }

        # Bob's worker is warm: ann's app now tries every wall around it.
        service = api.exec(name, ["pgrep", "-o", "-u", SERVICE, "-f", "cliquet.cli sandbox"])
        assert service.code == 0, "the sandbox doesn't run as its own user"
        address = api.exec(name, ["hostname", "-I"]).stdout.split()
        found = ask(
            ann,
            "ann",
            "look",
            other=f"{OWNERS}/{bob_id}",
            apps=OWNERS,
            state=LAUNCHER_STATE,
            sprite="/.sprite",
            own=f"{OWNERS}/{ann_id}/probe/{version}",
            port=8080,
            address=address[0] if address else "192.0.2.1",
            service=int(service.stdout.split()[0]),
            launcher=LAUNCHER_PATH,
        )
        print(f"what ann's app found: {json.dumps(found, indent=2)}")
        # What depends on the Sprite's kernel and its sudo is printed, not checked.
        walls.check_walls(found, left, uid=UID_BASE + ann_id, secrets=[shard.token], exact=False)

        # The Sprite refuses a call meant for another shard.
        stale = SandboxClient(
            shard.url,
            shard.token,
            owner_id=ann_id,
            shard=f"{name}-another",
            headers={"Authorization": f"Bearer {token}"},
        )
        with pytest.raises(WrongShard):
            ask(stale, "ann", "leave", mark="stale")
        stale.close()

        # Removing ann leaves bob's apps working, on the same Sprite, and nothing of ann.
        executor.destroy("ann")
        assert api.get(name) is not None
        assert api.exec(name, ["getent", "passwd", f"{USER_PREFIX}{ann_id}"]).code != 0
        assert api.exec(name, ["sudo", "-n", "test", "-e", f"{OWNERS}/{ann_id}"]).code != 0
        assert "from-bob" in ask(bob, "bob", "leave", mark="from-bob")["/tmp"]
        after = database.shard("bob")
        assert after is not None and after.logins == ("bob",) and database.shard("ann") is None
        # Removing the last owner destroys the Sprite.
        executor.destroy("bob")
        assert api.get(name) is None and database.shards() == []
    finally:
        logging.getLogger("cliquet_server").removeHandler(shown)
        try:
            for made in database.shards():
                api.destroy(made.name)
        finally:
            executor.close()


@real_sprite
def test_a_real_sprite_runs_a_member_s_program_as_the_member(
    database: Database, sandboxes: FakeSandboxes
) -> None:
    sandboxes.real = True
    token = os.environ["CLIQUET_SPRITES_TOKEN"]
    api = SpritesApi(token)
    # etienne owns the shop, and sam, who owns no app, shares their Sprite: sam's program
    # runs there as sam's own user, never as etienne's.
    executor = SpritesExecutor(
        api, database, token, prefix="cliquet-test-", owners_per_sprite=2, sdk_root=SDK
    )
    shown = _shown_steps()
    seen: list[str] = []
    try:
        owner = executor.sandbox("etienne")
        code = example_code()
        version = version_id(code)
        owner.put_version("etienne", "shop", version, code)
        request = {
            "op": "query",
            "caller": {"id": "sam", "role": "staff"},
            "now": NOW.isoformat(),
            "name": "stock",
            "arguments": {},
            "files": encoded(example_data()),
        }
        shard = database.shard("etienne")
        assert shard is not None
        name = shard.name

        def answer(call: Call) -> Answer:
            # While sam's program waits for this call, list who runs what on the Sprite.
            listed = api.exec(name, ["ps", "-eo", "uid,args"])
            assert listed.code == 0, listed.stderr
            seen.extend(listed.stdout.splitlines())
            return Returned(owner.run("etienne", "shop", version, request)["result"])

        program = Program("len(app.stock())", (Namespace("app", None),), Limits(30, 256 << 20, 5))
        assert SandboxInterpreter(executor).run("sam", program, answer) == Finished(5)
        shard = database.shard("sam")
        assert shard is not None and shard.name == name and shard.logins == ("etienne", "sam")
        etienne_id, sam_id = (shard.owner_id(login) for login in ("etienne", "sam"))
        assert etienne_id is not None and sam_id is not None
        # Root's launcher starts it, then it runs as a person's user: sam's alone.
        programs = [line.split(None, 1) for line in seen if "cliquet.interpreter" in line]
        print(f"the program's processes: {programs}")
        users = {int(uid) for uid, _ in programs if int(uid) >= UID_BASE}
        assert users == {UID_BASE + sam_id}
        # sam's folder holds no app: only the interpreter ran there.
        found = api.exec(
            name, ["sudo", "-n", "find", f"{OWNERS}/{sam_id}", "-mindepth", "1", "-type", "d"]
        )
        assert found.code == 0 and found.stdout.strip() == "", found
    finally:
        logging.getLogger("cliquet_server").removeHandler(shown)
        try:
            for made in database.shards():
                api.destroy(made.name)
        finally:
            executor.close()


# A service that writes down the names of the headers each request brings, never their values.
HEADER_LOGGER = """\
import json
from http.server import BaseHTTPRequestHandler, HTTPServer


class Logger(BaseHTTPRequestHandler):
    def do_GET(self):
        with open("/home/sprite/headers.jsonl", "a") as log:
            log.write(json.dumps({"path": self.path, "names": sorted(self.headers.keys())}) + "\\n")
        self.send_response(200)
        self.end_headers()


HTTPServer(("0.0.0.0", 8080), Logger).serve_forever()
"""


@real_sprite
def test_a_real_sprite_url_keeps_the_token_from_the_container() -> None:
    import json

    token = os.environ["CLIQUET_SPRITES_TOKEN"]
    name = f"cliquet-test-{secrets.token_hex(4)}-headers"
    api = SpritesApi(token)
    try:
        sprite = api.create(name)
        assert sprite["url_settings"]["auth"] == "sprite"
        api.write(name, "/home/sprite/logger.py", HEADER_LOGGER.encode())
        created = api.exec(
            name,
            [
                "sprite-env",
                "services",
                "create",
                "logger",
                "--cmd",
                "python3",
                "--args",
                "/home/sprite/logger.py",
                "--http-port",
                "8080",
                "--no-stream",
            ],
        )
        assert created.code == 0, created.stdout + created.stderr
        listening = api.exec(
            name,
            [
                "bash",
                "-c",
                "for i in $(seq 60); do curl -sf -m 2 localhost:8080/up && exit 0; "
                "sleep 1; done; exit 1",
            ],
        )
        assert listening.code == 0, "the logger didn't start listening"

        # The server sends the Sprites token to a Sprite's URL, as SpritesExecutor does.
        answer = httpx.get(
            f"{sprite['url']}/from-the-server",
            headers={"Authorization": f"Bearer {token}"},
            timeout=60,
        )
        assert answer.status_code == 200, answer.text[:300]
        logged = api.exec(name, ["cat", "/home/sprite/headers.jsonl"])
        seen = [json.loads(line) for line in logged.stdout.splitlines()]
        arrived = next(entry for entry in seen if entry["path"] == "/from-the-server")
        print(f"headers in the container: {arrived['names']}")
        assert "authorization" not in {header.lower() for header in arrived["names"]}
    finally:
        try:
            api.destroy(name)
        finally:
            api.close()
