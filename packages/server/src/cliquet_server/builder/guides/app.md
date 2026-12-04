# Writing app.py

A Cliquet app is one Python module, `app.py`, with three kinds of functions:

- **actions** change the data;
- **invariants** say what must always hold;
- **queries** answer questions.

It may also have **views**, the screens people read and tap: see `docs("views")`.

Every change runs on a copy of the data. Then every invariant runs on the result, and the change is kept or refused with the reasons. Agents call actions and queries as functions in a short Python program, run with `execute`, at the person's address or the app's own, such as `app.move(booking="B-0007", room="pine")`, each with the text of its docstring, its arguments and its return type. Each change that is kept is recorded, with who made it and when. Cliquet adds three functions to every app for that, which a program calls on `cliquet` rather than `app`: `cliquet.history()`, `cliquet.changes_since(...)` and `cliquet.revert(...)`. `changes_since` runs one of the caller's queries on the data as it was at a time and as it is now, with the current code, and answers what was added and removed: a reader learns what changed only through the queries it may use.

Three complete apps show everything below. Read the one closest to yours first:

- `docs("meeting-rooms", "app.py")`: bookings in CSV. Each rule over time is one function that the invariants, `book`, `move` and the `availability` query share, so a refusal and the query say the same thing. It numbers its records, moves one keeping its number, and has a week, a day, a search and an admin's screens.
- `docs("environments", "app.py")`: a register in CSV, with references between three files. A role only reads, another records, an admin removes. Its queries answer with verdicts and their reasons, and an invariant keeps secrets out of free text.
- `docs("ledger", "app.py")`: a household's accounts in Beancount, a library declared as a dependency, with two settings files in CSV. It imports a bank statement in one call, refused unless it reconciles, skipping the lines already there and saying so in its result; fixes an entry by replacing its exact text; refuses any change to what a statement confirmed; and lists what to do next. Its screens have charts, data grids and tabs.

`docs("meeting-rooms")` lists the example's other files: its tests, its instructions and its data.

## The draft's files

| Path | Holds |
| --- | --- |
| `app.py` | The app |
| `instructions.md` | How an agent uses the app, sent to every agent that connects: see `docs("instructions")` |
| `tests/test_<name>.py` | Tests through the harness: see `docs("tests")` |
| `data/<file>` | The app's first data, until the first publish. Once the app is live, only its actions write the data. A file's name is up to eight parts joined by `/`, each of letters, digits, `.`, `_` and `-`, not starting with a dot, such as `stock.csv` or `2026/january.csv` |
| `migrate.py` | A one-off change of live data: see `docs("publishing")` |
| `app.py.lock` | The exact versions of the libraries. Cliquet writes it |

**Replace the template.** `builder.create()` starts the draft from a template: a small list of items, with its own tests. Replace `app.py`, and remove `tests/test_app.py` with `builder.delete_file(path)` once you write your own tests.

A draft holds nothing else. A file written with `build_app`'s `files` or `edits` is at most 200 KB: code, the migration, or data you write. A data file reaches the draft in one of two ways: you write it, for made-up data, or the person uploads it with `ask_for_data_file`, in the conversation or through its link, for data of their own, up to 20 MB. A draft holds at most 21 MB, and so does a live app's data: a change that would grow it past that is refused, so that one migration can rewrite all of it.

An edit, in `edits`, replaces an exact text `old` by `new`. For a long part, such as a whole view, give a range of lines instead: `first_line` and `last_line`, with `first_text` and `last_text`, the whole text of those two lines as `builder.read_file(path)` gave them, and `size`, the file's size it gave. An empty `new` removes the lines. If the size or either line reads otherwise, because an edit changed the file since you read it, nothing changes: read the lines again.

Write only what the request asks for. The agent using the app does the reading, sorting and summarising. The app keeps the data and the rules.

## The top of app.py

```python
# /// script
# requires-python = ">=3.14"
# dependencies = ["cliquet-sdk>=0.0.1,<0.1"]
# ///
"""Meeting rooms of a small office: rooms with their seats and opening hours, closing days,
and bookings that never clash."""

from cliquet import ActionContext, App, BaseModel, Field, InvariantContext, QueryContext, Refused

ROOMS = "rooms.csv"
CLOSURES = "closing_days.csv"
BOOKINGS = "bookings.csv"

office = App(
    "meeting-rooms",
    title="Meeting rooms",
    files=[ROOMS, CLOSURES, BOOKINGS],
    roles=["admin", "member"],
    accent="#4338ca",
    icon="calendar-clock",
    timezone="Europe/Paris",
)
```

- **The block at the top** lists the SDK, `cliquet-sdk`, and every library the app imports. Keep its `cliquet-sdk` line as `builder.create()` wrote it. Never list `cliquet`: on PyPI that is somebody else's package, and the app is refused. Cliquet prepares the environment when you call `builder.check()`. Import only from `cliquet`, the standard library and the listed libraries. To use pydantic types such as `AwareDatetime`, list `pydantic` too. Libraries come from PyPI, by name and version, and each must publish a wheel: a library without one is refused by name. The block holds `requires-python` and `dependencies` only: no other setting, such as another package index, and no library pointing at a URL (`name @ https://...`).
- **The docstring is required.** It is the one sentence agents see first: say what the app keeps.
- **Exactly one `App`**, in `app.py`. Tests import it and never redefine it. Its name is lower case letters, digits, `-` or `_`, starting with a letter, and at most 45 characters: see `docs("app", "Names")`.
- **`timezone` is the zone of `ctx.now`,** as an IANA name such as `"Europe/Paris"`. It decides the dates the app writes: "today", "this month", the day a sale is dated. Every caller gets the same dates, wherever they are. Ask the person where they are, or where the app's work happens, and set it. Without it, `ctx.now` is in UTC, so a sale at half past midnight in Paris is dated the day before. An unknown name is refused, by `builder.check()` and when the app loads.
- **`language` is optional:** the language the app's screens are written in, `"en"` or `"fr"`. The renderer writes its own words in it, such as a data grid's Search, Filters and pages, and its numbers and dates: `1 234,50 €` and `9 nov. 2026` in French. Set it to the language you write the app's screens in, the person's. Without it, they are in English.
- **`accent` is optional:** the app's colour, as `#rrggbb`, for its screens, its web page and its tile in Cliquet's lists. Give one even when the app has no screen. Choose a dark shade that fits the subject, so white text reads on it: `builder.check()` refuses an accent on which white text has a contrast below 4.5:1. See `docs("views", "The accent")`.
- **`title` is optional:** the app's name as people read it, on its tile, its pages and their titles, such as `title="FoodBank HQ"` for an app named `foodbank-hq`. Without it, the name reads with a capital first letter, spaces for `-` and `_`, and every other letter in lower case: "Foodbank hq". Give one when the name has capitals, an acronym or an accent. It is one line of at most 40 characters, in the person's language.
- **`icon` is optional:** the name of one of Lucide's icons, such as `"clapperboard"` for films or `"piggy-bank"` for savings. The app's tile shows it on the accent, in Cliquet's lists and on the app's page, and the app's MCP endpoint gives it to each client as the app's icon, so people and their assistants tell apps apart at a glance. With the accent, it is also the app's icon on a phone's home screen, when a person adds one of its pages there. Search the set with `builder.find_icons(text)`, by a word for the subject, and choose one that says what the app is for. An unknown name is refused, with the closest ones. Without it, the tile shows the app's first letter, and Cliquet's mark reaches each client and the home screen.
- **`files`** are the only files the code may read, write or create, opened by name relative to the current directory. Any other file left behind refuses the change. Each is a name, such as `"rooms.csv"`, or a pattern of names: `*` matches any characters but `/` inside a part, and `**`, a whole part, any folders, none included. So `files=["**/*.beancount"]` declares `ledger.beancount` and `2026/01.beancount`, whether they exist yet or not, and an action may add `2026/02.beancount`. A pattern has at most one `**` and one `*`, and ends in a name's end, such as `*.csv`: `**/*` and `2026/*` are refused, since they would take in a database's journal or a library's cache. Before writing in a new folder, make it: `Path("2026").mkdir(parents=True, exist_ok=True)`.
- **`roles` is optional.**
  - With no roles, anyone may use everything: write `@office.action` and `@office.query`, without arguments.
  - With one role, the same, and that role is the default.
  - With several roles, every action, query and view says `roles=[...]`. Roles don't inherit: list every role that may use it.
  - A role's name is lower case letters, digits, `-` or `_`, and not `mcp`, which Cliquet takes for the app's MCP address.
  - Give agents that only look things up a role with no action, such as the environments' `reader`: a coding agent that reads the register can't change it by mistake.
