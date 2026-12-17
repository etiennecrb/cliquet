import json
from pathlib import Path

import anyio
import pytest
from fastmcp import Client as BuilderClient

from cliquet import Caller, screenshot
from cliquet.execution import DENIED, REFUSED, WRONG_ARGUMENTS, Call
from cliquet.tools import NoSuchRole
from cliquet_server.builder import Builder, BuilderError
from cliquet_server.builder.previews import PreviewEnded, Previews
from cliquet_server.builder.publishing import PREVIEW_ENDED
from cliquet_server.builder.trying import _not_a_function
from cliquet_server.executor import SandboxError, Scripted

from .server_helpers import (
    MIGRATION,
    OWNER,
    STAFF,
    example_data,
    failing_build,
    me_server,
    names,
    on_preview,
    published,
    stock_quantity,
)

pytestmark = [pytest.mark.browser, pytest.mark.slow]
STEPS = [
    {"fill": "Receipt", "with": "R-0900"},
    {"choose": "Product", "option": "Sencha green tea 100 g"},
    {"click": "Add to receipt"},
    {"click": "Record receipt"},
]

needs_browser = pytest.mark.skipif(
    screenshot.find_browser() is None, reason="needs a Chrome, Chromium or Edge"
)


SALE = {"sku": "TEA-SEN", "quantity": 2, "receipt": "R-0900"}
NO_PREVIEW = "The preview of shop ended during this call. Make it again: it starts a new one."
COUNT_QUERY = '''

@shop.query(roles=["owner", "staff"])
def movement_count(ctx: QueryContext) -> int:
    """How many stock movements there are."""
    return len(_read(MOVEMENTS))
'''

COUNT_ACTION = '''

class Counted(BaseModel):
    movements: int


@shop.action(roles=["owner", "staff"])
def count_movements(ctx: ActionContext) -> Counted:
    """Count the stock movements, changing nothing."""
    return Counted(movements=len(_read(MOVEMENTS)))
'''


def test_a_program_gets_an_action_s_result_on_the_preview(shop, builder: Builder) -> None:
    source = builder.read_file("etienne", "shop", "app.py")["text"]
    builder.write_file("etienne", "shop", "app.py", source + COUNT_ACTION)
    builder.start_preview("etienne", "shop")
    movements = len(example_data()["movements.csv"].decode().strip().splitlines()) - 1

    counted = on_preview(builder, "shop", "count_movements", role="staff")
    assert counted == {"ok": True, "result": {"movements": movements}}

    on_preview(builder, "shop", "record_sale", SALE, role="staff")
    again = on_preview(builder, "shop", "count_movements", role="owner")
    assert again["result"] == {"movements": movements + 1}


def test_the_first_try_starts_the_preview(shop, builder: Builder) -> None:
    files = ", ".join(f"data/{name}" for name in sorted(example_data()))
    started = f"A preview of shop started, on a copy of the current data: {files}."

    first = on_preview(builder, "shop", "stock", role="staff")
    assert first["ok"] is True, first["text"]
    assert first["notice"] == started
    assert builder.previews.find("etienne", "shop") is not None
    # The next try runs on the same preview, and says nothing of it.
    assert "notice" not in on_preview(builder, "shop", "stock", role="staff")

    builder.stop_preview("etienne", "shop")
    _, notice = builder.show_preview("etienne", "shop", "till", role="staff")
    assert notice == started


def test_start_preview_says_what_it_runs_on(shop, builder: Builder) -> None:
    started = builder.start_preview("etienne", "shop")

    sizes = {name: len(content) for name, content in example_data().items()}
    assert started["app"] == "shop"
    assert started["files"] == [
        {"path": f"data/{name}", "size": size} for name, size in sorted(sizes.items())
    ]
    assert started["link"] == "http://127.0.0.1:8800/build/shop/preview"
    assert "app.<name>(...)" in started["next"] and "preview_app" in started["next"]


def test_a_preview_keeps_its_data(shop, builder: Builder) -> None:
    head = builder.apps.repo("etienne", "shop").head()
    builder.start_preview("etienne", "shop")

    sale = on_preview(builder, "shop", "record_sale", SALE, role="staff")
    after = on_preview(builder, "shop", "stock", role="staff")

    assert sale == {"ok": True, "result": None}
    assert stock_quantity(after, "TEA-SEN") == 9
    assert builder.apps.repo("etienne", "shop").head() == head
    live = shop.runtime.query_json(STAFF, "stock", {})
    assert next(row["quantity"] for row in live if row["sku"] == "TEA-SEN") == 11


