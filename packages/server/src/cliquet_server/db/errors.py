"""The errors of the apps' code, kept a while for each app's owner."""

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from .infos import ErrorInfo
from .rows import Records, app_row, aware, hold
from .tables import App, AppError, Person

# The errors of an app's code kept for its owner: how many for each app, for how long, and
# how many bytes of each one's text. So an app that fails every minute can't fill the volume.
ERRORS_KEPT = 200
ERRORS_KEPT_FOR = timedelta(days=30)
MAX_ERROR_TEXT = 16 * 1024
# How many characters of each error's text a list reads: enough for what failed.
ERROR_START = 1000
# How many of an app's errors may be failed starts, so an outage whose text changes at each
# try can't push its calls' errors out, and for how long a start that fails the same way is
# the same failure: a failed start is tried again each minute while requests come.
STARTS_KEPT = 20
SAME_START_FOR = timedelta(days=1)
# An `ErrorInfo`'s fields before its text, in their order.
_ERROR_FIELDS = (
    AppError.error_id,
    AppError.at,
    AppError.caller,
    AppError.role,
    AppError.tool,
)


class ErrorRecords(Records):
    """The errors of each app's code, kept for its owner."""

    def keep_error(
        self,
        login: str,
        name: str,
        error_id: str,
        now: datetime,
        caller: str,
        role: str | None,
        tool: str,
        text: str,
    ) -> bool:
        """Keep an error of the app's code, in a call, for the app's owner: at most
        `MAX_ERROR_TEXT` bytes of its text. Then drop the app's errors older than
        `ERRORS_KEPT_FOR`, and all but its last `ERRORS_KEPT`. False when there is no such app,
        and nothing is kept."""
        aware(now)
        with self._sessions.begin() as session:
            app = app_row(session, login, name)
            if app is not None:
                # Read again once held: the error of an app deleted meanwhile is nobody's.
                hold(session, App, app.id)
                app = app_row(session, login, name)
            if app is None:
                return False
            # The tool's name is the one part a caller writes: any name may be asked for.
            _add_error(session, app.id, error_id, now, caller, role, tool[:100], text)
            return True

    def keep_start_error(
        self, login: str, name: str, now: datetime, text: str, new_id: Callable[[], str]
    ) -> str | None:
        """Keep the app's failed start for its owner, as `keep_error` keeps a call's error,
        under the id `new_id` gives, and drop all but the app's last `STARTS_KEPT` failed
        starts. Unless the app's latest error is a failed start with the same text, kept less
        than `SAME_START_FOR` ago: then it keeps nothing new, and `new_id` isn't called. The
        id it is kept under, or None when there is no such app."""
        aware(now)
        text = _cut(text, MAX_ERROR_TEXT)
        with self._sessions.begin() as session:
            app = app_row(session, login, name)
            if app is None:
                return None
            mine = AppError.app_id == app.id
            latest = session.execute(
                select(AppError.error_id, AppError.tool, AppError.text)
                .where(mine, AppError.at >= now - SAME_START_FOR)
                .order_by(AppError.id.desc())
                .limit(1)
            ).one_or_none()
            if latest is not None and latest.tool is None and latest.text == text:
                return latest.error_id
            error_id = new_id()
            _add_error(session, app.id, error_id, now, None, None, None, text)
            _keep_last(session, STARTS_KEPT, mine, AppError.tool.is_(None))
            return error_id

    def drop_old_errors(self, now: datetime) -> None:
        """Drop every app's errors older than `ERRORS_KEPT_FOR`: those of an app that fails
        no more would otherwise stay, since `keep_error` drops only its own app's."""
        aware(now)
        with self._sessions.begin() as session:
            session.execute(delete(AppError).where(AppError.at < now - ERRORS_KEPT_FOR))

    def errors(
        self, login: str, name: str, now: datetime, limit: int | None = None
    ) -> list[ErrorInfo]:
        """The app's errors kept for its owner, newest first, for a list: none older than
        `ERRORS_KEPT_FOR`, the latest `limit` only, if given, and of each text only its first
        `ERROR_START` characters. `error` gives one whole."""
        start = func.substr(AppError.text, 1, ERROR_START)
        query = (
            _kept_errors(login, name, now, *_ERROR_FIELDS, start)
            .order_by(AppError.id.desc())
            .limit(limit)
        )
        with self._sessions.begin() as session:
            return [ErrorInfo(*row) for row in session.execute(query)]

    def error_count(self, login: str, name: str, now: datetime) -> int:
        """How many of the app's errors are kept for its owner."""
        with self._sessions.begin() as session:
            return session.scalar(_kept_errors(login, name, now, func.count())) or 0

    def error(self, login: str, name: str, error_id: str, now: datetime) -> ErrorInfo | None:
        """One of the app's errors kept for its owner, by its id, or None when the app has no
        such error."""
        with self._sessions.begin() as session:
            found = session.execute(
                _kept_errors(login, name, now, *_ERROR_FIELDS, AppError.text).where(
                    AppError.error_id == error_id
                )
            ).one_or_none()
            return None if found is None else ErrorInfo(*found)


def _cut(text: str, limit: int) -> str:
    """`text` in at most `limit` bytes of UTF-8: whole, or its start and its end around a line
    saying it was cut. The end of a traceback says where the error was raised."""
    raw = text.encode()
    if len(raw) <= limit:
        return text
    mark = f"\n[cut to {limit // 1024} KB]\n".encode()
    start = limit // 4
    end = limit - start - len(mark)
    # A character cut in two, on either side, is left out.
    return (raw[:start] + mark + raw[-end:]).decode(errors="ignore")


def _add_error(
    session: Session,
    app_id: int,
    error_id: str,
    now: datetime,
    caller: str | None,
    role: str | None,
    tool: str | None,
    text: str,
) -> None:
    """Add an error of the app `app_id`, with at most `MAX_ERROR_TEXT` bytes of its text. Then
    drop the app's errors older than `ERRORS_KEPT_FOR`, and all but its last `ERRORS_KEPT`."""
    session.add(
        AppError(
            app_id=app_id,
            error_id=error_id,
            at=now,
            caller=caller,
            role=role,
            tool=tool,
            text=_cut(text, MAX_ERROR_TEXT),
        )
    )
    session.flush()
    mine = AppError.app_id == app_id
    session.execute(delete(AppError).where(mine, AppError.at < now - ERRORS_KEPT_FOR))
    _keep_last(session, ERRORS_KEPT, mine)


def _keep_last(session: Session, most: int, *where: Any) -> None:
    """Drop all but the last `most` of the errors `where` picks."""
    kept = select(AppError.id).where(*where).order_by(AppError.id.desc())
    oldest = session.scalar(kept.offset(most - 1).limit(1))
    if oldest is not None:
        session.execute(delete(AppError).where(*where, AppError.id < oldest))


def _kept_errors(login: str, name: str, now: datetime, *columns: Any) -> Any:
    """The query for `columns` of an app's errors that are still kept at `now`."""
    aware(now)
    return (
        select(*columns)
        .select_from(AppError)
        .join(App, AppError.app_id == App.id)
        .join(Person, App.owner_id == Person.id)
        .where(Person.login == login, App.name == name, AppError.at >= now - ERRORS_KEPT_FOR)
    )
