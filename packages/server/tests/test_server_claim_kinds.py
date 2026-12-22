"""The kinds of claim a manifest declares, what its actions claim or complete, and its inbox,
checked again by the server: the manifest comes from the sandbox."""

import base64
import copy
import textwrap
from pathlib import Path
from typing import Any

import httpx
import pytest

from cliquet.context import InboxItem
from cliquet.manifest import build_manifest
from cliquet_server.executor import BuildProblems, SandboxClient
from cliquet_server.manifest import claim_problems

VERSION = "0123456789abcdef"
REQUEST = {"type": "string", "pattern": "^r-[0-9]+$"}
MANIFEST: dict[str, Any] = {
    "name": "desk",
    "roles": ["investigator", "intake"],
    "files": ["requests.csv"],
    "claimables": [
        {
            "name": "request",
            "description": "A customer request, by its id",
            "roles": ["investigator", "intake"],
            "minutes": 30,
            "max_minutes": 120,
        },
        {
            "name": "decision",
            "description": "Deciding a request, by its id",
            "roles": ["intake"],
            "minutes": 30,
            "max_minutes": 120,
        },
    ],
    "actions": [
        {
            "name": "record_findings",
            "roles": ["investigator"],
            "input_schema": {
                "type": "object",
                "properties": {"request": REQUEST, "findings": {"type": "string"}},
            },
            "claims": {"request": "request"},
            "completes": {"request": ["request"]},
        },
        {
            "name": "merge",
            "roles": ["intake"],
            "input_schema": {
                "type": "object",
                "properties": {"into": {"$ref": "#/$defs/Id"}},
                "$defs": {"Id": {"enum": ["r-1"], "type": "string"}},
            },
            "claims": {"into": "request"},
        },
        {
            "name": "decide",
            "roles": ["intake"],
            "input_schema": {"type": "object", "properties": {"request": REQUEST}},
            "completes": {"request": ["decision", "request"]},
        },
    ],
    "queries": [],
    "views": [],
}


def built(manifest: dict[str, Any]) -> dict[str, Any]:
    """The manifest a server keeps of a version whose sandbox answered `manifest`."""

    def handler(request: httpx.Request) -> httpx.Response:
        lock = base64.b64encode(b"lock").decode()
        return httpx.Response(200, json={"manifest": manifest, "lock": lock})

    client = SandboxClient("http://sandbox", transport=httpx.MockTransport(handler))
    return client.put_version("etienne", "desk", VERSION, {"app.py": b"code"}).manifest


def refused(manifest: dict[str, Any]) -> list[str]:
    with pytest.raises(BuildProblems) as error:
        built(manifest)
    return error.value.problems


def test_a_manifest_with_good_kinds_is_kept() -> None:
    assert built(MANIFEST) == MANIFEST


def test_a_manifest_from_before_claims_is_kept() -> None:
    old = {key: value for key, value in MANIFEST.items() if key != "claimables"}
    old["actions"] = [
        {key: value for key, value in action.items() if key not in {"claims", "completes"}}
        for action in MANIFEST["actions"]
    ]
    assert built(old) == old
    assert claim_problems({}) == []


def test_an_app_without_roles_has_kinds_anyone_may_claim() -> None:
    manifest = copy.deepcopy(MANIFEST)
    manifest["roles"] = []
    for kind in manifest["claimables"]:
        kind["roles"] = None
    assert built(manifest) == manifest


def kind(**changes: Any) -> dict[str, Any]:
    """`MANIFEST` with its kind changed."""
    manifest = copy.deepcopy(MANIFEST)
    manifest["claimables"][0].update(changes)
    return manifest


def claims(action: int, value: Any, key: str = "claims") -> dict[str, Any]:
    """`MANIFEST` with what one of its actions claims, or another `key` of it, changed."""
    manifest = copy.deepcopy(MANIFEST)
    manifest["actions"][action][key] = value
    return manifest


def completes(action: int, value: Any) -> dict[str, Any]:
    """`MANIFEST` with what one of its actions completes changed."""
    return claims(action, value, "completes")


