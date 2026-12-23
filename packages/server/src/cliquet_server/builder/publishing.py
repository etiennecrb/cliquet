"""Checking a draft and publishing it: check_app, run_tests and publish_app."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from cliquet.errors import report_unexpected
from cliquet.files import declares
from cliquet.store import Moved
from cliquet_server.apps import AppStarting, Live, UnknownApp, start_fault
from cliquet_server.candidate import Migrated, PublishRefused, left_behind
from cliquet_server.clock import utc_now
from cliquet_server.db import AppInfo
from cliquet_server.engine import AppFailed
from cliquet_server.executor import BuildProblems, SandboxError, no_screenshots
from cliquet_server.manifest import rule_texts, tool_rows
from cliquet_server.repos import changed

from .describing import Describing, app_pages
from .errors import BuilderError
from .version_changes import manifest_changes
from .workshop import Build, Workshop, migration_changes

# A view's decorator, at the start of a line of app.py: `@shop.view(...)`.
_VIEW = re.compile(rb"^[ \t]*@\w+\.view\b", re.MULTILINE)

# What a publish answer adds when it ended the app's preview.
PREVIEW_ENDED = "The preview ended: the next call of the draft's functions starts another."

# Why a publish refused: an edit to the code or the migration, made during its checks.
DRAFT_CHANGED = (
    "The draft changed while publishing, so nothing was published. Call builder.publish(remark) "
    "again."
)


class _ChangesUnknown(BuilderError):
    """What a new version changes isn't known: the live version's manifest isn't kept, and it
    isn't running."""

    def __init__(self, app: str) -> None:
        """Say why, for check_app, and for publish_app, which goes on and keeps it."""
        super().__init__(
            f"What changes isn't known: the live version of {app} was published before "
            "Cliquet kept what it declares, and it isn't running. Publishing keeps it."
        )


@dataclass(frozen=True)
class _Tried:
    """What the draft makes of the app's data, tried on a copy of it."""

    # The problems of the migration, or of the data and the views it leaves.
    problems: list[str]
    # What a publish does to the data, in one sentence.
    data: str
    # What the draft's migration made of the live data, if it has one, which a publish takes.
    migrated: Migrated | None = None


@dataclass(frozen=True)
class _Passed:
    """What the checks read of a draft that passed them all, which the publish then goes by."""

    build: Build
    # What the version changes, in sentences.
    changes: list[str]
    # What the publish does to the data, in one sentence.
    data: str
    # What the draft's migration made of the live data, if it has one, which the publish takes.
    migrated: Migrated | None
    # The commit that published the version the draft restores, if it restores one.
    restores: str | None


@dataclass(frozen=True)
class _Checked:
    """The checks a publish ran, up to the one that failed, and what they read when all
    passed."""

    checks: list[dict[str, Any]]
    passed: _Passed | None = None


