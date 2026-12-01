"""The launcher: the root-owned script that starts an owner's app code as that owner's own user.

When owners share a sandbox, the sandbox service runs as a user of its own and starts every
process that runs app code through this script, with `sudo`. The script gives each owner a Unix
user, numbered from the owner's ID, and each start its own network, mount, PID and IPC
namespaces. It is the wall between owners, with the service that calls it, so the service only
ever hands it a verb, a digits-only ID and, for `enter`, the command to run once the privileges
are gone. Every path root touches comes from that ID and from the folders written into the
script when root installed it.

What the wall does not hold: the kernel, the CPU, the memory and the disk are shared, so a
kernel exploit in one owner's app reaches the others'.
"""

import os
import re
from collections.abc import Sequence
from pathlib import Path

UID_BASE = 100_000
"""An owner's Unix user and group have this number plus the owner's ID."""
USER_PREFIX = "cliquet-"
"""An owner's Unix user and group are named this, then the owner's ID."""
PROCESS_LIMIT = 1024
"""The processes and threads an owner's user may have at once, over all its starts."""
MASKED = ("/.sprite",)
"""What every start finds empty and read-only, whatever is there: a Sprite's own folder, whose
socket any user may write to, and which manages the whole Sprite."""
SERVICE = "cliquet"
"""The user the sandbox service runs as, where it has one of its own."""
ROOT_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
"""Where the launcher, and the service when it starts it, find root's own programs."""
APP_PATH = "/usr/local/bin:/usr/bin:/bin"
"""The PATH of every process that runs app code."""
APP_LANG = "C.UTF-8"
"""The LANG of every process that runs app code."""

# What a path or a user's name may be made of, to be written into the script as it is.
_PATH = re.compile(r"/[A-Za-z0-9._/-]*")
_USER = re.compile(r"[a-z_][a-z0-9_-]*")