- **Who is calling.** `ctx.caller.role` is the caller's role, in actions, queries and views. `ctx.caller.id` names the signed-in person, by their Cliquet login, whether they use the app's web page or an assistant. In a preview, it is `"preview"`.
- **Which agent is calling.** One person may give several agents their own API token. `ctx.caller.token_id` names the token behind a call, by an opaque id such as `"tok_5e0c9a41b27d83f6"`: the same in every app, and new when the person makes the token again. Record it with `ctx.caller.id` when the data should say which agent did something, such as who recorded an entry, and an invariant can compare both. `token_id` is `None` on the web, with a sign-in, in a preview, and for what Cliquet does itself. So an invariant lets Cliquet's own changes through by `ctx.action` (`app_revert`, `app_publish`, `app_check`), never because `token_id` is `None`: anyone on the web has `None`. An agent isn't told its own id: if it needs it, add a query that returns `ctx.caller.token_id`.
- **Who is working on what: a claim, not a column.** To keep two agents from working on the same record at once, don't write who works on it into the data: two runs of one routine share a token, and a run that crashed leaves its mark behind. Declare a kind of claim instead: see `docs("app", "Claims")`.

### Reading and writing CSV files

Copy these, with the file's columns. A data file may not exist yet, in a new app and in tests: reading it gives no rows, and the first write adds the header.

```python
import csv
from pathlib import Path

COLUMNS = {ROOMS: ["id", "name", "capacity", "opens", "closes", "days"]}


def _read(file: str) -> list[dict[str, str]]:
    """The rows of a data file, none if it doesn't exist yet."""
    try:
        with open(file, newline="") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []


def _append(file: str, row: list[object]) -> None:
    """Append a row, writing the header first if the file is new."""
    new = not Path(file).exists()
    with open(file, "a", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        if new:
            writer.writerow(COLUMNS[file])
        writer.writerow(row)
```

- **Adding a record** appends a row. **Changing one** rewrites the file: read the rows, change the one, write them all with `csv.DictWriter` and the header. See `update_room` in the meeting-rooms example. Pass `lineterminator="\n"` to every writer: its default, `\r\n`, changes every line of the file, and `cliquet.revert` can then no longer undo earlier changes to it.
- **Values are strings** in the file. Write dates with `.isoformat()` and decimals with `f"{price:.2f}"`. Read them back with `date.fromisoformat(row["date"])`, `Decimal(row["price"])` and `int(row["capacity"])`.

### Actions

```python
@office.action(roles=["member", "admin"])
def cancel(ctx: ActionContext, booking: BookingId) -> None:
    """Cancel a booking that hasn't started. Members cancel their own; an admin cancels any."""
    rows = _read(BOOKINGS)
    found = next((b for b in rows if b["id"] == booking and b["status"] == "booked"), None)
    if found is None:
        raise Refused(f"There is no booking {booking} to cancel. See `bookings`.")
    _write(BOOKINGS, [{**b, "status": "cancelled"} if b["id"] == booking else b for b in rows])
```

- `ctx` comes first, typed `ActionContext`. It gives `ctx.caller` and `ctx.now`, a timezone-aware datetime in the app's `timezone`.
- Every argument is typed. The docstring is the function's description. Annotate the return type: `-> None` when there is nothing to say.
- An action may return a model that says what it did, such as `-> Imported` with how many lines it added and which it skipped as already recorded. Do it when the caller can't easily know it afterwards. The agent's program gets it as the function's answer. A screen doesn't show it: after a call, the view is laid out again from the data. It isn't stored, so a program sent again with the same `request_id` doesn't get it again. Like a query's result, it holds only what the roles that may call the action may read, must read back from its JSON, and is at most 1 MB as JSON: a larger one fails the call. A call of the draft's function in `build_app`, `app.<name>(...)`, answers it.
- `raise Refused("...")` refuses the change. `Refused` is imported from `cliquet`.
- Write `@office.action(roles=["admin"], destructive=True)` for an action that removes or overwrites something the person can't add back with one call, such as removing a record with its links, or replacing text they would have to type again. A client may then ask the person before each call. Leave it off for an action that only adds, or one that a single call undoes, such as `update_room`.
- Give each record a key that agents and people can quote. Take it from the data when there is one, such as a receipt number. If you number records yourself, never reuse a number, even after a record is removed. A record people change, such as a booking moved to another hour, gets an action that changes it in place, keeping its key: removing it and adding it again loses the key, and lets someone else take its place in between.

### A file the person uploads

An action may take a file the person uploads, such as a bank's export or a spreadsheet, so the agent never reads it into its context nor copies it into the call: a long file costs it tokens twice, and may change on the way. Give the action one argument typed `File`, imported from `cliquet`:

```python
from cliquet import File


@ledger.action
def import_export(ctx: ActionContext, export: File) -> Imported:
    """Import the bank's CSV export the person uploads: the agent never reads it."""
    with open(export, newline="") as f:
        rows = list(csv.DictReader(f))
    ...
```

