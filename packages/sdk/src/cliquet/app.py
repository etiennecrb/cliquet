"""The `App` object and its decorators. Decorators only record metadata."""

import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from functools import cache
from typing import TYPE_CHECKING, Any, Concatenate, Protocol, overload
from zoneinfo import available_timezones

from cliquet.context import ActionContext, InvariantContext, QueryContext
from cliquet.errors import AppError, Problem
from cliquet.files import declared_problem
from cliquet.icons import icon_problem
from cliquet.tools import CLIQUET_TOOLS, MAX_APP_NAME, MAX_FULL_NAME, full_name
from cliquet.vocabulary import LANGUAGES

if TYPE_CHECKING:
    from cliquet.screens import Screen

type Invariant = Callable[[InvariantContext], list[str]]
type View = Callable[..., Screen]

_NAME = re.compile(r"[a-z][a-z0-9_-]*")
# The words the server uses right under an app's address, `/apps/<login>/<app>/<word>`, where
# a role has its page: no role may be named after one. A word there that no role could hold, such
# as an app's own icon, `icon.svg`, needs no entry, and a test keeps this set and the server's
# role-shaped words equal.
RESERVED_ROLES = frozenset({"mcp"})
_ACCENT = re.compile(r"#[0-9a-fA-F]{6}")
# Button text on the accent is white. WCAG AA asks 4.5:1 for normal text.
_MIN_CONTRAST = 4.5


class ActionDecorator(Protocol):
    def __call__[**P, R](
        self, fn: Callable[Concatenate[ActionContext, P], R], /
    ) -> Callable[Concatenate[ActionContext, P], R]: ...


class QueryDecorator(Protocol):
    def __call__[**P, R](
        self, fn: Callable[Concatenate[QueryContext, P], R], /
    ) -> Callable[Concatenate[QueryContext, P], R]: ...


class ViewDecorator(Protocol):
    def __call__[**P](
        self, fn: Callable[Concatenate[QueryContext, P], Screen], /
    ) -> Callable[Concatenate[QueryContext, P], Screen]: ...


@dataclass(frozen=True)
class Claimable:
    """A kind of key an agent may claim, such as a request by its id, as `App.claimable`
    declares it. An action names it in `claims`, for each argument whose value is one of its keys.

    `minutes` and `max_minutes` are as the app gave them, None for their defaults: the
    manifest fills those in.
    """

    name: str
    description: str
    roles: tuple[str, ...] | None
    minutes: int | None
    max_minutes: int | None


@dataclass(frozen=True)
class InboxKind(Claimable):
    """A kind of item the app's inbox takes, such as a helpdesk's ticket, as `App.inbox_kind`
    declares it. It is a kind of claim too, whose keys are its items', for its `roles`, so an
    action names it in `claims` and `completes` as any kind.

    `add` are the roles that may add its items, `wait` how long one waits before it needs
    someone, and `handler`, when given, the app's action that applies each item as it arrives.
    """

    add: tuple[str, ...] = ()
    wait: timedelta = timedelta(days=1)
    handler: Callable[..., Any] | None = None


type Completable = Claimable | Callable[..., Any]
"""What an action's `completes` names: a kind `App.claimable` declared, or an effect, by its
function, whose keys are its own."""


@dataclass(frozen=True)
class Effect:
    """What makes an action an effect, as `App.effect` declares it: the argument whose value
    names the event, by the name the app gave it, and how long the claim on it lasts."""

    key: str
    minutes: int


@dataclass(frozen=True)
class ActionSpec:
    fn: Callable[..., Any]
    roles: tuple[str, ...] | None
    destructive: bool
    # The arguments whose values are keys, by the name the app gave each, and their kinds.
    claims: Mapping[str, Claimable] | None = None
    # The arguments whose keys a kept call completes, by the name the app gave each, and the
    # kinds it completes for each: one, or a list.
    completes: Mapping[str, Completable | Sequence[Completable]] | None = None
    # For an effect, its key and its claim's length: None for any other action.
    effect: Effect | None = None


@dataclass(frozen=True)
class InvariantSpec:
    fn: Callable[..., Any]
    description: str


@dataclass(frozen=True)
class QuerySpec:
    fn: Callable[..., Any]
    roles: tuple[str, ...] | None


@dataclass(frozen=True)
class ViewSpec:
    fn: View
    roles: tuple[str, ...] | None
    # The wording of the view's tab, when the app chose it.
    title: str | None = None


