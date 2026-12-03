"""A query or a view gets `ctx.claims`, `ctx.needs_you` and `ctx.effects` only when its code
reads them, as its manifest's `reads` lists them: a query that reads none costs no claim,
dropped-item or effect work, a read the scan missed fails loudly, and a manifest from before
`reads` gets them all."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from effects_app import COMMITMENTS, NOW, OWNER, Office, serve

from cliquet.context import QueryContext
from cliquet.errors import AppFailed
from cliquet.worker import Worker, handle

ROLES = ["owner", "communication", "account_owner", "reader"]

SOURCE = (
    COMMITMENTS
    + """

def _waiting(ctx: QueryContext) -> list[str]:
    return [one.key for one in _items(ctx)]


def _items(ctx: QueryContext) -> tuple:
    # Each helper names the other: the scan follows them once.
    return ctx.needs_you if _waiting else ()


@commitments.view(roles=ROLES)
def to_do(ctx: QueryContext) -> Screen:
    \"\"\"What needs the caller, through a helper of the module.\"\"\"
    return Screen("<p>{{ keys | join(', ') }}</p>", keys=_waiting(ctx))


@commitments.query(roles=ROLES)
def sly(ctx: QueryContext) -> int:
    \"\"\"What needs the caller, read in a way the scan can't see.\"\"\"
    return len(ctx.__getattribute__("needs_" + "you"))


@commitments.view(roles=ROLES)
def peeking(ctx: QueryContext) -> Screen:
    \"\"\"What needs the caller, read in a way the scan can't see.\"\"\"
    return Screen("<p>{{ count }}</p>", count=sly(ctx))


from cliquet import QueryContext as Q


def _count(source) -> int:
    # Its parameter receives the context, whatever its name.
    return len(getattr(source, "effects"))


@commitments.query(roles=ROLES)
def counted(c: Q) -> int:
    \"\"\"The effects, counted by a helper: its context is its first parameter.\"\"\"
    return _count(source=c)


def _peek(source) -> int:
    return len(getattr(source, "needs_" + "you"))


@commitments.query(roles=ROLES)
def peeked(ctx: QueryContext) -> int:
    \"\"\"What needs the caller, read by a helper with a name it can't know.\"\"\"
    return _peek(ctx)


@commitments.view(roles=ROLES)
def aliased(c: Q) -> Screen:
    \"\"\"The context, by another name, handed to the template.\"\"\"
    return Screen("<p>{{ c.needs_you | length }}</p>", c=c)


class Box:
    def __init__(self, ctx: QueryContext) -> None:
        self.ctx = ctx

    def count(self) -> int:
        return len(getattr(self.ctx, "needs_" + "you"))


@commitments.query(roles=ROLES)
def boxed(ctx: QueryContext) -> int:
    \"\"\"The context handed to a class.\"\"\"
    return Box(ctx).count()


@commitments.query(roles=ROLES)
def named(ctx: QueryContext) -> int:
    \"\"\"What needs the caller, read with getattr and its name written out.\"\"\"
    return len(getattr(ctx, "needs_you", ()))


@commitments.view(roles=ROLES)
def handed(ctx: QueryContext) -> Screen:
    \"\"\"The context handed to the template itself.\"\"\"
    return Screen("<p>{{ ctx.needs_you | length }}</p>", ctx=ctx)


@commitments.query(roles=ROLES)
def through_a_lambda(ctx: QueryContext) -> int:
    \"\"\"The context handed to a lambda.\"\"\"
    return (lambda c: len(c.claims))(ctx)


@commitments.query(roles=ROLES)
def by_any_name(ctx: QueryContext, attribute: str = "claims") -> int:
    \"\"\"The context read with getattr and a name the scan can't know.\"\"\"
    return len(getattr(ctx, attribute))
