"""Webhooks: what Cliquet needs to call a runner's address when one role of an app has work.

A webhook's secret is derived from the server's secret key, its public id and its generation,
so it is kept nowhere. A call is signed as Standard Webhooks signs one, and with the generic
headers of Hermes's webhook adapter too. Its address is checked before it is made and before
each call, and the call connects to the address that was checked rather than resolving the
name again, so that a name can't point at the server's own network between the check and the
call.
"""

import asyncio
import base64
import email.utils
import hashlib
import hmac
import ipaddress
import socket
import ssl
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

import httpx

from .settings import Settings

SECRET_PREFIX = "whsec_"
# The shortest server secret key a webhook's secret is derived from, as sign-in needs.
MIN_SECRET_KEY = 32
# How long one call may take in all, in seconds.
TIMEOUT = 10.0
# The largest body a call sends: its bodies are a few hundred bytes.
MAX_BODY = 4096

type Resolver = Callable[[str, int], Awaitable[Sequence[str]]]
type Address = ipaddress.IPv4Address | ipaddress.IPv6Address

# IPv6 addresses that carry an IPv4 one in their last 32 bits: NAT64's well-known prefix.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


@dataclass(frozen=True)
class Refusal:
    """Why a webhook can't be made, or call an address: `reason` is short, such as `private
    address`, and `message` says it to whoever asked, with what to do."""

    reason: str
    message: str

    @property
    def status(self) -> str:
        """The refusal as a webhook's last status, such as `refused: private address`."""
        return f"refused: {self.reason}"


def webhook_secret(secret_key: bytes, webhook_id: str, generation: int) -> str:
    """The secret of the webhook `webhook_id` at `generation`, derived from the server's
    `secret_key`: `whsec_` and 32 bytes in base64, as Standard Webhooks writes one. Raises
    `ValueError` for a key shorter than `MIN_SECRET_KEY` bytes."""
    if len(secret_key) < MIN_SECRET_KEY:
        raise ValueError(f"a webhook's secret needs a secret key of {MIN_SECRET_KEY} bytes")
    message = b"cliquet-webhook:" + webhook_id.encode() + b":" + str(generation).encode()
    key = hmac.new(secret_key, message, hashlib.sha256).digest()
    return SECRET_PREFIX + base64.b64encode(key).decode()


def webhook_key(settings: Settings) -> bytes | Refusal:
    """The key webhooks' secrets are derived from: the server's `CLIQUET_SECRET_KEY`, never
    one made at start, which would change every secret at each start. A refusal that says so
    when it is unset or shorter than `MIN_SECRET_KEY` bytes."""
    key = settings.secret_key.get_secret_value().encode() if settings.secret_key else b""
    if len(key) >= MIN_SECRET_KEY:
        return key
    return Refusal(
        "no secret key",
        f"This server can't sign webhooks' calls: it needs a CLIQUET_SECRET_KEY of at least "
        f"{MIN_SECRET_KEY} characters. Ask its operator to set one.",
    )


def signed_headers(secret: str, delivery_id: str, timestamp: int, body: bytes) -> dict[str, str]:
    """The headers of a call of `body`, delivery `delivery_id`, at `timestamp` in Unix seconds,
    signed with the webhook's `secret`: Standard Webhooks' `webhook-id`, `webhook-timestamp`
    and `webhook-signature`, keyed by the secret's bytes after `whsec_`, and Hermes's generic
    `X-Webhook-Timestamp` and `X-Webhook-Signature-V2`, keyed by the secret as text. A retry
    keeps its delivery id with a new timestamp, as a runner refuses an old one."""
    if not secret.startswith(SECRET_PREFIX):
        raise ValueError(f"a webhook's secret starts with {SECRET_PREFIX}")
    key = base64.b64decode(secret.removeprefix(SECRET_PREFIX), validate=True)
    stamp = str(timestamp)
    standard = hmac.new(key, f"{delivery_id}.{stamp}.".encode() + body, hashlib.sha256)
    generic = hmac.new(secret.encode(), f"{stamp}.".encode() + body, hashlib.sha256)
    return {
        "Content-Type": "application/json",
        "webhook-id": delivery_id,
        "webhook-timestamp": stamp,
        "webhook-signature": "v1," + base64.b64encode(standard.digest()).decode(),
        "X-Webhook-Timestamp": stamp,
        "X-Webhook-Signature-V2": generic.hexdigest(),
    }


@dataclass(frozen=True)
class Checked:
    """An address a webhook may call: as it was given, and the IP address its host had when it
    was checked, which the call connects to."""

    url: httpx.URL
    address: str

    @property
    def target(self) -> httpx.URL:
        """The address with the checked IP in place of its host name."""
        return self.url.copy_with(host=self.address)


async def system_resolve(host: str, port: int) -> list[str]:
    """The IP addresses of `host`, as the system resolves them. Raises `OSError` for a host
    it can't."""
    found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in found))


