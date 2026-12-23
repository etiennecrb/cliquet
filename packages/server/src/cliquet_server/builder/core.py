"""What the builder's tools do, with no MCP in sight.

`Builder` is the one object the MCP server and the web pages call. It keeps the apps and the
guides itself, and hands the rest to one collaborator per job: the draft's files
(`DraftFiles`), trying things on the preview (`Trying`), checking and publishing
(`Publishing`), restoring an earlier version (`Restoring`), and describing the live one
(`Describing`). They share one `Workshop`.
"""

import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, BinaryIO

from cliquet import icons, vocabulary
from cliquet.scaffold import write_template
from cliquet.screenshot import Theme
from cliquet.tools import MAX_APP_NAME
from cliquet.words import shortened
from cliquet_server import app_errors
from cliquet_server.apps import Apps
from cliquet_server.clock import utc_now
from cliquet_server.db import APP_NAME, ERRORS_KEPT, ERRORS_KEPT_FOR, AppExists, AppInfo
from cliquet_server.executor import Picture
from cliquet_server.moves import MoveUnsettled
from cliquet_server.settings import Settings

from . import docs
from .describing import Describing
from .drafts import Drafts
from .edits import Edit, LineRange
from .errors import BuilderError, not_shared_yet
from .files import DraftFiles
from .previews import Previews, PreviewSession
from .publishing import Publishing
from .restoring import Restoring
from .trying import Trying, ViewTried
from .uploads import Uploads
from .workshop import Workshop


