"""Webhooks: the runner's address each calls when a role of an app has work, and how its last
call went."""

import secrets
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .infos import WebhookInfo
from .rows import Records, aware, held_app, hold
from .tables import LIVE, MAX_WEBHOOK_STATUS, MAX_WEBHOOK_URL, App, Person, Webhook

# The webhooks one app may have.
MAX_WEBHOOKS = 10


class WebhookRecords(Records):
    """The webhooks of the apps, by their public id."""

    def add_webhook(
        self,
        login: str,
        name: str,
        role: str | None,
        url: str,
        now: datetime,
        *,
        made_by: str | None = None,
    ) -> WebhookInfo:
        """Add a webhook to the owner's app, calling `url` about the work of `role`, None in an
        app without roles, at its first generation. The caller checks the role against the
        live app and the address with `webhooks.check_url`. Raises `ValueError` when there is
        no such app, it has `MAX_WEBHOOKS` already, one calls `url` for `role` already, or the
        address is longer than `MAX_WEBHOOK_URL` or isn't ASCII."""
        aware(now)
        if len(url) > MAX_WEBHOOK_URL:
            raise ValueError(
                f"A webhook's address is at most {MAX_WEBHOOK_URL} characters: use a shorter one."
            )
        if not url.isascii():
            # So that its index's row stays within what Postgres allows.
            raise ValueError(
                "A webhook's address is plain ASCII: percent-encode its path, and write its host "
                "in punycode, as xn--…"
            )
        named = "" if role is None else f" for {role}"
        already = f"{login}/{name} already calls this address{named}: use the webhook it has."
        with self._sessions.begin() as session:
            # So that the webhooks counted are all there are.
            app = held_app(session, login, name)
            rows = session.scalars(select(Webhook).where(Webhook.app_id == app.id)).all()
            if any(row.role == role and row.url == url for row in rows):
                raise ValueError(already)
            if len(rows) >= MAX_WEBHOOKS:
                raise ValueError(
                    f"{login}/{name} has {MAX_WEBHOOKS} webhooks, the most an app may have. "
                    "Delete one it no longer needs first."
                )
            row = Webhook(
                public_id=new_webhook_id(),
                app_id=app.id,
                role=role,
                url=url,
                generation=1,
                made_by=made_by,
                created_at=now,
            )
            session.add(row)
            try:
                session.flush()
            except IntegrityError:
                # The same, added by another request at the same moment.
                raise ValueError(already) from None
            return _webhook_info(row, login, name)

    def webhooks(self, login: str, name: str) -> list[WebhookInfo]:
        """The webhooks of the owner's app, oldest first: none when there is no such app."""
        with self._sessions.begin() as session:
            return _webhooks(session, Person.login == login, App.name == name)

    def all_webhooks(self) -> list[WebhookInfo]:
        """Every webhook of every app whose owner's account is open, by app, then oldest
        first."""
        with self._sessions.begin() as session:
            return _webhooks(session)

    def delete_webhook(self, login: str, name: str, webhook_id: str) -> bool:
        """Delete the owner's app's webhook with this public id, and say whether there was
        one."""
        with self._sessions.begin() as session:
            row = _webhook_row(session, login, name, webhook_id)
            if row is not None:
                session.delete(row)
            return row is not None

    def record_webhook_call(
        self,
        login: str,
        name: str,
        webhook_id: str,
        at: datetime,
        status: str,
        *,
        ok: bool,
        called: bool = True,
    ) -> WebhookInfo | None:
        """Keep the outcome of a webhook's call, made `at`: its short `status`, cut to
        `MAX_WEBHOOK_STATUS` characters, and since when its calls fail, from the first that
        isn't `ok` until one is. Without `called`, the status says why it isn't called, and
        as nothing was sent, it isn't failing and its last call stays as it was. The webhook
        as it is now, or None when it is gone, deleted while it was called."""
        aware(at)
        with self._sessions.begin() as session:
            row = _webhook_row(session, login, name, webhook_id)
            if row is None or not hold(session, Webhook, row.id):
                return None
            row.last_status = status[:MAX_WEBHOOK_STATUS]
            if called:
                row.last_called_at = at
            if ok or not called:
                row.failing_since = None
            elif row.failing_since is None:
                row.failing_since = at
            return _webhook_info(row, login, name)


def new_webhook_id() -> str:
    """A new webhook's public id: random, so it tells nothing of the others."""
    return f"wh_{secrets.token_hex(8)}"


def _webhook_row(session: Session, login: str, name: str, webhook_id: str) -> Webhook | None:
    """The owner's app's webhook with this public id, or None."""
    return session.scalar(
        select(Webhook)
        .join(App, Webhook.app_id == App.id)
        .join(Person, App.owner_id == Person.id)
        .where(Person.login == login, App.name == name, Webhook.public_id == webhook_id)
    )


def _webhooks(session: Session, *where: Any) -> list[WebhookInfo]:
    """The webhooks that match `where`, of open accounts, by app, then oldest first."""
    rows = session.execute(
        select(Webhook, Person.login, App.name)
        .join(App, Webhook.app_id == App.id)
        .join(Person, App.owner_id == Person.id)
        .where(LIVE, *where)
        .order_by(Person.login, App.name, Webhook.created_at, Webhook.id)
    ).all()
    return [_webhook_info(row, login, name) for row, login, name in rows]


def _webhook_info(row: Webhook, login: str, name: str) -> WebhookInfo:
    """What is told of a webhook of the app `login`/`name`."""
    return WebhookInfo(
        id=row.public_id,
        login=login,
        app=name,
        role=row.role,
        url=row.url,
        generation=row.generation,
        made_by=row.made_by,
        created_at=row.created_at,
        last_called_at=row.last_called_at,
        last_status=row.last_status,
        failing_since=row.failing_since,
    )
