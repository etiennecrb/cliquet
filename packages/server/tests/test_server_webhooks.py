"""A webhook's secret, its calls' signatures, the check of its address, and one call: the
signatures checked as Hermes's webhook adapter checks them, the addresses resolved by a fake
resolver and the calls answered by a fake network, never a real one."""

import asyncio
import base64
import hashlib
import hmac
import json
import socket
import ssl
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import httpcore
import httpx
import pytest

from cliquet_server.settings import Settings
from cliquet_server.webhooks import (
    MAX_BODY,
    Checked,
    Outcome,
    Refusal,
    call,
    check_url,
    signed_headers,
    webhook_key,
    webhook_secret,
)

KEY = b"k" * 32
BODY = json.dumps({"type": "cliquet.work", "app": "sam/support", "waiting": 3}).encode()
RUNNER = "https://runner.example.com/webhooks/intake"


# Hermes's adapter, gateway/platforms/webhook.py, as it checks a call: Standard Webhooks'
# signature when `webhook-signature` is present, which it checks before any other, and its
# generic V2 signature otherwise.


def _hermes_standard(body: bytes, secret: str, msg_id: str, timestamp: str, header: str) -> bool:
    """`_validate_svix_signature`: base64 HMAC-SHA256 of `{id}.{timestamp}.{body}`, keyed by
    the secret's base64 after `whsec_`."""
    key = base64.b64decode(secret.removeprefix("whsec_"), validate=True)
    signed = msg_id.encode() + b"." + timestamp.encode() + b"." + body
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    for part in header.split():
        version, _, signature = part.partition(",")
        if _ and version == "v1" and hmac.compare_digest(signature, expected):
            return True
    return False


def _hermes_v2(body: bytes, secret: str, timestamp: str, signature: str) -> bool:
    """Generic V2: hex HMAC-SHA256 of `<timestamp>.<body>`, keyed by the secret as text."""
    expected = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256)
    return hmac.compare_digest(signature, expected.hexdigest())


def _hermes_family(headers: dict[str, str]) -> str:
    """The family Hermes checks: the first present, Standard Webhooks' ranking first."""
    if headers.get("webhook-signature"):
        return "standard"
    return "v2" if headers.get("X-Webhook-Signature-V2") else "none"


def test_a_webhook_s_secret_is_derived_from_the_key_its_id_and_its_generation() -> None:
    secret = webhook_secret(KEY, "wh_0123456789abcdef", 1)
    expected = hmac.new(KEY, b"cliquet-webhook:wh_0123456789abcdef:1", hashlib.sha256).digest()
    assert secret == "whsec_" + base64.b64encode(expected).decode()
    assert len(base64.b64decode(secret.removeprefix("whsec_"), validate=True)) == 32
    # The same each time, and another for another webhook, generation or key.
    assert webhook_secret(KEY, "wh_0123456789abcdef", 1) == secret
    others = {
        webhook_secret(KEY, "wh_0123456789abcdee", 1),
        webhook_secret(KEY, "wh_0123456789abcdef", 2),
        webhook_secret(b"j" * 32, "wh_0123456789abcdef", 1),
    }
    assert secret not in others and len(others) == 3


def test_a_webhook_s_secret_needs_a_long_enough_key() -> None:
    with pytest.raises(ValueError, match="secret key of 32 bytes"):
        webhook_secret(b"short", "wh_0123456789abcdef", 1)


def test_webhooks_need_the_server_s_own_secret_key() -> None:
    key = "s" * 32
    assert webhook_key(Settings.from_env({"CLIQUET_SECRET_KEY": key})) == key.encode()
    for env in ({}, {"CLIQUET_SECRET_KEY": "s" * 31}):
        refused = webhook_key(Settings.from_env(env))
        assert isinstance(refused, Refusal) and refused.status == "refused: no secret key"
        assert "CLIQUET_SECRET_KEY of at least 32 characters" in refused.message