class App:
    """A Cliquet app: its data files, its roles, and the functions registered on it.

    `files` are the only files in a working copy, and the only ones app code may read,
    write or create. Each is a name, such as "stock.csv", or a pattern of names: `*` matches
    any characters but `/` inside a part, and `**`, a whole part, any folders, none included,
    as `Path.glob` means them. So "**/*.beancount" declares "ledger.beancount" and
    "2026/01.beancount", whether they exist yet or not, and an action may create one. A pattern
    has at most one `**` and one `*`, and its last part has more than a wildcard.
    `roles` is optional. Without roles, anyone who can open the app may use all of it. With
    one role, functions get it by default. With several, each action, query and view must say
    which roles may use it. `accent` is the app's colour, as `#rrggbb`: its screens and pages
    use it for buttons and highlights. `icon` is the name of one of Lucide's icons, such as
    "clapperboard": the app's tile shows it, on the accent, in place of the app's first letter.
    `timezone` is the IANA name of the zone `ctx.now` is in, such as "Europe/Paris", the
    same for every caller. Without one, it is UTC. `title` is the app's name as people read
    it, such as "FoodBank HQ", on its tile and its pages. Without one, it is `name`, with
    a capital first letter and spaces for `-` and `_`. `language` is the language the app's
    screens are written in, "en" or "fr": a grid's own words, such as Search and Filters, and
    its numbers and dates are written in it. Without one, it is English.
    """

    def __init__(
        self,
        name: str,
        *,
        files: list[str],
        roles: list[str] | None = None,
        accent: str | None = None,
        icon: str | None = None,
        timezone: str | None = None,
        title: str | None = None,
        language: str | None = None,
    ) -> None:
        problems = _check_app(name, files, roles) + _check_accent(name, accent)
        problems += _check_icon(name, icon)
        problems += _check_timezone(name, timezone)
        problems += _check_language(name, language)
        if problems:
            raise AppError(problems)
        self.name = name
        self.accent = accent.lower() if accent else None
        self.icon = icon
        self.timezone = timezone or "UTC"
        self.language = language or "en"
        # The app's name as people read it, when the app chose it. The manifest checks it.
        self.title = title
        # The module that creates the app, such as `app`. The test harness serves its file.
        self.module_name: str = sys._getframe(1).f_globals.get("__name__", "")
        self.files = tuple(files)
        self.roles = tuple(roles or ())
        self.actions: list[ActionSpec] = []
        self.claimables: list[Claimable] = []
        self.inbox_kinds: list[InboxKind] = []
        self.invariants: list[InvariantSpec] = []
        self.queries: list[QuerySpec] = []
        self.views: list[ViewSpec] = []

    def __repr__(self) -> str:
        return f"App({self.name!r})"

    @overload
    def action[**P, R](
        self, fn: Callable[Concatenate[ActionContext, P], R], /
    ) -> Callable[Concatenate[ActionContext, P], R]: ...
    @overload
    def action(
        self,
        /,
        *,
        roles: list[str] | None = None,
        destructive: bool = False,
        claims: Mapping[str, Claimable] | None = None,
        completes: Mapping[str, Completable | Sequence[Completable]] | None = None,
    ) -> ActionDecorator: ...
    def action(
        self,
        fn: Callable[..., Any] | None = None,
        /,
        *,
        roles: list[str] | None = None,
        destructive: bool = False,
        claims: Mapping[str, Claimable] | None = None,
        completes: Mapping[str, Completable | Sequence[Completable]] | None = None,
    ) -> Any:
        """Register a change to the data, which the given roles may make.

        It returns None, or a result that says what it did, annotated like a query's.
        `destructive` says it removes what one call can't add back, so a client asks first.
        `claims` maps arguments, by name, to the kinds `claimable` declared, such as
        `{"request": REQUEST}`: each argument's value is a key of its kind, such as
        `request:r-12`, and a call on a key another run claimed is refused.
        `completes` maps arguments, by name, to the kinds whose work it finishes, one or a
        list, such as `{"request": [DECISION, INVESTIGATION]}`: once a call's change is kept,
        the key each makes, such as `investigation:r-12`, is completed, claimed or not. It may
        name an effect too, by its function, such as `{"decision": tell_customer}`, whose key,
        such as `tell_customer:d-7`, it completes: withdrawing a decision completes telling its
        customer. `claims` never names an effect, claimed only once its change is kept.
        """

        def register(f: Callable[..., Any]) -> Callable[..., Any]:
            spec = ActionSpec(f, _role_names(roles), destructive, claims, completes)
            self.actions.append(spec)
            return f

        return register(fn) if fn is not None else register

    def effect(
        self,
        *,
        roles: list[str] | None = None,
        key: str,
        minutes: int = 15,
        claims: Mapping[str, Claimable] | None = None,
        completes: Mapping[str, Completable | Sequence[Completable]] | None = None,
    ) -> ActionDecorator:
        """Register an effect: an action that also asks for something to happen outside, such
        as an email sent, which an agent with the given roles performs, then reports.

        Its body changes the data as an action's does, recording what the effect means for the
        business, and every invariant checks it. `key` names the argument whose value names
        the event, by its name or its alias, such as "decision": plain text, an id the app
        already has, never the content. The effect's key is its name, a colon and that value,
        such as `tell_customer:d-7`, and each key is asked for once. The agent that asked
        holds a claim on it for `minutes`, from 1 minute to a day, while it performs it.
        `claims` and `completes` are as an action's.
        """

        def register(f: Callable[..., Any]) -> Callable[..., Any]:
            effect = Effect(key, minutes)
            spec = ActionSpec(f, _role_names(roles), False, claims, completes, effect)
            self.actions.append(spec)
            return f

        return register

    def claimable(
        self,
        name: str,
        description: str,
        *,
        roles: list[str] | None = None,
        minutes: int | None = None,
        max_minutes: int | None = None,
    ) -> Claimable:
        """Declare a kind of key that the given roles may claim, before they work on it, so
        that no other run works on it meanwhile. A key is the kind's name, a colon and a value,
        such as `request:r-12`.

        `name` is a plain word, such as "request", and `description` says what its values are,
        for agents, such as "A customer request, by its id as `requests` lists it". `roles`
        are as an action's. A claim lasts `minutes` unless its taker says otherwise, and at
        most `max_minutes`: 30 and 120 when not given, from 1 minute to a day. Pass what it
        returns to an action's `claims`.
        """
        kind = Claimable(name, description, _role_names(roles), minutes, max_minutes)
        self.claimables.append(kind)
        return kind

    def inbox_kind(
        self,
        name: str,
        description: str,
        *,
        add: list[str],
        roles: list[str],
        wait: timedelta = timedelta(days=1),
        handler: Callable[..., Any] | None = None,
    ) -> InboxKind:
        """Declare a kind of item the app's inbox takes: raw items, such as a helpdesk's
        tickets, that wait there, outside the app's data, until one of its actions applies them.

        `name` is a plain word, such as "ticket", and an item's key is the name, a colon and
        `i-` with its number, such as `ticket:i-41`. `description` says what an item is, for
        agents. `add` lists the roles that may add items, such as a collector's, and `roles`
        those that may read, claim and complete them. An item still waiting after `wait`, from
        0 to 30 days in whole minutes, needs someone. `handler` is one of the app's actions,
        which takes the item as its one argument, `item: InboxItem`: it applies each item as it
        arrives, as the caller that added it, and its kept call completes the item. Pass what
        it returns to an action's `claims` and `completes`, as a kind of claim.
        """
        kind = InboxKind(
            name,
            description,
            roles=tuple(roles),
            minutes=None,
            max_minutes=None,
            add=tuple(add),
            wait=wait,
            handler=handler,
        )
        self.inbox_kinds.append(kind)
        return kind

    def invariant(self, description: str) -> Callable[[Invariant], Invariant]:
        """Register something that must always hold, shown to people by `description`."""

        def register(fn: Invariant) -> Invariant:
            self.invariants.append(InvariantSpec(fn, description))
            return fn

        return register

    @overload
    def query[**P, R](
        self, fn: Callable[Concatenate[QueryContext, P], R], /
    ) -> Callable[Concatenate[QueryContext, P], R]: ...
    @overload
    def query(self, /, *, roles: list[str] | None = None) -> QueryDecorator: ...
    def query(
        self, fn: Callable[..., Any] | None = None, /, *, roles: list[str] | None = None
    ) -> Any:
        """Register a question about the data, which the given roles may ask."""

        def register(f: Callable[..., Any]) -> Callable[..., Any]:
            self.queries.append(QuerySpec(f, _role_names(roles)))
            return f

        return register(fn) if fn is not None else register

    @overload
    def view[**P](
        self, fn: Callable[Concatenate[QueryContext, P], Screen], /
    ) -> Callable[Concatenate[QueryContext, P], Screen]: ...
    @overload
    def view(
        self, /, *, roles: list[str] | None = None, title: str | None = None
    ) -> ViewDecorator: ...
    def view(
        self,
        fn: Callable[..., Any] | None = None,
        /,
        *,
        roles: list[str] | None = None,
        title: str | None = None,
    ) -> Any:
        """Register a screen, which the given roles may open. It takes typed arguments, each
        with a default, and returns a `Screen`.

        `title` is the wording of its tab, such as "Résultats". Without one, the tab reads as
        the function's name, with spaces for `_` and a capital first letter.
        """

        def register(f: View) -> View:
            self.views.append(ViewSpec(f, _role_names(roles), title))
            return f

        return register(fn) if fn is not None else register

    def find_action(self, fn: object) -> ActionSpec | None:
        return next((a for a in self.actions if a.fn is fn), None)

    def find_query(self, fn: object) -> QuerySpec | None:
        return next((q for q in self.queries if q.fn is fn), None)

    def find_invariant(self, fn: object) -> InvariantSpec | None:
        return next((i for i in self.invariants if i.fn is fn), None)

    def find_view(self, fn: object) -> ViewSpec | None:
        return next((v for v in self.views if v.fn is fn), None)


