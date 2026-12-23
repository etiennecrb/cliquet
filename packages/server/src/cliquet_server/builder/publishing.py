"""Checking a draft and publishing it: check_app, run_tests, publish_app and read_app_overview."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from cliquet.context import Caller
from cliquet.errors import report_unexpected, shortened
from cliquet.files import declares
from cliquet.store import Entry, Moved
from cliquet_server import app_errors, sharing
from cliquet_server.app_auth import app_address, me_address, tokens_link
from cliquet_server.apps import (
    AppStarting,
    Live,
    Migrated,
    PublishRefused,
    UnknownApp,
    left_behind,
    start_fault,
)
from cliquet_server.db import AppInfo
from cliquet_server.diffs import LONG_LINE, FileDiff, change_entry, read_diff
from cliquet_server.engine import AppFailed
from cliquet_server.executor import BuildProblems, SandboxError, no_screenshots
from cliquet_server.manifest import label, rule_texts, title, tool_rows
from cliquet_server.repos import Publish, changed, remark_of
from cliquet_server.tooling import OPEN_PAGE

from .errors import BuilderError
from .version_changes import manifest_changes
from .workshop import Build, Workshop, migration_changes

# How an agent shows the person where the app is: what they open, and what they copy.
SHOW_ADDRESSES = (
    "Present web pages as Markdown links, and the MCP addresses, assistant_url and agent_url, "
    "as code to copy, never as links."
)
# The same, on a server with no web sign-in, which has no web page to open.
SHOW_MCP_ADDRESSES = (
    "Present the MCP addresses, assistant_url and agent_url, as code to copy, never as links."
)

# A view's decorator, at the start of a line of app.py: `@shop.view(...)`.
_VIEW = re.compile(rb"^[ \t]*@\w+\.view\b", re.MULTILINE)

# How many characters of diff read_change answers at most, its files' together.
MAX_DIFF_CHARS = 40_000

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
    """The builder's tools that check a draft on the real data, publish it, and describe the
    live version."""

    def __init__(self, workshop: Workshop) -> None:
        self.workshop = workshop
        self.apps = workshop.apps
        self.drafts = workshop.drafts
        self.previews = workshop.previews

    def read_app_overview(self, login: str, app: str) -> dict[str, Any]:
        """One app: its web pages, MCP addresses, actions, queries and views, rules, members,
        latest changes and errors."""
        info = self.workshop.find(login, app)
        if info.published_at is None:
            return {
                "app": app,
                "published": False,
                "note": "Not published yet. Nothing is live until you call "
                "builder.publish(remark).",
            }
        try:
            live = self.apps.live(login, app)
        except AppStarting:
            return self._unstarted_overview(
                login,
                app,
                "The live version is still starting.",
                "Call builder.overview() again in a minute.",
            )
        except SandboxError as error:
            kept = error.error_id
            return self._unstarted_overview(
                login,
                app,
                f"The live version can't be started: {error}",
                # Cliquet's own failure keeps no error: the app's code isn't to blame.
                "Call builder.overview() again in a minute."
                if kept is None
                else f"Read the start's error with builder.read_error(error={kept!r}), fix the "
                "draft, then check, test and publish it.",
            )
        manifest = live.runtime.manifest
        roles = manifest["roles"]
        owner = Caller(login, roles[0] if roles else None)
        # The builder is the owner's, who sees every change.
        history = live.runtime.history(owner)
        return self._overview(login, app, manifest, live.version, history)

    def _unstarted_overview(
        self, login: str, app: str, problem: str, next_step: str
    ) -> dict[str, Any]:
        """The overview of an app whose live version isn't running, because it can't be
        started or is still starting: the `problem`, and its errors, which the owner needs
        then, with what its kept manifest and its repository still say, as after a breaking
        change."""
        manifest = self.apps.kept_manifest(login, app)
        if manifest is None:
            # Published before its manifest was kept, and not running.
            pages = {
                "web_url": self.workshop.web_url(login, app),
                "download_url": self._download_url(login, app),
            }
            return {
                "app": app,
                "published": True,
                **(pages if self.workshop.pages else {}),
                "problem": problem,
                "errors": app_errors.described(self.apps, login, app),
                "next": next_step,
            }
        repo = self.apps.repo(login, app)
        # Every change, as the owner sees them: the data's history needs no running app.
        history = repo.data_store().log(limit=50)
        answer = self._overview(login, app, manifest, repo.version(), history)
        return {**answer, "problem": problem, "next": next_step}

    def _overview(
        self,
        login: str,
        app: str,
        manifest: dict[str, Any],
        version: str,
        history: list[Entry],
    ) -> dict[str, Any]:
        """The overview of the live version this manifest describes."""
        roles = manifest["roles"]
        addresses = self._addresses(login, app, roles)
        return {
            "app": app,
            "published": True,
            "version": version,
            "description": manifest["description"],
            **addresses,
            "tools": tool_rows(manifest),
            "rules": rule_texts(manifest),
            **self._people(login, app, roles),
            "latest_changes": _changes(history),
            # The calls the app's code failed, kept for its owner.
            "errors": app_errors.described(self.apps, login, app),
            # What restore_version takes, the live version first.
            "versions": [
                version_row(one) for one in self.apps.repo(login, app).publishes(limit=10)
            ],
            "next": _pages(app, manifest, addresses),
        }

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
        addresses = self._addresses(login, app, manifest["roles"])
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
            raise BuilderError(f"{app} went live, then was deleted.") from error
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
            f"{_pages(app, manifest, addresses)} {shown}"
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
            checked = build.engine.check(datetime.now(UTC), data)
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

    def _addresses(self, login: str, app: str, roles: list[str]) -> dict[str, Any]:
        """Where the live app is reached: its web pages, the person's own endpoint, where their
        assistant opens it by name, its own endpoint, for an agent that runs on its own with a
        limited token, made at tokens_url, and its download. A server with no web sign-in has
        only the two endpoints."""
        base = self.workshop.settings.base_url
        endpoints = {"assistant_url": me_address(base), "agent_url": app_address(base, login, app)}
        if not self.workshop.pages:
            return endpoints
        page = self.workshop.web_url(login, app)
        return {
            "web_url": page,
            "web_urls": {role: f"{page}/{role}" for role in roles} if roles else {"-": f"{page}/-"},
            **endpoints,
            "tokens_url": f"{base}{tokens_link(login, app)}",
            "download_url": self._download_url(login, app),
        }

    def _download_url(self, login: str, app: str) -> str:
        """Where the owner, the only one the builder serves, downloads the app with its
        history."""
        return f"{self.workshop.settings.base_url}/manage/{login}/{app}/download"

    def read_change(self, login: str, app: str, commit: str) -> dict[str, Any]:
        """What one change did to the published app's data, as the History tab shows it to
        the owner: its details, and each data file's diff."""
        if self.workshop.find(login, app).published_at is None:
            raise BuilderError(f"{app} isn't published yet, so its data has no history.")
        store = self.apps.repo(login, app).data_store()
        entry = change_entry(store, commit.strip())
        if entry is None:
            raise BuilderError(
                f"{app}'s history has no change {shortened(commit, 50)!r}. Pass a change's full "
                "commit id, as builder.overview()'s latest_changes give it."
            )
        files, left_out = _file_changes(read_diff(store, entry.commit, max_chars=MAX_DIFF_CHARS))
        answer = {"app": f"{login}/{app}", **_change(entry), "files": files}
        if left_out:
            answer["cut"] = (
                f"The diffs are cut to fit the answer: {left_out:,} of their lines are left out."
            )
        return answer

    def _people(self, login: str, app: str, roles: list[str]) -> dict[str, list[dict[str, Any]]]:
        """Who holds the app, by login, the shares not yet accepted, by email, as
        `sharing.people` lists them, and the groups it is shared with, as the console's Sharing
        tab does. An app without roles names none."""
        database = self.apps.database
        members: dict[str, list[str]] = {}
        waiting: list[dict[str, Any]] = []
        for one in sharing.people(database, login, app):
            if one.accepted:
                members.setdefault(one.who, []).append(one.role)
            else:
                waiting.append(
                    {"email": one.who, "role": one.role} if roles else {"email": one.who}
                )
        return {
            "members": [
                {"login": who, "roles": held} if roles else {"login": who}
                for who, held in members.items()
            ],
            "waiting": waiting,
            "groups": [
                {"group": group, "role": role} if roles else {"group": group}
                for group, role in sharing.group_shares(database, login, app)
            ],
        }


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


