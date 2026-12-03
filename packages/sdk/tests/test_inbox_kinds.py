"""The kinds of item an app's inbox takes, as the SDK declares them and its manifest lists and
checks them."""

from datetime import UTC, datetime, timedelta

import pytest
from conftest import WriteApp, module_name
from pydantic import ValidationError

import cliquet
from cliquet import ActionContext, App, Claimable, InboxItem
from cliquet.app import InboxKind
from cliquet.errors import AppError
from cliquet.functions import app_functions
from cliquet.manifest import build_manifest, load_app
from cliquet.runtime import Refusal
from cliquet.testing import InvalidArguments, given

# Customer requests, from a helpdesk's tickets that a collector adds and intake turns into
# requests, and from a ticket's status changes, which a handler copies with no agent.
DESK = """
\"\"\"Customer requests, from a helpdesk's tickets.\"\"\"

from datetime import timedelta

from cliquet import ActionContext, App, InboxItem

desk = App("desk", files=["requests.csv"], roles=["collector", "intake", "owner"])

REQUEST = desk.claimable("request", "A customer request, by its id", roles=["intake"])


@desk.action(roles=["collector", "intake"])
def copy_status(ctx: ActionContext, item: InboxItem) -> None:
    \"\"\"Copy a ticket's new status onto its request.\"\"\"
    with open("requests.csv", "a") as requests:
        requests.write(f"{item.id},{item.fields['status']}\\n")


TICKET = desk.inbox_kind(
    "ticket",
    "A helpdesk ticket, as the helpdesk sent it",
    add=["owner", "collector"],
    roles=["intake", "owner"],
)
STATUS = desk.inbox_kind(
    "status",
    "A ticket's status change",
    add=["collector"],
    roles=["intake"],
    wait=timedelta(hours=4),
    handler=copy_status,
)


@desk.action(roles=["intake"], claims={"ticket": TICKET}, completes={"ticket": TICKET})
def open_request(ctx: ActionContext, ticket: str, summary: str) -> None:
    \"\"\"Turn a ticket into a request.\"\"\"
    with open("requests.csv", "a") as requests:
        requests.write(f"{ticket},{summary}\\n")
"""

# The same app, as it was before its inbox.
NO_INBOX = DESK.replace(
    DESK[DESK.index("TICKET = ") : DESK.index('\n\n\n@desk.action(roles=["intake')], ""
).replace(', claims={"ticket": TICKET}, completes={"ticket": TICKET}', "")


def manifest(write_app: WriteApp, source: str) -> dict:
    path = write_app(source)
    return build_manifest(path, module_name(path))


def problems(write_app: WriteApp, source: str) -> str:
    with pytest.raises(AppError) as error:
        manifest(write_app, source)
    return str(error.value)


def test_a_kind_is_declared_and_is_a_kind_of_claim() -> None:
    app = App("desk", files=["requests.csv"], roles=["collector", "intake"])

    @app.action(roles=["collector"])
    def apply(ctx: ActionContext, item: InboxItem) -> None:
        """Apply an item."""

    ticket = app.inbox_kind("ticket", "A ticket", add=["collector"], roles=["intake"])
    status = app.inbox_kind(
        "status", "A status", add=["collector"], roles=["intake"], wait=timedelta(0), handler=apply
    )
    assert ticket == InboxKind("ticket", "A ticket", ("intake",), None, None, ("collector",))
    assert ticket.wait == timedelta(days=1) and ticket.handler is None
    assert (status.wait, status.handler) == (timedelta(0), apply)
    assert isinstance(ticket, Claimable)
    assert app.inbox_kinds == [ticket, status]
    assert app.claimables == []
    with pytest.raises(AttributeError):
        ticket.name = "other"  # ty: ignore[invalid-assignment]


