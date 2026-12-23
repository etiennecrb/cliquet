"""What the builder says of a view's pictures: what names one, what to call when one can't be
taken, and what to call to see the rest of one that is cut."""

from cliquet.screenshot import Theme
from cliquet_server.executor import Picture


def next_picture(role: str | None, view: str | None, theme: Theme) -> str:
    """What to call when a view's picture can't be taken."""
    tried = click_call(view or "<view>", role, 390, theme)
    if view is None:
        as_role = f', role="{role}"' if role else ""
        alone = f'builder.screenshot(view="<view>"{as_role}{_as_theme(theme)})'
        return f"Take that view alone with {alone}, or look at it as wide as a phone with {tried}."
    return f"Look at it as wide as a phone with {tried}."


def click_call(view: str, role: str | None, width: int, theme: Theme, steps: str = "[]") -> str:
    """The `builder.click` call that draws this view for this role at this width, in this
    theme."""
    as_role = f', role="{role}"' if role else ""
    return f'builder.click(view="{view}", steps={steps}{as_role}, width={width}{_as_theme(theme)})'


def _as_theme(theme: Theme) -> str:
    """A call's theme argument, left out for the light theme, which is the default."""
    return "" if theme == "light" else f', theme="{theme}"'


def in_theme(theme: Theme) -> str:
    """How an answer names a picture's theme: only the dark one, as light is the default."""
    return ", in the dark theme" if theme == "dark" else ""


def picture_name(picture: Picture, theme: Theme) -> str:
    """What names one of a view's screenshots: the view, its width and its theme."""
    kind = "as wide as a conversation" if picture.width >= 500 else "as wide as a phone"
    return f"{picture.view}, {kind} ({picture.width} pixels){in_theme(theme)}"


def cut_note(
    view: str,
    role: str | None,
    width: int,
    theme: Theme,
    height: int | None,
    shown: int,
) -> str:
    """What to say of a picture that shows only the top of its screen, or nothing."""
    if height is None or not 0 < shown < height:
        return ""
    tried = click_call(view, role, width, theme, "[...]")
    return (
        f"The picture is cut: it shows the top {shown:,} of the screen's {height:,} pixels. "
        f"To see the rest, call {tried} with steps that click a tab or a link to the part you "
        "want. A screen this long is hard to use: split it into tabs, steps or views."
    )
