import itertools
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import HEADER
from test_runtime import LOG_APP, NOW, make_app

from cliquet import Caller, claim_rules
from cliquet import claims as cl
from cliquet.errors import Denied
from cliquet.functions import app_functions
from cliquet.runtime import InvalidArguments, Refusal, Runtime, history_entry, with_claims
from cliquet.transactions import NoSuchTransaction
from cliquet.worker import Worker

# The kinds of claim of the office's first version.
KINDS = """\
office.claimable(
    "request",
    "A customer request, by its id",
    roles=["owner", "investigator", "intake"],
    minutes=30,
    max_minutes=120,
)
office.claimable(
    "report", "An account's monthly report", roles=["owner"], minutes=60, max_minutes=360
)
"""


def office_app(kinds: str) -> str:
    """The office's app.py, which declares `kinds`. Its PEP 723 block comes from conftest: one
    in this file would make it a script to ty."""
    return HEADER + OFFICE_APP.replace("# kinds\n", kinds)


OFFICE_APP = """\
\"\"\"An office's requests, which agents investigate.\"\"\"

from cliquet import ActionContext, App

office = App("office", files=["log.txt"], roles=["owner", "investigator", "intake", "reader"])
# kinds


@office.action(roles=["owner", "investigator", "intake"])
def note(ctx: ActionContext, line: str) -> None:
    \"\"\"Add a line.\"\"\"
    with open("log.txt", "a") as f:
        f.write(line + "\\n")
"""

OWNER = Caller("sam", "owner")
# Two runs of one routine share a person and a token.
RUN = Caller("robin", "investigator", token_id="tok-1")
OTHER_TOKEN = Caller("robin", "investigator", token_id="tok-2")
INTAKE = Caller("ines", "intake")
READER = Caller("rae", "reader")

_engines = itertools.count()


@dataclass
class Office:
    """An app whose agents claim requests, served on a clock the test moves."""

    rt: Runtime
    clock: list[datetime]

    def at(self, minutes: float) -> datetime:
        """Move the clock to `minutes` after `NOW`."""
        self.clock[0] = NOW + timedelta(minutes=minutes)
        return self.clock[0]

    def take(self, caller: Caller, *keys: str, **more: Any) -> cl.Record:
        """Take a claim that must be taken."""
        taken = self.rt.take_claim(caller, list(keys), **more)
        assert isinstance(taken, cl.Record), taken
        return taken

    def refused(self, caller: Caller, *keys: str, **more: Any) -> str:
        """Take a claim that must be refused, and say what it was refused with."""
        taken = self.rt.take_claim(caller, list(keys), **more)
        assert isinstance(taken, Refusal), taken
        return taken.message or ""

    def record(self, claim: str) -> cl.Record:
        """A claim's record as it is on disk."""
        record = self.rt.claims.records.load(claim)
        assert record is not None
        return record


def engine(rt: Runtime) -> Worker:
    """An engine of the app as its app.py is now, in a module of its own."""
    return Worker(rt.app_file, f"cliquet_claims_{next(_engines)}")


@pytest.fixture
def office(tmp_path: Path) -> Iterator[Office]:
    clock = [NOW]
    source = office_app(KINDS)
    rt = make_app(tmp_path / "office", source, {"log.txt": ""}, owner="sam", clock=lambda: clock[0])
    yield Office(rt, clock)
    rt.close()


def test_a_claim_holds_every_key_until_its_end(office: Office) -> None:
    taken = office.take(RUN, "request:r-12", "request:r-15", token_name="investigation agent")
    assert cl.is_id(taken.id)
    assert taken.keys == ["request:r-12", "request:r-15"]
    assert taken.until_time() == NOW + timedelta(minutes=30)
    assert (taken.caller, taken.token_id, taken.role) == ("robin", "tok-1", "investigator")
    live = office.rt.live_claims(RUN)
    assert set(live) == {"request:r-12", "request:r-15"}
    view = live["request:r-12"]
    assert (view.by, view.token_name, view.until, view.mine) == (
        "robin",
        "investigation agent",
        NOW + timedelta(minutes=30),
        True,
    )
    # The same person with another token, or another person, didn't take it.
    assert not office.rt.live_claims(OTHER_TOKEN)["request:r-12"].mine
    assert not office.rt.live_claims(OWNER)["request:r-12"].mine
    assert office.rt.holder("request:r-15", NOW) == taken
    assert office.rt.claim_holds(taken.id, "request:r-12", NOW)
    assert not office.rt.claim_holds(taken.id, "request:r-99", NOW)


