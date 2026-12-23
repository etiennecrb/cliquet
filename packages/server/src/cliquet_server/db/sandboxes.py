"""The owners' sandboxes: which each owner is assigned to, alone or with others, and how long it
was busy each month."""

import threading
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cliquet_server.clock import utc_now

from .infos import SandboxInfo, Shard
from .people import person_for_login
from .refusals import Raced, account_deleted
from .rows import Records, aware, hold
from .tables import Person, Sandbox, SandboxOwner, SandboxTime

# How many times an owner is assigned again when another process took their seat meanwhile.
SEAT_TRIES = 5


class SandboxRecords(Records):
    """The owners' sandboxes, and how long each was busy."""

    # This process assigns one owner at a time, so that owners asked for at once fill a sandbox
    # before another is made. Seats keep another process from overfilling it.
    _assigning: threading.Lock

    def sandbox(self, login: str) -> SandboxInfo | None:
        """The owner's sandbox, or None when they have none yet: the sandbox they are
        assigned to, as an executor that gives each owner one of their own reads it."""
        shard = self.shard(login)
        if shard is None:
            return None
        return SandboxInfo(
            login=login,
            name=shard.name,
            url=shard.url,
            token=shard.token,
            sdk=shard.sdk,
            ready_at=shard.ready_at,
        )

    def sandbox_logins(self) -> list[str]:
        """The owners who have a sandbox, sorted."""
        with self._sessions.begin() as session:
            query = (
                select(Person.login)
                .join(SandboxOwner, SandboxOwner.owner_id == Person.id)
                .order_by(Person.login)
            )
            return list(session.scalars(query))

    def save_sandbox(self, info: SandboxInfo) -> Shard:
        """Keep that the owner's sandbox of their own was set up as `info` says, and return
        it. One they share, or one made for several owners, is left to the others: they get
        one of their own. Raises `AccountDeleted` for a deleted account's login."""
        if info.ready_at is not None:
            aware(info.ready_at)
        with self._sessions.begin() as session:
            row = _sandbox_of(session, info.login)
            if row is not None and (row.shared or len(_owners_of(session, row.id)) > 1):
                _drop_if_empty(session, _unassign(session, info.login))
            row = _assign(session, info.login, info.name, info.token, 1)
            row.name, row.url, row.token, row.sdk = info.name, info.url, info.token, info.sdk
            row.ready_at = info.ready_at
            # A sandbox written anew is the one that was asked for.
            row.forgotten_at = None
            session.flush()
            return _shard(session, row)

    def delete_sandbox(self, login: str) -> None:
        """Remove the owner from their sandbox, if they have one, and the sandbox once nobody
        is assigned to it."""
        with self._sessions.begin() as session:
            _drop_if_empty(session, _unassign(session, login))

    def assign_shard(self, login: str, name: str, token: str, *, shared_by: int = 1) -> Shard:
        """The sandbox the owner is assigned to, assigned first when they have none: another
        process may assign owners at the same time.

        With `shared_by` above 1, they join the oldest sandbox made for several owners that
        has fewer than that many, else a new one. With 1, they get one of their own. A new
        sandbox takes `name` and `token`, and isn't set up yet. Raises `AccountDeleted` for a
        deleted account's login.

        An owner already assigned is read, and nothing written. Each owner takes a seat in
        their sandbox that nobody else holds: one another process took meanwhile is looked
        for again, so that no sandbox ever holds more than `shared_by`.
        """
        with self._sessions.begin() as session:
            found = _assigned(session, login)
            if found is not None:
                return _shard(session, found)
        for attempt in range(SEAT_TRIES):
            try:
                with self._assigning, self._sessions.begin() as session:
                    return _shard(session, _assign(session, login, name, token, shared_by))
            except IntegrityError, Raced:
                # Another process assigned this owner meanwhile, and theirs holds, or took the
                # seat this one was given, or the sandbox was dropped, and another is looked for.
                found = self.shard(login)
                if found is not None:
                    return found
                if attempt == SEAT_TRIES - 1:
                    raise
        raise AssertionError("unreachable")

    def shard(self, login: str) -> Shard | None:
        """The sandbox the owner is assigned to, with everyone assigned to it, or None."""
        with self._sessions.begin() as session:
            row = _sandbox_of(session, login)
            return None if row is None else _shard(session, row)

    def shard_at(self, shard_id: int) -> Shard | None:
        """The sandbox with this ID, with everyone assigned to it, or None once it is gone."""
        with self._sessions.begin() as session:
            row = session.get(Sandbox, shard_id)
            return None if row is None else _shard(session, row)

    def shards(self) -> list[Shard]:
        """Every sandbox, with the owners assigned to it, the oldest first."""
        with self._sessions.begin() as session:
            return _shards(session)

    def shard_set_up(self, shard_id: int, url: str, sdk: str, now: datetime) -> Shard | None:
        """Keep that the sandbox was set up, at `url` and for this SDK, so that nothing asks
        for it to be set up again. None when it was removed meanwhile."""
        aware(now)
        with self._sessions.begin() as session:
            row = session.get(Sandbox, shard_id)
            if row is None:
                return None
            row.url, row.sdk, row.ready_at, row.forgotten_at = url, sdk, now, None
            return _shard(session, row)

    def shard_torn_down(self, shard_id: int, token: str) -> None:
        """Keep that the sandbox is being set up again, with `token`: it is no longer ready,
        and nothing asks for that any more."""
        with self._sessions.begin() as session:
            row = session.get(Sandbox, shard_id)
            if row is not None:
                row.ready_at = row.forgotten_at = None
                row.token = token

    def unassign_shard(self, login: str) -> Shard | None:
        """Remove the owner from the sandbox they are assigned to, and return it as that
        leaves it: with no owner, it is the caller's to destroy, then to drop with
        `drop_shard`. None when they were assigned to none."""
        with self._sessions.begin() as session:
            row = _unassign(session, login)
            return None if row is None else _shard(session, row)

    def drop_shard(self, shard_id: int, *, with_owners: bool = False) -> None:
        """Remove the record of a sandbox that was destroyed: one an owner was assigned to
        meanwhile is kept, unless `with_owners`, which leaves them to be assigned again."""
        with self._sessions.begin() as session:
            row = session.get(Sandbox, shard_id)
            if row is not None and with_owners:
                session.execute(delete(SandboxOwner).where(SandboxOwner.sandbox_id == row.id))
            _drop_if_empty(session, row)

    def forget_shard(self, login: str, now: datetime) -> Shard | None:
        """Ask for the sandbox the owner is assigned to to be set up again, for everyone
        assigned to it, and return it. None when they are assigned to none."""
        aware(now)
        with self._sessions.begin() as session:
            row = _sandbox_of(session, login)
            if row is None or not hold(session, Sandbox, row.id):
                return None
            row.forgotten_at = now
            return _shard(session, row)

    def forgotten_shards(self) -> list[Shard]:
        """The sandboxes asked to be set up again, the oldest first."""
        with self._sessions.begin() as session:
            return _shards(session, Sandbox.forgotten_at.is_not(None))

    def add_sandbox_time(self, seconds: Mapping[tuple[str, str], int]) -> None:
        """Add the seconds each owner's sandbox was busy, by their login and the month, to
        what is kept, in one transaction: a deleted account's too."""
        with self._sessions.begin() as session:
            for (login, month), more in seconds.items():
                person = session.scalar(select(Person.id).where(Person.login == login))
                if person is None:
                    continue
                row = session.get(SandboxTime, (person, month))
                if row is None:
                    session.add(SandboxTime(person_id=person, month=month, seconds=more))
                else:
                    row.seconds += more

    def sandbox_time(self, month: str) -> dict[str, int]:
        """The seconds each owner's sandbox was busy in `month`, by their login."""
        with self._sessions.begin() as session:
            query = (
                select(Person.login, SandboxTime.seconds)
                .join(Person, Person.id == SandboxTime.person_id)
                .where(SandboxTime.month == month)
            )
            return {login: seconds for login, seconds in session.execute(query)}

    def drop_sandbox_time_before(self, month: str) -> None:
        """Drop the sandbox time of every month before `month`."""
        with self._sessions.begin() as session:
            session.execute(delete(SandboxTime).where(SandboxTime.month < month))


