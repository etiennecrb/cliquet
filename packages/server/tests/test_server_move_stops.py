"""A move to another account cut off at any moment: the server's next start leaves the app whole
at one of its two addresses, and nobody fills or removes its folder meanwhile."""

import fcntl
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from cliquet.store import StoreError
from cliquet_server import apps as apps_module
from cliquet_server import cli
from cliquet_server import moves as moves_module
from cliquet_server.app import create_app
from cliquet_server.apps import Apps, PublishRefused
from cliquet_server.builder.errors import BuilderError
from cliquet_server.db import AppExists
from cliquet_server.executor import LocalExecutor
from cliquet_server.moves import Moves, MoveUnsettled
from cliquet_server.repos import AppRepo

from .server_helpers import APPS, NOW, git
from .test_server_embed import EMBED_TOKEN, embed_settings, error
from .test_server_embed_move import NEW, OLD, head, move, office, sell

NOTE = "ada.shop.bob.shop"


class Stop(BaseException):
    """The server stops here: nothing after it runs, not even what handles its errors."""


@pytest.fixture
def start(tmp_path: Path, executor: LocalExecutor) -> Callable[[], Starlette]:
    """Start the server, again each time, on the same data folder."""
    return lambda: create_app(embed_settings(tmp_path), executor=executor, clock=lambda: NOW)


@pytest.fixture
def server(start: Callable[[], Starlette]) -> Iterator[Starlette]:
    """A server where ada's shop has a change of cleo's, and a draft."""
    server = start()
    with api(server) as client:
        office(server, client)
        sell(server.state.apps, OLD, "R-1")
        server.state.builder.list_files(*OLD)
        yield server


def api(server: Starlette) -> TestClient:
    """The embedding app's client."""
    return TestClient(server, headers={"Authorization": f"Bearer {EMBED_TOKEN}"})


def notes(server: Starlette) -> list[str]:
    """The notes of the moves that aren't settled."""
    return sorted(one.name for one in server.state.apps.moves.folder.iterdir())


