"""The database keeps each app's webhooks: their address, role, generation and last outcome,
never a secret. At most `MAX_WEBHOOKS` per app, and they go with their app."""

import re
import threading
from datetime import timedelta

import pytest

from cliquet_server.db import MAX_WEBHOOK_STATUS, MAX_WEBHOOKS, Database, WebhookInfo

from .server_helpers import NOW

INTAKE = "https://runner.example.com/webhooks/intake"


def _app(database: Database, login: str = "sam", name: str = "support") -> None:
    database.person_for("issuer", f"subject-{login}", f"{login}@example.com", login, NOW)
    database.create_app(login, name, NOW)


def test_a_webhook_is_kept_with_its_role_address_and_first_generation(database: Database) -> None:
    _app(database)
    made = database.add_webhook("sam", "support", "intake", INTAKE, NOW, made_by="Hermes")
    assert re.fullmatch(r"wh_[0-9a-f]{16}", made.id)
    assert made == WebhookInfo(
        made.id, "sam", "support", "intake", INTAKE, 1, "Hermes", NOW, None, None, None
    )
    assert database.webhooks("sam", "support") == [made]
    # An app without roles has a webhook for all of its work.
    database.create_app("sam", "notes", NOW)
    plain = database.add_webhook("sam", "notes", None, INTAKE, NOW + timedelta(seconds=1))
    assert (plain.role, plain.made_by) == (None, None)
    assert database.all_webhooks() == [plain, made]


def test_the_webhooks_are_listed_oldest_first_and_each_app_has_its_own(
    database: Database,
) -> None:
    _app(database)
    _app(database, "ann", "desk")
    first = database.add_webhook("sam", "support", "intake", INTAKE, NOW)
    second = database.add_webhook("sam", "support", "comms", INTAKE, NOW + timedelta(minutes=1))
    other = database.add_webhook("ann", "desk", "intake", INTAKE, NOW)
    assert first.id != second.id
    assert database.webhooks("sam", "support") == [first, second]
    assert database.webhooks("ann", "desk") == [other]
    assert database.webhooks("sam", "nothing") == []
    assert database.all_webhooks() == [other, first, second]


def test_an_app_has_at_most_ten_webhooks(database: Database) -> None:
    _app(database)
    for number in range(MAX_WEBHOOKS):
        database.add_webhook("sam", "support", "intake", f"{INTAKE}/{number}", NOW)
    with pytest.raises(ValueError, match="has 10 webhooks, the most an app may have"):
        database.add_webhook("sam", "support", "intake", f"{INTAKE}/more", NOW)
    assert len(database.webhooks("sam", "support")) == MAX_WEBHOOKS


def test_the_same_address_for_the_same_role_is_refused(database: Database) -> None:
    _app(database)
    database.add_webhook("sam", "support", "intake", INTAKE, NOW)
    with pytest.raises(ValueError, match="already calls this address for intake"):
        database.add_webhook("sam", "support", "intake", INTAKE, NOW)
    # Another role may share the runner's address.
    database.add_webhook("sam", "support", "comms", INTAKE, NOW)


def test_webhooks_added_at_once_never_pass_the_most_nor_repeat(database: Database) -> None:
    _app(database)
    database.create_app("sam", "notes", NOW)
    for number in range(MAX_WEBHOOKS - 1):
        database.add_webhook("sam", "support", "intake", f"{INTAKE}/{number}", NOW)
    # Eight requests at the same moment: one more fits, and one address without a role once.
    adds: list[tuple[str, str | None, str]] = [
        ("support", "intake", f"{INTAKE}/more/{number}") for number in range(8)
    ]
    adds += [("notes", None, INTAKE)] * 8
    start = threading.Barrier(len(adds))
    refused: list[str] = []

    def add(name: str, role: str | None, url: str) -> None:
        start.wait()
        try:
            database.add_webhook("sam", name, role, url, NOW)
        except ValueError as error:
            refused.append(str(error))

    threads = [threading.Thread(target=add, args=one) for one in adds]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(database.webhooks("sam", "support")) == MAX_WEBHOOKS
    assert len(database.webhooks("sam", "notes")) == 1
    assert sorted(refused) == sorted(
        ["sam/notes already calls this address: use the webhook it has."] * 7
        + [
            f"sam/support has {MAX_WEBHOOKS} webhooks, the most an app may have. "
            "Delete one it no longer needs first."
        ]
        * 7
    )


