import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError

from cliquet import limits
from cliquet.execution import Limits, Namespace, Program
from cliquet.function_interpreter import FunctionInterpreter
from cliquet.mcp_server import AppServer
from cliquet.outcomes import Committed
from cliquet.runtime import Replaced
from cliquet.sandbox import version_id
from cliquet.store import GitStore, Moved
from cliquet_server import apps as apps_module
from cliquet_server.apps import Apps, UnknownApp
from cliquet_server.candidate import PublishRefused
from cliquet_server.db import AppExists, Right, may
from cliquet_server.executor import BuildProblems, UnknownVersion
from cliquet_server.repos import AppRepo

from .server_helpers import (
    APPS,
    NOW,
    OWNER,
    STAFF,
    example_code,
    example_data,
    fail_first_end,
    text,
    unexpected,
)


def git(folder: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=folder, capture_output=True, text=True, check=True
    ).stdout


def test_importing_an_example(shop, apps) -> None:
    assert shop.info.published_at is not None
    assert shop.info.description.startswith("Stock for a small tea shop")
    assert len(shop.version) == 16
    assert shop.runtime.manifest["name"] == "shop"
    assert shop.instructions
    folder = apps.repo("etienne", "shop").folder
    assert "tool.uv.sources" not in (folder / "app.py").read_text()
    assert (folder / "app.py.lock").read_bytes()
    assert (folder / "data" / "products.csv").is_file()
    assert git(folder, "log", "-1", "--format=%s").strip() == "Publish: Imported from stock"


def test_an_imported_app_answers(shop) -> None:
    assert len(shop.runtime.query_json(STAFF, "stock", {})) == 5


def test_live_is_built_once(shop, apps) -> None:
    assert apps.live("etienne", "shop") is shop
    apps.forget("etienne", "shop")
    assert apps.current("etienne", "shop") is None
    assert apps.live("etienne", "shop") is not shop


def test_an_app_that_is_not_published_is_unknown(apps, database) -> None:
    with pytest.raises(UnknownApp):
        apps.live("etienne", "nope")
    database.create_app("etienne", "draft", NOW)
    with pytest.raises(UnknownApp):
        apps.live("etienne", "draft")


def test_a_taken_name_is_refused(shop, apps) -> None:
    with pytest.raises(AppExists):
        apps.import_folder(APPS / "stock", "etienne", "shop")


def test_a_bad_name_is_refused(apps, tmp_path: Path) -> None:
    folder = tmp_path / "My Shop"
    folder.mkdir()
    with pytest.raises(ValueError):
        apps.import_folder(folder, "etienne")


def test_data_that_breaks_a_rule_is_refused(apps, tmp_path: Path) -> None:
    folder = tmp_path / "bad"
    shutil.copytree(APPS / "stock", folder)
    movements = folder / "data" / "movements.csv"
    movements.write_text(
        movements.read_text() + "2026-11-10,POT-GLS,-99,sale,R-9999/POT-GLS,24.00\n"
    )
    with pytest.raises(PublishRefused) as error:
        apps.import_folder(folder, "etienne", "bad")
    assert "Stock never goes below zero" in str(error.value)
    assert apps.database.app("etienne", "bad") is None
    assert not apps.repo("etienne", "bad").folder.exists()


def test_an_invariant_that_fails_on_the_data_is_refused(apps, tmp_path: Path) -> None:
    folder = tmp_path / "failing"
    shutil.copytree(APPS / "stock", folder)
    with (folder / "app.py").open("a") as source:
        source.write(
            '\n\n@shop.invariant("Never checked")\n'
            "def fails(ctx: InvariantContext) -> list[str]:\n"
            '    raise RuntimeError("it went boom")\n'
        )
    with pytest.raises(PublishRefused) as error:
        apps.import_folder(folder, "etienne", "failing")
    assert "An invariant failed on the data: RuntimeError: it went boom" in str(error.value)
    assert apps.database.app("etienne", "failing") is None


