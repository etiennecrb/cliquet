import pytest
from conftest import WriteApp, module_name

import cliquet
from cliquet import ActionContext, App, Claimable
from cliquet.app import Effect
from cliquet.claim_rules import is_text_schema
from cliquet.errors import AppError
from cliquet.manifest import build_manifest

# Customer requests, which investigators and intake claim before they work on one.
DESK = """
\"\"\"Customer requests, investigated and merged by agents.\"\"\"

from enum import StrEnum
from typing import Annotated, Literal

from cliquet import ActionContext, App, Field

desk = App("desk", files=["requests.csv"], roles=["investigator", "intake", "owner"])

REQUEST = desk.claimable(
    "request",
    "A customer request, by its id as `requests` lists it",
    roles=["intake", "investigator"],
    minutes=20,
    max_minutes=60,
)
REPORT = desk.claimable("report", "An account's monthly report", roles=["owner"])

RequestId = Annotated[str, Field(pattern="^r-[0-9]+$")]


class Decision(StrEnum):
    BUILD = "build"
    LATER = "later"


@desk.action(roles=["investigator"], claims={"request": REQUEST})
def record_findings(ctx: ActionContext, request: RequestId, findings: str) -> None:
    \"\"\"Record what the investigation found.\"\"\"


@desk.action(roles=["intake"], claims={"into": REQUEST, "duplicate": REQUEST})
def merge_requests(
    ctx: ActionContext,
    into: Literal["r-1", "r-2"],
    duplicate_: Annotated[Decision, Field(alias="duplicate")],
) -> None:
    \"\"\"Merge a duplicate request into another.\"\"\"


@desk.action(roles=["owner"])
def decide(ctx: ActionContext, request: str) -> None:
    \"\"\"Decide what to do with a request.\"\"\"
"""

# The same app, as it was before it claimed anything.
UNCLAIMED = (
    DESK.replace(', claims={"request": REQUEST}', "")
    .replace(', claims={"into": REQUEST, "duplicate": REQUEST}', "")
    .replace(DESK[DESK.index("REQUEST = ") : DESK.index("RequestId = ")], "")
)

# The keys of a manifest, and of an action's, from before claims.
KEYS = {
    "sdk_version",
    "name",
    "title",
    "description",
    "files",
    "roles",
    "accent",
    "icon",
    "timezone",
    "language",
    "script",
    "actions",
    "invariants",
    "queries",
    "views",
}
ACTION_KEYS = {
    "name",
    "description",
    "roles",
    "destructive",
    "input_schema",
    "output_schema",
    "file_argument",
}


def manifest(write_app: WriteApp, source: str) -> dict:
    path = write_app(source)
    return build_manifest(path, module_name(path))


def problems(write_app: WriteApp, source: str) -> str:
    with pytest.raises(AppError) as error:
        manifest(write_app, source)
    return str(error.value)


def test_a_kind_is_declared_and_named_by_actions() -> None:
    app = App("desk", files=["requests.csv"])
    request = app.claimable("request", "A request, by its id", minutes=10)
    assert request == Claimable("request", "A request, by its id", None, 10, None)
    assert app.claimables == [request]
    assert cliquet.Claimable is Claimable

    @app.action(claims={"request": request})
    def close(ctx: ActionContext, request: str) -> None:
        """Close a request."""

    @app.action
    def note(ctx: ActionContext, text: str) -> None:
        """Note something."""

    closing, noting = app.find_action(close), app.find_action(note)
    assert closing is not None and closing.claims == {"request": request}
    assert noting is not None and noting.claims is None


