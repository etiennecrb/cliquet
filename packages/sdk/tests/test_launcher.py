"""The launcher's text: what makes it the wall between the owners of one sandbox.

These read the script and run only its checks, which need no privilege. `test_sandbox_walls.py`
runs it for real, as root.
"""

import re
import subprocess
from pathlib import Path

import pytest

from cliquet import launcher
from cliquet.launcher import launcher_command, launcher_script, owner_id_problem, sudoers_rule

SCRIPT = launcher_script(Path("/srv/cliquet/apps"), Path("/var/lib/cliquet"))
# What root runs once it is in the start's own namespaces, to the drop of its privileges.
INNER = SCRIPT[SCRIPT.index("inner='") : SCRIPT.index("\n'\n")]


def run(tmp_path: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Run a launcher written for folders under `tmp_path`, which its setup never made."""
    script = tmp_path / "launcher"
    script.write_text(launcher_script(tmp_path / "apps", tmp_path / "state", "root"))
    return subprocess.run(["bash", str(script), *arguments], capture_output=True, text=True)


def test_the_launcher_is_valid_bash_and_keeps_what_makes_it_a_boundary() -> None:
    syntax = subprocess.run(["bash", "-n"], input=SCRIPT, capture_output=True, text=True)
    assert syntax.returncode == 0, syntax.stderr
    assert "@" not in SCRIPT.replace('"$@"', ""), "a placeholder was left in the script"
    assert "set -euo pipefail\n" in SCRIPT and "set -euo pipefail\n" in INNER
    # Root's own programs come from a fixed PATH, not the caller's.
    assert "export PATH=/usr/sbin:/usr/bin:/sbin:/bin\n" in SCRIPT
    # The ID is checked before it names a user, a number or a folder.
    checked = SCRIPT.index("case $id in '' | *[!0-9]* | 0?* | ??????????*)")
    assert checked < SCRIPT.index("user=cliquet-$id") < SCRIPT.index("uid=$((100000 + id))")
    assert checked < SCRIPT.index("home=$apps/$id") < SCRIPT.index("runs=$state/scratch/$id")
    # Namespaces of its own: network, mounts, processes and IPC.
    assert "unshare --net --mount --pid --ipc --fork --mount-proc --kill-child \\\n" in SCRIPT
    assert "ip link set lo up" in INNER
    # The Sprite's own folder, whose socket manages the whole Sprite, is covered.
    assert 'mount -t tmpfs -o ro,mode=0555,size=4k cliquet-mask "$1"' in INNER
    assert 'for masked in /.sprite; do\n\t\tif [ -e "$root$masked" ]; then mask "$root$masked"' in (
        INNER
    )
    # Then the owner's user, for good, with a process limit and a fixed environment.
    assert "ulimit -u 1024\n" in INNER
    assert 'setpriv --reuid="$uid" --regid="$uid" --clear-groups \\\n' in INNER
    assert "--no-new-privs --bounding-set=-all --inh-caps=-all \\\n" in INNER
    assert 'env -i HOME=/tmp USER="$user" LOGNAME="$user" PATH=/usr/local/bin:/usr/bin:/bin' in (
        INNER
    )
    assert ".sprite" not in INNER.split("env -i")[1], "the environment relies on a hidden folder"
    assert INNER.index("ulimit -u") < INNER.index("setpriv") < INNER.index("env -i")


def test_the_command_runs_only_once_the_privileges_are_gone() -> None:
    # The caller's words are handed on, never read: once to the start's first process, as
    # arguments, and once to the owner's user, after everything root does.
    assert SCRIPT.count('"$@"') == 2
    handed = SCRIPT.index('/bin/bash -c "$inner" cliquet-launcher "$user" "$uid" "$run/tmp" "$@"')
    assert handed > SCRIPT.index("shift 2\n")
    dropped = INNER.index("--no-new-privs")
    assert INNER.index('"$@"') > INNER.index("env -i") > dropped
    assert "eval" not in SCRIPT and "source " not in SCRIPT
    # No option of a program root runs comes from the caller: only the checked ID does.
    for line in SCRIPT.splitlines():
        if "$1" in line or "${1" in line:
            assert line.strip() in (
                "verb=${1-}",
                "user=$1 uid=$2 tmp=$3",
                'mount -t tmpfs -o ro,mode=0555,size=4k cliquet-mask "$1"',
            ), line


@pytest.mark.parametrize(
    "owner",
    ["", "abc", "1;id", "../7", "-1", "1 2", "007", "1234567890", "١٢", "7\n8", "$(id)", "7/x"],
)
def test_an_id_that_is_not_digits_is_refused_before_anything_is_done(
    tmp_path: Path, owner: str
) -> None:
    for arguments in (["open", owner], ["remove", owner], ["enter", owner, "/bin/true"]):
        refused = run(tmp_path, *arguments)
        assert refused.returncode == 64, refused
        assert "the owner's ID must be digits only" in refused.stderr
        assert refused.stdout == ""
    assert sorted(path.name for path in tmp_path.iterdir()) == ["launcher"]
    assert owner_id_problem(owner) is not None


def test_a_verb_takes_the_id_and_nothing_else(tmp_path: Path) -> None:
    for arguments, why in (
        ([], "the verb is setup, open, enter or remove"),
        (["become", "7"], "the verb is setup, open, enter or remove"),
        (["open", "7", "/etc"], "open takes the owner's ID and nothing else"),
        (["remove", "7", "--force"], "remove takes the owner's ID and nothing else"),
        (["enter", "7"], "enter takes the owner's ID, then the command to run"),
        (["setup", "/"], "setup takes no argument"),
        # A good ID, on a machine where root never ran the setup.
        (["open", "7"], "run the launcher's setup first"),
    ):
        refused = run(tmp_path, *arguments)
        assert refused.returncode == 64, refused
        assert why in refused.stderr
    assert sorted(path.name for path in tmp_path.iterdir()) == ["launcher"]
    assert owner_id_problem("7") is None and owner_id_problem("0") is None
    assert owner_id_problem("123456789") is None


def test_every_folder_all_users_may_write_in_is_listed_by_the_setup_and_covered() -> None:
    setup = SCRIPT[SCRIPT.index('if [ "$verb" = setup ]') : SCRIPT.index("id=${2-}")]
    # Those each start gets its own, and the launcher's own folders, are not listed.
    for own in (
        "/proc",
        "/sys",
        "/tmp",
        "/var/tmp",
        "/dev/shm",
        "/run/lock",
        '"$apps"',
        '"$state"',
    ):
        assert f"-path {own}" in setup
    assert "-path /.sprite \\) -prune" in setup
    # The topmost of each tree only: no folder on the way to a listed one is an owner's to rename.
    assert '-o -type d -perm -0002 -print0 -prune > "$state/shared.new"' in setup
    assert 'mv -f "$state/shared.new" "$state/shared"\n' in setup
    assert (
        'while IFS= read -r -d "" shared; do\n'
        '\t\tif [ -d "$root$shared" ]; then mask "$root$shared"; fi\n'
        "\tdone < /var/lib/cliquet/shared\n"
    ) in INNER
    assert INNER.index('mask "$root$shared"') < INNER.index("setpriv")
    # Without the list, nothing starts.
    assert SCRIPT.index('[ -r "$state/shared" ] || fail') < SCRIPT.index("ensure() {")
    # Owners pass through the folder that holds every owner's, and can't list it.
    assert 'install -d -o root -g root -m 0711 "$apps"\n' in setup
    assert 'install -d -o root -g root -m 0700 "$state" "$state/scratch" "$state/jail"\n' in setup


def test_an_owner_s_versions_are_the_service_s_to_write_and_the_owner_s_to_read() -> None:
    assert 'install -d -o "$service" -g "$uid" -m 0750 "$home"\n' in SCRIPT
    assert "service=cliquet\n" in SCRIPT
    # A user and a group of its own, with no range of other users' numbers.
    assert 'groupadd -K GID_MAX=2000000000 --gid "$uid" "$user"' in SCRIPT
    assert "useradd -K UID_MAX=2000000000 -K SUB_UID_COUNT=0 -K SUB_GID_COUNT=0" in SCRIPT
    assert '--uid "$uid" --gid "$uid" --home-dir /nonexistent --no-create-home' in SCRIPT


def test_a_start_s_scratch_is_its_own_and_on_the_disk() -> None:
    assert 'install -d -o root -g root -m 0700 "$runs"\n' in SCRIPT
    assert 'run=$(mktemp -d "$runs/XXXXXXXXXX")\n' in SCRIPT
    assert 'install -d -o "$uid" -g "$uid" -m 0700 "$run/tmp"\n' in SCRIPT
    assert 'mount --bind . "$root/tmp"\n' in INNER
    assert 'if [ -d "$root/var/tmp" ]; then mount --bind . "$root/var/tmp"; fi\n' in INNER
    # Memory only where a little is enough: a tmpfs counts against the machine's memory.
    assert re.findall(r"mount -t tmpfs -o \S+ (\S+)", INNER) == [
        "cliquet-shm",
        "cliquet-lock",
        "cliquet-mask",
    ]
    assert 'size=64m cliquet-shm "$root/dev/shm"' in INNER
    assert 'size=1m cliquet-lock "$root/run/lock"' in INNER
    # Removed when the start ends, and at the owner's next start if that never ran.
    assert 'cleanup() {\n\tif [ -n "$run" ]; then rm -rf -- "$run"; fi\n}' in SCRIPT
    assert "trap cleanup EXIT\n" in SCRIPT
    assert 'if [ -d "$old" ] && flock -n "$old" true; then rm -rf -- "$old"; fi' in SCRIPT
    assert SCRIPT.index('exec 9<"$run"\nflock 9\n') < SCRIPT.index("unshare")


def test_root_never_follows_a_path_inside_a_folder_the_owner_s_user_owns() -> None:
    # The owner's user owns one folder, its scratch, under folders only root enters: in the
    # owner's reach, root's chown, mount or removal could be handed a symlink to anything.
    owned = re.findall(r'install -d -o "\$uid".* (\S+)\n', SCRIPT)
    assert owned == ['"$run/tmp"']
    assert "runs=$state/scratch/$id\n" in SCRIPT
    assert "$run/tmp/" not in SCRIPT and "$tmp/" not in SCRIPT
    # Root enters the folder itself, new and empty, to mount it, and names nothing in it.
    assert INNER.count("$tmp") == 1
    assert "user=$1 uid=$2 tmp=$3" in INNER and 'cd "$tmp"\n' in INNER
    # The scratch goes once the start is over: only then does nothing change it any more.
    waited = SCRIPT.index('wait "$child" 2>/dev/null || status=$?')
    assert SCRIPT.index("trap cleanup EXIT") < SCRIPT.index("unshare") < waited
    assert SCRIPT.count("rm -rf -- ") == 3
    # The versions are the service's, not the owner's, and nothing below them is named.
    assert "$home/" not in SCRIPT
    # What an owner left elsewhere is removed without following a link, or given to root so.
    assert 'find / -xdev -uid "$uid" \\( -delete -o -exec chown -h root:root {} + \\)' in SCRIPT


def test_one_start_is_stopped_by_a_signal_to_the_launcher() -> None:
    assert "trap stop TERM INT HUP\n" in SCRIPT
    stop = SCRIPT[SCRIPT.index("stop() {") : SCRIPT.index("trap cleanup EXIT")]
    # The first process of the start's PID namespace: the kernel kills the others with it.
    assert 'pkill -KILL -P "$child" 2>/dev/null || kill -KILL "$child" 2>/dev/null || true' in stop
    # A stop that comes before the start is made leaves nothing to start.
    assert '[ -z "$stopped" ] || exit 143\n' in SCRIPT
    assert 'child=$!\nif [ -n "$stopped" ]; then stop; fi\n' in SCRIPT
    # The start's first process is root's shell, not the command: the kernel would ignore
    # the signal of a CPU limit sent to the first process of a PID namespace.
    assert INNER.rstrip().endswith('wait $! 2>/dev/null || status=$?\n\texit "$status"')
    assert '"$@" <&0 9<&- &\n' in INNER


def test_removing_an_owner_stops_them_then_removes_their_files_user_and_folders() -> None:
    remove = SCRIPT[SCRIPT.index('if [ "$verb" = remove ]') : SCRIPT.index("# enter: one start")]
    order = [
        'pkill -KILL -u "$uid"',
        'find / -xdev -uid "$uid" \\( -delete -o -exec chown -h root:root {} + \\)',
        'userdel -f "$user"',
        'groupdel "$user"',
        'rm -rf -- "$home" "$runs"',
    ]
    assert [remove.index(step) for step in order] == sorted(remove.index(step) for step in order)


def test_the_launcher_is_written_only_with_paths_the_shell_reads_as_they_are(
    tmp_path: Path,
) -> None:
    written = launcher_script(tmp_path / "apps", tmp_path / "state", "sandbox", masked=[tmp_path])
    assert f"apps={tmp_path}/apps\n" in written and "service=sandbox\n" in written
    assert f"for masked in {tmp_path}; do" in written
    for bad in ("relative/apps", "/a b", "/a;id", "/a$(id)", "/a'b", "/a/../b", "/a\nb", ""):
        with pytest.raises(ValueError, match="can't be written into the launcher"):
            launcher_script(Path(bad), tmp_path / "state")
        with pytest.raises(ValueError):
            launcher_script(tmp_path / "apps", tmp_path / "state", masked=[bad])
    for bad in ("", "root;id", "Cliquet", "a b", "-x"):
        with pytest.raises(ValueError, match="isn't a user's name"):
            launcher_script(tmp_path / "apps", tmp_path / "state", bad)


def test_the_service_calls_the_launcher_through_sudo_unless_it_is_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = Path("/opt/cliquet/bin/launcher")
    monkeypatch.setattr(launcher.os, "geteuid", lambda: 1001)
    assert launcher_command(path) == ["sudo", "-n", "/opt/cliquet/bin/launcher"]
    monkeypatch.setattr(launcher.os, "geteuid", lambda: 0)
    assert launcher_command(path) == ["/opt/cliquet/bin/launcher"]
    assert sudoers_rule(path) == "cliquet ALL=(root) NOPASSWD: /opt/cliquet/bin/launcher\n"
    with pytest.raises(ValueError):
        sudoers_rule(path, "cliquet, ALL")
