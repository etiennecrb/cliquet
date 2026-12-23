"""A version that a publish may make live: what it makes of the app's data, checked before
anything is written, and why it is refused.

The builder's checks and previews make a draft's data with the same functions, so that what they
showed is what a publish does.
"""

from dataclasses import dataclass
from datetime import datetime

from cliquet.context import Caller
from cliquet.errors import AppFailed
from cliquet.files import LOCK, declares
from cliquet.limits import data_problem
from cliquet.outcomes import Refusal
from cliquet_server.engine import SandboxEngine
from cliquet_server.repos import AppRepo, CantRestore, changed


class PublishRefused(Exception):
    """The version can't go live. `reasons` says why, one sentence or block each."""

    def __init__(self, reasons: list[str]) -> None:
        self.reasons = reasons
        super().__init__("\n".join(reasons))


def check_given(
    code: dict[str, bytes],
    *,
    live: bool,
    data: dict[str, bytes] | None,
    migration: bytes | None,
    restores: str | None,
) -> None:
    """Refuse a publish that can't be, whatever its code: one without an `app.py`, a migration
    of an app that isn't `live`, a restore with data or a migration, or too much first data."""
    if migration is not None and not live:
        raise PublishRefused(["a migration is for an app that is live"])
    if restores is not None and (migration is not None or data is not None):
        raise PublishRefused(["a restore runs no migration, and brings no first data"])
    if "app.py" not in code:
        raise PublishRefused(["the app has no app.py"])
    if data is not None:
        problem = data_problem("The first data", 0, sum(len(one) for one in data.values()))
        if problem is not None:
            raise PublishRefused([f"{problem} Start with less data."])


@dataclass(frozen=True)
class Migrated:
    """What a migration made of all the live data at the commit `base`: None before the
    first publish."""

    base: str | None
    data: dict[str, bytes]


@dataclass(frozen=True)
class Candidate:
    """A version built in its owner's sandbox, that a publish may make live, and what it makes
    of the app's data: the first `data` given with it, what its `migration` makes of the live
    data, or what the restore of an earlier version, which the commit `restores` published,
    puts back. With none of them, the data stays as it is."""

    login: str
    repo: AppRepo
    version: str
    # Without its lock and its migration.
    code: dict[str, bytes]
    lock: bytes
    engine: SandboxEngine
    data: dict[str, bytes] | None = None
    migration: bytes | None = None
    # What the migration already made of the live data, if it ran before.
    migrated: Migrated | None = None
    restores: str | None = None

    def check_files(self, *, live: bool) -> None:
        """Refuse a version that doesn't declare the files it is given, or leaves some of the
        live data undeclared, and data given to an app that is `live`."""
        declared = self.engine.manifest["files"]
        if self.data is not None:
            undeclared = sorted(file for file in self.data if not declares(declared, file))
            if undeclared:
                raise PublishRefused(
                    [f"the app doesn't declare the data file {file}" for file in undeclared]
                )
            if live:
                raise PublishRefused(
                    [
                        "the app is live: its data changes through its actions, "
                        "or through a migration"
                    ]
                )
        elif self.migration is None and self.restores is None:
            # Only declared files count toward the cap: a file kept but no longer declared
            # could be declared again later, past it.
            left = left_behind(self.repo.data_names(), declared)
            if left:
                raise PublishRefused(left)

    def changes(self, base: str | None, now: datetime) -> dict[str, bytes | None]:
        """The files a publish changes on top of `base`, the live history's last commit: the
        code, the data the version makes of the data there, and its migration. It makes that
        data and checks it: `PublishRefused` when the app refuses it."""
        # A publish that says what all the data is reads every file, declared or not.
        every = self.data is not None or self.migration is not None or self.restores is not None
        files = self.repo.data_names(base) if every else self.engine.manifest["files"]
        current = self.repo.data(files, base)
        new = self._new_data(base, current)
        self._check_data(new, now)
        changes = changed(self.repo.code(), {**self.code, LOCK: self.lock})
        if every:
            changes |= {f"data/{file}": content for file, content in changed(current, new).items()}
        if self.migration is not None:
            number = len(self.repo.migration_names()) + 1
            changes[f"migrations/{number:04d}-{self.version}.py"] = self.migration
        return changes

    def _new_data(self, base: str | None, current: dict[str, bytes]) -> dict[str, bytes]:
        """What the version makes of `current`, the data at `base`."""
        if self.data is not None:
            return self.data
        if self.migration is not None:
            if self.migrated is not None and self.migrated.base == base:
                return self.migrated.data
            return migrate(self.engine, self.login, current)
        if self.restores is not None:
            assert base is not None
            return restore(self.repo, self.restores, base, current, self.engine.manifest["files"])
        return current

    def _check_data(self, data: dict[str, bytes], now: datetime) -> None:
        """Refuse the data when an invariant or a view of the version fails on it."""
        try:
            checked = self.engine.check(now, data)
        except AppFailed as error:
            raise PublishRefused([f"An invariant failed on the data: {error}"]) from error
        reasons = [] if checked.refusal is None else [str(checked.refusal)]
        reasons += [str(problem) for problem in checked.views]
        if reasons:
            raise PublishRefused(reasons)


def migrate(engine: SandboxEngine, login: str, current: dict[str, bytes]) -> dict[str, bytes]:
    """The app's data once the version's migration ran on `current`, a copy. Raises
    `PublishRefused` when it failed, its result was refused, or it would leave too much data."""
    try:
        # The migration runs for its owner's publish: the owner.
        result = engine.migrate(Caller(login, None, owner=True), current)
    except AppFailed as error:
        raise PublishRefused([f"The migration failed: {error}"]) from error
    if isinstance(result, Refusal):
        raise PublishRefused([f"The migration's result was refused:\n{result}"])
    new = dict(current)
    for name, content in result.files.items():
        if content is None:
            new.pop(name, None)
        else:
            new[name] = content
    size = sum(len(content) for content in new.values())
    problem = data_problem("The migration", sum(len(one) for one in current.values()), size)
    if problem is not None:
        raise PublishRefused([f"{problem} Remove data through the app's actions first."])
    return new


def restore(
    repo: AppRepo, commit: str, base: str, current: dict[str, bytes], declared: list[str]
) -> dict[str, bytes]:
    """The data a restore of the version that `commit` published makes of `current`, all the
    data at `base`. Raises `PublishRefused` when it can't be put back, when the version doesn't
    declare one of its files, or when it would leave too much data."""
    try:
        new = repo.restored_data(commit, base)
    except CantRestore as error:
        raise PublishRefused([str(error)]) from error
    left = left_behind(sorted(new), declared, restored=True)
    if left:
        raise PublishRefused(left)
    size = sum(len(content) for content in new.values())
    problem = data_problem("The restore", sum(len(one) for one in current.values()), size)
    if problem is not None:
        raise PublishRefused([f"{problem} Remove data through the app's actions first."])
    return new


def left_behind(names: list[str], declared: list[str], *, restored: bool = False) -> list[str]:
    """What refuses a version without a migration that no longer declares some of the live
    data's files, `names`: one sentence each. A `restored` version can't remove them."""
    what = (
        "the restored version doesn't declare it. Restore a version that declares it, or "
        "publish a new version that removes it with a migration"
        if restored
        else "this version doesn't declare it. Declare it again, or remove it with a migration"
    )
    return [
        f"data/{name} is in the live data, but {what}: see "
        'docs("publishing", "Changing the format of the data").'
        for name in names
        if not declares(declared, name)
    ]
