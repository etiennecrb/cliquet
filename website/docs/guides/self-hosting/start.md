---
icon: lucide/laptop
description: "Try Cliquet on your own machine with one command, and connect Claude Code or Codex to it."
---

# Try it on your machine

One command starts a Cliquet server on your own machine, with no Docker and no sign-in provider. A coding agent on the same machine, such as Claude Code or Codex, then builds and uses apps there.

!!! warning "Dev preview"
    This server is for trying Cliquet, not for production. It runs app code with the local executor: as you, with your files and network, in no sandbox. Run only apps you build yourself. For a server that runs app code in a sandbox, use [Docker Compose](compose.md).

## Requirements

- **macOS or Linux.** Windows isn't supported.
- **[uv](https://docs.astral.sh/uv/)**, which installs the server and the Python it needs, and builds each app's environment.
- **git**, which uv uses to get the server from its repository.
- **Chrome or Chromium**, for the screenshots of an app's screens. The server finds Google Chrome, Chromium and Microsoft Edge where they are usually installed. To use another, set `CLIQUET_CHROME` to the browser's program before you start the server.

Only agents on your machine reach the server. Assistants in the cloud, such as claude.ai, ChatGPT or an app on your phone, can't: use [the hosted service](../../index.md) or a [public server](index.md) for them.

## Start the server

<div class="steps" markdown>

1. **Run the command** in a terminal. The first run takes a minute or two, while uv gets the server.

    ```bash
    uvx --from "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server" cliquet-server start
    ```

2. **Open the console.** The server opens `http://127.0.0.1:8800/` in your browser once it answers, on macOS and on a Linux desktop. You're signed in with your user name as your login, such as `sam`.

3. **Connect your coding agent**, with the command the server prints, as [Connect a coding agent](#connect-a-coding-agent) shows.

</div>

The server says where it is, where its data is, and how to connect each agent:

```text
Cliquet starts at http://127.0.0.1:8800/, where you're signed in as sam.
Dev preview, not for production: the local executor runs app code as you, with your files and network. Docker Compose runs it in a sandbox: https://cliquet.dev/docs/guides/self-hosting/compose/
Data: /home/sam/.local/share/cliquet

To connect Claude Code, run:
  claude mcp add --transport http cliquet-local http://127.0.0.1:8800/me/mcp --header "Authorization: Bearer dev"
To connect Codex, add these lines to ~/.codex/config.toml:
  [mcp_servers.cliquet-local]
  url = "http://127.0.0.1:8800/me/mcp"
  http_headers = { Authorization = "Bearer dev" }

Press Ctrl+C to stop.
```

It runs until you press Ctrl+C in its terminal.

### Options

- **`--port`** listens on another port, such as `--port 8900` when 8800 is in use. The address and the commands it prints follow it.
- **`--no-browser`** doesn't open the console.
- **Settings.** A `CLIQUET_` environment variable from [Settings](settings.md) wins over the command's own choices. For example, `CLIQUET_DEV_LOGIN=sam` sets your login, which you need when your user name can't be one, such as `root`.

## Connect a coding agent

The server signs in every agent on your machine as you. Under the development login, it takes any token that isn't a Cliquet token, so the `dev` in these commands is no secret. It answers only requests for `127.0.0.1` or `localhost`, so a website can't reach it through your browser.

=== "Claude Code"

    Run this command, then start Claude Code:

    ```bash
    claude mcp add --transport http cliquet-local http://127.0.0.1:8800/me/mcp \
      --header "Authorization: Bearer dev"
    ```

=== "Codex"

    Add these lines to `~/.codex/config.toml`, then start Codex:

    ```toml
    [mcp_servers.cliquet-local]
    url = "http://127.0.0.1:8800/me/mcp"
    http_headers = { Authorization = "Bearer dev" }
    ```

The console's **Assistants** tab, in **Settings**, shows the same commands. Then ask your agent for an app, as [Create and publish](../../create-and-publish.md) shows. Your login may build, so the address serves the builder's tools too.

## Where the data lives

The server keeps its database and each app's repository in one folder, which it prints as it starts:

| System | Folder |
| --- | --- |
| macOS | `~/Library/Application Support/cliquet` |
| Linux | `~/.local/share/cliquet`, or `cliquet` in `$XDG_DATA_HOME` when it is set |

`CLIQUET_DATA_DIR` names another folder. To start over, stop the server and delete the folder.

## Get a newer version

To be sure you run the newest version, add `--refresh`, which makes uv get the server from its repository again:

```bash
uvx --refresh --from "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server" cliquet-server start
```

Your data stays: the server brings its database up to date as it starts.

## Move an app to another server

Each app is a git repository, with its code, its data and its whole history. To move one to a server you run:

<div class="steps" markdown>

1. **Download the app.** In the console, open it, and under **Data**, click **Download the app**. [Download an app](../account.md#download-an-app) says what the zip holds.

2. **Unzip it.** It holds one folder, named after the app.

3. **Import the folder** on the other server's machine, with that server's settings, as the owner you choose:

    ```bash
    cliquet-server import meeting-rooms --owner <login> --email <email>
    ```

    The app goes live there with its code and data. Its history starts again from them, and the zip keeps the old one. `--email` is the email the owner signs in with, needed when the login has no account there yet.

</div>
