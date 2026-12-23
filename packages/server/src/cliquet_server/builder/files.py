"""The draft's files: list, read, write, edit and delete them, and the upload page's part."""

import io
import itertools
import os
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import quote

from cliquet.files import Kind
from cliquet.limits import MAX_DATA_FILE, MAX_QUERY_ANSWER, amount_text
from cliquet.worker import json_length
from cliquet_server.db import AppInfo

from .drafts import MAX_FILE, check_path
from .edits import Edit
from .errors import BuilderError, LiveData
from .workshop import Workshop

# The refusal of a data file over the limit: the upload page, the panel and upload_file say it.
TOO_BIG = (
    f"A data file is at most {amount_text(MAX_DATA_FILE)} ({MAX_DATA_FILE:,} bytes). "
    "This one is bigger, and nothing was written."
)
# What a program's read_file answers at most: its text as JSON, within a call's cap, with room
# for the rest of its answer.
_PROGRAM_TEXT = MAX_QUERY_ANSWER - 4_096


class DraftFiles:
    """The builder's tools for a draft's files."""

    def __init__(self, workshop: Workshop) -> None:
        self.workshop = workshop
        self.apps = workshop.apps
        self.drafts = workshop.drafts

    def list_files(self, login: str, app: str) -> dict[str, Any]:
        """The draft's files, its live data, and whether it differs from the live version."""
        info = self.workshop.ensure_draft(login, app)
        published = info.published_at is not None
        live_data = []
        if published:
            repo = self.apps.repo(login, app)
            names = repo.data_names()
            contents = repo.data(names)
            live_data = [{"path": f"data/{name}", "size": len(contents[name])} for name in names]
        return {
            "app": app,
            "published": published,
            "changed": self.workshop.changed(login, info),
            "draft": [
                {"path": path, "size": size} for path, size in self.drafts.sizes(login, app).items()
            ],
            "live_data": live_data,
        }

    def read_file(
        self,
        login: str,
        app: str,
        path: str,
        offset: int = 1,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """Read lines of a draft file, or of the live copy of a published app's data: every
        line to the end, or `limit` lines, whose text fits a call's answer in a program,
        `MAX_QUERY_ANSWER`, as JSON."""
        if limit is not None and limit < 1:
            raise BuilderError("limit is a number of lines, from 1.")
        if offset < 1:
            raise BuilderError("offset is the first line to read, counted from 1.")
        info = self.workshop.ensure_draft(login, app)
        kind = check_path(path)
        if kind is Kind.DATA and info.published_at is not None:
            name = path[len("data/") :]
            content = self.apps.repo(login, app).data([name]).get(name)
            if content is None:
                raise BuilderError(
                    f"{path} isn't in the app. Call builder.list_files() to see its data."
                )
            return {
                "path": path,
                "size": len(content),
                **_lines(io.BytesIO(content), path, offset, limit),
            }
        target = self.drafts.folder(login, app) / path
        if not target.is_file():
            raise BuilderError(
                f"{path} isn't in the draft. Call builder.list_files() to see the files."
            )
        with target.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            return {"path": path, "size": size, **_lines(stream, path, offset, limit)}

    def ask_for_file(self, login: str, app: str, path: str) -> dict[str, Any]:
        """What the upload panel shows, where the person uploads a data file into the draft,
        and the link to the upload page, which a server with no web sign-in has none of."""
        info = self.workshop.find(login, app)
        self.check_upload(info, path)
        page = {"link": self.workshop.build_url(app, f"upload?path={quote(path)}")}
        return {
            "app": app,
            "path": path,
            **(page if self.workshop.pages else {}),
            "limit": MAX_DATA_FILE,
            "files": self.uploaded(info),
            "next": "Once the person says the file is uploaded, call builder.list_files(). Look "
            "at the file's start with builder.read_file(path=..., limit=20), then check it with "
            "builder.check(), and ask the app's queries about it on the preview, with "
            "app.<query>().",
        }

    def check_upload(self, info: AppInfo, path: str) -> None:
        """Refuse an upload to a path that isn't data, to an app that was published, or to no
        draft."""
        if check_path(path) is not Kind.DATA:
            raise BuilderError(
                f"{path} isn't a data file. An uploaded file goes under data/, "
                "such as data/ledger.beancount."
            )
        _may_write(info, path, Kind.DATA)
        if not self.drafts.exists(info.login, info.name):
            raise BuilderError(
                f"{info.name} has no draft. Call builder.list_files() to see its files."
            )

    def upload(self, info: AppInfo, path: str, source: BinaryIO, size: int) -> None:
        """Copy a data file the person sent from the upload page into the draft.

        The checks run again under the draft's lock, on the app as it is now, so that a draft
        deleted meanwhile is not made again, and a file sent while the app is first published
        goes live with it, or is refused: publish holds the same lock.
        """
        with self.drafts.locked(info.login, info.name):
            self.check_upload(self.workshop.find(info.login, info.name), path)
            self.drafts.copy(info.login, info.name, path, source, size)

    def uploaded(self, info: AppInfo) -> list[dict[str, Any]]:
        """The draft's data files, with their sizes, for the upload page."""
        sizes = self.drafts.sizes(info.login, info.name, kind=Kind.DATA)
        return [{"path": path, "size": size} for path, size in sizes.items()]

    def write_file(self, login: str, app: str, path: str, content: str) -> dict[str, Any]:
        """Create or replace a draft file the owner may write."""
        (written,) = self.change(login, app, files={path: content})
        return {**written, "next": "Call builder.check() when the files are ready."}

    def edit_file(self, login: str, app: str, edit: Edit) -> dict[str, Any]:
        """Replace `old`, or a range of lines, by `new` in a draft file: refused when `size`,
        the file's size as builder.read_file gave it, says the file changed since."""
        (edited,) = self.change(login, app, edits=[edit])
        return {**edited, "next": "Call builder.check() when the files are ready."}

    def change(
        self,
        login: str,
        app: str,
        files: Mapping[str, str] | None = None,
        edits: Sequence[Edit] = (),
    ) -> list[dict[str, Any]]:
        """Write `files`, each path's whole text, then make `edits`, in order, each on the text
        as the changes before it left it, all or nothing: what each did, in the same order.

        Every change is made in memory and checked first, under the draft's lock, on the app as
        it is then: see `upload`. Only once all of them hold is anything written. When several
        are given, a refusal names the one refused, and says that nothing was written.
        """
        changes = [*(files or {}).items(), *edits]
        with self.drafts.locked(login, app):
            info = self.workshop.ensure_draft(login, app)
            folder = self.drafts.folder(login, app)
            written: dict[str, str] = {}
            done: list[dict[str, Any]] = []
            for number, one in enumerate(changes, 1):
                try:
                    done.append(_changed(info, folder, written, one))
                except BuilderError as error:
                    if len(changes) == 1:
                        raise
                    raise BuilderError(_refused_change(number, one, error)) from None
            self.drafts.write_all(
                login, app, {path: text.encode() for path, text in written.items()}
            )
            return done

    def delete_file(self, login: str, app: str, path: str) -> dict[str, Any]:
        """Remove a draft file the owner may write."""
        # Checked under the draft's lock, on the app as it is then: see `upload`.
        with self.drafts.locked(login, app):
            info = self.workshop.ensure_draft(login, app)
            if path == "app.py":
                raise BuilderError("app.py can't be deleted. Write it instead.")
            _may_write(info, path, check_path(path))
            self.drafts.delete(login, app, path)
            return {"path": path, "next": "Call builder.list_files() to see what is left."}


def _changed(
    info: AppInfo, folder: Path, written: dict[str, str], change: Edit | tuple[str, str]
) -> dict[str, Any]:
    """Make one change of several, in memory: put the text it leaves in `written`, which holds
    that of each file the changes before it wrote, and answer what it did."""
    if isinstance(change, Edit):
        lines = change.lines()  # its form, refused before anything is read
        path, how = change.path, "edited"
        text, did = change.made(_text_to_edit(info, folder, written, change), lines)
    else:
        (path, text), how, did = change, "written", {}
    kind = check_path(path)
    _may_write(info, path, kind)
    size = len(text.encode())
    _typed(how, path, kind, size)
    written[path] = text
    return {"path": path, "size": size, **did}


def _text_to_edit(info: AppInfo, folder: Path, written: dict[str, str], edit: Edit) -> str:
    """The text of the file an edit names: as the changes before it left it, or else the
    draft's."""
    path = edit.path
    kind = check_path(path)
    _may_write(info, path, kind)
    if path in written:
        if edit.size is not None:
            raise BuilderError(
                f"{path} is changed earlier in this call, so a size read before can't say "
                "whether it changed since: leave size out for a file this call already changes."
            )
        return written[path]
    target = folder / path
    if not target.is_file():
        raise BuilderError(
            f"{path} isn't in the draft. Call builder.list_files() to see the draft's files."
        )
    size = target.stat().st_size
    if edit.size is not None and edit.size != size:
        raise BuilderError(
            f"{path} is {size:,} bytes now, not {edit.size:,}: it changed since you read "
            "it. Read it again with builder.read_file(path)."
        )
    _typed("edited", path, kind, size)
    # As builder.read_file reads it: UTF-8, with each line's own ending kept.
    try:
        return target.read_bytes().decode()
    except UnicodeDecodeError:
        raise BuilderError(
            f"{path} isn't UTF-8 text, so it can't be edited. Write it whole instead, or "
            "have the person upload a data file with ask_for_data_file."
        ) from None


def _refused_change(number: int, change: Edit | tuple[str, str], error: BuilderError) -> str:
    """Why one of several changes is refused, naming it: what it was, and that nothing was
    written."""
    which = f"The edit of {change.path}" if isinstance(change, Edit) else f"The file {change[0]}"
    return f"{which}, change {number}, was refused, so nothing was written: {error}"


def _may_write(info: AppInfo, path: str, kind: Kind) -> None:
    """Refuse the lock, which Cliquet writes, and a published app's live data."""
    if kind is Kind.LOCK:
        raise BuilderError("app.py.lock is written by Cliquet when it prepares the app.")
    if kind is Kind.DATA and info.published_at is not None:
        raise LiveData(
            f"{path} is live data. Change it through the app's actions, "
            'or with a migration: see docs("publishing", "Changing the format of the data").',
            info,
        )


def _typed(how: str, path: str, kind: Kind, size: int) -> None:
    """Refuse a file the assistant would write or edit, `how`, past MAX_FILE: what it types
    passes through the model. A bigger data file comes from the person, through the upload
    page."""
    if size <= MAX_FILE:
        return
    sentence = (
        f"A file {how} by the builder is at most {MAX_FILE:,} bytes; {path} would be {size:,}."
    )
    if kind is Kind.DATA:
        sentence += (
            " A data file this big comes from the person: have them upload it with "
            "ask_for_data_file."
        )
    raise BuilderError(sentence)


def _lines(stream: BinaryIO, path: str, offset: int, limit: int | None) -> dict[str, Any]:
    """Up to `limit` lines of the file from line `offset`, every one to its end when None, as
    much as fits `MAX_QUERY_ANSWER` as JSON.

    Lines end at "\\n" only, and keep it, so that the parts put together give the file back.
    The lines are counted on the bytes, and only those returned are decoded.
    """
    count = _line_count(stream)
    if offset > max(count, 1):
        raise BuilderError(f"The file has {count:,} lines; offset {offset:,} is past its end.")
    stream.seek(0)
    end = None if limit is None else offset - 1 + limit
    text, taken = _fitting(itertools.islice(stream, offset - 1, end), path)
    last = offset - 1 + taken
    answer: dict[str, Any] = {"from": offset, "to": last, "lines": count, "text": text}
    if last < count:
        answer["next"] = _unread(offset, last, count)
    return answer


def _line_count(stream: BinaryIO) -> int:
    """How many lines a file has, its last one with no line break included."""
    count, last = 0, b""
    while chunk := stream.read(1024 * 1024):
        count += chunk.count(b"\n")
        last = chunk[-1:]
    return count if last in (b"", b"\n") else count + 1


def _fitting(rows: Iterable[bytes], path: str) -> tuple[str, int]:
    """The text of the first `rows`, as many as fit a program's answer, and how many they are."""
    taken: list[str] = []
    used = 0
    for raw in rows:
        try:
            line = raw.decode()
        except UnicodeDecodeError:
            raise BuilderError(
                f"{path} isn't UTF-8 text, so it can't be read as text. Ask the app's queries "
                "about it on the preview instead, with app.<query>()."
            ) from None
        # In the answer's JSON, a line break or a quote takes two bytes.
        used += json_length(line) - 2
        if used > _PROGRAM_TEXT:
            break
        taken.append(line)
    return "".join(taken), len(taken)


def _unread(offset: int, last: int, count: int) -> str:
    """What to do about the lines after `last`, of `count`, that a read from `offset` left."""
    if last < offset:
        return (
            f"Line {offset:,} is longer than a program's answer may be, so it wasn't read. Ask "
            "the app's queries about it on the preview instead, with app.<query>()."
        )
    return (
        f"Lines {last + 1:,} to {count:,} weren't read. Read more with "
        f"offset={last + 1}, or ask the app's queries on the preview, with "
        "app.<query>()."
    )