def test_an_item_is_a_model_cliquet_exports() -> None:
    assert cliquet.InboxItem is InboxItem
    assert "InboxItem" in cliquet.__all__
    item = InboxItem(
        key="ticket:i-41",
        kind="ticket",
        source="helpdesk",
        id="T-9",
        subject="Signing fails",
        text="The signature page is blank.",
        fields={"priority": "high"},
        files=["screenshot.png"],
        added=datetime(2026, 12, 3, 9, tzinfo=UTC),
    )
    assert InboxItem.model_validate_json(item.model_dump_json()) == item
    with pytest.raises(ValidationError):
        InboxItem.model_validate({**item.model_dump(), "added": "2026-12-03T09:00:00"})
    with pytest.raises(ValidationError):
        InboxItem.model_validate({**item.model_dump(), "extra": 1})


def test_the_manifest_lists_the_inbox_and_a_claimable_per_kind(write_app: WriteApp) -> None:
    m = manifest(write_app, DESK)
    assert m["inbox"] == [
        {
            "name": "ticket",
            "description": "A helpdesk ticket, as the helpdesk sent it",
            "add": ["collector", "owner"],  # in the app's order
            "roles": ["intake", "owner"],
            "wait_minutes": 24 * 60,
            "handler": None,
        },
        {
            "name": "status",
            "description": "A ticket's status change",
            "add": ["collector"],
            "roles": ["intake"],
            "wait_minutes": 4 * 60,
            "handler": "copy_status",
        },
    ]
    assert m["claimables"] == [
        {
            "name": "request",
            "description": "A customer request, by its id",
            "roles": ["intake"],
            "minutes": 30,
            "max_minutes": 120,
        },
        {
            "name": "ticket",
            "description": "A helpdesk ticket, as the helpdesk sent it",
            "roles": ["intake", "owner"],
            "minutes": 30,
            "max_minutes": 120,
            "inbox": True,
        },
        {
            "name": "status",
            "description": "A ticket's status change",
            "roles": ["intake"],
            "minutes": 30,
            "max_minutes": 120,
            "inbox": True,
        },
    ]
    actions = {action["name"]: action for action in m["actions"]}
    assert actions["open_request"]["claims"] == {"ticket": "ticket"}
    assert actions["open_request"]["completes"] == {"ticket": ["ticket"]}
    # The handler takes the item by its schema, so the worker validates it as any argument.
    schema = actions["copy_status"]["input_schema"]
    assert schema["properties"] == {"item": {"$ref": "#/$defs/InboxItem"}}
    assert schema["$defs"] == {"InboxItem": InboxItem.model_json_schema()}


def test_an_app_with_no_kind_keeps_its_manifest(write_app: WriteApp) -> None:
    before = manifest(write_app, NO_INBOX)
    assert "inbox" not in before
    assert [kind["name"] for kind in before["claimables"]] == ["request"]
    # Declaring kinds adds the inbox and their claimables, and naming one adds an action's
    # claims and completes, and nothing else.
    after = manifest(write_app, DESK)
    del after["inbox"]
    after["claimables"] = after["claimables"][:1]
    for action in after["actions"]:
        action.pop("claims", None)
        action.pop("completes", None)
    assert after == before


def test_an_app_with_only_an_inbox_lists_what_its_views_read(write_app: WriteApp) -> None:
    source = """
    \"\"\"Notes, from a mailbox.\"\"\"

    from cliquet import App, QueryContext

    notes = App("notes", files=["notes.md"], roles=["collector", "writer"])
    NOTE = notes.inbox_kind("note", "An email", add=["collector"], roles=["writer"])


    @notes.query(roles=["writer"])
    def count(ctx: QueryContext) -> int:
        \"\"\"How many notes there are.\"\"\"
        return 0
    """
    m = manifest(write_app, source)
    assert [kind["name"] for kind in m["claimables"]] == ["note"]
    assert m["reads_listed"] is True