def _role_names(roles: list[str] | None) -> tuple[str, ...] | None:
    """The roles a function or a kind of claim was given, or None when it names none."""
    return None if roles is None else tuple(roles)


def _check_app(name: str, files: list[str], roles: list[str] | None) -> list[Problem]:
    where = f"App({name!r})"
    problems = []
    if not _NAME.fullmatch(name):
        problems.append(Problem(where, "the name must be lower case letters, digits, - or _"))
    elif len(name) > MAX_APP_NAME:
        full = full_name(name, max(CLIQUET_TOOLS, key=len))
        message = (
            f"the name is {len(name)} characters long, and an app's name is at most "
            f"{MAX_APP_NAME}. Some MCP clients accept a tool's full name only up to "
            f"{MAX_FULL_NAME} characters, and {full}, of a tool Cliquet gives an app, is "
            f"{len(full)}. Shorten the app's name."
        )
        problems.append(Problem(where, message))
    if not files:
        problems.append(Problem(where, "declare at least one data file in files=[...]"))
    for f in files:
        problem = declared_problem(f)
        if problem is not None:
            problems.append(Problem(where, problem))
    if len(set(files)) != len(files):
        problems.append(Problem(where, "a file is declared twice in files=[...]"))
    if roles is not None and not roles:
        problems.append(Problem(where, "roles=[] declares no role. Leave roles out instead."))
    roles = roles or []
    for role in roles:
        if not _NAME.fullmatch(role):
            problems.append(
                Problem(where, f"role {role!r}: use lower case letters, digits, - or _")
            )
        elif role in RESERVED_ROLES:
            problems.append(
                Problem(where, f"role {role!r}: the name is taken by Cliquet. Choose another.")
            )
    if len(set(roles)) != len(roles):
        problems.append(Problem(where, "a role is declared twice in roles=[...]"))
    return problems


