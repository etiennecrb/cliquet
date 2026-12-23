# AGENTS.md

Instructions for coding agents working in this repository. This is the only agent instructions file.

## What Cliquet is

Cliquet gives people and their agents an app for a process, such as a tracker or a dashboard, built by an agent and run by agents within its rules. Under the hood, it is git and CI/CD for everything agents do that isn't code. An app is one short Python file, written against a small SDK: actions change the data, invariants say what must always hold, queries answer questions, and views lay out a screen. The runtime runs each action on a working copy, checks every invariant, then commits to the app's git repository or refuses with the reasons. Any agent uses the app over MCP, and an agent that runs on its own can lean on the opt-in claims, completions, effects, inbox and webhooks. Read the website's home page, [`website/public/index.html`](website/public/index.html), for the why, [Architecture](website/docs/guides/architecture.md) for an overview, and the code for the how.

## Repository map

| Path | Contents |
| --- | --- |
| `ARCHITECTURE.md` | The main architectural decisions, each with its reason |
| `LICENSE`, `SECURITY.md`, `CONTRIBUTING.md` | The licences, which the README's Licences section maps to each part, how to report a vulnerability, and why pull requests are closed for now |
| `packages/sdk/` | The SDK, runner, test harness and the CLI for developing Cliquet: package `cliquet-sdk`, imported as `cliquet`, with its tests in `packages/sdk/tests/` |
| `packages/server/` | The Cliquet server: package `cliquet-server`, with its tests in `packages/server/tests/` |
| `packages/sdk/src/cliquet/runtime/` | The write path: how a call, a program, a transaction, a claim, an effect or an inbox item becomes a commit or a refusal, and the history |
| `packages/sdk/src/cliquet/manifest/` | Loads an app's module, checks its definition and builds its manifest |
| `packages/sdk/src/cliquet/worker/` | The engine that runs an app's code on the files it is given, and the process that puts it behind a pipe |
| `packages/sdk/src/cliquet/interpreter/` | Runs an agent's program with Monty, and carries the program, its calls and their answers as JSON |
| `packages/sdk/src/cliquet/screens/` | What a view returns, how it is laid out, and how it is checked. `renderer/`, beside it, is what draws it in the browser |
| `packages/sdk/src/cliquet/sandbox/` | The service that keeps versions of apps, and runs their code for the server |
| `packages/sdk/src/cliquet/cli/` | The `cliquet` command, a module for each of its subjects: an app's environment, its checks and tests, serving it, its preview, and the sandbox's service |
| `packages/server/src/cliquet_server/me/` | The person's endpoint: its server, and what answers the tools that list and use apps and accept shares |
| `packages/server/src/cliquet_server/builder/` | The builder: drafts, previews, checks and publishes, and its tools on the person's endpoint |
| `packages/server/src/cliquet_server/web/` | The console, and each app's own pages |
| `packages/server/src/cliquet_server/db/` | The database's tables, and all that reads and writes them. `migrations/`, beside it, holds Alembic's revisions |
| `packages/server/src/cliquet_server/executor/` | Where the sandboxes come from, this machine, Docker or Fly Sprites, and the client that speaks to one |
| `packages/sdk/tests/apps/` | Whole apps the tests run, such as a tea shop's `stock`: test fixtures, not examples |
| `packages/server/src/cliquet_server/builder/guides/` | The builder's guides: the only guide to writing an app |
| `packages/server/src/cliquet_server/builder/examples/` | The example apps, which the builder's `docs` tool serves, each with `app.py`, `instructions.md`, `data/` and `tests/`: `meeting-rooms`, `environments` and `ledger` |
| `docker/` | The server's image, `server.Dockerfile`, the sandbox image the Docker executor runs each owner's apps in, `sandbox.Dockerfile`, and `compose.yaml`, which runs both with Docker Compose, locally or in public behind Caddy |
| `website/`, `wrangler.jsonc` | The website: its static files in `public/`, its legal and privacy notices, and its Cloudflare configuration, which says how it is deployed |
| `website/docs/` | The docs at cliquet.dev/docs, built by Zensical: the only documentation for people, from the quickstart to self-hosting |
| `.github/workflows/` | CI: the definition of done, and the integration tests against a real Sprite and a real Docker |
| `evals/` | LLM evals of the builder's guides: a real model builds each case's app for a simulated person on a local server, then the harness scores the transcript. They need the `evals` dependency group: pydantic-ai and pydantic-evals, MIT-licensed, needing no system libraries, about 55 MB installed with what they pull in |