def test_a_failed_import_grants_its_new_owner_nothing(apps, tmp_path: Path) -> None:
    folder = tmp_path / "failing"
    shutil.copytree(APPS / "stock", folder)
    with (folder / "app.py").open("a") as source:
        source.write(
            '\n\n@shop.invariant("Never checked")\n'
            "def fails(ctx: InvariantContext) -> list[str]:\n"
            '    raise RuntimeError("it went boom")\n'
        )
    with pytest.raises(PublishRefused):
        apps.import_folder(folder, "newcomer", "failing")
    person = apps.database.person_by_login("newcomer")
    assert person is not None and not may(person, Right.BUILD)


def test_an_app_with_problems_is_refused(apps, tmp_path: Path) -> None:
    folder = tmp_path / "broken"
    shutil.copytree(APPS / "stock", folder)
    source = (folder / "app.py").read_text()
    (folder / "app.py").write_text(
        source.replace(
            '"""Stock for a small tea shop: products, deliveries and sales, kept by an agent."""\n',
            "",
        )
    )
    with pytest.raises(BuildProblems):
        apps.import_folder(folder, "etienne", "broken")
    assert apps.database.app("etienne", "broken") is None
    assert not apps.repo("etienne", "broken").folder.exists()


def test_publishing_a_new_version(shop, apps) -> None:
    repo = apps.repo("etienne", "shop")
    head = repo.head()
    data = repo.data(shop.runtime.manifest["files"])
    code = repo.code()
    code["app.py"] += b"\n# a comment\n"
    live = apps.publish("etienne", "shop", code, note="A comment")
    assert live.version != shop.version
    assert repo.head() != head
    assert repo.data(live.runtime.manifest["files"]) == data
    assert apps.current("etienne", "shop") is live


# Two views an endpoint can't offer: one named like Cliquet's own tool there, and one whose
# argument is named like the one Cliquet adds to every view's tool.
RESERVED_VIEWS = b'''

@shop.view(roles=["owner"])
def execute(ctx: QueryContext) -> Screen:
    """A view named like the tool that runs programs."""
    return Screen("<p>Run</p>")


@shop.view(roles=["owner"])
def receipts(ctx: QueryContext, transaction: str | None = None) -> Screen:
    """A view whose argument is named like Cliquet's."""
    return Screen("<p>Receipts</p>")
'''
EXECUTE_VIEW = "The view execute can't be offered: execute, ask_for_file and screen_call are"


def test_a_view_named_like_cliquet_s_own_is_refused_at_publish(shop, apps) -> None:
    code = apps.repo("etienne", "shop").code()
    code["app.py"] += RESERVED_VIEWS
    with pytest.raises(PublishRefused) as error:
        apps.publish("etienne", "shop", code, note="Two more views")
    assert EXECUTE_VIEW in str(error.value)
    assert "The view receipts can't be offered: it takes an argument named transaction" in str(
        error.value
    )
    assert apps.live("etienne", "shop").version == shop.version


