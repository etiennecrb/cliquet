# Writing the tests

Tests are Python files in the draft, named `tests/test_<name>.py`. They use Cliquet's harness and pytest. `builder.test()` runs them.

`docs("meeting-rooms", "tests/test_meeting_rooms.py")`, `docs("environments", "tests/test_environments.py")` and `docs("ledger", "tests/test_ledger.py")` are complete test files. A shortened version of the first:

```python
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from app import add_room, book, bookings, cancel, no_overlap, office

from cliquet.testing import Connection, Denied, InvalidArguments, World, given

# Thursday 26 November 2026, 08:00 in Paris.
NOW = datetime(2026, 11, 26, 8, 0, tzinfo=ZoneInfo("Europe/Paris"))
FRIDAY = date(2026, 11, 27)

ROOMS = """\
id,name,capacity,opens,closes,days
oak,Oak,8,08:00,19:00,"mon,tue,wed,thu,fri"
"""

BOOKINGS = """\
id,room,date,start,end,attendees,title,booked_by,status
B-0001,oak,2026-11-27,14:00,15:30,8,Client call,camille,booked
"""


def world() -> World:
    return given(office, {"rooms.csv": ROOMS, "bookings.csv": BOOKINGS}, now=NOW)


def member() -> Connection:
    return world().connect("member", id="sam")


def book_oak(conn: Connection, start: str, end: str = "11:00", **more):
    args = {"room": "oak", "date_": FRIDAY, "start": start, "end": end}
    return conn.call(book, **{**args, "attendees": 4, "title": "Sync", **more})


def test_a_booking_is_numbered_and_listed() -> None:
    m = member()
    made = book_oak(m, "10:00").expect_ok()
    assert made.id == "B-0002" and made.booked_by == "sam"
    assert made in m.query(bookings, mine=True)


def test_a_clash_is_refused_with_the_booking_it_meets() -> None:
    # A refusal names the booking as the person knows it, not a line in a file.
    book_oak(member(), "15:00", "16:00").expect_refused(
        message="Oak is already booked 14:00–15:30 (Client call, B-0001)"
    )


def test_an_overlap_written_straight_into_the_file_is_refused() -> None:
    row = "B-0002,oak,2026-11-27,15:00,16:00,2,Sneaky,sam,booked\n"
    world().change("bookings.csv", append=row).expect_refused(by=no_overlap)


def test_a_member_cannot_cancel_someone_else_s_booking() -> None:
    member().call(cancel, booking="B-0001").expect_refused(
        message="B-0001 was booked by camille: only they or an admin may cancel it"
    )


def test_a_time_not_written_hh_mm_is_an_invalid_argument() -> None:
    with pytest.raises(InvalidArguments, match="pattern"):
        book_oak(member(), "9:00")


def test_members_cannot_add_rooms() -> None:
    with pytest.raises(Denied):
        member().call(add_room, room="elm", name="Elm", capacity=2, opens="09:00", closes="17:00")
```

## The harness

- **Setup.** `given(app, files, now=...)` returns a `World`: the app on these files only, with the clock stopped at `now` until `world.advance(minutes=...)` moves it. `now` has a time zone, and `ctx.now` is that instant in the app's `timezone`. Without `now`, the clock is the time the test starts. Files not given start absent: leave a file out to start with no data. A file a pattern declares is given by its name, such as `"2026/01.beancount"`, and a pattern that matches no file given starts with none. An empty string makes an empty file, with no header line. Tests never read the draft's `data/` files: they are the app's first data, gone from the draft after the first publish. `builder.check()` and `builder.test()` refuse a test that names a path in `data/`.
- **Callers.** `world.connect(role)` returns a `Connection`. Leave the role out when the app has one role or none. `world.connect(role, id="ana")` calls as the person whose login is `ana`, for a rule on `ctx.caller.id`: two ids are two people. Without it, `ctx.caller.id` is `"test"`. `world.connect(role, token_id="tok_a")` calls through an API token, for a rule on `ctx.caller.token_id`: two of them are two agents of one person. Without it, `token_id` is `None`, as on the web. `ctx.caller.owner` is `True` for every caller, unless `given` names the owner, as below: then only for that login. `world.connect(role, token_id="tok_a", limited=True)` is an agent with a token limited to the app, which is never the owner: test that it is refused what only the owner decides.
- **Actions.** `call(action, **args)` returns an outcome:
  - `.expect_ok()` when the change was kept. It returns what the action returned, as its own type: `imported = owner.call(import_statement, ...).expect_ok()` gives an `Imported`.
  - `.expect_refused(by=invariant)` or `.expect_refused(message="...")` when it was refused. `message` is compared whole. Both return the messages, so you can check their wording.
  - `.commit` is `None` when nothing changed.
  - **A file argument** takes the file itself, never a reference: a `Path` to a file the test writes, such as `tmp_path / "march.csv"` with pytest's `tmp_path`, or the file's bytes. The action reads it as it reads a file the person uploads: `owner.call(import_export, export=path).expect_ok()`. A `str` is refused, since an agent passes a reference there.
