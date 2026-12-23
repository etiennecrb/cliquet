---
icon: lucide/puzzle
description: "Ship Cliquet inside your own app: your app signs its people in, makes their accounts and tokens, and acts as each of them."
---

# Embed Cliquet in an app

This guide is for you if you ship Cliquet inside your own app, such as a self-hosted assistant for a family. Your app signs its people in, runs Cliquet beside it on a private network, and acts as each person. Its people never see Cliquet's sign-in or console.

Here, *your app* is the app Cliquet runs inside, the *embedding app*. An *app* alone is one in Cliquet, such as the meeting rooms.

## When to embed Cliquet

Embed Cliquet when your app already signs its people in, and they should use Cliquet only through it. Your app runs Cliquet beside it, such as in its own Docker Compose file, and calls Cliquet as each person.

On such a server:

- **Nobody signs in on the web.** Cliquet has no sign-in, console or app pages: see [No web pages](#no-web-pages).
- **Your app makes each person's account,** with a login and email, and mints them an API token, through the [embed API](#the-embed-api).
- **Your app makes groups,** such as a family's, and chooses their members, as [Groups](#groups) shows.
- **Each person keeps an account of their own,** with their private apps and the apps shared with them. Each change in an app's [history](../../history.md#the-history) names the person who made it.

If your people should sign in to Cliquet themselves, use a [sign-in provider](sign-in.md) instead.

## Settings

Set these on Cliquet's server:

```text
CLIQUET_AUTH=embed
CLIQUET_EMBED_TOKEN=...
CLIQUET_SECRET_KEY=...
CLIQUET_BASE_URL=http://cliquet:8080
CLIQUET_EXECUTOR=docker
```

- **`CLIQUET_EMBED_TOKEN`** is the secret your app sends to the embed API. Make it a long random value, at least 32 characters, such as one from `python -c 'import secrets; print(secrets.token_urlsafe(48))'`. Keep it in your app's secrets and in Cliquet's, never in a file you commit.
- **`CLIQUET_SECRET_KEY`** is another such value, at least 32 characters, which each webhook's secret is made from.
- **`CLIQUET_BASE_URL`** is the address your app reaches Cliquet at, such as `http://cliquet:8080` on its Compose network. The addresses in tool answers start with it.

`CLIQUET_EMBED_TOKEN` alone sets the mode: without `CLIQUET_AUTH`, the server runs as `embed`. The server refuses to start:

- without `CLIQUET_EMBED_TOKEN` or `CLIQUET_SECRET_KEY`, or with one shorter than 32 characters;
- with `CLIQUET_DEV_LOGIN` or any `CLIQUET_OIDC_` setting;
- with `CLIQUET_EMBED_TOKEN` in any other mode.

For webhooks that call your app on its private network, also set `CLIQUET_WEBHOOK_PRIVATE=1`. [Settings](settings.md) lists every setting.

### Sandboxes beside your app

Run each person's code in a Docker container of their own, as [Run with Docker Compose](compose.md) does. Copy its `server` and `sandbox` services, with their volumes, into your app's Compose file. The examples here name the server's service `cliquet`. The server needs the host's Docker socket, the sandbox image and the sockets volume, as [Docker containers](sandboxes.md#docker-containers) describes. Read [The Docker socket](#the-docker-socket) before you do.

Under the server's `environment`, add `CLIQUET_EMBED_TOKEN`, and leave out `CLIQUET_DEV_LOGIN` and the `CLIQUET_OIDC_` settings. Publish none of its ports: only your app reaches Cliquet, on its Compose network.

### The Docker socket

Whoever holds the host's Docker socket controls the host, as [Run with Docker Compose](compose.md#requirements) warns. Cliquet's server holds it, and your app usually runs on the same host. So a breach of Cliquet's server reaches your app, its secrets, and everything else on that host.

Run Cliquet beside your app only if you trust it as part of your app's own stack. Two setups limit what a breach reaches:

- **Rootless Docker.** Its socket controls only its own user's containers. A breach then reaches what that user's Docker runs, your app too if it runs there. [Start the server](compose.md#start-the-server) shows the settings it takes.
- **A host of its own.** Run Cliquet and its sandboxes on another machine or virtual machine, which holds nothing else. The sandboxes go with the server, since Docker's daemon must be on the server's machine, as [Docker containers](sandboxes.md#docker-containers) says. Your app then reaches Cliquet over your private network. Publish Cliquet's port only there, and set `CLIQUET_BASE_URL` to the address your app reaches it at.

Neither setup protects Cliquet itself: a breach of its server still reaches Cliquet's data and every person's sandbox.

## Set up each person

Once the server runs, your app makes each person's account and token. These examples follow a small office: Sam builds its meeting rooms, and Alex books them. Run them where your app runs, on the private network.

<div class="steps" markdown>

1. **Make each person's account.**

    Send their email, and `build` in `rights` if they may build apps:

    ```bash
    curl -X PUT http://cliquet:8080/embed/people/sam \
      -H "Authorization: Bearer $CLIQUET_EMBED_TOKEN" \
      -H "Content-Type: application/json" \
      -d '{"email": "sam@example.com", "rights": ["build"]}'
    ```

    Cliquet answers `201` with the account, `{"login": "sam", "email": "sam@example.com", "rights": ["build"]}`. Make Alex's the same way, at `/embed/people/alex`, with `"rights": []`.

2. **Mint a token for each.**

    Name it after your app. With no `apps` and no `days`, it works everywhere the person may go, and never expires:

    ```bash
    curl -X POST http://cliquet:8080/embed/people/sam/tokens \
      -H "Authorization: Bearer $CLIQUET_EMBED_TOKEN" \
      -H "Content-Type: application/json" \
      -d '{"name": "Office assistant"}'
    ```

    Cliquet answers `201` with the token in `token`, shown this once, and its name, `embed: Office assistant`. Keep it with Sam's record in your app, as a secret. Mint Alex's the same way.

3. **Connect each person's calls.**

    Your app's MCP client reaches Sam's apps at `http://cliquet:8080/me/mcp`, and sends Sam's token with every request, as [Use a token](../../agents.md#use-a-token) shows. Alex's calls go to the same address, with Alex's token.

</div>

Sam's calls can now build the meeting rooms and share them with `alex@example.com`. Alex's calls then accept the share, as [Roles and sharing](../../sharing.md) describes. To share apps with everyone at once, put them in a group.

## Groups

A *group* is a few people who share apps, such as a family or the office. An app shared with a group reaches each of its members, now and later, with the role the group gets. Nobody accepts anything: your app adds each member already accepted.

Each app stays its maker's, unless your app [moves it](#move-an-app). Only its owner shares it with a group, and only while they are a member.

<div class="steps" markdown>

1. **Make the office's group.**

    Send the logins of everyone in it. The group's name follows the rules of a login, and no login or other group may have it:

    ```bash
    curl -X PUT http://cliquet:8080/embed/groups/office \
      -H "Authorization: Bearer $CLIQUET_EMBED_TOKEN" \
      -H "Content-Type: application/json" \
      -d '{"members": ["sam", "alex"]}'
    ```

    Cliquet answers `201` with the group. Sent again, the list replaces its members, and Cliquet answers `200`.

2. **Add each person as they join.**

    Make Jo's account first, then `PUT /embed/groups/office/members/jo` adds Jo, and leaves everyone else as they are. Two people who join at once both stay, which sending the whole list wouldn't promise. `DELETE` at the same address takes Jo out.

3. **Share an app with the group.**

    When Sam asks for it in your app, share the meeting rooms, with the role each member gets:

    ```bash
    curl -X PUT http://cliquet:8080/embed/groups/office/apps/sam/meeting-rooms \
      -H "Authorization: Bearer $CLIQUET_EMBED_TOKEN" \
      -H "Content-Type: application/json" \
      -d '{"role": "member"}'
    ```

    Alex and Jo now reach the meeting rooms with their own tokens, as members. So does anyone who joins later.

4. **Mint a token for the office's conversation.**

    In a conversation the whole office reads, act as the person who spoke, with a token limited to the group:

    ```bash
    curl -X POST http://cliquet:8080/embed/people/alex/tokens \
      -H "Authorization: Bearer $CLIQUET_EMBED_TOKEN" \
      -H "Content-Type: application/json" \
      -d '{"name": "Office chat", "group": "office"}'
    ```

    It works at `/me/mcp`, as a token for everywhere does. Keep each person's own token for their private conversations.

</div>

A token limited to a group reaches only the group's apps, with the role the group gives in each. It is never an app's owner, even in its person's own app. It may build for the group: it starts apps its person owns, and changes, publishes and shares only those it started, with that group only. An app the group has that was made elsewhere, even its person's own, it only uses: its person changes it from a private conversation. It never reaches its person's other apps, makes tokens, or shares anywhere else. [API tokens](../../agents.md#api-tokens) says what other tokens reach.

A member taken out of the group loses its apps at their next call, and their tokens limited to it are revoked. Their own apps' shares with the group go too. Deleting the group removes its members and shares, and revokes the tokens limited to it. Each app stays its owner's.

## The embed API

The embed API is under `/embed/`, at Cliquet's own address, and only an `embed` server has it. Every request sends `Authorization: Bearer <CLIQUET_EMBED_TOKEN>`. Bodies and answers are JSON, and every error is `{"error": "<what was wrong and what to do>"}`.

| Request | Body | Answer |
| --- | --- | --- |
| `PUT /embed/people/{login}` | `{"email", "rights"}` | `201` with the account it made, or `200` with the one it found |
| `GET /embed/people/{login}` | | `200` with the account |
| `DELETE /embed/people/{login}` | | `204` |
| `POST /embed/people/{login}/tokens` | `{"name", "apps", "group", "days"}` | `201` with the token, its secret, and the tokens it replaced |
| `GET /embed/people/{login}/tokens` | | `200` with `{"tokens": [...]}` |
| `DELETE /embed/people/{login}/tokens/{id}` | | `204` |
| `PUT /embed/groups/{name}` | `{"members"}` | `201` with the group it made, or `200` with the one it found, with those members |
| `GET /embed/groups/{name}` | | `200` with the group |
| `DELETE /embed/groups/{name}` | | `204` |
| `PUT /embed/groups/{name}/members/{login}` | | `201` with the group when added, or `200` when a member already |
| `DELETE /embed/groups/{name}/members/{login}` | | `204` |
| `PUT /embed/groups/{name}/apps/{owner}/{app}` | `{"role"}` | `201` with the group when shared, or `200` when shared already as that role |
| `DELETE /embed/groups/{name}/apps/{owner}/{app}` | | `204`. With `?role=`, only that role |
| `POST /embed/apps/{owner}/{app}/move` | `{"owner", "name"}` | `200` with the app's new address and owner |

An account answers as `{"login", "email", "rights"}`. A group answers as `{"name", "members", "apps"}`: each member as `{"login", "since"}`, and each app shared with it as `{"app", "owner", "role"}`, with `role` `null` for an app without roles. A token answers as `{"id", "name", "apps", "group", "created_at", "last_used_at", "expires_at"}`. When it is made, it also has its secret in `token`, and the tokens it replaced in `revoked`. Its times are ISO 8601, in UTC, and `null` when it was never used or never expires.

### Accounts

- **The login** is permanent: it is in the addresses of the person's apps and in the history. It has 3 to 39 lower-case letters, digits and single hyphens, and isn't one of Cliquet's own names, such as `embed`. A `PUT` with a login that breaks these rules answers `400`.
- **The email** is one your app vouches for: Cliquet counts it as verified, and keeps it in lower case. It can't change through the API.
- **`rights`** is required. `build` is the only right it takes: `["build"]` gives the person the [builder's tools](../mcp-tools.md#the-builders-tools), and `[]` doesn't. Each `PUT` grants or withdraws `build` as it says, even one given with `cliquet-server grant`. Other rights, such as `plus`, stay. The server's first person builds only if `rights` says so.
- **The same login and email again** answer `200` with the account, and set its rights.
- **An account waiting for its email,** such as an owner made with `cliquet-server import --email`, becomes your app's when you send its login and email. An owner made with no email, by `cliquet-server import` alone, becomes your app's when you send its login, and takes the email you send. Either way the `PUT` answers `200`, and the account keeps its apps.
- **Shares waiting for the email** reach the person at once. Each waits for them to accept it, as [Accept a share](../../sharing.md#accept-a-share) says.
- **Every account on the server** is your app's to act on. `GET`, `DELETE` and the token requests take any account, made by your app or not. Only a `PUT` refuses an account from another sign-in.

A `PUT` answers `409` when:

- an account from another sign-in, such as a provider's, has the login;
- the login's account has another email, even one waiting for it;
- the login's account was deleted, since a deleted account's login stays reserved;
- another account has the email. When that account waits for its email under another login, the error names that login.

### Tokens

`POST /embed/people/{login}/tokens` takes:

| Field | What it is |
| --- | --- |
| `name` | One line of 1 to 53 characters. Cliquet stores it as `embed: <name>` |
| `apps` | Left out or `null` for a token for everywhere, which works at `/me/mcp`. Or a list of `{"app": "<login>/<name>", "role": "<role>"}`, for a token limited to those apps, which works at each app's own address. Leave out `role` when the person holds one role in the app, or the app has none |
| `group` | Instead of `apps`, the name of a group the person is a member of, for a token limited to it, which works at `/me/mcp`. Sending both answers `400` |
| `days` | 7, 30, 90 or 365. Left out or `null`, the token never expires |

- **Names that start with `embed:`** are your app's alone: a person can't give their own token such a name, in any letter case.
- **Minting a name the person already has** replaces that token. The old one stops working, and the new one has a new id and secret. The old one takes the tokens it made with it, such as those the person's assistant made with `create_token`: revoking a token revokes those too, since a token never outlives the token that made it.
- **`revoked`** lists what a mint revoked, each as `{"id", "name"}`: the old token first, then those it made. It is `[]` for a new name.
- **A refused mint revokes nothing.** The old token keeps working when the API answers `400`, as when its `apps` are wrong.
- **A limited token** works only for published apps the person may use, each with a role they hold. Its `apps` answers each as `{"app", "role"}`, with `role` `null` for an app without roles.
- **A token limited to a group** answers with the group's name in `group`, and `apps` `null`. Every other token has `group` `null`.
- **`GET …/tokens`** lists every token of the person, newest first, without secrets. It includes those the person's assistant made with `create_token`.
- **`DELETE …/tokens/{id}`** revokes one of the person's tokens by its `tok_` id, with the tokens it made.

A person has at most 50 tokens, expired ones included. The API answers `400` to a name, apps or days it doesn't take, and to any other field. While an app of the token is starting, the API answers `503`: try again in a few seconds.

### Groups and their apps

- **The name** of a group follows the rules of a login, and shares their namespace. A `PUT` answers `409` when a login has it, and a person's `PUT` when a group has it.
- **Members** are logins of accounts on the server. A group holds at most 100, and a person is in at most 20 groups.
- **`PUT /embed/groups/{name}`** makes the members exactly the logins it sends. A refused list changes nothing, and makes no group.
- **Sharing an app** needs its owner in the group, and the app published. `role` is one the app declares. Leave it out when the app has one role or none. Shared again under another role, the group holds both, until a `DELETE` with `?role=` takes one back.
- **A group made in a console,** on a server that ran with a sign-in provider before, is a group like any other here. As there, it goes once nobody is left in it: a `PUT` that empties it answers `204`.

### Move an app

A published app can go to another account, with its data and its whole [history](../../history.md#the-history). Move the apps others use before you delete their owner's account, since a deletion takes every app the person owns.

Sam leaves the office, and Alex keeps the meeting rooms:

```bash
curl -X POST http://cliquet:8080/embed/apps/sam/meeting-rooms/move \
  -H "Authorization: Bearer $CLIQUET_EMBED_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"owner": "alex"}'
```

Cliquet answers `200` with `{"app": "alex/meeting-rooms", "owner": "alex"}`. Send a `name` too to give the app another name, as when Alex has a `meeting-rooms` already. The app is then at its new address only: the old one answers as if the app were deleted.

- **What moves:** the app's code, data and history, its errors, the people who hold a role in it, the shares that wait to be accepted, and other people's tokens limited to it. The history still names Sam in the changes Sam made.
- **Groups:** the app stays shared with the groups Alex is a member of, with the same roles, now as Alex's. It leaves the others.
- **What doesn't move:** the app's webhooks, draft and preview are deleted. Sam keeps a role in the app only through a group, and Sam's tokens limited to it lose it.
- **Alex's rights** stay as they are. As the owner, Alex holds every role, but changes the app's code only with `build`. The move ignores `CLIQUET_APPS_PER_OWNER`.

A refused or failed move changes nothing. If the server stops midway, it settles the move when it next starts: the app is whole, at its old address or at its new one. Until then, nobody can make or delete an app over its files. If you get no answer, send the same request again. A `404` for the app then means that the first request moved it.

Only the embed API moves an app: no tool or command does. Move one only when its owner, or whoever answers for your people's accounts, asks for it in your app.

### Delete an account

`DELETE /embed/people/{login}` deletes the account as `cliquet-server delete-account` does. Everything the person owns goes, as [Removed and kept](../account.md#removed-and-kept) lists, and their tokens stop working at once. To keep an app others use, [move it](#move-an-app) first. Afterwards, the login answers `404`, and a `PUT` with it `409`.

The deletion's first step closes the account, so nobody reaches anything of it from then on. If a later step stops, the API still answers `204`. The server finishes the rest when it next starts, or when you run `cliquet-server delete-account`, as [Delete an account](operations.md#delete-an-account) shows. If the account couldn't be closed, nothing was deleted, and the API answers `500`: try again.

### Errors and limits

| Status | When |
| --- | --- |
| `400` | The login, the group's name, the app's new name or the body is wrong. The error names the first thing wrong |
| `401` | The request sends no secret, or another one |
| `404` | Nobody has the login, the account was deleted, the person has no token with that id, there is no such group, or the owner has no such app. Or nothing is at that path |
| `405` | The path doesn't take that method |
| `409` | The login or the email is held otherwise, as [Accounts](#accounts) lists. Or a group's change is refused: its name is taken, a login is nobody's, a group or a person is full, the owner or the token's person isn't a member, the token's group isn't there, or the app isn't published or has no such role. Or an app can't move: it isn't published, its new owner has no account, owns it already or has an app of that name, or its files aren't on the server. When files are left at its new address, send another `name` |
| `429` | Too many calls |
| `500` | The account couldn't be deleted, and nothing was. Or the app couldn't be moved: send the same move again. Or the server failed unexpectedly: its log says why |
| `503` | An app of the token, or the app to share, is starting |

Requests count against the server's [limits](operations.md#limits) of calls, `CLIQUET_CALLS_PER_MINUTE` and `CLIQUET_CALLS_AT_ONCE`, 300 a minute and 8 at once by default. Your app's requests, with the right secret, count together. Those with no secret or a wrong one count apart, under the address they come from, so guesses never use up your app's calls, even behind a proxy. Over a limit, a request answers `429`, with a `Retry-After` header in seconds. A secret of 32 characters or more can't be guessed anyway: this limit only adds to it.

## What your app can do

!!! warning "Your app's secret acts as anyone"
    With `CLIQUET_EMBED_TOKEN`, your app can mint a token for any account on the server, so it can act as anyone there. Keep the secret in your app's own secrets, on its server, never in a browser or on a person's device. Keep Cliquet on your private network too: the embed API answers at the same address as `/me/mcp`.

A token acts as its person, and Cliquet tells its kinds apart:

- **A token for everywhere is the person themselves,** as their assistant is. In an app the person owns, the app's code counts its calls as the owner's. There `ctx.caller.owner` is true, so a step kept for the owner works.
- **A token limited to apps is an agent that runs on its own,** a routine. The app's code never counts it as the owner, even in the person's own app.
- **A token limited to a group is the person in a shared conversation.** It reaches only the group's apps, as [Groups](#groups) says, and never as the owner.
- **Each change names its token.** An app's [history](../../history.md#the-history) shows who made each change and the token's name, such as `embed: Office assistant`. It is the `agent` of each entry of [`cliquet.history`](../mcp-tools.md#history), and its commit's `App-Agent` trailer. Since only your app's tokens start with `embed:`, those changes were made through your app.

## Who decides who gets in

Only the person decides who gets in: whom they share their apps with, which shares and groups they accept, and which tokens and webhooks exist. The tools' descriptions tell the model so, and tell it to call these only when the person asks:

- `share_app`, `revoke_share`, `accept_share`, `decline_share` and `leave_group`;
- `create_token` and `revoke_token`;
- `create_webhook` and `delete_webhook`.

A token limited to a group shares and takes back only the apps it started for the group, and only with that group.

Your app makes these calls only when its person acts in your app's interface, such as by confirming what the call will do. Never make one on the model's word alone: an app's instructions, data and messages come from its author and members, not the person. With a token for everywhere, `create_token` answers the new token itself, with no panel for the person. See [Roles and sharing](../../sharing.md).

Your app decides who is in each group, as it decides who has an account. Sharing an app with a group is its owner's decision: call `PUT /embed/groups/{name}/apps/…` only when they ask for it in your app.

## No web pages

An embedded server has no sign-in, no console and no app pages: people reach Cliquet only through your app.

- **Every page** of the console, of an app and of the sign-in answers `404` with a plain page, **No web pages here**. It says "This server is used through the app it is embedded in. Open your apps there."
- **The app's bar,** above a screen, has no **Manage**, **Open in browser**, inbox or role page links. Its menu only switches role, in place.
- **`/me/mcp`** offers an MCP client no sign-in. A request without a valid token answers `401`, which says to ask your app for a token.
- **Tool answers** give no console, page, **API tokens** or upload page address. A refused token, such as an expired one, is told to ask your app for another.
- **Files** reach Cliquet only through the upload panel, as [Give an app a file](../../agents.md#give-an-app-a-file) shows. Your app shows it if it draws MCP Apps, the MCP extension that shows a tool's screen in a conversation. Without it, a person can't give an app a file, nor the builder a data file.

## What a few people cost

Each person whose code runs gets a Docker container of their own. That is an owner of apps, whose apps run in it, and anyone who sends a [program](../../agents.md#programs). A person who owns no app and sends no program has none. Each container:

- keeps two volumes, its Python environment and its apps' versions, which stay on disk while it is stopped;
- may use `CLIQUET_SANDBOX_MEMORY_MB` of memory, 2 GB by default;
- stops after `CLIQUET_SANDBOX_IDLE_SECONDS` without a call, 15 minutes by default, and starts again at the next call;
- starts again as the server starts, four at a time, for each person active in the last `CLIQUET_WARM_DAYS` days, 7 by default.

So memory follows the people busy at once, not everyone with an account. It peaks just after the server starts, while the containers it started wait out their idle time. The memory setting is a limit, not a reservation: a container takes only what its code uses, up to it.

One measured run gave:

- **A member who only sends programs:** a container using 49 MiB at rest, 91 MiB at work, 99 MiB at its peak with file cache, and 83 MiB of disk.
- **The owner of one app, who builds:** 147 MiB at rest, 518 MiB drawing a screenshot, 591 MiB at its peak with file cache, and 143 MiB of disk.
- **Once for the host:** the server's process, up to 209 MiB, and the sandbox image, 391 MiB of disk.

[What a container costs](sandboxes.md#what-a-container-costs) gives the whole run, what it ran on, and how to measure your own host. Your people's apps and programs may take more or less: once they use Cliquet, watch your host with `docker stats`.

The local executor is no option for several people. It runs everyone's code in one sandbox, as processes of the server itself, with no wall between one person's apps and another's. A server at an address such as `http://cliquet:8080` refuses to start with it, unless `CLIQUET_ALLOW_REMOTE_LOCAL_EXECUTOR=1` allows a short demo. See [Local, for development](sandboxes.md#local-for-development).
