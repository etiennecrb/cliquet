"""The owners of a sandbox that starts app code through the launcher: a request says whose app it
is about, by login and by ID, and the launcher opens that owner's folder."""

import subprocess
import threading
from dataclasses import dataclass, replace
from pathlib import Path

from cliquet.launcher import owner_id_problem
from cliquet.store import write_atomically

from .pool import WorkerPool
from .processes import LAUNCHER_ENVIRONMENT, Launched, Refusal, Starter
from .versions import forget_builds

OWNER_ID_HEADER = "x-sandbox-owner-id"
"""The header that carries the numeric ID of the owner a request names. A sandbox that starts
app code through the launcher needs it on every such request; another ignores it."""


@dataclass(frozen=True)
class Owner:
    """An owner as a request names them: where their versions are kept, how their app code is
    started, and, behind a launcher, the login their folder was made for."""

    folder: Path
    starter: Starter
    made_for: str | None = None


class Owners:
    """The owners of a sandbox that starts app code through the launcher: each has a Unix
    user and a folder of their own, both named by the owner's ID, which the launcher makes."""

    def __init__(self, launcher: list[str], built_for: str) -> None:
        self.launcher = launcher
        self.built_for = built_for
        self._open: dict[str, Owner] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._lock = threading.Lock()

    def _lock_for(self, owner_id: str) -> threading.Lock:
        with self._lock:
            return self._locks.setdefault(owner_id, threading.Lock())

    def _ask(self, verb: str, owner_id: str) -> str:
        """Run one of the launcher's verbs for an owner, and return what it printed."""
        try:
            done = subprocess.run(
                [*self.launcher, verb, owner_id],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=LAUNCHER_ENVIRONMENT,
                timeout=300,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise Refusal(500, self._broken(verb, owner_id, str(error))) from error
        if done.returncode != 0:
            raise Refusal(500, self._broken(verb, owner_id, done.stderr.strip()[-500:]))
        return done.stdout.strip()

    def _broken(self, verb: str, owner_id: str, said: str) -> str:
        return (
            f"the launcher failed to {verb} owner {owner_id}: {said or 'it said nothing'}. "
            "Check on the sandbox's machine that the launcher is installed, that its setup "
            "ran, and that the sandbox's user may run it with sudo."
        )

    def known(self, owner_id: str | None, login: str) -> Owner | None:
        """The owner a request names, if this process opened them already, else None: `of`
        opens them. Refused as `of` refuses."""
        owner_id = _checked_id(owner_id)
        owner = self._open.get(owner_id)
        if owner is not None:
            _refuse_if_not_theirs(owner_id, owner, login)
        return owner

    def of(self, owner_id: str | None, login: str) -> Owner:
        """The owner a request names by `owner_id` and `login`, made on their first request.

        Refused when the ID is missing or isn't one, or when the ID's folder was made for
        another login: the server then has two owners mixed up, and one's code would run on
        the other's data.
        """
        owner_id = _checked_id(owner_id)
        with self._lock_for(owner_id):
            owner = self._open.get(owner_id)
            if owner is None:
                owner = self._opened(owner_id)
                if owner.made_for is None:
                    write_atomically(owner.folder / _MADE_FOR, f"{login}\n".encode())
                    owner = replace(owner, made_for=login)
                # The first request of this process for the owner: as at the sandbox's start.
                forget_builds(owner.folder.glob("*/*/.ready.json"), self.built_for)
                self._open[owner_id] = owner
        _refuse_if_not_theirs(owner_id, owner, login)
        return owner

    def remove(self, owner_id: str | None, login: str, pool: WorkerPool) -> None:
        """Stop what owner `owner_id` runs, and remove their versions, their scratch folders
        and their user."""
        owner_id = _checked_id(owner_id)
        with self._lock_for(owner_id):
            owner = self._open.get(owner_id) or self._opened(owner_id)
            _refuse_if_not_theirs(owner_id, owner, login)
            # A request that comes now finds them closed, and waits for this lock to open them.
            self._open.pop(owner_id, None)
            # One that found them open starts nothing: their starter waits for this lock too.
            assert isinstance(owner.starter, Launched)
            owner.starter.removed = True
            pool.stop_under(owner.folder)
            self._ask("remove", owner_id)

    def _opened(self, owner_id: str) -> Owner:
        """Owner `owner_id` as the launcher opens them: their user and folder made if need be,
        and the login the folder was made for, if any."""
        folder = Path(self._ask("open", owner_id))
        starter = Launched(self.launcher, owner_id, self._lock_for(owner_id))
        return Owner(folder, starter, _made_for(folder))


def _checked_id(owner_id: str | None) -> str:
    """The owner's ID a request to a sandbox with a launcher carries, refused when it is
    missing or isn't one."""
    problem = owner_id_problem(owner_id or "")
    if owner_id is None or problem is not None:
        raise Refusal(
            400,
            "this sandbox runs each owner's apps as a user of their own, so every request that "
            f"names an owner needs the owner's numeric ID in the {OWNER_ID_HEADER} header: "
            f"{problem}.",
        )
    return owner_id


# In an owner's folder, kept by ID: the login the folder was made for.
_MADE_FOR = ".owner"


def _made_for(folder: Path) -> str | None:
    try:
        return (folder / _MADE_FOR).read_text().strip() or None
    except OSError:
        return None


def _refuse_if_not_theirs(owner_id: str, owner: Owner, login: str) -> None:
    """Refuse a request for `login` that names `owner_id`, whose folder was made for another
    login."""
    if owner.made_for not in (None, login):
        raise Refusal(
            409,
            f"this sandbox made owner {owner_id}'s folder for the login {owner.made_for}, not "
            f"{login}, and did nothing. An ID names one person for good: send each owner's own "
            f"ID, or remove owner {owner_id} from this sandbox first if the login is theirs now.",
        )