def test_the_preview_s_caller_is_the_owner(shop, builder: Builder) -> None:
    builder.start_preview("etienne", "shop")
    session = builder.previews.find("etienne", "shop")
    assert session is not None
    for role in ("owner", "staff"):
        assert session.runtime.is_owner(Caller("preview", role))
    # So the person building the app is told which commits were compared, in every role.
    asked = {"query": "stock", "since": "2020-01-01T00:00:00+00:00"}
    changed = on_preview(builder, "shop", "changes_since", asked, role="staff", on="cliquet")
    assert changed["ok"] is True, changed["text"]
    assert changed["result"]["now"] == session.runtime.store.head()


def test_every_role_shares_the_preview(shop, builder: Builder) -> None:
    builder.start_preview("etienne", "shop")

    on_preview(builder, "shop", "record_sale", SALE, role="staff")
    seen = on_preview(builder, "shop", "stock", role="owner")

    assert stock_quantity(seen, "TEA-SEN") == 9


def test_a_code_change_keeps_the_preview_data(shop, builder: Builder) -> None:
    builder.start_preview("etienne", "shop")
    on_preview(builder, "shop", "record_sale", SALE, role="staff")
    movements = example_data()["movements.csv"].decode().strip().splitlines()
    source = builder.read_file("etienne", "shop", "app.py")["text"]

    builder.write_file("etienne", "shop", "app.py", source + COUNT_QUERY)
    count = on_preview(builder, "shop", "movement_count", role="staff")
    stock = on_preview(builder, "shop", "stock", role="staff")

    assert count == {"ok": True, "result": len(movements)}
    assert stock_quantity(stock, "TEA-SEN") == 9


def test_a_preview_says_when_the_current_data_changed(builder: Builder) -> None:
    builder.create_app("etienne", "tasks")
    builder.write_file("etienne", "tasks", "data/items.csv", "name,note\nMilk,one\n")
    builder.start_preview("etienne", "tasks")
    assert "notice" not in on_preview(builder, "tasks", "items")

    builder.write_file("etienne", "tasks", "data/items.csv", "name,note\nMilk,two\n")
    after = on_preview(builder, "tasks", "items")

    # Each preview tool's answer says it, from the lookup the tool made.
    assert after["notice"] == (
        "The current data changed since this preview started. "
        "Call builder.restart_preview() to start again from it."
    )
    assert "one" in json.dumps(after["result"])

    builder.start_preview("etienne", "tasks")
    again = on_preview(builder, "tasks", "items")
    assert "notice" not in again
    assert "two" in json.dumps(again["result"])


def test_the_preview_tools_say_when_the_current_data_changed(shop, builder: Builder) -> None:
    builder.start_preview("etienne", "shop")
    shop.runtime.call(STAFF, "record_sale", SALE)

    async def main() -> None:
        async with BuilderClient(me_server(builder.apps, builder)) as client:
            shown = await client.call_tool(
                "preview_app", {"app": "shop", "view": "till", "role": "staff"}
            )
            started = await client.call_tool(
                "build_app", {"app": "shop", "code": "builder.restart_preview()"}
            )
            again = await client.call_tool(
                "preview_app", {"app": "shop", "view": "till", "role": "staff"}
            )
        assert "The current data changed" in shown.content[-1].text
        assert not any("current data changed" in part.text for part in started.content)
        assert not any("current data changed" in part.text for part in again.content)

    anyio.run(main)


def test_an_unchanged_draft_is_not_read_again(shop, builder: Builder, monkeypatch) -> None:
    builder.start_preview("etienne", "shop")
    session = builder.previews.find("etienne", "shop")
    assert session is not None
    reads: list[str] = []
    code = builder.drafts.code

    def counted(login: str, app: str) -> dict[str, bytes]:
        reads.append(app)
        return code(login, app)

    monkeypatch.setattr(builder.drafts, "code", counted)
    # The preview's own build wrote the lock: no part of the code.
    for _ in range(2):
        assert on_preview(builder, "shop", "stock", role="staff")["ok"]
    assert reads == []
    # The same code written again is read once, and not built again.
    version = session.version
    source = builder.read_file("etienne", "shop", "app.py")["text"]
    builder.write_file("etienne", "shop", "app.py", source)
    for _ in range(2):
        assert on_preview(builder, "shop", "stock", role="staff")["ok"]
    assert reads == ["shop"] and session.version == version
    # New code is read once, and the preview runs it.
    builder.write_file("etienne", "shop", "app.py", source + COUNT_QUERY)
    for _ in range(2):
        assert on_preview(builder, "shop", "movement_count", role="staff")["ok"]
    assert reads == ["shop", "shop"] and session.version != version


