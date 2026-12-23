---
icon: lucide/history
description: "Every change to an app's data is saved. Read the history, undo a change, or restore an earlier version of the app."
---

# History and undo

Cliquet saves every change to an app's data, and every version of the app. You can read the history, undo a change, and restore an earlier version.

<picture class="cq-diagram"><source media="(max-width: 40em)" srcset="/docs/assets/diagrams/history-tall.svg"><img src="/docs/assets/diagrams/history.svg" alt="Four changes on a timeline. The third, a wrong price, is undone by a fourth change: undoing adds a change, and nothing is erased."></picture>

## The history

Each change records:

- when it was made;
- who made it, and with which role;
- the action, such as `book`, and the files it changed;
- the [API token](agents.md#api-tokens) it was made with, if any;
- the [claims](run-agents.md#claims) it was made under, if any;
- the claimed work it [completed](run-agents.md#what-needs-you), if any, such as `booking:B-0012`: its commit names each in an `App-Completed` trailer;
- the [inbox](run-agents.md#inbox) items it completed, if any, such as `request:i-41`, in the same `App-Completed` trailer;
- the [effects](run-agents.md#effects) it asked for, if any, such as `email_organiser:B-0007`: its commit names each, with its arguments, in an `App-Effect` trailer, and `cliquet.effects` lists what became of them;
- its remark: one line on why it was made, such as "asked for a room for the design review".

The history is never rewritten. An undo, a publish and a restore each add an entry of their own.

A [program](agents.md#programs)'s change is one entry, whose action is `app_execute`: the **History** tab and `cliquet.history` list each action it called, in order, and one undo reverses them all.

The owner reads everyone's changes on the app's **History** tab, the latest 50, and opens one to see what it did to the data. The app's [download](guides/account.md#download-an-app) holds them all. If the owner builds apps, their assistant can show that too, such as "What did this morning's booking change?". Everyone else sees their own changes, through their assistant.

![The History tab of the meeting rooms app: each change with when, who, the token, the action and its remark](assets/screens/console-history-light.webp#only-light){ .cq-shot }
![The History tab of the meeting rooms app: each change with when, who, the token, the action and its remark](assets/screens/console-history-dark.webp#only-dark){ .cq-shot }

!!! info "A remark is kept for good"
    Remarks stay in the history forever, so they never hold names or private details. Your assistant writes one for every change, of at most 200 characters.

## Undo a change

Undoing a change adds a new change that reverses it. The changes made since stay, and the undo is checked against the rules like any other change. Claimed work the change [completed](run-agents.md#what-needs-you) stays completed: an undo doesn't bring it back to what needs you. An [inbox](run-agents.md#inbox) item it completed goes back to waiting, for an agent to take up again.

What an [effect](run-agents.md#effects) sent can't be taken back. So an undo of a change that asked for one is refused, and names it, unless each of its effects failed or is still waiting. Such an undo frees their keys, so they may be asked for again: its commit names each in an `App-Effect-Freed` trailer. An undo that freed keys can't be undone itself: ask for the effect again instead. A program is kept as one change, so its effect blocks undoing its other calls too.

=== "With your assistant"

    Ask your assistant, for example:

    > Undo the booking I made this morning.

    You can undo your own changes. The owner can undo anyone's.

=== "In the console"

    1. Open the app's **History** tab, and click the change.
    2. Check what it did to the data, file by file.
    3. Click **Undo this change**.

    ![A change's page: the booking it added, row by row, and the Undo this change button](assets/screens/console-change-light.webp#only-light){ .cq-shot }
    ![A change's page: the booking it added, row by row, and the Undo this change button](assets/screens/console-change-dark.webp#only-dark){ .cq-shot }

    The latest changes also sit under **Recent changes**, on the app's **Overview** tab. Click **Undo** beside one, and confirm, to undo it without opening it.

An undo is refused when a later change touched the same lines. Undo the later change first.

There is no single step that puts all the data back as it was on a given day. Undo the changes one by one, newest first, or [download the app](guides/account.md#download-an-app) to read the data as it was.

## Restore an earlier version

A *version* is the app itself, as one publish left it: its code, its rules and its screens. Only the owner can restore one.

Restoring publishes the earlier version again, as a new publish, with every check of a publish: the build, the tests, and the rules against today's data. If a check fails, nothing changes, and the live version stays.

!!! warning "Restoring a version doesn't undo changes to the data"
    The data stays as it is, with one exception: if a later version reshaped the data with a migration, restoring puts back the data from before that migration, so the older version runs on data it knows. A restore is refused if a change made since touched the same lines.

=== "With your assistant"

    1. Ask your assistant, such as "go back to the version from before yesterday's publish".
    2. It puts the earlier version in the draft, and starts a preview on a copy of today's data.
    3. Try it, then ask your assistant to publish it, or to discard it.

    Your assistant can't do this while the draft has changes that aren't published: ask it to publish or discard them first.

=== "In the console"

    1. Open the app's **History** tab.
    2. Under **Versions**, which lists the latest 20, find the version, by its date, who published it, and its note.
    3. Click **Restore this version**, and confirm.

    The version is published at once, with the same checks.

## Changes made in the meantime

Say you ask your assistant to add two seats to Oak. It reads 8 and is about to set 10, just as Alex, who is also an admin, sets 12 on the app's screen. Your assistant's change breaks no rule, but it would silently replace Alex's.

Cliquet keeps this from happening. When your assistant reads and changes the data in one program, and someone changes the data while it runs, the program runs again from the start on the new data. When it reads in one program and changes in a later one, such as after asking you, it says which version of the data it read: if the data changed since, the change is refused without running, and your assistant reads the data again and decides again. In the same way, a change sent twice, after a lost connection, is made only once.

## Review several changes together {#transactions}

Some changes only make sense together, such as a weekly meeting booked for the next four weeks. Your assistant can group them in a *transaction*: it makes the changes, shows you the result, and keeps all of them or none. Each change is still checked against the rules.

The transaction is kept only if nobody changed the data since it began. Otherwise nothing is kept, and your assistant starts again. Everyone else keeps using the app meanwhile. A transaction is dropped after an hour without a change, and when a new version goes live.

[MCP tools](guides/mcp-tools.md#built-in-functions) lists the functions behind the history, undo and transactions.