def _sandbox_of(session: Session, login: str) -> Sandbox | None:
    """The sandbox the person with this login is assigned to, a deleted account's too, or
    None."""
    return session.scalar(
        select(Sandbox)
        .join(SandboxOwner, SandboxOwner.sandbox_id == Sandbox.id)
        .join(Person, Person.id == SandboxOwner.owner_id)
        .where(Person.login == login)
    )


def _assigned(session: Session, login: str) -> Sandbox | None:
    """The sandbox the owner with this login is assigned to, read and nothing written, or
    None. A deleted account's login is refused with `AccountDeleted`."""
    deleted = select(Person.id).where(Person.login == login, Person.deleted_at.is_not(None))
    if session.scalar(deleted) is not None:
        raise account_deleted(login)
    return _sandbox_of(session, login)


def _assign(session: Session, login: str, name: str, token: str, shared_by: int) -> Sandbox:
    """What `Database.assign_shard` does, once: a new owner takes the lowest free seat of a
    sandbox. A seat taken meanwhile raises `IntegrityError` at the end, and a sandbox dropped
    meanwhile `Raced`."""
    found = _assigned(session, login)
    if found is not None:
        return found
    owner = person_for_login(session, login, utc_now())
    row, seat = _with_room(session, shared_by) if shared_by > 1 else (None, 0)
    if row is None:
        # One an earlier removal left with nobody, under the same name, is taken as it is:
        # its record names what may still be there.
        row = _ownerless(session, name)
    if row is None:
        row = Sandbox(name=name, url="", token=token, sdk="", shared=shared_by > 1)
        session.add(row)
        session.flush()
    session.add(SandboxOwner(owner_id=owner.id, sandbox_id=row.id, seat=seat))
    session.flush()
    if session.scalar(select(Sandbox.id).where(Sandbox.id == row.id)) is None:
        raise Raced
    return row