def test_a_draft_that_doesnt_build_is_built_once_until_written(
    shop, builder: Builder, monkeypatch
) -> None:
    builder.start_preview("etienne", "shop")
    info = builder.apps.database.app("etienne", "shop")
    assert info is not None
    client = builder.apps.executor.sandbox("etienne")
    real = type(client).put_version
    builds: list[str] = []

    def counted(self, login: str, app: str, version: str, files: dict[str, bytes]):
        builds.append(version)
        return real(self, login, app, version, files)

    monkeypatch.setattr(type(client), "put_version", counted)
    builder.write_file("etienne", "shop", "app.py", "this isn't Python\n")

    def follow_twice() -> None:
        for _ in range(2):
            with pytest.raises(BuilderError, match="can't be prepared"):
                on_preview(builder, "shop", "stock", role="staff")
        # The draft's page says why from what the preview kept, and runs the last build.
        found = builder.draft_preview(info)
        assert found is not None and "can't be prepared" in (found[1] or "")

    follow_twice()
    assert len(builds) == 1
    # A write builds it again, once.
    builder.write_file("etienne", "shop", "app.py", "this isn't Python either\n")
    follow_twice()
    assert len(builds) == 2
    # So does check_app, and the preview's next follow after it.
    assert builder.check_app("etienne", "shop")["ok"] is False
    follow_twice()
    assert len(builds) == 4
    # And run_tests, which builds it for real too.
    assert builder.run_tests("etienne", "shop")["passed"] is False
    follow_twice()
    assert len(builds) == 6


def test_a_sandbox_that_failed_a_build_is_asked_again(shop, builder: Builder, monkeypatch) -> None:
    builder.start_preview("etienne", "shop")
    source = builder.read_file("etienne", "shop", "app.py")["text"]
    builder.write_file("etienne", "shop", "app.py", source + COUNT_QUERY)
    with failing_build(builder.apps, "shop", monkeypatch) as failed:
        for _ in range(2):
            with pytest.raises(BuilderError, match="the sandbox is away"):
                on_preview(builder, "shop", "movement_count", role="staff")
        # Not the draft's fault: each follow asks the sandbox again.
        assert len(failed) == 2
    assert on_preview(builder, "shop", "movement_count", role="staff")["ok"]


def test_start_preview_starts_again(shop, builder: Builder) -> None:
    builder.start_preview("etienne", "shop")
    on_preview(builder, "shop", "record_sale", SALE, role="staff")

    builder.start_preview("etienne", "shop")
    fresh = on_preview(builder, "shop", "stock", role="staff")

    assert stock_quantity(fresh, "TEA-SEN") == 11


@needs_browser
def test_try_view_records_a_sale_in_the_preview(shop, builder: Builder) -> None:
    before = shop.runtime.query_json(STAFF, "stock", {})
    head = builder.apps.repo("etienne", "shop").head()
    builder.start_preview("etienne", "shop")

    screen = builder.try_view("etienne", "shop", "till", STEPS, role="staff")

    assert screen.png[:8] == b"\x89PNG\r\n\x1a\n"
    tools = [call["tool"] for call in screen.calls]
    assert tools == ["till", "till", "record_receipt", "till"]  # laid out again around the sale
    assert screen.error is None
    after = shop.runtime.query_json(STAFF, "stock", {})
    assert after == before
    assert builder.apps.repo("etienne", "shop").head() == head


@needs_browser
def test_try_view_says_what_a_bad_step_found(shop, builder: Builder) -> None:
    builder.start_preview("etienne", "shop")

    screen = builder.try_view("etienne", "shop", "till", [{"click": "Sell"}], role="staff")

    assert screen.error is not None
    assert screen.error.startswith("Step 1")
    assert "record receipt" in screen.error


def test_try_view_checks_its_width(shop, builder: Builder) -> None:
    with pytest.raises(BuilderError, match="320 to 1280"):
        builder.try_view("etienne", "shop", "till", STEPS, role="staff", width=100)


GRID_VIEW = """

@shop.view(roles=["owner", "staff"])
def shelf_grid(ctx: QueryContext) -> Screen:
    \"\"\"Thirty shelves in a grid.\"\"\"
    grid = {
        "columns": [
            {"field": "shelf", "header": "Shelf"},
            {"field": "units", "header": "Units", "format": "integer", "total": "sum"},
        ],
        "rows": [{"shelf": f"Shelf {n}", "units": n} for n in range(30)],
    }
    return Screen("<div data-grid='{{ grid | tojson }}'></div>", grid=grid)
"""


@needs_browser
def test_try_view_sorts_filters_and_pages_a_grid_in_the_browser(shop, builder: Builder) -> None:
    source = builder.read_file("etienne", "shop", "app.py")["text"]
    builder.write_file("etienne", "shop", "app.py", source + GRID_VIEW)
    builder.start_preview("etienne", "shop")
    steps = [{"click": "Units"}, {"click": "Units"}, {"click": "Filters"}, {"click": "Next"}]

    screen = builder.try_view("etienne", "shop", "shelf_grid", steps, role="staff", width=390)

    assert screen.error is None
    # The grid's clicks call nothing: the screen was only laid out.
    assert {call["tool"] for call in screen.calls} == {"shelf_grid"}
    assert screen.png[:8] == b"\x89PNG\r\n\x1a\n"


