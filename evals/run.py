"""Run the builder evals: each case, in each mode, a few times, then write a summary."""

import argparse
import asyncio
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from evals.build import DEFAULT_MODEL, JUDGE_MODEL, Mode, Options, run_build
from evals.case import Case, load_cases
from evals.report import write_summary
from evals.server import ROOT


def guides_version() -> dict[str, Any]:
    """The commit the guides come from, and whether the tree has changes on top of it."""
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.strip()
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    return {"sha": sha, "dirty": bool(status.strip())}


def parse(argv: list[str]) -> argparse.Namespace:
    """The command line's options."""
    parser = argparse.ArgumentParser(prog="python -m evals.run", description=__doc__)
    parser.add_argument("--case", action="append", help="a case's name; repeat for several")
    parser.add_argument("--mode", choices=["with", "without", "both"], default="both")
    parser.add_argument("--repeat", type=int, default=3, help="builds per case and mode")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="the builder agent's model")
    parser.add_argument("--person-model", help="the person's model; the builder's by default")
    parser.add_argument("--concurrency", type=int, default=2, help="builds at once")
    parser.add_argument("--max-requests", type=int, default=Options.max_requests)
    parser.add_argument("--max-tokens", type=int, default=Options.max_tokens)
    parser.add_argument("--judge-model", default=JUDGE_MODEL, help="the judge's model")
    parser.add_argument("--no-judge", action="store_true", help="skip the LLM judge")
    parser.add_argument("--out", type=Path, help="where to write; evals/out/<time> by default")
    return parser.parse_args(argv)


async def main(argv: list[str]) -> int:
    """Run the builds the options ask for, and write each record and the summary."""
    args = parse(argv)
    os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")
    if not os.environ.get("FIREWORKS_API_KEY"):
        print("Set FIREWORKS_API_KEY to call Fireworks AI.", file=sys.stderr)
        return 2
    cases = load_cases(args.case)
    modes: list[Mode] = ["with", "without"] if args.mode == "both" else [args.mode]
    options = Options(
        model=args.model,
        person_model=args.person_model or args.model,
        max_requests=args.max_requests,
        max_tokens=args.max_tokens,
        judge_model=None if args.no_judge else args.judge_model,
    )
    started = datetime.now(UTC)
    out = args.out or ROOT / "evals" / "out" / started.strftime("%Y%m%d-%H%M%S")
    (out / "runs").mkdir(parents=True, exist_ok=True)
    guides = guides_version()
    limit = asyncio.Semaphore(args.concurrency)

    async def one(case: Case, mode: Mode, repeat: int) -> dict[str, Any]:
        async with limit:
            print(f"start {case.name}/{mode} #{repeat}", flush=True)
            record = await run_build(case, mode, repeat, options, out / "runs", guides)
            print(f"done  {case.name}/{mode} #{repeat}: {record['ended']}", flush=True)
            return record

    records = await asyncio.gather(
        *(
            one(case, mode, repeat)
            for case in cases
            for mode in modes
            for repeat in range(1, args.repeat + 1)
        )
    )
    meta = {
        "model": options.model,
        "person_model": options.person_model,
        "judge_model": options.judge_model,
        "guides": guides,
        "started": started.isoformat(timespec="seconds"),
        "repeat": args.repeat,
        "max_requests": options.max_requests,
        "max_tokens": options.max_tokens,
    }
    print(write_summary(out, meta, records))
    print(f"Wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