def test_a_person_without_a_token_took_their_own_claim(office: Office) -> None:
    office.take(INTAKE, "request:r-1")
    assert office.rt.live_claims(INTAKE)["request:r-1"].mine
    assert not office.rt.live_claims(Caller("ines", "intake", token_id="tok-3"))["request:r-1"].mine


def test_a_claim_takes_every_key_or_none(office: Office) -> None:
    office.take(RUN, "request:r-1")
    message = office.refused(INTAKE, "request:r-2", "request:r-1")
    assert "request:r-1 is claimed by another run until 2026-11-10T19:00:00+01:00." in message
    assert "request:r-2" not in message
    assert set(office.rt.live_claims(INTAKE)) == {"request:r-1"}
    assert office.rt.holder("request:r-2", NOW) is None


def test_only_the_owner_is_told_who_holds_a_key(office: Office) -> None:
    office.take(RUN, "request:r-1", token_name="investigation agent")
    member = office.refused(INTAKE, "request:r-1")
    assert "another run" in member
    assert "robin" not in member and "investigation agent" not in member
    owner = office.refused(OWNER, "request:r-1")
    assert "request:r-1 is claimed by robin with the token 'investigation agent' until" in owner
    # The claim's id holds it, so no refusal gives it away, the owner's neither.
    taken = office.rt.holder("request:r-1", NOW)
    assert taken is not None and taken.id not in owner
    # Another run of the same routine, with the same token, is another run.
    assert "another run" in office.refused(RUN, "request:r-1")


def test_a_claim_expires_at_its_end_and_is_kept_a_day(office: Office) -> None:
    first = office.take(RUN, "request:r-12")
    office.at(29)
    assert office.rt.holder("request:r-12", office.clock[0]) == first
    # At its end, another run takes the key.
    office.at(30)
    assert office.rt.live_claims(RUN) == {}
    second = office.take(OTHER_TOKEN, "request:r-12")
    expired = office.record(first.id)
    assert (expired.ended, expired.ended_at) == (cl.EXPIRED, first.until)
    assert not office.rt.claim_holds(first.id, "request:r-12", office.clock[0])
    assert office.rt.claim_holds(second.id, "request:r-12", office.clock[0])
    # Ended at its until, not when it was noticed: an hour later, it still says so.
    office.at(90)
    office.take(OWNER, "report:acme/2026-11")
    assert office.record(first.id).ended_at == first.until
    # A day after it ended, the next write forgets it.
    office.at(30 + 24 * 60 - 1)
    office.take(OWNER, "report:acme/2026-12")
    assert office.record(first.id).ended == cl.EXPIRED
    office.at(30 + 24 * 60)
    office.take(OWNER, "report:acme/2027-01")
    assert office.rt.claims.records.load(first.id) is None


def test_a_claim_is_renewed_by_whoever_took_it(office: Office) -> None:
    taken = office.take(RUN, "request:r-1")
    office.at(20)
    renewed = office.rt.renew_claim(RUN, taken.id, 100)
    assert isinstance(renewed, cl.Record)
    assert renewed.until_time() == NOW + timedelta(minutes=120)
    assert office.record(taken.id).until == renewed.until
    # By default, for the kind's length, from now.
    renewed = office.rt.renew_claim(RUN, taken.id)
    assert isinstance(renewed, cl.Record)
    assert renewed.until_time() == NOW + timedelta(minutes=50)
    with pytest.raises(InvalidArguments, match="minutes must be a whole number from 1 to 120"):
        office.rt.renew_claim(RUN, taken.id, 121)
    # The same person with another token, the owner and anyone else have no such claim.
    for caller in (OTHER_TOKEN, OWNER, INTAKE):
        with pytest.raises(cl.NoSuchClaim, match=f"You have no claim {taken.id}"):
            office.rt.renew_claim(caller, taken.id)
    with pytest.raises(cl.NoSuchClaim, match="You have no claim 'nope'"):
        office.rt.renew_claim(RUN, "nope")