_SCRIPT = r"""#!/bin/bash
# The Cliquet launcher, written from cliquet/launcher.py: edit it there.
#
#   setup                    make the folders, and list the folders every user may write in
#   open <id>                make owner <id>'s user and folder, and print the folder
#   enter <id> <command...>  run the command as owner <id>, in namespaces of its own
#   remove <id>              remove owner <id>: processes, files, user, group and folders
#
# Root runs it, for the sandbox service. <id> is all that names an owner, and it is checked
# here: nothing else the caller says names a path root acts on, a user, or an option of a
# program root runs. The command and its arguments run only once the privileges are gone.
set -euo pipefail
export PATH=@ROOT_PATH@
umask 022
apps=@APPS@
state=@STATE@
service=@SERVICE@

fail() {
	echo "cliquet-launcher: $*" >&2
	exit 64
}

verb=${1-}
if [ "$verb" = setup ]; then
	[ $# -eq 1 ] || fail "setup takes no argument"
	# Owners pass through the apps folder without listing it. The state is root's alone.
	install -d -o root -g root -m 0711 "$apps"
	install -d -o root -g root -m 0700 "$state" "$state/scratch" "$state/jail"
	# A folder every user may write in is one two owners would share. Each start gets its own
	# /tmp, /var/tmp, /dev/shm and, where the machine has one, /run/lock, and finds the others
	# listed here covered: the topmost of each tree, so that no folder on the way to one is an
	# owner's to rename.
	find / \( -path /proc -o -path /sys -o -path /tmp -o -path /var/tmp \
		-o -path /dev/shm -o -path /run/lock -o -path "$apps" -o -path "$state"@PRUNED@ \) -prune \
		-o -type d -perm -0002 -print0 -prune > "$state/shared.new" 2>/dev/null || true
	mv -f "$state/shared.new" "$state/shared"
	exit 0
fi

id=${2-}
case $verb in
open | remove) [ $# -eq 2 ] || fail "$verb takes the owner's ID and nothing else" ;;
enter) [ $# -ge 3 ] || fail "enter takes the owner's ID, then the command to run" ;;
*) fail "the verb is setup, open, enter or remove" ;;
esac
# The ID is checked before it names a user, a folder or a number. A leading zero would be read
# as octal, and give two IDs one number.
case $id in '' | *[!0-9]* | 0?* | ??????????*)
	fail "the owner's ID must be digits only, at most nine, with no leading zero"
	;;
esac
[ -r "$state/shared" ] || fail "run the launcher's setup first: $state/shared is missing"
user=@PREFIX@$id
uid=$((@BASE@ + id))
home=$apps/$id
runs=$state/scratch/$id

ensure() {
	# The user and its group share the number. The -K keys widen the ranges of login.defs, which
	# would otherwise refuse the number, and give the user no range of other users' numbers.
	# Two starts may make them at once: the one that loses finds them made.
	getent group "$user" >/dev/null ||
		groupadd -K GID_MAX=2000000000 --gid "$uid" "$user" ||
		getent group "$user" >/dev/null
	getent passwd "$user" >/dev/null ||
		useradd -K UID_MAX=2000000000 -K SUB_UID_COUNT=0 -K SUB_GID_COUNT=0 --no-log-init \
			--uid "$uid" --gid "$uid" --home-dir /nonexistent --no-create-home \
			--shell /usr/sbin/nologin "$user" ||
		getent passwd "$user" >/dev/null
	# The owner's versions: the service writes them, the owner's group reads them, nobody else.
	install -d -o "$service" -g "$uid" -m 0750 "$home"
}

if [ "$verb" = open ]; then
	ensure
	printf '%s\n' "$home"
	exit 0
fi

if [ "$verb" = remove ]; then
	for _ in 1 2 3 4 5 6 7 8 9 10; do
		pkill -KILL -u "$uid" || break
		sleep 0.1
	done
	# What the user left anywhere else on the disk goes before the user does, but a folder of
	# its that holds another's file, which cannot go: it becomes root's.
	find / -xdev -uid "$uid" \( -delete -o -exec chown -h root:root {} + \) 2>/dev/null || true
	if getent passwd "$user" >/dev/null; then userdel -f "$user"; fi
	if getent group "$user" >/dev/null; then groupdel "$user"; fi
	rm -rf -- "$home" "$runs"
	exit 0
fi

# enter: one start. Its scratch folder is on the disk, under a folder only root enters: the
# owner reaches it as /tmp from inside the start, and by no path from anywhere else. So root
# never follows a path inside a folder the owner's user owns, and removes the scratch only
# once the start is over and nothing can change it.
shift 2
ensure
run=
child=
stopped=
interrupted=
cleanup() {
	if [ -n "$run" ]; then rm -rf -- "$run"; fi
}
stop() {
	# The service stops one start by signalling this script, or the sudo that relays to it.
	# Killing the first process of the start's PID namespace kills every process in it.
	stopped=1
	interrupted=1
	if [ -n "$child" ]; then
		pkill -KILL -P "$child" 2>/dev/null || kill -KILL "$child" 2>/dev/null || true
	fi
}
trap cleanup EXIT
trap stop TERM INT HUP
install -d -o root -g root -m 0700 "$runs"
# Each start holds a lock on its scratch folder for as long as it lasts. A folder nobody holds
# was left by a start that ended without removing it, a restart of the machine say: it goes now.
exec 8<"$runs"
flock 8
for old in "$runs"/*/; do
	if [ -d "$old" ] && flock -n "$old" true; then rm -rf -- "$old"; fi
done
run=$(mktemp -d "$runs/XXXXXXXXXX")
exec 9<"$run"
flock 9
exec 8<&-
install -d -o "$uid" -g "$uid" -m 0700 "$run/tmp"

# As root in the new namespaces. The root folder is first mounted again in the jail, where
# the start will live, entered with chroot: it sees the same files there, but the kernel refuses
# a new user namespace to a process whose root is not its mount namespace's. In it: a network
# with only loopback, the scratch folder as /tmp and /var/tmp, a /dev/shm of its own and, where
# the machine has one (a Sprite has none), a /run/lock of its own, and every other folder all
# users may write in covered, empty and read-only. Then the
# user, with no way back to privileges, a process limit and a fixed environment. This shell
# stays as the start's first process: the kernel ignores the signal of a limit, as any other,
# sent to the first process of a PID namespace.
inner='
	set -euo pipefail
	user=$1 uid=$2 tmp=$3
	shift 3
	ip link set lo up || echo "cliquet-launcher: no loopback" >&2
	root=@STATE@/jail
	if ! mount --rbind / "$root"; then
		root=
		echo "cliquet-launcher: user namespaces stay allowed" >&2
	fi
	if [ -d "$root/dev/shm" ]; then
		mount -t tmpfs -o nosuid,nodev,mode=1777,size=64m cliquet-shm "$root/dev/shm"
	fi
	if [ -d "$root/run/lock" ]; then
		mount -t tmpfs -o nosuid,nodev,noexec,mode=1777,size=1m cliquet-lock "$root/run/lock"
	fi
	mask() {
		mount -t tmpfs -o ro,mode=0555,size=4k cliquet-mask "$1"
	}
	for masked in @MASKED@; do
		if [ -e "$root$masked" ]; then mask "$root$masked"; fi
	done
	while IFS= read -r -d "" shared; do
		if [ -d "$root$shared" ]; then mask "$root$shared"; fi
	done < @STATE@/shared
	# From inside the scratch folder, so that covering /tmp cannot hide it first.
	cd "$tmp"
	if [ -d "$root/var/tmp" ]; then mount --bind . "$root/var/tmp"; fi
	mount --bind . "$root/tmp"
	ulimit -u @PROCESSES@
	chroot "${root:-/}" \
		setpriv --reuid="$uid" --regid="$uid" --clear-groups \
		--no-new-privs --bounding-set=-all --inh-caps=-all \
		env -i HOME=/tmp USER="$user" LOGNAME="$user" PATH=@APP_PATH@ \
		LANG=@APP_LANG@ TMPDIR=/tmp PYTHONDONTWRITEBYTECODE=1 "$@" <&0 9<&- &
	status=0
	wait $! 2>/dev/null || status=$?
	exit "$status"
'
[ -z "$stopped" ] || exit 143
unshare --net --mount --pid --ipc --fork --mount-proc --kill-child \
	/bin/bash -c "$inner" cliquet-launcher "$user" "$uid" "$run/tmp" "$@" <&0 &
child=$!
if [ -n "$stopped" ]; then stop; fi
# A signal this script traps interrupts `wait`, which then answers before the start is over:
# wait again, until no signal came meanwhile.
while :; do
	interrupted=
	status=0
	wait "$child" 2>/dev/null || status=$?
	[ -n "$interrupted" ] || break
done
exit "$status"
"""