def test_a_webhook_needs_an_app_of_the_owner_and_an_address_that_fits(
    database: Database,
) -> None:
    _app(database)
    with pytest.raises(ValueError, match="there is no app sam/other"):
        database.add_webhook("sam", "other", "intake", INTAKE, NOW)
    with pytest.raises(ValueError, match="is not the owner of support"):
        database.add_webhook("ann", "support", "intake", INTAKE, NOW)
    with pytest.raises(ValueError, match="at most 2000 characters"):
        database.add_webhook("sam", "support", "intake", INTAKE + "x" * 2000, NOW)
    # Encoded, a long address of other characters would pass what an index may hold.
    for address in (f"{INTAKE}/{'é' * 1000}", "https://bücher.example/hooks"):
        with pytest.raises(ValueError, match="percent-encode its path, and write its host in"):
            database.add_webhook("sam", "support", "intake", address, NOW)
    with pytest.raises(ValueError, match="offset"):
        database.add_webhook("sam", "support", "intake", INTAKE, NOW.replace(tzinfo=None))
    assert database.all_webhooks() == []


def test_a_webhook_is_deleted_only_from_its_own_app(database: Database) -> None:
    _app(database)
    _app(database, "ann", "desk")
    made = database.add_webhook("sam", "support", "intake", INTAKE, NOW)
    assert database.delete_webhook("ann", "desk", made.id) is False
    assert database.delete_webhook("sam", "support", "wh_0000000000000000") is False
    assert database.webhooks("sam", "support") == [made]
    assert database.delete_webhook("sam", "support", made.id) is True
    assert database.delete_webhook("sam", "support", made.id) is False
    assert database.webhooks("sam", "support") == []


def test_a_call_s_outcome_is_kept_and_failing_counts_from_the_first_failure(
    database: Database,
) -> None:
    _app(database)
    made = database.add_webhook("sam", "support", "intake", INTAKE, NOW)
    later = [NOW + timedelta(minutes=minutes) for minutes in range(4)]
    first = database.record_webhook_call("sam", "support", made.id, later[0], "timeout", ok=False)
    assert first is not None
    assert (first.last_called_at, first.last_status, first.failing_since) == (
        later[0],
        "timeout",
        later[0],
    )
    again = database.record_webhook_call("sam", "support", made.id, later[1], "503", ok=False)
    assert again is not None and (again.last_status, again.failing_since) == ("503", later[0])
    fine = database.record_webhook_call("sam", "support", made.id, later[2], "200", ok=True)
    assert fine is not None and (fine.last_called_at, fine.failing_since) == (later[2], None)
    assert database.webhooks("sam", "support") == [fine]
    # A status is short: a long one is cut.
    long = database.record_webhook_call("sam", "support", made.id, later[3], "x" * 500, ok=False)
    assert long is not None and long.last_status == "x" * MAX_WEBHOOK_STATUS


def test_a_webhook_not_called_keeps_its_last_call_and_isn_t_failing(database: Database) -> None:
    _app(database)
    made = database.add_webhook("sam", "support", "intake", INTAKE, NOW)
    later = NOW + timedelta(minutes=1)
    database.record_webhook_call("sam", "support", made.id, NOW, "503", ok=False)
    # Its role is gone: nothing is sent, and the status says why.
    skipped = database.record_webhook_call(
        "sam",
        "support",
        made.id,
        later,
        "skipped: the app no longer declares intake",
        ok=False,
        called=False,
    )
    assert skipped is not None
    assert (skipped.last_called_at, skipped.last_status, skipped.failing_since) == (
        NOW,
        "skipped: the app no longer declares intake",
        None,
    )


def test_the_outcome_of_a_webhook_deleted_meanwhile_is_dropped(database: Database) -> None:
    _app(database)
    _app(database, "ann", "desk")
    made = database.add_webhook("sam", "support", "intake", INTAKE, NOW)
    # Another app's name never reaches it.
    assert database.record_webhook_call("ann", "desk", made.id, NOW, "200", ok=True) is None
    database.delete_webhook("sam", "support", made.id)
    assert database.record_webhook_call("sam", "support", made.id, NOW, "200", ok=True) is None
    assert database.all_webhooks() == []


def test_deleting_an_app_deletes_its_webhooks(database: Database) -> None:
    _app(database)
    database.create_app("sam", "desk", NOW)
    database.add_webhook("sam", "support", "intake", INTAKE, NOW)
    kept = database.add_webhook("sam", "desk", "intake", INTAKE, NOW)
    database.delete_app("sam", "support")
    assert database.webhooks("sam", "support") == []
    assert database.all_webhooks() == [kept]
    # An app made again with the same name starts with none.
    database.create_app("sam", "support", NOW)
    assert database.webhooks("sam", "support") == []


def test_closing_an_account_deletes_its_apps_webhooks(database: Database) -> None:
    _app(database)
    _app(database, "ann", "desk")
    database.add_webhook("sam", "support", "intake", INTAKE, NOW)
    kept = database.add_webhook("ann", "desk", "intake", INTAKE, NOW)
    database.close_account("sam", NOW)
    # The app is still there while its files are removed, but nobody's runner is called.
    assert database.app("sam", "support") is not None
    assert database.webhooks("sam", "support") == []
    assert database.all_webhooks() == [kept]
