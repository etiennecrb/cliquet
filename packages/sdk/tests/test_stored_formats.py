"""What an app's repository keeps, byte for byte: the records beside its data, and the messages
of its commits.

Each literal is what apps in use have on disk. A new version goes on with it, and an older one
may be put back, so a format that changes needs a way to read both.
"""

import subprocess
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from conftest import HEADER
from test_runtime import make_app

from cliquet import Caller, claim_rules
from cliquet import claims as cl
from cliquet import dropped as dr
from cliquet import effects as fx
from cliquet import inbox as ib
from cliquet import transactions as tx
from cliquet.execution import Limits, Namespace, Program
from cliquet.function_interpreter import FunctionInterpreter
from cliquet.runtime import Committed, Executed, Runtime

NOW = datetime(2026, 11, 10, 18, 30, tzinfo=ZoneInfo("Europe/Paris"))
LATER = NOW + timedelta(minutes=5)
COMMIT = "c1" * 20
CODE = "b1" * 20
CLAIM = "c-0123456789abcdef"
TRANSACTION = "t-0123456789abcdef"


def kept(folder: Path) -> dict[str, str]:
    """Every file under `folder`, by its path there, with its text. Only its owner reads one."""
    files = [path for path in sorted(folder.rglob("*")) if path.is_file()]
    assert {path.stat().st_mode & 0o777 for path in files} <= {0o600}
    return {path.relative_to(folder).as_posix(): path.read_bytes().decode() for path in files}


def test_a_transaction(tmp_path: Path) -> None:
    records = tx.Records(tmp_path)
    record = tx.Record(TRANSACTION, "sam", COMMIT, CODE, NOW.isoformat())
    record.add_call("append", "c2" * 20, {"line": "café", "n": 2})
    record.add_call("note", "c3" * 20, {}, {CLAIM: ["request:r-1"]}, ["request:r-2"], {CLAIM})
    records.save(record)
    file = "app/transactions/t-0123456789abcdef.json"
    begun = (
        '{"id": "t-0123456789abcdef", "caller": "sam", '
        '"base": "c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1", '
        '"app": "b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1b1", '
        '"began": "2026-11-10T18:30:00+01:00", "calls": ['
        '{"action": "append", "commit": "c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2", '
        '"arguments": "{\\"line\\": \\"café\\", \\"n\\": 2}"}, '
        '{"action": "note", "commit": "c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3c3", '
        '"arguments": "{}", "claims": {"c-0123456789abcdef": ["request:r-1"]}, '
        '"unheld": ["request:r-2"], "passed": ["c-0123456789abcdef"]}], '
    )
    assert kept(tmp_path) == {file: begun + '"ended": null, "ended_at": null, "commit": null}'}
    record.end(tx.COMMITTED, LATER)
    record.commit, record.counted = "c4" * 20, True
    records.save(record)
    assert kept(tmp_path) == {
        file: begun
        + '"ended": "committed", "ended_at": "2026-11-10T18:35:00+01:00", '
        + '"commit": "c4c4c4c4c4c4c4c4c4c4c4c4c4c4c4c4c4c4c4c4", "counted": true}'
    }
    assert records.load(TRANSACTION) == record
    assert tx.ref(TRANSACTION) == "refs/app/transactions/t-0123456789abcdef"


def test_a_claim(tmp_path: Path) -> None:
    records = cl.Records(tmp_path)
    keys = ["request:r-1", "report:acmé"]
    until = (NOW + timedelta(minutes=30)).isoformat()
    record = cl.Record(
        CLAIM, keys, "robin", "tok-1", "The routine", "agent", "run-7", NOW.isoformat(), until
    )
    records.save(record)
    taken = (
        '{"id": "c-0123456789abcdef", "keys": ["request:r-1", "report:acmé"], '
        '"caller": "robin", "token_id": "tok-1", "token_name": "The routine", '
        '"role": "agent", "request_id": "run-7", "began": "2026-11-10T18:30:00+01:00", '
        '"until": "2026-11-10T19:00:00+01:00", "transaction": null, '
    )
    assert kept(tmp_path) == {
        "app/claims/c-0123456789abcdef.json": taken + '"ended": null, "ended_at": null}'
    }
    record.completed.append("request:r-1")
    record.end(cl.RELEASED, LATER)
    records.save(record)
    assert kept(tmp_path) == {
        "app/claims/ended/c-0123456789abcdef.json": taken
        + '"ended": "released", "ended_at": "2026-11-10T18:35:00+01:00", '
        + '"completed": ["request:r-1"]}'
    }
    assert records.load(CLAIM) == record


