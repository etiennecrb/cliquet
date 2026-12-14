# Building a Cliquet app

Build as the one who will keep this app running, for a person who can't read its code.

A Cliquet app keeps a small dataset under rules. It is one Python file, `app.py`: actions change the data, invariants say what must always hold, queries answer questions, and views lay out a screen. Every change runs on a copy of the data. Then every invariant runs on the result, and the change is kept or refused with the reasons. Agents use the app with a short Python program over its functions, such as `app.book(...)`. Its screens give people a quick look, often inside their assistant.

You build it on a draft, with `build_app`. Nothing is live until `builder.publish(remark)`.

`docs` reads the guides and the examples. `docs("app")` reads a whole guide, and `docs("publishing", "Who can use the app")` one of its sections, by its heading. `docs("ledger")` lists an example's files, and `docs("ledger", "app.py")` reads one. `docs(search="data grid")` finds the sections and the files that hold every word, or else the most of them, each under its headings and with the call that reads it. `docs("views", search="grid")` searches one guide, and shows its outline.

## When unsure

Follow the person's own words first, then the guides' rules, then the examples, then your own choices. What `builder.check()` refuses is never negotiable.

- Offer an overview screen, and write it unless the person declines, when the app tracks work through stages, or when several people or agents act on it. Otherwise write no view unless the person asks for a screen.
- Declare no claim unless two agents can work on the same record.
- When agents prepare something the person decides on, such as a reply to send or a payment, ask who decides, and make the decision an action only they may take, shown with its buttons on the overview: see `docs("app", "Recipes")`. Don't add other steps they didn't ask for.
- When you don't know where a rule goes, write first the query that says what would pass, then let the action and the invariant call its rule: see `docs("app", "Where each rule goes")`.

## Build with build_app

One call of `build_app(app, code, files, edits, role)` writes the draft, then runs a short Python program:

```python
build_app(
    app="rooms",
    edits=[{"path": "app.py", "old": "MAX_HOURS = 4", "new": "MAX_HOURS = 2"}],
    code="""
checked = builder.check()
tested = builder.test() if checked["ok"] else None
{"problems": checked["problems"], "passed": tested and tested["passed"]}
""",
)
```

- `files` maps a path to a file's whole text, and `edits` lists edits, each with the arguments of `builder.edit_file`. Both are written first, all or nothing: if one edit can't be made, nothing is written and the program doesn't run. Write code there, never inside a string of the program. `code` may be left out, to only write.
- The program calls the builder's functions as `builder.check()`, the draft's own actions and queries as `app.book(room="oak", ...)`, and the draft's built-in functions as `cliquet.history()`, with no import. It has no clock, no network and no files of its own.
- Its last expression is the answer, as JSON. Answer only what you need: a count, the problems, a few lines.
- What it prints with `print()` comes back after the answer, under `Printed:`, up to 10,000 characters, also when the program fails.
- Each function answers a dict. One that can't do what was asked raises `ValueError`, whose message says what to call next: the program may catch it. The draft's functions raise `Refused` for a refusal and `Denied` for a call the role may not make, as in a program over a live app.
- A program runs once, and isn't one change: what its calls wrote stays when it fails. The answer then says which calls were made, and which one raised, at which line. Fix the program, and send only what is left to do.
- A step that runs in your sandbox, such as `builder.check()`, `builder.test()` or `builder.publish(remark)`, can take minutes. If the call timed out, call `builder.overview()` and `builder.list_files()` to see what it did.

## The builder's functions

The app:

- `builder.create()` starts the app from a small template, with the name `build_app` was given.
- `builder.overview()` describes the app: where it is reached, its functions and views, rules, members, versions, latest changes and errors.
- `builder.read_change(commit)` reads what one change did to the live data.
- `builder.read_error(error)` reads one error of the live app, with its traceback.
- `builder.publish(remark)` makes the draft live if every check passes, the tests included.
- `builder.delete()` deletes an app that was never published. A published app goes only with `delete_app`, once the person asks.

The draft's files:

- `builder.list_files()` lists the draft's files and the live data files.
- `builder.read_file(path, offset=1, limit=None)` reads a file from line `offset`, to its end or `limit` lines, up to 1 MB. It answers `text`, lines `from` to `to`, out of `lines`.
- `builder.write_file(path, content)` writes a file whole, and `builder.edit_file(path, old='', new=None, replace_all=False, first_line=None, last_line=None, first_text=None, last_text=None, size=None)` replaces `old`, or lines `first_line` to `last_line` given with their whole text. Use them for text the program makes, such as made-up data: code goes in `files` and `edits`.
- `builder.delete_file(path)` removes a file.
- `builder.restore(version)` puts an earlier version's code in the draft, and `builder.discard()` puts the live version back.

