"""The kinds of claim a manifest declares, and what its actions claim or complete, checked
again by the server: the manifest comes from the sandbox."""

import base64
import copy
import textwrap
from pathlib import Path
from typing import Any

import httpx
import pytest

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