def test_an_ended_claim_can_t_be_renewed(office: Office) -> None:
    taken = office.take(RUN, "request:r-1")
    office.at(31)
    with pytest.raises(cl.ClaimEnded, match=f"Claim {taken.id} expired at 2026-11-10T19:00:00"):
        office.rt.renew_claim(RUN, taken.id)
    released = office.take(RUN, "request:r-2")
    office.rt.release_claim(RUN, released.id)
    with pytest.raises(cl.ClaimEnded, match="was released at"):
        office.rt.renew_claim(RUN, released.id)


def test_a_claim_on_a_kind_the_app_dropped_ends_on_time(office: Office) -> None:
    kept = office.take(OWNER, "report:acme/2026-11")
    dropped = office.take(RUN, "request:r-1")
    # A new version drops requests, and makes reports shorter.
    shorter = 'office.claimable("report", "Reports", roles=["owner"], minutes=10, max_minutes=20)\n'
    office.rt.app_file.write_text(office_app(shorter))
    office.rt.new_version(engine(office.rt))
    assert set(office.rt.live_claims(OWNER)) == {"report:acme/2026-11", "request:r-1"}
    refused = office.rt.renew_claim(RUN, dropped.id)
    assert isinstance(refused, Refusal)
    assert refused.message == (
        f"Claim {dropped.id} can't be renewed: this version of the app no longer declares "
        "request. It ends at 2026-11-10T19:00:00+01:00."
    )
    # The new lengths apply from the next renewal.
    with pytest.raises(InvalidArguments, match="from 1 to 20"):
        office.rt.renew_claim(OWNER, kept.id, 60)
    renewed = office.rt.renew_claim(OWNER, kept.id)
    assert isinstance(renewed, cl.Record)
    assert renewed.until_time() == NOW + timedelta(minutes=10)
    office.at(30)
    assert office.rt.live_claims(OWNER) == {}


def test_a_claim_is_released_by_whoever_took_it(office: Office) -> None:
    taken = office.take(RUN, "request:r-1")
    for caller in (OTHER_TOKEN, INTAKE):
        with pytest.raises(cl.NoSuchClaim):
            office.rt.release_claim(caller, taken.id)
    office.at(5)
    released = office.rt.release_claim(RUN, taken.id)
    assert (released.ended, released.ended_at) == (cl.RELEASED, office.clock[0].isoformat())
    assert office.record(taken.id) == released
    assert office.rt.live_claims(RUN) == {}
    # Released again, it answers as it ended.
    office.at(6)
    assert office.rt.release_claim(RUN, taken.id) == released
    office.take(INTAKE, "request:r-1")


def test_the_owner_releases_anyone_s_claim_by_its_id_or_key(office: Office) -> None:
    first = office.take(RUN, "request:r-1", "request:r-2")
    second = office.take(INTAKE, "request:r-3")
    assert office.rt.release_claim(OWNER, first.id).ended == cl.RELEASED_BY_OWNER
    assert office.rt.release_claim(OWNER, key="request:r-3").ended == cl.RELEASED_BY_OWNER
    assert office.record(second.id).ended == cl.RELEASED_BY_OWNER
    # Their own is released as anyone's.
    own = office.take(OWNER, "report:acme/2026-11")
    assert office.rt.release_claim(OWNER, key="report:acme/2026-11").ended == cl.RELEASED
    assert office.record(own.id).ended == cl.RELEASED
    with pytest.raises(InvalidArguments, match="No live claim holds 'request:r-1'"):
        office.rt.release_claim(OWNER, key="request:r-1")
    with pytest.raises(cl.NoSuchClaim):
        office.rt.release_claim(OWNER, "c-0000000000000000")
    office.take(RUN, "request:r-4")
    with pytest.raises(Denied, match="Only the app's owner may release a claim by its key"):
        office.rt.release_claim(RUN, key="request:r-4")
    with pytest.raises(InvalidArguments, match="Give the claim's id"):
        office.rt.release_claim(OWNER)