def test_the_manifest_lists_the_kinds_and_what_each_action_claims(write_app: WriteApp) -> None:
    m = manifest(write_app, DESK)
    assert m["claimables"] == [
        {
            "name": "request",
            "description": "A customer request, by its id as `requests` lists it",
            "roles": ["investigator", "intake"],  # in the app's order
            "minutes": 20,
            "max_minutes": 60,
        },
        {
            "name": "report",
            "description": "An account's monthly report",
            "roles": ["owner"],
            "minutes": 30,
            "max_minutes": 120,
        },
    ]
    actions = {action["name"]: action for action in m["actions"]}
    assert actions["record_findings"]["claims"] == {"request": "request"}
    # By the argument's name in the schema: its alias, when it has one.
    assert actions["merge_requests"]["claims"] == {"into": "request", "duplicate": "request"}
    assert "claims" not in actions["decide"]


# A query and a view that read the claims, added to either app.
READING = """

from cliquet import QueryContext, Screen


@desk.query(roles=["owner"])
def claimed(ctx: QueryContext) -> list[str]:
    \"\"\"The keys claimed now.\"\"\"
    return list(ctx.claims)


@desk.view(roles=["owner"])
def board(ctx: QueryContext) -> Screen:
    \"\"\"The keys claimed now, on a screen.\"\"\"
    return Screen("<p>{{ keys | join(', ') }}</p>", keys=claimed(ctx))
"""


def test_an_app_that_claims_nothing_keeps_its_manifest(write_app: WriteApp) -> None:
    before = manifest(write_app, UNCLAIMED + READING)
    assert set(before) == KEYS
    assert all(set(action) == ACTION_KEYS for action in before["actions"])
    assert all("reads" not in one for one in [*before["queries"], *before["views"]])
    # Declaring a kind adds its list, `reads_listed` and what each query and view reads, and
    # naming it adds an action's claims, and nothing else.
    after = manifest(write_app, DESK + READING)
    assert after.pop("claimables")
    assert after.pop("reads_listed") is True
    for action in after["actions"]:
        action.pop("claims", None)
    assert [one.pop("reads") for one in [*after["queries"], *after["views"]]] == [["claims"]] * 2
    assert after == before


def test_an_alias_or_a_python_name_may_name_a_claimed_argument(write_app: WriteApp) -> None:
    source = DESK.replace(
        'claims={"into": REQUEST, "duplicate": REQUEST}', 'claims={"duplicate_": REQUEST}'
    )
    actions = {action["name"]: action for action in manifest(write_app, source)["actions"]}
    assert actions["merge_requests"]["claims"] == {"duplicate": "request"}
    twice = 'claims={"duplicate_": REQUEST, "duplicate": REPORT}'
    source = source.replace('claims={"duplicate_": REQUEST}', twice)
    text = problems(write_app, source)
    assert "it claims `duplicate` twice, by its name and its alias. Claim it once." in text


def test_arguments_that_share_an_alias_still_get_a_manifest(write_app: WriteApp) -> None:
    source = DESK.replace("findings: str)", 'findings: Annotated[str, Field(alias="request")])')
    actions = {action["name"]: action for action in manifest(write_app, source)["actions"]}
    assert actions["record_findings"]["claims"] == {"request": "request"}


@pytest.mark.parametrize(
    ("lengths", "minutes", "max_minutes"),
    [
        ("", 30, 120),
        (", minutes=60", 60, 120),
        (", minutes=200", 200, 200),
        (", max_minutes=20", 20, 20),
        (", max_minutes=600", 30, 600),
        (", minutes=1, max_minutes=1440", 1, 1440),
    ],
)
def test_a_kind_s_lengths_have_defaults(
    write_app: WriteApp, lengths: str, minutes: int, max_minutes: int
) -> None:
    source = DESK.replace('roles=["owner"])', f'roles=["owner"]{lengths})', 1)
    report = manifest(write_app, source)["claimables"][1]
    assert (report["minutes"], report["max_minutes"]) == (minutes, max_minutes)