PRICE_LIST = """

@shop.view(roles=["owner", "staff"])
def price_list(ctx: QueryContext) -> Screen:
    \"\"\"The products' prices, each raised a euro by a click on its row.\"\"\"
    rows = [
        {"name": p["name"], "price": Decimal(p["price"]), "sku": p["sku"]}
        for p in _read(PRODUCTS)
    ]
    grid = {
        "columns": [
            {"field": "name", "header": "Product"},
            {"field": "price", "header": "Price", "format": "currency:EUR"},
        ],
        "rows": [{**row, "raised": row["price"] + 1} for row in rows],
        "actions": [
            {"call": "set_price", "label": "Raise", "icon": "plus",
             "args": {"sku": "sku", "price": "raised"}},
        ],
    }
    return Screen("<div data-grid='{{ grid | tojson }}' aria-label='Prices'></div>", grid=grid)
"""


@needs_browser
def test_try_view_calls_an_action_from_a_grid_s_row(shop, builder: Builder) -> None:
    source = builder.read_file("etienne", "shop", "app.py")["text"]
    builder.write_file("etienne", "shop", "app.py", source + PRICE_LIST)
    builder.start_preview("etienne", "shop")

    screen = builder.try_view("etienne", "shop", "price_list", [{"click": "Raise"}], role="owner")

    assert screen.error is None
    # The first row's button calls set_price through screen_call, with the row's fields, and
    # the view is laid out again.
    first = shop.runtime.query_json(OWNER, "products", {})[0]
    assert [call["tool"] for call in screen.calls] == ["price_list", "set_price", "price_list"]
    raised = screen.calls[1]["arguments"]
    assert raised["sku"] == first["sku"]
    assert float(raised["price"]) == float(first["price"]) + 1
    assert screen.calls[1]["error"] is None
    # Another row's button is reached by its name for screen readers: its label and the row's
    # first cell.
    second = shop.runtime.query_json(OWNER, "products", {})[1]
    steps = [{"click": f"Raise: {second['name']}"}]
    screen = builder.try_view("etienne", "shop", "price_list", steps, role="owner")
    assert screen.error is None
    assert screen.calls[1]["arguments"]["sku"] == second["sku"]
    # The staff may not set a price: their screen has no such button.
    staff = builder.try_view("etienne", "shop", "price_list", [{"click": "Raise"}], role="staff")
    assert staff.error is not None and 'nothing on the screen reads "Raise"' in staff.error


# A price picked from a few, in a menu in each product's cell, as only the owner may set one.
PRICE_BANDS = """

def _band(sku: str, price: str) -> None:
    products = _read(PRODUCTS)
    with open(PRODUCTS, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS[PRODUCTS], lineterminator="\\n")
        writer.writeheader()
        writer.writerows({**p, "price": price} if p["sku"] == sku else p for p in products)


@shop.action(roles=["owner"])
def band_price(ctx: ActionContext, sku: Sku, price: Literal["5.00", "20.00"]) -> None:
    \"\"\"Price a product at one of the shop's two prices.\"\"\"
    _band(sku, price)


@shop.action(roles=["owner"])
def price_dear(ctx: ActionContext, sku: Sku, dear: bool) -> None:
    \"\"\"Price a product at the shop's dear price, or its cheap one.\"\"\"
    _band(sku, "20.00" if dear else "5.00")


@shop.view(roles=["owner", "staff"])
def price_bands(ctx: QueryContext) -> Screen:
    \"\"\"Each product's price, picked from the shop's two, or ticked dear.\"\"\"
    products = _read(PRODUCTS)
    bands = {p["sku"]: "20.00" if Decimal(p["price"]) > 10 else "5.00" for p in products}
    rows = [
        {"name": p["name"], "sku": sku, "price": bands[sku], "dear": bands[sku] == "20.00"}
        for p in products
        for sku in [p["sku"]]
    ]
    grid = {
        "columns": [
            {"field": "name", "header": "Product"},
            {
                "field": "price",
                "header": "Price",
                "edit": {"call": "band_price", "arg": "price", "args": {"sku": "sku"}},
            },
            {
                "field": "dear",
                "header": "Dear",
                "edit": {"call": "price_dear", "arg": "dear", "args": {"sku": "sku"}},
            },
        ],
        "rows": rows,
    }
    return Screen("<div data-grid='{{ grid | tojson }}' aria-label='Prices'></div>", grid=grid)
"""