def test_release_takes_a_claim_s_id_or_its_key(office: Office) -> None:
    first = office.take(RUN, "request:r-1")
    second = office.take(INTAKE, "request:r-2")
    assert office.rt.release(OWNER, first.id).ended == cl.RELEASED_BY_OWNER
    assert office.rt.release(OWNER, "request:r-2").id == second.id
    mine = office.take(RUN, "request:r-3")
    with pytest.raises(Denied, match="Only the app's owner may release a claim by its key"):
        office.rt.release(RUN, "request:r-3")
    with pytest.raises(Denied, match=f"changed data under claim {mine.id}"):
        office.rt.release(OWNER, "request:r-3", relied={mine.id})
    with pytest.raises(Denied, match=f"changed data under claim {mine.id}"):
        office.rt.release(RUN, mine.id, relied={mine.id})
    with pytest.raises(InvalidArguments, match="No live claim holds 'request:r-9'"):
        office.rt.release(OWNER, "request:r-9", relied={mine.id})
    assert office.rt.release(RUN, mine.id).ended == cl.RELEASED


@pytest.mark.parametrize("end", ["commit", "rollback", "publish"])
def test_a_claim_taken_in_a_transaction_ends_with_it(office: Office, end: str) -> None:
    transaction = office.rt.begin(INTAKE)
    office.rt.call(INTAKE, "note", {"line": "merged"}, transaction=transaction)
    taken = office.take(INTAKE, "request:r-1", transaction=transaction)
    alone = office.take(INTAKE, "request:r-2")
    assert taken.transaction == transaction
    office.at(5)
    if end == "commit":
        office.rt.commit_transaction(INTAKE, transaction)
    elif end == "rollback":
        office.rt.rollback(INTAKE, transaction)
    else:
        office.rt.end_transactions()
    ended = office.record(taken.id)
    assert (ended.ended, ended.ended_at) == (cl.TRANSACTION_ENDED, office.clock[0].isoformat())
    assert set(office.rt.live_claims(INTAKE)) == {"request:r-2"}
    assert office.record(alone.id).ended is None


def test_a_claim_taken_in_a_transaction_ends_when_it_is_dropped(office: Office) -> None:
    transaction = office.rt.begin(INTAKE)
    taken = office.take(INTAKE, "request:r-1", minutes=120, transaction=transaction)
    office.at(59)
    assert set(office.rt.live_claims(INTAKE)) == {"request:r-1"}
    # Nothing ends an idle transaction but the next look at it: its claim is no longer live.
    office.at(60)
    assert office.rt.live_claims(INTAKE) == {}
    assert not office.rt.claim_holds(taken.id, "request:r-1", office.clock[0])
    # Noticed later, it ended an hour after the transaction's last change, all the same.
    office.at(90)
    office.take(RUN, "request:r-1")
    ended = office.record(taken.id)
    assert (ended.ended, ended.ended_at) == (cl.TRANSACTION_ENDED, office.at(60).isoformat())


def test_a_claim_that_expires_in_its_transaction_ended_at_its_end(office: Office) -> None:
    transaction = office.rt.begin(INTAKE)
    taken = office.take(INTAKE, "request:r-1", minutes=1, transaction=transaction)
    office.at(2)
    office.rt.rollback(INTAKE, transaction)
    assert (office.record(taken.id).ended, office.record(taken.id).ended_at) == (
        cl.EXPIRED,
        taken.until,
    )