KIND = 'desk.inbox_kind(\n    "ticket",\n    "A helpdesk ticket, as the helpdesk sent it",'
ADD = 'add=["owner", "collector"],\n    roles=["intake", "owner"],\n)'


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        (KIND, KIND.replace('"ticket"', '"help-ticket"'), "'help-ticket' isn't a plain word"),
        (KIND, KIND.replace('"ticket"', '"Ticket"'), "isn't a plain word"),
        (KIND, KIND.replace('"ticket"', '"request"'), "a kind of claim is named 'request' too"),
        (KIND, KIND.replace('"ticket"', '"status"'), "two kinds of item are named 'status'"),
        (KIND, KIND.replace('"A helpdesk ticket, as the helpdesk sent it"', '" "'), "describe"),
        (ADD, ADD.replace('add=["owner", "collector"]', "add=[]"), "add=[] names no role"),
        (ADD, ADD.replace('roles=["intake", "owner"]', "roles=[]"), "roles=[] names no role"),
        (
            ADD,
            ADD.replace('"collector"]', '"robot"]'),
            "role 'robot' in add= is not declared in App (roles: collector, intake, owner)",
        ),
        (
            ADD,
            ADD.replace('"intake", "owner"]', '"boss"]'),
            "role 'boss' in roles= is not declared in App",
        ),
        (
            ADD,
            ADD.replace("],\n)", "], wait=timedelta(days=31),\n)"),
            "wait=datetime.timedelta(days=31) isn't a whole number of minutes from 0 to 30 days",
        ),
        (ADD, ADD.replace("],\n)", "], wait=timedelta(seconds=90),\n)"), "isn't a whole number"),
        (ADD, ADD.replace("],\n)", "], wait=timedelta(minutes=-1),\n)"), "isn't a whole number"),
        (ADD, ADD.replace("],\n)", "], wait=60,\n)"), "wait=60 isn't a whole number of minutes"),
    ],
)
def test_a_bad_kind_is_refused(write_app: WriteApp, old: str, new: str, message: str) -> None:
    assert old in DESK
    assert message in problems(write_app, DESK.replace(old, new, 1))


@pytest.mark.parametrize(
    ("wait", "minutes"),
    [("timedelta(0)", 0), ("timedelta(minutes=90)", 90), ("timedelta(days=30)", 30 * 24 * 60)],
)
def test_a_wait_is_whole_minutes_up_to_30_days(
    write_app: WriteApp, wait: str, minutes: int
) -> None:
    source = DESK.replace(ADD, ADD.replace("],\n)", f"], wait={wait},\n)"))
    assert manifest(write_app, source)["inbox"][0]["wait_minutes"] == minutes


def test_a_kind_may_not_share_an_effect_s_name(write_app: WriteApp) -> None:
    source = DESK.replace(KIND, KIND.replace('"ticket"', '"tell"')) + (
        """

@desk.effect(roles=["intake"], key="request")
def tell(ctx: ActionContext, request: str) -> None:
    \"\"\"Tell a request's customer.\"\"\"
"""
    )
    text = problems(write_app, source)
    assert "inbox kind 'tell': an effect is named 'tell' too. Rename one" in text


def test_an_app_without_roles_has_no_inbox(write_app: WriteApp) -> None:
    source = """
    \"\"\"Notes, from a mailbox.\"\"\"

    from cliquet import App

    notes = App("notes", files=["notes.md"])
    NOTE = notes.inbox_kind("note", "An email", add=["collector"], roles=["writer"])
    """
    text = problems(write_app, source)
    assert text.count("the app declares no roles, and an inbox kind names who adds") == 1
    assert "is not declared in App" not in text


HANDLER = """@desk.action(roles=["collector", "intake"])
def copy_status(ctx: ActionContext, item: InboxItem) -> None:"""


