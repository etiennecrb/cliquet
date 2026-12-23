"""An app's claims: leases on keys, such as `request:r-12`, each until a time.

A claim's record, `.git/app/claims/<id>.json`, beside the transactions' records, keeps its
keys, whose it is, until when, and how it ended. Claims aren't data: they are never
committed, and a publish leaves them alone. Only the runtime writes them, under its write
lock. A read writes nothing: it settles each record in memory, as the next write does on
disk.

A claim is live until its `until`, or until it is released. One taken in a transaction is
live only while the transaction is open: what says when a transaction ended is the
runtime's to give, so this module knows nothing of transactions.

A kept change that completes a key takes it out of its caller's own claim, which ends once it
holds none, and marks it `completed` on anyone else's. When a claim's end is made durable, each
key it still holds that isn't completed, of a claimable the app completes, is kept as dropped
(`cliquet.dropped`).
"""

import json
import re
import secrets
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import TypeIs

from cliquet import claim_rules
from cliquet.dropped import Dropped, claimable_of
from cliquet.outcomes import InvalidArguments, Refusal
from cliquet.store import write_atomically

# An ended claim is kept this long, with how it ended, then forgotten.
KEPT = timedelta(days=1)

RELEASED = "released"
EXPIRED = "expired"
TRANSACTION_ENDED = "transaction_ended"
RELEASED_BY_OWNER = "released_by_owner"

_ID = re.compile(r"c-[0-9a-f]{16}")

# When the transaction of this id ended, at this time, or None while it is open.
type TransactionEnd = Callable[[str, datetime], datetime | None]


class NoSuchClaim(InvalidArguments):
    """The caller has no claim of this id: anyone else's isn't theirs to know of."""


class ClaimEnded(InvalidArguments):
    """The claim ended: the message says how and when, and nothing changed."""


def new_id() -> str:
    """A new claim id, which nobody can guess: `c-` and 16 hexadecimal characters."""
    return f"c-{secrets.token_hex(8)}"


def is_id(claim: object) -> TypeIs[str]:
    """Whether a caller's value has the shape of a claim id, and so may name a file."""
    return isinstance(claim, str) and _ID.fullmatch(claim) is not None


def is_key(given: object) -> bool:
    """Whether a caller's value names a claim by a key, such as `request:r-12`, rather than
    by its id."""
    return not is_id(given) and ":" in str(given)


def shown(text: object) -> str:
    """A caller's id or key as an answer may repeat it: an id as given, else cut short."""
    value = str(text)
    return value if _ID.fullmatch(value) else repr(value[:60])


@dataclass
class Record:
    """One claim: its keys, who took it with which token, until when, and how it ended."""

    id: str
    keys: list[str]
    # The caller's id, the person's login.
    caller: str
    token_id: str | None
    token_name: str | None
    role: str | None
    # The `request_id` of the program that took it, if it had one.
    request_id: str | None
    began: str
    until: str
    # The transaction it ends with, if it was taken in one.
    transaction: str | None = None
    ended: str | None = None
    # When it ended: an expired claim ended at its `until`.
    ended_at: str | None = None
    # The keys it holds that a change of another run's completed: they are never dropped.
    completed: list[str] = field(default_factory=list)

    def until_time(self) -> datetime:
        """When the claim ends unless it is renewed or released first."""
        return datetime.fromisoformat(self.until)

    def taken_by(self, caller: str, token_id: str | None) -> bool:
        """Whether this person took the claim with this token, or without one as they are."""
        return self.caller == caller and self.token_id == token_id

    def end(self, how: str, when: datetime) -> None:
        """Mark the claim ended, `how` and when, in memory: the caller saves it."""
        self.ended = how
        self.ended_at = when.isoformat()

    def ended_until(self) -> datetime:
        """When the record of an ended claim is removed."""
        return datetime.fromisoformat(self.ended_at or self.until) + KEPT

    def dropped(self, completes: Collection[str]) -> list[str]:
        """The keys it drops when it ends: those it holds that no change completed, of the
        claimables in `completes`, those some action completes."""
        return [
            key for key in self.keys if key not in self.completed and claimable_of(key) in completes
        ]