def test_a_claim_is_taken_only_in_the_caller_s_open_transaction(office: Office) -> None:
    transaction = office.rt.begin(INTAKE)
    with pytest.raises(NoSuchTransaction):
        office.rt.take_claim(RUN, ["request:r-1"], transaction=transaction)
    office.rt.rollback(INTAKE, transaction)
    with pytest.raises(InvalidArguments, match="rolled back"):
        office.rt.take_claim(INTAKE, ["request:r-1"], transaction=transaction)
    assert office.rt.live_claims(INTAKE) == {}


def test_a_program_run_again_gets_back_the_claim_it_took(office: Office) -> None:
    taken = office.take(RUN, "request:r-1", "request:r-2", request_id="run-7")
    office.at(1)
    again = office.take(RUN, "request:r-2", "request:r-1", request_id="run-7")
    assert again == taken
    # Not on other keys, by another run, nor by another request.
    assert "another run" in office.refused(RUN, "request:r-1", request_id="run-7")
    keys = ("request:r-1", "request:r-2")
    assert "another run" in office.refused(OTHER_TOKEN, *keys, request_id="run-7")
    assert "another run" in office.refused(RUN, *keys, request_id="run-8")
    other = office.take(RUN, "request:r-3", request_id="run-7")
    assert office.rt.claims_of_request(RUN, "run-7") == [taken, other]
    assert office.rt.claims_of_request(INTAKE, "run-7") == []
    # A claim that ended is still the request's, though it is no longer given back.
    office.rt.release_claim(RUN, taken.id)
    assert [one.ended for one in office.rt.claims_of_request(RUN, "run-7")] == [cl.RELEASED, None]
    assert office.take(RUN, *keys, request_id="run-7").id != taken.id
    with pytest.raises(InvalidArguments, match="request_id must be"):
        office.rt.take_claim(RUN, ["request:r-9"], request_id="no spaces")


def test_a_claim_holds_at_most_50_keys(office: Office) -> None:
    keys = [f"request:r-{n}" for n in range(51)]
    with pytest.raises(InvalidArguments, match="at most 50 keys, and these are 51"):
        office.rt.take_claim(RUN, keys)
    # A key given twice counts once.
    taken = office.take(RUN, *keys[:50], keys[0])
    assert len(taken.keys) == 50


def test_an_app_holds_at_most_so_many_live_claims(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claim_rules, "MAX_LIVE", 3)
    first = office.take(RUN, "request:r-1")
    office.take(RUN, "request:r-2")
    office.take(RUN, "request:r-3")
    assert "already holds 3 live claims, the most it may" in office.refused(RUN, "request:r-4")
    office.rt.release_claim(RUN, first.id)
    office.take(RUN, "request:r-4")


def test_a_role_claims_only_the_kinds_that_list_it(office: Office) -> None:
    with pytest.raises(Denied, match="'request' is not a kind you may claim: none"):
        office.rt.take_claim(READER, ["request:r-1"])
    with pytest.raises(Denied, match="'report' is not a kind you may claim: request"):
        office.rt.take_claim(RUN, ["request:r-1", "report:acme/2026-11"])
    # A kind the app lacks reads to a member as one they may not claim, so they aren't told
    # which kinds it has; the owner is told.
    with pytest.raises(Denied, match="'invoice' is not a kind you may claim: request"):
        office.rt.take_claim(RUN, ["invoice:i-1"])
    with pytest.raises(InvalidArguments, match="no kind 'invoice' to claim: request and report"):
        office.rt.take_claim(OWNER, ["invoice:i-1"])
    with pytest.raises(Denied, match="'nobody' is not a role of this app"):
        office.rt.take_claim(Caller("x", "nobody"), ["request:r-1"])
    assert office.rt.live_claims(OWNER) == {}