def _check_accent(name: str, accent: str | None) -> list[Problem]:
    where = f"App({name!r})"
    if accent is None:
        return []
    if not isinstance(accent, str) or not _ACCENT.fullmatch(accent):
        return [Problem(where, f"accent={accent!r}: write the accent as #rrggbb, such as #0f766e")]
    contrast = contrast_with_white(accent)
    if contrast < _MIN_CONTRAST:
        message = (
            f"accent={accent!r}: white text on {accent.lower()} is hard to read "
            f"({contrast:.1f}:1, at least {_MIN_CONTRAST}:1 is needed). Choose a darker shade, "
            "such as #0f766e, #1d4ed8, #7c3aed, #be123c or #b45309."
        )
        return [Problem(where, message)]
    return []


def _check_icon(name: str, icon: str | None) -> list[Problem]:
    problem = icon_problem(icon) if icon is not None else None
    return [Problem(f"App({name!r})", problem)] if problem is not None else []


def _check_timezone(name: str, timezone: str | None) -> list[Problem]:
    if timezone is None or (isinstance(timezone, str) and timezone in _zone_names()):
        return []
    message = (
        f"timezone={timezone!r} is not a time zone. Write its IANA name, such as "
        '"Europe/Paris" or "America/New_York", or leave it out for UTC.'
    )
    return [Problem(f"App({name!r})", message)]


def _check_language(name: str, language: str | None) -> list[Problem]:
    if language is None or language in LANGUAGES:
        return []
    known = " or ".join(f'"{one}"' for one in LANGUAGES)
    message = (
        f"language={language!r}: Cliquet's screens are written in {known} only. "
        "Choose one, or leave it out for English."
    )
    return [Problem(f"App({name!r})", message)]


@cache
def _zone_names() -> frozenset[str]:
    # UTC needs no tz database, which some machines, such as Windows, lack.
    return frozenset(available_timezones() | {"UTC"})


def contrast_with_white(color: str) -> float:
    """The WCAG contrast ratio of white text on a `#rrggbb` colour."""

    def channel(hex_pair: str) -> float:
        c = int(hex_pair, 16) / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (channel(color[i : i + 2]) for i in (1, 3, 5))
    luminance = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return 1.05 / (luminance + 0.05)
