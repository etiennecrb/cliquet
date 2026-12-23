---
icon: lucide/laptop
description: "Run Cliquet on your own machine with one command, which connects your coding agent and starts a server."
---

# Run it on your machine

One command connects a coding agent on your machine, such as Claude Code, Codex, Gemini CLI, Hermes, opencode or pi, to Cliquet. The agent then starts a Cliquet server there, with no Docker and no sign-in provider, and builds and uses apps on it.

!!! warning "Dev preview"
    This server is for trying Cliquet, not for production. It runs app code with the local executor: as you, with your files and network, in no sandbox. Run only apps you build yourself. For a server that runs app code in a sandbox, use [Docker Compose](compose.md).

## Requirements

- **macOS or Linux.** Windows isn't supported.
- **[uv](https://docs.astral.sh/uv/)**, which installs the server and the Python it needs, and builds each app's environment.
- **git**, which uv uses to get the server from its repository.
- **Chrome or Chromium**, for the screenshots of an app's screens. The server finds Google Chrome, Chromium and Microsoft Edge where they are usually installed. To use another, set `CLIQUET_CHROME` to the browser's program before the server starts.

Only agents on your machine reach the server. Assistants in the cloud, such as claude.ai, ChatGPT or an app on your phone, can't: use [the hosted service](../../index.md) or a [public server](index.md) for them.

## Connect your agent

<div class="steps" markdown>

1. **Add Cliquet to your agent**, with its command in a terminal:

    === "Claude Code"

        ```bash
        claude mcp add cliquet -- uvx --refresh --from "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server" cliquet-server mcp
        ```

    === "Codex"

        ```bash
        codex mcp add cliquet -- uvx --refresh --from "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server" cliquet-server mcp
        ```

    === "Gemini CLI"

        ```bash
        gemini mcp add -s user cliquet uvx -- --refresh --from "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server" cliquet-server mcp
        ```

    === "Hermes"

        ```bash
        hermes mcp add cliquet --command uvx --args --refresh --from "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server" cliquet-server mcp
        ```

    === "opencode"

        ```bash
        opencode mcp add cliquet --global -- uvx --refresh --from "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server" cliquet-server mcp
        ```

    === "pi"

        ```bash
        pi mcp add cliquet -- uvx --refresh --from "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server" cliquet-server mcp
        ```

2. **Start your agent.** It runs `cliquet-server mcp`, which starts the server in the background when none runs. The first time takes a minute or two, while uv gets the server. Each later start takes a few seconds more, while uv checks for a newer one.

3. **Open the console.** The server opens `http://127.0.0.1:8800/` in your browser once it answers, on macOS and on a Linux desktop. You're signed in with your user name as your login, such as `sam`.

4. **Ask your agent for an app**, as [Create and publish](../../create-and-publish.md) shows. Your login may build, so your agent gets the builder's tools too.

</div>

If your agent says Cliquet didn't start in time, the first download took longer than it waits. Reconnect it, with `/mcp` in Claude Code, or start your agent again. To avoid the wait, run this once before you start your agent:

```bash
uvx --from "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server" cliquet-server --version
```

The server signs in every agent on your machine as you, and keeps running when your agent stops. Each agent you connect uses the same server. The console's **Assistants** tab, in **Settings**, shows Claude Code's and Codex's commands too. An agent that takes a remote MCP server can also connect to `http://127.0.0.1:8800/me/mcp` directly, with any bearer token. Under the development login, the server takes any token that isn't a Cliquet token. It answers only requests for `127.0.0.1` or `localhost`, so a website can't reach it through your browser.

## Run the server yourself

To see what the server says as it runs, start it in a terminal before your agent:

```bash
uvx --from "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server" cliquet-server start
```

It opens the console, says where it is and where its data is, and how to connect each agent:

```text
Cliquet starts at http://127.0.0.1:8800/, where you're signed in as sam.
Dev preview, not for production: the local executor runs app code as you, with your files and network. Docker Compose runs it in a sandbox: https://cliquet.dev/docs/guides/self-hosting/compose/
Data: /home/sam/.local/share/cliquet

To connect Claude Code, run:
  claude mcp add cliquet -- uvx --refresh --from "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server" cliquet-server mcp
To connect Codex, run:
  codex mcp add cliquet -- uvx --refresh --from "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server" cliquet-server mcp

Press Ctrl+C to stop.
```

It runs until you press Ctrl+C in its terminal. Your agent's command then uses this server, and starts none.

## Stop the server

To stop the server that your agent started, or one that runs in another terminal:

```bash
uvx --from "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server" cliquet-server stop
```

It says so when no server runs. It stops only a server that `start` runs with the same data folder, whether you or your agent started it. Your agent starts it again the next time it uses Cliquet, without opening the console.

## Options

- **`--port`** uses another port, such as `--port 8900` when 8800 is in use. Pass the same port to `mcp`, `start` and `stop`. The commands that `start` prints and the console shows follow it.
- **`--no-browser`**, given to `mcp` or `start`, doesn't open the console.
- **Settings.** A `CLIQUET_` environment variable from [Settings](settings.md) wins over the server's own choices. For example, `CLIQUET_DEV_LOGIN=sam` sets your login, which you need when your user name can't be one, such as `root`. The server that `mcp` starts gets your agent's environment: add a variable to the agent's command with `--env`, such as `claude mcp add cliquet --env CLIQUET_DEV_LOGIN=sam -- …`. With no web sign-in, such as with `CLIQUET_AUTH=none`, `start` opens no console and says how the server is used instead. `mcp` signs in under the development login, so it works only with it.

## Where the data lives

The server keeps its database and each app's repository in one folder, which `start` prints as it starts:

| System | Folder |
| --- | --- |
| macOS | `~/Library/Application Support/cliquet` |
| Linux | `~/.local/share/cliquet`, or `cliquet` in `$XDG_DATA_HOME` when it is set |

`CLIQUET_DATA_DIR` names another folder. The same folder holds `server.log`, with what a server your agent started says, and `server.pid`, which tells `stop` which server runs. Once `server.log` is over 1 MB, the next server your agent starts renames it `server.log.1`, in place of an older one, and starts a new log. To start over, stop the server and delete the folder.

## Get a newer version

The command that connects your agent passes `--refresh`, so uv gets the newest server from its repository each time your agent starts.

To use a newer server, reconnect your agent, with `/mcp` in Claude Code, or start Codex again. When the server that runs is older and an agent started it, your agent stops it and starts its own in its place. Other agents lose the call they were making on the old server, if any, and use the new one from their next call. An agent never replaces a newer server: it uses it as it is.

A server you started yourself with `start` keeps running: stop it with Ctrl+C in its terminal, then start the newest one with `--refresh`:

```bash
uvx --refresh --from "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server" cliquet-server start
```

Until you stop it, your agent uses it, and warns in its MCP logs that the server is older. It warns the same way when it can't stop a server: stop it as [Stop the server](#stop-the-server) shows, then reconnect your agent.

If you added Cliquet to your agent without `--refresh`, add it again. Remove it first, such as with `claude mcp remove cliquet`, then add it as [Connect your agent](#connect-your-agent) shows. Then stop the server once, as [Stop the server](#stop-the-server) shows, and reconnect each agent right away. An agent you haven't reconnected starts the older server again at its next call.

To see which build a server runs, open `http://127.0.0.1:8800/healthz`: `build` names the commit uv got it from. `cliquet-server --version` names the build too.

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