@pytest.mark.parametrize(
    ("keys", "minutes", "told"),
    [
        ([], None, "keys must be a list of keys"),
        ("request:r-1", None, "keys must be a list of keys"),
        ([1], None, "keys must be a list of keys"),
        (["r-1"], None, "'r-1' is not a key"),
        (["request:"], None, "'request:' is not a key"),
        (["request:a\nb"], None, "is not a key"),
        (["request:" + "x" * 201], None, "is not a key"),
        (["request:r-1"], 0, "minutes must be a whole number from 1 to 120"),
        (["request:r-1"], 121, "from 1 to 120"),
        (["request:r-1"], True, "from 1 to 120"),
        (["request:r-1"], 1.5, "from 1 to 120"),
        # Two kinds: the shorter longest.
        (["request:r-1", "report:acme/2026-11"], 121, "from 1 to 120"),
    ],
)
def test_keys_and_minutes_of_the_wrong_form_are_refused(
    office: Office, keys: Any, minutes: Any, told: str
) -> None:
    with pytest.raises(InvalidArguments, match=told):
        office.rt.take_claim(OWNER, keys, minutes)
    assert office.rt.live_claims(OWNER) == {}


def test_a_claim_on_two_kinds_lasts_the_shorter_length(office: Office) -> None:
    taken = office.take(OWNER, "request:r-1", "report:acme/2026-11")
    assert taken.until_time() == NOW + timedelta(minutes=30)
    longer = office.take(OWNER, "report:acme/2026-12", minutes=360)
    assert longer.until_time() == NOW + timedelta(minutes=360)


def test_a_value_may_hold_a_colon(office: Office) -> None:
    taken = office.take(OWNER, "report:acme:2026-11")
    assert office.rt.holder("report:acme:2026-11", NOW) == taken


def test_claims_are_not_data(office: Office) -> None:
    head = office.rt.store.head()
    version = office.rt.version(OWNER)
    office.take(RUN, "request:r-1")
    assert office.rt.store.head() == head
    assert office.rt.version(OWNER) == version
    records = list((office.rt.store.git_dir / "app" / "claims").iterdir())
    assert len(records) == 1
    assert records[0].stat().st_mode & 0o777 == 0o600


def test_a_claim_record_that_isn_t_one_is_ignored(office: Office) -> None:
    folder = office.rt.store.git_dir / "app" / "claims"
    taken = office.take(RUN, "request:r-1")
    (folder / "c-0123456789abcdef.json").symlink_to(folder / f"{taken.id}.json")
    assert office.rt.claims.records.load("c-0123456789abcdef") is None
    assert office.rt.claims.records.load("../transactions/x") is None
    assert [record.id for record in office.rt.claims.records.every()] == [taken.id]


def test_an_ended_claim_leaves_the_live_folder_and_is_swept_after_a_day(office: Office) -> None:
    folder = office.rt.claims.records.folder
    released = office.take(RUN, "request:r-1")
    expired = office.take(RUN, "request:r-2")
    office.rt.release_claim(RUN, released.id)
    assert sorted(path.name for path in folder.glob("c-*.json")) == [f"{expired.id}.json"]
    assert (folder / "ended" / f"{released.id}.json").is_file()
    # One that expired is no longer live, though it stays in the folder until the next write.
    office.at(30)
    assert office.rt.live_claims(RUN) == {}
    office.take(OWNER, "report:acme/2026-11")
    assert not (folder / f"{expired.id}.json").exists()
    assert office.record(expired.id).ended == cl.EXPIRED
    # What ended is still read by its id, and with what its request took.
    assert office.record(released.id).ended == cl.RELEASED
    office.at(24 * 60 + 30)
    office.take(OWNER, "report:acme/2026-12")
    for gone in (released, expired):
        assert office.rt.claims.records.load(gone.id) is None
    # The report claimed at 30 minutes, for an hour, ended at 90: it is kept a day after.
    assert len(list((folder / "ended").iterdir())) == 1
    # A stop between writing an ended record and removing its live one leaves both: the
    # ended one wins.
    stuck = office.take(RUN, "request:r-3")
    live = (folder / f"{stuck.id}.json").read_bytes()
    office.rt.release_claim(RUN, stuck.id)
    (folder / f"{stuck.id}.json").write_bytes(live)
    assert "request:r-3" not in office.rt.live_claims(RUN)
    assert office.record(stuck.id).ended == cl.RELEASED
    assert [record.id for record in office.rt.claims.records.every()].count(stuck.id) == 1


