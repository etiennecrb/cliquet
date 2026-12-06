"""build_app: one call writes the draft, then runs a program over the builder's functions and
the draft's own, on the local executor's sandbox, as an assistant reaches it over MCP."""

import ast
import contextlib
import json
import re
from collections.abc import Generator
from typing import Any

import anyio
import pytest
from fastmcp import Client as BuilderClient
from mcp_types import CallToolResult, ImageContent, TextContent

from cliquet import screenshot
from cliquet.errors import AppFailed
from cliquet.execution import WRONG_ARGUMENTS, Call, Namespace, Raised, signatures
from cliquet.limits import MAX_QUERY_ANSWER
from cliquet.screens import FORMAT
from cliquet_server import executor as executor_module
from cliquet_server.apps import Apps
from cliquet_server.builder import Builder, docs
from cliquet_server.builder.errors import no_such_app
from cliquet_server.builder.files import NO_NEW
from cliquet_server.builder.programs import (
    MAX_CLICKED_RESULT,
    NAME,
    BuildRun,
    Built,
    clicked_call,
    kept_call,
    stubs,
)
from cliquet_server.builder.server import BUILD_APP
from cliquet_server.builder.steps import STEPS
from cliquet_server.executor import SandboxError
from cliquet_server.limiter import Limited, Limits
from cliquet_server.programs import CallerSandbox
from cliquet_server.settings import Settings

from .server_helpers import built, draft_files, me_server
from .test_server_trying import STEPS as TILL_STEPS

pytestmark = [pytest.mark.sandbox, pytest.mark.slow]

needs_browser = pytest.mark.skipif(
    screenshot.find_browser() is None, reason="needs a Chrome, Chromium or Edge"
)

COUNT_QUERY = '''

@shop.query(roles=["owner", "staff"])
def movement_count(ctx: QueryContext) -> int:
    """How many stock movements there are."""
    return len(_read(MOVEMENTS))
'''

BROKEN_QUERY = '''

@shop.query(roles=["owner", "staff"])
def broken(ctx: QueryContext) -> int:
    """A query whose code fails."""
    return 1 // len([])
'''


def build_app(apps: Apps, limits: Limits | None = None, **arguments: Any) -> CallToolResult:
    """One call of build_app, as etienne, who builds, over MCP: its answer, a refusal too."""

    async def main() -> CallToolResult:
        async with BuilderClient(me_server(apps, limits=limits)) as client:
            return await client.call_tool("build_app", arguments, raise_on_error=False)

    return anyio.run(main)


def texts(answer: CallToolResult) -> list[str]:
    """The answer's text blocks, in order."""
    return [part.text for part in answer.content if isinstance(part, TextContent)]


def source(builder: Builder, app: str = "shop") -> str:
    return draft_files(builder.drafts, "etienne", app)["app.py"].decode()


def test_one_call_edits_a_file_checks_the_draft_and_runs_its_tests(
    shop, apps: Apps, builder: Builder
) -> None:
    old = '"""Stock for a small tea shop: products, deliveries and sales, kept by an agent."""'
    new = '"""Stock for a small tea shop, kept by an agent."""'
    code = (
        "checked = builder.check()\n"
        'tested = builder.test() if checked["ok"] else None\n'
        '{"ok": checked["ok"], "problems": checked["problems"], '
        '"passed": tested and tested["passed"]}'
    )

    answer = build_app(
        apps, app="shop", edits=[{"path": "app.py", "old": old, "new": new}], code=code
    )

    assert built(answer) == {"ok": True, "problems": [], "passed": True}
    assert "Edited app.py: 1 replaced, now " in texts(answer)[1]
    assert new in source(builder) and old not in source(builder)


def test_edit_file_takes_old_then_new_by_position(shop, apps: Apps, builder: Builder) -> None:
    old = '"""Stock for a small tea shop: products, deliveries and sales, kept by an agent."""'
    new = '"""Stock for a small tea shop, kept by an agent."""'
    # Without `new`, refused before anything runs: the published app gets no draft for it.
    refused = build_app(apps, app="shop", code="builder.edit_file('app.py', old='x')")
    assert refused.is_error and f"ValueError: {NO_NEW}" in texts(refused)[0]
    assert not builder.drafts.exists("etienne", "shop")

    answer = build_app(apps, app="shop", code=f'builder.edit_file("app.py", {old!r}, {new!r})')

    assert not answer.is_error, texts(answer)
    assert new in source(builder) and old not in source(builder)
    # Without `new`, nothing is written, by position or by name.
    for code in (
        f'builder.edit_file("app.py", {new!r})',
        f"builder.edit_file('app.py', old={new!r})",
    ):
        refused = build_app(apps, app="shop", code=code)
        assert refused.is_error and f"ValueError: {NO_NEW}" in texts(refused)[0], code
        assert new in source(builder)
    # By name, in any order, as before.
    code = f'builder.edit_file(path="app.py", new={old!r}, old={new!r})'
    assert not build_app(apps, app="shop", code=code).is_error
    assert old in source(builder) and new not in source(builder)


