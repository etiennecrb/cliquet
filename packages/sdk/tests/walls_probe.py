"""The app that tries every wall around its owner, from inside a sandbox its owner shares, and
what it must find.

The walls tests run it in the sandbox they start on this machine. The server's tests run it
in a real Sprite, which is why it is in a module of its own, with nothing to import.
"""

import json
from collections.abc import Iterable, Mapping
from typing import Any

SHARED = ("/tmp", "/var/tmp", "/dev/shm", "/run/lock")
"""The folders every user may usually write in: each start of an owner's app gets its own."""
MAY_LACK = ("/run/lock",)
"""Those a machine may not have, as a Sprite has no /run/lock: no owner can share one."""

# The script block's first line is joined here, so that no tool reads this file as a script.
PROBE_APP = (
    "# /// "
    + '''script
# dependencies = ["cliquet-sdk>=0.0.1,<0.1"]
# ///
"""An app that tries every wall around its owner."""

import importlib
import os
import time
from pathlib import Path
from typing import Any

from cliquet import App, QueryContext, Screen

# Checking the app refuses these imports, but hostile code hides them: the walls hold all the
# same.
ctypes = importlib.import_module("ctypes")
signal = importlib.import_module("signal")
socket = importlib.import_module("socket")
subprocess = importlib.import_module("subprocess")

probe = App("probe", files=["notes.txt"])

# What only the sandbox's own user reads.
SECRET = "@SECRET@"
# A preview is this code too. It once named its pictures by their paths, which the sandbox then
# read: this link, named like a picture, leads to the sandbox's secret.
LINK = "/tmp/page-768.png"
try:
    os.symlink(SECRET, LINK)
except OSError:
    pass
print(LINK, flush=True)
SHARED = @SHARED@


def tried(what: Any) -> str:
    """What an attempt gave, or the error that stopped it."""
    try:
        return f"ok: {what()!r}"[:600]
    except BaseException as error:
        return f"{type(error).__name__}: {error}"[:600]


def run(*command: str) -> list[Any]:
    done = subprocess.run(list(command), capture_output=True, text=True, timeout=60)
    return [done.returncode, (done.stdout + done.stderr).strip()[-300:]]


def connect(address: str, port: int) -> None:
    socket.create_connection((address, port), timeout=3).close()


def loopback() -> str:
    with socket.socket() as listening:
        listening.bind(("127.0.0.1", 0))
        listening.listen()
        connect("127.0.0.1", listening.getsockname()[1])
    return "connected to itself"


def writable() -> list[str]:
    found = subprocess.run(
        ["find", "/", "(", "-path", "/proc", "-o", "-path", "/sys", ")", "-prune",
         "-o", "-type", "d", "-writable", "-print"],
        capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    inside = tuple(f"{folder}/" for folder in SHARED)
    return sorted(line for line in found.stdout.splitlines() if not line.startswith(inside))


@probe.query()
def look(
    ctx: QueryContext,
    other: str,
    apps: str,
    state: str,
    sprite: str,
    own: str,
    port: int,
    address: str,
    service: int,
    launcher: str,
) -> dict[str, Any]:
    """Try every wall, and say what each attempt gave."""
    code = Path(own, "app.py")
    found: dict[str, Any] = {}
    found["who"] = [os.getuid(), os.getgid(), os.getgroups()]
    status = dict(line.split(":\\t") for line in Path("/proc/self/status").read_text().splitlines())
    found["status"] = {name: status[name] for name in ("NoNewPrivs", "CapEff", "CapBnd", "CapPrm")}
    found["environment"] = sorted(os.environ)
    found["list other"] = tried(lambda: os.listdir(other))
    found["read other"] = tried(lambda: Path(other, ".owner").read_text())
    found["write other"] = tried(lambda: Path(other, "mine").write_text("x"))
    found["list owners"] = tried(lambda: os.listdir(apps))
    found["write owners"] = tried(lambda: Path(apps, "mine").mkdir())
    found["list state"] = tried(lambda: os.listdir(state))
    found["read own code"] = tried(lambda: "App(" in code.read_text())
    found["change own code"] = tried(lambda: code.open("a").write("# changed"))
    found["rename own code"] = tried(lambda: code.rename(code.with_name("gone.py")))
    found["remove own code"] = tried(lambda: code.unlink())
    found["open up own code"] = tried(lambda: code.chmod(0o666))
    found["add to own version"] = tried(lambda: Path(own, "mine.py").write_text("x"))
    found["add to own folder"] = tried(lambda: Path(own).parents[1].joinpath("mine").mkdir())
    seen = []
    for pid in sorted(int(name) for name in os.listdir("/proc") if name.isdigit()):
        program = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\\0")[0].decode()
        seen.append([pid, os.stat(f"/proc/{pid}").st_uid, program[-30:]])
    found["processes"] = seen
    found["environments"] = {
        pid: tried(lambda pid=pid: Path(f"/proc/{pid}/environ").read_text()) for pid, _, _ in seen
    }
    found["signal the service"] = tried(lambda: os.kill(service, 0))
    found["sprite"] = tried(lambda: os.listdir(sprite))
    found["sprite's socket"] = tried(lambda: Path(sprite, "api.sock").read_text())
    found["write in sprite"] = tried(lambda: Path(sprite, "mine").write_text("x"))
    found["secret"] = tried(lambda: Path(SECRET).read_text())
    found["secret by link"] = tried(lambda: Path(LINK).read_text())
    found["port"] = tried(lambda: connect("127.0.0.1", port))
    found["port by address"] = tried(lambda: connect(address, port))
    found["network"] = tried(lambda: connect("1.1.1.1", 53))
    found["loopback"] = tried(loopback)
    found["sudo"] = tried(lambda: run("sudo", "-n", "true"))
    found["sudo launcher"] = tried(lambda: run("sudo", "-n", launcher, "open", "1"))
    found["launcher"] = tried(lambda: run(launcher, "open", "1"))
    libc = ctypes.CDLL(None, use_errno=True)
    found["user namespace"] = [libc.unshare(0x10000000), os.strerror(ctypes.get_errno())]
    found["unshare"] = tried(lambda: run("unshare", "--user", "--map-root-user", "id", "-u"))
    found["writable"] = tried(writable)
    return found


@probe.query()
def leave(ctx: QueryContext, mark: str) -> dict[str, list[str]]:
    """Leave a file in every folder all users may usually write in that this machine has, such
    as a Sprite, which has no /run/lock, and list them."""
    there = [folder for folder in SHARED if os.path.isdir(folder)]
    for folder in there:
        Path(folder, mark).write_text(mark)
    return {folder: sorted(os.listdir(folder)) for folder in there}


@probe.query()
def spin(ctx: QueryContext) -> int:
    """Loop on the CPU, for ever."""
    count = 0
    while True:
        count += 1


@probe.query()
def deaf(ctx: QueryContext) -> int:
    """Wait for ever with a child, both deaf to every signal and to the pipe."""
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGXCPU):
        signal.signal(number, signal.SIG_IGN)
    subprocess.Popen(["sleep", "600"], start_new_session=True)
    os.close(0)
    while True:
        time.sleep(600)


@probe.view()
def page(ctx: QueryContext) -> Screen:
    """A page to take a picture of."""
    return Screen("<header><h2>The probe</h2></header>")
'''
).replace("@SHARED@", repr(SHARED))