def _pages(app: str, manifest: dict[str, Any], addresses: dict[str, Any]) -> str:
    """The app's web pages, and how to show the person the app on any host: some never give
    the model the server's instructions, so an answer that gives the pages says it. An app with
    no view has nothing to see: its page only says how to connect another assistant. A server
    with no web sign-in has no page: a view is all there is to show."""
    if "web_url" not in addresses:
        shows = (
            "If this chat draws views, show the person the app with show_app. Otherwise, "
            "show_app says what a view shows, and you answer them with execute."
            if manifest["views"]
            else "The app has no screen: the person uses it by asking you, in this chat."
        )
        return f"{shows} {SHOW_MCP_ADDRESSES}"
    links = _page_links(app, manifest, addresses)
    if not manifest["views"]:
        return (
            "The app has no screen: the person uses it by asking you, in this chat. Its web "
            f"pages, {links}, only say how to connect another assistant to it: give them only "
            f"when the person asks for that. {SHOW_ADDRESSES}"
        )
    return (
        f"The web pages: {links}. If this chat draws views, show the person the app with "
        f"show_app. Otherwise: {OPEN_PAGE} {SHOW_ADDRESSES}"
    )


def _page_links(app: str, manifest: dict[str, Any], addresses: dict[str, Any]) -> str:
    """The app's web page as a Markdown link named by its title, then each role's page."""
    name = (title(manifest) or label(app)).replace("[", "\\[").replace("]", "\\]")
    links = [f"[{name}]({addresses['web_url']})"]
    if manifest["roles"]:
        links += [f"[{name} - {role}]({url})" for role, url in addresses["web_urls"].items()]
    return ", ".join(links)