def test_an_edit_that_can_t_be_applied_writes_nothing_and_runs_nothing(
    shop, apps: Apps, builder: Builder
) -> None:
    # The draft of a published app starts as a copy of its live version.
    builder.list_files("etienne", "shop")
    before = draft_files(builder.drafts, "etienne", "shop")

    answer = build_app(
        apps,
        app="shop",
        files={"instructions.md": "x"},
        edits=[{"path": "app.py", "old": "not in the file", "new": "x"}],
        code="builder.write_file(path='data/more.txt', content='y')",
    )

    assert answer.is_error
    (said,) = texts(answer)
    assert said.startswith("The edit of app.py, change 2, was refused, so nothing was written")
    assert draft_files(builder.drafts, "etienne", "shop") == before
    # An edit must take edit_file's arguments: one that doesn't names it.
    answer = build_app(apps, app="shop", edits=[{"path": "app.py", "new": "x", "olde": "y"}])
    assert answer.is_error and texts(answer)[0].startswith("Edit 1 was refused")
    assert draft_files(builder.drafts, "etienne", "shop") == before
    # An edit without `new` is refused, as edit_file refuses it.
    answer = build_app(
        apps, app="shop", files={"instructions.md": "x"}, edits=[{"path": "app.py", "old": "a"}]
    )
    assert answer.is_error and NO_NEW in texts(answer)[0]
    assert "nothing was written" in texts(answer)[0]
    assert draft_files(builder.drafts, "etienne", "shop") == before


def test_files_on_an_app_that_doesn_t_exist_name_builder_create(
    apps: Apps, builder: Builder
) -> None:
    refused = build_app(apps, app="books", files={"data/a.csv": "a\n"})
    assert refused.is_error and 'code="builder.create()"' in texts(refused)[0]

    made = build_app(apps, app="books", code='builder.create()["files"]')
    assert "app.py" in built(made)
    written = build_app(apps, app="books", files={"data/a.csv": "a\n"})
    assert built(written) is None and texts(written)[1] == "Wrote data/a.csv: 2 bytes."
    assert draft_files(builder.drafts, "etienne", "books")["data/a.csv"] == b"a\n"
    assert build_app(apps, app="books").is_error


def test_a_program_that_made_no_call_says_why_it_may_have_done_nothing(shop, apps: Apps) -> None:
    quoted = (
        "Your program's answer is a string holding a program, which didn't run: send the code "
        "itself, not quoted."
    )
    # Its answer stays as it is, with the notices after it.
    missing = build_app(apps, app="dummy", code="1")
    assert built(missing) == 1 and texts(missing)[1:] == [no_such_app("dummy")]
    both = build_app(apps, app="dummy", code='"builder.create()"')
    assert built(both) == "builder.create()"
    assert texts(both)[1:] == [f"{no_such_app('dummy')}\n{quoted}"]
    assert apps.database.app("etienne", "dummy") is None

    string = build_app(apps, app="shop", code='"x = app.stock()[0]"')
    assert texts(string)[1:] == [quoted]
    # Text that calls none of the program's functions, and a program that made a call, are
    # answered as they are.
    for code in ('"app"', "\"print('builder')\"", '"Call builder.check()."', "1"):
        assert len(texts(build_app(apps, app="shop", code=code))) == 1, code
    called = build_app(apps, app="shop", code='builder.list_files()\n"builder.create()"')
    assert len(texts(called)) == 1


