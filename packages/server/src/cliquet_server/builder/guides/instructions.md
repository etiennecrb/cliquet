# Writing instructions.md

`instructions.md` is sent to every agent that connects to the app. It is all that agent knows about the app, besides the text of each function, from its docstring and arguments. An agent uses the app by running a short Python program over its functions, such as `app.book(...)`. Write it for the agent using the app:

- what the app keeps;
- each procedure, step by step;
- what each refusal means and what to do;
- which query answers which question.

Start from the person's existing skill or procedure if there is one, or else from the request: one section per procedure, then the refusals, then the questions.

`docs("meeting-rooms", "instructions.md")`, `docs("environments", "instructions.md")` and `docs("ledger", "instructions.md")` are complete ones. The first, shortened:

```markdown
# Meeting rooms

The meeting rooms of a small office: each room's seats and opening hours, the closing days, and the bookings. You book, move and cancel rooms for people, find a free room, and say who has a room when. Every time is local to Paris, on a 24-hour clock (`HH:MM`).

You call the app's functions in a short program, such as `app.book(...)`. Make a job of several calls one program: it loops, catches each refusal, and is kept as one change.

## Roles

- `member`: see rooms and bookings; book rooms; move and cancel their own bookings before they start.
- `admin`: the same, plus move and cancel anyone's booking, add or change rooms, and set closing days.

## Booking a room

1. If the person didn't name a room, call `app.availability(date=..., start=..., end=..., attendees=...)`. It lists the free rooms first, smallest first: offer the first one. For the others, `why_not` says why.
2. Call `app.book(room=..., date=..., start=..., end=..., attendees=..., title=...)`, with what the meeting is for as `title`. It answers the booking's number, such as `B-0012`: give it to the person.
3. Remark: what the person asked, such as "asked for a room for the design review".

## When a write is refused

- **Bookings of the same room never overlap:** two bookings of a room share some time. A booking may start the minute another ends.
- **No booking has more people than its room seats:** after `app.update_room(...)` lowered a room's seats. Move the listed bookings to a larger room, or keep the seats.

## Questions

- "Is a room free at 3 tomorrow?": `app.availability(...)`.
- "What are my bookings?": `app.bookings(mine=True)`.

## The screens

`week` is a screen for people: every room's bookings day by day. Show it when someone asks what's on this week, where your client can draw it. To answer a question yourself, call the queries in a program.
```

## What goes in

- **What the app keeps,** in two or three sentences, and what the agent does with it.
- **The roles,** when the app has several: what each one may do.
- **One section per procedure.** Say which function to call, as a program calls it, such as `app.book(...)`, how many times, and with what. Say where each argument comes from, such as a receipt's number. Say what not to pass.
- **The refusals.** One line per invariant, under the rule's own words, since the agent sees those words when a call is refused. Say what it means and what to do next.
- **The questions** people ask, each with the query that answers it.
- **When to look,** for an app agents should consult before they act elsewhere, such as a register of environments before a deploy: say when, in a section of its own, and that they never guess what the app knows.
- **The screen,** when the app has a view: what it shows, and when to show it.
- **The remark,** in each procedure that writes: what its `remark` says.

## Ask for `remark` with every write

The history says who changed what, and when. `remark` says why: one line kept with the change. Cliquet asks agents for it with every change. Ask for it in `instructions.md` too: in each procedure that writes, say what this app's remark holds:

- **A write from a document:** where it came from, such as "statement of March, line 14".
- **A write the person asked for:** what they asked, such as "asked to fix a typo in the name".

Never people's names or the values: the change already holds the values, and history keeps the remark for good. A change made on a screen carries no remark.

## When to tell agents to use a transaction

Every agent with a role that may write can begin a transaction, run programs that call the actions in it, read the result through the app's queries or show it on a view, then commit or roll back. Cliquet already tells agents how. Say in `instructions.md` *when* this app wants one:

