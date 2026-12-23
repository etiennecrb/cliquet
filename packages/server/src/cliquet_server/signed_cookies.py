"""Cookies the server signs with its secret: anyone may read what one holds, and only the
server can write it."""

import base64
import hashlib
import hmac
import json
import secrets
from collections.abc import Callable
from datetime import datetime
from typing import Any

from starlette.responses import Response

from cliquet_server.settings import Settings


class SignedCookies:
    """Cookies that each hold a JSON object, good until the end written in it."""

    def __init__(self, settings: Settings, clock: Callable[[], datetime]) -> None:
        self._clock = clock
        if settings.secret_key is not None:
            self._secret = settings.secret_key.get_secret_value().encode()
        else:
            # The server's own, for as long as it runs: a restart ends every cookie.
            self._secret = secrets.token_bytes(32)
        self._secure = settings.base_url.startswith("https://")

    def put(self, response: Response, name: str, data: dict[str, Any], age: int) -> None:
        """Set the cookie `name` on a response, with `data`, good for `age` seconds."""
        response.set_cookie(
            name,
            self.value(data, age),
            max_age=age,
            path="/",
            httponly=True,
            samesite="lax",
            secure=self._secure,
        )

    def value(self, data: dict[str, Any], age: int) -> str:
        """The value of a cookie that holds `data`, good for `age` seconds."""
        ends = int(self._clock().timestamp()) + age
        payload = json.dumps({**data, "exp": ends}, separators=(",", ":")).encode()
        return f"{unpadded(payload)}.{unpadded(self._signature(payload))}"

    def read(self, value: str | None) -> dict[str, Any] | None:
        """What a cookie's value holds, or None when the server didn't write it, or it is past
        its end."""
        parts = (value or "").split(".")
        if len(parts) != 2:
            return None
        try:
            payload, signature = (_bytes(part) for part in parts)
        except ValueError:
            return None
        if not hmac.compare_digest(signature, self._signature(payload)):
            return None
        try:
            data = json.loads(payload)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        ends = data.get("exp")
        if not isinstance(ends, int) or ends <= int(self._clock().timestamp()):
            return None
        return data

    def form_token(self, value: str | None) -> str | None:
        """The token a form sent with this cookie holds, which another site can't know, or None
        when the cookie isn't good."""
        if value is None or self.read(value) is None:
            return None
        return unpadded(self._signature(b"csrf:" + value.encode()))

    def is_form_token(self, token: object, value: str | None) -> bool:
        """Whether `token` is the form token of a cookie's value."""
        expected = self.form_token(value)
        if expected is None or not isinstance(token, str):
            return False
        # As bytes: it refuses to compare text that isn't ASCII.
        return hmac.compare_digest(expected.encode(), token.encode())

    def _signature(self, message: bytes) -> bytes:
        return hmac.new(self._secret, message, hashlib.sha256).digest()


def unpadded(value: bytes) -> str:
    """Bytes in the base64 of an address, without its padding."""
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def _bytes(value: str) -> bytes:
    """What `unpadded` wrote. Raises ValueError when it isn't base64."""
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