def test_a_program_that_checks_says_check_s_warnings_once(
    shop, apps: Apps, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(executor_module, "no_browser", lambda: screenshot.NO_BROWSER)
    said = (
        f"Screenshots and clicks can't be taken on this server: {screenshot.NO_BROWSER} Until "
        "then, you can't see the app's views. Tell the person."
    )

    # Even when its answer leaves check's out, and however many times it checks.
    answer = build_app(apps, app="shop", code="builder.check()\nbuilder.check()\n1")
    assert built(answer) == 1
    assert texts(answer)[-1].count(said) == 1
    # A program that doesn't check is told nothing.
    assert said not in texts(build_app(apps, app="shop", code="builder.list_files()\n1"))[-1]


def test_a_program_calls_a_function_it_just_added_on_the_preview(
    shop, apps: Apps, builder: Builder
) -> None:
    code = (
        'text = builder.read_file(path="app.py")["text"]\n'
        f'builder.write_file(path="app.py", content=text + {COUNT_QUERY!r})\n'
        "before = app.movement_count()\n"
        'app.record_sale(sku="TEA-SEN", quantity=1, receipt="R-0950")\n'
        "try:\n"
        '    app.record_sale(sku="TEA-SEN", quantity=100000, receipt="R-0951")\n'
        "    refused = None\n"
        "except Refused as error:\n"
        "    refused = str(error)\n"
        '{"before": before, "after": app.movement_count(), "refused": refused}'
    )

    answer = build_app(apps, app="shop", code=code, role="staff")

    got = built(answer)
    assert got["after"] == got["before"] + 1 and got["refused"]
    notices = texts(answer)[1]
    assert notices.startswith("A preview of shop started, on a copy of the current data")
    # On the preview only: the live data is as it was.
    assert (
        "R-0950"
        not in apps.repo("etienne", "shop").data(["movements.csv"])["movements.csv"].decode()
    )
    # Only the draft's functions: one it lacks, and a view, say what to do instead.
    missing = build_app(apps, app="shop", code="app.nothing()", role="staff")
    assert "The draft has no function app.nothing" in texts(missing)[0]
    view = build_app(apps, app="shop", code="app.till()", role="staff")
    assert "till is a view" in texts(view)[0]


def test_a_program_gives_arguments_by_position_or_by_name(
    shop, apps: Apps, builder: Builder
) -> None:
    code = (
        "def units():\n"
        '    return [one["quantity"] for one in app.stock() if one["sku"] == "TEA-SEN"][0]\n'
        "before = units()\n"
        'builder.write_file("instructions.md", content="kept")\n'
        'app.record_sale("TEA-SEN", 2, receipt="R-0950")\n'
        '[builder.read_file("instructions.md")["text"], before - units()]'
    )

    answer = build_app(apps, app="shop", code=code, role="staff")

    assert built(answer) == ["kept", 2]
    # The draft's functions are named on the server, from the draft as it is: too many values,
    # or one given twice, says the call to write.
    record_as = (
        "app.record_sale takes sku, quantity, receipt: "
        "call it as app.record_sale(sku=..., quantity=..., receipt=...)."
    )
    too_many = build_app(apps, app="shop", code='app.record_sale("A", 1, "R", 2)', role="staff")
    said = texts(too_many)[0]
    assert f"TypeError: app.record_sale takes at most 3 by position, and got 4. {record_as}" in said
    assert '1. line 1: app.record_sale("A", 1, "R", 2) <- this one raised' in said
    twice = build_app(apps, app="shop", code='app.record_sale("A", sku="B")', role="staff")
    assert f"app.record_sale got sku both by position and by name. {record_as}" in texts(twice)[0]
    # One the role may not call has no order to name them by: refused, never dropped.
    owners = build_app(apps, app="shop", code='app.sales("2026-11")', role="staff")
    unnamed = "TypeError: app.sales got values by position that couldn't be named, so it "
    assert f"{unnamed}wasn't called. Call app.sales with each argument named." in texts(owners)[0]
    # Nor does a step that a call reached with values unnamed, as from an older interpreter.
    run = BuildRun(builder, None, "etienne", "shop", None, Built())
    refused = run.answer(Call(NAME, "edit_file", {}, 1, ("app.py", "a", "b")))
    assert refused == Raised(
        WRONG_ARGUMENTS,
        "builder.edit_file got values by position that couldn't be named, so it wasn't "
        "called. builder.edit_file takes path, old=..., new, replace_all=..., "
        "first_line=..., last_line=..., first_text=..., last_text=..., size=...: call it as "
        "builder.edit_file(path=..., new=...).",
    )
    # The builder's own are checked before the program runs.
    wrong = build_app(apps, app="shop", code='builder.delete_file("a", "b")')
    said = texts(wrong)[0]
    assert "Too many positional arguments to `builder.delete_file`: expected 1, got 2" in said
    assert "builder.delete_file takes path: call it as builder.delete_file(path=...)." in said


def test_a_failed_program_says_its_calls_and_line_and_its_files_stay(
    shop, apps: Apps, builder: Builder
) -> None:
    code = (
        'builder.write_file(path="instructions.md", content="kept")\n'
        "files = builder.list_files()\n"
        'builder.read_file(path="tests/missing.py")\n'
        "1"
    )

    answer = build_app(apps, app="shop", code=code)

    assert answer.is_error
    said = texts(answer)[0]
    stopped = 'The program stopped at line 3: builder.read_file(path="tests/missing.py")'
    assert said.startswith(stopped)
    assert "ValueError: tests/missing.py isn't in the draft. Call builder.list_files()" in said
    assert "1. line 1: builder.write_file(" in said
    assert "2. line 2: builder.list_files()\n" in said
    assert '3. line 3: builder.read_file(path="tests/missing.py") <- this one raised' in said
    assert draft_files(builder.drafts, "etienne", "shop")["instructions.md"] == b"kept"


def test_what_a_program_prints_follows_its_answer_also_when_it_fails(shop, apps: Apps) -> None:
    code = 'files = builder.list_files()\nprint("listed")\nlen(files["draft"]) > 0'
    answer = build_app(apps, app="shop", code=code)
    assert built(answer) is True and texts(answer)[1] == "Printed:\nlisted\n"

    code = 'print("reading")\nbuilder.read_file(path="tests/missing.py")'
    answer = build_app(apps, app="shop", code=code)
    assert answer.is_error and texts(answer)[0].startswith("The program stopped at line 2")
    assert texts(answer)[1] == "Printed:\nreading\n"


def test_the_draft_s_code_failing_stops_the_program_and_says_why(
    shop, apps: Apps, builder: Builder
) -> None:
    text = apps.repo("etienne", "shop").code()["app.py"].decode() + BROKEN_QUERY

    answer = build_app(
        apps, app="shop", files={"app.py": text}, code="app.broken()\n1", role="owner"
    )

    assert answer.is_error
    said = texts(answer)[0]
    assert said.startswith("The program stopped at line 1: the draft's code failed in app.broken")
    assert "ZeroDivisionError" in said and "1. line 1: app.broken() <- this one raised" in said
    assert source(builder) == text


def test_an_answer_too_large_isn_t_sent_but_says_what_the_program_did(
    shop, apps: Apps, builder: Builder
) -> None:
    code = f'builder.write_file(path="tests/notes.py", content="#")\n"x" * {MAX_QUERY_ANSWER}'

    answer = build_app(apps, app="shop", files={"instructions.md": "Kept."}, code=code)

    said, notices = texts(answer)
    assert said.startswith("The program's answer is more than the 1 MB of JSON it may be")
    assert "return less, such as counts or the first few items" in said
    assert '1. line 1: builder.write_file(path="tests/notes.py", content="#")' in said
    assert notices == "Wrote instructions.md: 5 bytes."
    # What it wrote is kept, so the answer isn't an error.
    assert not answer.is_error
    assert draft_files(builder.drafts, "etienne", "shop")["tests/notes.py"] == b"#"


def test_a_program_counts_as_the_owner_s_sandbox_time(
    shop, apps: Apps, builder: Builder, monkeypatch: pytest.MonkeyPatch
) -> None:
    busy: list[int] = []
    seen: list[int] = []

    @contextlib.contextmanager
    def counted(login: str) -> Generator[None]:
        busy.append(1)
        try:
            yield
        finally:
            busy.pop()

    found = Builder.find_icons

    def finding(self: Builder, text: str) -> str:
        # A step that never reaches the sandbox itself: only the program's run counts it.
        seen.append(len(busy))
        return found(self, text)

    monkeypatch.setattr(apps, "busy", counted)
    monkeypatch.setattr(Builder, "find_icons", finding)

    assert built(build_app(apps, app="shop", code='builder.find_icons(text="film")[:6]'))
    assert seen == [1] and busy == []


def test_a_sandbox_that_fails_says_what_was_written_before(
    shop, apps: Apps, builder: Builder, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(*args: object) -> None:
        raise SandboxError("the sandbox can't be reached")

    monkeypatch.setattr(CallerSandbox, "run", failing)

    answer = build_app(apps, app="shop", files={"instructions.md": "Kept."}, code="1")

    assert answer.is_error
    said = texts(answer)[0]
    assert said.startswith("The program can't run in your sandbox: the sandbox can't be reached")
    assert "It made no call." in said
    assert (
        "build_app wrote instructions.md before the program ran: they are in the draft, so send "
        "the program again without those files and edits."
    ) in said
    assert draft_files(builder.drafts, "etienne", "shop")["instructions.md"] == b"Kept."


def test_a_step_that_fails_is_never_blamed_on_the_draft(
    shop, apps: Apps, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(*args: object) -> None:
        raise AppFailed("KeyError: 'x'", "KeyError")

    monkeypatch.setattr(Builder, "list_files", failing)

    answer = build_app(apps, app="shop", code="app.stock()\nbuilder.list_files()", role="staff")

    # Cliquet's own failure, with its fixed words.
    assert answer.is_error
    assert texts(answer)[0].startswith("Cliquet failed on this call, not the app.")
    assert "app.list_files" not in texts(answer)[0]


def test_a_program_catches_a_builder_function_s_refusal(shop, apps: Apps) -> None:
    code = (
        "try:\n"
        '    builder.read_file(path="tests/missing.py")\n'
        "except ValueError as error:\n"
        "    said = str(error)\n"
        "said"
    )

    assert "isn't in the draft" in built(build_app(apps, app="shop", code=code))


def test_a_program_that_doesn_t_fit_the_builder_s_functions_runs_nothing(
    shop, apps: Apps, builder: Builder
) -> None:
    code = 'builder.write_file(path="tests/x.py", content="x")\nbuilder.check(app="shop")'

    answer = build_app(apps, app="shop", code=code)

    assert answer.is_error and "It made no call." in texts(answer)[0]
    assert "tests/x.py" not in draft_files(builder.drafts, "etienne", "shop")


def test_builder_publish_publishes_when_every_check_passes(
    shop, apps: Apps, builder: Builder
) -> None:
    text = apps.repo("etienne", "shop").code()["app.py"].decode() + COUNT_QUERY
    code = 'published = builder.publish(remark="Count the movements")\npublished["published"]'

    answer = build_app(apps, app="shop", files={"app.py": text}, code=code)

    assert built(answer) is True
    assert apps.repo("etienne", "shop").code()["app.py"].decode() == text


def test_builder_delete_deletes_only_an_app_never_published(apps: Apps, shop) -> None:
    build_app(apps, app="books", code="builder.create()")
    deleted = build_app(apps, app="books", code='builder.delete()["deleted"]')
    assert built(deleted) is True
    assert apps.database.app("etienne", "books") is None

    refused = build_app(apps, app="shop", code="builder.delete()")
    assert refused.is_error and "delete_app" in texts(refused)[0]
    assert apps.database.app("etienne", "shop") is not None


@needs_browser
@pytest.mark.browser
def test_the_pictures_come_with_the_answer(shop, apps: Apps) -> None:
    code = (
        'shots = builder.screenshot(view="shelves", role="staff")\n'
        'clicked = builder.click(view="till", steps=[], role="staff", width=390)\n'
        '{"shots": shots, "clicked": clicked["picture"]}'
    )

    answer = build_app(apps, app="shop", code=code)

    got = built(answer)
    assert (
        got["shots"]
        == [
            "Picture 1: shelves, as wide as a conversation (768 pixels)",
            "Picture 2: shelves, as wide as a phone (390 pixels)",
        ][: len(got["shots"])]
    )
    assert got["clicked"] == "Picture 3: till, as staff, after 0 steps, at 390 pixels"
    kinds = [type(part) for part in answer.content]
    assert kinds[-6:] == [TextContent, ImageContent] * 3
    lines = [part.text for part in answer.content[-6::2] if isinstance(part, TextContent)]
    assert [line.split(".")[0] for line in lines] == [*got["shots"], got["clicked"]]


@needs_browser
@pytest.mark.browser
def test_a_click_answers_each_call_without_its_screen(shop, apps: Apps) -> None:
    code = 'clicked = builder.click(view="till", steps=steps, role="staff")\nclicked["calls"]'
    steps = json.dumps(TILL_STEPS)

    answer = build_app(apps, app="shop", code=f"steps = {steps}\n{code}")

    calls = built(answer)
    assert [call["tool"] for call in calls] == ["till", "till", "record_receipt", "till"]
    # A view is named, never laid out: its screen is the picture.
    assert all(
        set(call) == {"tool", "arguments", "error"} for call in calls if call["tool"] == "till"
    )
    (sold,) = [call for call in calls if call["tool"] == "record_receipt"]
    assert sold["error"] is None and "result" in sold
    assert len(json.dumps(calls)) < 2 * MAX_CLICKED_RESULT


def test_a_click_s_call_keeps_a_small_result_and_says_a_large_one_was_cut() -> None:
    screen = {"screen": FORMAT, "view": "till", "html": "<p>x</p>" * 1000}
    view = {"tool": "till", "arguments": {}, "error": None, "result": screen}
    assert clicked_call(view) == {"tool": "till", "arguments": {}, "error": None}
    small = {"tool": "stock", "arguments": {}, "error": None, "result": {"TEA-SEN": 11}}
    assert clicked_call(small) == small
    large = {**small, "result": ["x" * 100] * 100}
    cut = clicked_call(large)
    assert "result" not in cut and cut["cut"].startswith("Its result is more than 2,000 bytes")
    refused = {**small, "error": "Refused: out of stock", "result": None}
    assert clicked_call(refused) == {"tool": "stock", "arguments": {}, "error": refused["error"]}


def test_a_click_s_call_made_again_keeps_a_short_answer_and_cuts_a_long_one() -> None:
    short = {"call": 3, "tool": "record_receipt", "made": True, "ok": True, "text": "R-0951"}
    assert kept_call(short) == short
    long = {**short, "text": "x" * 10_000}
    cut = kept_call(long)
    assert len(cut["text"]) == MAX_CLICKED_RESULT and cut["text"].endswith("...")
    assert cut["cut"].startswith("Its answer is more than 2,000 characters")
    assert cut == {**long, "text": cut["text"], "cut": cut["cut"]}


def test_each_step_in_the_sandbox_counts_as_a_run(shop, apps: Apps, settings: Settings) -> None:
    given = Limits(calls_at_once=8, calls_per_minute=100, sandbox_runs_per_hour=3)
    code = (
        "builder.list_files()\n"
        "builder.stop_preview()\n"
        # The first call of the draft starts its preview: a run; the next isn't.
        "app.stock()\napp.stock()\n"
        "builder.check()\n"
        "try:\n"
        "    builder.check()\n"
        "    builder.check()\n"
        "except ValueError as error:\n"
        "    refused = str(error)\n"
        "refused"
    )

    said = built(build_app(apps, limits=given, app="shop", code=code, role="staff"))

    assert "3 runs in your sandbox in the last hour" in said
    with pytest.raises(Limited):
        given.sandbox_runs.take("sandbox the builder etienne")


def test_the_builder_s_functions_are_typed_from_the_table() -> None:
    text = stubs()
    for step in STEPS.values():
        assert f"    def {step.name}(self" in text
    assert "def read_file(self, path: str, offset: int = ..., limit: int | None = ...)" in text
    # The stubs parse, whatever order the steps declare their arguments in.
    ast.parse(text)
    # A call gives them by position in the table's order, up to the first required one after
    # an optional one, or the step's own `*`: then by name only.
    known = signatures((Namespace(NAME, text),))
    for step in STEPS.values():
        fields = tuple(step.arguments.model_fields)
        signature = known[f"{NAME}.{step.name}"]
        assert (*signature.parameters, *signature.keywords) == fields, step.name
        assert len(signature.parameters) == step.by_position()
    # edit_file takes `old` then `new`, by position too, as an edit reads.
    assert "def edit_file(self, path: str, old: str = ..., new: str | None = ...," in text
    assert known[f"{NAME}.edit_file"].parameters[:3] == ("path", "old", "new")
    assert "edit_file(path, ...)" in BUILD_APP
    assert 'theme: Literal["light", "dark"] = ...' in text
    assert text.endswith(f"{NAME}: _Builder\n")
    assert all(f"{name}(" in BUILD_APP for name in STEPS)
    assert "builder.overview()" in BUILD_APP


def test_the_start_guide_names_only_the_builder_s_functions() -> None:
    guide = docs.read("start")
    named = set(re.findall(rf"\b{NAME}\.(\w+)\(", guide))
    assert named and named <= set(STEPS)
    # It teaches every one, with what it takes.
    for step in STEPS.values():
        assert f"`{NAME}.{step.signature()}`" in guide, step.name