def launcher_script(
    apps: Path,
    state: Path,
    service: str = SERVICE,
    *,
    masked: Sequence[str | Path] = MASKED,
) -> str:
    """The launcher's text, for root to install where only root writes.

    `apps` holds each owner's folder, `apps/<id>`, and `state` what only root reads: each
    start's scratch folder and the list of folders to cover. `service` is the user the sandbox
    service runs as, who owns the owners' folders. Each start finds the `masked` folders empty.
    """
    if not _USER.fullmatch(service):
        raise ValueError(f"{service} isn't a user's name the launcher can be written with")
    paths = {
        "@APPS@": _path(apps),
        "@STATE@": _path(state),
        "@MASKED@": " ".join(_path(one) for one in masked),
        "@PRUNED@": "".join(f" -o -path {_path(one)}" for one in masked),
    }
    text = _SCRIPT
    for mark, value in {
        **paths,
        "@SERVICE@": service,
        "@PREFIX@": USER_PREFIX,
        "@BASE@": str(UID_BASE),
        "@PROCESSES@": str(PROCESS_LIMIT),
        "@ROOT_PATH@": ROOT_PATH,
        "@APP_PATH@": APP_PATH,
        "@APP_LANG@": APP_LANG,
    }.items():
        text = text.replace(mark, value)
    return text


def _path(path: str | Path) -> str:
    """An absolute path as the script holds it, refused if the shell could read it otherwise."""
    text = os.fspath(path)
    if not _PATH.fullmatch(text) or ".." in Path(text).parts:
        raise ValueError(
            f"{text} can't be written into the launcher: give an absolute path made of "
            "letters, digits, dots, dashes and underscores"
        )
    return text.rstrip("/") or "/"


def launcher_command(launcher: Path) -> list[str]:
    """How this process calls the launcher at `launcher`: as it is when it runs as root, and
    through `sudo` otherwise, which then needs a rule for it and nothing else."""
    if os.geteuid() == 0:
        return [str(launcher)]
    return ["sudo", "-n", str(launcher)]


def sudoers_rule(launcher: Path, service: str = SERVICE) -> str:
    """The one line of sudoers that lets `service` run the launcher as root, and nothing else."""
    if not _USER.fullmatch(service):
        raise ValueError(f"{service} isn't a user's name a sudoers rule can be written with")
    return f"{service} ALL=(root) NOPASSWD: {_path(launcher)}\n"


def owner_id_problem(text: str) -> str | None:
    """Why `text` isn't an owner's ID as the launcher takes it, or None: digits only, at most
    nine, with no leading zero."""
    if text.isascii() and text.isdigit() and len(text) <= 9 and (text == "0" or text[0] != "0"):
        return None
    return "an owner's ID is digits only, at most nine, with no leading zero"
