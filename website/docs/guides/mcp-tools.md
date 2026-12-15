---
icon: lucide/wrench
description: "Reference of the MCP tools Cliquet gives agents, the built-in functions of every app, and the arguments Cliquet adds to a program."
---

# MCP tools

This reference lists the MCP tools an agent gets from Cliquet: the tools at your MCP server URL, the builder's tools and functions, the tools at an app's own URL, the built-in functions of every app, and the arguments Cliquet adds to a program. You never call them yourself, but they explain what your assistant can do.

An agent reads and changes an app's data with a [program](../agents.md#programs): a short Python program over the app's functions, such as `app.book(...)`, and Cliquet's own, such as `cliquet.history()`. It shows you the app's screens with a tool of their own.

## Tools at your MCP server URL

At `https://app.cliquet.dev/me/mcp`, an agent reaches every app you may use through these tools. It describes an app, then runs a program over the app's functions with `execute`, or shows you a screen with `show_app`.

| Tool | Arguments | What it does |
| --- | --- | --- |
| `list_apps` | | Lists your apps, with whether each is published and whether its draft has changes, the apps shared with you, with the [groups](../sharing.md#groups) each comes through, and the shares and group invitations waiting for you. For an app whose actions complete claimed work, or that has an [effect](../run-agents.md#effects) or an [inbox](../run-agents.md#inbox), it gives `needs_you`, the count of items that [need you](../run-agents.md#what-needs-you), effects and inbox items included |
| `describe_app` | `app`, `role` | Gives the app's instructions, written by its author, and for your role the app's functions, each with its arguments and what it answers, and its screens |
| `execute` | `app`, `code`, `role`, `read_only`, `request_id`, `remark`, `if_unchanged_since`, `transaction`, `claims` | Runs a short Python program over the app's functions, kept as one change. With `read_only`, it only reads. With `transaction`, its calls are made in that transaction instead. It answers the program's `result`, the `data_version` it left or read, and the `commit` it kept, if any |
| `show_app` | `app`, `view`, `role`, `arguments` | Shows one of the app's screens, its first when `view` is left out. Above it, the app's bar has a tab per screen, and a **…** menu with your roles, **Manage** for the owner, and **Open in browser**. A server with no web sign-in leaves out the last two. Its buttons work as on the app's page |
| `accept_share` | `app` or `group` | Accepts every role of an app shared with you, or a group you're invited to, whose apps then reach you. Agents call it only when you ask |
| `decline_share` | `app` or `group` | Declines every role of an app shared with you, or a group's invitation: it goes. Agents call it only when you ask |
| `leave_group` | `group` | Takes you out of a group: its apps no longer reach you through it, your apps are no longer shared with it, and your tokens limited to it are revoked. Agents call it only when you ask |
| `ask_for_app_file` | `app`, `action`, `role` | Lets you upload a file one of the app's actions takes, in the conversation or on its upload page, which a server with no web sign-in doesn't have. It answers the [reference](../agents.md#give-an-app-a-file) your agent passes to the action |

`app` names an app as `<login>/<name>`, or by its name alone when that is enough. `role` is needed only when you hold several roles in the app. `group` names a group by its name.

A [token limited to a group](../agents.md#tokens-limited-to-a-group) gets only `list_apps`, `describe_app`, `execute`, `show_app` and `ask_for_app_file`, and, if your account can build apps, `docs`, `build_app`, `preview_app`, `ask_for_data_file`, `share_app` and `revoke_share`. It builds and shares only the apps it started for the group: the group's other apps it only uses.

Until you have a login, the same URL also gives `choose_login`, which takes the `login` you chose. Your agent asks you first, and offers a free login. Every other tool waits for it, and `choose_login` goes once you have a login.

While your email isn't verified, a tool's answer also says, once a day, how many days you have left to [verify it](../index.md#verify-your-email).

## The builder's tools

If your account can build apps, the same URL also gives your agent the builder's tools. With them, it writes an app, tests it, tries it on a preview, and publishes it, without a terminal.

When you're given the right to build, or lose it, your assistant sees the builder's tools change the next time it lists its tools.

| Tool | What it does |
| --- | --- |
| `docs` | Reads the builder's guides, `start`, `app`, `tests`, `views`, `instructions`, `publishing`, `routines` and `charts`, and its example apps: a whole guide, one section by its heading, an example's files or one of them, or the parts that hold every word of a search |
| `build_app` | Writes the draft's files, then runs a short Python program over the [builder's functions](#the-builders-functions), such as `builder.check()` and `builder.test()`, and over the draft's own actions and queries, on the preview. One call can change a file, check the draft and run its tests |
| `preview_app` | Shows you a screen of the draft, on the preview: its first, unless your agent names one |
| `ask_for_data_file` | Lets you upload a data file to the draft, in the conversation or on the upload page, which a server with no web sign-in doesn't have |
| `delete_app` | Deletes an app and its data |
| `share_app` | Shares a published app, as one of its roles, with an email or with one of your groups. A token limited to a group shares only the apps it started for the group, with that group. Agents call it only when you ask |
| `revoke_share` | Takes an app back from a member, by login, or from a group, or cancels a share not yet accepted, by email: every role, or one. Agents call it only when you ask |
| `create_token` | Makes an [API token](../agents.md#api-tokens) limited to apps, for an agent that runs on its own, or to one of your groups, for 7, 30, 90 or 365 days: 90 by default. Signed in, you make it yourself, in a panel in the conversation or from the link it gives, and your assistant never sees it |
| `list_tokens` | Lists your API tokens: where each works, the group it is limited to, if any, when it was made, last used and expires, and which token made it |
| `revoke_token` | Revokes one of your API tokens, and the tokens it made, at once |
| `create_webhook` | Has one of your published apps call a runner's `https://` address when a role has work: a [webhook](../run-agents.md#webhooks). Its answer gives the webhook's id and the secret its calls are signed with, shown this once, and how to give it to Hermes. Agents call it only when you ask |
| `list_webhooks` | Lists an app's webhooks: each one's role, address, who made it and when, and how its last call went. Never a secret |
| `delete_webhook` | Deletes one of an app's webhooks, by its `wh_` id: its runner is called no more. Agents call it only when you ask |

### The builder's functions

A program sent with `build_app` calls these as `builder.check()`, the draft's own actions and queries as `app.book(...)`, and the draft's [built-in functions](#built-in-functions) as `cliquet.history()`.

| Function | What it does |
| --- | --- |
| `create()` | Starts a new app from a small template |
| `overview()` | Describes an app: where it is reached, its functions and views, rules, members, versions, latest changes and latest errors |
| `read_change(commit)` | Reads what one change did to the published app's data: each data file's diff, for the owner only |
| `read_error(error)` | Reads one error of the published app, with its traceback |
| `publish(remark)` | Makes the draft live, if every check passes. Your assistant calls it only once you agree to what `check()` says it changes |
| `delete()` | Deletes an app that was never published |
| `list_files()` | Lists the draft's files with their sizes, and the live data files |
| `read_file(path)` | Reads lines of a draft's file, or of a published app's data |
| `write_file(path, content)` | Creates or replaces a draft's file |
| `edit_file(path, old, new)` | Replaces exact text, or a range of lines, in a draft's file |
| `delete_file(path)` | Removes a file from the draft |
| `restore(version)` | Puts an earlier version's code in the draft, to try and publish |
| `discard()` | Throws away the draft's changes that aren't published |
| `check()` | Prepares the draft, checks its definition, data and screens, and says what publishing it would change |
| `test()` | Runs the draft's tests |
| `screenshot()` | Takes pictures of the draft's screens on the preview, at two widths, in the light or the dark theme |
| `click(view, steps)` | Clicks through a screen on the preview |
| `restart_preview()` | Runs the draft on a new copy of the current data |
| `stop_preview()` | Stops the preview, and throws its copy of the data away |
| `find_icons(text)` | Lists the icons an app or a screen may use |
| `find_classes(text)` | Lists the style classes a screen may use |

## Tools at an app's own URL

At an app's own URL, such as `https://app.cliquet.dev/apps/sam/meeting-rooms/mcp`, an agent connects with an [API token](../agents.md#api-tokens) limited to that app. There is no app to open first. It gets:

- `execute(code, read_only, request_id, remark, if_unchanged_since, transaction, claims)`, which runs a [program](../agents.md#programs) over the app's functions, as `execute` does at your MCP server URL. Its description gives the functions of the token's role. The program runs in the sandbox of the token's person, never in the app owner's.
- the app's screens for the token's role, as tools named after them, such as `week`. Above a screen, the app's bar has a tab per screen, and a **…** menu with **Manage** for the owner and **Open in browser**, unless the server has no web sign-in. It offers no other role: the token has one.
- `ask_for_file`, when one of the role's actions takes a file.

An app's screens never take these names: a screen may not be named `execute`, `ask_for_file` or `screen_call`.

### `ask_for_file`

```text
ask_for_file(action, argument)
```

Asks you for a file an action takes, so your agent never copies it. It answers a reference at once, and the link to a page where you upload the file. A server with no web sign-in has no such page, and refuses `ask_for_file` at an app's own URL: you upload the file in the panel of `ask_for_app_file`, at your MCP server URL. Your agent's program passes the reference as the action's file argument once the file is in. A reference works once, for you alone: a program that keeps nothing leaves it for the next one. It ends an hour after the file came, or an hour after it was asked for if no file came. A file is at most 5 MB. An [inbox](../run-agents.md#inbox) item's file needs no reference: a program passes it as `"inbox:<key>/<file name>"`, such as `"inbox:request:i-41/floor-plan.pdf"`.

| Argument | Description |
| --- | --- |
| `action` | The action that takes the file |
| `argument` | Optional. The action's file argument: an action has one at most |

At your MCP server URL, your agent calls it with `ask_for_app_file`, which shows the upload panel in the conversation.

## Built-in functions

Every app has the same built-in functions, which a program calls on `cliquet`, such as `cliquet.history()`. The app's own functions are on `app`, such as `app.book(...)`, so the two never clash: an app may have a query named `history` too.

A role that can change data gets every built-in function but those on claims, on what needs you, on effects and on the inbox. A role that only reads gets `history`, and `changes_since` if the app has queries.

The functions on claims come only with an app that declares a kind of claim, or an effect or a kind of item, each of which is one: see [Claims](../run-agents.md#claims). A role that a kind lists gets `take_claim`, `renew_claim` and `release_claim`, whether or not it can change data. The app's owner gets `release_claim`.

The functions on what needs you come only with an app whose actions complete a kind of claim, or that has an effect or an inbox: see [What needs you](../run-agents.md#what-needs-you). Every role gets `needs_you`, and the app's owner `dismiss`.

The functions on effects come only with an app that has an effect: see [Effects](../run-agents.md#effects). A role that may claim an effect gets `effect_done`, `effect_failed` and `effects`, and so does the app's owner.

The functions on the inbox come only with an app that declares a kind of item: see [Inbox](../run-agents.md#inbox). A role a kind lets add items gets `inbox_add`, and a role a kind lets handle them gets `inbox` and `inbox_item`, whether or not it can change data. The app's owner gets all three.

### `history`

```text
cliquet.history(limit, since)
```

Lists the latest changes to the data, newest first: your own, or everyone's for the owner. Each change gives its commit, when it was made, who made it, the role, the action, the files it changed, its remark, and `agent`, the name of the API token it was made with, if any. In an app that declares a kind of claim, it also gives `claim`: the ids of the claims the change was made under, if any. In an app whose actions complete claimed work, it gives `completed`: the keys the change [completed](../run-agents.md#what-needs-you), if any. A program's change lists each action it called. Inside a program kept as one change, its own calls are listed too, with ids that only a `cliquet.revert` in the same program can use. Once it ends, they become one change, whose id is the program's `commit`.

| Argument | Description |
| --- | --- |
| `limit` | How many changes to list, from 1 to 200. Default: 20 |
| `since` | Only the changes after this point: a version of the data, or an ISO 8601 time with its time zone, such as `2026-11-01T00:00:00+01:00`. A time may also list a change made shortly before it |

### `changes_since`

```text
cliquet.changes_since(query, arguments, since)
```

Says what changed in one of the app's answers since a point: it runs one query, with its arguments, on the data as it was then and as it is now. For a list, `added` holds the new items and `removed` the ones gone, so a changed item appears in both. Pass the answer's `now` as `since` the next time, and nothing is missed or told twice.

| Argument | Description |
| --- | --- |
| `query` | The name of one of the app's queries |
| `arguments` | The query's arguments |
| `since` | A version of the data, such as an earlier answer's `now`, or an ISO 8601 time with its time zone, such as `2026-11-01T00:00:00+01:00`. A time may also count a change made shortly before it |

### `revert`

```text
cliquet.revert(commit)
```

Undoes one change, and keeps the later ones: one of your own, or anyone's for the owner. The undo is checked against the rules, and kept as the program's change. It also undoes a publish's change to the data, but not the publish's code: to go back to an earlier version, [restore it](../history.md#restore-an-earlier-version) instead.

| Argument | Description |
| --- | --- |
| `commit` | The change to undo, from `history`: at least the first 7 characters of its commit |

### `begin_transaction`

```text
cliquet.begin_transaction()
```

Starts a transaction: a group of changes kept together, or not at all. It answers the transaction's id, such as `t-…`, and the `data_version` it began from. Pass that version as `since` to `changes_since` to see what the transaction changes. A program sent with the id as `transaction` makes its calls in the transaction.

### `transaction_calls`

```text
cliquet.transaction_calls(transaction)
```

Lists the calls made in an open transaction, oldest first, with the files each changed.

### `commit_transaction`

```text
cliquet.commit_transaction(transaction)
```

Keeps the transaction's changes, one commit per call, and answers the commits and the `data_version` they leave. In an app with effects, it also answers `effects`: those its calls asked for, each claimed for you then, as a program's answer lists them. If the data changed since the transaction began, nothing is kept. Called twice, it gives the same answer.

### `rollback_transaction`

```text
cliquet.rollback_transaction(transaction)
```

Drops the transaction: nothing in it is kept. Called again, it says the transaction was rolled back. A transaction is also dropped an hour after its last change, and when a new version of the app goes live.

Beginning, committing and rolling back a transaction act at once, outside the program's own change.

### `take_claim`

```text
cliquet.take_claim(keys, minutes)
```

Claims every key, or none: if another claim holds one, it raises `Refused`, which says until when. It answers the claim's id, such as `c-7f3a…`, as `claim`, its `keys`, and `until`, when it ends unless it is renewed. Taking a claim reads no data, so it doesn't check that the booking exists. Taken in a transaction, the claim ends with it. An [effect](../run-agents.md#effects)'s key is claimed alone, never in a transaction, and only while the effect is waiting or failed. An [inbox](../run-agents.md#inbox) item's key, such as `request:i-41`, is claimed only while the item waits.

| Argument | Description |
| --- | --- |
| `keys` | The keys to claim, at most 50, each a kind and a value, such as `booking:B-0007`, of the kinds your role may claim |
| `minutes` | Optional. How long the claim lasts, from now. Default: the kind's own length. At most the kind's longest |

### `renew_claim`

```text
cliquet.renew_claim(claim, minutes)
```

Makes a live claim you took, with the same token, end `minutes` from now. It answers as `take_claim` does, with the new `until`.

| Argument | Description |
| --- | --- |
| `claim` | The claim's id, from `take_claim` |
| `minutes` | Optional. As for `take_claim` |

### `release_claim`

```text
cliquet.release_claim(claim)
```

Ends a claim you took, with the same token, so another run may take its keys. It answers as `take_claim` does, with `until` the time it ended. A program kept as one change can't release a claim its change relies on: release it in a later program, once the change is kept. Nor can you release a claim the calls of your open transaction relied on: commit or roll back the transaction first. A claim on an effect released before its report leaves the effect ambiguous: report it with `effect_done` or `effect_failed` instead.

| Argument | Description |
| --- | --- |
| `claim` | The claim's id, from `take_claim`. The app's owner may release anyone's claim, by its id or by a key it holds, such as `booking:B-0007` |

Taking, renewing and releasing a claim act at once, outside the program's own change, and a claim outlives the program. A `read_only` program can't call them.

### `needs_you`

```text
cliquet.needs_you(limit)
```

Lists what needs you: the work claims dropped, the effects waiting, failed or ambiguous, and the inbox items nobody claimed that waited past their kind's wait, oldest first. The owner gets every item, and anyone else the items for their roles. It answers `items`, `more` and `not_kept`. Each item gives its `source`, `claim` for work a claim dropped, `effect` for an effect or `inbox` for an inbox item, its `key`, such as `booking:B-0012`, the `roles` it is for, `since`, when it was dropped, its effect's status began or its item was added, in the app's time zone, and `what`, one sentence on what to do, or an item's subject. `more` counts the items past `limit`. `not_kept` counts the work dropped once the app already kept 1,000 items, which isn't listed. Reading it runs none of the app's code.

| Argument | Description |
| --- | --- |
| `limit` | How many items to list, from 1 to 100. Default: 20 |

### `dismiss`

```text
cliquet.dismiss(key)
```

Takes a dropped item off the list, for work nothing can complete any more, such as a mistyped booking number, and clears the count of its kind's work not kept too. It answers whether there was either. An effect's item is hidden only until the effect's status changes, and an inbox item's until it is claimed or its status changes. Only the app's owner may. It acts at once, outside the program's own change: a program outside a transaction can't call it after changing data, nor change data after it. A `read_only` program can't call it.

| Argument | Description |
| --- | --- |
| `key` | The item's key, such as `booking:B-0012` |

### `effect_done`

```text
cliquet.effect_done(claim, key, result)
```

Reports an effect you performed, such as an email you sent, with its result. It marks the effect done, ends its claim, and answers the effect as `effects` lists it. A done effect is never claimed again. One another change completed while you held its claim stays done: your report ends the claim, and keeps your result. It acts at once, outside the program's own change: a program outside a transaction can't call it after changing data, nor change data after it. A `read_only` program can't call it.

| Argument | Description |
| --- | --- |
| `claim` | The claim the effect's change, or `take_claim`, gave you. Give it, or `key` |
| `key` | Only once the effect is ambiguous, its key, such as `email_organiser:B-0007`, when you checked what happened. Its roles and the owner may report it so |
| `result` | What was done, as plain JSON of at most 10 KB, such as the message's id |

### `effect_failed`

```text
cliquet.effect_failed(claim, key, reason)
```

Reports an effect that failed, with nothing sent, and why. It ends its claim, and anyone with the effect's roles may claim it again with `take_claim`, to perform it, without its change being made again. It answers, and acts, as `effect_done` does.

| Argument | Description |
| --- | --- |
| `claim` | As for `effect_done` |
| `key` | As for `effect_done` |
| `reason` | Why nothing went out: one printable line of at most 500 characters |

### `effects`

```text
cliquet.effects(status, limit)
```

Lists the effects you may see, newest first, those not done and the latest 100 done of each effect: every one for the owner, and for anyone else those of the effects their role may claim. Each gives its `effect`, `key`, `arguments`, `status`, `until` while it is claimed, `asked`, when it was asked for, and once reported, its `result` or `reason`. Reading it runs none of the app's code.

| Argument | Description |
| --- | --- |
| `status` | Optional. Only the effects in this status: `waiting`, `claimed`, `done`, `failed` or `ambiguous` |
| `limit` | How many effects to list, from 1 to 100. Default: 20 |

### `inbox_add`

```text
cliquet.inbox_add(kind, source, id, subject, text, fields, files)
```

Adds an item to the app's [inbox](../run-agents.md#inbox) as it arrived, once per kind, source and id. Adding it again adds nothing, and answers only its key and status, never its content. Nothing in the app decides whether it lands: only the limits refuse it. It answers the item's `key`, such as `request:i-41`, its `status`, whether it is `new`, and `handler`: for a new item of a kind with a handler, whether the handler's change was `kept`, its `commit`, or its `refusal`, else `null`. An item its handler refused or failed on waits for an agent, and its `refusal` says why. It acts at once, outside the program's own change: a program outside a transaction can't call it after changing data, nor change data after it. A `read_only` program can't call it.

| Argument | Description |
| --- | --- |
| `kind` | The kind of item, of those your role may add |
| `source` | Where it comes from, such as `frontdesk`: 1 to 200 printable characters |
| `id` | Its id there, such as an email's id: 1 to 200 printable characters |
| `subject` | Optional. Its subject, as it came |
| `text` | Optional. Its text, as it came. Its subject, text and fields hold at most 100 KB together |
| `fields` | Optional. Its other fields, as a JSON object |
| `files` | Optional. Its files, each name with its bytes in base64: at most 5 files, and 2.5 MB in all |

A kind holds at most 10,000 items waiting.

### `inbox`

```text
cliquet.inbox(kind, status, subject, limit)
```

Lists the items of the inbox you may handle: of every kind for the owner, and for anyone else of the kinds their role handles. Waiting and claimed items come the longest waiting first, and done items the latest done first, of the latest 100 of each kind. Each gives its `key`, `kind`, `source`, `id`, `subject`, its `files`' names, `added`, its `status`, and `refusal`, why its kind's handler refused it, if it did. Reading it runs none of the app's code.

| Argument | Description |
| --- | --- |
| `kind` | Optional. Only the items of this kind |
| `status` | `waiting`, nobody claims them, `claimed` or `done`. Default: `waiting` |
| `subject` | Optional. Only the items of this subject, exactly |
| `limit` | How many items to list, from 1 to 100. Default: 20 |

### `inbox_item`

```text
cliquet.inbox_item(key)
```

Reads one item whole, as `inbox` lists it, with its `text`, its `fields`, its `files`' names and sizes, and once done, `done_at` and the `commit` that completed it. A program passes one of its files to an action's file argument as `"inbox:<key>/<file name>"`, if its role handles the item's kind. Reading it runs none of the app's code.

| Argument | Description |
| --- | --- |
| `key` | The item's key, such as `request:i-41` |

## Added arguments

Cliquet adds these optional arguments to `execute`, at your MCP server URL and at an app's own. They don't change what the app does: Cliquet handles them before and after the program.

| Argument | Description |
| --- | --- |
| `remark` | Why the change is made, such as "asked for a room for the design review". One line of at most 200 characters, kept for good in the history: it should hold no names or private details |
| `request_id` | A unique id for the program. A program sent again with the same id, such as after a lost connection, isn't run twice: it answers the first one's commit. A program in a transaction takes none |
| `if_unchanged_since` | The version of the data the change depends on. If the data changed since, the program is refused without running |
| `transaction` | The transaction the program's calls belong to, for a role that can change data. A screen shown in a transaction takes it too, and keeps its own calls there |
| `claims` | In an app that declares a kind of claim: the ids of claims taken in earlier programs, such as `["c-7f3a…"]`. Every call of the program counts on them. Each must be a live claim you took, with the same token |

Within one program, calls count on the claims it took by themselves. A call on a key held by a claim the program neither took nor was given is refused. An action's own arguments are only those its author declared.

## Answers

A program's answer carries `data_version`: the version of the data it read or left, which is the id of a commit. An agent passes it back as `if_unchanged_since` when its next change depends on what it read. See [Changes made in the meantime](../history.md#changes-made-in-the-meantime).

A program sent again with the same `request_id` also answers `"replayed": true`. In an app that declares a kind of claim, it answers `claims` too: the claims it took, each with how it ended, if it did. In an app with effects, it answers `effects` too, as they are now.

In an app with effects, a program's answer also carries `effects`: those its calls asked for, each with its `effect`, `key`, `arguments`, `status`, and its `claim` and `until`. A `claim` means the effect is yours to perform, then report, before `until`. An effect asked for already is listed with no claim, as it is, and one the program also completes is listed done. In a transaction, effects are asked, and listed, at `commit_transaction`. An action's own tool, as a screen's button calls it, asks for an effect and leaves it `waiting`, with no claim, for an agent to claim with `take_claim`.
