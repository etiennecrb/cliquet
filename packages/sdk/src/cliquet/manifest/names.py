"""The names and the titles an app gives, and what clients and pages accept of them."""

import json
import keyword
import re
import unicodedata

from cliquet.tools import REVERT_ACTION, reserved

# Why no name of an app's own may start with `app_`.
KEPT = (
    f"which is kept for what Cliquet does itself, such as {REVERT_ACTION}, an undo, as the "
    "history reads it"
)
# A name every MCP client accepts for a tool, an argument or a field, in any app's language.
_PLAIN_NAME = re.compile(r"[a-z][a-z0-9_]*")
# How long a view's title may be: it is a tab's wording.
MAX_TITLE = 40


def title_problem(title: object, what: str = "the tab's wording") -> str | None:
    """Why `title` can't be a view's title, or None when it can. `what` says what it words,
    such as the tab's wording or the app's name as people read it."""
    if not isinstance(title, str):
        return f'title={title!r} isn\'t text. Write {what}, such as title="Sales".'
    title = clean_title(title)
    # A space or a character that draws nothing, such as a zero-width one, leaves an empty tab.
    if all(unicodedata.category(c)[0] in "CZ" for c in title):
        return f"title is empty. Write {what}, or leave title out."
    if any(unicodedata.category(c) in ("Cc", "Zl", "Zp") for c in title):
        return f"title has a line break or a control character. Write {what} on one line."
    if len(title) > MAX_TITLE:
        return (
            f"title is {len(title)} characters long, and {what} is at most {MAX_TITLE}. Shorten it."
        )
    return None


def clean_title(title: str) -> str:
    """A title as the manifest keeps it: without the spaces around it, and each accented letter
    as one character, so its length is the one a person counts."""
    return unicodedata.normalize("NFC", title).strip()


def _plain_name(name: str, nested: bool = False) -> str:
    """The closest name of lower-case ASCII letters, digits and `_`, or "" when there is none:
    `résultats` gives `resultats`, and `addItem` gives `add_item`."""
    letters = unicodedata.normalize("NFKD", name)
    plain = "".join(c for c in letters if not unicodedata.combining(c))
    if not plain.isascii():
        return ""
    plain = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", plain).lower()
    plain = re.sub(r"[^a-z0-9_]+", "_", plain).lstrip("_0123456789")
    if reserved(plain) and not nested:  # `_app_x` would become `app_x`, which is Cliquet's
        return ""
    return f"{plain}_" if keyword.iskeyword(plain) else plain


def name_problem(
    name: str, what: str, keep: str = "", *, longest: int | None = None, nested: bool = False
) -> str | None:
    """Why some MCP clients would refuse `name`, the name of `what`, and what to name it
    instead, or None when every client accepts it: the one rule for every name an app sends.

    `keep` says how to keep the wording a name that isn't ASCII gave, with a title
    (`keep_wording`). A name is at most `longest` characters, when given. Outside a model
    (`nested`), a name that starts with `app_` is Cliquet's, and is refused for that with its own
    words, so it has no problem here.
    """
    if reserved(name) and not nested:
        return None
    long = longest is not None and len(name) > longest
    if _PLAIN_NAME.fullmatch(name):
        if not long:
            return None
        return (
            f"`{name}` is {len(name)} characters long, and some MCP clients accept a name only "
            f"up to {longest}. Shorten {what}."
        )
    plain = _plain_name(name, nested)
    to = f" to `{plain}`" if plain and (longest is None or len(plain) <= longest) else ""
    rule = "lower-case ASCII letters, digits and _, starting with a letter"
    if long:
        rule += f", {longest} characters at most"
    hint = f"; {keep}" if keep and not name.isascii() else ""
    return f"`{name}` isn't a name every MCP client accepts. Rename {what}{to}: use {rule}{hint}."


def keep_wording(wording: str, view: bool = False) -> str:
    """How to keep `wording`, the words a name gave, with a view's title or a field's."""
    title = json.dumps(wording, ensure_ascii=False)
    if view:
        return f"for the tab's wording, pass title={title} to its view decorator"
    return f"for its wording, write its type as Annotated[..., Field(title={title})]"


def label(name: str) -> str:
    """A name as a page shows it: `stock_levels` reads "Stock levels"."""
    return name.replace("_", " ").strip().capitalize()