def test_a_kind_s_roles_follow_an_action_s_rules(write_app: WriteApp) -> None:
    alone = """
    \"\"\"Notes.\"\"\"

    from cliquet import App

    notes = App("notes", files=["notes.md"]{roles})
    NOTE = notes.claimable("note", "A note, by its title")
    """
    m = manifest(write_app, alone.format(roles=""))
    assert m["claimables"][0]["roles"] is None  # an app without roles lets anyone claim
    m = manifest(write_app, alone.format(roles=', roles=["writer"]'))
    assert m["claimables"][0]["roles"] == ["writer"]
    text = problems(write_app, alone.format(roles=', roles=["writer", "reader"]'))
    assert "claimable 'note': the app has several roles (writer, reader)" in text


KIND = 'REPORT = desk.claimable("report", "An account\'s monthly report", roles=["owner"])'


@pytest.mark.parametrize(
    ("new", "message"),
    [
        (
            KIND.replace('"report"', '"monthly-report"'),
            "the kind's name 'monthly-report' isn't a plain word",
        ),
        (KIND.replace('"report"', '"report:id"'), "isn't a plain word"),
        (KIND.replace('"report"', '"Report"'), "isn't a plain word"),
        (KIND.replace('"report"', '"2report"'), "isn't a plain word"),
        (KIND.replace('"report"', '""'), "isn't a plain word"),
        (KIND.replace('"report"', '"request"'), "two kinds of claim are named 'request'"),
        (KIND.replace('"An account\'s monthly report"', '" "'), "describe what its values are"),
        (KIND.replace('["owner"]', '["boss"]'), "role 'boss' is not declared in App"),
        (KIND.replace('["owner"]', "[]"), "roles=[] lets nobody use it"),
        (
            KIND.replace('["owner"]', '["owner"], minutes=0'),
            "minutes=0 isn't a whole number of minutes from 1 to 1440",
        ),
        (
            KIND.replace('["owner"]', '["owner"], max_minutes=1441'),
            "max_minutes=1441 isn't a whole number of minutes from 1 to 1440",
        ),
        (KIND.replace('["owner"]', '["owner"], minutes=True'), "minutes=True isn't a whole"),
        (KIND.replace('["owner"]', '["owner"], minutes=1.5'), "minutes=1.5 isn't a whole"),
        (KIND.replace('["owner"]', '["owner"], max_minutes="60"'), "max_minutes='60' isn't"),
        (
            KIND.replace('["owner"]', '["owner"], minutes=90, max_minutes=60'),
            "minutes=90 is longer than max_minutes=60",
        ),
    ],
)
def test_a_bad_kind_is_refused(write_app: WriteApp, new: str, message: str) -> None:
    assert KIND in DESK
    assert message in problems(write_app, DESK.replace(KIND, new))


CLAIMS = 'claims={"request": REQUEST})'


@pytest.mark.parametrize(
    ("new", "message"),
    [
        ('claims={"req": REQUEST})', "claims={'req': ...} names no argument of it"),
        ('claims={"ctx": REQUEST})', "claims={'ctx': ...} names no argument of it"),
        (
            'claims={"findings": "request"})',
            "it claims `findings` as 'request', which isn't a kind",
        ),
        (
            'claims={"findings": Claimable("request", "A request", None, None, None)})',
            "it claims `findings` as the kind 'request', which this app didn't declare",
        ),
        ('claims=["request"])', "claims= maps its arguments to the kinds the app declares"),
    ],
)
def test_a_bad_claim_is_refused(write_app: WriteApp, new: str, message: str) -> None:
    source = DESK.replace(
        "from cliquet import ActionContext", "from cliquet import Claimable, ActionContext"
    )
    assert CLAIMS in source
    assert message in problems(write_app, source.replace(CLAIMS, new))