- **Queries.** `query(query, **args)` returns the result, rebuilt from the JSON an agent gets, as its own type, as `expect_ok` does. Don't call the query function yourself in a test: it needs a `ctx`. Compare the result to models with plain `assert`. A query that refuses raises `Refused`.
- **Views.** `view(view, **args)` lays a view out for that caller and returns the screen: see `docs("tests", "Testing views")`.
- **Errors.** An argument breaking its `Field` raises `InvalidArguments`. A role that may not call raises `Denied`. Test them with `pytest.raises`. `cliquet.testing` exports both, and `Refused`.
- **Testing an invariant alone.** `world.change(file, replace=(old, new))` or `append=` edits a file directly, bypassing actions, and returns an outcome like `call`. A file a pattern declares may be a new one, in a new folder. The invariants see it as `ctx.action == "app_change"`.
- **A write that depends on a read.** `connection.data_version` is the `data_version` a query's answer gives it now, and `connection.if_unchanged_since(version).call(...)` makes a call as an agent that passes it: refused if the data changed meanwhile. Use it when `instructions.md` tells agents to pass it: read, let another caller change the data, and check that the call is refused, then that it runs with the new version.
- **Transactions.** `connection.begin()` returns a `Transaction`, with the same `call`, `query` and `view`, which read and change its data only, then `commit()`, which returns an outcome like `call`, and `rollback()`. Use it when `instructions.md` tells agents to use one: check that the calls together pass, that a query inside sees them and one outside doesn't, then commit. A refusal inside a transaction counts for the rule that every invariant refuses once. A call with a transaction that ended raises `InvalidArguments`, saying how it ended.
- **Arguments by name.** Pass them by name, through small typed helpers like `staff()` above.

Import the app's functions from `app`, and the harness from `cliquet.testing`. `pytest` is there for the tests: don't list it in the block at the top of `app.py`.

## Testing claims

When the app declares kinds of claim, show that a second run is refused. `given(app, files, now=NOW, owner="sam")` makes the person whose login is `sam` the app's owner: only they are told who holds a key, and the others "another run". Without `owner`, every caller is the owner. `world.connect(role, id="robin", token_id="tok_a", token_name="investigation agent")` is one run of a routine: connect twice with the same token for two runs.

- **Take.** `connection.take_claim(["request:r-12"], minutes=30)` claims every key, or none, and returns a `Claimed`: the same caller, whose calls count on the claim, as a program sent with its id in `claims`. A call on a key held by another claim is refused. It has `.id`, `.keys` and `.until`, then `renew(minutes)` and `release()`. A held key raises `Refused`, saying until when.
- **Another run.** Call with a connection that didn't take the claim: `.expect_refused(message=...)` shows it is claimed by another run until when.
- **Time.** `world.advance(minutes=30)` moves the clock, so a claim expires. Then another run takes the key, and the first run's call, with its `Claimed` or with `connection.with_claim(old_id)`, is refused. `connection.with_claim(*ids)` is the same caller, whose calls count on those claims, as a later program sent with `claims=[...]`.
- **The owner.** `owner.release_claim("request:r-12")` ends whoever's claim holds that key, for a run that is stuck.
- **Transactions.** `transaction.take_claim(keys)` takes a claim that ends with the transaction.
- **Queries and views** see the live claims as `ctx.claims`, through `query` and `view` as usual.
- **What needs you.** When actions complete kinds, `connection.needs_you()` reads that connection's own list, as `cliquet.needs_you()` answers it in a program: `[item["key"] for item in connection.needs_you()["items"]]`. The owner's `connection.dismiss(key)` takes an item off. Show that a run whose claim expires before it completes `request:r-12` leaves the key there for the kind's roles, and not for another role, and that a later completion, by a run or by an action that doesn't claim, takes it off. A kind no action completes, a plain lock, is never listed. Views see the list as `ctx.needs_you`.
- **Effects.** An outcome's `.effects` lists what the call asked for, as a program's answer does: each with its `effect`, `key`, `arguments`, `status`, its `until` while it is claimed, and its `claim` only for the caller that took it. `connection.effect_done(claim, result=...)` and `connection.effect_failed(claim, reason=...)` report it, as the built-ins do, by its claim, or by `key=` once it is ambiguous, and `connection.effects(status, limit)` lists the effects that connection may see. Show that a repeat sends nothing new, and that an effect left unreported turns ambiguous:

  ```python
  (effect,) = run.call(tell_customer, decision="d-7", draft="m-12").effects
  again = run.call(tell_customer, decision="d-7", draft="m-12")  # its body doesn't run
  assert again.commit is None and again.effects[0]["claim"] is None
  world.advance(minutes=15)  # the run crashed: its claim ends unreported
  assert run.effects()[0]["status"] == "ambiguous"
  run.effect_done(key=effect["key"], result={"checked": "the sent mail"})
  ```

  Show too that a failed effect is claimed again with `connection.take_claim([key])`, that the app's invariants refuse a send they forbid, and that an undo of a change whose effect went out is refused. Views see the effects as `ctx.effects`.