class Builder:
    """What the builder's tools do, for the owner whose login is given."""

    def __init__(self, apps: Apps, settings: Settings) -> None:
        self.apps = apps
        self.settings = settings
        self.drafts = Drafts.of(settings)
        self.previews = Previews()
        self.workshop = Workshop(apps, settings, self.drafts, self.previews)
        self.draft_files = DraftFiles(self.workshop)
        self.uploads = Uploads(settings.data_dir / "uploads", self.draft_files)
        self.trying = Trying(self.workshop)
        self.describing = Describing(self.workshop)
        self.publishing = Publishing(self.workshop, self.describing)
        self.restoring = Restoring(self.workshop, self.publishing)

    # The apps

    def read_app_overview(
        self, login: str, app: str, *, group: str | None = None
    ) -> dict[str, Any]:
        """One app: its web pages, MCP addresses, tools, rules, members, latest changes and
        errors, and, for a token limited to `group`, whether the group has it yet. The whole
        group reads what such a token gets, so it names none of the people who hold the app,
        never a member's login or a waiting share's email, and of its groups only that one."""
        overview = self.describing.read_app_overview(login, app)
        if group is None:
            return overview
        overview.pop("members", None)
        overview.pop("waiting", None)
        if "groups" in overview:
            overview["groups"] = [one for one in overview["groups"] if one["group"] == group]
        found = self.apps.database.group(group)
        shares = () if found is None else found.shares
        if not any((one.login, one.name) == (login, app) for one in shares):
            overview["group"] = not_shared_yet(app, group, overview["published"])
        return overview

    def read_change(self, login: str, app: str, commit: str) -> dict[str, Any]:
        """What one change did to the published app's data, for its owner: its diff."""
        return self.describing.read_change(login, app, commit)

    def read_error(self, login: str, app: str, error: str) -> dict[str, Any]:
        """One error of the published app's code, in a call or in its start, kept for its
        owner: its whole record."""
        info = self.workshop.find(login, app)
        found = self.apps.database.error(login, info.name, error.strip(), self.apps.now())
        if found is None:
            raise BuilderError(
                f"{app} has no error with the id {shortened(error, 40)!r}. An error is kept "
                f"{ERRORS_KEPT_FOR.days} days, and an app's last {ERRORS_KEPT} at most: call "
                "builder.overview() to see the latest ones."
            )
        return app_errors.record(found)

    def create_app(self, login: str, app: str, *, group: str | None = None) -> dict[str, Any]:
        """Start a draft from the small template, for `group` when a token limited to one
        starts it: that token may then build it."""
        if not APP_NAME.fullmatch(app):
            raise BuilderError(
                f"An app's name is at most {MAX_APP_NAME} lower case letters, digits, - or _, "
                "starting with a letter. Choose a shorter or plainer name, such as reading-list."
            )
        most = self.settings.apps_per_owner
        if len(self.apps.database.apps(login)) >= most:
            raise BuilderError(
                f"You have {most} apps, the most an owner can have here. Change one of them "
                "instead, or ask the person whether to delete one they no longer need with "
                "delete_app."
            )
        files = self._template_files(app)
        try:
            self.apps.create(login, app, utc_now(), made_for_group=group)
        except AppExists:
            raise BuilderError(
                f"You already have an app named {app}. Change its files with build_app, "
                "or choose another name."
            ) from None
        except MoveUnsettled as unsettled:
            raise BuilderError(str(unsettled)) from None
        try:
            self.drafts.start(login, app, files)
        except BaseException:
            self.apps.database.delete_app(login, app)
            raise
        return {
            "app": app,
            "files": sorted(self.drafts.sizes(login, app)),
            "next": 'Read docs("app"), then change app.py with build_app\'s files or edits. '
            "Nothing is live until builder.publish(remark).",
        }

    def discard_draft(self, login: str, app: str) -> dict[str, Any]:
        """Put a published app's draft back to its live version."""
        info = self.workshop.find(login, app)
        if info.published_at is None:
            raise BuilderError(
                f"{app} was never published, so there is nothing to go back to: write app.py "
                "again to start over."
            )
        self.drafts.remove(login, app)
        return {
            "app": app,
            "next": "The draft is the live version again: builder.list_files() lists it.",
        }

    def delete_app(self, login: str, app: str, confirm: str) -> dict[str, Any]:
        """Delete an app, its data and its draft."""
        info = self.workshop.find(login, app)
        if confirm != app:
            raise BuilderError(f"To delete {app}, pass confirm={app!r}.")
        self.remove_app(login, app)
        return {"app": info.name, "deleted": True}

    def delete_draft_app(self, login: str, app: str) -> dict[str, Any]:
        """Delete an app that was never published, with its draft: a published one is refused,
        as only `delete_app` deletes its data and history."""
        info = self.workshop.find(login, app)
        if info.published_at is not None:
            raise BuilderError(
                f"{app} is published: deleting it takes its data, its history and its shares "
                "for good, which only delete_app does, once the person asks."
            )
        self.remove_app(login, app)
        return {"app": info.name, "deleted": True}

    def remove_app(self, login: str, app: str, *, in_sandbox: bool = True) -> None:
        """Remove an app, published or not, with its preview, its draft, its repository and
        its rows, the rows last. Not `in_sandbox`, its owner's sandbox is left alone, since
        the whole of it is destroyed next, as when an account is deleted."""
        if in_sandbox:
            # The sandbox first: one still starting leaves the app and its preview as they were.
            with self.apps.sandbox(login):
                pass
        # A publish holds the draft's lock until the app is live: delete it after.
        with self.drafts.locked(login, app):
            # Before its draft goes: one whose files can't be found is left as it is.
            self.workshop.settle(login, app)
            self.previews.stop(login, app)
            self.drafts.remove(login, app)
            self.apps.delete(login, app, in_sandbox=in_sandbox)

    # The guides and the examples

    def docs(
        self, topic: str | None = None, part: str | None = None, search: str | None = None
    ) -> str:
        """A guide or one of its sections, an example's files or one of them, or the parts of
        either that hold the words of `search`: the start guide by default."""
        return docs.read(topic, part, search)

    def find_classes(self, text: str = "") -> str:
        """The classes a view may use whose name holds `text`: Cliquet's and its layout ones."""
        return found_classes(text)

    def find_icons(self, text: str) -> str:
        """Lucide's icons whose name or tags hold any word of `text`, those that hold the most
        first: for an app or a screen."""
        return found_icons(text)

    # The draft's files: `DraftFiles`

    def list_files(self, login: str, app: str) -> dict[str, Any]:
        """The draft's files, its live data, and whether it differs from the live version."""
        return self.draft_files.list_files(login, app)

    def read_file(
        self,
        login: str,
        app: str,
        path: str,
        offset: int = 1,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Read lines of a draft file, or of the live copy of a published app's data: what fits
        a call's answer in a program."""
        return self.draft_files.read_file(login, app, path, offset, limit)

    def write_file(self, login: str, app: str, path: str, content: str) -> dict[str, Any]:
        """Create or replace a draft file the owner may write."""
        return self.draft_files.write_file(login, app, path, content)

    def edit_file(
        self,
        login: str,
        app: str,
        path: str,
        old: str,
        new: str,
        replace_all: bool = False,
        lines: LineRange | None = None,
        size: int | None = None,
    ) -> dict[str, Any]:
        """Replace `old`, or a range of lines, by `new` in a draft file."""
        edit = Edit(path, old, new, replace_all, *(lines or (None,) * 4), size=size)
        return self.draft_files.edit_file(login, app, edit)

    def change_files(
        self,
        login: str,
        app: str,
        files: Mapping[str, str] | None = None,
        edits: Sequence[Edit] = (),
    ) -> list[dict[str, Any]]:
        """Write `files`, then make `edits`, all or nothing: what each did."""
        return self.draft_files.change(login, app, files, edits)

    def delete_file(self, login: str, app: str, path: str) -> dict[str, Any]:
        """Remove a draft file the owner may write."""
        return self.draft_files.delete_file(login, app, path)

    def ask_for_file(self, login: str, app: str, path: str) -> dict[str, Any]:
        """The link where the person uploads a data file into the draft, and what the upload
        panel shows."""
        return self.draft_files.ask_for_file(login, app, path)

    def upload_file(
        self,
        login: str,
        app: str,
        path: str,
        size: int,
        offset: int,
        data: str,
        upload: str | None = None,
    ) -> dict[str, Any]:
        """Take one part of a data file the upload panel sends; the last puts it in the draft."""
        return self.uploads.receive(login, app, path, size, offset, data, upload)

    def upload(self, info: AppInfo, path: str, source: BinaryIO, size: int) -> None:
        """Copy a data file the person sent from the upload page into the draft."""
        self.draft_files.upload(info, path, source, size)

    def uploaded(self, info: AppInfo) -> list[dict[str, Any]]:
        """The draft's data files, with their sizes, for the upload page."""
        return self.draft_files.uploaded(info)

    # The preview: `Trying`

    def start_preview(self, login: str, app: str) -> dict[str, Any]:
        """Run the draft on a new copy of the current data, in place of any preview open."""
        return self.trying.start_preview(login, app)

    def stop_preview(self, login: str, app: str) -> dict[str, Any]:
        """Close the app's preview, and throw its data away."""
        return self.trying.stop_preview(login, app)

    def draft_preview(self, info: AppInfo) -> tuple[PreviewSession, str | None] | None:
        """The app's preview for its web page and the page's calls, running the draft's code
        as it is now, and what the page says about it, if anything."""
        return self.trying.draft_preview(info)

    def take_screenshots(
        self,
        login: str,
        app: str,
        role: str | None = None,
        view: str | None = None,
        theme: Theme = "light",
    ) -> tuple[list[Picture], str | None]:
        """Take two screenshots of each draft view, or of one view, on the preview's data, in
        `theme`, with the preview's notice."""
        return self.trying.take_screenshots(login, app, role, view, theme)

    def try_view(
        self,
        login: str,
        app: str,
        view: str,
        steps: list[dict[str, Any]],
        role: str | None = None,
        width: int = 768,
        theme: Theme = "light",
    ) -> ViewTried:
        """Run a script on a draft view, in `theme`, then make its action calls again on the
        preview."""
        return self.trying.try_view(login, app, view, steps, role, width, theme)

    def show_preview(
        self,
        login: str,
        app: str,
        view: str | None,
        role: str | None = None,
        arguments: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], str | None]:
        """Lay out a view on the preview, the role's first when none is named, with its calls
        rewritten for `preview_call`, and the preview's notice."""
        return self.trying.show_preview(login, app, view, role, arguments)

    def preview_call(
        self,
        login: str,
        preview: str,
        app_py: str,
        tool: str,
        arguments: dict[str, Any] | None = None,
        role: str | None = None,
        request_id: str | None = None,
    ) -> Any:
        """Run one call from a shown view on its preview, an action's with its `request_id`,
        unless app.py changed since the one `app_py` names laid the view out."""
        return self.trying.preview_call(login, preview, app_py, tool, arguments, role, request_id)

    # Checks and publish: `Publishing`

    def check_app(self, login: str, app: str) -> dict[str, Any]:
        """Build the draft, then check its definition, current data and views."""
        return self.publishing.check_app(login, app)

    def run_tests(self, login: str, app: str, only: str | None = None) -> dict[str, Any]:
        """Run the draft's tests in its own environment in the sandbox."""
        return self.publishing.run_tests(login, app, only)

    def publish_app(self, login: str, app: str, remark: str) -> dict[str, Any]:
        """Run every check, and make the draft live if they all pass."""
        return self.publishing.publish_app(login, app, remark)

    # Restoring an earlier version: `Restoring`

    def restore_version(self, login: str, app: str, version: str) -> dict[str, Any]:
        """Put the code of an earlier version in the draft, to try it, then publish it."""
        return self.restoring.restore_version(login, app, version)

    def restore_and_publish(self, login: str, app: str, commit: str) -> dict[str, Any]:
        """Restore the version that `commit` published and publish it at once."""
        return self.restoring.restore_and_publish(login, app, commit)

    # Helpers

    def _template_files(self, name: str) -> dict[str, bytes]:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            write_template(path, name)
            return {
                file.relative_to(path).as_posix(): file.read_bytes()
                for file in sorted(path.rglob("*"))
                if file.is_file()
            }


