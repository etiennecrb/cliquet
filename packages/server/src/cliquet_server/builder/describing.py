"""Describing an app's live version, for the builder's overview() and read_change()."""

from typing import Any

from cliquet.commits import Entry
from cliquet.context import Caller
from cliquet.errors import shortened
from cliquet_server import app_errors, sharing
from cliquet_server.addresses import app_address, me_address, tokens_link
from cliquet_server.apps import AppStarting
from cliquet_server.diffs import LONG_LINE, FileDiff, change_entry, read_diff
from cliquet_server.executor import SandboxError
from cliquet_server.manifest import label, rule_texts, title, tool_rows
from cliquet_server.repos import Publish, remark_of
from cliquet_server.roles import NO_ROLE
from cliquet_server.tooling import OPEN_PAGE

from .errors import BuilderError
from .workshop import Workshop

# How an agent shows the person where the app is: what they open, and what they copy.
SHOW_ADDRESSES = (
    "Present web pages as Markdown links, and the MCP addresses, assistant_url and agent_url, "
    "as code to copy, never as links."
)

# The same, on a server with no web sign-in, which has no web page to open.
SHOW_MCP_ADDRESSES = (
    "Present the MCP addresses, assistant_url and agent_url, as code to copy, never as links."
)

# How many characters of diff read_change answers at most, its files' together.
MAX_DIFF_CHARS = 40_000


class Describing:
    """The builder's steps that describe an app's live version: where it is reached, what it
    holds, who holds it, its changes and its errors."""

    def __init__(self, workshop: Workshop) -> None:
        self.workshop = workshop
        self.apps = workshop.apps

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
        addresses = self.addresses(login, app, roles)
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
            "next": app_pages(app, manifest, addresses),
        }

    def addresses(self, login: str, app: str, roles: list[str]) -> dict[str, Any]:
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
            "web_urls": {role: f"{page}/{role}" for role in roles or [NO_ROLE]},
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


def app_pages(app: str, manifest: dict[str, Any], addresses: dict[str, Any]) -> str:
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


def version_row(one: Publish) -> dict[str, Any]:
    """One publish, as the builder's tools name a version: restore_version takes its version
    or its commit."""
    row = {"version": one.version, "commit": one.commit, "when": one.time, "note": one.note}
    return row if one.restores is None else {**row, "restores": one.restores}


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