@needs_browser
def test_try_view_picks_a_value_in_a_grid_s_cell(shop, builder: Builder) -> None:
    source = builder.read_file("etienne", "shop", "app.py")["text"]
    builder.write_file("etienne", "shop", "app.py", source + PRICE_BANDS)
    builder.start_preview("etienne", "shop")
    first = shop.runtime.query_json(OWNER, "products", {})[0]
    other = "20.00" if float(first["price"]) < 10 else "5.00"

    # The cell is reached by its column's header and its row's first cell, and its menu offers
    # the values the action's type takes.
    steps = [{"click": f"Price: {first['name']}"}, {"click": other}]
    screen = builder.try_view("etienne", "shop", "price_bands", steps, role="owner", width=390)

    assert screen.error is None
    assert [call["tool"] for call in screen.calls] == ["price_bands", "band_price", "price_bands"]
    assert screen.calls[1]["arguments"] == {"sku": first["sku"], "price": other}
    assert screen.calls[1]["error"] is None
    # A yes/no's checkbox is ticked by its name too, and calls with its new value.
    steps = [{"click": f"Dear: {first['name']}"}]
    screen = builder.try_view("etienne", "shop", "price_bands", steps, role="owner")
    assert screen.error is None
    assert screen.calls[1]["tool"] == "price_dear" and screen.calls[1]["error"] is None
    assert screen.calls[1]["arguments"] == {"sku": first["sku"], "dear": other != "20.00"}
    # The staff may not set a price: their cell shows it, with no menu.
    steps = [{"click": f"Price: {first['name']}"}]
    staff = builder.try_view("etienne", "shop", "price_bands", steps, role="staff")
    assert staff.error is not None and "Step 1" in staff.error


# Every product ticked is raised a euro, in one change, as only the owner may, or one by its
# row's button of the same words.
RAISING = """

@shop.action(roles=["owner"])
def raise_prices(ctx: ActionContext, skus: list[Sku]) -> None:
    \"\"\"Raise these products' prices by a euro each, in one change.\"\"\"
    products = _read(PRODUCTS)
    with open(PRODUCTS, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS[PRODUCTS], lineterminator="\\n")
        writer.writeheader()
        writer.writerows(
            {**p, "price": f"{Decimal(p['price']) + 1:.2f}"} if p["sku"] in skus else p
            for p in products
        )


@shop.view(roles=["owner", "staff"])
def raising(ctx: QueryContext) -> Screen:
    \"\"\"The products, to raise one by one, or ticked and at once.\"\"\"
    grid = {
        "columns": [{"field": "name", "header": "Product"}],
        "rows": [
            {"name": p["name"], "sku": p["sku"], "raised": Decimal(p["price"]) + 1}
            for p in _read(PRODUCTS)
        ],
        "actions": [
            {"call": "raise_prices", "label": "Raise", "args": {"skus": "sku"}},
            {"call": "set_price", "label": "Raise", "args": {"sku": "sku", "price": "raised"}},
        ],
    }
    return Screen("<div data-grid='{{ grid | tojson }}' aria-label='Prices'></div>", grid=grid)
"""


@needs_browser
def test_try_view_ticks_a_grid_s_rows_and_calls_a_bulk_action(shop, builder: Builder) -> None:
    source = builder.read_file("etienne", "shop", "app.py")["text"]
    builder.write_file("etienne", "shop", "app.py", source + RAISING)
    builder.start_preview("etienne", "shop")
    first, second = shop.runtime.query_json(OWNER, "products", {})[:2]

    # Each row's box is named by the row's first cell, and the bar's button calls once with
    # the list of the rows ticked.
    steps = [
        {"click": f"Select: {first['name']}"},
        {"click": f"Select: {second['name']}"},
        {"click": "Raise"},
    ]
    screen = builder.try_view("etienne", "shop", "raising", steps, role="owner", width=390)

    assert screen.error is None
    assert [call["tool"] for call in screen.calls] == ["raising", "raise_prices", "raising"]
    assert screen.calls[1]["arguments"] == {"skus": [first["sku"], second["sku"]]}
    assert screen.calls[1]["error"] is None
    # With no row ticked, the bar is hidden, and the same words reach the first row's button.
    screen = builder.try_view("etienne", "shop", "raising", [{"click": "Raise"}], role="owner")
    assert screen.error is None
    assert screen.calls[1]["tool"] == "set_price"
    assert screen.calls[1]["arguments"]["sku"] == first["sku"]
    # The staff may not raise a price: their rows have no box.
    steps = [{"click": f"Select: {first['name']}"}]
    staff = builder.try_view("etienne", "shop", "raising", steps, role="staff")
    assert staff.error is not None and "Step 1" in staff.error


def scripted(*calls: dict) -> list[dict]:
    """The calls a script's answer lists, done unless they say their error."""
    return [{"error": None, "result": None, **call} for call in calls]


def answering(monkeypatch, builder: Builder, calls: list[dict], sent: list | None = None) -> None:
    """Make the sandbox answer a script with these calls, and keep the data it was sent."""

    def script(self, login, app, version, role, files, view, steps, width=768, theme="light"):
        if sent is not None:
            sent.append(dict(files))
        return Scripted(png=b"png", calls=calls, error=None)

    monkeypatch.setattr(type(builder.apps.executor.sandbox("etienne")), "script", script)