@pytest.mark.parametrize(
    "argument",
    [
        "int",
        "str | None",
        "str | None = None",
        "date",
        "File",
        "list[str]",
        "Annotated[str | int, Field(description='Its id')]",
    ],
)
def test_a_claimed_argument_is_plain_text(write_app: WriteApp, argument: str) -> None:
    source = DESK.replace("request: RequestId,", f"findings: str, request: {argument},").replace(
        "findings: str) -> None:", ") -> None:"
    )
    source = source.replace(
        "from enum import StrEnum", "from datetime import date\nfrom enum import StrEnum"
    ).replace("from cliquet import ActionContext", "from cliquet import File, ActionContext")
    assert "it claims `request`, which isn't plain text" in problems(write_app, source)


def test_a_text_schema_has_no_format_and_no_none() -> None:
    defs = {"Decision": {"enum": ["build"], "type": "string"}, "Line": {"type": "object"}}
    assert is_text_schema({"type": "string", "pattern": "^r-"}, defs)
    assert is_text_schema({"$ref": "#/$defs/Decision"}, defs)
    assert not is_text_schema({"$ref": "#/$defs/Line"}, defs)
    assert not is_text_schema({"$ref": "#/$defs/Gone"}, defs)
    assert not is_text_schema({"type": "string", "format": "date"}, defs)
    assert not is_text_schema({"anyOf": [{"type": "string"}, {"type": "null"}]}, defs)
    assert not is_text_schema(None, None)


# The desk once its actions say which work they complete: findings complete a request's
# investigation, a merge its duplicate, and a decision both kinds, claimed or not.
COMPLETING = (
    DESK.replace(
        'claims={"request": REQUEST})',
        'claims={"request": REQUEST}, completes={"request": REQUEST})',
    )
    .replace(
        'claims={"into": REQUEST, "duplicate": REQUEST})',
        'claims={"into": REQUEST, "duplicate": REQUEST}, completes={"duplicate_": REQUEST})',
    )
    .replace(
        '@desk.action(roles=["owner"])',
        '@desk.action(roles=["owner"], completes={"request": [REQUEST, REPORT, REQUEST]})',
    )
)


def test_an_action_says_which_kinds_it_completes() -> None:
    app = App("desk", files=["requests.csv"])
    request = app.claimable("request", "A request, by its id")
    report = app.claimable("report", "A report, by its id")

    @app.action(completes={"request": [request, report]})
    def decide(ctx: ActionContext, request: str) -> None:
        """Decide a request."""

    spec = app.find_action(decide)
    assert spec is not None and spec.completes == {"request": [request, report]}
    assert spec.claims is None


def test_the_manifest_lists_what_each_action_completes(write_app: WriteApp) -> None:
    m = manifest(write_app, COMPLETING)
    actions = {action["name"]: action for action in m["actions"]}
    assert actions["record_findings"]["completes"] == {"request": ["request"]}
    # By the argument's name in the schema, whichever name the app gave.
    assert actions["merge_requests"]["completes"] == {"duplicate": ["request"]}
    # Always a list, sorted, each kind once; and it needs no claims.
    assert actions["decide"]["completes"] == {"request": ["report", "request"]}
    assert "claims" not in actions["decide"]
    # Completing adds an action's `completes`, and nothing else.
    for action in m["actions"]:
        del action["completes"]
    assert m == manifest(write_app, DESK)


COMPLETES = 'completes={"request": [REQUEST, REPORT, REQUEST]})'


@pytest.mark.parametrize(
    ("new", "message"),
    [
        ('completes={"req": REQUEST})', "completes={'req': ...} names no argument of it"),
        ('completes={"request": "request"})', "it completes `request` as 'request', which isn't"),
        ('completes={"request": [REQUEST, "report"]})', "as 'report', which isn't a kind"),
        (
            'completes={"request": Claimable("request", "A request", None, None, None)})',
            "it completes `request` as the kind 'request', which this app didn't declare",
        ),
        ('completes={"request": []})', "it completes `request` as no kind. Name one at least"),
        ("completes=[REQUEST])", "completes= maps its arguments to the kinds the app declares"),
    ],
)
def test_a_bad_completion_is_refused(write_app: WriteApp, new: str, message: str) -> None:
    source = COMPLETING.replace(
        "from cliquet import ActionContext", "from cliquet import Claimable, ActionContext"
    )
    assert COMPLETES in source
    assert message in problems(write_app, source.replace(COMPLETES, new))


