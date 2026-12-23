---
icon: lucide/plug
description: "Connect Claude, ChatGPT, Gemini or any MCP client to Cliquet, send programs to your apps, and give routines an API token."
---

# Connect your agents

Connect your AI assistant to Cliquet once, with one MCP server URL, and it can use every app you have. Agents that run on their own, such as a nightly import, use an API token instead, and [Run agents on their own](run-agents.md) shows how an app keeps track of their work.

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

=== "Gemini"

    Cliquet is a custom app in Gemini. You add it in the Gemini web app, and then it works in the Gemini app on your phone too.

    <div class="steps" markdown>

    1. **Open Connected Apps.**

        On your computer, go to gemini.google.com. At the bottom, click **Settings**, then **Connected Apps**.

    2. **Add the app.**

        Under **Custom apps**, click **Add a custom app**, enter `https://app.cliquet.dev/me/mcp`, and click **Next**.

    3. **Sign in.**

        Sign in to Cliquet when Gemini asks.

    4. **Use it in a conversation.**

        Type **@** and choose cliquet.dev to make sure Gemini uses it.

    </div>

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
    The server uses MCP's Streamable HTTP transport. Sign-in is OAuth, through the server's sign-in provider, Clerk on app.cliquet.dev, which registers each client by itself: the client must support dynamic client registration, or a client ID metadata document.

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

    A panel opens in the conversation. Choose the file and press **Upload**. If your assistant shows no panel, it gives you a link instead: open it, sign in, and upload the file there. A server with no web sign-in has no such page: upload the file from an assistant that shows the panel.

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

## API tokens