def test_a_dropped_key_and_the_count_of_those_not_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dropped = dr.Dropped(tmp_path)
    dropped.add("request:é-1", cl.EXPIRED, NOW)
    # Named by the sha256 of its key.
    name = "8cba6b85c74708ee6328349c9237590ac4955f46d2ae3d60f991691eb7714c61"
    item = {
        f"app/dropped/request/{name}.json": '{"key": "request:é-1", "claimable": "request", '
        '"how": "expired", "since": "2026-11-10T18:30:00+01:00"}'
    }
    assert kept(tmp_path) == item
    monkeypatch.setattr(claim_rules, "MAX_DROPPED", 1)
    dropped.add("request:r-2", cl.RELEASED, NOW)
    dropped.add("report:r-3", cl.RELEASED, NOW)
    dropped.add("request:r-4", cl.RELEASED, NOW)
    assert kept(tmp_path) == {**item, "app/dropped/not_kept.json": '{"request": 2, "report": 1}'}
    assert dropped.items(["request"]) == [
        dr.Item("request:é-1", "request", "expired", NOW.isoformat())
    ]


def test_an_effect(tmp_path: Path) -> None:
    outbox = fx.Outbox(tmp_path)
    state = fx.asked_state("tell:d-7", "tell", {"decision": "d-7", "draft": "é"}, COMMIT, NOW)
    outbox.save(state)
    # Named by the sha256 of its key.
    name = "62a095ad6e824c4f2eaa64349b4871dde2211ca9955460a17bcd245f6939f8e3.json"
    asked = (
        '{"key": "tell:d-7", "effect": "tell", '
        '"arguments": {"decision": "d-7", "draft": "é"}, '
        '"commit": "c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1", '
    )
    assert kept(tmp_path) == {
        f"app/effects/tell/open/{name}": asked
        + '"status": "waiting", "asked": "2026-11-10T18:30:00+01:00", '
        + '"changed": "2026-11-10T18:30:00+01:00", "claim": null, "until": null, '
        + '"result": null, "reason": null, "dismissed": false}'
    }
    state.set(fx.DONE, LATER, claim=CLAIM, until=LATER.isoformat(), result={"message": "m-é"})
    outbox.save(state)
    assert kept(tmp_path) == {
        f"app/effects/tell/closed/{name}": asked
        + '"status": "done", "asked": "2026-11-10T18:30:00+01:00", '
        + '"changed": "2026-11-10T18:35:00+01:00", "claim": "c-0123456789abcdef", '
        + '"until": "2026-11-10T18:35:00+01:00", "result": {"message": "m-é"}, '
        + '"reason": null, "dismissed": false}',
        "app/effects/tell/done.json": '["tell:d-7"]',
    }
    assert outbox.load("tell:d-7") == state


def test_an_inbox_item(tmp_path: Path) -> None:
    inbox = ib.Inbox(tmp_path)
    by = Caller("ines", "intake", token_id="tok-1")
    fields, files = {"account": "acmé"}, {"note é.txt": b"one\n"}
    item, _ = inbox.add("ticket", "help", "T-1", "Café", "Hi", fields, files, by, NOW, due=LATER)
    # Named by the sha256 of its source and its id, as a JSON list.
    source = "b2897eea27dab8ea678b7762acf751bd517569e46d9e929cecfe68eea18fe69f.json"
    beside = {
        "app/inbox/ticket/counter.json": "1",
        "app/inbox/ticket/files/1/note_e.txt": "one\n",
        f"app/inbox/ticket/sources/{source}": '{"source": "help", "id": "T-1", "n": 1}',
    }
    arrived = (
        '{"key": "ticket:i-1", "kind": "ticket", "n": 1, "source": "help", "id": "T-1", '
        '"subject": "Café", "text": "Hi", "fields": {"account": "acmé"}, '
        '"files": [{"name": "note_e.txt", "size": 4}], "added": "2026-11-10T18:30:00+01:00", '
        '"by": {"id": "ines", "role": "intake", "token_id": "tok-1", "owner": false}, '
    )
    assert kept(tmp_path) == {
        **beside,
        "app/inbox/ticket/waiting/1.json": arrived
        + '"status": "waiting", "due": "2026-11-10T18:35:00+01:00", "done_at": null, '
        + '"done_commit": null, "refusal": null, "dismissed": false, "revision": 1}',
    }
    inbox.refused(item.key, "Not yet", LATER)
    inbox.complete(item.key, COMMIT, LATER)
    assert kept(tmp_path) == {
        **beside,
        "app/inbox/ticket/closed/1.json": arrived
        + '"status": "done", "due": "2026-11-10T18:35:00+01:00", '
        + '"done_at": "2026-11-10T18:35:00+01:00", '
        + '"done_commit": "c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1c1", '
        + '"refusal": {"message": "Not yet", "at": "2026-11-10T18:35:00+01:00"}, '
        + '"dismissed": false, "revision": 3}',
        "app/inbox/ticket/done.json": '["ticket:i-1"]',
    }
    loaded = inbox.load("ticket:i-1")
    assert loaded is not None and (loaded.by, loaded.due, loaded.done_at) == (by, LATER, LATER)


DESK = (
    HEADER
    + """
\"\"\"Requests, each answered once, whose customers are told.\"\"\"

from cliquet import ActionContext, App

desk = App("desk", files=["log.txt"], roles=["agent"])
REQUEST = desk.claimable("request", "A customer's request", roles=["agent"])


def _write(line: str) -> None:
    with open("log.txt", "a") as f:
        f.write(line + "\\n")


@desk.action(roles=["agent"], claims={"request": REQUEST}, completes={"request": REQUEST})
def answer(ctx: ActionContext, request: str, text: str) -> None:
    \"\"\"Answer a request.\"\"\"
    _write(f"{request}: {text}")


@desk.effect(roles=["agent"], key="request")
def tell(ctx: ActionContext, request: str, text: str) -> None:
    \"\"\"Email the customer of a request.\"\"\"
    _write(f"{request} told: {text}")
"""
)
AGENT = Caller("robin", "agent", token_id="tok-1")