def test_a_version_kept_before_starts_without_those_views_and_says_why_once(
    shop, apps, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = apps.repo("etienne", "shop").code()
    code["app.py"] += RESERVED_VIEWS
    # Published as a server did before those names were Cliquet's.
    with monkeypatch.context() as before:
        before.setattr(apps_module, "view_problems", lambda manifest: [])
        apps.publish("etienne", "shop", code, note="Two more views")
    for _ in range(2):
        apps.forget("etienne", "shop")
        live = apps.live("etienne", "shop")
        assert {"execute", "receipts"} <= {view["name"] for view in live.runtime.manifest["views"]}
        server = AppServer(live.runtime, OWNER)
        views = [tool.name for tool in server.views]
        assert "till" in views and not {"execute", "receipts"} & set(views)
        # Its screens still lay it out, as its page's tabs do.
        laid_out = {"kind": "view", "name": "execute", "arguments": {}}
        shown = server.call("screen_call", laid_out, draws_screens=True)
        assert not shown.is_error and shown.structured_content["view"] == "execute"
    (kept,) = apps.database.errors("etienne", "shop", NOW)
    assert kept.start and kept.text.startswith("The app started, but without some of its views:")
    assert EXECUTE_VIEW in kept.text


def test_a_new_version_whose_transactions_don_t_end_is_not_served(
    shop, apps, monkeypatch: pytest.MonkeyPatch
) -> None:
    failed = fail_first_end(monkeypatch)
    code = apps.repo("etienne", "shop").code()
    code["app.py"] += b"\n# a comment\n"
    with pytest.raises(OSError, match="disk full"):
        apps.publish("etienne", "shop", code, note="A comment")

    assert len(failed) == 1
    assert apps.current("etienne", "shop") is None
    # The next call builds the new version again, rather than serve the one that failed.
    live = apps.live("etienne", "shop")
    assert live.runtime is not failed[0]
    assert live.runtime is not shop.runtime


@pytest.mark.parametrize(
    ("brings", "refusal"),
    [
        ({"code": {"instructions.md": b"Hello"}}, "the app has no app.py"),
        ({"restores": "abc", "migration": b""}, "a restore runs no migration, and brings no first"),
        ({"restores": "abc", "data": {}}, "a restore runs no migration, and brings no first data"),
        ({"data": {"products.csv": b"sku\n"}}, "The first data"),
    ],
)
def test_what_can_t_be_published_is_refused_before_a_build(
    shop, apps, monkeypatch: pytest.MonkeyPatch, brings: dict[str, Any], refusal: str
) -> None:
    def build(login: str) -> None:
        raise AssertionError("nothing is built")

    monkeypatch.setattr(apps.executor, "sandbox", build)
    monkeypatch.setattr(limits, "MAX_APP_DATA", 3)
    with pytest.raises(PublishRefused, match=refusal):
        apps.publish("etienne", "shop", **{"code": example_code(), "note": "", **brings})
    with pytest.raises(UnknownApp, match="etienne has no app called nope"):
        apps.publish("etienne", "nope", example_code(), note="")


@pytest.mark.parametrize("changes", [2, 3])
def test_a_publish_begins_again_when_the_data_changes_under_it(
    shop, apps, monkeypatch: pytest.MonkeyPatch, changes: int
) -> None:
    bases: list[str | None] = []
    publish = AppRepo.publish

    def overtaken(self: AppRepo, base: str | None, *args: Any, **kwargs: Any) -> str:
        # Someone sets a price once the publish has read the data and checked it.
        bases.append(base)
        if len(bases) <= changes:
            price = {"sku": "TEA-SEN", "price": f"{len(bases)}.00"}
            assert isinstance(shop.runtime.call(OWNER, "set_price", price), Committed)
        return publish(self, base, *args, **kwargs)

    monkeypatch.setattr(AppRepo, "publish", overtaken)
    code = {**example_code(), "instructions.md": b"Another way to say it."}
    if changes < 3:
        live = apps.publish("etienne", "shop", code, note="Again")
        assert live.instructions == "Another way to say it."
    else:
        # The third time, it gives up: the version before is served, as nothing was committed.
        with pytest.raises(Moved):
            apps.publish("etienne", "shop", code, note="Again")
        assert apps.current("etienne", "shop") is shop
    assert len(set(bases)) == 3
    repo = apps.repo("etienne", "shop")
    assert f"{changes}.00".encode() in repo.data(["products.csv"])["products.csv"]


def lose_the_registry_once(apps: Apps, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Make the next call of the database's method `name` fail, as when the database goes away,
    and the ones after it work."""
    real = getattr(apps.database, name)

    def lost(*args: object, **kwargs: object) -> None:
        monkeypatch.setattr(apps.database, name, real)
        raise OperationalError("UPDATE apps", {}, Exception("the database went away"))

    monkeypatch.setattr(apps.database, name, lost)


@pytest.mark.parametrize("write", ["mark_published", "keep_manifest"])
def test_a_version_the_registry_misses_is_served_all_the_same(
    shop, apps, monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    code = apps.repo("etienne", "shop").code()
    # An app's docstring describes it.
    code["app.py"] = code["app.py"].replace(b'"""Stock for a small tea shop', b'"""A tea shop')
    lose_the_registry_once(apps, monkeypatch, write)
    with pytest.raises(OperationalError):
        apps.publish("etienne", "shop", code, note="A description")

    # The commit made it live: the version before never runs on its data again.
    live = apps.live("etienne", "shop")
    assert live.version == apps.repo("etienne", "shop").version() != shop.version
    # The lists then say of it what they would have.
    assert live.info.description.startswith("A tea shop: products")
    assert live.info == apps.database.app("etienne", "shop")


RENAME = b'''\
from pathlib import Path


def migrate() -> None:
    """Call the rooibos a tea."""
    products = Path("products.csv")
    products.write_text(products.read_text().replace("Rooibos 100 g", "Rooibos tea 100 g"))
'''


def test_a_version_whose_files_don_t_reach_the_disk_is_served_all_the_same(
    shop, apps, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = apps.repo("etienne", "shop").code()
    code["app.py"] += b"\n# a comment\n"
    mirror = GitStore._mirror

    def full(*args: object) -> None:
        # After HEAD moved, and once: the next write puts the files right.
        monkeypatch.setattr(GitStore, "_mirror", mirror)
        raise OSError("disk full")

    monkeypatch.setattr(GitStore, "_mirror", full)
    live = apps.publish("etienne", "shop", code, note="A comment", migration=RENAME)
    assert live.version == apps.repo("etienne", "shop").version() != shop.version

    # A change builds on the data the migration made, not on that of the disk.
    price = {"sku": "TEA-SEN", "price": "9.00"}
    assert isinstance(live.runtime.call(OWNER, "set_price", price), Committed)
    kept = apps.repo("etienne", "shop").data(["products.csv"])["products.csv"]
    assert b"Rooibos tea 100 g" in kept and b"9.00" in kept
    assert (live.runtime.store.data_dir / "products.csv").read_bytes() == kept


def test_the_version_before_writes_nothing_once_a_new_one_is_live(shop, apps) -> None:
    repo = apps.repo("etienne", "shop")
    price = {"sku": "TEA-SEN", "price": "9.00"}
    runs = []

    def raise_the_price(app: Any, cliquet: Any) -> None:
        app.set_price(**price)
        runs.append(repo.head())
        # The app is published again while the program runs. As its data moved, it would run
        # again, with the code of the version before.
        code = repo.code()
        code["app.py"] += b"\n# a comment\n"
        apps.publish("etienne", "shop", code, note="A comment")

    limits = Limits(seconds=10, memory=10**8, calls=10)
    program = Program("the function", (Namespace("app", None), Namespace("cliquet", None)), limits)
    with pytest.raises(Replaced):
        shop.runtime.execute(OWNER, program, FunctionInterpreter(raise_the_price), person=OWNER.id)
    # A call that waited for the publish to end is no different.
    with pytest.raises(Replaced):
        shop.runtime.call(OWNER, "set_price", price)
    assert len(runs) == 1
    (publish, before) = repo.publishes()
    assert (publish.commit, before.commit) == (repo.head(), runs[0])

    # Made again, it is the new version's.
    assert isinstance(
        apps.live("etienne", "shop").runtime.call(OWNER, "set_price", price), Committed
    )


def test_a_call_under_way_when_its_app_is_deleted_says_so(
    shop, apps, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = apps.executor.sandbox("etienne")
    run = client.run

    def deleted(*args: Any) -> Any:
        # The owner deletes the app while the action runs, which stops the action's worker.
        monkeypatch.setattr(client, "run", run)
        apps.delete("etienne", "shop")
        return {"error": {"kind": "failed", "message": "the worker stopped during the call"}}

    monkeypatch.setattr(client, "run", deleted)
    answer = AppServer(shop.runtime, OWNER).call("set_price", {"sku": "TEA-SEN", "price": "9.00"})
    assert text(answer) == (
        "Not done: the app was moved to another address or deleted meanwhile, so this call "
        "changed nothing. List your apps to find it."
    )
    assert unexpected(caplog) == []
    assert not apps.repo("etienne", "shop").folder.exists()


def test_a_sandbox_is_sent_the_code_of_the_version_it_lost(
    shop, apps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never that of the version published since, which would answer in its place."""
    code = apps.repo("etienne", "shop").code()
    code["app.py"] += b"\n# a comment\n"
    live = apps.publish("etienne", "shop", code, note="A comment")
    client = apps.executor.sandbox("etienne")
    run, put = client.run, client.put_version
    sent = []

    def lost(*args: Any) -> Any:
        monkeypatch.setattr(client, "run", run)
        raise UnknownVersion("unknown version")

    def put_version(login: str, app: str, version: str, files: dict[str, bytes]) -> Any:
        sent.append((version, version_id(files)))
        return put(login, app, version, files)

    monkeypatch.setattr(client, "run", lost)
    monkeypatch.setattr(client, "put_version", put_version)
    assert len(shop.runtime.query_json(STAFF, "stock", {})) == 5
    assert sent == [(shop.version, shop.version)]
    assert live.version != shop.version


def test_a_first_publish_the_registry_misses_is_made_again(
    apps, database, monkeypatch: pytest.MonkeyPatch
) -> None:
    database.create_app("etienne", "fresh", NOW)
    code, data = example_code(), example_data()
    lose_the_registry_once(apps, monkeypatch, "mark_published")
    with pytest.raises(OperationalError):
        apps.publish("etienne", "fresh", code, note="First", data=data)
    # Nobody can use it.
    with pytest.raises(UnknownApp):
        apps.live("etienne", "fresh")

    # The app's first data is the second publish's, and nothing of the first's.
    products = {"products.csv": data["products.csv"]}
    apps.publish("etienne", "fresh", code, note="First, again", data=products)

    repo = apps.repo("etienne", "fresh")
    assert repo.data(repo.data_names()) == products
    assert apps.live("etienne", "fresh").info.published_at is not None
    assert [one.note for one in repo.publishes()] == ["First, again", "First"]


def test_data_people_changed_is_never_replaced_by_first_data(
    shop, apps, monkeypatch: pytest.MonkeyPatch
) -> None:
    price = {"sku": "TEA-SEN", "price": "9.00"}
    assert isinstance(shop.runtime.call(OWNER, "set_price", price), Committed)
    repo = apps.repo("etienne", "shop")
    head = repo.head()

    # As after a restore of a database from before the app's first publish.
    unpublished = replace(shop.info, published_at=None)
    monkeypatch.setattr(apps.database, "app", lambda login, name: unpublished)
    with pytest.raises(PublishRefused) as error:
        apps.publish("etienne", "shop", example_code(), note="First", data=example_data())

    assert "the app is live" in str(error.value)
    assert repo.head() == head


def test_publishing_the_same_code_commits_nothing(shop, apps) -> None:
    repo = apps.repo("etienne", "shop")
    head = repo.head()
    apps.publish("etienne", "shop", repo.code(), note="Same")
    assert repo.head() == head


def test_first_data_must_be_declared(apps, database) -> None:
    database.create_app("etienne", "fresh", NOW)
    with pytest.raises(PublishRefused) as error:
        apps.publish("etienne", "fresh", example_code(), note="first", data={"other.csv": b""})
    assert "other.csv" in str(error.value)


def test_data_is_for_the_first_publish_only(shop, apps) -> None:
    with pytest.raises(PublishRefused) as error:
        apps.publish("etienne", "shop", apps.repo("etienne", "shop").code(), note="x", data={})
    assert "the app is live" in str(error.value)