def test_a_completed_argument_is_named_once_and_is_plain_text(write_app: WriteApp) -> None:
    twice = 'completes={"duplicate_": REQUEST, "duplicate": REPORT})'
    source = COMPLETING.replace('completes={"duplicate_": REQUEST})', twice)
    text = problems(write_app, source)
    assert "it completes `duplicate` twice, by its name and its alias. Name it once." in text
    source = COMPLETING.replace(
        "def decide(ctx: ActionContext, request: str)",
        "def decide(ctx: ActionContext, request: int)",
    )
    assert "it completes `request`, which isn't plain text" in problems(write_app, source)


def test_a_kind_named_badly_is_said_once_by_the_kind(write_app: WriteApp) -> None:
    source = COMPLETING.replace('desk.claimable("report",', "desk.claimable(7,")
    assert "isn't a plain word" in problems(write_app, source)


# The desk once it tells a request's customer what was decided: an effect, keyed by the request,
# which completes its decision.
TELLING = (
    DESK
    + """

@desk.effect(roles=["intake", "owner"], key="request", minutes=20, completes={"request": REPORT})
def tell_customer(ctx: ActionContext, request: RequestId, text: str) -> None:
    \"\"\"Email a request's customer what was decided.

    Send exactly `text`.\"\"\"
"""
)
EFFECT = 'key="request", minutes=20, completes={"request": REPORT})'


def test_an_effect_is_an_action_with_a_key() -> None:
    app = App("desk", files=["requests.csv"])
    request = app.claimable("request", "A request, by its id")

    @app.effect(key="request", claims={"request": request})
    def tell(ctx: ActionContext, request: str) -> None:
        """Tell a request's customer."""

    spec = app.find_action(tell)
    assert spec is not None and spec.effect == Effect("request", 15)
    assert spec.claims == {"request": request} and not spec.destructive
    assert app.claimables == [request]


def test_the_manifest_lists_an_effect_and_its_claimable(write_app: WriteApp) -> None:
    m = manifest(write_app, TELLING)
    told = m["actions"][-1]
    assert told["effect"] == {"key": "request"}
    assert told["completes"] == {"request": ["report"]}
    assert (told["roles"], told["destructive"]) == (["intake", "owner"], False)
    assert m["claimables"][-1] == {
        "name": "tell_customer",
        "description": "Email a request's customer what was decided.",
        "roles": ["intake", "owner"],
        "minutes": 20,
        "max_minutes": 120,
        "once": True,
    }
    # Only an effect says it is one, and only its claimable is claimed once.
    assert all("effect" not in action for action in m["actions"][:-1])
    assert all("once" not in kind for kind in m["claimables"][:-1])
    # Otherwise it is the action it would be.
    as_action = TELLING.replace("@desk.effect(", "@desk.action(").replace(
        EFFECT, 'completes={"request": REPORT})'
    )
    del told["effect"]
    m["claimables"].pop()
    assert m == manifest(write_app, as_action)


def test_an_app_with_only_effects_lists_their_claimables(write_app: WriteApp) -> None:
    source = """
    \"\"\"Notes.\"\"\"

    from cliquet import ActionContext, App

    notes = App("notes", files=["notes.md"])


    @notes.effect(key="note")
    def publish(ctx: ActionContext, note: str) -> None:
        \"\"\"Publish a note on the team's channel.\"\"\"
    """
    (kind,) = manifest(write_app, source)["claimables"]
    assert kind["roles"] is None  # an app without roles lets anyone perform it
    assert (kind["minutes"], kind["max_minutes"]) == (15, 120)