@pytest.mark.parametrize(
    ("manifest", "problem"),
    [
        ({**MANIFEST, "claimables": "request"}, "the manifest's claimables aren't a list"),
        ({**MANIFEST, "claimables": ["request"]}, "kinds of claim must be objects"),
        (kind(name="request-x"), "a name that isn't a plain word"),
        (kind(name="request:x"), "a name that isn't a plain word"),
        (kind(name="request\n"), "a name that isn't a plain word"),
        (kind(name=["request"]), "a name that isn't a plain word"),
        (kind(description=None), "'request' has no description"),
        (kind(description=" "), "'request' has no description"),
        (kind(roles=["boss"]), "names roles the app doesn't declare"),
        (kind(roles=None), "names roles the app doesn't declare"),
        (kind(roles="intake"), "names roles the app doesn't declare"),
        (kind(minutes=0), "minutes=0 isn't a whole number of minutes from 1 to 1440"),
        (kind(max_minutes=1441), "max_minutes=1441 isn't a whole number"),
        (kind(minutes=True), "minutes=True isn't a whole number"),
        (kind(minutes=2.5), "minutes=2.5 isn't a whole number"),
        (kind(minutes=None), "its lengths are missing"),
        (kind(minutes=200), "minutes=200 is longer than max_minutes=120"),
        (
            {**MANIFEST, "claimables": MANIFEST["claimables"] * 2},
            "the manifest declares a kind of claim twice",
        ),
        (claims(0, ["request"]), "'record_findings' claims something that isn't an object"),
        (claims(0, {"request": "report"}), "claims 'request' as an undeclared kind"),
        (claims(0, {"request": ["request"]}), "claims 'request' as an undeclared kind"),
        (claims(0, {"ticket": "request"}), "claims 'ticket', which isn't plain text"),
        (claims(1, {"into": "request", "other": "request"}), "claims 'other', which isn't"),
        (completes(2, ["request"]), "'decide' completes something that isn't an object"),
        (completes(2, {}), "'decide' completes something that isn't an object, or nothing"),
        (completes(2, {"request": "request"}), "isn't a sorted list of kinds, each once"),
        (completes(2, {"request": []}), "isn't a sorted list of kinds, each once"),
        (completes(2, {"request": [["request"]]}), "isn't a sorted list of kinds, each once"),
        (completes(2, {"request": ["request", 1]}), "isn't a sorted list of kinds, each once"),
        (completes(2, {"request": ["request", "decision"]}), "isn't a sorted list of kinds"),
        (completes(2, {"request": ["request", "request"]}), "isn't a sorted list of kinds"),
        (completes(2, {"request": ["report"]}), "completes 'request' as an undeclared kind"),
        (completes(2, {"ticket": ["request"]}), "completes 'ticket', which isn't plain text"),
    ],
)
def test_a_bad_manifest_is_refused(manifest: dict[str, Any], problem: str) -> None:
    assert any(problem in one for one in refused(manifest))


# `MANIFEST` with an effect: an action keyed by an argument, and its own kind, claimed once.
EFFECT: dict[str, Any] = {
    **MANIFEST,
    "claimables": [
        *MANIFEST["claimables"],
        {
            "name": "tell_customer",
            "description": "Email a request's customer what was decided.",
            "roles": ["intake"],
            "minutes": 15,
            "max_minutes": 120,
            "once": True,
        },
    ],
    "actions": [
        *MANIFEST["actions"],
        {
            "name": "tell_customer",
            "roles": ["intake"],
            "input_schema": {"type": "object", "properties": {"request": REQUEST}},
            "completes": {"request": ["decision"]},
            "effect": {"key": "request"},
        },
    ],
}


def effect(kind: dict[str, Any] | None = None, **changes: Any) -> dict[str, Any]:
    """`EFFECT` with its action, and its kind, changed: a key set to None is left out."""
    manifest = copy.deepcopy(EFFECT)
    for holder, changed in ((manifest["actions"][-1], changes), (manifest["claimables"][-1], kind)):
        for key, value in (changed or {}).items():
            if value is None:
                del holder[key]
            else:
                holder[key] = value
    return manifest


def test_a_manifest_with_an_effect_is_kept() -> None:
    assert built(EFFECT) == EFFECT
    # An action may complete an effect, by its kind.
    completing = copy.deepcopy(EFFECT)
    completing["actions"][2]["completes"] = {"request": ["decision", "tell_customer"]}
    assert built(completing) == completing
    # Up to a day, its longest the default for its length.
    assert built(effect({"minutes": 200, "max_minutes": 200}))["claimables"][-1]["minutes"] == 200


