"""Score a run's saved builds again, with the current scorer, and write its summary again.

Each run file holds what the scores need: the transcript and the app as it ended. The judge's
verdict is kept as it was, unless `--judge` names a model to judge each last message again:
rescoring starts no server, and calls no model but that one.
"""

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from evals.build import judge
from evals.case import load_cases
from evals.report import write_summary
from evals.scores import final_message, score, steps


def rescore(out: Path, judge_model: str | None = None) -> str:
    """Score every build in `out`/runs again, write each back, and write the summary. With
    `judge_model`, that model judges each build's last message again."""
    cases = {case.name: case for case in load_cases()}
    records: list[dict[str, Any]] = []
    for path in sorted((out / "runs").glob("*.json")):
        record = json.loads(path.read_text())
        if judge_model:
            last = final_message(steps(record["messages"]))
            record["judge"] = asyncio.run(judge(last, judge_model))
        record["scores"] = {
            **score(record, cases[record["case"]]),
            "followable": (record.get("judge") or {}).get("pass"),
        }
        path.write_text(json.dumps(record, indent=1, ensure_ascii=False) + "\n")
        records.append(record)
    if not records:
        raise ValueError(f"No run in {out / 'runs'}: pass the folder evals.run wrote.")
    summary = out / "summary.json"
    if summary.exists():
        meta = json.loads(summary.read_text())["meta"]
        if judge_model:
            meta["judge_model"] = judge_model
    else:
        first = records[0]
        meta = {
            **{key: first[key] for key in ("model", "person_model", "guides")},
            "started": min(record["started"] for record in records),
            "repeat": max(record["repeat"] for record in records),
            "judge_model": judge_model,
        }
    return write_summary(out, meta, records)


def main(argv: list[str]) -> int:
    """Rescore the run folder given on the command line."""
    parser = argparse.ArgumentParser(prog="python -m evals.rescore", description=__doc__)
    parser.add_argument("out", type=Path, help="a folder evals.run wrote, with runs/ inside")
    parser.add_argument("--judge", metavar="MODEL", help="judge each last message again")
    args = parser.parse_args(argv)
    print(rescore(args.out, args.judge))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