def test_an_effect_s_key_may_be_an_alias_or_an_enum(write_app: WriteApp) -> None:
    source = TELLING.replace(EFFECT, 'key="duplicate_")').replace(
        "request: RequestId, text: str) -> None:",
        'duplicate_: Annotated[Decision, Field(alias="duplicate")]) -> None:',
    )
    assert manifest(write_app, source)["actions"][-1]["effect"] == {"key": "duplicate"}


@pytest.mark.parametrize(
    ("new", "message"),
    [
        ('key="req")', "key='req' names no argument of it"),
        ('key="ctx")', "key='ctx' names no argument of it"),
        ("key=7)", "key=7 names no argument of it"),
        ('key="request", minutes=0)', "minutes=0 isn't a whole number of minutes from 1 to 1440"),
        ('key="request", minutes=1441)', "minutes=1441 isn't a whole number of minutes"),
        ('key="request", minutes=True)', "minutes=True isn't a whole number"),
        ('key="request", minutes=None)', "minutes=None isn't a whole number of minutes"),
    ],
)
def test_a_bad_effect_is_refused(write_app: WriteApp, new: str, message: str) -> None:
    assert message in problems(write_app, TELLING.replace(EFFECT, new))


def test_an_effect_s_key_is_plain_text(write_app: WriteApp) -> None:
    source = TELLING.replace("request: RequestId, text: str)", "request: int, text: str)")
    assert "its key, `request`, isn't plain text" in problems(write_app, source)


def test_an_effect_is_named_as_a_kind_of_claim(write_app: WriteApp) -> None:
    clash = TELLING.replace("def tell_customer(", "def report(")
    assert "a kind of claim is named 'report' too. Rename one" in problems(write_app, clash)
    loud = TELLING.replace("def tell_customer(", "def tellCustomer(")
    assert "an effect's name makes its keys" in problems(write_app, loud)
    # Its roles are an action's, said once.
    text = problems(
        write_app, TELLING.replace('roles=["intake", "owner"], key', 'roles=["boss"], key')
    )
    assert text.count("role 'boss' is not declared in App") == 1


def test_an_action_completes_an_effect_by_its_function(write_app: WriteApp) -> None:
    source = (
        TELLING
        + """

@desk.action(roles=["owner"], completes={"request": [tell_customer, REPORT]})
def withdraw(ctx: ActionContext, request: str) -> None:
    \"\"\"Withdraw a request, so its customer needs no telling.\"\"\"
"""
    )
    actions = {action["name"]: action for action in manifest(write_app, source)["actions"]}
    # By the effect's name, as its kind of claim is named.
    assert actions["withdraw"]["completes"] == {"request": ["report", "tell_customer"]}


def test_an_action_never_claims_an_effect_nor_completes_another_function(
    write_app: WriteApp,
) -> None:
    source = (
        TELLING
        + """

@desk.action(roles=["owner"], claims={"request": tell_customer})
def chase(ctx: ActionContext, request: str) -> None:
    \"\"\"Chase a request's customer.\"\"\"
"""
    )
    assert "it claims `request` as the effect tell_customer, whose keys are claimed only" in (
        problems(write_app, source)
    )
    source = source.replace("claims={", "completes={").replace(
        'completes={"request": tell_customer}', 'completes={"request": decide}'
    )
    assert "it completes `request` as the function 'decide', which isn't a kind" in problems(
        write_app, source
    )


def test_an_effect_never_completes_itself(write_app: WriteApp) -> None:
    # A decorator's arguments run before its function exists: a list it names can take it after.
    source = (
        TELLING
        + """

ITSELF = []


@desk.effect(key="request", completes={"request": ITSELF})
def tell_again(ctx: ActionContext, request: str) -> None:
    \"\"\"Tell a request's customer again.\"\"\"


ITSELF.append(tell_again)
"""
    )
    assert "it completes itself, tell_again: an effect is done once its agent reports it" in (
        problems(write_app, source)
    )