def _unassign(session: Session, login: str) -> Sandbox | None:
    """Remove the person with this login from the sandbox they are assigned to, and return
    that sandbox, or None when they were assigned to none."""
    row = _sandbox_of(session, login)
    if row is not None:
        person = select(Person.id).where(Person.login == login).scalar_subquery()
        session.execute(delete(SandboxOwner).where(SandboxOwner.owner_id == person))
    return row


def _drop_if_empty(session: Session, row: Sandbox | None) -> None:
    """Remove the record of a sandbox nobody is assigned to."""
    if row is not None:
        # One statement, so that an owner assigned meanwhile keeps it.
        assigned = select(SandboxOwner.owner_id).where(SandboxOwner.sandbox_id == row.id)
        session.execute(delete(Sandbox).where(Sandbox.id == row.id, ~assigned.exists()))


def _owners_of(session: Session, sandbox_id: int) -> tuple[tuple[int, str], ...]:
    """The ID and login of each owner assigned to a sandbox, by ID."""
    query = (
        select(Person.id, Person.login)
        .join(SandboxOwner, SandboxOwner.owner_id == Person.id)
        .where(SandboxOwner.sandbox_id == sandbox_id)
        .order_by(Person.id)
    )
    return tuple((one, login) for one, login in session.execute(query))


def _shard(session: Session, row: Sandbox) -> Shard:
    """A sandbox with the owners assigned to it."""
    return _as_shard(row, _owners_of(session, row.id))


def _shards(session: Session, *where: Any) -> list[Shard]:
    """The sandboxes that match `where`, each with its owners, the oldest first, in one
    query."""
    query = (
        select(Sandbox, Person.id, Person.login)
        .outerjoin(SandboxOwner, SandboxOwner.sandbox_id == Sandbox.id)
        .outerjoin(Person, Person.id == SandboxOwner.owner_id)
        .where(*where)
        .order_by(Sandbox.id, Person.id)
    )
    found: dict[int, tuple[Sandbox, list[tuple[int, str]]]] = {}
    for row, person_id, login in session.execute(query):
        owners = found.setdefault(row.id, (row, []))[1]
        if person_id is not None:
            owners.append((person_id, login))
    return [_as_shard(row, tuple(owners)) for row, owners in found.values()]


def _as_shard(row: Sandbox, owners: tuple[tuple[int, str], ...]) -> Shard:
    return Shard(
        id=row.id,
        name=row.name,
        url=row.url,
        token=row.token,
        sdk=row.sdk,
        ready_at=row.ready_at,
        shared=row.shared,
        forgotten_at=row.forgotten_at,
        owners=owners,
    )


def _with_room(session: Session, shared_by: int) -> tuple[Sandbox | None, int]:
    """The oldest sandbox made for several owners that fewer than `shared_by` are assigned
    to, and its lowest free seat, or None and seat 0."""
    assigned = (
        select(func.count())
        .where(SandboxOwner.sandbox_id == Sandbox.id)
        .correlate(Sandbox)
        .scalar_subquery()
    )
    query = select(Sandbox).where(Sandbox.shared, assigned < shared_by).order_by(Sandbox.id)
    for row in session.scalars(query):
        seat = _free_seat(session, row.id, shared_by)
        # Another process may have filled it since it was counted.
        if seat is not None:
            return row, seat
    return None, 0


def _free_seat(session: Session, sandbox_id: int, shared_by: int) -> int | None:
    """The lowest seat below `shared_by` that nobody holds in a sandbox, or None."""
    query = select(SandboxOwner.seat).where(SandboxOwner.sandbox_id == sandbox_id)
    return min(set(range(shared_by)) - set(session.scalars(query)), default=None)


def _ownerless(session: Session, name: str) -> Sandbox | None:
    """The oldest sandbox with this name that nobody is assigned to, or None."""
    assigned = select(SandboxOwner.owner_id).where(SandboxOwner.sandbox_id == Sandbox.id)
    query = select(Sandbox).where(Sandbox.name == name, ~assigned.exists())
    return session.scalars(query.order_by(Sandbox.id).limit(1)).first()