@pytest.mark.parametrize(
    ("manifest", "problem"),
    [
        (effect(effect="request"), "the manifest's effect 'tell_customer' isn't an object"),
        (effect(effect={}), "'tell_customer' is keyed by None, which isn't plain text"),
        (effect(effect={"key": "ticket"}), "keyed by 'ticket', which isn't plain text"),
        (
            effect(input_schema={"type": "object", "properties": {"request": {"type": "integer"}}}),
            "keyed by 'request', which isn't plain text",
        ),
        (effect({"once": None}), "'tell_customer' has no kind of claim of its own, claimed once"),
        (effect({"once": False}), "'tell_customer' has a `once` that isn't true"),
        (effect({"once": 1}), "'tell_customer' has a `once` that isn't true"),
        (effect({"name": "telling"}), "has no kind of claim of its own, claimed once"),
        (effect({"name": "telling"}), "'telling' is claimed once, but no effect is named so"),
        (effect(effect=None), "'tell_customer' is claimed once, but no effect is named so"),
        (effect({"roles": ["investigator"]}), "its kind of claim are for different roles"),
        (effect({"max_minutes": 240}), "whose longest isn't the default"),
        (effect({"minutes": 0}), "minutes=0 isn't a whole number of minutes"),
        (effect({"name": "request"}), "the manifest declares a kind of claim twice"),
        (
            effect(completes={"request": ["decision", "tell_customer"]}),
            "the manifest's effect 'tell_customer' completes itself",
        ),
        (
            {
                **EFFECT,
                "actions": [
                    *claims(0, {"request": "tell_customer"})["actions"],
                    *EFFECT["actions"][3:],
                ],
            },
            "'record_findings' claims 'request' as an effect's kind",
        ),
    ],
)
def test_a_bad_effect_is_refused(manifest: dict[str, Any], problem: str) -> None:
    assert any(problem in one for one in refused(manifest))


def test_an_effect_s_kind_without_roles_is_for_everyone() -> None:
    # The roles of a kind may be left out in an app without roles, as if they were null.
    manifest = copy.deepcopy(EFFECT)
    manifest["roles"] = []
    for one in manifest["claimables"]:
        del one["roles"]
    for one in manifest["actions"]:
        one["roles"] = None
    assert built(manifest) == manifest
    manifest["actions"][-1]["roles"] = ["intake"]
    (problem,) = refused(manifest)
    assert "'tell_customer' and its kind of claim are for different roles" in problem


def test_an_action_can_t_claim_a_kind_declared_badly() -> None:
    problems = refused(kind(minutes=0))
    assert len(problems) == 5
    # Two actions claim it, and two complete it.
    assert sum("as an undeclared kind" in problem for problem in problems) == 4


def test_what_the_sdk_writes_passes(tmp_path: Path) -> None:
    path = tmp_path / "desk.py"
    path.write_text(
        textwrap.dedent(
            """\
            # /// script
            # dependencies = ["cliquet-sdk>=0.0.1,<0.1"]
            # ///
            \"\"\"Customer requests, investigated by agents.\"\"\"

            from enum import StrEnum
            from typing import Annotated, Literal

            from cliquet import ActionContext, App, Field

            desk = App("desk", files=["requests.csv"], roles=["intake", "owner"])
            REQUEST = desk.claimable("request", "A request, by its id", roles=["intake"])
            TEAM = desk.claimable("team", "A team", roles=["owner"], minutes=200)
            DECISION = desk.claimable("decision", "Deciding a request", roles=["owner"])


            class Team(StrEnum):
                SALES = "sales"


            @desk.action(
                roles=["intake"],
                claims={"into": REQUEST, "duplicate_": REQUEST},
                completes={"duplicate_": REQUEST},
            )
            def merge(
                ctx: ActionContext,
                into: Literal["r-1", "r-2"],
                duplicate_: Annotated[str, Field(alias="duplicate", pattern="^r-")],
            ) -> None:
                \"\"\"Merge a duplicate request into another.\"\"\"


            @desk.action(roles=["owner"], claims={"team": TEAM})
            def rename(ctx: ActionContext, team: Team, name: str) -> None:
                \"\"\"Rename a team.\"\"\"


            @desk.action(roles=["owner"], completes={"request": [REQUEST, DECISION]})
            def decide(ctx: ActionContext, request: Literal["r-1", "r-2"]) -> None:
                \"\"\"Decide a request.\"\"\"


            @desk.effect(roles=["owner"], key="team", minutes=200, completes={"request": DECISION})
            def tell_team(ctx: ActionContext, team: Team, request: str) -> None:
                \"\"\"Tell a team what was decided.\"\"\"
            """
        )
    )
    manifest = build_manifest(path, f"cliquet_test_{tmp_path.name}")
    assert [kind["max_minutes"] for kind in manifest["claimables"]] == [120, 200, 120, 200]
    assert manifest["actions"][3]["effect"] == {"key": "team"}
    assert manifest["actions"][0]["claims"] == {"into": "request", "duplicate": "request"}
    assert manifest["actions"][0]["completes"] == {"duplicate": ["request"]}
    assert manifest["actions"][2]["completes"] == {"request": ["decision", "request"]}
    assert claim_problems(manifest) == []


