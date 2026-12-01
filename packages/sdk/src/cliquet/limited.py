"""The limits of a process that runs app code, set in that process before it runs anything.

The sandbox sets them with `limit`, as `preexec_fn`, where it starts app code as its own user.
Behind the launcher, the owner's own process runs this file, by its path, once it is the
owner's user: `<python> -I -S limited.py <memory> <cpu> <file size> <folder> -- <command...>`,
with `-` for no memory or CPU limit, and no folder. It lowers its limits, which it can only
lower from there, enters the folder, then becomes the command. So this file imports nothing
but the standard library, and every owner's user reads it.
"""

import os
import resource
import sys

CAN_LIMIT_MEMORY = sys.platform != "darwin"
"""Whether this platform can lower a process's memory. macOS can't: `setrlimit` raises
ValueError for RLIMIT_AS, RLIMIT_DATA and RLIMIT_RSS alike, so a worker there runs without."""


def limit(memory: int | None, cpu: int | None, file_size: int) -> None:
    """Allow this process at most `memory` bytes of address space, where the platform can, and
    `cpu` seconds of CPU, None for no limit, files of at most `file_size` bytes, and no core."""
    if memory is not None and CAN_LIMIT_MEMORY:
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    if cpu is not None:
        # A soft limit only: a warm worker raises its own before each call.
        _, hard = resource.getrlimit(resource.RLIMIT_CPU)
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, hard))
    resource.setrlimit(resource.RLIMIT_FSIZE, (file_size, file_size))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def main(argv: list[str]) -> None:
    """Set the limits `argv` gives, enter its folder, and become its command."""
    memory, cpu, file_size, folder, separator, *command = argv
    if separator != "--" or not command:
        raise SystemExit("usage: limited.py <memory> <cpu> <file size> <folder> -- <command...>")
    limit(None if memory == "-" else int(memory), None if cpu == "-" else int(cpu), int(file_size))
    if folder != "-":
        os.chdir(folder)
    os.execv(command[0], command)


if __name__ == "__main__":
    main(sys.argv[1:])