- **A write the person should check before it is kept,** such as a large import: "Import a statement in a transaction, show `month` with the same transaction, and commit once the person agrees."
- **Several writes that belong together,** such as a month of bank entries and the fixes they need: "Import the month and make its fixes in one transaction, check `unbalanced` is empty, then commit."
- **A write that's unusual,** such as a correction, or a deletion of several entries: "Delete the duplicates in a transaction, show `month` to the person, and commit once they agree."

Say what to check before committing, with which query or view. Leave it out for small writes that stand on their own: each call is checked by the rules and kept at once.

## When to tell agents to read and write in one program

A program that reads, then writes what it decided from it, runs again on the new data if someone changed the data meanwhile: so read and write in one program. When the agent must stop between the two, such as to ask the person, it passes the first program's `data_version` as `if_unchanged_since` to the second: that one is refused, without running, if the data changed meanwhile, and the agent reads again and decides again. Cliquet already tells agents how. Say in `instructions.md` *which* writes of this app depend on what was read:

- **A write decided from a count or a balance,** such as a reorder: "Read `app.to_reorder()` and call `app.order(...)` in one program."
- **A write that replaces what was read,** such as a whole list sent back: "Read the connections with `app.environment(name=...)`, then send the whole list back to `app.set_connections(...)` in the same program."

Leave it out for a write that is right whatever the others did, such as recording a sale that happened. An invariant still catches a broken rule either way. For several writes the person checks before they are kept, use a transaction: it is kept only if nobody changed the data since it began.

## When to tell agents to claim

In an app that declares a kind of claim (see `docs("routines", "Claims")`), an agent claims a record before it works on it, so no other run works on it meanwhile. Cliquet already tells agents how. Say in `instructions.md` *which* work to claim, and when to release it or complete it:

- **Work that takes several programs,** such as a routine that frees a room: "Before you move a booking out of Pine, claim it with `cliquet.take_claim(keys=["booking:B-0007"])`, and send each later program that calls `app.move(...)` with the claim's id in `claims`. Release it in a later program, once the move is kept."
- **Work several runs may pick up,** such as the bookings left to move: "Take only the bookings `to_move` lists as unclaimed, and claim them before you start." The app's query reads `ctx.claims` for that.
- **Work no action names,** an advisory lock, such as a weekly report: "Claim `report:2026-W48` before you write the week's report, and send nothing if the claim is refused."

In an app whose actions complete what they finish (see `docs("routines", "Completing claimed work")`), say which action finishes each piece of work, done or set aside, and teach the habits:

- **Claim before you work:** "Claim `investigation:r-12` before you investigate request r-12."
- **Complete what you finish, done or set aside:** "End each investigation with `app.record_findings(...)`, or with `app.set_aside(...)` and the reason when it isn't worth investigating." A completion takes the key out of the claim by itself.
- **Never release what you didn't finish:** a key released unfinished is dropped, and listed for someone else to pick up.
- **Read what needs you:** "Start each run with `cliquet.needs_you()`, and take up the dropped investigations first."

In an app with effects (see `docs("routines", "Effects")`), say which effects the agent performs, with which of its tools, and teach the habits:

- **Perform only what is claimed for you:** "When a program's `effects` lists `tell_customer:d-7` with a claim, send the draft's text with your mail connector. When it lists one with no claim, send nothing: another run has it, or it was asked already."
- **Report every effect you perform:** "Report it with `cliquet.effect_done(claim=..., result={"message_id": ...})` once it is sent, or `cliquet.effect_failed(claim=..., reason=...)` when nothing went out, before its claim ends." An effect left unreported turns ambiguous, and someone must check by hand.
- **One effect per program:** "Call `app.tell_customer(...)` in a program of its own." An effect blocks undoing the program's other calls.
- **Never release an effect's claim:** report it instead. A claim on an effect that ends unreported, released or expired, leaves it ambiguous.
- **Retry a waiting or failed effect, never an ambiguous one:** "Claim a waiting or failed effect with `cliquet.take_claim(keys=["tell_customer:d-7"])`, then send it. For an ambiguous one, look for the message in the sent mail, then report it by its key."
- **Claim what a screen asked for:** an effect asked from a screen waits, with no claim: "Claim each waiting effect with `cliquet.take_claim(keys=[...])`, then send it."
- **Find what you asked before:** "Start each run with `cliquet.effects(status="waiting")` and `cliquet.needs_you()`."

