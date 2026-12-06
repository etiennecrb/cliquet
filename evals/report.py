"""Sum up a run's builds per case and mode: rates of yes-or-no scores, means of counts."""

import json
from collections import defaultdict
from pathlib import Path
from typing import Any


def _summary(values: list[Any]) -> dict[str, Any]:
    """A score over repeats: a rate over the builds it applies to, or a mean."""
    applied = [value for value in values if value is not None]
    if not applied:
        return {"n": 0}
    if all(isinstance(value, bool) for value in applied):
        return {"rate": sum(applied) / len(applied), "yes": sum(applied), "n": len(applied)}
    return {"mean": sum(applied) / len(applied), "n": len(applied)}


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    """The summary of a run: per case and mode, how it ended and each score over repeats."""
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        groups[f"{record['case']}/{record['mode']}"].append(record)
    summary: dict[str, Any] = {}
    for key in sorted(groups):
        runs = groups[key]
        ended: dict[str, int] = defaultdict(int)
        for run in runs:
            ended[str(run["ended"])] += 1
        names = list(dict.fromkeys(name for run in runs for name in run["scores"]))
        summary[key] = {
            "runs": len(runs),
            "ended": dict(ended),
            "seconds": _summary([run["seconds"] for run in runs]),
            "tokens": _summary([(run["usage"] or {}).get("total_tokens") for run in runs]),
            "scores": {name: _summary([run["scores"].get(name) for run in runs]) for name in names},
        }
    return summary


def cell(value: dict[str, Any]) -> str:
    """One summarized score as table text."""
    if not value.get("n"):
        return "n/a"
    if "rate" in value:
        return f"{value['rate']:.0%} ({value['yes']}/{value['n']})"
    return f"{value['mean']:.1f}" if value["mean"] < 100 else f"{value['mean']:,.0f}"


def markdown(meta: dict[str, Any], summary: dict[str, Any]) -> str:
    """The summary as a Markdown report: one table, a row per score, a column per group."""
    keys = list(summary)
    names = list(dict.fromkeys(name for key in keys for name in summary[key]["scores"]))
    guides = meta["guides"]
    lines = [
        "# Builder evals",
        "",
        f"- Model: `{meta['model']}`, person: `{meta['person_model']}`, "
        f"judge: `{meta.get('judge_model') or 'none'}`",
        f"- Guides at `{guides['sha']}`{' (dirty tree)' if guides['dirty'] else ''}",
        f"- Started {meta['started']}, {meta['repeat']} repeats",
        f"- Caps per build: {meta.get('max_requests', '?')} requests, "
        f"{meta.get('max_tokens', '?')} tokens",
        "",
        "| Score | " + " | ".join(keys) + " |",
        "| --- |" + " --- |" * len(keys),
        "| ended | "
        + " | ".join(
            ", ".join(f"{how} {count}" for how, count in summary[key]["ended"].items())
            for key in keys
        )
        + " |",
    ]
    for field in ("seconds", "tokens"):
        lines.append(f"| {field} | " + " | ".join(cell(summary[k][field]) for k in keys) + " |")
    for name in names:
        values = [cell(summary[key]["scores"].get(name, {})) for key in keys]
        lines.append(f"| {name} | " + " | ".join(values) + " |")
    return "\n".join(lines) + "\n"


def write_summary(out: Path, meta: dict[str, Any], records: list[dict[str, Any]]) -> str:
    """Write summary.json and summary.md in `out`, and answer the Markdown."""
    summary = summarize(records)
    (out / "summary.json").write_text(json.dumps({"meta": meta, "groups": summary}, indent=1))
    report = markdown(meta, summary)
    (out / "summary.md").write_text(report)
    return report