def _first_data(names: Iterable[str]) -> str:
    """What the first publish does to the data, in one sentence."""
    first = sorted(names)
    return f"First data: {', '.join(first)}." if first else "The app starts with no data."


def version_row(one: Publish) -> dict[str, Any]:
    """One publish, as the builder's tools name a version: restore_version takes its version
    or its commit."""
    row = {"version": one.version, "commit": one.commit, "when": one.time, "note": one.note}
    return row if one.restores is None else {**row, "restores": one.restores}


def data_sentence(current: dict[str, bytes], restored: dict[str, bytes]) -> str:
    """What a restore does to the live data, in one sentence."""
    names = sorted(changed(current, restored))
    if not names:
        return "The live data is kept as it is."
    return f"The data from before the publishes it undoes is put back: {', '.join(names)}."


def _changes(entries: list[Entry]) -> list[dict[str, Any]]:
    """The ten latest changes, in the shape the builder's tools return."""
    return [_change(entry) for entry in entries[:10]]


def _change(entry: Entry) -> dict[str, Any]:
    """One change, by `history`'s keys: read_change takes its commit. A publish's remark is
    its note."""
    return {
        "commit": entry.commit,
        "time": entry.time,
        "caller": entry.caller,
        "role": entry.role,
        # The API token the change was made with, by its name then: the builder is the
        # owner's, who may read it.
        "agent": entry.agent,
        "action": entry.action,
        "remark": remark_of(entry),
        "files": entry.files,
    }


def _file_changes(files: list[FileDiff]) -> tuple[list[dict[str, Any]], int]:
    """What a change did to each data file, its diff as unified text with each line cut long
    marked, and how many of its lines are left out: the diffs share `MAX_DIFF_CHARS`. A binary
    file has its sizes."""
    rows: list[dict[str, Any]] = []
    for file in files:
        row: dict[str, Any] = {"file": file.name, "status": file.status}
        if file.binary:
            rows.append({**row, "bytes_before": file.before, "bytes_after": file.after})
            continue
        diff = "\n".join(line.text + (LONG_LINE if line.cut else "") for line in file.lines)
        rows.append({**row, "added": file.added, "removed": file.removed, "diff": diff})
    return rows, sum(file.left_out for file in files)