@pytest.mark.parametrize(
    ("new", "message"),
    [
        (
            HANDLER.replace("item: InboxItem", "item: InboxItem, note: str"),
            "handler=copy_status takes 2 arguments besides ctx, and a handler takes the item "
            "alone. Give it one, `item: InboxItem`",
        ),
        (
            HANDLER.replace(", item: InboxItem", ""),
            "handler=copy_status takes 0 arguments besides ctx",
        ),
        (
            HANDLER.replace("item: InboxItem", "item: dict"),
            "handler=copy_status takes `item` as something else than the item. Annotate it "
            "`item: InboxItem`, from cliquet, with no default.",
        ),
        (
            HANDLER.replace("item: InboxItem", "item: InboxItem | None = None"),
            "takes `item` as something else than the item",
        ),
        (
            HANDLER.replace('["collector", "intake"]', '["intake"]'),
            "handler=copy_status isn't for collector, which may add items, and a handler runs "
            "as the caller that added the item.",
        ),
        (
            HANDLER.replace("@desk.action(", '@desk.effect(key="key", ').replace(
                "item: InboxItem", "item: InboxItem, key: str"
            ),
            "handler=copy_status is an effect, which an agent performs outside",
        ),
        (
            HANDLER.replace("@desk.action(", "@desk.query(").replace(
                "ActionContext", "QueryContext"
            ),
            "handler=copy_status isn't one of this app's actions. Pass a function decorated "
            "with @desk.action, or leave handler out.",
        ),
    ],
)
def test_a_bad_handler_is_refused(write_app: WriteApp, new: str, message: str) -> None:
    source = DESK.replace(
        "from cliquet import ActionContext", "from cliquet import QueryContext, ActionContext"
    )
    assert HANDLER in source
    assert message in problems(write_app, source.replace(HANDLER, new))


def test_a_handler_doesn_t_complete_its_own_kind(write_app: WriteApp) -> None:
    # Made an action once its kind is declared, so that it may name it.
    source = DESK.replace('@desk.action(roles=["collector", "intake"])\n', "") + (
        """

desk.action(roles=["collector", "intake"], completes={"item": STATUS})(copy_status)
"""
    )
    text = problems(write_app, source)
    assert (
        "handler=copy_status completes status, its own kind: its kept call completes the item "
        "already. Take the kind out of its completes."
    ) in text


def test_a_handler_must_be_a_function_of_the_app(write_app: WriteApp) -> None:
    source = DESK.replace("handler=copy_status,", 'handler="copy_status",')
    assert "handler='copy_status' isn't one of this app's actions" in problems(write_app, source)


def test_a_kind_is_claimed_and_completed_as_a_kind_of_claim(write_app: WriteApp) -> None:
    path = write_app(DESK)
    m = load_app(path, module_name(path)).module
    world = given(m.desk, {"requests.csv": ""}, now=datetime(2026, 12, 3, 9, tzinfo=UTC))
    intake = world.connect("intake", id="robin")
    collector = world.connect("collector", id="bot")
    world.runtime.inbox_add(collector.caller, "ticket", "helpdesk", "T-9")
    claimed = intake.take_claim(["ticket:i-1"])
    assert claimed.keys == ["ticket:i-1"]
    claimed.call(m.open_request, ticket="i-1", summary="Blank page").expect_ok()
    (entry,) = world.runtime.history(intake.caller, limit=1)
    assert entry.completed == ["ticket:i-1"]


def test_a_handler_takes_an_item_as_any_argument(write_app: WriteApp) -> None:
    path = write_app(DESK)
    m = load_app(path, module_name(path)).module
    world = given(m.desk, {"requests.csv": ""}, now=datetime(2026, 12, 3, 9, tzinfo=UTC))
    collector = world.connect("collector", id="bot")
    item = {
        "key": "status:i-1",
        "kind": "status",
        "source": "helpdesk",
        "id": "T-9",
        "subject": "",
        "text": "",
        "fields": {"status": "solved"},
        "files": [],
        "added": "2026-12-03T10:00:00+01:00",
    }
    # Only the inbox calls a handler, so the worker is reached as the inbox reaches it.
    runtime = world.runtime
    files = runtime.store.read_declared(runtime.store.head(), ("requests.csv",))
    now = datetime(2026, 12, 3, 9, tzinfo=UTC)
    changes = runtime.engine.run_action(collector.caller, now, "copy_status", {"item": item}, files)
    assert not isinstance(changes, Refusal)
    wrong = {"item": {**item, "added": "2026-12-03T10:00:00"}}
    with pytest.raises(InvalidArguments):
        runtime.engine.run_action(collector.caller, now, "copy_status", wrong, files)
    # It is a function of no role, so no program's functions describe it.
    for role in ("collector", "intake", "owner"):
        assert "copy_status" not in app_functions(runtime.manifest, role).functions