- **The action gets a path** to the file in its working folder, named after the person's file, and reads it as an ordinary file. It is read-only, and it isn't data: it is gone once the action returns, and before the invariants run. To keep it, write what the app needs into a declared data file.
- **An action takes one file at most,** and `File | None = None` makes it optional. A file can't be part of a model, a list or a dict, nor what a query or a view takes, nor a result: `builder.check()` refuses it.
- **The agent asks for it with `ask_for_file`,** a tool Cliquet adds for a role that has such an action, which the person's assistant calls with `ask_for_app_file`. It answers a reference at once, and the person uploads the file in a panel in the conversation, or on a page its link opens. The agent's program then passes the reference as the argument. The function's text says so.
- **A reference works once,** for the person who asked for it: the call that keeps a change uses it up, inside a transaction too. A refused call, or one that changes nothing, leaves it for the next call. A program passes it as a call does, and uses it up only once the program's change is kept. It ends an hour after the file came, or an hour after it was asked for if no file came.
- **A file is at most 5 MB.** For a larger file, or one the person keeps adding to, upload it to the draft as data with `ask_for_data_file` before the first publish.
- **Use one when the person has the file and the agent has nothing to decide in it,** such as an export to import as it is. When the agent must read the records first, to choose or fix them, let it pass them as arguments, as `import_statement` takes its lines in the ledger example.
- **The preview can't give an action a file:** test it in the app's tests, which give it the file's bytes or a path. See `docs("tests")`.

### Invariants

```python
@office.invariant("Bookings of the same room never overlap")
def no_overlap(ctx: InvariantContext) -> list[str]:
    rooms = _rooms()
    # Only bookings of one room on one day can overlap: compare those, not every pair.
    same_day: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)
    for b in _active():
        same_day[b["room"], b["date"]].append(b)
    return [
        f"{_label(b, rooms)} overlaps {_label(a, rooms)}"
        for day in same_day.values()
        for i, a in enumerate(day)
        for b in day[i + 1 :]
        if _overlap(a, b)
    ]
```

- The description is the rule, in one line people read. Each description is unique.
- Return every problem found, an empty list when the data is valid.
- `ctx.before` is a `Path` to the data before the change, for rules about change itself. See `reconciled` in the ledger example.
- `ctx.action` names the action that made the change. What Cliquet does itself has a name no action can have: `app_revert` for an undo, `app_publish` for a new version's migration, `app_check` when it checks the data without changing it, as before a version goes live, and `app_change` for `world.change` in a test.
- Invariants get no clock, so a rule can't break overnight. The data is read-only here. An invariant that raises fails the call, as an action that raises does: nothing is kept, and only the owner reads the error.

### Queries

```python
class Availability(BaseModel):
    room: str
    free: bool
    why_not: Annotated[list[str], Field(description="Why the room can't take it, empty when free")]


@office.query(roles=["member", "admin"])
def availability(
    ctx: QueryContext, date_: Day, start: Time, end: Time, attendees: int = 1
) -> list[Availability]:
    """Which rooms could take a meeting, the free ones first, and why each other one can't."""
```

- Return a `BaseModel`, a list of them, or a plain value. The return type is what the function answers.
- Callers get the result as JSON, each field by its alias, and a test's `query` rebuilds it from that JSON. So it must read back: `builder.check()` refuses a model in a result, at any depth, with a `field_serializer`, a `model_serializer`, a `computed_field`, a field with `exclude`, or a `serialization_alias` that isn't also read, and a `PlainSerializer` or a `WrapSerializer` anywhere in its type. For a public name, use `Field(alias=...)`. A result that doesn't match the return type fails the call: return that type exactly, such as `Decimal(0)` rather than `0` for `-> Decimal`, and a list rather than a tuple for `-> list[...]`.
- Queries are read-only. They see the data as the last change left it. `ctx.now` gives "this month" or "the last 30 days".
- Cliquet adds `data_version` to every program's answer, beside its result: the version of the data it read or left, the id of its commit. An agent passes it to its next program as `if_unchanged_since`, and that program is refused if the data changed meanwhile. The app's code sees neither. A result whose own fields start with `app_` is refused when the app is checked, as an action's argument is: names that start with `app_` are Cliquet's own.
- A query may call another query: `sizes = {r.id: r.capacity for r in rooms(ctx)}`.
- **Every name an agent must pass has a query that lists it,** such as `accounts` in the ledger or `rooms` in the meeting rooms, and the argument's description names that query: "as listed by `accounts`". Otherwise an agent guesses, and the call is refused.
- A query may `raise Refused(...)`, for example when asked about something that doesn't exist. A filter given a value no record has, such as a misspelt customer, refuses and names the values there are: an empty list would read as "none".
- **A write that may be refused has a query that says what would pass,** and why each other choice wouldn't, such as `availability` before `book`. Write each rule once, as a function that the invariant, the action and the query all call: their words then agree.
- **A query over data that grows takes an argument that narrows it,** such as a period, a search or a limit, with a default that keeps the answer short. An answer goes into the caller's context: one larger than 1 MB as JSON isn't sent, and the caller is told to ask again with narrower arguments. So is what `cliquet.changes_since` answers. A query that a view calls has no such limit: only the view's screen leaves the app.

### Claims

A *claim* says "I'm working on this". An agent takes one on keys, such as `booking:B-0007`, until a time, and meanwhile any other run's call on those keys is refused. Claims are opt-in: an app with no kind of claim, no effect and no inbox has none, and its agents get no claim function.

Declare a kind when agents that run on their own, or several runs of one routine, may work on the same record at once, and the second one's work would clash with the first's or do it again. Such as a routine that frees a room by moving its bookings, while a member's assistant moves one of them. Leave claims out when each change stands on its own: the rules, and `if_unchanged_since`, already guard those.

The meeting-rooms example declares no kind. This is how it would:

```python
BOOKING = office.claimable(
    "booking",
    "A booking, by its number as `bookings` lists it, such as B-0007",
    roles=["admin"],
    minutes=15,
    max_minutes=60,
)


@office.action(roles=["member", "admin"], claims={"booking": BOOKING})
def cancel(ctx: ActionContext, booking: BookingId) -> None:
    """Cancel a booking that hasn't started. Members cancel their own; an admin cancels any."""
```