"""
)


@pytest.fixture
def office(tmp_path: Path) -> Iterator[Office]:
    clock = [NOW]
    folder = tmp_path / "commitments"
    rt = serve(folder, lambda: clock[0], SOURCE)
    yield Office(rt, clock, folder)
    rt.close()


def entries(office: Office) -> dict[str, dict[str, Any]]:
    manifest = office.rt.manifest
    return {one["name"]: one for one in [*manifest["queries"], *manifest["views"]]}


def test_the_manifest_lists_what_each_function_reads(office: Office) -> None:
    listed = entries(office)
    assert office.rt.manifest["reads_listed"] is True
    assert "reads" not in listed["told"]
    assert listed["sent"]["reads"] == listed["outbox"]["reads"] == ["effects"]
    # Through the module's functions it calls, followed in turn.
    assert listed["to_do"]["reads"] == ["needs_you"]
    assert "reads" not in listed["sly"]
    assert listed["named"]["reads"] == ["needs_you"]
    assert listed["counted"]["reads"] == ["effects"]
    # The context goes where the scan can't follow it: everything is built.
    for name in ("handed", "through_a_lambda", "by_any_name", "peeked", "aliased", "boxed"):
        assert listed[name]["reads"] == ["claims", "effects", "needs_you"]


def test_a_query_that_reads_none_does_no_such_work(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    office.claimed("d-7")
    office.at(16)  # the effect is ambiguous: it needs someone

    def never(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("built what the query doesn't read")

    for work in ("live_claims", "needs_you", "effects_for_view"):
        monkeypatch.setattr(office.rt, work, never)
    assert "d-7" in office.rt.query_json(OWNER, "told", {})
    office.rt.changes_since(OWNER, "told", {}, "2026-10-20T00:00:00+02:00")


def test_a_view_reads_what_needs_you_through_a_helper(office: Office) -> None:
    office.claimed("d-7")
    office.at(16)
    assert "tell_customer:d-7" in str(office.rt.view(OWNER, "to_do"))


def test_a_read_the_scan_missed_fails_loudly(office: Office) -> None:
    office.claimed("d-7")
    office.at(16)
    for run in (
        lambda: office.rt.query_json(OWNER, "sly", {}),
        lambda: office.rt.changes_since(OWNER, "sly", {}, "2026-10-20T00:00:00+02:00"),
    ):
        with pytest.raises(AppFailed) as error:
            run()
        assert str(error.value).startswith("NotRead: the query sly read ctx.needs_you")
        assert "in a function of the app's module that it calls" in str(error.value)


def test_a_manifest_from_before_reads_gets_them_all(office: Office) -> None:
    office.claimed("d-7")
    office.at(16)
    manifest = office.rt.manifest
    del manifest["reads_listed"]
    for one in [*manifest["queries"], *manifest["views"]]:
        one.pop("reads", None)
    assert office.rt.query_json(OWNER, "sly", {}) == 1


def test_a_context_built_by_hand_has_them_all() -> None:
    ctx = QueryContext(OWNER, NOW)
    assert (dict(ctx.claims), tuple(ctx.needs_you), ctx.effects) == ({}, (), ())


def test_the_worker_reads_what_wasn_t_built_from_the_request(office: Office) -> None:
    worker = office.rt.engine
    assert isinstance(worker, Worker)
    sent = {"caller": {"id": "sam", "role": "owner"}, "now": NOW.isoformat(), "files": {}}
    query = {"op": "query", "name": "sly", "arguments": {}, **sent}
    assert handle(worker, office.folder, query) == {"result": 0}
    answer = handle(worker, office.folder, {**query, "unbuilt": ["needs_you"]})
    assert answer["error"]["message"].startswith("NotRead: the query sly read ctx.needs_you")


def test_what_the_scan_can_t_follow_gets_everything(office: Office) -> None:
    office.claimed("d-7")
    office.at(16)
    assert office.rt.query_json(OWNER, "named", {}) == 1
    assert office.rt.view(OWNER, "handed")["body"] == [["p", {}, "1"]]
    assert office.rt.query_json(OWNER, "through_a_lambda", {}) == 0
    assert office.rt.query_json(OWNER, "by_any_name", {"attribute": "effects"}) == 1
    assert office.rt.query_json(OWNER, "counted", {}) == 1
    for name in ("peeked", "boxed"):
        assert office.rt.query_json(OWNER, name, {}) == 1
    assert office.rt.view(OWNER, "aliased")["body"] == [["p", {}, "1"]]


def test_the_check_lays_out_each_view_as_a_request_does(office: Office) -> None:
    worker = office.rt.engine
    assert isinstance(worker, Worker)
    files = office.rt.store.read_declared(office.rt.store.head(), worker.manifest["files"])
    problems = [p for p in worker.check(NOW, files).views if "NotRead" in p.message]
    assert [p.where for p in problems] == [f"view peeking, as {role}" for role in ROLES]
    assert "the view peeking read ctx.needs_you" in problems[0].message


def test_a_context_shows_what_wasn_t_built_without_raising() -> None:
    ctx = QueryContext(OWNER, NOW, _unbuilt=frozenset({"needs_you"}), _function="query sly")
    assert "needs_you=<not built>" in repr(ctx) and "claims={}" in repr(ctx)
    assert ctx == QueryContext(OWNER, NOW, _unbuilt=frozenset({"needs_you"}))
    assert ctx != QueryContext(OWNER, NOW)
