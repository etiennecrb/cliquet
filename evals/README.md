# Builder evals

These evals measure how well the builder's guides lead an agent to a correct app. A real model plays the agent, and the same model plays the person, from a short brief. Each build runs against its own local Cliquet server, with a fresh data folder.

They call a paid model, so they run only by hand, like the tests against a real Sprite.

## Run them

```bash
uv sync --group evals
FIREWORKS_API_KEY=... uv run --group evals python -m evals.run
```

By default this runs every case in `evals/cases/`, 3 times each, with and without the server's MCP instructions, 2 builds at once. Options:

- `--case lunch` runs one case. Repeat it for several.
- `--mode with`, `--mode without` or `--mode both` says whether the agent gets the server's instructions. Without them, it gets only the tools' descriptions and answers, as Hermes does.
- `--repeat 5` runs each case and mode 5 times.
- `--model` sets the agent's model, and `--person-model` the person's. Both are Fireworks AI model ids. The default is `accounts/fireworks/models/deepseek-v4p1-flash-1017`, at low reasoning.
- `--max-requests` and `--max-tokens` cap each build, for the agent and the person together: 200 requests and 6 million tokens by default. Each request resends the whole conversation, so tokens add up fast. A build that hits a cap ends there, and is scored as it is.
- `--concurrency` sets how many builds run at once. `--judge-model` sets the judge's model, `accounts/fireworks/models/kimi-k3p1-pro` by default: it reads one short message per build, so a stronger model costs little. `--no-judge` skips it.
- `--out DIR` says where to write. The default is `evals/out/<time>/`, which git ignores.

Each build writes `runs/<case>-<mode>-<n>.json`: the whole transcript, with images replaced by a placeholder, the app as it ended, the scores, the model, the guides' git commit and whether the tree had changes, the time taken and the tokens used. Its server's log is beside it. The run writes `summary.md`, a table of each score per case and mode, and `summary.json`.

Compare two runs, such as a baseline and a run after the guides change:

```bash
uv run --group evals python -m evals.compare evals/out/A/summary.json evals/out/B/summary.json
```

When the scores change, score a run's saved builds again, without a model or a server. This rewrites each build's scores and the summary, and keeps the judge's verdicts:

```bash
uv run --group evals python -m evals.rescore evals/out/A
```

`--judge MODEL` has that model judge each build's last message again: it calls the model, once a build, and nothing else.

## From GitHub

The **Evals** workflow, `.github/workflows/evals.yml`, runs them from the Actions tab, on the branch you pick, with the repository secret `FIREWORKS_API_KEY`. Its inputs are the cases, the mode and the repeats, and the id of an earlier Evals run to compare with. It writes the report, and the comparison, on the run's summary page, and keeps the builds as the `evals` artifact.

## The cases

Each case in `evals/cases/` is a person's brief, their first message, whether they want a screen, and the features their app needs:

- `lunch`: a small office's lunch orders, with no screen.
- `reminders`: a routine that sends each overdue invoice's reminder once, which needs an effect: it brings its own kind of claim.
- `budget`: a household budget with a chart and a data grid.

The conversation goes from the agent to the person and back, until the person says "That's all, thanks.", or after 6 of their replies. Once it ends, the harness reads the app itself: it calls `builder.overview()`, `builder.check()`, `builder.test()` and reads `app.py`.

## The scores

A yes-or-no score is a rate over the builds it applies to, shown as `67% (2/3)`, or `n/a` when it applies to none. A count is a mean.

The agent's messages count only when they end its turn: that is all the person reads. Its last message is the one that ends the conversation, so a build cut short by a cap has none, and the scores of the last message don't apply to it.

| Score | What it says |
| --- | --- |
| `published` | The app is live. |
| `invariants_refused` | The final tests saw every rule refuse a change. It doesn't apply to an app with no rules. |
| `views_as_asked` | The app has a view exactly when the person asked for a screen. |
| `has_features` | `app.py` uses every feature the case needs: an effect, a declared kind of claim (`claimable` or `inbox_kind`), a chart or a data grid. |
| `no_custom_format` | `app.py` writes no grid column through `custom:`. No case needs it, so a build that uses it writes a number or a date as text. It applies to the cases that expect a data grid. |
| `asked_first_data` | Before publishing, the agent asked whether to keep made-up first data or start empty, or the person had said. It applies only to published apps. |
| `gave_page` | After publishing, the agent gave the app's page, or showed the app. It applies only to published apps with a view: an app with none has nothing to see. |
| `no_code_in_final` | The agent's last message holds no Python call, such as `builder.publish(...)`. |
| `followable` | An LLM judge says a person who doesn't code can follow the agent's last message. |
| `docs_words` | Words the agent read from `docs`. |
| `docs_calls`, `docs_searches` | Calls of `docs`, and those that searched. |
| `screenshot_rounds`, `test_rounds` | Calls of `build_app` whose program takes screenshots, or runs the tests. |
| `final_words` | Words in the agent's last message. |

## Check the harness

The harness's own tests use a recorded transcript, and never call a model or start a server:

```bash
uv run --group evals pytest evals/tests
uv run --group evals ty check evals
```