def test_a_call_is_signed_as_hermes_checks_it() -> None:
    secret = webhook_secret(KEY, "wh_0123456789abcdef", 1)
    headers = signed_headers(secret, "msg_2f1c", 1_795_000_000, BODY)
    assert set(headers) == {
        "Content-Type",
        "webhook-id",
        "webhook-timestamp",
        "webhook-signature",
        "X-Webhook-Timestamp",
        "X-Webhook-Signature-V2",
    }
    assert headers["Content-Type"] == "application/json"
    assert headers["webhook-id"] == "msg_2f1c"
    assert headers["webhook-timestamp"] == headers["X-Webhook-Timestamp"] == "1795000000"
    # Never the body-only V1, which Hermes refuses as replayable.
    assert "X-Webhook-Signature" not in headers
    assert _hermes_family(headers) == "standard"
    assert _hermes_standard(BODY, secret, "msg_2f1c", "1795000000", headers["webhook-signature"])
    v2 = {key: value for key, value in headers.items() if not key.startswith("webhook-")}
    assert _hermes_family(v2) == "v2"
    assert _hermes_v2(BODY, secret, "1795000000", headers["X-Webhook-Signature-V2"])


def test_a_changed_call_fails_both_signatures() -> None:
    secret = webhook_secret(KEY, "wh_0123456789abcdef", 1)
    headers = signed_headers(secret, "msg_2f1c", 1_795_000_000, BODY)
    standard, v2 = headers["webhook-signature"], headers["X-Webhook-Signature-V2"]
    other = webhook_secret(KEY, "wh_0123456789abcdef", 2)
    for body, msg_id, stamp, key in (
        (BODY + b" ", "msg_2f1c", "1795000000", secret),
        (BODY, "msg_2f1d", "1795000000", secret),
        (BODY, "msg_2f1c", "1795000001", secret),
        (BODY, "msg_2f1c", "1795000000", other),
    ):
        assert not _hermes_standard(body, key, msg_id, stamp, standard)
        if msg_id == "msg_2f1c":
            assert not _hermes_v2(body, key, stamp, v2)


def test_the_standard_signature_matches_the_specification_s_example() -> None:
    # Standard Webhooks' own example, from its reference implementations' tests.
    headers = signed_headers(
        "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw",
        "msg_p5jXN8AQM9LWM0D4loKWxJek",
        1614265330,
        b'{"test": 2432232314}',
    )
    assert headers["webhook-signature"] == "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="


def test_a_secret_that_isn_t_one_signs_nothing() -> None:
    for secret in ("MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw", "whsec_not base64!"):
        with pytest.raises(ValueError):
            signed_headers(secret, "msg_2f1c", 1_795_000_000, BODY)


# The address check, with a fake resolver.


class _Resolver:
    """Resolves every host to `addresses`, and keeps what it was asked."""

    def __init__(self, *addresses: str, error: OSError | None = None) -> None:
        self.addresses, self.error = list(addresses), error
        self.asked: list[tuple[str, int]] = []

    async def __call__(self, host: str, port: int) -> Sequence[str]:
        self.asked.append((host, port))
        if self.error is not None:
            raise self.error
        return self.addresses


def _check(url: str, *addresses: str, private_allowed: bool = False) -> Checked | Refusal:
    return asyncio.run(
        check_url(url, private_allowed=private_allowed, resolve=_Resolver(*addresses))
    )


@pytest.mark.parametrize(
    "address",
    [
        "8.8.8.8",
        "1.1.1.1",
        "2606:4700:4700::1111",
        "2a00:1450:4007:80e::200e",
        "::ffff:8.8.8.8",
        # 8.8.8.8 through NAT64, as an IPv6-only network's resolver gives it.
        "64:ff9b::808:808",
    ],
)
def test_a_public_address_is_checked_and_kept_for_the_call(address: str) -> None:
    resolver = _Resolver(address)
    checked = asyncio.run(check_url(RUNNER, private_allowed=False, resolve=resolver))
    assert checked == Checked(httpx.URL(RUNNER), address)
    assert resolver.asked == [("runner.example.com", 443)]
    assert isinstance(checked, Checked)
    assert checked.target.host == address and checked.target.path == "/webhooks/intake"


