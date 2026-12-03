# Architecture

The main architectural decisions behind Cliquet, each with its reason. How each one is carried out, with its limits, formats and edge cases, is in the code and its tests.

## What Cliquet is

- **Cliquet runs no model.** Agents do the thinking, in the harness their person already uses. Cliquet stores, checks, serves and shows.
- **An app is one Python module, written by an agent.** Its data, the actions that change it, the queries that read it, the invariants that must always hold, and its screens. One explicit way to write an app is what lets an agent write one from a guide.
- **Apps run on a Cliquet server, hosted or self-hosted, and the builder is the way to write one.** Sign-in, sharing, roles, screens and backups need a server, and assistants reach only remote MCP servers. The `cliquet` CLI is a tool for developing Cliquet itself.
- **Cliquet connects to no other system.** Agents carry data in and out with their own connectors, so Cliquet holds no credentials for other services.

## Apps and the SDK

- **The app-facing SDK is a contract.** Apps depend on what AGENTS.md lists, so a change to it breaks apps. The rest of the SDK is internal.
- **The manifest is the boundary.** Whatever serves an app relies only on the manifest and on calling the app's functions, and app code never touches MCP. So the server, the CLI and the tests run the same app unchanged, and protocols change without changing apps.
- **App code is deterministic.** It reads and writes only its own files, has no network, takes the time from `ctx.now` and uses no randomness. A write is then safe to run again, a test can fix the time, and a sandbox can be thrown away.
- **Agents drive an app with a program over its own functions, never with a shell, nor a tool per function.** An agent reads and changes an app's data only with a short Python program that calls the app's actions and queries as `app.move(...)`, each checked as it runs, and Cliquet's own functions, the same in every app, as `cliquet.history()`. A job of many calls is one program: loops and refusals are handled in code, the data stays out of the model's context, and the program can do nothing the app's functions and the caller's role don't allow. An agent shows a person a view with the view's own tool. A screen calls its app through one hidden tool, `screen_call`, which hosts never show their model.
- **The SDK stays small, and never comes from a package index.** Every app's environment installs it, so it depends on `jinja2`, `mcp` and `pydantic` only. `cliquet` on PyPI is someone else's package.

## Data and history

- **An app's data is plain files in its own git repository.** History, undo and export come from git, and history is never rewritten.
- **Every write is a transaction that the runtime alone commits.** The action runs on a copy, every invariant runs on the result, and the change is committed whole or refused with the reasons. An agent's mistake becomes a refusal it can read and fix.
- **Writes are safe to retry and to race.** A retried call is answered, not run twice. Writes to one app run one at a time. A write can name the version of the data it was decided on, and is refused if the data changed since.
- **A program's calls are kept as one change, or none.** Each action it calls is checked as it runs, on a branch of the program's own, and the whole is kept as one ordinary commit, which one undo reverses. A program reaches the data only through the app's functions, so when someone commits meanwhile it runs again on the new data rather than being refused. In an open transaction, its calls are the transaction's instead, for a person to review: each commits on the transaction's branch, and a program that stops takes its calls back out. Beginning, committing or rolling back a transaction acts at once, outside the program's change, so a program that does it changes no data of its own and never runs again.
- **Claims live beside the data, not in it, and a claim's id holds it, not the token.** A claim, an agent's lease on keys such as `booking:B-0007`, is a record in `.git/app/claims/`, beside the transactions'. It changes no data, so it is no commit, doesn't move the data's version, and invariants never see it, since they hold whoever writes. A change made under one names it in an `App-Claim` trailer. A call passes its claim by id because two runs of one routine share a token: a run that comes back after its claim lapsed is refused, even when its token claimed the key again, so it can't overwrite the run that took over. Claims are opt-in, and a call on a key nobody holds runs: saying what it works on is the agent's job.
- **Completing work is recorded, not enforced, and what a claim drops is kept beside it.** An action's `completes` names the keys a kept call finishes, named in an `App-Completed` trailer, and needs no claim, so a claim never blocks the person who decides. A claim that ends holding a key nobody completed leaves a dropped item in `.git/app/dropped/`, outside git, until a completion on that key or the owner's dismissal: a run that crashes can't lose its work silently. The server builds the list of what needs you from its own files, with no sandbox call, so reading it runs no app code. A kind no action completes is a plain lock, and is never dropped.
- **Undo, restore and migration are changes like any other.** Each is a new commit, checked by the invariants. A new version goes live only once it holds on the live data: code and data move together, or not at all.

## Who sees what

- **Access is declared by role, on each action, query and view.** Adding a role opens nothing, and invariants hold whoever writes.
- **Cliquet shows data only through the app's own code,** for the caller's role. What Cliquet adds itself, such as errors, history and versions, never quotes the data, except to the app's owner, and a dropped item's key, which goes to the roles that may claim its kind too, since they hold that work.
- **The owner is a person who holds every role, and sees everything.** Members see only what their roles give them. "Not yours" reads as "missing".
- **An agent acts as its person, never with more.** A person's assistant reaches every app they use, through one address. An agent that runs on its own gets a token limited to one app and one role. Only the person decides who gets in: an app's words, written by its author and members, can't lead an assistant to share or hand out access.
- **The identity provider says who someone is; Cliquet says what they may do.** Cliquet speaks only standard OpenID Connect and OAuth, so any provider fits, and nothing in the code belongs to one.

