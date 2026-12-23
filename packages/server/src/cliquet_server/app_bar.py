"""The bar an app's screens wear, in the browser and in an assistant: the app's logo and name,
its tabs, one per view of the role, and a menu of the person's roles and of Cliquet's own pages.

The server says what the bar holds, and the screen's renderer draws it: an assistant gets it in
the `_meta` of a view's result, which its model never reads, and the app's page hands it to the
renderer the same way. Without it, as in the builder's preview, the renderer draws no bar.
"""

from collections.abc import Sequence
from typing import Any, Literal

from cliquet import tools
from cliquet.host import BAR_KEY
from cliquet.icons import drawings
from cliquet.mcp_server import AppServer
from cliquet_server.db import AppInfo, PersonInfo, Right, may
from cliquet_server.manifest import accent, icon, label, letter, title, view_label
from cliquet_server.roles import role_of

# The key of a tool result's `_meta` that holds the bar.
BAR = BAR_KEY
# The icons the bar draws of its own, beside the app's: its menu's button and items.
MENU_ICONS = ("ellipsis", "check", "settings", "external-link", "inbox", "plug")

Host = Literal["assistant", "browser"]


def app_bar(
    host: Host,
    base_url: str,
    person: PersonInfo,
    info: AppInfo,
    server: AppServer,
    role: str,
    held: Sequence[str],
    *,
    pages: bool = True,
    owner: bool = True,
) -> dict[str, Any]:
    """The bar of the app `server` serves, for `person` as `role`, the role in its page's
    address (`-` for an app without roles), with the `held` roles to switch to, in `host`.
    Its links start with `base_url`: the server's address for an assistant, which opens them
    in the browser, or none for the app's own page, which opens them on its own site. Without
    `pages`, on a server with no web sign-in, it links to none: an assistant's bar has no
    Manage and no Open in browser, and still switches role. Not as the `owner`, as with a
    token limited to a group, even the app's owner gets no Manage."""
    # An app without roles lists none: its one role is `-`.
    held = list(held) or [role]
    manifest = server.runtime.manifest
    words = title(manifest)
    drawn = icon(manifest)
    app = f"{base_url}/apps/{info.login}/{info.name}"
    owner = owner and person.login == info.login and may(person, Right.BUILD)
    inbox = bool(server.adds or server.handles)
    return {
        "host": host,
        "title": words or label(info.name),
        "letter": letter(words, info.name),
        "accent": accent(manifest),
        "icon": drawn,
        "drawings": {name: drawings()[name] for name in (*MENU_ICONS, drawn) if name},
        "role": role,
        "roles": [{"name": one, "first_view": _first_view(manifest, one)} for one in held],
        "views": [
            {"name": tool.name, "label": view_label(tool.name, tool.title)} for tool in server.views
        ],
        "links": {
            "page": f"{app}/{role}" if pages else None,
            "manage": f"{base_url}/manage/{info.login}/{info.name}" if owner and pages else None,
            "inbox": f"{app}/{role}/inbox" if inbox and pages else None,
            "roles": {one: f"{app}/{one}" for one in held} if pages else {},
        },
        # Whether the role may add items on its inbox page, or only reads those it handles.
        "inbox_adds": bool(server.adds),
    }


def _first_view(manifest: dict[str, Any], role: str) -> str | None:
    """The view a role's page opens on, its first, or None for a role with none: as the
    role's server lists its views, without starting one."""
    views = tools.access(manifest, role_of(role)).views.values()
    return next((view["name"] for view in views if tools.view_problem(view) is None), None)