class Records:
    """The claim records of one repository: those not marked ended in `.git/app/claims/`,
    and those that ended in its `ended/` folder, kept `KEPT`. So a read of the live claims
    reads at most the app's live claims, and those that expired since the last write. A read
    takes no lock: it looks at the live ones first, so one that ends meanwhile isn't missed."""

    def __init__(self, git_dir: Path) -> None:
        self.folder = git_dir / "app" / "claims"
        self.ended = self.folder / "ended"

    def load(self, claim: object) -> Record | None:
        """The record of a claim, or None when there is none or the id isn't one. An ended
        one is final: it wins over a live one that a stop between the two left."""
        if not is_id(claim):
            return None
        name = f"{claim}.json"
        live = _read(self.folder / name)
        return _read(self.ended / name) or live

    def save(self, record: Record) -> None:
        """Write a record in one step, so a crash leaves the old one or the new one. One that
        ended moves to the ended folder: written there first, so a stop between leaves both,
        and the ended one wins."""
        saved = asdict(record)
        if not record.completed:
            # As before completions, so an older version reads it.
            del saved["completed"]
        data = json.dumps(saved, ensure_ascii=False).encode()
        name = f"{record.id}.json"
        if record.ended is None:
            write_atomically(self.folder / name, data)
            return
        write_atomically(self.ended / name, data)
        (self.folder / name).unlink(missing_ok=True)

    def remove(self, record: Record) -> None:
        """Delete a record, if it is still there."""
        for folder in (self.folder, self.ended):
            (folder / f"{record.id}.json").unlink(missing_ok=True)

    def live(self) -> list[Record]:
        """The records not marked ended, from the live folder only."""
        found = [_read(path) for path in _listed(self.folder)]
        return [
            record
            for record in found
            if record is not None
            and record.ended is None
            and not (self.ended / f"{record.id}.json").exists()
        ]

    def every(self) -> list[Record]:
        """Every record, live or ended."""
        live = self.live()
        found = [_read(path) for path in _listed(self.ended)]
        ended = [record for record in found if record is not None]
        gone = {record.id for record in ended}
        return [*(record for record in live if record.id not in gone), *ended]


def _listed(folder: Path) -> list[Path]:
    """The files of claim records in `folder`, by id."""
    if not folder.is_dir():
        return []
    return [path for path in sorted(folder.glob("c-*.json")) if is_id(path.stem)]


def _read(path: Path) -> Record | None:
    """The record in `path`, or None when there is none there."""
    if path.is_symlink() or not path.is_file():
        return None
    try:
        text = path.read_text()
    except FileNotFoundError:
        # Moved or removed by a write since: a read takes no lock.
        return None
    return Record(**json.loads(text))