def test_try_view_makes_its_actions_again_on_the_preview(
    shop, builder: Builder, monkeypatch
) -> None:
    builder.start_preview("etienne", "shop")
    session = builder.previews.find("etienne", "shop")
    assert session is not None
    sent: list[dict] = []
    calls = scripted(
        {"tool": "stock", "arguments": {}},
        {"tool": "record_sale", "arguments": SALE},
        {"tool": "record_sale", "arguments": {**SALE, "receipt": "R-0901"}, "error": "Refused"},
        {"tool": "record_sale", "arguments": {**SALE, "receipt": "R-0902"}},
    )
    answering(monkeypatch, builder, calls, sent)

    tried = builder.try_view("etienne", "shop", "till", [], role="staff")

    assert sent[0]["movements.csv"] == example_data()["movements.csv"]
    assert tried.calls == calls
    # The query changes nothing, and the sandbox refused the third call: neither is made again.
    assert [(one["call"], one["tool"], one["ok"]) for one in tried.kept] == [
        (2, "record_sale", True),
        (4, "record_sale", True),
    ]
    assert "movements.csv" in tried.kept[0]["text"]
    changes = session.runtime.history(STAFF)
    assert [(one.action, one.caller, one.role) for one in changes[:2]] == [
        ("record_sale", "preview", "staff"),
        ("record_sale", "preview", "staff"),
    ]
    after = on_preview(builder, "shop", "stock", role="staff")
    assert stock_quantity(after, "TEA-SEN") == 7

    # A click on the preview while the script ran is kept too: the calls run on the data now.
    calls = scripted({"tool": "record_sale", "arguments": {**SALE, "receipt": "R-0903"}})

    def script(self, login, app, version, role, files, view, steps, width=768, theme="light"):
        session.call("staff", "record_sale", {**SALE, "receipt": "R-0904"})
        return Scripted(png=b"png", calls=calls, error=None)

    monkeypatch.setattr(type(builder.apps.executor.sandbox("etienne")), "script", script)
    raced = builder.try_view("etienne", "shop", "till", [], role="staff")
    assert [one["ok"] for one in raced.kept] == [True]
    after = on_preview(builder, "shop", "stock", role="staff")
    assert stock_quantity(after, "TEA-SEN") == 3


def test_try_view_says_when_its_clicks_were_not_kept(shop, builder: Builder, monkeypatch) -> None:
    builder.start_preview("etienne", "shop")
    # The sandbox did it, but on the preview it breaks a rule.
    answering(
        monkeypatch,
        builder,
        scripted({"tool": "record_sale", "arguments": {**SALE, "quantity": 99}}),
    )

    tried = builder.try_view("etienne", "shop", "till", [], role="staff")

    assert tried.png == b"png"
    assert [one["ok"] for one in tried.kept] == [False]
    assert tried.kept[0]["text"].startswith("Refused by: Stock never goes below zero")
    after = on_preview(builder, "shop", "stock", role="staff")
    assert stock_quantity(after, "TEA-SEN") == 11


def test_try_view_says_which_clicks_were_kept_when_the_preview_ends(
    shop, builder: Builder, monkeypatch
) -> None:
    builder.start_preview("etienne", "shop")
    session = builder.previews.find("etienne", "shop")
    assert session is not None
    calls = scripted(
        {"tool": "record_sale", "arguments": SALE},
        {"tool": "record_sale", "arguments": {**SALE, "receipt": "R-0901"}},
        {"tool": "record_sale", "arguments": {**SALE, "receipt": "R-0902"}},
    )
    answering(monkeypatch, builder, calls)
    call = session.call
    made: list[str] = []

    def stopping(role, name, arguments, **options):
        # The preview ends between the first replayed write and the second.
        if made:
            builder.stop_preview("etienne", "shop")
        made.append(arguments["arguments"]["receipt"])
        return call(role, name, arguments, **options)

    monkeypatch.setattr(session, "call", stopping)

    tried = builder.try_view("etienne", "shop", "till", [], role="staff")

    assert tried.png == b"png" and tried.calls == calls
    assert [(one["call"], one["ok"]) for one in tried.kept] == [(1, True), (2, False)]
    assert tried.kept[1]["text"] == f"It wasn't made: {NO_PREVIEW}"
    # The third call isn't made.
    assert made == ["R-0900", "R-0901"]


def test_try_view_makes_only_the_draft_s_actions_again(shop, builder: Builder, monkeypatch) -> None:
    builder.start_preview("etienne", "shop")
    session = builder.previews.find("etienne", "shop")
    assert session is not None
    before = session.data()
    calls = scripted(
        {"tool": "wipe_everything", "arguments": {}},
        {"tool": "till", "arguments": {}},
        {"tool": "history", "arguments": {}},
        {"tool": "begin_transaction", "arguments": {}},
    )
    answering(monkeypatch, builder, calls)

    tried = builder.try_view("etienne", "shop", "till", [], role="owner")

    # Nothing is made again: neither an action the draft lacks, nor a view, nor a built-in.
    assert tried.kept == []
    assert session.data() == before