@pytest.mark.parametrize(
    ("address", "kind"),
    [
        ("10.0.0.1", "private"),
        ("172.16.5.4", "private"),
        ("192.168.1.10", "private"),
        ("fc00::1", "private"),
        ("fd12:3456::1", "private"),
        ("127.0.0.1", "loopback"),
        ("127.8.9.10", "loopback"),
        ("::1", "loopback"),
        ("169.254.169.254", "link-local"),
        ("fe80::1", "link-local"),
        ("0.0.0.0", "unspecified"),
        ("::", "unspecified"),
        ("224.0.0.1", "multicast"),
        ("239.255.255.250", "multicast"),
        ("ff02::1", "multicast"),
        ("240.0.0.1", "reserved"),
        ("255.255.255.255", "reserved"),
        ("100.64.0.1", "reserved"),
        ("192.0.2.1", "private"),
        ("2001:db8::1", "private"),
        # IPv4 addresses inside IPv6 ones: mapped, NAT64's, 6to4's and Teredo's.
        ("::ffff:127.0.0.1", "loopback"),
        ("::ffff:10.0.0.1", "private"),
        ("::ffff:169.254.169.254", "link-local"),
        ("64:ff9b::a00:1", "private"),
        ("64:ff9b::7f00:1", "loopback"),
        ("2002:7f00:1::", "private"),
        ("2001:0:4136:e378:8000:63bf:3fff:fdd2", "private"),
    ],
)
def test_an_address_that_isn_t_public_is_refused(address: str, kind: str) -> None:
    refused = _check(RUNNER, address)
    assert isinstance(refused, Refusal)
    assert refused == Refusal(f"{kind} address", refused.message)
    assert refused.status == f"refused: {kind} address"
    assert f"runner.example.com is at {address}, a {kind} address" in refused.message
    # Unless the server allows it.
    assert _check(RUNNER, address, private_allowed=True) == Checked(httpx.URL(RUNNER), address)


def test_a_host_with_one_address_that_isn_t_public_is_refused() -> None:
    refused = _check(RUNNER, "8.8.8.8", "2606:4700:4700::1111", "10.1.2.3")
    assert isinstance(refused, Refusal) and refused.reason == "private address"


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        ("https://127.0.0.1/hook", "loopback"),
        ("https://[::1]:8443/hook", "loopback"),
        ("https://[::ffff:192.168.0.1]/hook", "private"),
        ("https://169.254.169.254/latest/meta-data", "link-local"),
    ],
)
def test_an_ip_address_is_checked_without_resolving_it(url: str, kind: str) -> None:
    resolver = _Resolver("8.8.8.8")
    refused = asyncio.run(check_url(url, private_allowed=False, resolve=resolver))
    assert isinstance(refused, Refusal) and refused.reason == f"{kind} address"
    assert resolver.asked == []


def test_a_public_ip_address_is_called_as_it_is() -> None:
    resolver = _Resolver()
    checked = asyncio.run(
        check_url("https://[2606:4700::1]:8443/x", private_allowed=False, resolve=resolver)
    )
    assert checked == Checked(httpx.URL("https://[2606:4700::1]:8443/x"), "2606:4700::1")
    assert resolver.asked == []


def test_only_https_unless_private_addresses_are_allowed() -> None:
    plain = "http://runner.example.com/webhooks/intake"
    refused = _check(plain, "8.8.8.8")
    assert isinstance(refused, Refusal) and refused.reason == "not https"
    assert "https://" in refused.message
    resolver = _Resolver("192.168.1.10")
    checked = asyncio.run(check_url(plain, private_allowed=True, resolve=resolver))
    assert checked == Checked(httpx.URL(plain), "192.168.1.10")
    assert resolver.asked == [("runner.example.com", 80)]


