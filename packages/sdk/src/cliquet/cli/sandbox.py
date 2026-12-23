"""`cliquet sandbox`: the service that keeps versions of apps, on an address or a unix socket."""

import contextlib
import os
import socket
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from starlette.applications import Starlette


def clear_socket(path: str) -> str | None:
    """Remove the socket an earlier sandbox left there, or say why this path can't be bound."""
    here = Path(path)
    if here.is_socket():
        here.unlink()
        return None
    if here.exists():
        return f"{path} is not a socket: remove it, or give --uds another path"
    return None


def serve_sandbox(
    root: Path,
    host: str,
    port: int,
    uds: str | None,
    launcher: Path | None = None,
    shard: str | None = None,
) -> int:
    """Serve the sandbox, which builds versions and keeps their workers warm.

    On a unix socket it always takes a token: an address has 127.0.0.1 to fall back on. With
    `launcher`, each owner's apps run as a user of their own, and with `shard`, a request for
    another shard is refused.
    """
    import uvicorn

    from cliquet.launcher import launcher_command
    from cliquet.sandbox import create_sandbox

    token = os.environ.get("CLIQUET_SANDBOX_TOKEN")
    command = None
    if launcher is not None:
        if not launcher.is_file():
            print(
                f"cliquet: there is no launcher at {launcher}. Install the one "
                "cliquet.launcher.launcher_script writes, as root, and run its setup.",
                file=sys.stderr,
            )
            return 1
        command = launcher_command(launcher.resolve())
        # The owners' own users read the versions this process writes.
        os.umask(0o022)

    def app() -> Starlette:
        return create_sandbox(root, token, launcher=command, shard=shard)

    address = f"http://{host}:{port}" if uds is None else f"the socket {uds}"
    if not token and (uds is not None or host not in ("127.0.0.1", "localhost")):
        where = host if uds is None else uds
        print(f"cliquet: set CLIQUET_SANDBOX_TOKEN to listen on {where}", file=sys.stderr)
        return 1
    problem = None if uds is None else clear_socket(uds)
    if problem is not None:
        print(f"cliquet: {problem}", file=sys.stderr)
        return 1
    how = "" if command is None else ", each owner's apps as a user of their own"
    print(
        f"cliquet sandbox: listening on {address}, keeping versions in {root}{how}",
        file=sys.stderr,
    )
    if uds is None:
        uvicorn.run(app(), host=host, port=port, log_level="warning")
        return 0
    # The socket is bound here, not by uvicorn: uvicorn opens up its permissions, and a folder
    # shared with the host, as Docker's is, can refuse that. The server's own token is what keeps
    # the sandbox to itself.
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(uds)
    if command is None:
        # Never with a launcher: an owner's user would reach the socket by its path.
        with contextlib.suppress(OSError):
            os.chmod(uds, 0o666)
    uvicorn.Server(uvicorn.Config(app(), log_level="warning")).run(sockets=[sock])
    return 0
