"""The eval cases: a person's brief, and what their app should hold."""

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel

CASES = Path(__file__).resolve().parent / "cases"

# What a case may expect in app.py, each a feature of the SDK.
type Feature = Literal["effect", "claims", "chart", "grid"]


class Case(BaseModel):
    """One person, what they ask for, and what their app should hold."""

    name: str
    opening: str
    brief: str
    wants_view: bool
    expects: list[Feature] = []


def load_cases(names: list[str] | None = None) -> list[Case]:
    """The cases in evals/cases, or only those named, in the order given."""
    cases = {
        path.stem: Case.model_validate(yaml.safe_load(path.read_text()))
        for path in sorted(CASES.glob("*.yaml"))
    }
    if not names:
        return list(cases.values())
    unknown = sorted(set(names) - set(cases))
    if unknown:
        raise ValueError(f"No case named {', '.join(unknown)}: pick from {', '.join(cases)}.")
    return [cases[name] for name in names]
