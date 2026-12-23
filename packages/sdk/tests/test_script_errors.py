"""What a scripted step says when it can't use its control, without a browser."""

from types import SimpleNamespace
from typing import Any, cast

import pytest

from cliquet.screenshot import Browser
from cliquet.script import _nothing, _run_step


@pytest.mark.parametrize(
    "step",
    [{"click": "Name"}, {"fill": "Name", "with": "Jam"}, {"choose": "Name", "option": "Jam"}],
    ids=["click", "fill", "choose"],
)
@pytest.mark.parametrize(
    ("found", "said"),
    [
        ({"error": "the screen's frame can't be reached"}, "the screen's frame can't be reached"),
        ({"found": False, "seen": ["Tea"]}, 'nothing on the screen reads "Name". It has: "Tea".'),
        ({"found": True, "disabled": True}, '"Name" is disabled. Fill what it needs first.'),
    ],
    ids=["unreached", "nothing", "disabled"],
)
def test_a_step_says_why_it_can_t_use_its_control(
    step: dict[str, Any], found: dict[str, Any], said: str
) -> None:
    # The page answers where the control is: this browser can only be asked.
    browser = cast(Browser, SimpleNamespace(evaluate=lambda expression: found))
    assert _run_step(browser, 3, step) == f"Step 3: {said}"


def test_a_step_that_finds_nothing_suggests_a_text_a_few_letters_off() -> None:
    seen = ["record receipt", "add to receipt", "record receipt", "tea"]
    said = _nothing(2, "Recrod receipt", seen)
    assert said == (
        'Step 2: nothing on the screen reads "Recrod receipt". Did you mean "record receipt"? '
        'It also has: "add to receipt", "tea".'
    )
    assert (
        _nothing(1, "Sell", ["tea"]) == 'Step 1: nothing on the screen reads "Sell". It has: "tea".'
    )