- **`office.claimable(name, description, roles=..., minutes=..., max_minutes=...)`** declares a kind, and returns it: a `Claimable`, imported from `cliquet` if you type it. `name` is a plain word: lower-case letters, digits and `_`, starting with a letter. A key is the name, a colon and a value, such as `booking:B-0007`. `description` says what the values are and which query lists them: agents read it before they claim. `roles` are the roles that may claim the kind, written as an action's. A claim lasts `minutes` unless the agent asks for another length, and at most `max_minutes`: 30 and 120 by default, each from 1 minute to 24 hours.
- **An action names the kinds it works on in `claims`,** which maps each argument whose value is a key to its kind: `claims={"booking": BOOKING}`. Cliquet builds the key from the argument's value, `booking:B-0007`. Such an argument is plain text: a `str`, maybe with a pattern, or a `Literal` or an enum of strings. Not `None`, a number, a date or a file. An action may name several arguments, of one kind or of several. Name the kind on every action that changes what its keys name, such as `move` and `cancel` for a booking.
- **A call on a key held by a claim it doesn't pass is refused,** before the app's code runs, and changes nothing. A call counts on the claims its program took, and on those the program was sent with, by their ids, as the `claims` argument of `execute`. Cliquet adds nothing to an action's own arguments. A call on a key nobody claimed runs, but its program, or its transaction, keeps nothing if another run claims the key before the change is kept. An argument left out, as `booking: str = None` allows, makes no key. So claiming is the agent's job: an agent claims before it works, and the app's `instructions.md` says which work to claim (see `docs("instructions")`). Cliquet tells each agent how to take, renew and release a claim, and which kinds its role may claim.
- **A kind no action names is an advisory lock.** Agents claim it to agree on who does a piece of work, such as the month's report sent by email, and a second claim on the same key is refused. No call of the app is.
- **`ctx.claims`** gives queries and views the live claims: see `docs("views", "Rules")`. A query can then leave out what is claimed, such as the bookings left to move. Actions and invariants never see claims.
- **Claims aren't data.** They live beside the app's files, never in them, so the app's code never writes one. Taking one doesn't change `data_version`. A change made under a claim names it in the history. A publish leaves claims alone: a kind the new version drops can't be claimed or renewed any more, and its claims end on time. An app holds at most 1,000 live claims, and a claim at most 50 keys.

### Completing claimed work

A claim says who works on a key now. An action's `completes` says when that work is finished. Then a claim that ends while it holds a key nobody completed leaves that key *dropped*, and Cliquet lists it for the people who can pick it up. So a run that crashes, or forgets an item, never loses it silently. Completing is opt-in too: an app whose actions complete nothing has no dropped items.

A kind names whatever the domain holds, as you choose. Name it after that, such as `document`, `investigation` or `decision`, never after who works on it:

- **A thing, as a plain lock.** A report being edited: a claim keeps two agents from editing it at once. No action completes the kind, so its claims guard writes, and are never dropped.
- **A stage of work on a thing.** A request is investigated, then decided. An action completes each stage when it is finished, and a claim that ends before is dropped.

```python
INVESTIGATION = commitments.claimable(
    "investigation",
    "Investigating a request, by its id as `requests` lists it, such as r-12",
    roles=["investigator"],
)
DECISION = commitments.claimable("decision", "Deciding a request", roles=["product_owner"])
DOCUMENT = commitments.claimable("document", "A report being edited", roles=["editor"])


@commitments.action(
    roles=["investigator"],
    claims={"request": INVESTIGATION},
    completes={"request": INVESTIGATION},
)
def record_findings(ctx: ActionContext, request: RequestId, findings: str) -> None:
    """Record what the investigation of a request found."""


@commitments.action(
    roles=["investigator"],
    claims={"request": INVESTIGATION},
    completes={"request": INVESTIGATION},
)
def set_aside(ctx: ActionContext, request: RequestId, reason: str) -> None:
    """Set a request aside without investigating it, and say why."""


@commitments.action(roles=["product_owner"], completes={"request": [DECISION, INVESTIGATION]})
def decide(ctx: ActionContext, request: RequestId, decision: Decision, reason: str) -> None:
    """Decide to build, do later, or not do a request. Any investigation still open is moot."""
```

- **`completes`** maps an argument to one kind, or a list of them. It names plain-text arguments, as `claims` does, and the argument's value makes the key, such as `investigation:r-12`. It is recorded, never enforced, and needs no `claims`: `decide` completes without claiming, so an investigator's claim never blocks the product owner.
- **Done and set aside are both completions.** Write an action for each way a piece of work ends, such as `record_findings` and `set_aside`. Each is checked by the invariants like any write, and which one it was is the app's data. An action that deletes or merges a record, and so ends its work, declares `completes` too.
- **A completion counts once its change is kept.** A key the caller's own claim holds then leaves that claim, and a claim with no key left ends. A key another run's live claim holds stays in that claim, still guarded, and isn't dropped when it ends. A program or a transaction that keeps nothing completes nothing. In a transaction, completions count at its commit.
- **Dropped.** When a claim ends, however it ends (expired, released, released by the owner, or with its transaction), each key it still holds that nothing completed is dropped, unless its kind is a plain lock. A dropped item stays until a completion on its key is kept, by anyone, claimed or not, or until the owner dismisses it with `cliquet.dismiss(key="investigation:r-12")`, for work nothing can complete, such as a request since deleted. Only the owner may dismiss.
- **What needs you.** An app whose actions complete something, or that has an effect (see `docs("app", "Effects")`) or an inbox (see `docs("app", "The inbox")`), has one list of what Cliquet saw dropped, of the effects and of the inbox items that need someone, oldest first. Each item has a `source`, `claim` for a dropped key, `effect` for an effect or `inbox` for an inbox item, the `key`, the `roles` it is for, those of its kind, `since`, when it was dropped or its effect's status began, and `what`, one sentence on what to do. The owner sees every item, and anyone else the items for their roles. A program reads it with `cliquet.needs_you(limit=20)`, at most 100, which answers `items`, `more`, the items past `limit`, and `not_kept`. A person's `list_apps` gives each app's count, as `needs_you`. Queries and views read the oldest 100 as `ctx.needs_you`: see `docs("views", "Rules")`.
- **Completions are in the history.** The commit of a kept call that completes keys has an `App-Completed: investigation:r-12` trailer, one per key. Reverting that commit leaves its keys completed: the work doesn't come back to what needs you. An inbox item is the exception: reverting the commit that completed it puts it back to waiting. Dropped items, like claims, live beside the app's files, never in them. An app keeps at most 1,000, and the list's `not_kept` counts those dropped past them, which aren't kept. A version that no longer completes a kind hides its dropped items while it runs, and never deletes them.

So agents claim before they work, and complete what they finish, done or set aside. They never release what they didn't finish: a completion takes its key out of their claim by itself, and a key released unfinished is dropped. The app's `instructions.md` says which action finishes which work: see `docs("instructions", "When to tell agents to claim")`.

### Effects

An *effect* is an action that also asks for something to happen outside the app, such as an email sent to a customer. Cliquet keeps an outbox: it asks for each effect once per key, gives the agent that asked a claim on it, and lists it when it goes wrong. Cliquet performs nothing itself: the agent performs the effect with its own tools, such as its mail connector, then reports it. Effects are opt-in: an app with no effect has no outbox.