def cut_off(server: Starlette, monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop the server in the move of ada's shop to bob, once its folder is moved."""
    with monkeypatch.context() as patched:
        patched.setattr(apps_module, "sync_folder", stop)
        with pytest.raises(Stop):
            server.state.accounts.move_app(*OLD, *NEW)
    apps = server.state.apps
    assert apps.repo(*NEW).exists() and not apps.repo(*OLD).folder.exists()
    assert apps.database.app(*OLD) is not None and notes(server) == [NOTE]


def stop(*_: Any) -> Any:
    raise Stop


def after(real: Callable[..., Any]) -> Callable[..., Any]:
    """`real`, then a stop."""

    def run(*args: Any) -> None:
        real(*args)
        raise Stop

    return run


def is_whole_at(server: Starlette, address: tuple[str, str], commit: str | None) -> None:
    """Check that the shop is at `address` alone, its rows and its folder, and works there."""
    apps = server.state.apps
    other = NEW if address == OLD else OLD
    assert apps.database.app(*address) is not None and apps.database.app(*other) is None
    assert not apps.repo(*other).folder.exists()
    assert head(apps, address) == commit
    assert sell(apps, address, f"R-{commit}"[:20]) == head(apps, address)
    assert git(apps.repo(*address).folder, "status", "--porcelain") == ""
    assert notes(server) == []


STOPS: dict[str, tuple[Any, str, Callable[..., Any], tuple[str, str]]] = {
    "before the note": (Moves, "note", stop, OLD),
    "after the note": (Moves, "note", after(Moves.note), OLD),
    "after the rename": (apps_module, "sync_folder", stop, OLD),
    "after the commit": (Apps, "_stop_serving", stop, NEW),
    "before the note is removed": (Moves, "settle", stop, NEW),
    "after the note is removed": (Moves, "settle", after(Moves.settle), NEW),
}


@pytest.mark.parametrize("moment", STOPS)
def test_a_start_after_a_stop_at_any_moment_leaves_the_app_whole(
    server: Starlette,
    start: Callable[[], Starlette],
    monkeypatch: pytest.MonkeyPatch,
    moment: str,
) -> None:
    where, name, instead, then_at = STOPS[moment]
    commit = head(server.state.apps, OLD)
    with monkeypatch.context() as patched:
        patched.setattr(where, name, instead)
        with pytest.raises(Stop):
            server.state.accounts.move_app(*OLD, *NEW)

    again = start()
    is_whole_at(again, then_at, commit)
    # The draft stays with an app that stays.
    if moment != "after the note is removed":
        assert again.state.builder.drafts.exists(*OLD) == (then_at == OLD)
    assert not again.state.builder.drafts.exists(*NEW)
    # Sent again, the same request finds it moved, or moves it.
    commit = head(again.state.apps, then_at)
    with api(again) as client:
        assert move(client).status_code == (200 if then_at == OLD else 404)
    is_whole_at(again, NEW, commit)


def test_a_stop_as_the_server_settles_a_move_is_settled_by_the_next_start(
    server: Starlette, start: Callable[[], Starlette], monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = head(server.state.apps, OLD)
    cut_off(server, monkeypatch)
    with monkeypatch.context() as patched:
        patched.setattr(moves_module, "sync_folder", stop)
        with pytest.raises(Stop):
            start()
    assert notes(server) == [NOTE]
    is_whole_at(start(), OLD, commit)


@pytest.fixture(params=["the server lives on", "the server starts again"])
def half(
    request: pytest.FixtureRequest,
    server: Starlette,
    start: Callable[[], Starlette],
    monkeypatch: pytest.MonkeyPatch,
) -> Starlette:
    """A server where ada's shop was cut off on its way to bob: one that couldn't read what its
    database kept, so its folder waits at bob's, or one that started since."""
    if request.param == "the server starts again":
        cut_off(server, monkeypatch)
        return start()
    apps = server.state.apps
    real = apps.database.move_app

    def away(*_: Any) -> Any:
        raise OSError("the database is away")

    def move_app(*args: Any) -> Any:
        def files() -> None:
            args[-1]()
            away()

        return real(*args[:-1], files)

    with monkeypatch.context() as patched, api(server) as client:
        patched.setattr(apps.database, "move_app", move_app)
        # Read once the folder moved only.
        patched.setattr(Moves, "settle", away)
        assert move(client).status_code == 500
    assert apps.repo(*NEW).exists() and notes(server) == [NOTE]
    return server


def test_an_app_the_new_owner_makes_and_deletes_meanwhile_takes_nothing(half: Starlette) -> None:
    apps, builder = half.state.apps, half.state.builder
    folder = apps.repo(*OLD if apps.repo(*OLD).exists() else NEW)
    commit = folder.head()
    builder.create_app(*NEW)
    assert head(apps, OLD) == commit and not apps.repo(*NEW).folder.exists()
    with api(half) as client:
        # bob has an app of that name now.
        assert move(client).status_code == 409
        builder.delete_app(*NEW, "shop")
        is_whole_at(half, OLD, commit)
        commit = head(apps, OLD)
        assert move(client).status_code == 200
    is_whole_at(half, NEW, commit)


def test_an_app_the_new_owner_imports_meanwhile_is_theirs_alone(half: Starlette) -> None:
    apps = half.state.apps
    apps.import_folder(APPS / "stock", *NEW)
    bobs = head(apps, NEW)
    # Each has their own, with its own history.
    assert sell(apps, OLD, "R-2") == head(apps, OLD)
    assert head(apps, NEW) == bobs
    assert len(git(apps.repo(*NEW).folder, "log", "--format=%H").split()) == 1
    assert len(git(apps.repo(*OLD).folder, "log", "--format=%H").split()) == 3


def test_the_new_owner_s_account_deleted_meanwhile_takes_nothing(half: Starlette) -> None:
    # Without the server's start of its apps, which would settle the move by itself.
    half.state.accounts.delete("bob")
    apps = half.state.apps
    assert not apps.owner_folder("bob").exists()
    is_whole_at(half, OLD, head(apps, OLD))
    with api(half) as client:
        assert move(client, owner="cleo").status_code == 200


def test_the_old_owner_s_account_deleted_meanwhile_leaves_nothing(half: Starlette) -> None:
    with api(half) as client:
        assert client.delete("/embed/people/ada").status_code == 204
    apps = half.state.apps
    assert apps.database.app(*OLD) is None and notes(half) == []
    assert not apps.repo(*OLD).folder.exists() and not apps.repo(*NEW).folder.exists()


def test_the_app_deleted_meanwhile_leaves_nothing(half: Starlette) -> None:
    half.state.apps.delete(*OLD)
    apps = half.state.apps
    assert not apps.repo(*OLD).folder.exists() and not apps.repo(*NEW).folder.exists()
    assert notes(half) == []


def test_the_app_goes_on_at_its_old_address_meanwhile(half: Starlette) -> None:
    apps, builder = half.state.apps, half.state.builder
    # Its draft starts from its code, never from none.
    builder.drafts.remove(*OLD)
    assert builder.list_files(*OLD)["draft"]
    is_whole_at(half, OLD, head(apps, OLD))


def test_a_call_meanwhile_reaches_the_app(half: Starlette) -> None:
    assert sell(half.state.apps, OLD, "R-2") == head(half.state.apps, OLD)
    is_whole_at(half, OLD, head(half.state.apps, OLD))


def test_reading_an_app_s_data_never_makes_its_folder(server: Starlette) -> None:
    # Else the app could never come back to it.
    repo = server.state.apps.repo("ada", "gone")
    with pytest.raises(StoreError, match="moved to another address or deleted"):
        repo.data_store()
    assert not repo.folder.exists()


@pytest.mark.parametrize("read", ["head", "data_store"])
def test_reading_an_app_as_it_moves_leaves_no_folder_behind(
    server: Starlette, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    apps = server.state.apps
    repo, commit = apps.repo(*OLD), head(apps, OLD)
    real = AppRepo.exists

    def exists(self: AppRepo) -> bool:
        """The app is there, and moves before it is read."""
        found = real(self)
        if self is repo:
            server.state.accounts.move_app(*OLD, *NEW)
        return found

    with monkeypatch.context() as patched:
        patched.setattr(AppRepo, "exists", exists)
        with pytest.raises(StoreError, match="moved to another address or deleted"):
            getattr(repo, read)()
    is_whole_at(server, NEW, commit)
    # So an app can take the address again.
    server.state.builder.create_app(*OLD)


def test_a_publish_meanwhile_goes_to_the_app_s_own_history(half: Starlette) -> None:
    apps = half.state.apps
    code = {**apps_module.bundle_of(APPS / "stock"), "instructions.md": b"Sell tea."}
    apps.publish(*OLD, code, note="Say what to do")
    assert not apps.repo(*NEW).folder.exists()
    assert len(git(apps.repo(*OLD).folder, "log", "--format=%H").split()) == 3


def test_a_move_whose_rows_were_kept_though_the_database_s_answer_was_lost_is_done(
    server: Starlette, monkeypatch: pytest.MonkeyPatch
) -> None:
    apps = server.state.apps
    commit = head(apps, OLD)
    real = apps.database.move_app

    def move_app(*args: Any) -> Any:
        real(*args)
        raise OSError("the connection was lost")

    monkeypatch.setattr(apps.database, "move_app", move_app)
    with api(server) as client:
        answer = move(client)
    assert answer.status_code == 200 and answer.json()["app"] == "bob/shop"
    assert not server.state.builder.drafts.exists(*OLD)
    is_whole_at(server, NEW, commit)


def test_files_a_stop_can_t_have_left_are_never_touched(
    server: Starlette,
    start: Callable[[], Starlette],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cut_off(server, monkeypatch)
    waiting = head(server.state.apps, NEW)
    # Someone put another folder where the app's goes back.
    other = server.state.apps.repo(*OLD).folder
    (other / ".git").mkdir(parents=True)
    (other / "mine").write_text("kept")

    again = start()
    assert "was cut off, and its files aren't where a stop leaves them" in caplog.text
    apps, builder = again.state.apps, again.state.builder
    with api(again) as client:
        refused = move(client)
        assert refused.status_code == 409 and "use another name" in error(refused)
        with pytest.raises(BuilderError, match=r"ada/shop to bob/shop was cut off.*another name"):
            builder.create_app(*NEW)
        with pytest.raises(MoveUnsettled):
            apps.import_folder(APPS / "stock", *NEW)
        with pytest.raises(PublishRefused, match="was cut off"):
            apps.publish(*OLD, {"app.py": b""}, note="Over it")
        with pytest.raises(MoveUnsettled):
            apps.delete(*OLD)
        # Its draft stays, whether the move was cut off before the deletion or as it waited.
        for delete in (lambda: builder.delete_app(*OLD, "shop"), lambda: builder.remove_app(*OLD)):
            with pytest.raises(BuilderError, match="was cut off"):
                delete()
            assert builder.drafts.exists(*OLD)
        # Nor does one start from none of its files.
        builder.drafts.remove(*OLD)
        with pytest.raises(BuilderError, match="was cut off"):
            builder.change_files(*OLD, files={"instructions.md": "Sell tea."})
        assert not builder.drafts.exists(*OLD)
        monkeypatch.setenv("CLIQUET_DATA_DIR", str(tmp_path / "cliquet-data"))
        monkeypatch.setenv("CLIQUET_DEV_LOGIN", "ada")
        assert cli.main(["import", str(APPS / "stock"), "--owner", "bob", "--name", "shop"]) == 1
        # bob's account closes, and what waits in its folder stays until it is settled.
        assert client.delete("/embed/people/bob").status_code == 204
        assert client.get("/embed/people/bob").status_code == 404
        assert head(apps, NEW) == waiting and (other / "mine").read_text() == "kept"
        assert notes(again) == [NOTE]
    # Once whoever runs the server took it away, the next start finishes both.
    (other / "mine").unlink()
    (other / ".git").rmdir()
    other.rmdir()
    last = start()
    is_whole_at(last, OLD, waiting)
    last.state.accounts.finish()
    assert not last.state.apps.owner_folder("bob").exists()


def test_files_that_no_note_tells_of_are_no_app_s(server: Starlette) -> None:
    # The app's files are lost, and a deleted app's, or its own, wait at the new address.
    apps, builder = server.state.apps, server.state.builder
    commit = head(apps, OLD)
    stray = apps.repo(*NEW)
    stray.folder.parent.mkdir(parents=True, exist_ok=True)
    apps.repo(*OLD).folder.rename(stray.folder)
    with api(server) as client:
        refused = move(client)
        assert refused.status_code == 409
        assert "The files of ada/shop aren't on this server" in error(refused)
    with pytest.raises(BuilderError, match="Files are left where bob/shop would go"):
        builder.create_app(*NEW)
    assert apps.database.app(*OLD) is not None and apps.database.app(*NEW) is None
    assert stray.head() == commit and not apps.repo(*OLD).folder.exists()
    assert notes(server) == []


def test_a_move_whose_note_can_t_be_written_changes_nothing(
    server: Starlette, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = head(server.state.apps, OLD)
    real = Path.touch

    def touch(self: Path, *args: Any, **options: Any) -> None:
        if self.name == NOTE:
            raise OSError("no space left on device")
        real(self, *args, **options)

    with monkeypatch.context() as patched, api(server) as client:
        patched.setattr(Path, "touch", touch)
        assert move(client).status_code == 500
    is_whole_at(server, OLD, commit)


def test_a_note_that_can_t_be_removed_is_removed_by_the_next_start(
    server: Starlette, start: Callable[[], Starlette], monkeypatch: pytest.MonkeyPatch
) -> None:
    commit = head(server.state.apps, OLD)
    real = Path.unlink

    def unlink(self: Path, *args: Any, **options: Any) -> None:
        if self.name == NOTE:
            raise OSError("read-only file system")
        real(self, *args, **options)

    with monkeypatch.context() as patched, api(server) as client:
        patched.setattr(Path, "unlink", unlink)
        assert move(client).status_code == 200
    assert notes(server) == [NOTE]
    is_whole_at(start(), NEW, commit)


def test_notes_that_can_t_be_read_never_stop_the_server_nor_let_an_app_be_made(
    server: Starlette,
    start: Callable[[], Starlette],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    folder = server.state.apps.moves.folder
    (folder / "not-a-note").touch()
    (folder / "..x.").touch()
    assert start().state.apps.moves.settle_all() == []
    for one in folder.iterdir():
        one.unlink()
    folder.rmdir()
    folder.write_text("in the way")
    caplog.clear()
    again = start()
    assert "the moves cut off weren't settled at boot" in caplog.text
    with pytest.raises(OSError):
        again.state.builder.create_app(*NEW)
    with api(again) as client:
        assert move(client).status_code == 500
    assert sell(again.state.apps, OLD, "R-2") == head(again.state.apps, OLD)


@pytest.mark.parametrize("other", ["another server's start", "an app made there"])
def test_a_move_going_on_is_waited_for_never_settled(
    server: Starlette,
    start: Callable[[], Starlette],
    monkeypatch: pytest.MonkeyPatch,
    other: str,
) -> None:
    apps = server.state.apps
    commit = head(apps, OLD)
    second = start()
    doing: Callable[[], object] = (
        second.state.accounts.settle_moves
        if other == "another server's start"
        else lambda: second.state.apps.create(*NEW, NOW)
    )
    waiting = threading.Event()
    real_flock, real_sync = fcntl.flock, apps_module.sync_folder
    begun: list[Future[object]] = []

    def flock(handle: int, operation: int) -> None:
        if threading.current_thread().name.startswith("other"):
            waiting.set()
        real_flock(handle, operation)

    with ThreadPoolExecutor(1, thread_name_prefix="other") as pool:

        def sync(folder: Path) -> None:
            """The folder is at bob's, and the rows aren't kept yet."""
            if not begun:
                begun.append(pool.submit(doing))
                assert waiting.wait(timeout=60)
            real_sync(folder)

        monkeypatch.setattr("cliquet_server.moves.fcntl.flock", flock)
        monkeypatch.setattr(apps_module, "sync_folder", sync)
        with api(server) as client:
            assert move(client).status_code == 200
        failed = begun[0].exception(timeout=60)
        is_whole_at(server, NEW, commit)
    if other == "an app made there":
        assert isinstance(failed, AppExists)
    else:
        assert failed is None