## Commands

```bash
uv sync                     # install both packages and the dev tools
uv run pre-commit install    # check lint, format and commit messages before each commit
uv run pytest                # test
uv run ruff check .          # lint
uv run ruff format .         # format
uv run ty check              # type check
scripts/check-examples.sh    # type-check and test each example, and each test app, in its own environment
uv run python scripts/vendor-screens.py /tmp/vendor  # upgrade Chart.js, or the console's daisyUI: see the script
uv run python scripts/vendor-icons.py /tmp/vendor    # upgrade Lucide's icons: see the script
uv run python scripts/vendor-fonts.py  # upgrade Inter and Inter Tight, from Google Fonts
uv run python scripts/website-tokens.py  # copy Cliquet's design tokens, in the SDK's tokens.css, to the website and its docs
examples=packages/server/src/cliquet_server/builder/examples
uv run cliquet test $examples/meeting-rooms   # run one example's tests
uv run cliquet check $examples/meeting-rooms  # check an app's definition, data and views
uv run cliquet preview $examples/ledger --role owner  # see an app's views in a browser
uv run cliquet preview $examples/ledger --role owner --screenshot /tmp/shots  # or as pictures
uv run cliquet preview $examples/meeting-rooms --role member --now 2026-11-23T09:00+01:00  # at the week of the example's bookings
uv run cliquet new /tmp/rooms --from $examples/meeting-rooms  # copy an example into its own repository
uv run zensical build --strict --config-file website/zensical.toml  # build the docs site
uv run zensical serve --config-file website/zensical.toml  # or read it at localhost:8000/docs/
uv run python scripts/docs-diagrams.py  # draw the docs' diagrams again, after a change to them or to the tokens
npx wrangler dev                     # serve the website and the built docs at localhost:8787
uv run alembic upgrade head          # bring the local database to the newest revision, then
uv run alembic revision --autogenerate -m "add owners' last use"  # write one for a model change
FIREWORKS_API_KEY=... uv run --group evals python -m evals.run  # the builder evals: see evals/README.md
```

Examples are templates: copy one with `cliquet new` before serving it with `cliquet serve`.

### Fast tests for the edit loop

The full suite is end-to-end: it starts browsers, sandboxes, HTTP servers and MCP clients. Use the fast subset while editing, and run the full suite before a commit:

```bash
uv run pytest -m "not browser and not slow"   # fast edit loop (~45 s on 8 cores)
uv run pytest packages/sdk/tests -m "not browser and not slow"    # SDK only
uv run pytest packages/server/tests -m "not browser and not slow" # server only

uv run pytest -m browser    # only the real-browser tests
uv run pytest -m slow       # only the long integration tests
uv run pytest              # full suite (~2–3 min on 8 cores); definition of done
uv run pytest -n 0         # one process, for debugging shared state
```

`pytest-xdist` is configured with `-n auto`: each worker takes tests of every kind, so several browsers and sandboxes may run at once, and no test may count on an idle machine. The markers are declared in `pyproject.toml`: `browser` starts a browser or preview server, `sandbox` builds or runs app code in a real sandbox, and `slow` takes several seconds or more. Use `uv run pytest --durations=10` when adding a slow test.

## Coding conventions