# `MANIFEST` with an inbox: tickets that a collector adds and intake handles, and status
# changes that a handler applies as the collector.
TICKET = {"name": "ticket", "description": "A helpdesk ticket", "add": ["collector"]}
STATUS = {"name": "status", "description": "A ticket's status change", "add": ["collector"]}
INBOX: dict[str, Any] = {
    **MANIFEST,
    "roles": [*MANIFEST["roles"], "collector"],
    "inbox": [
        {**TICKET, "roles": ["intake"], "wait_minutes": 1440, "handler": None},
        {**STATUS, "roles": ["intake"], "wait_minutes": 0, "handler": "copy_status"},
    ],
    "claimables": [
        *MANIFEST["claimables"],
        *(
            {
                "name": one["name"],
                "description": one["description"],
                "roles": ["intake"],
                "minutes": 30,
                "max_minutes": 120,
                "inbox": True,
            }
            for one in (TICKET, STATUS)
        ),
    ],
    "actions": [
        *MANIFEST["actions"],
        {
            "name": "copy_status",
            "roles": ["intake", "collector"],
            "input_schema": {
                "type": "object",
                "properties": {"item": {"$ref": "#/$defs/InboxItem"}},
                "$defs": {"InboxItem": InboxItem.model_json_schema()},
            },
        },
        {
            "name": "open_request",
            "roles": ["intake"],
            "input_schema": {"type": "object", "properties": {"ticket": {"type": "string"}}},
            "claims": {"ticket": "ticket"},
            "completes": {"ticket": ["ticket"]},
        },
    ],
}


def inbox(at: int = 1, kind: dict[str, Any] | None = None, **changes: Any) -> dict[str, Any]:
    """`INBOX` with its kind of item `at`, and that kind's claimable, changed: a key set to
    None is left out."""
    manifest = copy.deepcopy(INBOX)
    claimable = manifest["claimables"][len(MANIFEST["claimables"]) + at]
    for holder, changed in ((manifest["inbox"][at], changes), (claimable, kind)):
        for key, value in (changed or {}).items():
            if value is None:
                del holder[key]
            else:
                holder[key] = value
    return manifest


def handler(**changes: Any) -> dict[str, Any]:
    """`INBOX` with its handler's action changed."""
    manifest = copy.deepcopy(INBOX)
    manifest["actions"][-2].update(changes)
    return manifest


def test_a_manifest_with_an_inbox_is_kept() -> None:
    assert built(INBOX) == INBOX
    assert built(inbox(wait_minutes=30 * 24 * 60)) == inbox(wait_minutes=30 * 24 * 60)