@pytest.mark.parametrize(
    "url",
    ["", "runner.example.com", "ftp://runner.example.com/", "https://", "https:///hook", "//x"],
)
def test_what_isn_t_a_web_address_is_refused(url: str) -> None:
    for allowed in (False, True):
        refused = _check(url, "8.8.8.8", private_allowed=allowed)
        assert isinstance(refused, Refusal) and refused.reason == "not an address"


def test_an_address_with_a_user_name_or_password_is_refused() -> None:
    for url in ("https://hermes:pw@runner.example.com/", "https://hermes@runner.example.com/"):
        refused = _check(url, "8.8.8.8", private_allowed=True)
        assert isinstance(refused, Refusal) and refused.reason == "user name or password"


def test_a_host_that_doesn_t_resolve_is_unknown() -> None:
    for resolver in (
        _Resolver(error=socket.gaierror(-2, "Name or service not known")),
        _Resolver(),
    ):
        refused = asyncio.run(check_url(RUNNER, private_allowed=False, resolve=resolver))
        assert isinstance(refused, Refusal) and refused.reason == "unknown host"
        assert refused.message == (
            "runner.example.com has no address Cliquet can find: check the runner's address."
        )


def test_a_name_is_resolved_as_ascii_on_its_port() -> None:
    resolver = _Resolver("8.8.8.8")
    url = "https://Bücher.example:8443/hook"
    checked = asyncio.run(check_url(url, private_allowed=False, resolve=resolver))
    assert isinstance(checked, Checked) and checked.address == "8.8.8.8"
    assert resolver.asked == [("xn--bcher-kva.example", 8443)]


# One call, on a fake network.


def _checked(url: str = RUNNER, address: str = "8.8.8.8") -> Checked:
    return Checked(httpx.URL(url), address)


def _call(handler: Any, checked: Checked | None = None, **options: Any) -> Outcome:
    transport = httpx.MockTransport(handler)
    headers = signed_headers(webhook_secret(KEY, "wh_1", 1), "msg_1", 1_795_000_000, BODY)
    return asyncio.run(call(checked or _checked(), headers, BODY, transport=transport, **options))


def test_a_call_connects_to_the_checked_address_with_the_host_s_name() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text="ok")

    assert _call(handler) == Outcome(200)
    [request] = seen
    assert request.method == "POST"
    assert str(request.url) == "https://8.8.8.8/webhooks/intake"
    assert request.headers["Host"] == "runner.example.com"
    assert request.extensions["sni_hostname"] == "runner.example.com"
    assert request.content == BODY
    assert request.headers["webhook-id"] == "msg_1"
    assert request.headers["Content-Type"] == "application/json"


def test_a_call_to_an_ipv6_address_on_its_own_port_keeps_the_name_and_port() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    checked = _checked("https://runner.example.com:8443/hook?route=intake", "2606:4700::1")
    assert _call(handler, checked).text == "204"
    [request] = seen
    assert str(request.url) == "https://[2606:4700::1]:8443/hook?route=intake"
    assert request.headers["Host"] == "runner.example.com:8443"
    assert request.extensions["sni_hostname"] == "runner.example.com"


def test_a_plain_http_call_has_no_server_name() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    _call(handler, _checked("http://runner.lan/hook", "192.168.1.10"))
    [request] = seen
    assert str(request.url) == "http://192.168.1.10/hook"
    assert request.headers["Host"] == "runner.lan"
    assert "sni_hostname" not in request.extensions


def test_a_redirect_is_not_followed() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest"})

    outcome = _call(handler)
    assert outcome == Outcome(302) and outcome.text == "302"
    assert len(seen) == 1


