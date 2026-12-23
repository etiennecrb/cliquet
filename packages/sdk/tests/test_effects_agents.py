"""Effects as an agent meets them: a real program checked against the stubs, and an app whose
only reason to list what needs you is its effect."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from effects_app import COMMITMENTS, KEY, OWNER, RUN_A, Office, office_at, serve
from test_runtime import NOW

from cliquet import tools
from cliquet.interpreter import MontyInterpreter
from cliquet.mcp_server import AppServer
from cliquet.roles import access
from cliquet.runtime import count_needs_you

TELL = 'app.tell_customer(decision="d-7", draft="m-12")'


@pytest.fixture
def office(tmp_path: Path) -> Iterator[Office]:
    yield from office_at(tmp_path / "commitments")


def test_a_real_program_asks_reports_and_lists_against_the_stubs(office: Office) -> None:
    server = AppServer(office.rt, RUN_A, interpreter=MontyInterpreter())
    asked = server.call("execute", {"code": TELL, "remark": "told d-7", "request_id": "r-1"})
    assert not asked.is_error, asked.content
    (effect,) = (asked.structured_content or {})["effects"]
    assert (effect["key"], effect["status"]) == (KEY, "claimed")
    assert "claimed for you: perform each" in str(asked.content)
    # Sent again with its request id: answered as it is now, with its claim.
    replayed = server.call("execute", {"code": TELL, "remark": "told d-7", "request_id": "r-1"})
    assert (replayed.structured_content or {})["effects"] == [effect]
    report = (
        f'cliquet.effect_done(claim="{effect["claim"]}", result={{"message_id": "m-91"}})["status"]'
    )
    done = server.call("execute", {"code": report})
    assert not done.is_error, done.content
    assert (done.structured_content or {})["result"] == "done"
    listed = '[one["key"] for one in cliquet.effects(status="done")]'
    found = server.call("execute", {"code": listed, "read_only": True})
    assert (found.structured_content or {})["result"] == [KEY]


@pytest.fixture
def effects_only(tmp_path: Path) -> Iterator[Office]:
    """The app without `withdraw`, so no action completes anything: only its effect lists
    what needs you."""
    start = COMMITMENTS.index('@commitments.action(roles=["communication"], completes=')
    end = COMMITMENTS.index("@commitments.action", start + 1)
    clock = [NOW]
    folder = tmp_path / "commitments"
    rt = serve(folder, lambda: clock[0], COMMITMENTS[:start] + COMMITMENTS[end:])
    yield Office(rt, clock, folder)
    rt.close()


def test_an_app_whose_only_effect_needs_you_lists_it(effects_only: Office) -> None:
    office = effects_only
    manifest = office.rt.manifest
    owner = access(manifest, "owner", owner=True)
    assert not owner.completes
    names = [tool.name for tool in tools.built_ins(owner)]
    assert {"needs_you", "dismiss"} <= set(names)
    assert "needs_you()" in tools.BUILT_IN["needs_you"].instructions(owner)
    office.tell()
    office.at(16)

    def counted() -> int | None:
        rt = office.rt
        files = (rt.manifest, rt.store.data_dir, rt.store.git_dir)
        return count_needs_you(*files, owner=True, roles=[], now=office.clock[0])

    assert office.rt.needs_you_count(OWNER) == counted() == 1
    (item,) = office.rt.needs_you(OWNER)["items"]
    assert item["source"] == "effect"
    server = AppServer(office.rt, RUN_A, interpreter=MontyInterpreter())
    code = '[item["key"] for item in cliquet.needs_you()["items"]]'
    found = server.call("execute", {"code": code, "read_only": True})
    assert (found.structured_content or {})["result"] == [KEY]

    def dismiss(app: Any, cliquet: Any) -> Any:
        return cliquet.dismiss(key=KEY)

    done = office.execute(dismiss, OWNER)
    assert getattr(done, "value", None) is True
    assert office.rt.needs_you(OWNER)["items"] == [] and counted() == 0
    dismissed = AppServer(office.rt, OWNER).call_built_in("dismiss", {"key": KEY})
    assert dismissed.structured_content == {"dismissed": False}