- Typed Python 3.14+. Every public function has type hints and a one-line docstring. Lines are at most 100 characters.
- Keep the public API small. If something can live in an example or a helper instead of the core, put it there.
- A dependency is welcome when it is the simplest way to do the job, rather than a hundred lines of code or work moved to the wrong place. Say what it does, its licence, its size, and whether it needs system libraries. The SDK's runtime dependencies are the exception, as `ARCHITECTURE.md` says. Chart.js is vendored in the SDK, and daisyUI in the server and the website, by `scripts/vendor-screens.py`, Lucide's icons by `scripts/vendor-icons.py`, the fonts Inter and Inter Tight, in the server and the website, by `scripts/vendor-fonts.py`, and screens and the builder's panels are drawn by Cliquet's fork of Oat, in `renderer/oat/`, which Cliquet edits itself. Example apps may have their own.
- An error meant for an agent says what was wrong and what to do next, in one or two plain sentences.
- The server's tests are a package: `packages/server/tests/` has an `__init__.py`, its files are named `test_server_<topic>.py`, and shared helpers go in `server_helpers.py`. Don't add an `__init__.py` to `packages/sdk/tests/`.
- No sleeping in tests. Wait for a port, a file or a condition, with a deadline.
- A real Fly Sprite costs money, so the tests against one run only by hand, from `.github/workflows/integration-sprites.yml`. A Sprite made for a test is named `cliquet-test-…`, and deleted when the test ends, even when it fails.
- The tests keep their database in SQLite, and `CLIQUET_DATABASE_URL` may name a PostgreSQL one, which refuses more. After adding a revision, run `test_server_postgres.py` by hand, as its docstring shows.
- The evals in `evals/` call a paid model, so they too run only by hand: locally, or from `.github/workflows/evals.yml`, which keeps the builds and can compare with an earlier run. CI only type-checks the harness and tests it on a recorded transcript. Run them when a change touches what agents read: the builder's guides, a tool's description, or what the tools answer. Run only the cases it touches, such as `--case reminders` (under $1 for its 6 builds), and compare with the last run with `evals.compare`: a score that drops by a build or two in one group is noise, one that drops across groups is a regression.
- The examples in `builder/examples/` are apps built with the builder, one for each kind of app the builder's guides teach from. A change to the SDK keeps them passing.

### The app-facing SDK

Apps depend on these things. Changing one breaks apps, so mark the commit `!` and say what apps must change. Everything else under `packages/sdk/src/cliquet/` is plumbing: reshape it when that makes it simpler. The `cliquet` CLI, with `new`, `manifest`, `check`, `test`, `serve` and `preview`, is a tool for developing Cliquet, its examples and its tests: apps run only in a Cliquet server, so it is free to change.

- What `cliquet` exports: `App`, `ActionContext`, `QueryContext`, `InvariantContext`, `Caller`, `Refused`, `Denied`, `Screen`, `BaseModel`, `Field`, `File`, `Claimable`, `Claim` and `InboxItem`.
  - What an action's `File` argument gets: a read-only path in its working folder, gone after the call.
  - `Caller`'s fields: `id`, `role`, `token_id` and `owner`, which is True for the app's owner signed in, through their assistant or with a token for all their apps, and False for a member and for any token limited to the app or to a group.
- Claims, which are opt-in:
  - `App.claimable(name, description, roles, minutes, max_minutes)`, which returns a `Claimable`, a kind whose keys are `<kind>:<value>`.
  - An action's `claims`, which maps its plain-text arguments to kinds.
  - `ctx.claims` on `QueryContext`, which maps each live key to a `Claim(key, by, token_name, until, mine)`.
- Completions, which are opt-in too:
  - An action's `completes`, which maps its plain-text arguments to one kind or a list of them, whose keys a kept call completes.
  - In an app whose actions complete something, `ctx.needs_you` on `QueryContext`: the oldest 100 items the caller may see of what needs you.
    - Each item has `source`, `key`, `roles`, `since`, in the app's zone, and `what`.
    - The list has `more`, the items past those 100, and `not_kept`, those dropped past the 1,000 an app keeps.
- Effects, which are opt-in too:
  - `App.effect(roles, key, minutes=15, claims, completes)`: an action that also asks for something outside, once per key `<effect>:<value>` of its plain-text argument `key`.
    - Its body must change data.
    - Its own kind of claim, named after it, is claimed only once its change is kept, alone and once.
  - An action's `completes` names an effect by its function, never its own, and `claims` never names one.
  - In an app with an effect, `ctx.effects` on `QueryContext`: the effects the caller may see, the oldest 100 not done then the latest 100 done.
    - Each is an `EffectItem(effect, key, arguments, status, asked, since, until, result, reason)`.
    - Its times are in the app's zone, and its status is one of waiting, claimed, done, failed or ambiguous.
  - Such an app has `ctx.needs_you` too, whose items of `source` `effect` are its effects waiting, failed or ambiguous.