class Claims:
    """The claims of one app, a record each in the app's repository.

    `transaction_end` says when a transaction ended, and `completes` names the claimables some
    action of the app completes, whose keys a claim drops when it ends. The runtime holds its
    write lock around every method that writes, and gives each the time it took the lock.
    `live`, `holder`, `holds`, `settled`, `of_request` and `ended_unswept` write nothing, and
    take no lock.
    """

    def __init__(
        self,
        git_dir: Path,
        transaction_end: TransactionEnd,
        completes: Collection[str] = frozenset(),
    ) -> None:
        self.records = Records(git_dir)
        self.dropped = Dropped(git_dir)
        self.completes = frozenset(completes)
        self._transaction_end = transaction_end

    def live(self, now: datetime) -> list[Record]:
        """Every live claim at `now`, settled in memory only. It reads the live folder alone,
        and asks once per transaction when it ended."""
        ends: dict[str, datetime | None] = {}
        return [
            record
            for record in self.records.live()
            if self._settled(record, now, ends) and record.ended is None
        ]

    def holder(self, key: str, now: datetime) -> Record | None:
        """The live claim that holds `key` at `now`, if one does."""
        return next((record for record in self.live(now) if key in record.keys), None)

    def settled(self, claim: object, now: datetime) -> Record | None:
        """The claim of this id, live or ended, settled in memory: None when there is none,
        or it was forgotten."""
        record = self.records.load(claim)
        return record if record is not None and self._settled(record, now) else None

    def holds(self, claim: object, key: str, now: datetime) -> bool:
        """Whether the claim of this id is live at `now`, and holds `key`."""
        record = self.records.load(claim)
        if record is None or key not in record.keys:
            return False
        return self._settled(record, now) and record.ended is None

    def of_request(self, caller: str, request_id: str, now: datetime) -> list[Record]:
        """The claims, live or ended, that the caller's program of this request id took,
        oldest first."""
        found = [
            record
            for record in self.records.every()
            if record.request_id == request_id
            and record.caller == caller
            and self._settled(record, now)
        ]
        return sorted(found, key=lambda record: record.began)

    def ended_unswept(self, now: datetime) -> list[Record]:
        """The claims that ended by `now` but aren't marked ended on disk yet, settled in
        memory: those whose keys the next sweep drops."""
        ends: dict[str, datetime | None] = {}
        found = []
        for record in self.records.live():
            self._settled(record, now, ends)
            if record.ended is not None:
                found.append(record)
        return found

    def complete(self, keys: list[str], own: Callable[[Record], bool], now: datetime) -> None:
        """Count `keys` completed by a kept change, at `now`, once a sweep settled every claim
        then. A claim `own` says is its caller's lets go of each, and ends `RELEASED` once it
        holds none; anyone else's keeps holding it, marked completed. Its dropped item goes."""
        wanted = set(keys)
        for record in self.records.live():
            held = [key for key in record.keys if key in wanted]
            if not held:
                continue
            if own(record):
                record.keys = [key for key in record.keys if key not in wanted]
                record.completed = [key for key in record.completed if key not in wanted]
                if not record.keys:
                    record.end(RELEASED, now)
            else:
                record.completed += [key for key in held if key not in record.completed]
            self.records.save(record)
        for key in keys:
            self.dropped.remove(key)

    def sweep(self, now: datetime) -> list[Record]:
        """Settle every claim on disk, forget those ended more than `KEPT` ago, and return
        the records still kept."""
        return [record for record in self.records.every() if self._settle(record, now)]

    def take(
        self,
        keys: list[str],
        until: datetime,
        now: datetime,
        *,
        caller: str,
        token_id: str | None,
        token_name: str | None,
        role: str | None,
        request_id: str | None,
        transaction: str | None,
        owner: bool,
    ) -> Record | Refusal:
        """Claim every key until `until`, or none: a held key refuses, saying until when,
        and naming its holder only to the app's `owner`.

        A program run again, with the same `request_id`, gets back the live claim it took
        on the same keys, as it was.
        """
        live = [record for record in self.sweep(now) if record.ended is None]
        if request_id is not None:
            for record in live:
                if (
                    record.request_id == request_id
                    and record.taken_by(caller, token_id)
                    and set(record.keys) == set(keys)
                ):
                    return record
        most = claim_rules.MAX_LIVE
        if len(live) >= most:
            return Refusal(
                message=(
                    f"This app already holds {most:,} live claims, the most it may, so nothing "
                    "was claimed. Release the claims whose work is done, or wait for some to end."
                )
            )
        held = by_key(live)
        lines = [held_text(key, held[key], now, owner) for key in keys if key in held]
        if lines:
            told = "\n".join(lines)
            return Refusal(message=f"{told}\nNothing was claimed: claim again after that.")
        record = Record(
            id=new_id(),
            keys=list(keys),
            caller=caller,
            token_id=token_id,
            token_name=token_name,
            role=role,
            request_id=request_id,
            began=now.isoformat(),
            until=until.isoformat(),
            transaction=transaction,
        )
        self.records.save(record)
        return record

    def open(self, caller: str, token_id: str | None, claim: object, now: datetime) -> Record:
        """The live claim of this id that the caller took with this token, settled on disk.

        Anyone else's, or none, raises `NoSuchClaim`; one that ended, `ClaimEnded`.
        """
        record = self.mine(caller, token_id, claim, now)
        if record.ended is not None:
            raise ClaimEnded(ended_text(record, now))
        return record

    def mine(self, caller: str, token_id: str | None, claim: object, now: datetime) -> Record:
        """The claim of this id that the caller took with this token, live or ended, settled
        on disk. Anyone else's, or none, raises `NoSuchClaim`."""
        record = self.find(claim, now)
        if not record.taken_by(caller, token_id):
            raise missing(claim)
        return record

    def find(self, claim: object, now: datetime) -> Record:
        """The claim of this id, whoever's, settled on disk. None raises `NoSuchClaim`."""
        record = self.records.load(claim)
        if record is None or not self._settle(record, now):
            raise missing(claim)
        return record

    def renew(self, record: Record, until: datetime) -> Record:
        """Move a live claim's end to `until`."""
        record.until = until.isoformat()
        self.records.save(record)
        return record

    def release(self, record: Record, how: str, now: datetime) -> Record:
        """End a claim `how`, now. One that ended already stays as it ended."""
        if record.ended is None:
            record.end(how, now)
            self._drop(record)
            self.records.save(record)
        return record

    def _settled(
        self, record: Record, now: datetime, ends: dict[str, datetime | None] | None = None
    ) -> bool:
        """Settle a claim's record in memory, and say whether it is still kept.

        A live one whose transaction ended, before its `until`, ended with it; one past its
        `until` expired then. An ended one is forgotten `KEPT` after it ended. `ends` keeps
        when each transaction ended, for a read of many claims.
        """
        if record.ended is None:
            until = record.until_time()
            ended = None
            if record.transaction is not None:
                ends = {} if ends is None else ends
                if record.transaction not in ends:
                    ends[record.transaction] = self._transaction_end(record.transaction, now)
                ended = ends[record.transaction]
            if ended is not None and ended < until:
                record.end(TRANSACTION_ENDED, ended)
            elif until <= now:
                record.end(EXPIRED, until)
        return record.ended is None or now < record.ended_until()

    def _settle(self, record: Record, now: datetime) -> bool:
        """`_settled`, made durable: a record that ended is saved, one forgotten removed. The
        keys a claim drops are kept first, so a stop between leaves the claim to end again,
        never its keys lost."""
        ended = record.ended
        kept = self._settled(record, now)
        if record.ended != ended:
            self._drop(record)
        if not kept:
            self.records.remove(record)
            return False
        if record.ended != ended:
            self.records.save(record)
        return True

    def _drop(self, record: Record) -> None:
        """Keep as dropped the keys a claim that just ended drops."""
        since = datetime.fromisoformat(record.ended_at or record.until)
        for key in record.dropped(self.completes):
            self.dropped.add(key, record.ended or EXPIRED, since)


