---
icon: lucide/plug
description: "Connect Claude, ChatGPT or any MCP client to Cliquet, give routines an API token, and wake them with a webhook."
---

# Connect your agents

Connect your AI assistant to Cliquet once, with one MCP server URL, and it can use every app you have. Agents that run on their own, such as a nightly import, use an API token instead.

## MCP server URL

```text
https://app.cliquet.dev/me/mcp
```

This URL reaches your own apps and the apps shared with you, with the roles you hold in each. If your account can build, it also gives your assistant the tools to build apps. Every app you build or accept shows up there, with nothing new to set up.

Your assistant signs in to Cliquet as you, in your browser, and never sees your password. If you have no account yet, it asks you to choose your login before anything else, and suggests one. As on the web, [your login is permanent](index.md#sign-in).

## Connect an assistant

Assistants change their menus often. These steps follow each one's help as of November 2026, linked at the end of its tab.

=== "Claude"

    Cliquet is a *custom connector* in Claude, on claude.ai and in the Claude apps. Every plan has custom connectors, and the Free plan allows one.

    <div class="steps" markdown>

    1. **Add the connector.**

        Open **Customize**, then **Connectors**. Click **+ Add**, then **Add custom connector**.

    2. **Enter the URL.**

        Name it `cliquet.dev`, paste `https://app.cliquet.dev/me/mcp`, and click **Continue**. Keep the recommended sign-in settings, and click **Continue** again.

    3. **Sign in.**

        Click **Add**, then sign in to Cliquet when Claude asks.

    4. **Turn it on in a conversation.**

        Click **+** at the lower left of the message box, choose **Connectors**, and turn on cliquet.dev. Claude can then show an app's screens in the conversation.

    </div>

    On a Team or Enterprise plan, an owner first adds the connector under **Organization settings**, then **Connectors**. Each member then clicks **Connect** next to it, under **Customize**, then **Connectors**, to sign in as themselves.

    Anthropic's help: [Getting started with custom connectors using remote MCP](https://support.claude.com/en/articles/11175166-getting-started-with-custom-connectors-using-remote-mcp).

=== "Claude Code"

    <div class="steps" markdown>

    1. **Add the server.**

        ```bash
        claude mcp add --transport http --scope user cliquet https://app.cliquet.dev/me/mcp
        ```

        `--scope user` makes Cliquet available in all your projects. Leave it out to add it to the current project only.

    2. **Sign in.**

        In Claude Code, run `/mcp`, choose **cliquet**, and sign in in the browser window that opens. From a terminal, `claude mcp login cliquet` does the same.

    </div>

    To connect with an [API token](#api-tokens) instead of signing in, add it as a header:

    ```bash
    claude mcp add --transport http --scope user cliquet https://app.cliquet.dev/me/mcp \
      --header "Authorization: Bearer cliquet_..."
    ```

    Anthropic's help: [Connect Claude Code to tools via MCP](https://code.claude.com/docs/en/mcp).

=== "ChatGPT"

    Cliquet is a custom app in ChatGPT, which you add in developer mode. OpenAI offers developer mode on its paid plans, on the web. In a Business, Enterprise or Edu workspace, an admin must allow it first.

    <div class="steps" markdown>

    1. **Turn on developer mode.**

        In ChatGPT's settings, turn on **Developer mode**, in the advanced settings of the apps section.

    2. **Create the app.**

        Name it `cliquet.dev`, enter `https://app.cliquet.dev/me/mcp`, and choose **OAuth** to sign in.

    3. **Sign in.**

        Sign in to Cliquet when ChatGPT asks.

    4. **Turn it on in a conversation.**

        Choose developer mode from the **+** menu, and turn on cliquet.dev.

    </div>

    OpenAI's help: [Developer mode and MCP apps in ChatGPT](https://help.openai.com/en/articles/12584461-developer-mode-and-mcp-apps-in-chatgpt).

## Other clients

Any assistant or editor that connects to remote MCP servers over HTTP works with Cliquet, such as Cursor or VS Code. Give it the MCP server URL. It opens a browser window to sign you in the first time it connects, with no client ID or secret to enter.

Cursor reads its servers from `~/.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "cliquet": { "url": "https://app.cliquet.dev/me/mcp" }
  }
}
```

VS Code reads them from the `mcp.json` of your user profile, or from `.vscode/mcp.json` in a workspace:

```json
{
  "servers": {
    "cliquet": { "type": "http", "url": "https://app.cliquet.dev/me/mcp" }
  }
}
```

A client that can't sign in in a browser uses an [API token](#api-tokens) that works everywhere, in a `headers` entry: `"Authorization": "Bearer cliquet_..."`. See [Cursor's MCP documentation](https://cursor.com/docs/context/mcp) and [VS Code's](https://code.visualstudio.com/docs/copilot/customization/mcp-servers).

??? info "Sign-in for MCP clients"
    The server uses MCP's Streamable HTTP transport. Sign-in is OAuth, through the server's sign-in provider, Auth0 on app.cliquet.dev, which registers each client by itself: the client must support dynamic client registration, or a client ID metadata document.

## Check the connection

Ask your assistant:

> List my Cliquet apps.

It answers with your apps, the apps shared with you, and any share waiting for you. With a new account, it says you have none yet.

## Give an app a file

Some apps take a file you have, such as your bank's export. Your assistant never reads the file: it asks you for it, and passes the app a *reference*, a short id that stands for the file.

<div class="steps" markdown>

1. **Ask your assistant to import the file.**

    For example, in an app that imports a bank's export: "Import my March export." It asks you for the file.

2. **Choose the file.**

    A panel opens in the conversation. Choose the file and press **Upload**. If your assistant shows no panel, it gives you a link instead: open it, sign in, and upload the file there.

3. **Tell your assistant the file is in.**

    The panel tells it for you when it can. Your assistant then calls the app with the reference.

</div>

A file is at most 5 MB. Its reference works once, for you alone, and ends an hour after the file came. Cliquet doesn't keep the file after that call: the app keeps what it reads from it, as one of its changes.

## Programs

Your assistant reads and changes an app's data with a short Python program. The program calls the app's actions and queries as functions of `app`, such as `app.move(booking="B-0007", room="pine")`, and answers with what it did. Cliquet's own functions, the same in every app, are on `cliquet`, such as `cliquet.history()`. A job of many calls, such as moving every booking of a week to another room, is one program, not one call per booking:

```python
moved, stuck = [], []
for booking in app.bookings(since="2026-11-23", days=5, room="pine"):
    try:
        app.move(booking=booking["id"], room="oak")
        moved.append(booking["id"])
    except Refused as refused:
        stuck.append({"booking": booking["id"], "why": str(refused)})
{"moved": moved, "stuck": stuck}
```

- **Checked as it runs.** Each action is checked against the app's rules as it runs. A refusal is an error the program can catch, so it goes on, and tells you which bookings didn't move.
- **Kept whole, or not at all.** What the program changes is one change in the history, which lists each of its calls. One [undo](history.md#undo-a-change) takes it all back. A program stopped by an error it didn't catch keeps nothing.
- **Run again when the data moved.** If someone changes the data while it runs, it runs again from the start, on the new data.
- **Walled off.** It runs in your own sandbox, with no files, network or clock. It reaches the data only through the app's functions your role may use.

A program can also make its changes in a [transaction](history.md#transactions), for you to review before they are kept. It begins one with `cliquet.begin_transaction()`. Your assistant then sends the program with that transaction's id as `transaction`: each of its calls goes into the transaction, and a program stopped by an error takes its calls back out. Another program lists them with `cliquet.transaction_calls(...)`, then commits or rolls back the transaction. Beginning, committing and rolling back act at once, so a program that does one changes no data itself.

When an action takes a file, your assistant asks you for it with `ask_for_app_file`, and passes the reference it gives to the action in the program. The reference is used up only when the program's change is kept.

A program has a minute of its own time, 512 MB of memory and 1,000 calls, and answers at most 1 MB. Your assistant sends it with `execute` at your MCP server URL, and a routine with `execute` at an app's own URL. `describe_app` gives it the app's functions for your role.

Whoever you are, owner or member, your programs run in your own sandbox, never in the app owner's. The first time you send one, Cliquet sets your sandbox up, which can take a minute: your assistant is told to send the program again then. On a server that caps [sandbox time](guides/account.md#the-account-tab), a program's run counts as yours, and each action or query it calls as the app owner's. Once the owner's time is used, each such call is refused, but the program can still read the history, end a transaction, take, renew or release a claim, report an effect, and read and add to the inbox: an item's handler doesn't run then, and the item waits for an agent. Once yours is used, your programs get 5 more minutes for just that.

## Claims

An app can let agents *claim* what they work on, so two agents never work on the same thing at once. Claims are opt-in: only an app that declares a kind of claim, an [effect](#effects) or an [inbox](#inbox), has them, and its author chooses which roles may claim what.

Say the meeting rooms let admins claim bookings, by keys such as `booking:B-0007`. A routine that frees Pine for its repainting claims the bookings it will move, then moves them:

```python
taken = cliquet.take_claim(keys=["booking:B-0007", "booking:B-0012"])
app.move(booking="B-0007", room="oak")
taken
```

- **Every key, or none.** A claim holds its keys until a time, such as 15 minutes from now, as the app sets. If another claim holds one of them, nothing is claimed, and the program is told until when.
- **Others are refused.** While the claim lasts, a call that changes a claimed booking is refused, whether it comes from another agent, another run of the same routine, or a screen. A call on a booking nobody claimed runs as usual: claiming is the agent's job, and the app's instructions say when. But if another run claims that booking before the program ends, or before the transaction is committed, nothing is kept.
- **The id holds the claim.** Within one program, calls count on the claims it took by themselves. A later program counts on a claim when your assistant sends it with the claim's id, such as `claims=["c-7f3a…"]` on `execute`. Then every call it makes, such as `app.move(booking="B-0012", room="oak")`, may work on the bookings that claim holds. Two runs of a routine share a token, never a claim. So a run that comes back after its claim ended is refused, even when the same token claimed the booking again since.
- **Renew, then release.** `cliquet.renew_claim(...)` makes a claim last longer, and `cliquet.release_claim(...)` ends it, in a later program than the change made under it, and once a transaction that relied on it is committed or rolled back. A claim nobody releases ends at its time.
- **The owner unblocks.** When a claim is refused, only the app's owner is told who holds it: anyone else reads "another run". The owner can release anyone's claim, such as a crashed routine's: ask your assistant, for example "Release the claim on booking B-0007 in the meeting rooms."

A claim isn't a change to the data: Cliquet keeps it beside the data, and the app's rules and an undo ignore it. A change made under a claim names it in the [history](history.md#the-history). A claim taken in a [transaction](history.md#transactions) ends with it, and a publish leaves the others alone. The app's queries and screens can show who claimed what, as their author chooses. An app holds at most 1,000 live claims, and a claim at most 50 keys.

## What needs you

An app can also say when claimed work is finished, so a run that stops halfway never loses it. Its author says which actions *complete* which kind of claim. A claim that ends while it holds work nothing completed leaves that work *dropped*, and Cliquet lists it until someone finishes it. Only an app whose actions complete something, or that has an [effect](#effects) or an [inbox](#inbox), has this list.

Say the meeting rooms' `move` completes the bookings a routine claims to free Pine. The routine claims B-0007 and B-0012, moves B-0007, then crashes. Its claim ends at its time, and `booking:B-0012` is dropped. Your assistant reads the list:

```python
cliquet.needs_you()
```

It answers 20 `items` at most, the oldest first, and `more`, how many more there are. Each item gives its `key`, such as `booking:B-0012`, the `roles` it is for, `since`, when it was dropped, `what`, one sentence on what to do, and its `source`, `claim` for work a claim dropped, `effect` for an [effect](#effects), or `inbox` for an [inbox](#inbox) item. Ask for up to 100 with `cliquet.needs_you(limit=100)`.

- **Finishing takes it off.** Once a change that completes the key is kept, by any run or from a screen, claimed or not, the item leaves the list. A completion also takes its key out of the claim that holds it, and a claim with nothing left ends.
- **Done or set aside.** Both are completions, each an action of the app, such as `move` for a booking moved and one that leaves a booking where it is, with the reason. So agents claim before they work, complete what they finish, and never release what they didn't finish: released unfinished, it is dropped.
- **Who sees it.** The owner sees every item, and everyone else the items for their roles, since a key quotes the app's data. `list_apps` gives each app's count of items for you, as `needs_you`, so your assistant can tell you. Cliquet sends people no notifications: your assistant is the channel. A [webhook](#webhooks) wakes a routine instead. The app's screens can show the list too.
- **Dismiss what can't be finished.** For work nothing can complete any more, such as a booking number mistyped in a claim, the owner can dismiss its item. Ask your assistant, for example "Booking B-0102 doesn't exist: dismiss it from what needs me in the meeting rooms." It calls `cliquet.dismiss(key="booking:B-0102")`.
- **A lock is never dropped.** A kind of claim that no action completes only guards writes, such as the week's report on the rooms while it is written.

A dropped item keeps its key, its kind, how its claim ended and when, and no login or token name. An app keeps at most 1,000. Past that, the list's `not_kept` counts the work dropped and not kept. A version that no longer completes a kind hides its items, and going back to an earlier version shows them again.

## Effects

An agent that runs on its own also acts outside Cliquet: it sends an email, or posts a message. An app can declare such a send as an *effect*, so that it goes out once, and you can see what went out. Cliquet keeps an outbox, and never sends anything itself: the agent sends with its own tools, such as its mail connector, then reports back.

Say the meeting rooms email a booking's organiser once its room is confirmed, with an effect `email_organiser`, keyed by the booking. A routine's program asks for it like any change:

```python
app.email_organiser(booking="B-0007")
```

- **Asked once.** The first call for B-0007 runs and is checked by the rules, like any change. Its key is `email_organiser:B-0007`. A later call for the same booking, from any run, runs nothing and answers `None`: the effect was asked already.
- **Claimed for the agent that asked.** Once the change is kept, the program's answer lists the effect under `"effects"`: its `effect`, `key`, `arguments` and `status`, with a `claim` and its `until`, such as 15 minutes from now. That means: send this email, then report. A run whose answer lists an effect with no claim sends nothing: another run has it, or it was asked already. A program that also completes the key it asks for, such as one that cancels the booking too, leaves the effect done, claimed by nobody.
- **Report what you sent.** The agent sends the email, then reports it with `cliquet.effect_done(claim=..., result={"message_id": "m-91"})`, which marks it done. If nothing went out, such as with a full mailbox, it reports `cliquet.effect_failed(claim=..., reason="mailbox full")`. A result is plain JSON of at most 10 KB, and a reason one line of at most 500 characters. A report acts at once, so it comes in a program that changes no data, and never with `read_only`.
- **Retry what failed.** A failed or waiting effect may be claimed, by any agent with its roles: `cliquet.take_claim(keys=["email_organiser:B-0007"])`. The agent then sends it, and reports with that claim. The change that asked for it isn't made again. An effect's key is claimed alone, and never in a transaction. `cliquet.renew_claim(...)` gives the agent more time, as for any claim.
- **Unreported is ambiguous.** An effect whose claim ends without a report, because its run crashed or its claim was released, may have gone out. It is *ambiguous*, and never claimed again, so an agent never releases an effect's claim: it reports it. Someone with its roles, or the owner, checks the sent mail, then reports it by its key: `cliquet.effect_done(key="email_organiser:B-0007", result=...)` or `cliquet.effect_failed(key=..., reason=...)`.
- **What needs you.** Effects that are waiting, failed or ambiguous are on [what needs you](#what-needs-you), with `source` `effect`, for the effect's roles and the owner. An effect is *waiting* when its change was kept but nobody was told to send it, such as after a crash, or when it was asked from a screen or by an action's own tool, outside a program: nobody holds it then, and an agent claims it with `take_claim`. Asked again, it answers that it was asked already. The owner may dismiss one, until its status changes.
- **List them.** `cliquet.effects()` lists the effects you may see, newest first, those not done and the latest 100 done, each with its status: waiting, claimed, done, failed or ambiguous, and its result or reason. A restarted run reads it to find what it already asked for. A program sent again with its `request_id` answers its effects as they are now.
- **Undo.** What went out can't be taken back. An [undo](history.md#undo-a-change) of a change that asked for an effect is refused, unless each of its effects failed or is still waiting. Such an undo frees their keys, so a later call asks for them anew, even in the same program, and is never undone itself. A program is kept as one change, so one effect blocks undoing its other calls too: agents ask for one effect per program.

The app's rules decide what may be sent. Its author writes them over what the effect's body records, such as "at most one email per organiser per day", and they refuse a send whoever asks. A message that must wait for someone is a draft that a role approves first. The owner sees every effect, the effect's roles their effects, and no one else, since an effect's arguments quote the app's data. Cliquet keeps each effect for as long as the app exists.

## Inbox

An agent that runs on its own often does two jobs: it fetches what arrived, such as emails, and decides what to do with each. When a run skips an email, nothing records that it ever arrived. An app can keep an *inbox* instead: items wait there, as they arrived, until one of the app's actions gives each an outcome. It is the mirror of the [outbox](#effects): what has yet to enter the app, rather than what leaves it. The inbox is opt-in: only an app whose author declares a *kind* of item has one, with the roles that may add items and those that handle them.

Say visitors email the front desk for a meeting room, and the meeting rooms take each email as an item of the kind `request`. A *collector*, a short script with no model that runs every 10 minutes, adds each new email as it is:

```python
cliquet.inbox_add(
    kind="request",
    source="frontdesk",
    id="msg-5521",
    subject="A room for 8 on Friday",
    text="Hello, could we have...",
)
```

- **Added once.** A kind, a source and an id make one item, with a key such as `request:i-41`. Adding it again adds nothing, and answers only its key and status, never its content. Nothing in the app decides whether an item lands: only the limits refuse one. Adding acts at once, so it comes in a program that changes no data, and never with `read_only`.
- **Fetch with no model, decide with one.** The collector reads nothing and decides nothing. Its token, on a role that only adds, reaches none of the app's data and no item. An agent with the kind's roles decides, such as an admin's routine.
- **Applied by the app, with no agent.** The author may give a kind a *handler*: an action of the app that applies each item as it arrives, as the caller that added it, such as a room closure copied from the building's calendar. The rules check it as any change. Kept, it completes the item. Refused, or failed, the item waits for an agent, with the refusal on it.
- **Claimed, then completed.** The agent lists the items with `cliquet.inbox()`, reads one whole with `cliquet.inbox_item(key="request:i-41")`, and claims it with `cliquet.take_claim(keys=["request:i-41"])`. It then calls the app's action that completes it, such as `book`, with the item's number: `item="i-41"`. An email that leads to no booking is completed by an action too, with the reason, so nothing waits forever.
- **Files.** An item keeps the files it came with. The agent passes one to an action's file argument as `"inbox:request:i-41/floor-plan.pdf"`, and the item keeps it.
- **What needs you.** An item nobody claimed that waited longer than its kind's wait, a day unless the author says otherwise, is on [what needs you](#what-needs-you), with `source` `inbox`, for the kind's roles and the owner. A claim that ends without completing an item drops it, as for any claim. The owner may dismiss an item until it is claimed.
- **Undo.** An [undo](history.md#undo-a-change) of the change that completed an item puts the item back to waiting.

An item keeps its subject, its text, its fields, at most 5 files, and who added it and when. It is never the app's data: the app's queries, screens and rules never see it, and it enters the data only through an action. The owner and the kind's roles read it. Cliquet keeps each item for as long as the app exists, beside the data, so a [download](guides/account.md#download-an-app) doesn't hold it.

### Add an item yourself

When your role may add items of a kind, the app's screens, which **Open the app** opens, show **Add to the inbox**. Choose the kind if there are several, type a subject and a note, add up to 5 files of 5 MB each, and press **Add**. The item waits in the inbox for the app's agents, or the app applies it at once when its kind has a handler. The panel then says which. Once the app owner's [sandbox time](guides/account.md#the-account-tab) is used, the item is still added, but its handler doesn't run: it waits for an agent, and the panel says why.

## Webhooks

A routine that waits for work would check the app over and over, and pay for a process, sometimes a model, each time it finds nothing. An app can call it instead, with a *webhook*: an address Cliquet calls when one of its roles has work. What takes the call and starts the routine is its *runner*, such as a Hermes agent on a server your team runs.

Say an admin's routine handles the front desk's requests in the meeting rooms' [inbox](#inbox). With a webhook for the role `admin`, Cliquet calls its runner when a request arrives, and the routine runs only then.

### Make a webhook

Only the app's owner makes its webhooks, one for each role a runner works as. Ask your assistant, such as "Call https://hermes.example.com/webhooks/rooms-admin when the meeting rooms have work for admin." It calls `create_webhook`, with the app, the role and the address. Or add one on the app's **Webhooks** tab in the console.

Either way, you get the webhook's id, such as `wh_3f9c…`, and its *secret*, such as `whsec_…`. Give the secret to the runner, which checks with it that each call comes from Cliquet. It is shown only this once: Cliquet makes it from the server's own secret key and the webhook's id, and stores it nowhere. For a new secret, delete the webhook and make another.

- **Published apps.** An app gets webhooks once it is published, at most 10, and one for each address and role. In an app without roles, a webhook has no role.
- **Public HTTPS only.** The address starts with `https://`, holds no user name or password, and its host is at a public address, never a private, loopback, link-local or reserved one. Cliquet checks it when the webhook is made and again before each call, then connects to the address it checked, and follows no redirect. A runner that serves plain HTTP needs TLS in front of it, as [Wake a Hermes agent](#wake-a-hermes-agent) shows. A self-hosted server may allow private addresses, and plain HTTP, with [`CLIQUET_WEBHOOK_PRIVATE`](guides/self-hosting/settings.md#server).
- **Its last call.** `list_webhooks` and the **Webhooks** tab give each webhook's role, address, and how its last call went, such as `200`, `timeout` or `refused: private address`, with since when its calls fail. Never its secret.
- **Delete one.** Ask your assistant, which calls `delete_webhook`, or delete it on the **Webhooks** tab. Its runner is called no more. Deleting the app deletes its webhooks.

Your assistant makes or deletes a webhook only when you ask it to, as for a share or a token.

### The work that calls it

A role's work is what a runner of that role could take now, which no claim holds:

- an [inbox](#inbox) item waiting, of a kind the role handles, from the moment it is added;
- an [effect](#effects) waiting, failed or ambiguous, that the role may perform, such as one a person asked for from a screen;
- work a [claim](#claims) left unfinished when it ended, of a kind the role may claim.

Cliquet reads it from the app's files, as it reads [what needs you](#what-needs-you), so finding work runs none of the app's code.

### When Cliquet calls

Cliquet checks each app with a webhook every 15 seconds, and at once after an item is added or a change is kept.

- **New work.** A call goes out when work appears that wasn't there at the last check, including work a claim left when it ended.
- **Merged.** A webhook is called at most once a minute, and what appears meanwhile goes in the next call. Five requests within a minute make two calls at most: one for the first, and one for the rest.
- **Reminders.** Work still waiting is called about again 10 minutes after it was first seen, then after an hour, and no more.
- **Nothing waiting, no call.** A runner that waits costs nothing, model included.
- **After a restart** of the server, the work waiting counts as new once.

A call the runner doesn't answer with a `2xx` status has failed:

- **Tried again**, with the same delivery id, after 30 seconds, 2 minutes, 10 minutes and an hour, when it gets no answer within 10 seconds, can't connect, fails TLS or finds no host, or when the runner answers `408`, `429` or a `5xx`. A `Retry-After` header may make a wait longer, up to an hour.
- **Given up at once** on any other answer, a redirect or a `404` included, or when the address is refused.
- **One at a time.** While a call is tried again, no other goes out to that webhook. The next one counts what is new since.

A call given up is the webhook's last status, and the app's **Errors** tab tells you, at most once an hour for each webhook.

### A call is a signal

A call says which app and role have work, and how much, but never what it is. The runner then claims the work with its own [API token](#api-tokens), as any routine does.

So a runner never needs a call to get its work right. One that missed a call, because it was down, still finds its work with `cliquet.inbox()`, `cliquet.effects()` and `cliquet.needs_you()`. A routine that also runs on a slow schedule, such as once a day, picks up what a lost call missed.

Each call is a `POST` of a few hundred bytes of JSON:

```json
{
  "type": "cliquet.work",
  "app": "sam/meeting-rooms",
  "role": "admin",
  "waiting": 3,
  "new": 2,
  "sent_at": "2026-12-04T09:15:00+00:00",
  "text": "sam/meeting-rooms has 2 new items for admin"
}
```

| Field | What it holds |
| --- | --- |
| `type` | Always `cliquet.work` |
| `app` | The app, as its owner's login and its name |
| `role` | The role that has work, or `null` in an app without roles |
| `waiting` | How many items of work wait now |
| `new` | How many are new since the last call. `0` for a reminder |
| `sent_at` | When the call was made, in UTC |
| `text` | One line the runner can take as its prompt, as above. With nothing new, such as `sam/meeting-rooms still has 3 items waiting for admin`. In an app without roles, it names no role |

Each call is signed twice with the webhook's secret, so a runner checks whichever it knows:

| Header | What it holds |
| --- | --- |
| `webhook-id` | The delivery id, such as `msg_5d1e…`, new for each call and the same on its retries |
| `webhook-timestamp` | When this try was sent, in Unix seconds |
| `webhook-signature` | [Standard Webhooks](https://www.standardwebhooks.com/)' signature: `v1,` and the base64 HMAC-SHA256 of `<id>.<timestamp>.<body>`, keyed by the secret's base64 part after `whsec_`, decoded |
| `X-Webhook-Timestamp` | The same time, for Hermes |
| `X-Webhook-Signature-V2` | Hermes's generic signature: the hex HMAC-SHA256 of `<timestamp>.<body>`, keyed by the whole secret as text |
| `Content-Type` | `application/json` |

A runner refuses a call whose signature doesn't match, or whose timestamp is more than 5 minutes off, and runs only once for a delivery id. A Standard Webhooks library checks all three.

### Wake a Hermes agent

[Hermes](https://github.com/NousResearch/hermes-agent) takes webhooks on routes, each with its own secret and prompt, and runs an agent for each call. It serves them over plain HTTP, on port 8644, so put a reverse proxy with TLS in front of it, such as [Caddy](https://caddyserver.com/), which gets a certificate by itself. This sets up a route for the meeting rooms' admin, at `hermes.example.com`, a name that points at the Hermes server.

<div class="steps" markdown>

1. **Turn on Hermes's webhooks.** In `~/.hermes/config.yaml`, have them listen only on the server itself, and restart the gateway:

    ```yaml
    platforms:
      webhook:
        enabled: true
        extra:
          host: 127.0.0.1
          port: 8644
    ```

2. **Put Caddy in front.** In Caddy's `Caddyfile`, send `hermes.example.com` to Hermes, then reload Caddy:

    ```text
    hermes.example.com {
        reverse_proxy 127.0.0.1:8644
    }
    ```

    Each route is then at `https://hermes.example.com/webhooks/<route>`.

3. **Make the webhook.** Ask your assistant: "Call https://hermes.example.com/webhooks/rooms-admin when the meeting rooms have work for admin." Copy the secret it shows.

    If work already waits, Cliquet calls at once, before the route exists. Hermes answers `404`, and the **Errors** tab says the call was given up. The next new work, or the reminder 10 minutes later, calls again.

4. **Make the route.** On the Hermes server, give the route the same name and the secret:

    ```bash
    hermes webhook subscribe rooms-admin \
      --secret 'whsec_…' \
      --events cliquet.work \
      --prompt "{text}. Handle the requests waiting in the meeting rooms' inbox." \
      --description "Cliquet: the meeting rooms' admin work"
    ```

    The route is live at once. It checks the calls' Standard Webhooks signature, and its prompt starts with the call's `text`.

5. **Give the agent the app.** The agent reaches the meeting rooms at the app's own URL, with an [API token](#api-tokens) limited to the app, as `admin`. Hermes gives a webhook's run few tools by default: check in [Hermes's webhook docs](https://github.com/NousResearch/hermes-agent/blob/main/website/docs/user-guide/messaging/webhooks.md) that the route's run reaches the app.

</div>

Add an item to the inbox: within seconds, Hermes's log shows the call, and `list_webhooks` gives its last status, `200`. Hermes answers `404` both for a route it doesn't have and for a signature that doesn't match: check the route's name and its secret. Hermes keeps each delivery id for an hour, so a call tried again after it went through runs no second agent.

## API tokens

An *API token* is a secret key that lets an agent act as you without signing in. You make one only once your email is verified, as [Verify your email](index.md#verify-your-email) says. Use one for:

- an assistant that can't sign in in a browser;
- a *routine*: an agent that runs on its own, such as a scheduled task or a script, with nobody there to sign in.

When your assistant can sign in, prefer signing in.

### Token scope

Each token works in one of two places, never both:

| Scope | Where it works | What it reaches |
| --- | --- | --- |
| **Everywhere** | Your MCP server URL, `https://app.cliquet.dev/me/mcp` | Every app you may use, as when you sign in |
| **Limited to some apps** | Each app's own URL, such as `https://app.cliquet.dev/apps/sam/meeting-rooms/mcp` | Each of those apps, with the role you chose in it |

A limited token suits a routine: it reaches only the apps it needs, with the smallest role that does the job. At an app's own URL, the routine sees that app's functions and screens directly, with no app to open first.

### Make a token

<div class="steps" markdown>

1. **Open the API tokens tab.**

    In the console, click **Settings** in the menu, then **API tokens**. For one of your apps, you can also click **Make a token for** the app on its **Overview** tab.

2. **Name it after where it goes.**

    Under **Make a token**, enter a **Name**, such as "Team planning". The app's history shows this name next to every change made with the token.

3. **Choose where it works.**

    Under **Where it works**, choose your role in each app the token is for, such as **As member**, and leave the others on **Not this app**. Or tick **Everywhere, through your own endpoint**.

4. **Choose when it expires.**

    Under **Expires after**, keep **90 days**, or choose 7, 30 or 365 days. **Never** makes a token that works until you revoke it.

5. **Click Make a token, and copy it.**

    The page shows the token once, with the URL where it works. Cliquet keeps only a fingerprint of it, and can't show it again.

</div>

![The API tokens tab of Settings: the form to make a token, and a token named Team planning, limited to the meeting rooms as a member](assets/screens/console-tokens-light.webp#only-light){ .cq-shot }
![The API tokens tab of Settings: the form to make a token, and a token named Team planning, limited to the meeting rooms as a member](assets/screens/console-tokens-dark.webp#only-dark){ .cq-shot }

A limited token can only be made for a published app, with a role you hold in it. In your own apps, you hold every role.

Each token also has an id, such as `tok_5e0c9a41b27d83f6`, shown under its name in **Your tokens**. The apps it reaches see this id. So an app can tell your agents apart, such as which one recorded a booking. A token you revoke and make again gets a new id.

!!! warning "Keep tokens secret"
    Anyone who has a token can act as you wherever it works. Keep tokens out of conversations and shared files, and store them in the routine's secrets.

### Use a token

The agent sends the token with every request, in the `Authorization` header:

```http
Authorization: Bearer cliquet_…
```

A client that reads its servers from a JSON file, as Claude Code can, takes the app's URL and the header:

```json
{
  "mcpServers": {
    "meeting-rooms": {
      "type": "http",
      "url": "https://app.cliquet.dev/apps/sam/meeting-rooms/mcp",
      "headers": { "Authorization": "Bearer cliquet_…" }
    }
  }
}
```

### When the app is published again

A routine at an app's URL usually keeps a session open between its requests. Publishing the app again ends that session, so the routine gets the new version's tools:

- Its next request doesn't run. Cliquet answers that the app was published again, and that the routine must connect again.
- The routine connects again, and lists the new version's tools.
- Nothing it sent is half-done. A call already running at the publish may lose its answer, but its change is kept whole or not at all. Send a change again with the same [`request_id`](guides/mcp-tools.md#added-arguments), so it isn't made twice.

A session also ends after 30 minutes without a request. The routine is then told that its session ended, and connects again the same way. A client on MCP's newest version, 2026-07-28, opens no session: its next request gets the new tools, with nothing to do.

### Expired tokens

A token stops working when it expires. An agent that sends it then gets a refusal with the date it expired, and a link to the **API tokens** tab. Make a new token there, and give it to the agent.

Under **Your tokens**, each token shows when it expires, or that it never does. **Expires soon** marks one that expires within 7 days, and **Expired** one that already has. An expired token stays in the list, and keeps its name, until you revoke it. When an agent uses an expired token limited to one of your apps, the app's **Errors** tab says so, once an hour.

Tokens made before tokens could expire never expire.

### Revoke a token

On the **API tokens** tab, under **Your tokens**, click **Revoke** next to the token, and confirm. Anything using it stops at once. The tokens made with it go too: the list shows **Made by** and its name under each of them. Your other tokens keep working.

The same list shows when each token was made and last used. A limited token also stops working in an app when you lose your role there.

### Let your assistant make one

If your account can build apps, your assistant can make a limited token for you, such as for a routine it sets up. Ask it, and it calls `create_token` with a name, a role in each app, and how many days the token works: 7, 30, 90 or 365, 90 if it doesn't say. In Claude and other assistants that can show a panel, one opens in the conversation with the token's name and apps: click **Create**, then **Copy**. In any other, it gives you a link to the **API tokens** page with the form filled in: check it, click **Make a token**, and copy the token. Either way, your assistant never sees it.

An agent connected with a token for everywhere gets the new token in its answer instead. The new token shows **Made by** and that token's name, and goes when you revoke that token. It never outlives that token either: it expires when that token does, at the latest.

Your assistant also lists your tokens, and revokes one when you ask. It never makes a token for everywhere, or one that never expires: make those on the **API tokens** tab.

## Troubleshooting

The URL is refused
:   Check that it is exactly `https://app.cliquet.dev/me/mcp`.

Your assistant asks you to choose a login
:   You have no login yet. Tell your assistant the one you want, or keep its suggestion. You can't change it later.

Your assistant says your email isn't verified
:   Open the link Auth0 sent you, then sign in again at [app.cliquet.dev](https://app.cliquet.dev), as [Verify your email](index.md#verify-your-email) says. If you lost the email, the console sends a new one. Signing in on the web also helps when Cliquet can't read your email from your assistant's sign-in.

Your assistant can't build apps
:   If **New app** isn't in the console's menu, your account can't build apps. On the hosted service, every account can.

A new version's tools don't show
:   Ask your assistant to open the app again: opening an app gives its current tools.