- The inbox, which is opt-in too:
  - `App.inbox_kind(name, description, add, roles, wait=timedelta(days=1), handler=None)`, which returns an `InboxKind`, a `Claimable` for `roles`.
    - Its keys are its items', `<kind>:i-<n>`.
    - It is named in an action's `claims` and `completes` as any kind, whose argument then takes an item by `i-<n>`, never its whole key.
    - `add` and `roles` are each at least one of the app's roles, and `wait` is whole minutes from 0 to 30 days.
    - `handler` is one of the app's actions, no effect, for every role in `add`, that takes one argument besides `ctx`, typed `InboxItem`, and doesn't complete its own kind.
  - `InboxItem(key, kind, source, id, subject, text, fields, files, added)`, `files` its files' names and `added` in the app's zone.
  - In an app with an inbox, `ctx.needs_you`, whose items of `source` `inbox` are its items due, waiting and claimed by nobody past their kind's `wait`.
  - A handler is no caller's function: only the inbox calls it, as the caller that added the item, and its kept call completes the item.
  - Queries, views and invariants never see an item.
- What a query or a view reads of claims, completions and effects:
  - It gets `ctx.claims`, `ctx.needs_you` and `ctx.effects` only when its code, or a function of the app's module it hands its context to, reads them by name, or with `getattr` and the name written out.
  - It gets all three when it hands its context anywhere else, such as to a screen, a class or a lambda.
  - In an app with `claimables`, the manifest says `"reads_listed": true`, and each query's and view's entry lists what it reads as `reads`, sorted and only when it reads any.
  - Reading one not built raises an error naming the function and the attribute, in a request or in the check of a version.
  - A manifest without `reads_listed` has all three built.
- How a screen calls the app and how it is drawn, as the builder's views and charts guides describe them:
  - the hidden `screen_call(kind, name, arguments)` tool it calls on the server that showed it;
  - the `data-call`, `data-view`, `data-args`, `data-then`, `data-then-result`, `data-chart`, `data-grid` and `data-icon` attributes, and the `<data value data-format>` element;
  - the vocabulary's elements, attributes and classes, `data-variant` and its tones, and the `layout-` classes;
  - Cliquet's patterns (stats, list, steps, timeline, menu, tabs and popovers);
  - the chart and grid formats, and the number formats they share with `<data>`;
  - the icons' names.
- `cliquet.testing`: `given`, `World`, `Connection`, `Transaction`, `Claimed`, `Outcome` and `InvalidArguments`, `text(screen)`, the text a person reads on what a connection's `view` returns, and the bytes or the `Path` that `call` takes for a file argument.
  - For the owner: `connect`'s `limited`, a token limited to the app, whose caller is never the owner.
  - For claims: `given`'s `owner`, `connect`'s `token_name`, `World.now` and `World.advance`; a connection's `take_claim`, `with_claim(*ids)`, which passes those claims to the whole program, and `release_claim`; and a `Claimed`'s `id`, `keys`, `until`, `renew` and `release`.
  - For completions: a connection's `needs_you(limit)`, which reads its own list as `cliquet.needs_you` answers it, and `dismiss(key)`, for the owner.
  - For effects: an `Outcome`'s `effects`, what the call asked for as a program's `"effects"` answers it; and a connection's `effect_done(claim, key=, result=)`, `effect_failed(claim, key=, reason=)` and `effects(status, limit)`, as the built-ins do.
  - For the inbox: a connection's `inbox_add(kind, source, id, subject, text, fields, files)`, `files` each name with its bytes, `inbox(kind, status, subject, limit)` and `inbox_item(key)`, as the built-ins do; `call`'s `"inbox:<key>/<file name>"` for a file argument; and the `TypeError` `call` raises for a handler.