def test_the_runner_s_retry_after_is_kept_as_seconds_or_as_a_time() -> None:
    for value, expected in (
        ("120", 120),
        (" 7 ", 7),
        ("Wed, 04 Dec 2026 10:00:00 GMT", datetime(2026, 12, 4, 10, 0, tzinfo=UTC)),
        ("soon", None),
        ("-5", None),
        # Any longer is as long: no number of thousands of digits is read.
        ("9" * 10, 10**9),
        ("9" * 5000, 10**9),
        # Nor is a date no clock can hold: it says nothing.
        ("Mon, 01 Jan 2027 00:00:00 +99999999999999", None),
        (f"Mon, 01 Jan {'9' * 20} 00:00:00 GMT", None),
    ):

        def handler(request: httpx.Request, value: str = value) -> httpx.Response:
            return httpx.Response(429, headers={"Retry-After": value})

        assert _call(handler) == Outcome(429, expected)
    assert _call(lambda request: httpx.Response(503)) == Outcome(503)


@pytest.mark.parametrize(
    ("error", "kind", "text"),
    [
        (httpx.ConnectTimeout("slow"), "timeout", "timeout"),
        (httpx.ReadTimeout("slow"), "timeout", "timeout"),
        (httpx.ConnectError("refused"), "connection", "connection error"),
        (httpx.RemoteProtocolError("closed"), "connection", "connection error"),
        (httpx.ReadError("reset"), "connection", "connection error"),
    ],
)
def test_a_call_that_fails_says_how(error: httpx.HTTPError, kind: str, text: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    outcome = _call(handler)
    assert outcome == Outcome(error=kind)  # ty: ignore[invalid-argument-type]
    assert outcome.text == text


def test_a_call_that_takes_too_long_in_all_is_a_timeout() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        raise AssertionError("never answered")

    assert _call(handler, timeout=0.05) == Outcome(error="timeout")


def test_a_call_sends_only_a_small_body() -> None:
    with pytest.raises(ValueError, match="at most 4096 bytes"):
        asyncio.run(
            call(
                _checked(),
                {},
                b"x" * (MAX_BODY + 1),
                transport=httpx.MockTransport(lambda request: httpx.Response(200)),
            )
        )


# Through httpx's own transport, down to the network backend: the connection goes to the IP,
# and TLS checks the certificate against the name.


class _Refusing(httpcore.AsyncNetworkStream):
    """A connection whose TLS fails, as one to a host with another's certificate does."""

    def __init__(self, seen: dict[str, Any]) -> None:
        self.seen = seen

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        raise AssertionError("nothing is read")

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        raise AssertionError("nothing is written")

    async def aclose(self) -> None:
        pass

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self.seen["tls"] = (server_hostname, ssl_context.check_hostname, ssl_context.verify_mode)
        # As httpcore's own backend maps it: the pool then drops its cause, not its context.
        try:
            raise ssl.SSLCertVerificationError("certificate verify failed")
        except ssl.SSLError as failure:
            raise httpcore.ConnectError(failure) from failure


class _Backend(httpcore.AsyncNetworkBackend):
    def __init__(self) -> None:
        self.seen: dict[str, Any] = {}

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        self.seen["tcp"] = (host, port)
        return _Refusing(self.seen)

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Any = None
    ) -> httpcore.AsyncNetworkStream:
        raise AssertionError("no socket")

    async def sleep(self, seconds: float) -> None:
        raise AssertionError("no sleep")


def test_the_call_reaches_the_checked_ip_and_checks_the_certificate_against_the_name() -> None:
    transport = httpx.AsyncHTTPTransport()
    backend = _Backend()
    # httpx 0.28 keeps its pool, and the pool its backend, here: see `one_write`.
    transport._pool._network_backend = backend  # ty: ignore[invalid-assignment]
    checked = _checked("https://runner.example.com:8443/hook", "2606:4700::1")
    outcome = asyncio.run(call(checked, {}, BODY, transport=transport))
    assert outcome == Outcome(error="tls") and outcome.text == "TLS error"
    assert backend.seen["tcp"] == ("2606:4700::1", 8443)
    assert backend.seen["tls"] == ("runner.example.com", True, ssl.CERT_REQUIRED)
