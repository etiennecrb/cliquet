"""Web sign-in: the development login or the sign-in provider, and the session it leaves.

The provider signs a person in by OpenID Connect's authorization code flow, with PKCE, and
Cliquet reads who they are from its userinfo endpoint. It asks for no audience or resource:
the access token it gets serves that one read.

The session cookie holds a person id and an expiry, signed with the server's secret. It
never holds a token of the provider or the person's email.

A new identity has no person yet: its first sign-in ends on a page where it chooses its
login. Until then a short-lived cookie, signed in the same way, holds its issuer, subject and
verified email, if it has one, and where it was going.

A person whose email isn't verified signs in too, with no email. Once their time to verify it
is over, every page that names the signed-in person refuses them, raising `LockedOut`, until
a sign-in reads their verified email: all but their account page, with its form that deletes
the account, and their apps' downloads.
"""

import hashlib
import hmac
import secrets
from collections.abc import Callable, Iterable
from datetime import datetime
from functools import partial
from typing import Any, NamedTuple
from urllib.parse import urlencode

import anyio
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from cliquet_server.app_auth import AuthRefused, Newcomer, person_from_claims
from cliquet_server.clock import utc_now
from cliquet_server.db import Database, EmailTaken, LoginRefused, PersonInfo
from cliquet_server.identity import MAX_LOGIN, login_problem
from cliquet_server.oidc import Discovery, NobodyNamed, Provider, ProviderError
from cliquet_server.pages import problem, render
from cliquet_server.settings import Settings, has_web_sign_in
from cliquet_server.sign_in import (
    EMAIL_ELSEWHERE,
    LockedOut,
    Notices,
    development_person,
    free_login,
    locked_out,
)
from cliquet_server.signed_cookies import SignedCookies, unpadded
from cliquet_server.verification_email import VerificationEmails

SESSION_COOKIE = "session"
OAUTH_COOKIE = "oauth"
SESSION_AGE = 7 * 24 * 60 * 60
OAUTH_AGE = 10 * 60
NEW_PERSON_COOKIE = "new_person"
NEW_PERSON_AGE = 30 * 60
CHOOSE_LOGIN_PATH = "/auth/choose-login"


class _AnswerRefused(Exception):
    """The provider's answer to a sign-in isn't one to go on with: what its page says, and with
    which status."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class _Answer(NamedTuple):
    """The provider's answer to a sign-in, and what the browser kept since it started."""

    code: str
    verifier: str
    """The PKCE verifier, whose challenge the provider has."""
    next: str
    """The page to go on to."""


class _NewPerson(NamedTuple):
    """An identity that waits to choose its login, and what its cookie keeps of it."""

    issuer: str
    subject: str
    email: str | None
    """None when the provider verified none."""
    next: str
    """The page to go on to."""