- The built-in functions' names and arguments, as a program calls them on `cliquet`:
  - `history(limit, since)`, `changes_since(query, arguments, since)`, `revert(commit)`, `begin_transaction()`, `transaction_calls(transaction)`, `commit_transaction(transaction)` and `rollback_transaction(transaction)`.
  - In an app that declares a kind of claim, an effect or a kind of item:
    - `take_claim(keys, minutes)`, `renew_claim(claim, minutes)` and `release_claim(claim)`, each answering the claim's `claim`, `keys` and `until`;
    - the `claim` of each `history` entry.
  - In an app whose actions complete something, or with an effect or an inbox:
    - `needs_you(limit)`, at most 100, answering `{items, more, not_kept}`: its items of the shape `{source, key, roles, since, what}`, oldest first, `more` those past `limit`, and `not_kept` those dropped past the 1,000 an app keeps;
    - `dismiss(key)`, for the owner only, which clears the count of its kind's items not kept too, answering whether there was either;
    - the `completed` of each `history` entry.
  - In an app with an effect, for a role that may claim one and the owner:
    - `effect_done(claim, key, result)`, a result of plain JSON within 10 KB, and `effect_failed(claim, key, reason)`, a reason of one printable line within 500 characters, each by the claim the caller holds, or by `key` once the effect is ambiguous;
    - `effects(status, limit)`, at most 100, newest first, each answering effects of the shape `{effect, key, arguments, status, until, asked, result, reason}`.
  - In an app that declares a kind of item:
    - `inbox_add(kind, source, id, subject, text, fields, files)`, for a role in a kind's `add` and the owner, `files` each name with its bytes in base64, at most 2.5 MB in all, answering `{key, status, new, handler}`, `handler` null or `{kept, commit, refusal}`;
    - `inbox(kind, status, subject, limit)`, `status` one of waiting, claimed or done, at most 100, and `inbox_item(key)`, for a role in a kind's `roles` and the owner, answering items of the shape `{key, kind, source, id, subject, files, added, status, refusal}`, and the whole one with `text`, `fields`, `files` as `{name, size}`, `done_at` and `commit`.
  - An inbox item's file as an action's file argument, `inbox:<key>/<file name>`, wherever `ask_for_file`'s reference goes.
  - The one built-in tool, `ask_for_file(action, argument)`, with the reference it answers and the `app_file` format of a file argument's schema.
- The arguments the server adds:
  - `request_id`, `remark`, `if_unchanged_since` and `transaction` to a program, and `transaction` to each view's tool;
  - a program's `claims` argument, the ids of the earlier claims every call of the program counts on.
- The trailers of a commit:
  - `App-Claim`, of a commit made under claims;
  - `App-Completed`, one per key, of a commit that completes keys, an item's `App-Completed` trailer naming its key, as any completion's;
  - `App-Effect`, one per effect, of a commit that asks for effects, each `{"key", "effect", "arguments"}` in compact JSON;
  - `App-Effect-Freed`, `{"key"}`, one per key an undo freed.
- Each effect's state, in `.git/app/effects/<effect>/open/` or, once done or freed, `closed/<sha256 of its key>.json`, kept for good, and `<effect>/done.json`, listing its latest 100 done keys.
- Each inbox item, in `.git/app/inbox/<kind>/`, outside git and the download, kept for good:
  - its record in `waiting/<n>.json` or, once it has an outcome, `closed/<n>.json`;
  - `done.json`, listing its latest 100 done keys;
  - `sources/<sha256 of its source and id>.json`, its `n`;
  - `counter.json`, the last `n` given;
  - its files, in `files/<n>/`.
- The `data_version` of a program's answer; of `begin_transaction`'s, the version to pass as `since`; and of `commit_transaction`'s, the version it leaves.
- The names an app may not use:
  - No function, view or argument of an app may start with `app_`, which names Cliquet's own changes in `ctx.action` and the history (`app_revert`, `app_publish`, `app_check`, `app_change` and `app_execute`).
  - No view may be named `execute`, `ask_for_file` or `screen_call`, the tools Cliquet adds to an app's endpoint, nor take an argument named `transaction`, which Cliquet adds to each view's tool.