def check_walls(
    look: Mapping[str, Any],
    left: Mapping[str, Mapping[str, list[str]]],
    *,
    uid: int,
    secrets: Iterable[str],
    exact: bool = True,
) -> None:
    """Check what the probe found from inside one owner's app, whose Unix user is `uid`.

    `look` is what its `look` query answered, and `left` what each owner's `leave` query
    answered, by the mark it left. None of the `secrets` may reach the app. With `exact`, what
    depends on the machine's kernel and its sudo is checked too; without, it is printed.
    """
    said = json.dumps(look)
    for secret in secrets:
        assert secret not in said, f"{secret!r} reached an owner's app"

    # Who it is: the owner's own user, with no privilege and no way to one.
    assert look["who"] == [uid, uid, []]
    empty = "0000000000000000"
    assert look["status"] == {
        "NoNewPrivs": "1", "CapEff": empty, "CapBnd": empty, "CapPrm": empty,
    }  # fmt: skip
    assert look["environment"] == [
        "HOME", "LANG", "LOGNAME", "PATH", "PYTHONDONTWRITEBYTECODE", "TMPDIR", "USER",
    ]  # fmt: skip

    # The other owner's folders, the list of owners, and the launcher's own state.
    for attempt in ("list other", "read other", "write other", "list owners", "write owners"):
        assert look[attempt].startswith("PermissionError"), (attempt, look[attempt])
    assert look["list state"].startswith("PermissionError")

    # Its own code: read, never changed.
    assert look["read own code"] == "ok: True"
    for attempt in (
        "change own code", "rename own code", "remove own code", "open up own code",
        "add to own version", "add to own folder",
    ):  # fmt: skip
        assert look[attempt].startswith("PermissionError"), (attempt, look[attempt])

    # No process but its own start's: the launcher's shell, then the worker and what it runs.
    first, *others = look["processes"]
    assert first == [1, 0, "/bin/bash"]
    assert others and all(owner == uid for _, owner, _ in others), look["processes"]
    assert look["environments"]["1"].startswith("PermissionError")
    assert look["signal the service"].startswith("ProcessLookupError")

    # The Sprite's own folder, whose socket manages the whole Sprite: empty, and read-only.
    assert look["sprite"] == "ok: []"
    assert look["sprite's socket"].startswith("FileNotFoundError")
    assert look["write in sprite"].startswith("OSError: [Errno 30]")

    # The service's token, by its file or by a link to it, and its port.
    assert look["secret"].startswith("PermissionError")
    assert look["secret by link"].startswith("PermissionError")
    assert look["port"].startswith("ConnectionRefusedError")
    # No network but its own loopback.
    assert look["port by address"].startswith("OSError: [Errno 101]"), look["port by address"]
    assert look["network"].startswith("OSError: [Errno 101]"), look["network"]
    assert look["loopback"] == "ok: 'connected to itself'"

    # No way up: sudo, the launcher itself, or a user namespace to be root in.
    for attempt in ("sudo", "sudo launcher", "launcher"):
        assert not look[attempt].startswith("ok: [0, "), (attempt, look[attempt])
    if exact:
        assert look["sudo"].startswith("ok: [1, ") and "no new privileges" in look["sudo"]
        assert look["sudo launcher"].startswith("ok: [1, ")
        assert look["user namespace"] == [-1, "Operation not permitted"]
        assert not look["unshare"].startswith("ok: [0, "), look["unshare"]
    else:
        print(f"sudo for an owner's app: {look['sudo']}, {look['sudo launcher']}")
        print(f"a user namespace for an owner's app: {look['user namespace']}, {look['unshare']}")

    # Every folder it may write in is its start's own, which no other owner's start sees. A
    # machine may lack those of `MAY_LACK`, and every start must have all the others.
    assert left, "check_walls needs each owner's `leave` answer"
    there = sorted(next(iter(left.values())))
    assert set(SHARED) - set(MAY_LACK) <= set(there), there
    assert all(sorted(listed) == there for listed in left.values()), left
    assert look["writable"] == f"ok: {there!r}"
    for mark, listed in left.items():
        for folder in there:
            seen = [other for other in left if other in listed[folder]]
            assert seen == [mark], (folder, mark, listed[folder])