# At most this many icons in one answer: a word such as "arrow" holds hundreds.
_MAX_ICONS = 40
# The first tags of each, which Lucide lists from the closest.
_MAX_TAGS = 8


def found_icons(text: str) -> str:
    """The icons whose name or tags hold any word of `text`, those that hold the most first,
    each with its tags: what `find_icons` answers."""
    names = icons.find_icons(text)
    if not names:
        return (
            f"No icon holds {text!r}. Look for a word for the app's subject, such as film, "
            "money, book, plant or calendar."
        )
    tags = icons.tags()
    lines = [f"{name}: {', '.join(tags[name][:_MAX_TAGS])}" for name in names[:_MAX_ICONS]]
    if len(names) > _MAX_ICONS:
        lines.append(f"... and {len(names) - _MAX_ICONS} more: use a more specific word.")
    note = (
        f"Lucide's icons, each with the words it is filed under. Write the name as "
        f'App(..., icon="{names[0]}"), or in a view as <span data-icon="{names[0]}"></span>.'
    )
    return note + "\n" + "\n".join(lines)


def found_classes(text: str = "") -> str:
    """The classes whose name holds `text`, each with where it goes and what it does, then the
    layout classes: what `find_classes` answers."""
    words = text.strip().lower()
    names = sorted(name for name in vocabulary.CLASSES if words in name)
    layout = sorted(
        name for name in vocabulary.classes() if words in name and name not in vocabulary.CLASSES
    )
    if not names and not layout:
        return (
            f"No class holds {text!r}. Look for a pattern's name, such as card, stats, list, "
            f"badge, steps or menu, or {vocabulary.PREFIX} for Cliquet's layout classes. Most "
            "of a screen needs no class: a <button>, a <table>, a <label> around its field and "
            'role="tablist" are drawn as they are.'
        )
    lines = []
    for name in names:
        tags, what = vocabulary.CLASSES[name]
        where = " or ".join(f"<{tag}>" for tag in sorted(tags)) if tags else "any element"
        lines.append(f"{name}, on {where}: {what}")
    if layout:
        lines.append(f"{vocabulary.PREFIX}: {' '.join(layout)}")
    applies = " and ".join(
        f"{size}: applies from {width}px wide" for size, width in vocabulary.BREAKPOINTS.items()
    )
    never = ", ".join(f"{size}:" for size in vocabulary.NEVER_REACHED)
    note = (
        f"Cliquet's classes, and its {vocabulary.PREFIX} classes, which alone take a breakpoint: "
        f"{applies}; {never} never apply on a screen. A tone is data-variant: "
        f"{', '.join(vocabulary.TONES)}."
    )
    return note + "\n" + "\n".join(lines)