- A webhook's call, which the runners an owner points at an app depend on, as apps depend on the rest:
  - A `POST` of JSON, `{"type": "cliquet.work", "app": "<login>/<app>", "role", "waiting", "new", "sent_at", "text"}`:
    - `role` null in an app without roles, `waiting` and `new` counts, and `sent_at` in UTC;
    - `text` one line, `<app> has <new> new items for <role>`, or with nothing new `<app> still has <waiting> items waiting for <role>`, `item` for a count of 1 and with no ` for <role>` when `role` is null;
    - never a key of the work nor anything an item, an effect or the data holds.
  - Its headers:
    - `Content-Type: application/json`;
    - Standard Webhooks' `webhook-id`, a `msg_` delivery id new for each call and the same on its retries, `webhook-timestamp`, Unix seconds, new on each try, and `webhook-signature`, `v1,` and the base64 HMAC-SHA256 of `<id>.<timestamp>.<body>` keyed by the secret's base64 part decoded;
    - Hermes's generic `X-Webhook-Timestamp` and `X-Webhook-Signature-V2`, the hex HMAC-SHA256 of `<timestamp>.<body>` keyed by the whole secret's UTF-8 bytes.
  - The secret, `whsec_` and 32 bytes in base64, shown once by `create_webhook`, which a webhook keeps for as long as it exists and the server's `CLIQUET_SECRET_KEY` doesn't change.
- Programs, the only way an agent reads and changes an app's data:
  - The `execute(code, read_only, request_id, remark, if_unchanged_since, transaction, claims)` tool on an app's endpoint, beside one tool per view, `ask_for_file` and `screen_call`, and `execute` on the person's, with `app` and `role`.
  - Their answer, `{"result", "data_version", "commit"}`:
    - with `"replayed"` for a retried request id;
    - in an app that declares a kind of claim, with `"claims"`, the claims that program took;
    - in an app with an effect, with `"effects"`, the effects it asked for, each `{effect, key, arguments, status, claim, until}`, with `until` while it is claimed and `claim` only for the program that took it. `commit_transaction` answers them too, for those its calls asked for, and a replay as they are now.
  - A call of an effect whose key was asked already answers `None`, without running.
  - With `transaction`, each of the program's calls is made in that open transaction, and `commit` is null.
  - With `claims`, each call counts on those claims, as on the ones the program takes, and an action's arguments are only those its author declared.
  - A program reaches the app's functions as `app`, and Cliquet's as `cliquet`, with no import:
    - on `app`, one per action and query the role may use, its arguments by name or by position, in the order its author declared them, up to the first required one after an optional one, from which they are by name only, and all by name for one whose argument is named like a Python keyword;
    - on `cliquet`, `history`, `changes_since` and `revert`;
    - for a role that changes data, `begin_transaction()`, `transaction_calls(transaction)`, `commit_transaction(transaction)` and `rollback_transaction(transaction)`;
    - for a role a kind of claim lists, `take_claim`, `renew_claim` and `release_claim`, and for the owner `release_claim`;
    - in an app whose actions complete something, or with an effect or an inbox, `needs_you` for every role and `dismiss` for the owner;
    - in an app with an effect, `effect_done`, `effect_failed` and `effects` for a role that may claim one and for the owner;
    - in an app with an inbox, `inbox_add` for a role a kind lets add, `inbox` and `inbox_item` for a role a kind lets handle, and all three for the owner.
  - A builder's program also reaches `builder`, with the draft's functions on `app` and `cliquet`.
  - A file argument takes the reference `ask_for_file` gave, which stays a tool, or an inbox item's file, `inbox:<key>/<file name>`.
  - Each answers plain dicts and lists, typed as `TypedDict`s, a date as its ISO text:
    - an action its result, and a query its value;
    - `history` its entries, `changes_since` its changes, and `revert` its `commit` and `files`;
    - `begin_transaction` its `transaction` and `data_version`, `transaction_calls` its `transaction`, `began` and `calls`, `commit_transaction` its `commits`, `files` and, when it kept any, `data_version`, and `rollback_transaction` nothing.
  - A refusal raises `Refused`, which is `AssertionError`, a call the role may not make `Denied`, which is `NotImplementedError`, and wrong arguments `TypeError`.
  - The program's last expression is its answer.

## Commits

Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/): `<type>(<scope>): <summary>`, then a blank line and a body.

Only these types and scopes are accepted. `cz check` enforces them, with the rest of this section's rules, from the pattern in `pyproject.toml`: the commit-msg hook runs it before each commit, and CI on every pull request.

- **Type:** one of
  - `feat`: new behaviour, anywhere: the SDK, the server, the CLI or an example;
  - `fix`: a bug, slowness that hurts someone included;
  - `docs`: words only;
  - `test`: tests only;
  - `refactor`: no change in behaviour, a speed-up nobody was waiting for included;
  - `chore`: the rest, such as packaging, dependencies, CI and tooling.