def test_a_claim_that_ends_while_it_is_read_is_found(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read takes no lock, and the record of a claim that ends moves to another folder: a
    read that looked there first would miss one that moves meanwhile."""
    records = office.rt.claims.records

    def release_once_asked(claim: str, question: str, place: Path) -> None:
        real = getattr(Path, question)

        def asked(self: Path) -> bool:
            found = real(self)
            if self == place:
                monkeypatch.undo()
                office.rt.release_claim(RUN, claim)
            return found

        monkeypatch.setattr(Path, question, asked)

    first = office.take(RUN, "request:r-1").id
    release_once_asked(first, "is_dir", records.ended)
    assert [record.id for record in records.every()] == [first]
    second = office.take(RUN, "request:r-2").id
    release_once_asked(second, "is_file", records.ended / f"{second}.json")
    assert office.rt.claims.settled(second, NOW) is not None


def test_only_one_of_many_runs_claims_a_key(office: Office) -> None:
    # Two runtimes on the same repository, as two processes: each with its own lock in this
    # process, and the file lock between them.
    other = Runtime(
        office.rt.app_file,
        engine=engine(office.rt),
        clock=lambda: office.clock[0],
        owner="sam",
    )
    runtimes = [office.rt, other] * 4
    barrier = threading.Barrier(len(runtimes))
    answers: list[cl.Record | Refusal] = []

    def take(rt: Runtime, n: int) -> None:
        caller = Caller(f"run-{n}", "investigator")
        barrier.wait()
        answers.append(rt.take_claim(caller, ["request:r-1", f"request:mine-{n}"]))

    threads = [threading.Thread(target=take, args=(rt, n)) for n, rt in enumerate(runtimes)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    other.close()
    taken = [answer for answer in answers if isinstance(answer, cl.Record)]
    assert len(taken) == 1
    assert len(answers) == len(runtimes)
    live = office.rt.live_claims(OWNER)
    assert set(live) == {"request:r-1", *taken[0].keys}
    assert live["request:r-1"].by == taken[0].caller


def test_only_an_app_with_kinds_of_claim_has_claims_in_its_history(
    office: Office, tmp_path: Path
) -> None:
    store = office.rt.store
    claims = "c-0123456789abcdef, c-fedcba9876543210"
    message = f"note\n\nApp-Action: note\nApp-Caller: sam\nApp-Claim: {claims}\n"
    store.commit(store.head(), {"log.txt": b"one\n"}, message, "sam", NOW)
    office.rt.call(OWNER, "note", {"line": "two"})
    newest, claimed, *_ = (history_entry(entry) for entry in office.rt.history(OWNER))
    assert claimed["claim"] == claims
    assert "claim" not in newest
    assert "claim: " in str(app_functions(office.rt.manifest, "owner").stubs)
    # An app that declares no kind of claim has the history, and the stubs, it had.
    plain = make_app(tmp_path / "log", LOG_APP, {"log.txt": "start\n"}, owner="sam")
    plain.call(OWNER, "append", {"line": "hello"})
    entries = [history_entry(entry) for entry in plain.history(OWNER)]
    assert len(entries) == 2
    assert all("claim" not in entry for entry in entries)
    functions = app_functions(plain.manifest, "owner")
    assert "claim" not in str(functions.stubs) and "claim" not in functions.text
    plain.close()


def test_a_change_made_under_claims_carries_their_ids() -> None:
    trailers = {"App-Remark": "merged"}
    assert with_claims(trailers, []) == trailers
    assert with_claims(trailers, ["c-0123456789abcdef", "c-fedcba9876543210"]) == {
        "App-Remark": "merged",
        "App-Claim": "c-0123456789abcdef, c-fedcba9876543210",
    }
