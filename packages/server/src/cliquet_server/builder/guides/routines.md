# Routines: agents that run on their own

A *routine* is an agent that runs on its own, on a schedule or when a webhook wakes it, with nobody watching. Most apps need none of this guide. Read it when several agents may work on the same records, when an action asks for something outside the app, such as an email or a message, or when items arrive from outside to be handled, such as a helpdesk's tickets. Claims keep two runs off the same record, completions list the work a run left unfinished, effects send something once, and the inbox holds what arrives until an action handles it. Each is opt-in: an app that declares none has none.

## Claims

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

## Completing claimed work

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
- **What needs you.** An app whose actions complete something, or that has an effect (see `docs("routines", "Effects")`) or an inbox (see `docs("routines", "The inbox")`), has one list of what Cliquet saw dropped, of the effects and of the inbox items that need someone, oldest first. Each item has a `source`, `claim` for a dropped key, `effect` for an effect or `inbox` for an inbox item, the `key`, the `roles` it is for, those of its kind, `since`, when it was dropped or its effect's status began, and `what`, one sentence on what to do. The owner sees every item, and anyone else the items for their roles. A program reads it with `cliquet.needs_you(limit=20)`, at most 100, which answers `items`, `more`, the items past `limit`, and `not_kept`. A person's `list_apps` gives each app's count, as `needs_you`. Queries and views read the oldest 100 as `ctx.needs_you`: see `docs("views", "Rules")`.
- **Completions are in the history.** The commit of a kept call that completes keys has an `App-Completed: investigation:r-12` trailer, one per key. Reverting that commit leaves its keys completed: the work doesn't come back to what needs you. An inbox item is the exception: reverting the commit that completed it puts it back to waiting. Dropped items, like claims, live beside the app's files, never in them. An app keeps at most 1,000, and the list's `not_kept` counts those dropped past them, which aren't kept. A version that no longer completes a kind hides its dropped items while it runs, and never deletes them.

So agents claim before they work, and complete what they finish, done or set aside. They never release what they didn't finish: a completion takes its key out of their claim by itself, and a key released unfinished is dropped. The app's `instructions.md` says which action finishes which work: see `docs("instructions", "When to tell agents to claim")`.

## Effects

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

## The inbox

The *inbox* is where what arrives waits before it enters the app, such as a helpdesk's tickets. It is the mirror of the outbox (see `docs("routines", "Effects")`): the outbox holds what leaves the app, the inbox what has yet to enter it. A collector or a person adds each item as it arrived, and it waits until one of the app's actions gives it an outcome. An item is never the app's data: queries, views and invariants never see it, and it enters the data only through an action. The inbox is opt-in: an app that declares no kind of item has none.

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

- **`desk.inbox_kind(name, description, add=..., roles=..., wait=timedelta(days=1), handler=None)`** declares a kind of item, and returns it: name it in `claims` and `completes` as a kind of claim. `name` is a plain word, as a kind of claim's, and no kind of claim or effect may share it. An item's key is the name, a colon and `i-` with its number, counted from 1 per kind, such as `ticket:i-41`. `description` says what an item is, for agents. `add` lists the roles that may add items, such as `collector`, or `account_owner`, whose people add a customer's document from the app's page, where the server has one, and `roles` those that may read, claim and complete them: each names at least one of the app's roles. The owner may add and read the items of every kind. `wait` is how long an item may wait before it needs someone, from 0 to 30 days in whole minutes. A claim on an item lasts 30 minutes, and at most 120.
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