def by_key(live: Iterable[Record]) -> dict[str, Record]:
    """Claims by each key they hold: only one live claim holds a key."""
    return {key: record for record in live for key in record.keys}


def held_lines(
    keys: Iterable[str], held: Mapping[str, Record], now: datetime, owner: bool
) -> list[str]:
    """What says who holds each of `keys` that a claim of `held`, by key, holds: `held_text`
    without its full stop, to go on in a sentence."""
    return [held_text(key, held[key], now, owner).removesuffix(".") for key in keys if key in held]


def held_text(key: str, record: Record, now: datetime, owner: bool) -> str:
    """What a caller is told of a key another claim holds: until when, and by whom only when
    the caller is the app's owner."""
    if owner:
        token = f" with the token {record.token_name!r}" if record.token_name else ""
        whom = f"{record.caller}{token}"
    else:
        whom = "another run"
    return f"{key} is claimed by {whom} until {clock(record.until_time(), now)}."


def ended_text(record: Record, now: datetime) -> str:
    """How a claim ended, as a later call with its id is told."""
    return f"{ended_phrase(record, now)}. Take a new claim to go on."


def ended_phrase(record: Record, now: datetime) -> str:
    """How and when a claim ended, without a full stop: "Claim c-… expired at …"."""
    how = {
        RELEASED: "was released",
        EXPIRED: "expired",
        TRANSACTION_ENDED: "ended with its transaction",
        RELEASED_BY_OWNER: "was released by the app's owner",
    }.get(record.ended or "", "ended")
    when = clock(datetime.fromisoformat(record.ended_at or record.until), now)
    return f"Claim {record.id} {how} at {when}"


def clock(moment: datetime, now: datetime) -> str:
    """A time as an answer gives it: to the second, in the zone of `now`."""
    return moment.astimezone(now.tzinfo).isoformat(timespec="seconds")


def missing(claim: object) -> NoSuchClaim:
    """The error for a claim id the caller can't use: none, or anyone else's."""
    return NoSuchClaim(f"You have no claim {shown(claim)}.")