@pytest.mark.parametrize(
    ("manifest", "problem"),
    [
        ({**INBOX, "inbox": "ticket"}, "the manifest's inbox isn't a list of kinds of item"),
        ({**INBOX, "inbox": []}, "the manifest's inbox isn't a list of kinds of item"),
        ({**INBOX, "inbox": [*INBOX["inbox"], "x"]}, "kinds of item must be objects"),
        (
            {**INBOX, "inbox": INBOX["inbox"] * 2},
            "the manifest declares a kind of item twice",
        ),
        (inbox(name="status-x"), "a kind of item with a name that isn't a plain word"),
        (inbox(description=" "), "'status' has no description"),
        (inbox(add=[]), "'status' has add that aren't the app's roles"),
        (inbox(add=["robot"]), "'status' has add that aren't the app's roles"),
        (inbox(add="collector"), "'status' has add that aren't the app's roles"),
        (inbox(add=["collector", "collector"]), "has add that aren't the app's roles"),
        (inbox(roles=None), "'status' has roles that aren't the app's roles"),
        (inbox(roles=["boss"]), "'status' has roles that aren't the app's roles"),
        (inbox(wait_minutes=-1), "'status' waits other than 0 to 30 days in minutes"),
        (inbox(wait_minutes=30 * 24 * 60 + 1), "waits other than 0 to 30 days"),
        (inbox(wait_minutes=True), "waits other than 0 to 30 days"),
        (inbox(wait_minutes=1.5), "waits other than 0 to 30 days"),
        (inbox(wait_minutes=None), "waits other than 0 to 30 days"),
        (inbox(roles=["investigator", "intake"]), "'status' and its kind of claim differ"),
        (inbox(kind={"description": "Other"}), "'status' and its kind of claim differ"),
        (inbox(kind={"max_minutes": 60}), "'status' has a kind of claim of other lengths"),
        (inbox(kind={"inbox": None}), "'status' has no kind of claim of its own"),
        (inbox(kind={"inbox": False}), "'status' has an `inbox` that isn't true alone"),
        (inbox(kind={"once": True}), "'status' has an `inbox` that isn't true alone"),
        (inbox(name="state"), "'status' is an inbox's, but no kind of item is named so"),
        (
            {key: value for key, value in INBOX.items() if key != "inbox"},
            "'ticket' is an inbox's, but no kind of item is named so",
        ),
        (inbox(handler="nothing"), "'status' is handled by something not an action"),
        (inbox(handler="decide"), "'status' has a handler that doesn't take the item"),
        (handler(effect={"key": "item"}), "'status' is handled by something not an action"),
        (
            handler(input_schema={"type": "object", "properties": {"item": {"type": "object"}}}),
            "'status' has a handler that doesn't take the item",
        ),
        (
            handler(
                input_schema={
                    "type": "object",
                    "properties": {"item": {"$ref": "#/$defs/InboxItem"}},
                    "$defs": {"InboxItem": {"type": "object"}},
                }
            ),
            "'status' has a handler that doesn't take the item",
        ),
        (handler(roles=["intake"]), "'status' has a handler not for every role that adds"),
        (handler(roles=None), "'status' has a handler not for every role that adds"),
        (handler(roles=[{}]), "'status' has a handler not for every role that adds"),
        (handler(completes={"item": ["status"]}), "'status' has a handler that completes it"),
    ],
)
def test_a_bad_inbox_is_refused(manifest: dict[str, Any], problem: str) -> None:
    assert any(problem in one for one in refused(manifest))


def test_what_the_sdk_writes_of_an_inbox_passes(tmp_path: Path) -> None:
    path = tmp_path / "desk.py"
    path.write_text(
        textwrap.dedent(
            """\
            # /// script
            # dependencies = ["cliquet-sdk>=0.0.1,<0.1"]
            # ///
            \"\"\"Customer requests, from a helpdesk's tickets.\"\"\"

            from datetime import timedelta

            from cliquet import ActionContext, App, InboxItem

            desk = App("desk", files=["requests.csv"], roles=["collector", "intake"])


            @desk.action(roles=["collector"])
            def copy_status(ctx: ActionContext, item: InboxItem) -> None:
                \"\"\"Copy a ticket's new status onto its request.\"\"\"


            TICKET = desk.inbox_kind(
                "ticket", "A helpdesk ticket", add=["collector"], roles=["intake"]
            )
            STATUS = desk.inbox_kind(
                "status",
                "A ticket's status change",
                add=["collector"],
                roles=["intake"],
                wait=timedelta(hours=1),
                handler=copy_status,
            )


            @desk.action(roles=["intake"], claims={"ticket": TICKET}, completes={"ticket": TICKET})
            def open_request(ctx: ActionContext, ticket: str) -> None:
                \"\"\"Turn a ticket into a request.\"\"\"
            """
        )
    )
    manifest = build_manifest(path, f"cliquet_test_{tmp_path.name}")
    assert [kind["handler"] for kind in manifest["inbox"]] == [None, "copy_status"]
    assert claim_problems(manifest) == []


def reading(reads: Any, listed: Any = True) -> dict[str, Any]:
    """`MANIFEST` with a query that reads `reads`, and `reads_listed`."""
    manifest = copy.deepcopy(MANIFEST)
    manifest["reads_listed"] = listed
    manifest["queries"] = [{"name": "waiting", "roles": None, "reads": reads}]
    return manifest


def test_a_manifest_that_lists_what_its_functions_read_is_kept() -> None:
    manifest = reading(["claims", "needs_you"])
    manifest["views"] = [{"name": "to_do", "roles": None, "reads": ["effects"]}]
    assert built(manifest) == manifest


@pytest.mark.parametrize(
    "reads", [[], "claims", ["needs_you", "claims"], ["claims", "claims"], ["files"], [1]]
)
def test_a_function_that_reads_something_else_is_refused(reads: Any) -> None:
    assert refused(reading(reads)) == [
        "the manifest's query 'waiting' reads something that isn't a sorted list of claims, "
        "effects, needs_you, each once"
    ]


def test_reads_listed_is_only_true() -> None:
    assert refused(reading(["claims"], "yes")) == ["the manifest's reads_listed isn't true"]