Declare one when an agent's work sends something a restarted run must never send twice. The customer commitments of an e-signature company tell each decision's customer about it, once:

```python
@commitments.action(roles=["communication"])
def draft_message(ctx: ActionContext, decision: DecisionId, text: str) -> DraftId:
    """Draft what to tell a decision's customer about it."""


@commitments.action(roles=["account_owner"])
def approve_message(ctx: ActionContext, draft: DraftId) -> None:
    """Approve a drafted message, exactly as written."""


@commitments.effect(roles=["communication"], key="decision")
def tell_customer(ctx: ActionContext, decision: DecisionId, draft: DraftId) -> None:
    """Email a decision's customer the drafted message about it."""
    account = accounts.get(decisions.get(decision).customer)
    account.last_told = ctx.now
    accounts.save(account)


@commitments.action(roles=["communication"], completes={"decision": tell_customer})
def withdraw(ctx: ActionContext, decision: DecisionId) -> None:
    """Withdraw a decision: whatever was to be told of it is moot."""


@commitments.invariant("At most one message per account per week")
def one_a_week(ctx: InvariantContext) -> list[str]: ...


@commitments.invariant("A key account's message goes out only once its account owner approved it")
def approved(ctx: InvariantContext) -> list[str]: ...
```

- **`commitments.effect(roles=..., key=..., minutes=15, claims=None, completes=None)`** declares one, on a function written as an action's: typed arguments, a docstring and a body, with `claims` and `completes` as an action's. A program calls it on `app`, as an action: `app.tell_customer(decision="d-7", draft="m-12")`. Its name is a plain word, as a kind of claim's, and no kind of claim may share it.
- **The body records what the send means for the business,** such as when the account was last told, in the app's data, in the same change. Every invariant checks it. A call whose body changes no data is refused: nothing could record what it asked for.
- **A rule over sends is an invariant over that record.** "At most one message per account per week" reads `last_told`, and refuses a second message whichever agent asks.
- **A message that waits for approval is a draft a role approves.** `draft_message` writes it, `approve_message` is the action of the role that approves, and an invariant lets the effect send only an approved draft, with exactly its text. Cliquet has no approval of its own: who may approve is a role, as for any action. The app's own query, such as the drafts awaiting approval, shows them on the approver's screen.
- **The key names the event, never the content.** `key` names one plain-text argument, as a claim's key does, whose value is an id the app already has, such as the decision's. A restarted agent rephrases its text, so a key made from the text would never match. The effect's key is its name, a colon and that value: `tell_customer:d-7`. `builder.check()` refuses a key that names no argument or one that isn't plain text.
- **Asked once.** The first call with a key runs the body. A later call with the same key, from any run, doesn't run it: it answers `None`, changes nothing, and the program's answer lists the effect as it is, with no claim. The same key twice in one program is asked once.
- **Claimed once kept.** Once a program's change is kept, Cliquet claims the key for the caller, for `minutes`, from 1 minute to a day. A call of the effect from a screen, outside a program, asks for it and leaves it waiting, for an agent to claim. The program's answer lists it under `"effects"`, with its claim and its `until`: the agent performs it, then reports it with `cliquet.effect_done(claim=..., result=...)`, or `cliquet.effect_failed(claim=..., reason=...)` when nothing went out. A refused program asks for nothing. In a transaction, effects are asked at its commit, and a rollback asks for nothing.
- **A button asks; an agent performs.** A screen can't send an email. When a person's click on a screen calls an effect, outside a program, its change is kept but nobody holds the effect. It is left waiting, on what needs you, until an agent with its roles claims it with `cliquet.take_claim(keys=[...])` and performs it. A second click answers that it was asked already. So give an effect a button only when the app's setup suits it:
  - an agent runs for the effect's roles, such as a routine that starts each run with `cliquet.needs_you()`, and its `instructions.md` tells it to claim waiting effects. A webhook can wake it when one waits: see `docs("publishing", "Who can use the app")`;
  - the delay until that agent's next run suits the use case: a customer told within the hour, not a door opened now.

  Then show the effect's status beside the button, from `ctx.effects`, so the person sees it wait, then "sent 07:02". Otherwise, give the button a plain action that records the request, such as a draft to send, and let the agent's program call the effect.
- **Claimed alone, and once.** An effect's key is never claimed with other keys, nor in a transaction, and `claims` never names an effect. A key whose claim ended without a report, expired or released, is *ambiguous*: it may have gone out, so it is never claimed again. A waiting or failed one may be claimed again, with `cliquet.take_claim(keys=["tell_customer:d-7"])`, by anyone with its roles, and performed without running the body again. `cliquet.renew_claim` makes a claim on an effect last longer, as any claim.
- **Statuses:** waiting, claimed, done, failed and ambiguous. An effect is *waiting* when its change was kept but nobody was told to perform it. Once an effect is ambiguous, someone with its roles, or the owner, checks what happened, then reports it by its key: `cliquet.effect_done(key="tell_customer:d-7", result=...)`. A result is plain JSON of at most 10 KB, such as the message's id. A reason is one printable line of at most 500 characters.
- **A withdrawn event completes its effect.** Another action may name the effect in its `completes`, by its function, such as `withdraw` above: its kept call marks the effect done, so nobody performs it, even in the change that asked for it. Its holder still reports it, which ends the claim. An effect never completes itself: it is done once its agent reports it.
- **Undo.** What went out can't be taken back, so an undo of a change that asked for an effect is refused, naming it, unless each of its effects failed or is still waiting. Such an undo frees their keys, which may then be asked again, even later in the same program, and is never undone itself. A program is kept as one change, so an effect blocks undoing its other calls too: an agent asks for one effect per program.
- **Where effects show.** Waiting, failed and ambiguous effects are on what needs you, with `source` `effect`, for the effect's roles and the owner: an app with an effect has `cliquet.needs_you` and the owner's `cliquet.dismiss`, even if no action completes anything. A program lists the effects with `cliquet.effects(status=..., limit=20)`, newest first, so a restarted run finds what it already asked for. Queries and views read them as `ctx.effects`: see `docs("views", "Rules")`.
- **The record.** The commit that asked for an effect has an `App-Effect` trailer with its key, its name and its arguments, and an undo that freed keys an `App-Effect-Freed` trailer. Each effect's claim, status and report live beside the app's files, never in them, and are kept for good, as its key is.

An agent reports every effect it performs, done or failed, before its claim ends. The app's `instructions.md` says which effects the agent performs and with which of its tools: see `docs("instructions", "When to tell agents to claim")`.

### The inbox

The *inbox* is where what arrives waits before it enters the app, such as a helpdesk's tickets. It is the mirror of the outbox (see `docs("app", "Effects")`): the outbox holds what leaves the app, the inbox what has yet to enter it. A collector or a person adds each item as it arrived, and it waits until one of the app's actions gives it an outcome. An item is never the app's data: queries, views and invariants never see it, and it enters the data only through an action. The inbox is opt-in: an app that declares no kind of item has none.

