"""Compare two runs' summary.json files: each score, before and after, per case and mode."""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from evals.report import cell


def _value(summary: dict[str, Any]) -> float | None:
    if not summary.get("n"):
        return None
    return summary["rate"] if "rate" in summary else summary["mean"]


def _change(before: dict[str, Any], after: dict[str, Any]) -> str:
    old, new = _value(before), _value(after)
    if old is None or new is None:
        return ""
    if "rate" in before:
        return f"{(new - old) * 100:+.0f} pts"
    return f"{new - old:+,.1f}"


def compare(before: dict[str, Any], after: dict[str, Any]) -> str:
    """A Markdown table per case and mode, of each score before and after."""
    lines = [
        "# Builder evals compared",
        "",
        f"- Before: guides at `{before['meta']['guides']['sha']}`, `{before['meta']['model']}`",
        f"- After: guides at `{after['meta']['guides']['sha']}`, `{after['meta']['model']}`",
    ]
    for key in sorted(set(before["groups"]) | set(after["groups"])):
        old = before["groups"].get(key, {}).get("scores", {})
        new = after["groups"].get(key, {}).get("scores", {})
        lines += [
            "",
            f"## {key}",
            "",
            "| Score | Before | After | Change |",
            "| --- | --- | --- | --- |",
        ]
        for name in dict.fromkeys([*old, *new]):
            a, b = old.get(name, {}), new.get(name, {})
            lines.append(f"| {name} | {cell(a)} | {cell(b)} | {_change(a, b)} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    """Print the comparison of two summary.json files."""
    parser = argparse.ArgumentParser(prog="python -m evals.compare", description=__doc__)
    parser.add_argument("before", type=Path, help="the baseline's summary.json")
    parser.add_argument("after", type=Path, help="the new run's summary.json")
    args = parser.parse_args(argv)
    print(compare(json.loads(args.before.read_text()), json.loads(args.after.read_text())))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
