"""What the builder's jobs share: the apps, drafts and previews, and the lookups they all use."""

import hashlib
from dataclasses import dataclass
from typing import Any

from cliquet.files import LOCK, MIGRATION
from cliquet.sandbox import version_id
from cliquet.tools import view_problems
from cliquet_server.apps import Apps
from cliquet_server.candidate import Migrated, migrate, restore
from cliquet_server.db import AppInfo
from cliquet_server.engine import SandboxEngine
from cliquet_server.executor import BuildProblems, SandboxError
from cliquet_server.moves import MoveUnsettled
from cliquet_server.settings import Settings, has_web_sign_in

from .drafts import Drafts
from .errors import BuilderError, no_such_app
from .previews import Previews


@dataclass(frozen=True)
class DraftCode:
    """A draft's code as it was read: its files, the version they make, and the draft's code
    revision (`Drafts.code_revision`) read before them."""

    files: dict[str, bytes]
    version: str
    revision: int


@dataclass(frozen=True)
class Build:
    """A draft built in the sandbox: its version, manifest, engine and code, and the draft's
    code revision (`Drafts.code_revision`) read before its code was."""

    version: str
    manifest: dict[str, Any]
    engine: SandboxEngine
    code: dict[str, bytes]
    migration: bytes | None
    revision: int

    @property
    def app_py(self) -> str:
        """A digest of app.py, which lays the screens out and runs their calls: what a shown
        screen names. Its tests and instructions don't change it."""
        return hashlib.sha256(self.code.get("app.py", b"")).hexdigest()[:16]


class Workshop:
    """The owner's apps, drafts and previews, and how a draft is found and built."""

    def __init__(self, apps: Apps, settings: Settings, drafts: Drafts, previews: Previews) -> None:
        self.apps = apps
        self.settings = settings
        self.drafts = drafts
        self.previews = previews
        # Whether the drafts and the apps have web pages: their preview, upload and download
        # pages, and the app's own, which a server has only with web sign-in.
        self.pages = has_web_sign_in(settings)

    def find(self, login: str, app: str) -> AppInfo:
        """The owner's app, or a BuilderError saying how to find or start one."""
        info = self.apps.database.app(login, app)
        if info is None:
            raise BuilderError(no_such_app(app))
        # Before its files are read: a draft would start from none.
        self.settle(login, app)
        return info

    def settle(self, login: str, app: str) -> None:
        """Settle a move of the app that was cut off, if one was, before its files or its draft
        are touched, or raise a BuilderError saying why it can't be."""
        try:
            with self.apps.moves.settled((login, app)):
                pass
        except MoveUnsettled as unsettled:
            raise BuilderError(str(unsettled)) from None

    def ensure_draft(self, login: str, app: str, info: AppInfo | None = None) -> AppInfo:
        """The app, with a draft: a published app's draft starts from its live code."""
        info = info or self.find(login, app)
        if not self.drafts.exists(login, app) and info.published_at is not None:
            self.drafts.start(login, app, self.apps.repo(login, app).code())
        return info

    def changed(self, login: str, info: AppInfo) -> bool:
        """Whether the draft differs from the live version."""
        if info.published_at is None:
            return True
        if not self.drafts.exists(login, info.name):
            return False
        if self.drafts.migration(login, info.name) is not None:
            return True
        if self.drafts.restoring(login, info.name) is not None:
            return True
        return (
            version_id(self.drafts.code(login, info.name))
            != self.apps.repo(login, info.name).version()
        )

    def read_code(self, login: str, app: str, info: AppInfo | None = None) -> DraftCode:
        """The code of the app's draft, started from the live code when there is none."""
        self.ensure_draft(login, app, info)
        revision = self.drafts.code_revision(login, app)
        files = self.drafts.code(login, app)
        return DraftCode(files, version_id(files), revision)

    def build(self, login: str, app: str, code: DraftCode | None = None) -> Build:
        """Build the draft in the owner's sandbox, from its `code` when the caller has read it
        already. Raises `BuildProblems`, for a view too that takes a name or an argument Cliquet
        keeps for its own (`view_problems`)."""
        if code is None:
            code = self.read_code(login, app)
        files = dict(code.files)
        lock = self.drafts.lock_file(login, app)
        if lock is not None:
            files[LOCK] = lock
        migration = self.drafts.migration(login, app)
        if migration is not None:
            files[MIGRATION] = migration
        with self.apps.sandbox(login) as client:
            built = client.put_version(login, app, code.version, files)
        reserved = view_problems(built.manifest)
        if reserved:
            raise BuildProblems(reserved)
        if built.lock != lock:
            # Under the draft's lock, which a publish holds while the app goes live.
            self.drafts.write(login, app, LOCK, built.lock)
        engine = SandboxEngine(
            client,
            login,
            app,
            code.version,
            built.manifest,
            lambda: files,
            used=lambda: self.apps.busy(login),
        )
        return Build(code.version, built.manifest, engine, code.files, migration, code.revision)

    def built(self, login: str, app: str, what: str, code: DraftCode | None = None) -> Build:
        """The draft, built, or a BuilderError that starts with `what`."""
        try:
            return self.build(login, app, code)
        except BuildProblems as error:
            raise BuilderError(
                "The app can't be prepared. Call builder.check() to see why."
            ) from error
        except SandboxError as error:
            raise BuilderError(f"{what}: {error}") from error

    def current_data(self, login: str, app: str, manifest: dict[str, Any]) -> dict[str, bytes]:
        """The app's current data: the live data once published, else the draft's."""
        info = self.find(login, app)
        if info.published_at is not None:
            return self.apps.repo(login, app).data(manifest["files"])
        return self.drafts.data(login, app)

    def try_migration(self, login: str, app: str, build: Build) -> tuple[Migrated, list[str]]:
        """Run the draft's migration on a copy of all live data, and return what it made, which
        a publish takes while the data is the same, and the files it changed. Raises
        `PublishRefused` when it fails. Keeps nothing."""
        repo = self.apps.repo(login, app)
        base = repo.head()
        current = repo.data(repo.data_names(base), base)
        new = migrate(build.engine, login, current)
        names = sorted(file for file in {*current, *new} if current.get(file) != new.get(file))
        return Migrated(base, new), names

    def try_restore(
        self, login: str, app: str, build: Build, restores: str
    ) -> tuple[dict[str, bytes], dict[str, bytes]]:
        """The live data, and what a publish of the draft leaves of it when the draft restores
        the version that the commit `restores` published. Raises `PublishRefused` when that
        data can't be put back. Keeps nothing."""
        repo = self.apps.repo(login, app)
        head = repo.head()
        assert head is not None
        current = repo.data(repo.data_names(head), head)
        return current, restore(repo, restores, head, current, build.manifest["files"])

    def build_url(self, app: str, page: str) -> str:
        """The address of one of a draft's pages, under /build."""
        return f"{self.settings.base_url}/build/{app}/{page}"

    def web_url(self, login: str, app: str) -> str:
        """The address of the app's own page."""
        return f"{self.settings.base_url}/apps/{login}/{app}"


def migration_changes(names: list[str]) -> str:
    """What a migration does to the data, in one sentence, from the files it changed."""
    return (
        f"The migration rewrites: {', '.join(names)}."
        if names
        else "The migration changes nothing."
    )