class Publishing:
    """The builder's steps that check a draft on the real data and publish it."""

    def __init__(self, workshop: Workshop, describing: Describing) -> None:
        self.workshop = workshop
        self.describing = describing
        self.apps = workshop.apps
        self.drafts = workshop.drafts
        self.previews = workshop.previews

    def check_app(self, login: str, app: str) -> dict[str, Any]:
        """Build the draft, then check its definition, current data and views.

        It also says what the version would change, as a publish would, and its `warnings`,
        sentences worth telling the person that never block a publish. It runs no test. The
        preview builds the draft again at its next follow, even when its code didn't build.
        """
        self.previews.forget_failure(login, app)
        try:
            build = self.workshop.build(login, app)
            info = self.workshop.find(login, app)
            manifest = build.manifest
            definition = {
                "name": manifest["name"],
                "description": manifest["description"],
                "accent": manifest.get("accent"),
                "icon": manifest.get("icon"),
                "roles": manifest["roles"],
                "files": manifest["files"],
                "tools": tool_rows(manifest),
                "rules": rule_texts(manifest),
            }
            restores = self.drafts.restoring(login, app)
            tried = self._try_data(login, app, build, info, restores)
        except BuildProblems as error:
            return {
                "ok": False,
                "problems": error.problems,
                "warnings": self._warnings(login, app),
                "next": "Fix app.py, then call builder.check() again.",
            }
        except SandboxError as error:
            raise _unreachable(error) from error
        ok = not tried.problems
        answer: dict[str, Any] = {
            "ok": ok,
            "problems": tried.problems,
            "warnings": self._warnings(login, app),
            "definition": definition,
            "changes": None,
            "data": tried.data,
            "next": "Run the tests with builder.test(). Before builder.publish(remark), tell the "
            "person what changes, data and warnings say, and publish only once they agree."
            if ok
            else "Fix the problems, then call builder.check() again.",
        }
        try:
            answer["changes"] = manifest_changes(self._live_manifest(login, app, info), manifest)
        except _ChangesUnknown as error:
            # A live-side problem: the draft is not to blame.
            answer["changes_unknown"] = str(error)
        if build.migration is not None:
            answer["migration"] = tried.data
        if restores is not None:
            answer["restores"] = restores
        return answer

    def _warnings(self, login: str, app: str) -> list[str]:
        """What check_app says without blocking a publish: that no screenshot nor click can be
        taken, for a draft with views on a server that knows its sandbox has no browser. Read
        once the draft is built, as a published app has no draft before."""
        try:
            code = (self.drafts.folder(login, app) / "app.py").read_bytes()
        except OSError:
            return []
        said = no_screenshots(self.apps.executor) if _VIEW.search(code) else None
        return [] if said is None else [f"{said} Until then, you can't see the app's views."]

    def run_tests(self, login: str, app: str, only: str | None = None) -> dict[str, Any]:
        """Run the draft's tests in its own environment in the sandbox.

        It builds the draft for real, so the preview builds it again at its next follow, as
        after `builder.check()`.
        """
        self.previews.forget_failure(login, app)
        try:
            build = self.workshop.build(login, app)
            with self.apps.sandbox(login) as client:
                result = client.test(login, app, build.version, only)
        except BuildProblems as error:
            output = "The app can't be prepared:\n" + "\n".join(
                f"- {problem}" for problem in error.problems
            )
            return {
                "passed": False,
                "output": output,
                "next": "Call builder.check(), fix app.py, then run the tests again.",
            }
        except SandboxError as error:
            raise _unreachable(error) from error
        return {
            "passed": result.passed,
            "output": result.output,
            "next": "Try the app's functions on the preview with app.<name>(...), or call "
            "builder.check() and builder.publish(remark)."
            if result.passed
            else "Read the output, fix the app or the tests, then run them again.",
        }

    def publish_app(self, login: str, app: str, remark: str) -> dict[str, Any]:
        """Run every check, and make the draft live if they all pass."""
        if not remark or len(remark) > 200 or "\n" in remark or "\r" in remark:
            raise BuilderError("The remark is one line of 1 to 200 characters.")
        before = self.workshop.find(login, app).published_at
        checked = self._checks(login, app)
        passed = checked.passed
        if passed is None:
            return {
                "app": app,
                "published": False,
                "checks": checked.checks,
                "next": "Fix this, then call builder.publish(remark) again. Nothing was published.",
            }
        first_data, preview_ended = self._go_live(login, app, remark, passed, before)
        live = self._started(login, app)
        manifest = live.runtime.manifest
        addresses = self.describing.addresses(login, app, manifest["roles"])
        restored = {} if passed.restores is None else {"restores": passed.restores}
        return {
            "app": app,
            "published": True,
            **restored,
            "version": live.version,
            **addresses,
            "changes": passed.changes,
            "data": passed.data if first_data is None else _first_data(first_data),
            "next": self._show_and_connect(app, manifest, addresses)
            + (f" {PREVIEW_ENDED}" if preview_ended else ""),
        }

    def _go_live(
        self, login: str, app: str, remark: str, passed: _Passed, before: datetime | None
    ) -> tuple[dict[str, bytes] | None, bool]:
        """Make the draft live as the checks read it, then start the draft again from it. The
        app was published at `before`, or not yet, when the checks began.

        Returns the first data, for a first publish, and whether the app's preview ended."""
        # Held across the whole step, slow as it is: see `Drafts`.
        with self.drafts.locked(login, app):
            info = self.workshop.find(login, app)
            if info.published_at != before:
                # What the checks found to change is against a version no longer live.
                raise BuilderError(
                    f"{app} was published by another call during this one's checks, so nothing "
                    "was published. Call builder.publish(remark) again."
                )
            if self.drafts.restoring(login, app) != passed.restores or self._draft_changed(
                login, app, passed.build
            ):
                # What the checks read isn't what the draft holds, and the draft is started
                # again from what goes live: the edit would be lost.
                raise BuilderError(DRAFT_CHANGED)
            data = self.drafts.data(login, app) if info.published_at is None else None
            failed = self._publish(info, remark, passed, data)
            ended = self.previews.end_at_publish(login, app)
            self.drafts.start(login, app, self.apps.repo(login, app).code())
        if failed is not None:
            raise _not_started(app, failed) from failed
        return data, ended

    def _publish(
        self, info: AppInfo, remark: str, passed: _Passed, data: dict[str, bytes] | None
    ) -> SandboxError | None:
        """Publish the draft the checks `passed`, with its first `data`. Returns why the new
        version can't be started, when it went live all the same."""
        login, app = info.login, info.name
        repo = self.apps.repo(login, app)
        last = repo.published()
        try:
            self.apps.publish(
                login,
                app,
                passed.build.code,
                note=remark,
                data=data,
                migration=passed.build.migration,
                migrated=passed.migrated,
                restores=passed.restores,
            )
        except PublishRefused as error:
            raise BuilderError("Not published: " + str(error)) from error
        except Moved as error:
            raise BuilderError(
                "The app's data changed while publishing, so nothing was published. "
                "Call builder.publish(remark) again."
            ) from error
        except Exception as error:
            if repo.published() == last or not self._registered(info):
                raise
            # Live all the same. The draft starts again from it, as after any publish: left as
            # it is, its migration would run a second time when it is published again.
            if isinstance(error, SandboxError):
                return error
            report_unexpected(error, f"{login}/{app} went live, but can't be started")
            return start_fault(error)
        return None

    def _started(self, login: str, app: str) -> Live:
        """The version that went live, once it is started. Raises `BuilderError`, which says
        not to publish it again, when it isn't."""
        try:
            return self.apps.live(login, app)
        except UnknownApp as error:
            raise BuilderError(f"{app} went live, then was deleted or moved.") from error
        except AppStarting as error:
            raise BuilderError(
                f"{app} went live, and is starting again. Don't publish again: call "
                "builder.overview() in a minute for its addresses."
            ) from error
        except SandboxError as error:
            raise _not_started(app, error) from error

    def _show_and_connect(
        self, app: str, manifest: dict[str, Any], addresses: dict[str, Any]
    ) -> str:
        """What to do once the app is live: show it to the person, and connect another
        assistant, or an agent, only when they ask."""
        cant = no_screenshots(self.apps.executor)
        see = ": see the app's screens with builder.screenshot()." if cant is None else f". {cant}"
        if not manifest["views"]:
            shown = ""
        elif self.workshop.pages:
            shown = (
                "Show them the app before the rest. The page asks the person to sign in, so you "
                f"can't fetch it{see} "
            )
        else:
            shown = f"Show them the app before the rest{see} "
        # Where an agent gets its token: the API tokens page, or, with no web sign-in, the
        # token the caller holds, which makes one with create_token.
        made = "made at tokens_url" if self.workshop.pages else "which create_token makes"
        return (
            f"{app_pages(app, manifest, addresses)} {shown}"
            "Only when the person asks to use the app from another assistant: they connect it "
            f"once to assistant_url, then ask it to open {app}. Only when they ask for an agent "
            "that runs on its own, such as a routine: it connects to agent_url with a token "
            f"limited to this app, {made}. Both are MCP endpoints, not browser links. An agent "
            "with a session at agent_url must connect again to see the new tools, and an "
            "assistant opens the app again."
        )

    def _registered(self, info: AppInfo) -> bool:
        """Whether the registry has the app, `info` before a publish, as published now: without
        it, a first publish whose version was committed is not live, and is made again."""
        if info.published_at is not None:
            return True
        return self.workshop.find(info.login, info.name).published_at is not None

    def _draft_changed(self, login: str, app: str, build: Build) -> bool:
        """Whether the draft's code or migration differs from what the checks read. The code
        is read again only when it was written since."""
        if self.drafts.migration(login, app) != build.migration:
            return True
        if self.drafts.code_revision(login, app) == build.revision:
            return False
        return self.drafts.code(login, app) != build.code

    def _data_problems(
        self,
        login: str,
        app: str,
        build: Build,
        info: AppInfo,
        data: dict[str, bytes] | None = None,
    ) -> list[str]:
        """The problems in the current data and the views, as check_app reports them."""
        problems = []
        manifest = build.manifest
        if info.published_at is None:
            for name in self.drafts.data_names(login, app):
                if not declares(manifest["files"], name):
                    problems.append(
                        f"data/{name} isn't one of the app's files. "
                        "Declare it in App(files=[...]), or delete it."
                    )
        if data is None:
            data = self.workshop.current_data(login, app, manifest)
        try:
            checked = build.engine.check(utc_now(), data)
        except AppFailed as error:
            return [*problems, f"An invariant failed on the current data: {error}"]
        if checked.refusal is not None:
            problems.append(f"The current data breaks a rule:\n{checked.refusal}")
        problems += [str(problem) for problem in checked.views]
        return problems

    def _try_data(
        self, login: str, app: str, build: Build, info: AppInfo, restores: str | None
    ) -> _Tried:
        """Try the draft on the app's data: the first data before the first publish, else the
        live data, as the draft's migration leaves it, or as the publish of a draft that
        `restores` a version puts it back."""
        new = migrated = None
        if info.published_at is None:
            if build.migration is not None:
                problem = (
                    "migrate.py is for an app that is live. Before the first publish, "
                    "write the first data under data/ instead."
                )
                return _Tried(
                    [problem], "migrate.py is only for an app that is live: see the problems."
                )
            data = _first_data(self.drafts.data_names(login, app))
        elif build.migration is not None:
            try:
                migrated, names = self.workshop.try_migration(login, app, build)
            except PublishRefused as error:
                return _Tried([str(error)], "The migration doesn't pass yet: see the problems.")
            new, data = migrated.data, migration_changes(names)
        elif restores is not None:
            try:
                current, new = self.workshop.try_restore(login, app, build, restores)
            except PublishRefused as error:
                return _Tried(error.reasons, "The data can't be restored: see the problems.")
            data = data_sentence(current, new)
        else:
            left = left_behind(self.apps.repo(login, app).data_names(), build.manifest["files"])
            if left:
                return _Tried(left, "This version drops data files: see the problems.")
            data = "The live data is kept as it is."
        return _Tried(self._data_problems(login, app, build, info, new), data, migrated)

    def _live_manifest(self, login: str, app: str, info: AppInfo) -> dict[str, Any] | None:
        """The live version's manifest, as `Apps.kept_manifest` gives it without starting the
        live version, which may not load, or None before the first publish.

        One that isn't known raises `_ChangesUnknown`: it is never the draft's problem.
        """
        if info.published_at is None:
            return None
        manifest = self.apps.kept_manifest(login, app)
        if manifest is None:
            raise _ChangesUnknown(app)
        return manifest

    def _checks(self, login: str, app: str) -> _Checked:
        """The build, the tests, the migration, and the data and views, as publish runs them."""
        # Read before the code: a change to it since ends the restore, and is no part of it.
        restores = self.drafts.restoring(login, app)
        try:
            build = self.workshop.build(login, app)
        except BuildProblems as error:
            return _Checked([_check("The app is prepared", "\n".join(error.problems))])
        except SandboxError as error:
            raise _unreachable(error) from error
        checks = [_check("The app is prepared")]
        try:
            with self.apps.sandbox(login) as client:
                run = client.test(login, app, build.version)
            info = self.workshop.find(login, app)
            tried = self._try_data(login, app, build, info, restores)
        except SandboxError as error:
            raise _unreachable(error) from error
        if not run.passed:
            return _Checked([*checks, _check("The tests pass", run.output[-3000:])])
        checks.append(_check("The tests pass"))
        if tried.problems:
            problems = "\n".join(tried.problems)
            return _Checked([*checks, _check("The data and the screens pass", problems)])
        checks.append(_check("The data and the screens pass"))
        try:
            changes = manifest_changes(self._live_manifest(login, app, info), build.manifest)
        except _ChangesUnknown as error:
            # Publishing keeps the manifest, so the next version's changes are known.
            changes = [str(error)]
        return _Checked(checks, _Passed(build, changes, tried.data, tried.migrated, restores))


def _unreachable(error: SandboxError) -> BuilderError:
    """What a check answers when `error` kept the sandbox from making it."""
    return BuilderError(f"The sandbox can't be reached: {error}. Try again in a minute.")


def _check(name: str, problem: str | None = None) -> dict[str, Any]:
    """One of the checks publish_app lists: it passed, or failed for this `problem`."""
    return {"check": name, "ok": problem is None, "detail": problem or ""}


def _not_started(app: str, error: SandboxError) -> BuilderError:
    """What a publish answers of a version that is live, but that `error` kept from starting."""
    return BuilderError(
        f"{app} went live, but can't be started now: {error}. Don't publish again: call "
        "builder.overview() for its addresses and its errors."
    )


def _first_data(names: Iterable[str]) -> str:
    """What the first publish does to the data, in one sentence."""
    first = sorted(names)
    return f"First data: {', '.join(first)}." if first else "The app starts with no data."


def data_sentence(current: dict[str, bytes], restored: dict[str, bytes]) -> str:
    """What a restore does to the live data, in one sentence."""
    names = sorted(changed(current, restored))
    if not names:
        return "The live data is kept as it is."
    return f"The data from before the publishes it undoes is put back: {', '.join(names)}."