Declare one when an agent that runs on its own would both fetch what arrived and decide what to do with it. When such a run skips a ticket, nothing records that it ever arrived. The customer requests of an e-signature company take the helpdesk's tickets, and its tickets' new statuses:

```python
from datetime import timedelta

from cliquet import File, InboxItem


@desk.action(roles=["collector"])
def copy_status(ctx: ActionContext, item: InboxItem) -> None:
    """Copy a ticket's new status onto the requests it led to."""
    data = _load()
    found = [one for one in data["requests"].values() if one["ticket"] == item.id]
    if not found:
        raise Refused(f"No request comes from ticket {item.id} yet.")
    for one in found:
        one["status"] = item.fields["status"]
    _save(data)


TICKET = desk.inbox_kind(
    "ticket",
    "A helpdesk ticket, as the helpdesk sent it",
    add=["collector", "account_owner"],
    roles=["intake"],
)
STATUS = desk.inbox_kind(
    "status",
    "A ticket's new status, as the helpdesk sent it",
    add=["collector"],
    roles=["intake"],
    wait=timedelta(hours=4),
    handler=copy_status,
)


@desk.action(roles=["intake"], claims={"item": TICKET}, completes={"item": TICKET})
def open_request(
    ctx: ActionContext, item: str, customer: str, summary: str, document: File | None = None
) -> str:
    """Turn a ticket, the inbox item `item`, such as i-41, into a request for its customer."""


@desk.action(roles=["intake"], completes={"item": TICKET})
def ignore_ticket(ctx: ActionContext, item: str, reason: str) -> None:
    """Set a ticket, the inbox item `item`, aside, with why: it leads to no request."""
```

- **`desk.inbox_kind(name, description, add=..., roles=..., wait=timedelta(days=1), handler=None)`** declares a kind of item, and returns it: name it in `claims` and `completes` as a kind of claim. `name` is a plain word, as a kind of claim's, and no kind of claim or effect may share it. An item's key is the name, a colon and `i-` with its number, counted from 1 per kind, such as `ticket:i-41`. `description` says what an item is, for agents. `add` lists the roles that may add items, such as `collector`, or `account_owner`, whose people add a customer's document from the app's page, and `roles` those that may read, claim and complete them: each names at least one of the app's roles. The owner may add and read the items of every kind. `wait` is how long an item may wait before it needs someone, from 0 to 30 days in whole minutes. A claim on an item lasts 30 minutes, and at most 120.
- **Added once.** A program adds an item with `cliquet.inbox_add(kind="ticket", source="helpdesk", id="4471", subject=..., text=..., fields={...}, files={...})`: its source, its id there, a subject, a text, a JSON object of its other fields, and its files, each name with its bytes in base64. A kind, a source and an id make one item: adding it again adds nothing, and answers only its key and status, never its content. No app code decides whether an item lands: only the limits refuse it. It answers the item's `key`, its `status`, whether it is `new`, and `handler`, the outcome of its kind's handler, or `None`. It acts at once, outside the program's change, so a program that adds items changes no data, and never runs `read_only`.
- **Limits.** An item's subject, text and fields hold at most 100 KB together, and it keeps at most 5 files of 5 MB each. One `cliquet.inbox_add` brings at most 2.5 MB of files in all. Its source and id are each 1 to 200 printable characters. A kind holds at most 10,000 items waiting. Past a limit, the item is refused, saying which limit and how to stay within it: a larger document goes as a link in the text.
- **Fetch with no model, decide with one.** A *collector* is a short script on a schedule, with no model, such as one that polls the helpdesk every 10 minutes. It adds each ticket as it came, reads nothing and decides nothing. Give it a role of its own, named only in `add` and in a handler's roles: its token then adds items, and reads none of the app's data and no item, not even one it added. The deciding is an agent's, with the kind's `roles`: it claims each item, reads it, and calls the app's actions. A webhook can wake that agent when an item arrives, rather than it checking: see `docs("publishing", "Who can use the app")`.
- **A handler, for what needs no model.** `handler=` names one of the app's actions, which takes the item as its one argument besides `ctx`, typed `InboxItem`, imported from `cliquet`. Use one for what needs no judgement, such as copying a GitHub issue's new labels onto the app's copy of the issue, at no agent's cost. When a new item of its kind is added, Cliquet calls the handler at once, as the caller that added it, so its roles include every role in `add`. Its change is checked as any other. A kept call completes the item, even one that changes nothing, and a change it keeps names the item in its commit's `App-Completed` trailer. A refused one, or one whose code fails, leaves the item waiting for an agent, with the refusal on it. Only the inbox calls a handler: it is no caller's function, in a program or on a screen, and it never names its own kind in `completes`.
- **`InboxItem`** has the item's `key`, `kind`, `source`, `id`, `subject`, `text`, `fields`, the names of its `files`, and `added`, when it was added, in the app's `timezone`.
- **An action completes an item.** An agent lists the items with `cliquet.inbox()`, reads one whole with `cliquet.inbox_item(key="ticket:i-41")`, claims it with `cliquet.take_claim(keys=["ticket:i-41"])`, then calls the action that completes it. As for any kind, `completes` names a plain-text argument. It takes the item's number, the part of its key after the colon, such as `item="i-41"`: a whole key is refused. The rules check that write as any other, and its kept change is the item's outcome.
- **Ignoring is an action too.** An item that leads to nothing, such as a ticket already answered, is completed by an action of the app, such as `ignore_ticket` with its reason. Why it was ignored is then the app's data, checked by its rules.
- **An item's file.** An action's `File` argument takes a file of an item as `"inbox:ticket:i-41/contract.pdf"`, from a caller whose role is in the kind's `roles`. The action gets it as an upload, and the item keeps it: it is never used up. A preview can't pass an item's file: try it in the app's tests, or on the live app once published.
- **An effect keyed by the item.** When an item leads to a send, such as an acknowledgement to the customer, key the effect by the item's number: an effect `acknowledge_ticket` that takes `item: str` and is declared with `key="item"` asks for `acknowledge_ticket:i-41` once. A run that crashed, then takes the item up again, calls it again and gets `None`, and `cliquet.effects()` lists what that item already caused.
- **Waiting.** An item nobody claimed that has waited longer than its kind's `wait` is on what needs you, with `source` `inbox`, for the kind's roles and the owner, with its subject as `what`. A claim that ends without completing an item drops it, as for any kind. The owner may dismiss an item, until it is claimed or its status changes.
- **Undo.** Reverting the commit that completed an item puts it back to waiting, for an agent to claim. A handler doesn't run again.
- **Kept for good.** Items live beside the claims and the outbox, never in the app's files, so a download doesn't hold them. They are kept for as long as the app exists, done ones too. A publish leaves them alone: a version without a kind hides its items until a version with it comes back.