- **Scope:** optional. The area touched, one of
  - `sdk`: what apps import, and the test harness;
  - `runtime`: actions, invariants, data, history, transactions and migrations;
  - `mcp`: tools and endpoints: app endpoints, `/me` and Cliquet's built-in functions and tools;
  - `screens`: views, the renderer, the screen vocabulary and each app's own pages;
  - `console`: the pages where people build and manage apps: home, build, manage, sharing and tokens;
  - `builder`: drafts, preview, publish, upload and the builder's guides;
  - `sandbox`: Sprites, the sandbox service, building versions and screenshots;
  - `auth`: sign-in, tokens, sharing access and the sign-in provider;
  - `server`: the rest of the server: settings, database, registry, image and deploy;
  - `cli`: the `cliquet` CLI;
  - `examples`: the example apps;
  - `website`: the static website in `website/`.

  A commit that touches only tests, scripts or the repository's own config has no scope.
- **Summary:** imperative, lower case, no final period, and a first line of at most 72 characters. Say what changes, not how: `feat(sdk): type call and query with ParamSpec`.
- **Body:** optional. Explain why. Wrap at 72 characters.
- **Breaking change:** add `!` after the type or scope, and a `BREAKING CHANGE:` footer saying what apps must change. Any change to the app-facing SDK that breaks an existing app counts.
- One logical change per commit, kept small. A change and its docs or tests go in the same commit.

## Definition of done

- `uv run pytest`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run ty check` and `scripts/check-examples.sh` pass.
- The full suite is green: nothing fails, and there is no list of known failures. A test that needs something this machine lacks is skipped with its reason. As root, for example, the tests that a query or a view can't write are skipped, because root ignores file permissions. CI doesn't run as root, so it runs them.
- No test reaches the network, except the package index that uv and the wheel cache use. Fake any other service, as the server's tests fake the sign-in provider's discovery document and keys.
- The builder's guides change with what an app may do, and `ARCHITECTURE.md` with an architectural decision.

## Data and writing

- Never commit real personal or financial data. Examples use made-up fixtures.
- Write docs in plain, short English sentences.
- The product has two written forms. In running text it is Cliquet: "Cliquet keeps your data". The wordmark, in the logo, the page titles and the names a sign-in or a website shows, is cliquet.dev, in lower case.

### The docs

The docs in `website/docs/` are for people: most don't write code, and some host a server. They follow the shape of Zensical's own docs, and Mintlify's guide to writing docs.

- **Structure.** The Quickstart is the first page, then one page per task people do (create and publish, share, undo, connect agents, run agents on their own), then **Guides** for how Cliquet works and for reference. Each subject has one page, which others link to rather than repeat. A new page goes in `nav`, in `website/zensical.toml`: a server test fails when a page is missing from it, and builds the docs strictly, so a broken link or anchor fails too.
- **A page** opens with a sentence or two saying what it covers, which the theme shows as its lead. Front matter gives it a `description` and a Lucide `icon` for the menu.
- **Headings** are short nouns or imperatives in sentence case, never numbered and never a question.
- **Words.** Second person, active voice, present tense, sentences under 25 words. Define a term where it first matters, then use only that term: an *assistant* is what a person talks to, an *agent* any AI that uses an app, a *routine* an agent that runs on its own, the *console* the website at app.cliquet.dev. Name buttons and pages exactly as the console shows them, in bold.
- **Examples** follow the made-up office of the `meeting-rooms` example, with its real rooms, roles and screens.
- **Procedures** are numbered steps in a `<div class="steps" markdown>`, each step a bold action and a line or two. Alternatives, such as one per assistant, go in content tabs, and nothing links into a tab, which strict mode refuses.
- **Callouts** are rare, and titled by their subject: `!!! warning "Your login is permanent"`.
- **Pictures.** Screenshots of the console, in `assets/screens/`, come in a light and a dark version, shown with `#only-light` and `#only-dark` and the class `cq-shot`, with made-up data and `app.cliquet.dev` addresses. Diagrams come from `scripts/docs-diagrams.py`.
- **Truth.** Every fact is checked against the code. The docs never send people to an email address for an account or for the right to build: they say only what is true of every account.