- **The inbox.** `connection.inbox_add(TICKET, "helpdesk", "4471", subject=..., text=..., fields=..., files={"contract.pdf": b"..."})` adds an item as `cliquet.inbox_add` does, with the files' bytes, and answers its `key`, `status`, `new` and `handler`. `connection.inbox(kind, status, subject, limit)` lists the items that connection may handle, and `connection.inbox_item(key)` reads one whole. A handler is reached only through `inbox_add`: calling it raises `TypeError`. An action's `File` argument takes `"inbox:<key>/<file name>"`, which only the tests and the live app pass, never a preview, and `world.advance(...)` moves an item past its kind's `wait`. Show that a repeat adds nothing, that a handler applies its item or leaves it waiting with its refusal, and that the action an agent calls completes it:

  ```python
  added = collector.inbox_add(TICKET, "helpdesk", "4471", subject="Link expired")
  assert not collector.inbox_add(TICKET, "helpdesk", "4471")["new"]
  claimed = intake.take_claim([added["key"]])
  claimed.call(
      open_request, item=added["key"].partition(":")[2], customer="Acme", summary="Link expired"
  ).expect_ok()
  assert intake.inbox_item(added["key"])["status"] == "done"
  ```

  Show too that an item left waiting past its kind's `wait` is in `connection.needs_you()` for the kind's roles, and that the collector's role reads nothing but what `inbox_add` answers.

## Testing views

`view` lays out a view for a caller, with the same checks as when it is served, and returns the screen as the browser gets it, as a dict. `screen["arguments"]` are the arguments that draw it again, except those left at their default. `screen["tools"]` names each action and view it calls that the caller's role may use, a data grid's row actions, its bulk actions and its cells' edits included. `str(screen)` holds them and the data of its charts and grids, but pytest shortens its failures. Check what it shows with `text(screen)`, from `cliquet.testing`: the text a person reads on it.

```python
def test_the_week_opens_on_this_week() -> None:
    screen = member().view(week)
    assert screen["arguments"] == {"week": "2026-11-23"}
    assert "Client call" in text(screen) and "Oak" in text(screen)


def test_only_admins_have_the_admin_screen() -> None:
    w = world()
    assert "Add a room" in text(w.connect("admin").view(administration))
    with pytest.raises(Denied):
        w.connect("member").view(administration)
```

Test what a form does by calling its action, as for any other call.

## What to cover

- Each action, once where it works: `expect_ok`, then a query that shows the change. When the action returns a result, check it too.
- **Every invariant must refuse at least once,** through an action or `world.change`. Otherwise the run fails, and its output names the invariant.
- Each `Refused` an action raises, with its message.
- A rule that follows a running state, such as a stock or who holds a tool: a sequence that goes there and back, such as lend, return, lend again.
- With several roles: a role that may not use an action, a query or a view, with `Denied`.
- The app with no data yet: `given(app, {}, now=NOW)`.
- Each view, for each role that sees something different, with no data, and in each state its arguments can put it in.
- With kinds of claim: a second run refused a key another holds, until when; the claim expiring and another run taking over; and each action that claims arguments refused on a held key. With actions that complete kinds: a claim that ends unfinished leaves its key in `connection.needs_you()`, and each completing action takes it off. With effects: a repeat asks for nothing new, an unreported effect turns ambiguous, a failed one is claimed again, and each rule over sends refuses. With an inbox: a repeat adds nothing, each handler applies an item and leaves a refused one waiting, and each completing action takes an item out of what waits.

## Running them

`builder.test()` checks the app's definition, then runs every test, in the app's own environment. It returns whether they passed, and the output. The output says which test failed and why. Fix the app or the test, and run them again until they pass.

`builder.test(only="sale")` runs only the tests whose name holds `sale`.

## Trying a call by hand

In `build_app`'s program, `app.<name>(...)` calls one of the draft's actions or queries as an agent's program would, on the preview, as `build_app`'s `role`: see step 7 of `docs("start", "The steps")`. It answers the result, or raises `Refused` or `Denied` with the words an agent will get:

```python
try:
    app.book(
        date="2026-11-23", room="pine", start="09:00", end="10:00", attendees=9, title="Review"
    )
except Refused as refusal:
    print(refusal)
app.bookings(since="2026-11-23", room="pine")
```

It shows how a call reads to an agent. It doesn't replace a test. It takes no transaction and none of the arguments Cliquet adds to a program, such as `remark`, and it can't give an action a file: the preview takes no upload. Rehearse a transaction, a write that depends on a read, and an action that takes a file in the tests.