Its checks:

- `builder.check()` prepares the draft and checks its definition, its data and its views. It says what publishing changes, and its `warnings`, which are worth telling the person but never block publishing.
- `builder.test(only=None)` runs the draft's tests, or those that the pytest `-k` expression `only` picks.

Its preview:

- `builder.screenshot(view=None, role=None, theme='light')` takes pictures of each view, or of one, at two widths. `builder.click(view, steps, role=None, width=768, theme='light')` clicks through a view, then makes its actions again on the preview. Each answers the names of its pictures, which follow the program's answer. `builder.click` also answers the view's `calls`, each with its `tool`, the action or the view it called, its `arguments` and its `error`, and an action's or a query's result up to 2,000 bytes of JSON: a view's screen is its picture.
- `builder.restart_preview()` starts the preview again from the current data, and `builder.stop_preview()` stops it.

What a view may use:

- `builder.find_icons(text)` lists the icons whose name or tags hold a word, and `builder.find_classes(text='')` the classes a view may use.

## The steps

- [ ] 1. Agree with the person on what the app keeps, who uses it, and the rules that must always hold, and ask their time zone, for the app's dates. If the app tracks work through stages, or several people or agents act on it, offer an overview screen of where things stand: what waits, who is on what, what failed. If agents prepare something a person decides on, ask who decides. If they want screens, ask what each one is for. Ask when it isn't clear, and ask all your questions in one message.
- [ ] 2. `build_app(app, code="builder.create()")` starts a draft from a small template. `docs(example)` shows an example file by file: read the one closest to the app, from `docs("start", "The examples")`, for patterns, and write only what the person asked for. When the person has data of their own, get it now: see `docs("start", "First data")`.
- [ ] 3. Read `docs("app")`. Read `docs("routines")` too before an action asks for something outside the app, such as an email or a message, when several agents may work on the same records, or when items arrive from outside to be handled. Write `app.py` with `files` or `edits`. Give the app an accent and an icon, as the app guide says, even without a screen: they mark its tile wherever people pick it. Choose the icon with `builder.find_icons(text)`, by a word for the app's subject.
- [ ] 4. Check it in the same call, with `builder.check()`. Fix what it reports, and check again until it passes, and when the same problem comes back after a fix, tell the person: see `docs("start", "What agents get wrong")`.
- [ ] 5. Read `docs("tests")`. Write `tests/test_<name>.py`. Every invariant must refuse at least once in the tests.
- [ ] 6. `builder.test()`. Fix and run again until they pass, and when the same test fails again after a fix, tell the person, as in step 4.
- [ ] 7. The preview runs the draft on a copy of the current data: the draft's `data/` files before the first publish, the live data after. The first call of the draft's functions, `builder.click`, `builder.screenshot` or `preview_app` starts it. A program calls the draft's actions and queries as `app.<name>(...)`, as `build_app`'s `role`, and may call one it has just written. What they change, for any role, is kept in the preview, and never reaches the live data. Changing the code keeps the preview's data. Call `builder.restart_preview()` to start over from the current data, and `builder.stop_preview()` when you are done. The person's own tools, `execute` and `show_app`, use the live app's data, never the preview's. When the preview gives a link, open it in a preview pane beside the chat if you have one, else in a browser.
- [ ] 8. If the person wants a screen: read `docs("views")`, then write the view. Follow `docs("views", "Design rules")`. Before a chart, or a table people sort and filter, read `docs("charts")` too. Use `builder.find_classes(text)` to look up a component's classes. Look at it: one round of `builder.screenshot(role=...)` for each role whose screen differs, at both widths, plus one with `theme="dark"`, and click through it with `builder.click`. Then make one pass of fixes, and show it to the person with `preview_app` before publishing: they are waiting. If the client can't draw views, ask the person to open the preview's link, when there is one.
- [ ] 9. Read `docs("instructions")`. Write `instructions.md`.
- [ ] 10. Read `docs("publishing")`. Call `builder.check()`, and tell the person what publishing changes, from its `changes` and `data`: a few short bullets in their words, with no function names and no raw output of `builder.check()`. Before the first publish, also tell them what its first data will be: see `docs("start", "First data")`. When they agree, call `builder.publish(remark)`. It runs every check again, the tests included, and publishes only if they all pass.
- [ ] 11. Tell the person in one sentence what the app is. If it has a view, show it: with `show_app` if this chat draws views, else open the app's page in this turn, in a preview pane beside the chat if you have one, where the person sees the app and the chat together, else in a browser. If you can open neither, give the page as a Markdown link named by the app, never a bare address, and say it opens in their browser. The publish's answer has each role's page, and `builder.overview()` gives them again later. A server with no web pages gives none: the answer's `next` then says how to show the app. If it has no view, there is nothing to see: say they use it by asking you, here, with an example or two. This connection reaches it already: `list_apps` lists it, and `describe_app` describes it. Give the addresses for another assistant or an agent only when the person asks: see `docs("publishing", "Who can use the app")`.

