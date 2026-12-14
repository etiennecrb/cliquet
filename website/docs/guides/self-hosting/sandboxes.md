---
icon: lucide/box
description: "Run each person's apps and programs in a Fly Sprite or a Docker container, and what each keeps apart."
---

# Sandboxes

Your server runs apps' code, and agents' programs, in sandboxes, never in the server process. Choose the sandbox with `CLIQUET_EXECUTOR`: `sprites`, `docker` or `local`. [Architecture](../architecture.md#the-sandbox) describes what a sandbox keeps away from your data.

| Executor | Where an owner's apps run | For |
| --- | --- | --- |
| `sprites` | A Fly Sprite, a small virtual machine, for one owner or shared by several | Any server, such as app.cliquet.dev |
| `docker` | A Docker container for each owner, on the server's own host | A Linux host that holds nothing else |
| `local` | None: apps run as the server's own processes | Your own apps, on your own machine |

## Each person's sandbox

Each person's code runs only in their own sandbox. An owner's sandbox runs their apps. A [program](../../agents.md#programs) runs in the sandbox of the person who sent it, never in the app owner's, so a member's program can't reach the owner's apps' code.

A person who owns no app gets a sandbox the first time they send a program. It is set up as an owner's is, but holds no app: only the interpreter that runs programs. The program waits up to 20 seconds for it, then runs. If setup takes longer, as a Sprite's does, the program is answered that their sandbox is being set up, and to send it again in a minute. At boot, the server sets up the sandbox of each person who sent one in the last `CLIQUET_WARM_DAYS` days, as it does an owner's.

What it costs, by executor:

- **`sprites`:** with one owner per Sprite, a Sprite of their own, set up in about a minute. A Sprite costs storage all month, for Python, the SDK and Chromium, and computing time only while it runs. With Sprites shared, a seat on one, with a Unix user of its own and nothing more stored: the person counts toward `CLIQUET_SPRITES_OWNERS_PER_SPRITE` as an owner does.
- **`docker`:** a container of their own, with its two volumes, its Python environment and an empty folder for apps. It may use `CLIQUET_SANDBOX_MEMORY_MB` of memory, and stops after `CLIQUET_SANDBOX_IDLE_SECONDS` unused. [What a container costs](#what-a-container-costs) gives one run's figures.
- **`local`:** nothing more: the one sandbox runs every program, each in a process of its own.

A program's run counts as its sender's [sandbox time](operations.md#sandbox-time), and each action or query it calls as the app owner's.

## Fly Sprites

Set `CLIQUET_EXECUTOR=sprites`, and give the server a Sprites organization token, `CLIQUET_SPRITES_TOKEN`, as a secret. The server can run anywhere: only its Sprites run on Fly. By default each owner has a Sprite of their own: see [Owners on one Sprite](#owners-on-one-sprite).

A Sprite keeps no data, so the server can make one again at any time. It does when a new owner needs one, or a person sends their first program, and after each deploy that changes the SDK's code: setting one up takes about a minute, and its owners' apps are built again on it. At boot, the server sets up, four at a time, the Sprites of the owners who used Cliquet in the last `CLIQUET_WARM_DAYS` days, 7 by default, most recent first. Any other Sprite is set up on the first request of one of its owners. Meanwhile, an app that isn't ready answers that it is starting, and its pages open by themselves once it is.

Before it writes anything to a new Sprite, the server sets two of its policies, and reads them back:

- **Network:** while it is set up, only the hosts setup needs: PyPI, uv's Python downloads, Ubuntu's mirrors, Playwright's hosts and `storage.googleapis.com`. Once the sandbox answers, nothing, DNS included.
- **Resources:** a memory limit of 8 GB, Fly's default. Reaching it restarts the Sprite, for every owner on it.

If a policy can't be set, or reads back differently, the server doesn't use the Sprite. The server downloads the packages a version needs from PyPI into `/data/wheels/`, at most 2 GB, and sends the Sprite the ones it lacks.

The log says how long each step took, with lines such as `cliquet-server: sandbox cliquet-sam: sandbox answered after 52.3 s`.

### Owners on one Sprite

In a Sprite, the sandbox service runs as a Unix user of its own. It starts each owner's code as that owner's own Unix user, through a launcher that root owns and the service calls with `sudo`. Each start gets its own network, mount, PID and IPC namespaces.

An owner's code can't read or change another owner's code, or see its processes. It can't reach the service, its token, the network or the Sprite's own controls. Every Sprite is set up this way, whatever the setting.

`CLIQUET_SPRITES_OWNERS_PER_SPRITE` says how many owners share one Sprite, from 1 to 1000:

- **With 1,** the default, each owner has a Sprite of their own, named `<prefix><login>`.
- **Above 1,** owners share Sprites named `<prefix>shard-<random>`. A new owner joins a shared Sprite with room, or a new one when none has.

The prefix is `CLIQUET_SPRITES_PREFIX`. After you change the setting, restart the server. It brings the Sprites in line in the background, and no data is lost, since a Sprite holds none:

- **With sharing on,** the server destroys each owner's own Sprite, and assigns the owner to a shared one at their next call.
- **A Sprite with more owners than the setting** sheds the extra ones, who are assigned again at their next call.

### What sharing gives up

Owners who share a Sprite share its kernel, CPU, memory and disk:

- **The kernel:** a kernel exploit in one owner's app reaches the others'.
- **The service and the launcher:** they keep owners apart. A breach of either exposes every owner on that Sprite, and a forged write for any app called there would be kept.
- **Memory:** reaching the Sprite's memory limit restarts it for every owner on it. A Sprite keeps at most 6 warm workers per owner, and 40 in all. A warm worker is a process that keeps one version of an app ready.

The Sprite stays the boundary around your server and its secrets. App code never runs in the server process, and the server checks everything a sandbox sends back. [Sandbox time](operations.md#sandbox-time) is still counted per person.

## Docker containers

On a Linux machine with Docker, the server can give each owner a container instead. Owners never share a container, and it has no launcher. The container has no network at all: the server reaches it over a Unix socket, with the token it started it with. Build the sandbox image from the repository's root, and start the server with the executor:

```bash
docker build -f docker/sandbox.Dockerfile -t cliquet-sandbox:latest .
CLIQUET_EXECUTOR=docker CLIQUET_DATA_DIR=/srv/cliquet cliquet-server run
```

!!! warning "The server holds the Docker socket"
    The Docker socket can do anything on its machine. Run the server on a host that holds nothing else, and never publish the socket.

A container has no network, no capability and no new privilege, runs as a user of its own with a read-only system and a scratch folder in memory, and may use `CLIQUET_SANDBOX_MEMORY_MB` of memory. It shares the host's kernel, which a Sprite doesn't. Its Python environment and its app versions live in volumes of its own, `<prefix><owner>-venv` and `<prefix><owner>-root`. The containers the server makes carry the label `cliquet.sandbox=1`, and so do their volumes, except those an older server made.

A container is made the first time its owner needs it, and made again when the SDK's code or its limits change. One unused for `CLIQUET_SANDBOX_IDLE_SECONDS` is stopped, and the next call starts it again. At boot, the server removes the containers and volumes of owners it no longer has.

[Settings](settings.md#docker-containers) lists the image, the sockets' folder and the other Docker settings, with their defaults.

- **Two servers on one daemon** need different prefixes: at boot, a server removes the containers of its prefix that it doesn't know.
- **The daemon must be on the server's machine**, since a Unix socket can't cross to another one. On macOS and Windows, Docker Desktop keeps its daemon in a virtual machine, so there the server must run in a container too.
- **Keep the sockets' folder short**, such as `/srv/cliquet/sockets`: a Unix socket's path is at most 100 bytes.
- **A server in a container** keeps the sockets' folder in a Docker volume. Mount the volume at `CLIQUET_SANDBOX_SOCKETS` in the server's container, and name it in `CLIQUET_SANDBOX_SOCKETS_VOLUME`. Each sandbox then mounts only its owner's folder of it, never another owner's socket. This needs Docker Engine 26 or later: an older daemon refuses to make the container. [Run with Docker Compose](compose.md) sets it all up.

### What a container costs

One run measured four people's containers on a GitHub runner on 2026-12-14, with 4 CPUs, Docker 29.4.2 and cgroup v2. Sam owns the meeting rooms and builds apps. Alex, Robin and Noor own no app and only send programs. These figures are that one run's:

| Each person's container | Alex's, Robin's or Noor's | Sam's |
| --- | --- | --- |
| Memory at rest, while running | 49 MiB | 147 MiB |
| Memory at work, at most | 91 MiB, running a program of 300 calls | 190 MiB, running one such program and answering the calls of all four at once. 518 MiB, drawing a screenshot |
| Memory at its peak, file cache included | 99 MiB | 591 MiB |
| Disk, its two volumes | 83 MiB, with no app | 143 MiB, with one app |

Memory is counted as `docker stats` counts it: what the container uses, less the file cache the kernel can take back. At work, it was read every 0.2 seconds. The peak is the kernel's own count since the container started. A stopped container uses no memory, only its disk. Each container could use 2048 MiB, the default of `CLIQUET_SANDBOX_MEMORY_MB`, and none had its CPU capped.

Beside the containers, the host keeps the sandbox image once: Docker reports 391 MiB. The server's process, run from a checkout, used 174 MiB of memory once started, and 209 MiB at its peak.

- **Setup.** Each member's first program was answered in 3.2 to 3.3 seconds, setup of their container included. `cliquet-server import` set up Sam's container and built the app in 7.5 seconds.
- **Wake.** A container stopped through Docker was awake again in 1.3 seconds. Robin's next program was answered in 2.2 seconds. Alex's, which called Sam's stopped app, took 3.3 seconds.

The run didn't measure Docker's own processes, the warm-up as the server starts, several owners, or setups at once. To measure your own host, build the sandbox image, then run `uv run python scripts/measure-sandboxes.py` from the repository's root, on Linux. It prints these figures as tables, then removes what it made. The repository's **Integration: Docker** workflow, run by hand from its **Actions** tab, runs it too. Its step **Measure what a few people cost** shows the tables in the run's summary.

## Local, for development

With `CLIQUET_EXECUTOR=local`, apps run as processes of the server itself, on its machine. Use it only for your own apps, on your own machine. A server with a public `CLIQUET_BASE_URL` refuses to start with it, unless `CLIQUET_ALLOW_REMOTE_LOCAL_EXECUTOR=1` allows a short demo of your own apps.

Without a sign-in provider, a development login signs everyone in as one login:

```text
CLIQUET_DEV_LOGIN=<login>
CLIQUET_ALLOW_REMOTE_DEV_LOGIN=1
```

On a public server, this is an open door: anyone can build as that login. Use it only for a short demo with made-up data, then delete the server and its data.
