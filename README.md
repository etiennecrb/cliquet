# Cliquet

**Apps for you and your agents.** Describe a process, and your agent builds the app. Cliquet runs it, checks your rules on every change and keeps the history.

AI makes software cheap to build. Cliquet makes it practical to run: storage, permissions, agent access, rules and history come with it, so your agent only writes what is specific to your process. Your agents use the app over MCP, and you use its screens. Cliquet runs no model: keep the agents you already use.

A rule in a prompt or a skill is advice. A rule in the app is checked on every change, whichever agent or person makes it. Cliquet saves nothing of a change that breaks one, and says why, so the agent can fix it and try again. Each accepted change is a git commit, and you can undo it.

Think of it as git and CI/CD for everything your agents do that isn't code. Agents can work on code alone because nothing ships until the tests pass, and git can take any change back. Cliquet gives their other work the same.

Cliquet is open source. Run it on your own machine with one command and no account, or on a server for your team. [app.cliquet.dev](https://app.cliquet.dev) runs the same code, free within a monthly limit.

**[cliquet.dev](https://cliquet.dev)** · **[Docs](https://cliquet.dev/docs/)** · **[Self hosting](https://cliquet.dev/docs/guides/self-hosting/)** · **[Architecture](https://cliquet.dev/docs/guides/architecture/)**

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="website/docs/assets/screens/app-week-dark.webp">
  <img alt="A meeting rooms app's week: each room's bookings, day by day, and the week's totals" src="website/docs/assets/screens/app-week-light.webp">
</picture>

## How it works

- **One Python file for the domain model.** An app is `app.py`: its records, kept as CSV or JSON files, the actions that change them, the queries that read them, the screens people use, and its invariants, the rules every change must keep. Storage, history, sign-in, roles, sharing and the MCP server come with Cliquet.
- **Your AI builds it.** Connect Claude Code, Codex, Gemini CLI, Hermes, opencode, pi, Claude, ChatGPT or any MCP client, and say what you track and the rules it must follow. Cliquet's builder gives the agent one function for each step, to write the app, test it, look at its screens and publish it, all from a short program and with no shell. Nothing goes live until every rule has a test that shows it refuses what it should.
- **Each change is a transaction.** An agent sends a short program over the app's functions. It runs on a copy of the data, every invariant runs on the result, and the whole program is committed to the app's git repository, with who made it and why, or nothing is, and the refusal names the rule. Any commit can be reverted, and the revert is checked too. History, undo and export come from git.
- **People and agents share the app.** People use its screens in a browser, on a phone or inside their assistant, and agents call its functions over MCP. Each published app is also its own MCP server, at its own URL, for a token limited to that app and one role. People and agents each have a role, and the same rules hold for both.
- **Claims instead of locks.** A run claims the items it works on, for a set time: other runs and screens are refused them meanwhile, and work a claim leaves unfinished is listed as what needs you.
- **Side effects through an outbox.** An app declares the emails and messages it needs, and the commit that asks for one names it in an `App-Effect` trailer, so a retry or a crash never asks twice. The agent performs it with its own keys and reports back. What arrives waits in the app's inbox until an action handles it, and signed webhooks wake an agent's runner only when its role has work. Cliquet runs no model and holds no keys: agents run where they already do.
- **App code never runs in the server.** It runs in a sandbox with no network: a Fly Sprite, a small virtual machine apart from the server, or a Docker container for each owner on your own host. Each owner's code is walled off from the others', and the server checks everything a sandbox sends back.

## What an app looks like

A room booking app, cut down to one action, one rule and one query:

```python
# /// script
# requires-python = ">=3.14"
# dependencies = ["cliquet-sdk>=0.0.1,<0.1"]
# ///
"""The bookings of a small office's rooms."""

import json
from datetime import date, time
from pathlib import Path

from cliquet import ActionContext, App, BaseModel, InvariantContext, QueryContext

BOOKINGS = "bookings.json"
rooms = App("rooms", files=[BOOKINGS])


class Booking(BaseModel):
    room: str
    day: date
    start: time
    end: time
    by: str


def load() -> list[Booking]:
    path = Path(BOOKINGS)
    return [Booking(**b) for b in json.loads(path.read_text())] if path.exists() else []


@rooms.action
def book(ctx: ActionContext, room: str, day: date, start: time, end: time) -> None:
    """Book a room for a meeting."""
    booking = Booking(room=room, day=day, start=start, end=end, by=ctx.caller.id)
    rows = [b.model_dump(mode="json") for b in [*load(), booking]]
    Path(BOOKINGS).write_text(json.dumps(rows))


@rooms.invariant("A room is never booked twice at the same time")
def no_double_booking(ctx: InvariantContext) -> list[str]:
    bookings = load()
    return [
        f"{a.room} is already booked on {a.day} from {a.start} to {a.end}"
        for i, a in enumerate(bookings)
        for b in bookings[i + 1 :]
        if a.room == b.room and a.day == b.day and a.start < b.end and b.start < a.end
    ]


@rooms.query
def bookings_on(ctx: QueryContext, day: date) -> list[Booking]:
    """The bookings of one day."""
    return [b for b in load() if b.day == day]
```

An agent calls `book` over MCP, or a person from the app's screen once it has one. A booking that overlaps another is refused with the invariant's words, whoever made it, and nothing is written. The [examples](packages/server/src/cliquet_server/builder/examples/) are whole apps, with their screens and tests: a meeting rooms plan, an environment register and a household ledger.

## Get started

**On your own machine,** with [uv](https://docs.astral.sh/uv/) and git, on macOS or Linux, one command connects your coding agent:

```bash
# Claude Code
claude mcp add cliquet -- uvx --refresh --from "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server" cliquet-server mcp
# Codex
codex mcp add cliquet -- uvx --refresh --from "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server" cliquet-server mcp
# Gemini CLI
gemini mcp add -s user cliquet uvx -- --refresh --from "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server" cliquet-server mcp
# Hermes
hermes mcp add cliquet --command uvx --args --refresh --from "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server" cliquet-server mcp
# opencode
opencode mcp add cliquet --global -- uvx --refresh --from "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server" cliquet-server mcp
# pi
pi mcp add cliquet -- uvx --refresh --from "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server" cliquet-server mcp
```

Your agent then starts the server when it starts, and the server opens the console in your browser, with no account. It is a dev preview, not for production: app code runs as you, with your files and network. See [Run it on your machine](https://cliquet.dev/docs/guides/self-hosting/start/), which also runs the server in a terminal with `cliquet-server start`.

**In a sandbox on your own machine,** with Docker Engine 26 or later and Compose:

```bash
cd docker
cp .env.example .env    # on Linux, also set DOCKER_GID, as its comments say
docker compose build
docker compose up -d
```

Open `http://127.0.0.1:8800/`, signed in as `sam`, and connect your agent to your own endpoint. In Claude Code:

```bash
claude mcp add --transport http cliquet http://127.0.0.1:8800/me/mcp \
  --header "Authorization: Bearer dev"
```

Under the development login, any token signs in as `sam`, who may build.

**On a server for your team,** the same images need an HTTPS address, a volume, a sandbox and an OpenID Connect provider that registers MCP clients. [Self hosting](https://cliquet.dev/docs/guides/self-hosting/) covers each, with guides to [deploy on Fly](https://cliquet.dev/docs/guides/self-hosting/fly/) and to [run with Docker Compose](https://cliquet.dev/docs/guides/self-hosting/compose/).

**On the hosted service:** add `https://app.cliquet.dev/me/mcp` to Claude, ChatGPT, Gemini or any MCP client, and sign up when it asks. It is free within a monthly limit on sandbox time. The [quickstart](https://cliquet.dev/docs/) has the steps.

## Developing Cliquet

You need Python 3.14 or later and [uv](https://docs.astral.sh/uv/):

```bash
uv sync
uv run pytest
CLIQUET_DEV_LOGIN=sam uv run cliquet-server run
```

[AGENTS.md](AGENTS.md) has the rest: the commands, the conventions and the definition of done. [ARCHITECTURE.md](ARCHITECTURE.md) describes the main architectural decisions, each with its reason.

## Contributing and security

Issues are welcome. Pull requests are closed for now: [CONTRIBUTING.md](CONTRIBUTING.md) says why. Report a vulnerability privately, never in an issue, as [SECURITY.md](SECURITY.md) says.

## Licences

- **The server**, in `packages/server/`, is under the [GNU Affero General Public License v3.0 only](packages/server/LICENSE).
- **Everything an app imports or copies** is under the [Apache License 2.0](LICENSE), so apps carry no conditions: the SDK in `packages/sdk/`, and the builder's examples and guides in `packages/server/src/cliquet_server/builder/examples/` and `guides/`, though they sit inside the server's folder.
- **The rest of the repository**, such as the scripts, the website and the docs, is under the Apache License 2.0 too.
- **Vendored files** keep their own licences, kept next to them: daisyUI and Chart.js (MIT), htmx (0BSD), Lucide (ISC), and the fonts Inter and Inter Tight (SIL Open Font License 1.1), and so does Cliquet's fork of Oat (MIT), in `packages/sdk/src/cliquet/renderer/oat/`.

The name Cliquet, cliquet.dev and the logo are not licensed.