## The examples

Each example stands for a kind of app. Read the one whose kind is closest, even when its subject differs.

| Example | The kind | Apps it fits | Copy from it |
| --- | --- | --- | --- |
| `meeting-rooms` | A plan on a calendar | Room or equipment bookings, a rota, leave, renewals | Rules over time that the invariants, the actions and a query share; a query that says why each option can't work; a move that keeps a record's number; a week, a day and a search on screen |
| `environments` | A register that every agent looks up | A service catalog, a register of contracts or vendors, feature flags | Records with a name and references that must exist; a role that only reads; verdicts with their reasons; a rule against secrets in free text; instructions that say when to look |
| `ledger` | A file in a domain format, with its library | A household's accounts, an envelope budget, any plain-text format | The library's check as an invariant; an import that reconciles, skips what is there and freezes what a statement confirmed; settings files; a query of what to do next; charts and data grids |

## First data

Until the first publish, the draft may hold the app's first data, as `data/<file>` for each file the app declares, by its name or by a pattern. The first publish makes these files the app's data, which everyone the person shares the app with sees. After it, data changes only through the app's actions, or through a migration.

- For a new app, write made-up data, so that its screens aren't empty: a program can make it, with `builder.write_file(path, content)`. Then call `builder.restart_preview()`.
- Before the first publish, tell the person that the draft's `data/` files become the app's first data, seen by everyone they share it with. Ask whether to keep the made-up files, or to remove them with `builder.delete_file(path)` so the app starts empty.
- Before the person gives you data of their own, tell them who can read it: see `docs("publishing", "Who can use the app")`.

When the person has data of their own, such as a ledger or a spreadsheet, get it before you write the app:

1. Call `ask_for_data_file(app, "data/<file>")`. When you show views in the conversation, the person uploads the file there, from a panel, which sends you a message with the file's path and size once it is in, or asks the person to tell you. Otherwise give them its link, if it gives one, which works either way: they upload the file from their browser. It goes straight into the draft. Never retype their data in `files`, `edits` or the program.
2. When they say it is there, or the panel tells you, look at it in a program: `builder.list_files()`, and the file's first lines with `builder.read_file(path=..., limit=20)`. Let the program read the rest and answer only what you need, such as its columns and a few counts: the file doesn't pass through you.
3. Write the app to fit the data. Then let the app read it: `builder.check()` runs the rules on it, and the app's queries, `app.<query>()`, answer about it on the preview.

## Changing an app that is live

The same steps, from step 3. The draft starts as a copy of the live version: `builder.list_files()` shows it, `builder.read_file(path)` reads a file, and `builder.delete_file(path)` removes one. `builder.discard()` throws away what isn't published, and goes back to the live version.

When the person says the live app failed, or gives you an error id such as `e-1a2b3c4d5e6f`, read the error first with `builder.read_error(error)`: see `docs("publishing", "When the live app fails")`.

When the person wants an earlier version back, call `builder.restore(version)`, try it, then publish it: see `docs("publishing", "Restoring an earlier version")`.

## What agents get wrong

- **Publishing too early.** Don't publish before `builder.check()` and `builder.test()` pass, before the person saw what `builder.check()` says changes, and before they said what the first data is: see `docs("start", "First data")`.
- **Saying a view looks right unseen.** Don't, unless someone looked at it: see `docs("views", "Looking at it")`.
- **Stopping at an error.** Each one says what was wrong and what to call next. But when the same failure comes back after a fix, tell the person what blocks it and what you tried, instead of looping: they are waiting.
- **Working around what Cliquet can't do yet.** Stop and say so: see `docs("app", "Not possible yet: stop and say so")`.
- **Building a view without asking.** Offer one in step 1 instead, and write it only when the person wants it or didn't decline the overview you offered.
- **Talking like a developer.** Most people who ask for an app don't write code. Tell them what they can do, in their words: no endpoint, MCP, token, server or function name unless they used it first. When they must copy an address into their assistant, say what it is for in one sentence.