async def check_url(
    url: str, *, private_allowed: bool, resolve: Resolver = system_resolve
) -> Checked | Refusal:
    """Check that a webhook may call `url`, now: an `https://` address with no user name or
    password, whose host's every IP address is public, or, with `private_allowed`, any
    `http://` or `https://` address. Its host is resolved with `resolve`, unless it is an IP
    address itself. A host that doesn't resolve is refused as `unknown host`, which may pass
    later."""
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        parsed = None
    if parsed is None or parsed.scheme not in {"http", "https"} or not parsed.raw_host:
        return Refusal(
            "not an address",
            f"{url!r} is not a web address: give the runner's, such as "
            "https://runner.example.com/webhooks/intake.",
        )
    if parsed.scheme != "https" and not private_allowed:
        return Refusal(
            "not https",
            "A webhook calls only https:// addresses, so that nobody reads or changes its calls "
            "on the way: put TLS in front of the runner and give its https:// address.",
        )
    if parsed.userinfo:
        return Refusal(
            "user name or password",
            "A webhook's address may not hold a user name or password: the runner checks the "
            "calls' signature instead. Give the address without them.",
        )
    host = parsed.raw_host.decode("ascii")
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            addresses = [ipaddress.ip_address(one) for one in await resolve(host, _port(parsed))]
        except OSError, ValueError, UnicodeError:
            addresses = []
    if not addresses:
        return Refusal(
            "unknown host",
            f"{host} has no address Cliquet can find: check the runner's address.",
        )
    if not private_allowed:
        for address in addresses:
            kind = _not_public(address)
            if kind is not None:
                return Refusal(
                    f"{kind} address",
                    f"{host} is at {address}, a {kind} address: a webhook calls only public "
                    "addresses. Give the runner's public https:// address.",
                )
    return Checked(parsed, str(addresses[0]))


def _port(url: httpx.URL) -> int:
    return url.port or (443 if url.scheme == "https" else 80)


def _not_public(address: Address) -> str | None:
    """What kind of address `address` is, when it isn't public: such as `private`. An IPv6
    address that maps an IPv4 one, or carries it through NAT64, is as public as that one.
    6to4's and Teredo's are never public themselves."""
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return _kind(address.ipv4_mapped)
        if address in _NAT64:
            return _kind(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))
    return _kind(address)


def _kind(address: Address) -> str | None:
    if address.is_unspecified:
        return "unspecified"
    if address.is_loopback:
        return "loopback"
    if address.is_link_local:
        return "link-local"
    if address.is_multicast:
        return "multicast"
    if address.is_reserved:
        return "reserved"
    if address.is_private:
        return "private"
    # Such as the shared addresses of carrier-grade NAT, 100.64.0.0/10.
    if not address.is_global:
        return "reserved"
    return None


# Each error of a call, as a webhook's last status.
_ERROR_TEXT = {"timeout": "timeout", "connection": "connection error", "tls": "TLS error"}


@dataclass(frozen=True)
class Outcome:
    """What one call came to: the runner's status, with its `Retry-After` as seconds or as a
    time, or the error that kept it from answering, a `timeout`, a `connection` that failed
    or broke, or `tls` that failed, such as a certificate that isn't the host's. A redirect is
    a status like any other: it isn't followed."""

    status: int | None = None
    retry_after: int | datetime | None = None
    error: Literal["timeout", "connection", "tls"] | None = None

    @property
    def text(self) -> str:
        """The outcome as a webhook's last status, such as `200` or `timeout`."""
        return str(self.status) if self.error is None else _ERROR_TEXT[self.error]


async def call(
    checked: Checked,
    headers: Mapping[str, str],
    body: bytes,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout: float = TIMEOUT,
) -> Outcome:
    """POST `body` with `headers` to the checked address: to its IP, with the host's name in
    the `Host` header and in TLS's server name, so the certificate is checked against it.
    Follows no redirect, uses no proxy, reads no answer's body, and gives up after `timeout`
    seconds in all. `transport` is the network by default."""
    if len(body) > MAX_BODY:
        raise ValueError(f"a webhook's call sends at most {MAX_BODY} bytes")
    url = checked.url
    extensions = {"sni_hostname": url.raw_host.decode("ascii")} if url.scheme == "https" else {}
    async with httpx.AsyncClient(
        transport=transport, trust_env=False, follow_redirects=False, timeout=timeout
    ) as client:
        request = client.build_request(
            "POST",
            checked.target,
            headers={**headers, "Host": url.netloc.decode("ascii")},
            content=body,
            extensions=extensions,
        )
        try:
            async with asyncio.timeout(timeout):
                response = await client.send(request, stream=True)
                await response.aclose()
        except TimeoutError, httpx.TimeoutException:
            return Outcome(error="timeout")
        except httpx.HTTPError as error:
            return Outcome(error="tls" if _from_tls(error) else "connection")
    return Outcome(response.status_code, _retry_after(response.headers.get("Retry-After")))


def _from_tls(error: BaseException) -> bool:
    """Whether `error` came from TLS, such as a certificate that isn't the host's."""
    seen: set[int] = set()
    cause: BaseException | None = error
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, ssl.SSLError):
            return True
        seen.add(id(cause))
        cause = cause.__cause__ or cause.__context__
    return False


# The longest `Retry-After` in seconds kept as it is: about 30 years.
_LONGEST_WAIT = 10**9


def _retry_after(value: str | None) -> int | datetime | None:
    """A `Retry-After` header as seconds, at most `_LONGEST_WAIT`, or as the time it names,
    or None for none."""
    if value is None:
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        # A wait of more digits is as long, and Python won't read one of thousands.
        return int(value) if len(value) < len(str(_LONGEST_WAIT)) else _LONGEST_WAIT
    try:
        at = email.utils.parsedate_to_datetime(value)
    except TypeError, ValueError, OverflowError:
        return None
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at