So a collector adds, a handler applies what needs no judgement, and an agent claims the rest and completes each with an action. The app's `instructions.md` says what each collects and which action completes which kind: see `docs("instructions", "When to tell agents to claim")`.

## Where each rule goes

| The rule is about | Put it in | Example |
| --- | --- | --- |
| One argument's form | `Field`, so agents see it before calling | more than zero, a month as `YYYY-MM`, not blank: `Field(pattern=r"\S")` |
| The data or the time | The action, with `raise Refused(...)` | the room exists; a booking can't start in the past |
| What the data must always look like | An invariant | bookings of a room never overlap; what a statement confirmed never changes |
| Who works on a record now | A kind of claim, named in the actions' `claims` | a routine moving B-0007 holds `booking:B-0007` until it is done |
| When a piece of work is finished | The actions' `completes` | `record_findings` completes `investigation:r-12` |
| Something sent outside, once | An effect, whose body records what the send means | `tell_customer` asks for `tell_customer:d-7` and writes `last_told` |
| Something that arrived, before it enters the data | A kind of item of the inbox, and the action that completes it | a collector adds `ticket:i-41`; `open_request` turns it into a request |
| What may be sent, and when | An invariant over that record | at most one message per account per week |

A rule can be in both places. The action refuses early, with a message about the call ("There is no room cedar"), and the invariant guards every other way the data changes, such as another action, an import or a migration. Then the invariant only refuses in tests through `world.change`: see `docs("tests")`.

Refusal messages name things as the person knows them: a booking's number, a room, a dated entry. Never put a line number in place of what the person knows: agents can't see the file.

**Behaviour follows a setting, never a name.** When the code treats some records differently, such as the asset classes the ledger asks a yearly value for, give them a column that says so, such as the ledger's `upkeep`. Code that matches a name people can change, such as a class called "Property", stops working the day they rename it.

Arguments:

- Name repeated argument types once, with a description that tells the agent what to send:

  ```python
  RoomId = Annotated[str, Field(description="A room's id, such as oak, as listed by `rooms`")]
  People = Annotated[int, Field(gt=0, le=500, description="How many people will attend")]
  ```

- Arguments may be `str`, `int`, `Decimal`, `bool`, `date`, `datetime`, `Literal`, a `BaseModel` such as `lines: list[ImportLine]`, and `| None` of these. Agents send them as JSON, dates as ISO 8601. An action may also take one `File`: see `docs("app", "A file the person uploads")`. No `*args` or `**kwargs`.
- If a description says "as listed by `rooms`", the app needs that query: agents look values up before calling.
- Times from another system, such as when an email was sent, arrive as `datetime` arguments with a time zone. Store them as ISO 8601 in UTC.
- If an argument's natural name hides something, such as `date`, which hides the `date` type, give it a public name: `date_: Annotated[date, Field(alias="date")]`. Agents send `date`. Tests and Python code use the Python name: `call(add, date_=...)`.
- Names that start with `app_`, in any case, are Cliquet's own: what it does itself reads as `app_revert`, `app_publish`, `app_check` or `app_change` in `ctx.action`, and a program's change as `app_execute` in the history. No action, query, view or argument may use them: the app's check refuses it.
- An app's endpoint has Cliquet's tools, `execute`, `ask_for_file` and `screen_call`, beside one tool per view, and Cliquet adds a `transaction` argument to each view's tool. So a view may not be named `execute`, `ask_for_file` or `screen_call`, nor take an argument named `transaction`: the app's check refuses it. A version kept from before these names were reserved keeps working, but such a view isn't offered as a tool, and the app's Errors tab says why: rename it.
- Any other name is the app's. A query may be named `history`, and an action may take an argument named `claim` or `transaction`: a program calls the app's functions on `app`, and Cliquet's own on `cliquet`.

### Names

**Name every function, argument and field in lower-case ASCII, and keep names short.** Write `resultats`, not `résultats`, and `unit_price`, not `unitPrice`, whatever language the app is in. The person's language goes in the docstrings, the descriptions, the refusals, the screens, each view's `title`, which words its tab (see `docs("views")`), and an argument's or a field's `title`: `quantite: Annotated[int, Field(title="Quantité")]`.

The reason: an agent sees each view as a tool, named after its function, with a schema that names its arguments, and each action and query as a function whose text names its arguments and the fields of the models it takes and returns. The MCP specification allows more, such as capitals, but a client hands these names to its model's API, which may accept less: Claude's refuses a name in a schema with an accent or over 64 characters, and the whole request with it. So `builder.check()` refuses these, and says what to rename:

- **A name outside lower-case ASCII letters, digits and `_`, starting with a letter, or over 64 characters.** This holds for the name of an action, a query, a view and an argument, an argument's alias too, and of every field of a model they take or return, in a list, an optional or a nested model too, by its alias when it has one: `record_sale`, `resultats`, `date_`, `unit_price`. No accent, no capital, no other script. The keys of a `dict` and the values of a `Literal` are data, and may be anything.
- **A full tool name over 64 characters.** Some clients name a tool `mcp__<app>__<tool>`, and accept at most 64 characters. Cliquet keeps room for its longest tool, `ask_for_file`, so an app's name is at most 45 characters. A view's name is at most what the app's name leaves: 53 characters in an app named `shop`. Keep both short.

## Who reads what

Cliquet shows the data only through the app's code: the queries and views each role may use, and what the app writes. It adds nothing from the data on its own, except the key of a dropped item and an effect's key and arguments, as below, and the inbox's items, which aren't data yet. Each thing the app writes has its own readers:

- an action's result goes to the caller;
- a refusal's message, from an action or an invariant, goes to any role that may call the action;
- a claim shown from `ctx.claims` goes to whoever reads the query or the view that shows it: `by` is a person's login, and `token_name` their token's name. Cliquet's own refusal of a claimed key names who holds it only to the app's owner: anyone else reads "another run";
- a dropped item's key, made of an argument's value, goes to the app's owner and to the roles of its kind, through `cliquet.needs_you` and `ctx.needs_you`. It names no person and no token;
- an effect's key and arguments, which quote the data, and its agent's report go to the app's owner and to the effect's roles, through the program's answer, `cliquet.effects`, `cliquet.needs_you` and `ctx.effects`;
- an inbox item, as it arrived, and why its handler refused it, go to the app's owner and to its kind's `roles`, through `cliquet.inbox`, `cliquet.inbox_item` and, its subject only, `cliquet.needs_you` and `ctx.needs_you`. The roles in `add` read only its key, its status and, as they add it, its handler's outcome;
- `instructions.md` goes to every role.