An *API token* is a secret key that lets an agent act as you without signing in. You make one only once your email is verified, as [Verify your email](index.md#verify-your-email) says. Use one for:

- an assistant that can't sign in in a browser;
- a *routine*: an agent that runs on its own, such as a scheduled task or a script, with nobody there to sign in.

When your assistant can sign in, prefer signing in.

### Token scope

Each token has one scope, which says where it works and what it reaches:

| Scope | Where it works | What it reaches |
| --- | --- | --- |
| **Everywhere** | Your MCP server URL, `https://app.cliquet.dev/me/mcp` | Every app you may use, as when you sign in |
| **Limited to some apps** | Each app's own URL, such as `https://app.cliquet.dev/apps/sam/meeting-rooms/mcp` | Each of those apps, with the role you chose in it |
| **Limited to a group** | Your MCP server URL only | The apps shared with one of your groups, with the roles the group gives |

A token limited to some apps suits a routine: it reaches only the apps it needs, with the smallest role that does the job. At an app's own URL, the routine sees that app's functions and screens directly, with no app to open first.

### Tokens limited to a group

A token limited to a group suits an assistant in a conversation the whole group reads, such as a family chat. It acts as you, but reaches only what the group shares, so none of your other apps comes up there.

- **It works only at your MCP server URL.** An app's own URL refuses it.
- **It reaches the group's apps.** In each app shared with the group, it holds the roles the group gives, and `list_apps` lists only those apps.
- **It is never an app's owner,** even in your own app. An action only the owner may take refuses it, as it refuses a member.
- **It uses apps, and nothing else.** It lists, describes and shows the group's apps, and runs programs over them. It doesn't accept, decline or leave shares and groups, make, list or revoke tokens, manage webhooks or delete an app: each of those tools refuses it, and says what the token is for.
- **It goes with your place in the group.** When you leave the group, or are removed from it, the token is revoked.

If your account can build apps, the token also builds for the group:

- An app it starts with `build_app` is yours, made for the group. `list_apps` lists it with the group's apps.
- It changes only the apps it started for the group. An app of yours that the group has but that you made elsewhere, it only uses, with the group's roles: change it from a private conversation. Your other apps read as missing to every builder tool, and another member's app stays theirs to build.
- Publishing doesn't share the app with the group: share it once it is published. Until then, the token can't use it, and `list_apps` and `builder.overview()` say the group doesn't have it yet.
- It shares the apps it started with the group, and takes them back, with `share_app` and `revoke_share`, when you ask. It never shares with an email, a member or another group.
- A preview runs on a copy of the app's live data as you, its owner, see it, so the conversation may see more than the group's roles show.

To make one, choose the group on the **API tokens** tab, as [Make a token](#make-a-token) says, or ask an assistant connected with a sign-in or a token for everywhere, such as "Make a token for the family chat, limited to the family group". It calls `create_token` with the group, which must be one you accepted. Signed in, you make the token yourself, in a panel in the conversation or from the link it gives, as for any token.

### Make a token

<div class="steps" markdown>

1. **Open the API tokens tab.**

    In the console, click **Settings** in the menu, then **API tokens**. For one of your apps, you can also click **Make a token for** the app on its **Overview** tab.

2. **Name it after where it goes.**

    Under **Make a token**, enter a **Name**, such as "Team planning". The app's history shows this name next to every change made with the token.

3. **Choose where it works.**

    Under **Where it works**, choose your role in each app the token is for, such as **As member**, and leave the others on **Not this app**. Or choose one of your groups, for a [token limited to it](#tokens-limited-to-a-group). Or tick **Everywhere, through your own endpoint**.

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
- Nothing it sent is half-done. A call already running at the publish may lose its answer, or read that the app was published again and nothing was changed, but its change is kept whole or not at all. Send a change again with the same [`request_id`](guides/mcp-tools.md#added-arguments), so it isn't made twice.

A session also ends after 30 minutes without a request. The routine is then told that its session ended, and connects again the same way. A client on MCP's newest version, 2026-07-28, opens no session: its next request gets the new tools, with nothing to do.

### Expired tokens

A token stops working when it expires. An agent that sends it then gets a refusal with the date it expired, and a link to the **API tokens** tab. Make a new token there, and give it to the agent. A server with no web sign-in has no such tab: its refusal says whom to ask for another token instead.

Under **Your tokens**, each token shows when it expires, or that it never does. **Expires soon** marks one that expires within 7 days, and **Expired** one that already has. An expired token stays in the list, and keeps its name, until you revoke it. When an agent uses an expired token limited to one of your apps, the app's **Errors** tab says so, once an hour.

Tokens made before tokens could expire never expire.

### Revoke a token

On the **API tokens** tab, under **Your tokens**, click **Revoke** next to the token, and confirm. Anything using it stops at once. The tokens made with it go too: the list shows **Made by** and its name under each of them. Your other tokens keep working.

The same list shows when each token was made and last used. A limited token also stops working in an app when you lose your role there.

### Let your assistant make one

If your account can build apps, your assistant can make a limited token for you, such as for a routine it sets up. Ask it, and it calls `create_token` with a name, a role in each app or one of your groups, and how many days the token works: 7, 30, 90 or 365, 90 if it doesn't say. In Claude and other assistants that can show a panel, one opens in the conversation with the token's name and apps: click **Create**, then **Copy**. In any other, it gives you a link to the **API tokens** page with the form filled in: check it, click **Make a token**, and copy the token. Either way, your assistant never sees it.

An agent connected with a token for everywhere gets the new token in its answer instead. The new token shows **Made by** and that token's name, and goes when you revoke that token. It never outlives that token either: it expires when that token does, at the latest.

Your assistant also lists your tokens, and revokes one when you ask. It never makes a token for everywhere, or one that never expires: make those on the **API tokens** tab, or, on a server with no web sign-in, ask whoever gives you your tokens.

## Troubleshooting

The URL is refused
:   Check that it is exactly `https://app.cliquet.dev/me/mcp`.

Your assistant asks you to choose a login
:   You have no login yet. Tell your assistant the one you want, or keep its suggestion. You can't change it later.

Your assistant says your email isn't verified
:   Sign in again at [app.cliquet.dev](https://app.cliquet.dev), in a browser, as [Verify your email](index.md#verify-your-email) says: Cliquet reads your verified email there, when it can't read it from your assistant's sign-in.

Your assistant can't build apps
:   If **New app** isn't in the console's menu, your account can't build apps. On the hosted service, every account can.

A new version's tools don't show
:   Ask your assistant to open the app again: opening an app gives its current tools.