@pytest.fixture
def desk(tmp_path: Path) -> Iterator[Runtime]:
    rt = make_app(tmp_path / "desk", DESK, {"log.txt": ""}, clock=lambda: NOW)
    yield rt
    rt.close()


def message(rt: Runtime, commit: str | None) -> str:
    """A commit's whole message, once its author and its date are as they should be."""
    assert commit is not None
    raw = subprocess.run(
        ["git", "cat-file", "commit", commit], cwd=rt.store.root, capture_output=True, check=True
    ).stdout.decode()
    header, _, text = raw.partition("\n\n")
    assert header.splitlines()[-2:] == [
        "author robin <app@localhost> 1794331800 +0100",
        "committer app <app@localhost> 1794331800 +0100",
    ]
    return text


def test_the_message_of_each_kind_of_change(desk: Runtime) -> None:
    """A publish's is in the server's tests, as the server writes it."""
    claim = desk.take_claim(AGENT, ["request:r-1", "request:r-2"])
    assert isinstance(claim, cl.Record)
    whose = (
        f"App-Caller: robin\nApp-Role: agent\nApp-Code: {desk.store.blob_at('HEAD', 'app.py')}\n"
    )

    called = desk.call(
        AGENT,
        "answer",
        {"request": "r-1", "text": "one"},
        request_id="run-1",
        remark="Answered  as asked",
        agent="The helpdesk",
        claims=[claim.id],
    )
    assert isinstance(called, Committed)
    assert message(desk, called.commit) == (
        "answer\n"
        "\n"
        "App-Action: answer\n"
        f"{whose}"
        "App-Request: run-1\n"
        "App-Remark: Answered as asked\n"
        "App-Agent: The helpdesk\n"
        f"App-Claim: {claim.id}\n"
        "App-Completed: request:r-1\n"
    )

    def program(app: Any) -> None:
        app.answer(text="Yes, « oui »", request="r-2")
        app.tell(text="It is\ndone", request="r-1")

    executed = desk.execute(
        AGENT,
        Program("", (Namespace("app", "app"),), Limits(seconds=5, memory=1 << 26, calls=20)),
        FunctionInterpreter(program),
        person="robin",
        request_id="run-2",
        remark="Told them",
        agent="The helpdesk",
        claims=[claim.id],
    )
    assert isinstance(executed, Executed) and executed.commit is not None
    # The calls' names and arguments are sorted, each effect's are as the call gave them.
    assert message(desk, executed.commit) == (
        "app_execute\n"
        "\n"
        "App-Action: app_execute\n"
        f"{whose}"
        "App-Request: run-2\n"
        "App-Remark: Told them\n"
        "App-Agent: The helpdesk\n"
        f"App-Claim: {claim.id}\n"
        'App-Calls: [{"action":"answer","arguments":{"request":"r-2",'
        '"text":"Yes,\\u0020\\u00ab\\u0020oui\\u0020\\u00bb"}},'
        '{"action":"tell","arguments":{"request":"r-1","text":"It\\u0020is\\ndone"}}]\n'
        "App-Completed: request:r-2\n"
        'App-Effect: {"key":"tell:r-1","effect":"tell",'
        '"arguments":{"text":"It\\u0020is\\ndone","request":"r-1"}}\n'
    )

    (effect,) = executed.effects or []
    desk.report(AGENT, fx.FAILED, effect["claim"], reason="Mailbox full")
    undone = desk.revert(AGENT, executed.commit, request_id="run-3", remark="Not yet")
    assert isinstance(undone, Committed)
    assert message(desk, undone.commit) == (
        "revert\n"
        "\n"
        "App-Action: revert\n"
        f"{whose}"
        f"App-Reverts: {executed.commit}\n"
        "App-Request: run-3\n"
        "App-Remark: Not yet\n"
        'App-Effect-Freed: {"key":"tell:r-1"}\n'
    )

    transaction = desk.begin(AGENT)
    inside = desk.call(AGENT, "tell", {"request": "r-3", "text": ""}, transaction=transaction)
    assert isinstance(inside, Committed)
    assert message(desk, inside.commit) == (
        "tell\n"
        "\n"
        "App-Action: tell\n"
        f"{whose}"
        f"App-Transaction: {transaction}\n"
        'App-Effect: {"key":"tell:r-3","effect":"tell","arguments":{"request":"r-3","text":""}}\n'
    )
    done = desk.commit_transaction(AGENT, transaction)
    assert isinstance(done, Committed)
    assert message(desk, done.commit) == (
        f"Commit transaction {transaction}\n"
        "\n"
        "App-Action: app_commit_transaction\n"
        "App-Caller: robin\n"
        f"App-Transaction: {transaction}\n"
    )