So each says only what those readers' roles may read through their queries. An invariant may name a place as `<file>:<line>: <message>`, such as `ledger.beancount:412: the entry doesn't balance`, and quote the entry it is about when every role that may write may also read it.

When the app's code fails, only the app's owner reads the error's text. Anyone else gets its type and an error id. Cliquet keeps the error for the owner, who reads it by that id: see `docs("publishing", "When the live app fails")`.

## Rules for app code

- **Only the declared files.** No network, no other paths.
- **The time is `ctx.now`.** `datetime.now()`, `date.today()` and `time.time()` are rejected anywhere in `app.py`.
- **No state between calls, and no randomness.** The same data and arguments give the same result, so a write is safe to run again. `builder.check()` rejects `random`, `secrets`, `uuid.uuid1`, `uuid4`, `uuid6` and `uuid7`, `os.urandom` and `os.getrandom` anywhere in `app.py`. Number records from the data instead.
- **A cache keyed only on what the code reads is fine,** such as `functools.lru_cache` on a ledger's text. Module state lasts between calls, since the app's process stays up, and the same text still gives the same result.

## Data formats

Plain text by default: CSV with the `csv` module, Markdown, or a domain format read by a declared library. History then shows readable changes, and `cliquet.revert` can undo any of them.

SQLite works, at a cost:

- history holds binary copies;
- `cliquet.revert` only undoes the latest change;
- every write stores the whole file again;
- connections must be closed inside the action, or its `-wal` and `-shm` files are refused;
- queries and invariants open it read-only: `sqlite3.connect("file:x.sqlite?mode=ro", uri=True)`.

## Recipes

**Importing from another system.** When what arrives needs someone to read it and decide, such as tickets or emails, let it wait in the inbox: see `docs("app", "The inbox")`. When the records go in as they are, the agent fetches them with its own connector and passes them to one action. The action skips the records already stored, by their key in that system, so running an import twice is harmless. A query gives the point to resume from. An invariant still guards against duplicates.

```python
    recorded = {row["ref"] for row in _read(ORDERS)}
    for order in orders:
        if order.ref not in recorded:
            _append(ORDERS, [order.ref, order.day.isoformat(), order.total])
```

See `import_statement` and `status` in the ledger example, and `upsert_environment` in the environments example, which answers `added`, `updated` or `unchanged`.

**Apps over a text format.** When the data is a format with its own checker, such as a Beancount ledger, give the agent a few precise functions rather than one that takes the whole file:

- **Queries that find lines and entries:** one that searches the text and gives each entry's first line and its whole text, and one for each question the agent asks before writing, such as where each account stops, an account's postings with a running balance, or how a payee was filed before.
- **One action per job,** such as an import that takes a statement's rows, skips those already there, and writes the rest in one fixed layout. Keep an action that appends raw text for what no job covers.
- **One action that replaces exact text,** refused unless the text appears once. The agent copies it from the search query.
- **Invariants that pass the checker's errors** as `<file>:<line>: <message>`, followed by the entry, when every role that may write may also read it.
- **A transaction for a big write:** the agent imports, checks with the app's queries, fixes, then commits. `instructions.md` says so.
- **A result that says what happened:** what was added, what was skipped as already there, and what was chosen for the caller.
- **A rule that the data includes only files the app declares and runs no code,** when the format can include files or load plugins, as Beancount's `include` and `plugin` do. A ledger kept as a file a month declares `files=["**/*.beancount"]`, and its top file includes each month by its name, so an import into a new month writes its file and its `include` line in one change: allow only includes of names the app declares. The ledger example keeps one file, so it refuses every `include`. Check it by parsing only, and load the file only once it passes. An app that needs a plugin lists the ones it allows. An argument a library reads, such as a query, mustn't read other files either: beanquery's `CREATE TABLE … USING 'csv:/path'` does, so allow only the statements the app needs.
- **Libraries that write cache files next to the data:** turn the cache off at the top of `app.py`, since a change that leaves a file the app doesn't declare is refused. Beancount's is `loader.initialize(use_cache=False)`.

See `import_statement`, `fix_entry`, `find_entries`, `valid` and `reconciled` in the ledger example: `docs("ledger", "app.py")`.

**Sending to another system.** Declare an effect: see `docs("app", "Effects")`. Cliquet then asks for each send once, claims it for the agent that performs it, and lists what went wrong. For a send an effect doesn't fit, such as one made of several calls, use an outbox file, declared like any data file:

1. An action queues an item with a stable key, in the same change as its own. Queuing it again changes nothing.
2. A query lists the items not sent yet.
3. The agent sends each one with its own connector, putting the key in what it sends, such as an email's subject.
4. A second action marks the item sent, with the other system's reference.
5. An invariant ensures a sent item never changes.

`instructions.md` tells the agent: if unsure whether an item went out, look its key up in the other system before sending again. No example sends anything: write these few lines yourself, after the import recipe's pattern.

## Before you check the app

- [ ] `app.py` starts with the block, then a one-sentence docstring.
- [ ] Every action, query and view has a docstring, and every argument a type, plus a description unless it's obvious.
- [ ] With several roles, every action, query and view names its roles.
- [ ] Every function, argument and field of a model has a lower-case ASCII name, aliases included, and a view whose tab needs other words has a `title`.
- [ ] Each rule is in its place, and refusals name things as the person knows them.
- [ ] Code reading data files handles a file that doesn't exist yet.
- [ ] A query over data that grows takes an argument that narrows it.

`builder.check()` then prepares the app: its environment, and its definition. It returns the problems of its definition, each with what to fix, or the definition itself: its actions, queries and views under `tools`, its rules, roles and files. It also runs every rule on the current data and lays out every view.

## Not possible yet: stop and say so

If a request needs one of these, tell the person it isn't possible yet and offer the alternative. Don't work around it: `builder.check()` rejects `subprocess`, `os.system` and the like, and any change to `sys.path`, `site.addsitedir` included, anywhere in `app.py`.

- **A screen that reaches the network or brings its own JavaScript.** Offer: a view that calls the app's queries and actions (see `docs("views")`).
- **Code in several files.** A draft holds one module, `app.py`. Offer: keep it in `app.py`, or use a published package, listed in the block at the top.
- **An external program,** such as `hledger`. Programs can't be declared. Offer: a Python library that does the same, listed in the block at the top.
- **Items pushed to the app,** such as a webhook or an email address of its own. Offer: a collector, a script on a schedule that fetches what arrived and adds it to the inbox (see `docs("app", "The inbox")`).
- **Records only one person may read,** such as "my spending". `ctx.caller.id` names the signed-in person, so an action can record who made a change, and a query or a view can show each person their own records. But everyone with a role reads the same data files, through every query that role may use: filtering by `ctx.caller.id` or `ctx.caller.token_id` hides records, it doesn't protect them. Offer: filter by `ctx.caller.id`, and tell the person that members can still reach each other's records through the other queries.