In an app with an inbox (see `docs("routines", "The inbox")`), write for the collector and for the agent that decides, each in its own procedure:

- **What a collector collects, and as what:** "Every 10 minutes, fetch the helpdesk's tickets changed since your last run, with your helpdesk connector. Add each new ticket with `cliquet.inbox_add(kind="ticket", source="helpdesk", id=<the ticket's number>, subject=<its subject>, text=<its first message>)`, and each status change as `kind="status"`, with `fields={"status": ...}`." Name the source, which id, and which fields go where. The collector decides nothing: it adds everything, and a repeat adds nothing.
- **Which action completes each kind:** "Claim each ticket the inbox lists, then turn it into a request with `app.open_request(item="i-41", ...)`, or set it aside with `app.ignore_ticket(item="i-41", reason=...)`." Say what decides between them.
- **Read the item, not the source:** "Read the ticket with `cliquet.inbox_item(key=...)`, and pass its contract to `app.open_request(document="inbox:ticket:i-41/contract.pdf")`." The agent never fetches it again from the helpdesk.
- **A refused item waits for you:** "A status the app couldn't apply waits with its refusal: read it in `cliquet.inbox(kind="status")`, fix what it says, such as a ticket with no request yet, then complete it."

Say how long the work takes when it is longer than the kind's `minutes`, so the agent asks for more or renews its claim. Leave claims out of work done in one program, such as moving one booking a person asked for: it runs again on the new data if someone changes the data meanwhile. Its call on a claimed key is refused, and says until when.

## Name the app's functions as a program calls them

An agent runs one short Python program over the app's functions, with `execute`, at the person's address or the app's own, such as a loop that moves a week of bookings. Each action and query is a function of `app`, named after it, such as `app.move(booking="B-0007", room="pine")`. Cliquet's own functions, such as `cliquet.history()`, are on `cliquet`. Cliquet writes each function's text from the action's or query's name, docstring, arguments with their descriptions, and return type, so those are what a program's author reads. In `instructions.md`:

- **Name the function in each step as a program calls it,** such as "call `app.book(...)`", with the arguments that matter.
- **Say to make a job of several calls one program,** and how: "To free a room for a week, loop over `app.bookings(room=..., days=7)` and `app.move(...)` each one, catching `Refused` to tell the person which can't move." A program's actions are kept as one change, and only its answer comes back.
- **Say what each refusal's message holds,** such as the booking's number: a program reads it with `str(error)`, and may decide on it.

## What stays out

Cliquet adds this to every app's instructions by itself. Don't repeat it:

- the caller's role, and that the functions a role can't use aren't given;
- that every change is checked against the rules, and that a refused call changes nothing;
- the built-in functions `cliquet.history()`, `cliquet.changes_since(...)` and `cliquet.revert(...)`;
- `request_id`, for a call sent again after a lost connection;
- what `remark` is, and its limits;
- how to pass a query's `data_version` as `if_unchanged_since`, and what a refusal for changed data means;
- how to use a transaction: `cliquet.begin_transaction()`, the `transaction` argument, `cliquet.transaction_calls(...)`, `cliquet.commit_transaction(...)` and `cliquet.rollback_transaction(...)`;
- how to claim: `cliquet.take_claim(...)`, `cliquet.renew_claim(...)` and `cliquet.release_claim(...)`, the `claims` argument of `execute`, the kinds the agent's role may claim, and what a refusal for a claimed key means;
- how to use the inbox: `cliquet.inbox_add(...)` for the roles that add, and `cliquet.inbox()` and `cliquet.inbox_item(...)` for those that handle, the kinds of item each role may add or handle, and that an action takes an item by its number, such as `i-41`;
- how a program runs: `execute`, `read_only`, its limits, `Refused` and `Denied`, what each function answers, that a program is kept as one change, or not at all, how it runs in a transaction, and that it passes a file's reference as a call does.

Don't describe each function's arguments either: the agent has their descriptions, from `app.py`.