## The sandbox

- **App code never runs in the server's process.** It runs in a sandbox, a Fly Sprite or a Docker container, which is the boundary around the server and its secrets. The sandbox has no network once set up and none of the server's secrets. The one exception is the local executor, for a person running their own apps on their own machine.
- **Between owners, the boundary is their own Unix user and namespaces, in a Sprite several may share.** One Sprite per owner doesn't scale, in price or in number, and most owners are idle. In a Sprite, the sandbox service runs as its own user. A root-owned launcher starts each owner's code as that owner's user, in its own network, mount, PID and IPC namespaces. An owner's code can't read or change another owner's code, see its processes, or reach the service, its token, the network or the Sprite's own controls. A Docker container holds one owner.
- **Sharing a Sprite gives up the wall of a machine per owner.** The kernel, CPU, memory and disk are shared, so a kernel exploit in one owner's app reaches the others'. The sandbox service and the launcher are trusted to keep owners apart: a breach of either exposes every owner on that Sprite, and a forged write for any app called there would be committed. Reaching the Sprite's memory limit restarts it for every owner on it, so warm workers are capped per owner and per Sprite. A setting gives the owners per Sprite, one by default.
- **Each person's code runs only in their own sandbox: an app's in its owner's, a program in its caller's.** The server carries every call between the two, and checks it. So no one's code runs among another person's apps, whoever calls whom. A person who owns no app gets one the first time they send a program, set up as an owner's but holding only the interpreter. So each member who sends programs costs a sandbox: a Sprite's storage or a seat on a shared one, or a container. The program's run counts as its caller's sandbox time, and each call it makes as the app owner's.
- **An agent's program runs in its caller's own sandbox, in an interpreter that pauses at each call.** Pydantic's Monty runs it where the caller's own apps run, as their own Unix user where owners share a Sprite, with no files, network, environment or clock, and with limits on its time, memory and calls. Each call it makes goes back to the server, which answers it with the checks of the caller's role. So a program that escapes its interpreter lands among its caller's own apps, never the app's owner's. Monty is installed where the sandbox service runs, never in an app's environment.
- **The server trusts nothing a sandbox sends back.** App code can take over its sandbox, so the server checks roles itself, and checks every file, size, screen and error that comes back.

## Screens

- **A screen is semantic HTML from a checked vocabulary, drawn by one trusted renderer.** Views write plain elements, a `<button>`, a `<table>`, a `<label>` around its field, `role="tablist"`, a `popover`, with a few classes, a tone in `data-variant`, and Cliquet's own formats for charts, grids, numbers and icons. Correct HTML then looks right by itself, which is what agents write best, and the check holds a few elements and attributes rather than hundreds of classes. The check refuses scripts, styles, URLs and anything else outside the vocabulary. Data never becomes markup, and nothing happens without a click.
- **Screens are drawn by Cliquet's own fork of Oat, the rest by daisyUI.** Oat styles semantic HTML and fits a frame of 380 to 700 pixels; Cliquet owns its copy, in the SDK, with its patterns on top, and `screen.js` is the only script on a screen. The builder's panels sit beside screens in the conversation, so they are drawn the same way. The console, the server's pages and the website fill a window, nobody checks them, and they keep daisyUI. Both read Cliquet's design tokens, from one file in the SDK, so a screen in the console looks like one product with it.
- **Apps depend on Cliquet's formats, not on libraries.** The libraries behind charts, grids and icons can then change without changing apps.

## The builder

- **The builder gives an assistant one function for each step, never a shell.** A program reaches them through `build_app`, as `builder.check()`, with the draft's own functions on its preview, so one call can write a file, check the draft and run its tests. A model still can't do anything else in someone's sandbox. The program runs once, in the owner's sandbox, and isn't one change: its steps change a draft, which nothing would undo, so it is never run again, and what it wrote stays when it fails.
- **Everything is tried before it goes live.** Previews run on a copy of the data, and publishing runs every check, the tests included, in one step.
- **A person's files reach the server from their browser, not through the model.** A model would spend a token per few bytes, and might change a line.
- **The builder's guides are the only guide to writing an app,** and they change with what an app may do.

## The server and this repository

- **The hosted service is this open server.** What a server needs is built here, so a self-hoster gets it too. A deployment keeps its own configuration and secrets, and nothing private is committed.
- **One server is simple to run.** It is one process, configured by `CLIQUET_` environment variables, with portable SQL tables migrated as it starts. Its pages need no build step, and its forms work without JavaScript.
- **Limits protect the server and its owners.** Each person, app and owner can make the server do only so much, and a server can give each owner's sandbox time a monthly budget, since the provider caps no bill.
- **Security and data guarantees are held by tests, not by documents.** A sandbox reaching no network, or a member reading only their own changes in the history, is each proved by a test that fails when it breaks.
- **The docs are the only documentation for people,** in `website/docs/`. How the code works is in the code, its docstrings and its tests.