def test_try_view_makes_its_actions_again_as_its_role(shop, builder: Builder, monkeypatch) -> None:
    builder.start_preview("etienne", "shop")
    answering(
        monkeypatch,
        builder,
        scripted({"tool": "set_price", "arguments": {"sku": "TEA-SEN", "price": "9.00"}}),
    )

    tried = builder.try_view("etienne", "shop", "till", [], role="staff")

    assert [one["ok"] for one in tried.kept] == [False]
    assert "set_price" in tried.kept[0]["text"]


def test_a_program_gets_refusals_as_the_app_would(shop, builder: Builder) -> None:
    builder.start_preview("etienne", "shop")

    result = on_preview(
        builder,
        "shop",
        "record_sale",
        {"sku": "POT-GLS", "quantity": 99, "receipt": "R-0900"},
        role="staff",
    )

    assert (result["ok"], result["kind"]) == (False, REFUSED)
    assert "Stock never goes below zero" in result["text"]


def test_a_program_calls_no_view_but_a_shown_view_lays_out_again(shop, builder: Builder) -> None:
    builder.start_preview("etienne", "shop")
    session = builder.previews.find("etienne", "shop")
    assert session is not None

    view = on_preview(builder, "shop", "till", role="staff")
    assert (view["ok"], view["kind"]) == (False, WRONG_ARGUMENTS)
    assert view["text"].startswith("till is a view, not a function.")
    # A shown view lays itself out again through preview_call, after each click.
    result = builder.preview_call("etienne", session.id, session.build.app_py, "till", {}, "staff")
    assert not result.is_error and result.structured_content["view"] == "till"


def test_a_program_s_calls_follow_roles(shop, builder: Builder) -> None:
    builder.start_preview("etienne", "shop")

    result = on_preview(
        builder, "shop", "set_price", {"sku": "TEA-SEN", "price": "9.00"}, role="staff"
    )

    assert (result["ok"], result["kind"]) == (False, DENIED)
    assert "set_price" in result["text"]


def test_sessions_end(shop, builder: Builder) -> None:
    build = builder.workshop.build("etienne", "shop")
    data, _ = builder.trying.trial_data(build, "etienne", "shop")
    app_py = builder.drafts.folder("etienne", "shop") / "app.py"
    previews = Previews(idle_seconds=0)
    first = previews.start("etienne", "shop", build, data, app_py, "a")
    folder = first._folder.name

    assert previews.find("etienne", "shop") is None
    assert not Path(folder).exists()
    previews.close()

    limited = Previews(limit=1)
    one = limited.start("etienne", "shop", build, data, app_py, "a")
    one_folder = one._folder.name
    limited.start("etienne", "other", build, data, app_py, "a")
    assert not Path(one_folder).exists()
    assert limited.find("etienne", "shop") is None
    again = limited.start("etienne", "other", build, data, app_py, "a")
    assert limited.get(again.id) is again
    limited.close()


def test_a_preview_ends_at_publish_and_delete(builder: Builder) -> None:
    builder.create_app("etienne", "tasks")
    builder.start_preview("etienne", "tasks")

    first = builder.publish_app("etienne", "tasks", "First version")
    assert first["published"] is True
    assert builder.previews.find("etienne", "tasks") is None
    # The answer says so, and the person's open page can.
    assert first["next"].endswith(PREVIEW_ENDED)
    assert builder.previews.ended_by_publish("etienne", "tasks")

    # With no preview running, the answer says nothing of one, and the page still says why.
    again = builder.publish_app("etienne", "tasks", "Second version")
    assert again["published"] is True
    assert PREVIEW_ENDED not in again["next"]
    assert builder.previews.ended_by_publish("etienne", "tasks")

    builder.start_preview("etienne", "tasks")
    assert not builder.previews.ended_by_publish("etienne", "tasks")
    builder.delete_app("etienne", "tasks", "tasks")
    assert builder.previews.find("etienne", "tasks") is None
    assert not builder.previews.ended_by_publish("etienne", "tasks")


def test_a_program_calls_a_draft_never_published(builder: Builder) -> None:
    builder.create_app("etienne", "tasks")
    builder.write_file("etienne", "tasks", "data/items.csv", "name,note\nMilk,one\n")
    builder.start_preview("etienne", "tasks")

    result = on_preview(builder, "tasks", "items")

    assert result["ok"] is True
    assert "Milk" in json.dumps(result["result"])


def test_a_sandbox_error_is_said(shop, builder: Builder, monkeypatch) -> None:
    builder.start_preview("etienne", "shop")

    def script(self, *args, **kwargs):
        raise SandboxError("the sandbox answered a script without its files")

    client = builder.apps.executor.sandbox("etienne")
    monkeypatch.setattr(type(client), "script", script)

    with pytest.raises(BuilderError, match="without its files"):
        builder.try_view("etienne", "shop", "till", [], role="staff")