class WebAuth:
    """Sign-in for the web app, and the signed session cookie that remembers a person."""

    def __init__(
        self,
        settings: Settings,
        database: Database,
        clock: Callable[[], datetime] | None = None,
        provider: Provider | None = None,
        notices: Notices | None = None,
        retire: Callable[[str], None] | None = None,
    ) -> None:
        self.settings = settings
        self.database = database
        self.provider = provider
        # What a sign-in tells its person once, such as that another account has their email.
        self.notices = notices or Notices()
        # What finishes deleting an account a sign-in closed, as `person_from_claims` says.
        self.retire = retire
        self._clock = clock or utc_now
        self._cookies = SignedCookies(settings, self._clock)
        # What sends a person their verification email again, when the settings name a call.
        self.emails = VerificationEmails.of(settings, provider, self._clock)

    async def person(self, request: Request, *, even_locked_out: bool = False) -> PersonInfo | None:
        """The signed-in person, or None when there is no valid session. Raises `LockedOut`
        when their time to verify their email is over, unless `even_locked_out`: only the
        account page, its deletion and an owner's download let them through, so they keep
        their apps or delete them. A server with no web sign-in has no session, whatever
        cookie an earlier sign-in left."""
        if not has_web_sign_in(self.settings):
            return None
        value = request.cookies.get(SESSION_COOKIE)
        data = self._cookies.read(value)
        if data is None:
            return None
        person_id = data.get("pid")
        if not isinstance(person_id, int):
            return None
        person = await anyio.to_thread.run_sync(self.database.person_by_id, person_id)
        if person is None or even_locked_out:
            return person
        if refusal := self.locked_out(person):
            raise LockedOut(refusal, self.csrf_for_session(value))
        return person

    def locked_out(self, person: PersonInfo, *, lost_email: bool = True) -> str | None:
        """Why the person may use nothing until they verify their email, as `locked_out`
        says, or None."""
        return locked_out(self.settings, person, self._clock(), lost_email=lost_email)

    def offers_email(self, person: PersonInfo) -> bool:
        """Whether the console offers the person a new verification email: their email
        isn't verified, and the settings name the provider's call that sends one."""
        return self.emails is not None and self.emails.offered(person)

    def session_cookie(self, person: PersonInfo) -> str:
        """The value of this person's session cookie, for the tests: `sign_in` sets it."""
        return self._cookies.value({"pid": person.id}, SESSION_AGE)

    def csrf_for_session(self, value: str | None) -> str | None:
        """A form token bound to a session cookie, or None when the session is not valid."""
        return self._cookies.form_token(value)

    def csrf_token(self, request: Request, cookie: str = SESSION_COOKIE) -> str | None:
        """The form token for the request's session, or the cookie named, if it has one."""
        return self._cookies.form_token(request.cookies.get(cookie))

    def csrf_ok(self, request: Request, token: object, cookie: str = SESSION_COOKIE) -> bool:
        """Whether the form token belongs to the request's session, or the cookie named."""
        return self._cookies.is_form_token(token, request.cookies.get(cookie))

    def sign_in(self, response: Response, person: PersonInfo) -> None:
        """Put the person's session on a response."""
        self._cookies.put(response, SESSION_COOKIE, {"pid": person.id}, SESSION_AGE)
        response.delete_cookie(NEW_PERSON_COOKIE, path="/")

    def clear(self, response: Response) -> None:
        """Remove the session cookie, and the identity waiting to choose its login."""
        response.delete_cookie(SESSION_COOKIE, path="/")
        response.delete_cookie(NEW_PERSON_COOKIE, path="/")

    async def login(self, request: Request) -> Response:
        """Start sign-in: the development login, or the provider with state and PKCE."""
        return await self._start(request, ())

    async def sign_up(self, request: Request) -> Response:
        """Start sign-in on the provider's sign-up form, with the parameters the settings name
        for it: without them, as `login`."""
        return await self._start(request, self.settings.sign_up_params)

    async def _start(self, request: Request, extra: Iterable[tuple[str, str]]) -> Response:
        """Start sign-in, with `extra` added to the provider's authorization request."""
        next_path = safe_next(request.query_params.get("next"))
        if self.settings.auth == "dev":
            try:
                person = await anyio.to_thread.run_sync(self._dev_person)
            except ValueError as error:
                return problem(request, 403, "Sign-in refused", str(error))
            response = RedirectResponse(next_path, status_code=303)
            self.sign_in(response, person)
            return response
        if self.provider is None:
            return problem(
                request,
                401,
                "Sign-in is off",
                "This server has no sign-in provider. Use the development login, or set "
                "CLIQUET_AUTH=oidc.",
            )
        try:
            found = await self.provider.discovery()
        except ProviderError as error:
            return problem(request, 502, "Sign-in failed", error.message)
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        params = {**dict(extra), **_authorize_params(self.settings, state, _challenge(verifier))}
        response = RedirectResponse(_with_query(found.authorization_endpoint, params), 302)
        oauth = {"state": state, "verifier": verifier, "next": next_path}
        self._cookies.put(response, OAUTH_COOKIE, oauth, OAUTH_AGE)
        return response

    async def callback(self, request: Request) -> Response:
        """Finish the provider's redirect: check its issuer and state, exchange the code, and
        sign in."""
        if self.provider is None:
            return RedirectResponse("/login", status_code=303)
        try:
            found = await self.provider.discovery()
            answer = self._answer(request, found, self.provider.issuer)
            profile = await self.provider.signed_in(
                answer.code, answer.verifier, _back_at(self.settings)
            )
            person = await self._person_of({**profile, "iss": self.provider.issuer})
        except _AnswerRefused as refused:
            return problem(request, refused.status, "Sign-in failed", refused.message)
        except (NobodyNamed, AuthRefused) as refused:
            return problem(request, 403, "Sign-in refused", refused.message)
        except ProviderError as error:
            return problem(request, 502, "Sign-in failed", error.message)
        if isinstance(person, Newcomer):
            response = RedirectResponse(CHOOSE_LOGIN_PATH, status_code=303)
            # Whoever was signed in on this browser before is signed out.
            response.delete_cookie(SESSION_COOKIE, path="/")
            new_person = {
                "iss": person.issuer,
                "sub": person.subject,
                "email": person.email,
                "next": answer.next,
            }
            self._cookies.put(response, NEW_PERSON_COOKIE, new_person, NEW_PERSON_AGE)
        else:
            response = RedirectResponse(answer.next, status_code=303)
            self.sign_in(response, person)
        response.delete_cookie(OAUTH_COOKIE, path="/")
        return response

    def _answer(self, request: Request, found: Discovery, issuer: str) -> _Answer:
        """The answer in the provider's redirect, for the sign-in this browser started. Raises
        `_AnswerRefused` when it brings no code, or isn't for it."""
        params = request.query_params
        # RFC 9207: an answer naming another issuer is refused. One without `iss` is taken,
        # since Cliquet knows one provider only, so no other can mix its answers in.
        if found.names_issuer and params.get("iss") not in {None, issuer}:
            raise _AnswerRefused(400, "The sign-in answer came from another provider. Start again.")
        if params.get("error"):
            raise _AnswerRefused(401, "The sign-in provider refused the sign-in. Try again.")
        state, code = params.get("state"), params.get("code")
        if not state or not code:
            raise _AnswerRefused(400, "The sign-in answer was incomplete. Start again.")
        match self._cookies.read(request.cookies.get(OAUTH_COOKIE)):
            case {"state": str(expected), "verifier": str(verifier), "next": next_path} if (
                hmac.compare_digest(expected.encode(), state.encode())
            ):
                return _Answer(code, verifier, safe_next(next_path))
        raise _AnswerRefused(
            400, "The sign-in took too long or came from another browser. Start again."
        )

    async def _person_of(self, claims: dict[str, Any]) -> PersonInfo | Newcomer:
        """The person the provider's `claims` name, as at the person's endpoint: with their
        email once it verified it, and without one meanwhile. Raises `AuthRefused`."""
        found = partial(
            person_from_claims,
            self.database,
            self.settings,
            claims,
            None,
            self._clock(),
            self.notices,
            self.retire,
        )
        return await anyio.to_thread.run_sync(found)

    async def choose_login(self, request: Request) -> Response:
        """The page where a new person chooses their login, filled with a free suggestion
        drawn from their verified email, if they have one."""
        new_person = self._new_person(request)
        if new_person is None:
            return RedirectResponse("/login", status_code=303)
        return self._login_page(request, await self._suggestion(new_person), None, 200)

    async def take_login(self, request: Request) -> Response:
        """Make the new person with the login they chose, sign them in, and go on."""
        new_person = self._new_person(request)
        if new_person is None:
            return RedirectResponse("/login", status_code=303)
        form = await request.form()
        if not self.csrf_ok(request, form.get("csrf"), NEW_PERSON_COOKIE):
            return problem(
                request,
                403,
                "The form expired",
                "The form expired. Reload the page and try again.",
            )
        value = form.get("login")
        login = value.strip().lower() if isinstance(value, str) else ""
        try:
            made = partial(
                self.database.person_for,
                new_person.issuer,
                new_person.subject,
                new_person.email,
                login,
                self._clock(),
                builds=self.settings.grant_build_on_sign_up,
            )
            person = await anyio.to_thread.run_sync(made)
        except LoginRefused as error:
            # A taken login is offered a free one in its place; a mistyped one is kept to mend.
            offered = login if login_problem(login) else await self._suggestion(new_person)
            return self._login_page(request, offered, str(error), 400)
        except EmailTaken:
            return problem(request, 403, "Sign-in refused", EMAIL_ELSEWHERE)
        except ValueError as error:
            return problem(request, 403, "Sign-in refused", str(error))
        await anyio.to_thread.run_sync(self.database.claim_invitations, person, self._clock())
        response = RedirectResponse(new_person.next, status_code=303)
        self.sign_in(response, person)
        return response

    def _new_person(self, request: Request) -> _NewPerson | None:
        """The identity waiting to choose its login, from its cookie, if it is still valid."""
        match self._cookies.read(request.cookies.get(NEW_PERSON_COOKIE)):
            case {
                "iss": str(issuer),
                "sub": str(subject),
                "email": str() | None as email,
                "next": str(next_path),
            }:
                return _NewPerson(issuer, subject, email or None, next_path)
        return None

    async def _suggestion(self, new_person: _NewPerson) -> str:
        """A free login for the new person, from their verified email, if they have one: the
        same one their assistant is offered, while it stays free."""
        seed = f"{new_person.issuer} {new_person.subject}"
        made = partial(free_login, self.database, new_person.email, seed)
        return await anyio.to_thread.run_sync(made)

    def _login_page(
        self, request: Request, login: str, refusal: str | None, status: int
    ) -> Response:
        csrf = self.csrf_token(request, NEW_PERSON_COOKIE)
        context = {"login": login, "refusal": refusal, "csrf": csrf, "max_login": MAX_LOGIN}
        response = render(request, "choose_login.html", context)
        response.status_code = status
        return response

    async def logout(self, request: Request) -> Response:
        """Clear the session, and the provider's when it has an end-session endpoint.

        Only a POST with the session's form token signs out, so another site can't. The
        provider is sent no ID token, since Cliquet keeps none, so some providers ask the
        person to confirm. Without that endpoint, or with the development login, a page says
        they are signed out: the home page would sign them in again at once.
        """
        form = await request.form()
        if not self.csrf_ok(request, form.get("csrf")):
            return problem(
                request,
                403,
                "The form expired",
                "The sign-out form expired. Reload the page and try again.",
            )
        end_session = await self._end_session()
        if end_session is not None:
            params = {
                "client_id": self.settings.oidc_client_id or "",
                "post_logout_redirect_uri": f"{self.settings.base_url}/",
            }
            response = RedirectResponse(_with_query(end_session, params), status_code=302)
        else:
            response = problem(
                request, 200, "Signed out", "You are signed out of Cliquet.", ("/login", "Sign in")
            )
        self.clear(response)
        return response

    async def _end_session(self) -> str | None:
        """The provider's end-session endpoint, or None, when signing out of Cliquet is all
        there is to do: without a provider, without the endpoint, or while it doesn't answer."""
        if self.provider is None:
            return None
        try:
            return (await self.provider.discovery()).end_session_endpoint
        except ProviderError:
            return None

    def _dev_person(self) -> PersonInfo:
        return development_person(self.database, self.settings, self._clock())


def _back_at(settings: Settings) -> str:
    """Where the provider sends the browser back to, with its answer."""
    return f"{settings.base_url}/auth/callback"


def _authorize_params(settings: Settings, state: str, challenge: str) -> dict[str, str]:
    """The parameters of the provider's authorization endpoint: no audience or resource, since
    the token serves only to read who the person is."""
    return {
        "response_type": "code",
        "client_id": settings.oidc_client_id or "",
        "redirect_uri": _back_at(settings),
        "scope": "openid email profile",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }


def _with_query(address: str, params: dict[str, str]) -> str:
    """One of the provider's addresses with `params` added to whatever query it has."""
    return f"{address}{'&' if '?' in address else '?'}{urlencode(params)}"


def _challenge(verifier: str) -> str:
    """The PKCE S256 challenge for a verifier."""
    return unpadded(hashlib.sha256(verifier.encode()).digest())


def safe_next(value: Any) -> str:
    """A local path to return to, or the home page."""
    if not isinstance(value, str) or not value.startswith("/"):
        return "/"
    if value.startswith("//") or "\\" in value:
        return "/"
    return value