def test_a_new_version_runs_on_the_same_runtime(shop, builder: Builder, monkeypatch) -> None:
    builder.start_preview("etienne", "shop")
    session = builder.previews.find("etienne", "shop")
    assert session is not None
    runtime = session.runtime
    closed: list[str] = []
    monkeypatch.setattr(runtime, "close", lambda: closed.append("runtime"))
    source = builder.read_file("etienne", "shop", "app.py")["text"]

    with session.using("staff") as server:
        builder.write_file("etienne", "shop", "app.py", source + COUNT_QUERY)
        count = on_preview(builder, "shop", "movement_count", role="staff")
        assert count["ok"] is True, count["text"]
        # A call that holds the old version's server still runs, on the new version.
        assert session.runtime is runtime and server.runtime is runtime
        assert server.call("stock", {}).is_error is False
    assert closed == []
    # The role's server is made again, with the new version's tools.
    with session.using("staff") as fresh:
        assert fresh is not server
        assert not fresh.call("movement_count", {}).is_error

    folder = session._folder.name
    with session.using("staff"):
        builder.stop_preview("etienne", "shop")
        assert Path(folder).exists()
    assert not Path(folder).exists()
    assert closed == ["runtime"]


def test_start_preview_says_when_it_ran_the_migration(builder: Builder) -> None:
    published(builder)
    plain = builder.start_preview("etienne", "tasks")

    builder.write_file("etienne", "tasks", "migrate.py", MIGRATION)
    migrated = builder.start_preview("etienne", "tasks")

    assert "migration" not in plain
    assert migrated["migration"] == (
        "The draft's migrate.py ran on the preview's copy of the data. The migration "
        "rewrites: items.csv. The live data is unchanged: builder.publish(remark) runs the "
        "migration on it."
    )
    assert "MILK" in json.dumps(on_preview(builder, "tasks", "items")["result"])
    assert names(builder) == ["milk", "eggs"]


def test_a_preview_says_when_the_migration_changed(builder: Builder) -> None:
    published(builder)
    builder.start_preview("etienne", "tasks")

    builder.write_file(
        "etienne", "tasks", "migrate.py", 'def migrate() -> None:\n    """Nothing."""\n'
    )
    notice = on_preview(builder, "tasks", "items")["notice"]

    assert "migrate.py changed" in notice
    assert "builder.restart_preview()" in notice


def test_a_closed_preview_says_it_ended(shop, builder: Builder) -> None:
    builder.start_preview("etienne", "shop")
    session = builder.previews.find("etienne", "shop")
    assert session is not None
    with pytest.raises(NoSuchRole), session.using("boss"):
        pass
    with pytest.raises(NoSuchRole), session.using(None):
        pass

    builder.stop_preview("etienne", "shop")

    with pytest.raises(PreviewEnded):
        session.data()
    with pytest.raises(PreviewEnded):
        session.call("staff", "stock", {})


def test_a_draft_s_own_function_named_like_a_tool_is_called_on_the_preview() -> None:
    manifest = {
        "actions": [{"name": "ask_for_file", "file_argument": None}],
        "queries": [],
        "views": [],
    }
    # The draft's own action of that name is called; the tool, on cliquet, takes no file here.
    assert _not_a_function(manifest, Call("app", "ask_for_file", {"text": "x"}, 1)) is None
    told = _not_a_function(manifest, Call("cliquet", "ask_for_file", {"action": "x"}, 1))
    assert told is not None and told.startswith("The preview takes no file")
    plain = {"actions": [], "queries": [], "views": []}
    told = _not_a_function(plain, Call("app", "ask_for_file", {"action": "x"}, 1))
    assert told is not None and told.startswith("The preview takes no file")


def test_a_preview_says_it_can_t_pass_an_inbox_item_s_file() -> None:
    manifest = {
        "actions": [{"name": "attach", "file_argument": "contract"}],
        "queries": [],
        "views": [],
    }
    item = Call("app", "attach", {"contract": "inbox:ticket:i-41/contract.pdf"}, 1)
    assert _not_a_function(manifest, item) == (
        "A preview can't pass an inbox item's file to an action, so app.attach wasn't called. "
        "Try it in the app's tests, with builder.test(), adding the item by "
        "`connection.inbox_add(..., files=...)` then passing `inbox:<key>/<file name>`, or on "
        "the live app once published."
    )
    # Any other file is refused as before.
    upload = Call("app", "attach", {"contract": "upload:3f2a"}, 1)
    assert _not_a_function(manifest, upload) == (
        "The preview takes no file, so app.attach wasn't called. Try it in the app's tests, "
        "where `call` takes a file's bytes or a Path, with builder.test()."
    )
