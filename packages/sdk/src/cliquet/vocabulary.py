"""What a screen may be made of: its elements, attributes and classes.

This is the one list. The check of a screen reads it, and the renderer page is given it, so
the browser builds only what the check allowed. A screen is drawn by Cliquet's fork of Oat
(oat.ink), in `renderer/oat/`, which styles semantic HTML, and by Cliquet's own patterns, in
`renderer/cliquet.css`: so its classes are few, listed here, and a test keeps the list equal to
the stylesheets. Cliquet's layout classes start with `layout-`. A tone is an attribute,
`data-variant`. See the builder's views guide and the Screens principles in ARCHITECTURE.md.
"""

import difflib
import re
from collections.abc import Iterable
from functools import cache
from importlib.resources import files
from typing import Any

# The files of Cliquet's fork of Oat, in the order the renderer page writes them: the layers
# first, then the variables, then the parts. The fork's upload.css isn't one: only the builder's
# file panels load it.
OAT_FILES = (
    "00-base", "01-theme", "animations", "accordion", "alert", "badge", "button", "card",
    "dropdown", "form", "progress", "spinner", "table", "tabs",
)  # fmt: skip
CHART_JS = "4.6.1"
# The frame a screen is drawn in is about 380 to 700 pixels wide. The layout classes take `sm:`
# from 480 pixels and `md:` from 640, and nothing wider.
BREAKPOINTS = {"sm": 480, "md": 640}
NEVER_REACHED = ("lg", "xl", "2xl")
# The languages an app's screens may be written in. The renderer writes its own words, such as
# a grid's Search and Filters, and its numbers and dates, in the app's: screen.js has them.
LANGUAGES = ("en", "fr")

# Every element a screen may use, with its own attributes. Any element also takes `GLOBAL`
# and `aria-*`.
ELEMENTS: dict[str, frozenset[str]] = {
    name: frozenset(attributes)
    for name, attributes in {
        # Sections and text
        "div": {"data-chart", "data-grid"},
        "span": {"data-icon"},
        "p": set(),
        "section": set(),
        "article": set(),
        "header": set(),
        "footer": set(),
        "nav": set(),
        "aside": set(),
        "figure": {"data-chart"},
        "figcaption": set(),
        "h1": set(),
        "h2": set(),
        "h3": set(),
        "h4": set(),
        "strong": set(),
        "em": set(),
        "b": set(),
        "i": set(),
        "s": set(),
        "u": set(),
        "small": set(),
        "mark": set(),
        "sub": set(),
        "sup": set(),
        "abbr": set(),
        "code": set(),
        "kbd": set(),
        "pre": set(),
        "blockquote": set(),
        "q": set(),
        "time": {"datetime"},
        "data": {"value", "data-format"},
        "br": set(),
        "hr": set(),
        "wbr": set(),
        # Lists and tables
        "ul": set(),
        "ol": {"start", "reversed"},
        "li": {"value"},
        "dl": set(),
        "dt": set(),
        "dd": set(),
        "table": set(),
        "caption": set(),
        "thead": set(),
        "tbody": set(),
        "tfoot": set(),
        "tr": set(),
        "th": {"colspan", "rowspan", "scope", "abbr"},
        "td": {"colspan", "rowspan"},
        # Forms
        "form": {
            "data-call",
            "data-view",
            "data-args",
            "data-then",
            "data-then-result",
            "novalidate",
        },
        "fieldset": {"disabled"},
        "legend": set(),
        "label": {"for"},
        "input": {
            "type",
            "name",
            "value",
            "placeholder",
            "min",
            "max",
            "step",
            "minlength",
            "maxlength",
            "pattern",
            "required",
            "disabled",
            "readonly",
            "checked",
            "autocomplete",
            "inputmode",
            "size",
        },
        "select": {"name", "required", "disabled", "multiple", "size", "autocomplete"},
        "option": {"value", "selected", "disabled", "label"},
        "optgroup": {"label", "disabled"},
        "textarea": {
            "name",
            "placeholder",
            "rows",
            "minlength",
            "maxlength",
            "required",
            "disabled",
            "readonly",
        },
        "button": {"type", "name", "value", "disabled", "popovertarget"},
        # Disclosure, links and measures
        "details": {"open", "name"},
        "summary": set(),
        "a": {"href", "data-view", "data-args"},
        "progress": {"value", "max"},
        "meter": {"value", "min", "max", "low", "high", "optimum"},
    }.items()
}
GLOBAL = frozenset(
    {"class", "id", "title", "role", "hidden", "lang", "dir", "data-variant", "popover"}
)
# The tones a `data-variant` takes, and a chart's series or a grid's column: the colours that
# mean something, each the same on every screen. They are those of tokens.css, and a grey.
TONES = ("success", "error", "warning", "info", "neutral")
# The elements that have no end tag.
VOID = frozenset({"br", "hr", "input", "wbr"})
# What an `<input type=...>` may be. A file, a password or an image button isn't.
INPUT_TYPES = frozenset(
    {
        "text",
        "number",
        "date",
        "month",
        "week",
        "time",
        "datetime-local",
        "email",
        "tel",
        "url",
        "search",
        "checkbox",
        "radio",
        "hidden",
        "range",
        "color",
    }
)
BUTTON_TYPES = frozenset({"submit", "reset"})
# The addresses a link opens, through the assistant: a web, mail or phone address, never one
# that runs in the page.
LINK_SCHEMES = ("http://", "https://", "mailto:", "tel:")

# How a screen writes its tabs, its link tabs, its numbers side by side and a popover: the
# check's refusals and the hints show them.
TABS = (
    '<div role="tablist"><button role="tab">Products</button><button role="tab">Orders'
    '</button></div><div role="tabpanel">…</div><div role="tabpanel">…</div>'
)
LINK_TABS = '<nav role="tablist"><a role="tab" aria-selected="true" data-view …>November</a>…</nav>'
STATS = (
    '<dl class="stats"><div><dt>Spent</dt><dd><data value="…" data-format="…"></data></dd>'
    "<dd>So far</dd></div>…</dl>"
)
POPOVER = '<button popovertarget="more"> and the element it opens, with popover and id="more"'
# What a dialog or a modal does to a screen, and why a screen takes no file.
_COVERS = "covers a frame that grows with its content: use a popover, a <details> or another view"
_NO_FILES = "a screen takes no files: a person's agent brings data in"

# Why an element a person might reach for isn't on the list.
NOT_ELEMENTS = {
    "script": "a screen runs no JavaScript of its own: Cliquet's renderer handles every form "
    "with data-call and data-view",
    "style": "a screen keeps Cliquet's look: use Cliquet's classes, its layout- classes and "
    "data-variant",
    "link": "a screen loads nothing: everything it needs is in Cliquet's renderer",
    "img": "a screen loads nothing from the network: show text, a badge or a chart",
    "svg": 'a screen draws no SVG of its own: write an icon as <span data-icon="plus"></span>, '
    "or use text, a badge, a status or a chart",
    "iframe": "a screen embeds nothing",
    "canvas": "draw a chart with data-chart: Cliquet's renderer makes the canvas",
    "dialog": f"a dialog {_COVERS}",
    "menu": 'write a <ul class="menu"> of links or buttons',
    "ot-tabs": 'write a role="tablist" of <button role="tab">, then one role="tabpanel" for '
    "each tab: Cliquet's renderer switches them",
    "ot-dropdown": f"write a {POPOVER}",
    "ot-upload": _NO_FILES,
    "template": "write the HTML itself, with Jinja for what repeats",
    "html": "write only what goes inside the screen, without <html>, <head> or <body>",
    "head": "write only what goes inside the screen, without <html>, <head> or <body>",
    "body": "write only what goes inside the screen, without <html>, <head> or <body>",
    "main": "the screen is already the main part of the page: use a div or a section",
    "object": "a screen embeds nothing",
    "embed": "a screen embeds nothing",
    "video": "a screen loads nothing from the network",
    "audio": "a screen loads nothing from the network",
    "datalist": "use a select",
    "output": "show results as text, laid out again by the view",
    "center": "use layout-center",
    "font": "use the class muted, data-variant, <small> and <strong>",
}

# Cliquet's own layout classes, which lay a screen's parts out: they start with `layout-`, which
# no other class does. They say where text goes, never how it looks: `muted` and `data-variant`
# colour it, and HTML has <small> and <strong>.
PREFIX = "layout-"
_GAPS = {"0": "0", "1": ".25rem", "2": ".5rem", "3": ".75rem", "4": "1rem", "6": "1.5rem"}
LAYOUT: dict[str, str] = {
    "layout-stack": "display:flex;flex-direction:column",
    "layout-row": "display:flex;flex-direction:row;flex-wrap:wrap;align-items:center",
    "layout-grid": "display:grid;grid-template-columns:minmax(0,1fr)",
    # Each makes a grid by itself: `layout-cols-2` alone is a grid of two columns.
    "layout-cols-2": "display:grid;grid-template-columns:repeat(2,minmax(0,1fr))",
    "layout-cols-3": "display:grid;grid-template-columns:repeat(3,minmax(0,1fr))",
    "layout-cols-4": "display:grid;grid-template-columns:repeat(4,minmax(0,1fr))",
    "layout-fit": "display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,12rem),1fr))",
    "layout-span-2": "grid-column:span 2/span 2",
    "layout-span-all": "grid-column:1/-1",
    **{f"layout-gap-{name}": f"gap:{size}" for name, size in _GAPS.items()},
    "layout-between": "justify-content:space-between",
    # In a row, its items gather at the end or the middle; in a cell or a line, its text does.
    "layout-center": "justify-content:center;text-align:center",
    "layout-end": "justify-content:flex-end;text-align:end",
    "layout-top": "align-items:flex-start",
    "layout-baseline": "align-items:baseline",
    "layout-bottom": "align-items:flex-end",
    "layout-nowrap": "flex-wrap:nowrap;white-space:nowrap",
    "layout-grow": "flex:1 1 0%;min-width:0",
    "layout-fill": "width:100%",
    # A long part, such as a history, keeps to 20rem and scrolls: the frame grows with its
    # content, so nothing else bounds it. A wide one, such as many steps, scrolls sideways.
    "layout-scroll": "max-height:20rem;overflow-y:auto",
    "layout-scroll-x": "max-width:100%;overflow-x:auto;overscroll-behavior-x:contain",
    "layout-truncate": "min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap",
    # A note a person typed keeps its line breaks.
    "layout-lines": "white-space:pre-line",
}
# The classes that show a part only below the `sm` breakpoint, or only from it, by the width
# where they hide it. They only hide, so a part keeps its own display where it shows: a
# component's, a `layout-` container's or a cell's. So they take no `sm:` or `md:`.
SHOWN_BY_WIDTH = {
    "layout-only-wide": f"width<{BREAKPOINTS['sm']}px",
    "layout-only-narrow": f"width>={BREAKPOINTS['sm']}px",
}
# The space a container leaves between its parts, unless a `layout-gap-N` says otherwise: it
# is given with no specificity, so any `layout-gap-N` wins, an `sm:` or `md:` container's too.
DEFAULT_GAPS = {
    "layout-stack": "1rem",
    "layout-row": ".75rem",
    "layout-grid": "1rem",
    "layout-cols-2": "1rem",
    "layout-cols-3": "1rem",
    "layout-cols-4": "1rem",
    "layout-fit": "1rem",
}

# Every class a screen may use, besides the layout ones: the elements it goes on, or None for
# any, and what it does. Most of a screen needs none: Oat draws its elements as they are, a
# <button>, a <table>, a <label> around its field, role="tablist", a <details>. A test keeps
# this list equal to the classes the fork's stylesheets and cliquet.css style.
_ANY = None
CLASSES: dict[str, tuple[frozenset[str] | None, str]] = {
    name: (None if tags is _ANY else frozenset(tags), what)
    for name, (tags, what) in {
        # Oat's
        "badge": (
            ("span", "a", "strong", "small", "data"),
            "a short label in the accent, or in a tone's soft colours with data-variant",
        ),
        "outline": (
            ("button", "a", "span"),
            "an outlined button or badge: a button other than its form's main one",
        ),
        "ghost": (("button", "a"), "a button with no border or fill, the quietest one"),
        "small": (("button", "a", "table"), "a smaller button, or a table with short rows"),
        "icon": (("button", "a"), "a square button that shows only an icon, with aria-label"),
        "button": (("a",), "a link drawn as a button"),
        "card": (
            ("section", "article", "div", "aside"),
            "a box for one subject, its heading first",
        ),
        "group": (("fieldset", "div"), "a field and its button, or buttons, joined in one row"),
        # Cliquet's
        "muted": (_ANY, "secondary text, such as the line under a heading"),
        "stats": (
            ("dl",),
            "numbers side by side, in one row: a <div> each, holding a <dt>, the number in a "
            "<dd>, and maybe a second <dd> that says more",
        ),
        "list": (("ul", "ol"), "rows read one at a time, each <li> a row of its parts"),
        "steps": (("ol", "ul"), 'the steps of a flow, its current <li> aria-current="step"'),
        "timeline": (("ol", "ul"), "what happened, in order: each <li> a <time> and its text"),
        "menu": (("ul", "ol"), "links or buttons in a column, such as in a popover"),
        "divider": (("div",), "a line across, with words in its middle if it holds some"),
        "status": (("span",), "a dot in a tone, with data-variant, beside the words it means"),
        "indicator": (("span", "div"), "a part with a badge or a status on its top corner"),
    }.items()
}

# What a class of daisyUI's, which screens were drawn with, is now: each a sentence or two. A
# screen still refuses the components that can't work in a frame, for the same reasons.
_MAIN = "Leave it out: a <button> is in the accent already, as a form's main button."
_FIELD = (
    "Leave it out: a field is drawn as it is. Put it in a <label> with its words, as "
    '<label>Receipt <input name="receipt"></label>.'
)
_TABS = (
    f'Leave it out: role="tablist" draws the tabs. Write {TABS}, or link tabs, {LINK_TABS}, to '
    "lay the view out again."
)
_STAT = f"Write {STATS}: a <div> per number."
_SOFT = 'Write data-variant="neutral" for a grey one, or a tone, such as data-variant="success".'
_ALERT = (
    'Write <div role="status"> for a message, or role="alert" for a problem, with '
    'data-variant="info", "success", "warning" or "error".'
)
_POPOVER = f'Write a {POPOVER}, such as <ul class="menu" popover id="more">.'
_NO_STATE = "Leave it out: the renderer shows that a call works, on its button."
_SIZE = "Leave it out: it has one size."
_TOAST = (
    "A toast is fixed to the corner of a page, out of sight: a refusal shows in its form by itself."
)
_SIDE = "A sidebar or a drawer lays out a whole page: a screen is one part of a conversation."
_FILE = f"{_NO_FILES.capitalize()}."
_PAGE = (
    "It lays out a page, and a screen is one part of a conversation: use a <header>, a card "
    "or a list."
)
_IMAGE = "A screen shows no image: show text, a badge or a chart."
_MODAL = f"A modal {_COVERS}."
_DOCK = "A dock is fixed to the bottom of a page: give each job its own view instead."
_MOCKUP = "A mockup draws a device or a browser: show the data itself."
_RATING = "Show the number, or a badge."
_SWAP = "Show one or the other with {% if %}."
_LABEL = "Write a <label> around the field and its words."
_SWITCH = 'Write <input type="checkbox" role="switch">.'
_LINK = "Leave it out: an <a> is a link already."
_DETAILS = "Write a <details> with its <summary>."
_DATE = 'Use an <input type="date">.'
# The tones a daisyUI class wrote in its name.
_NAMED_TONES = ("success", "warning", "error", "info")
_DAISYUI: dict[str, str] = {
    "btn": "Leave it out: a <button> is a button already. A link drawn as one is "
    '<a class="button">.',
    "btn-primary": _MAIN,
    "btn-outline": "Use outline.",
    "btn-dash": "Use outline.",
    "btn-soft": "Use outline.",
    "btn-ghost": "Use ghost.",
    "btn-link": "Use ghost, or write a link, <a data-view>.",
    "btn-sm": "Use small.",
    "btn-xs": "Use small.",
    "btn-md": _SIZE,
    "btn-lg": _SIZE,
    "btn-xl": _SIZE,
    "btn-square": "Use icon, with aria-label.",
    "btn-circle": "Use icon, with aria-label.",
    "btn-block": "Use layout-fill.",
    "btn-wide": "Use layout-fill.",
    "btn-active": 'Write aria-pressed="true", or make it a tab.',
    "btn-disabled": "Write the disabled attribute.",
    "btn-neutral": 'Use data-variant="neutral".',
    **{
        f"{part}-{tone}": f'Use data-variant="{tone}".'
        for part in ("btn", "badge", "alert")
        for tone in _NAMED_TONES
    },
    "btn-secondary": "Use outline: a form has one main button, in the accent.",
    "btn-accent": _MAIN,
    "join": 'Use group, on a <fieldset> or a <div>: <fieldset class="group"><input …>'
    "<button>Search</button></fieldset>.",
    "join-vertical": "Leave it out: a group is one row.",
    "card-body": "Leave it out: a card has its own padding. Put its content straight in it.",
    "card-title": "Write a heading, such as <h3>, first in the card.",
    "card-border": "Leave it out: a card has its border.",
    "card-dash": "Leave it out: a card has its border.",
    "card-actions": 'Write <div class="layout-row layout-end"> for its buttons.',
    "card-side": "Use layout-cols-2 inside the card.",
    "card-compact": _SIZE,
    "card-sm": _SIZE,
    "card-xs": _SIZE,
    "stat": _STAT,
    "stat-title": f"Write a <dt>. {_STAT}",
    "stat-value": f"Write the number in the first <dd>. {_STAT}",
    "stat-desc": f"Write a second <dd>. {_STAT}",
    "stat-figure": "Put an icon in the <dt>, before its words.",
    "stat-actions": "Put the form after the stats.",
    "stats-vertical": "Leave it out: stats keep to one row, on a phone too.",
    "stats-horizontal": "Leave it out: stats keep to one row, on a phone too.",
    "list-row": "Leave it out: each <li> of a list is a row.",
    "list-col-grow": "Use layout-grow.",
    "list-col-wrap": "Put that part after the list's row, or in a <small> under its name.",
    "table": "Leave it out: a <table> is drawn as it is.",
    "table-zebra": "Leave it out: a table draws a line between its rows.",
    "table-xs": "Use small.",
    "table-sm": "Use small.",
    "table-md": _SIZE,
    "table-lg": _SIZE,
    "table-pin-rows": "Leave it out: a table in a layout-scroll keeps its header in sight.",
    "table-pin-cols": "Leave it out: a table in a layout-scroll-x keeps its first column in sight.",
    "tabs": _TABS,
    "tab": 'Write role="tab" on a <button>, or on an <a> with data-view, straight in an '
    'element with role="tablist".',
    "tab-active": 'Write aria-selected="true".',
    "tab-disabled": "Write the disabled attribute.",
    "tab-content": 'Write role="tabpanel", one after the tablist for each of its tabs.',
    "badge-xs": _SIZE,
    "badge-sm": _SIZE,
    "badge-md": _SIZE,
    "badge-lg": _SIZE,
    "badge-soft": _SOFT,
    "badge-ghost": _SOFT,
    "badge-neutral": _SOFT,
    "badge-outline": "Use outline.",
    "badge-dash": "Use outline.",
    "badge-primary": "Leave it out: a badge is in the accent already.",
    "badge-secondary": _SOFT,
    "badge-accent": "Leave it out: a badge is in the accent already.",
    "alert": _ALERT,
    "alert-soft": "Leave it out: an alert is soft already.",
    "alert-outline": "Leave it out: an alert is soft already.",
    "alert-dash": "Leave it out: an alert is soft already.",
    "alert-vertical": "Leave it out.",
    "alert-horizontal": "Leave it out.",
    "fieldset": "Leave it out: a <fieldset> with its <legend> groups choices, such as radios. "
    'A field is named by its <label>: <label>Receipt <input name="receipt"></label>.',
    "fieldset-legend": "Write a <label> around the field and its words, or <label for> "
    "with the field's id.",
    "fieldset-label": 'Write <small class="muted"> under the field.',
    "label": _LABEL,
    "floating-label": _LABEL,
    "validator": "Leave it out: required, min and max are checked before a form is sent.",
    "validator-hint": 'Write <small class="muted"> under the field.',
    "input": _FIELD,
    "select": _FIELD,
    "textarea": _FIELD,
    "checkbox": _FIELD,
    "radio": _FIELD,
    "range": _FIELD,
    "toggle": _SWITCH,
    "link": _LINK,
    "link-primary": "Leave it out: an <a> is a link in the accent already.",
    "loading": _NO_STATE,
    "skeleton": _NO_STATE,
    "progress": "Leave it out: a <progress> is drawn as it is, in a tone with data-variant.",
    "step": "Leave it out: each <li> of the steps is one.",
    "step-primary": 'Write aria-current="step" on the step the flow is at: the steps before it '
    "read as done.",
    "steps-horizontal": "Leave it out: steps are a row.",
    "steps-vertical": 'Write a <ol class="timeline">.',
    "timeline-start": "Write the <time> first in its <li>.",
    "timeline-middle": "Leave it out: each <li> has its dot.",
    "timeline-end": "Write the text after the <time> in its <li>.",
    "timeline-box": "Leave it out.",
    "timeline-vertical": "Leave it out: a timeline is a column.",
    "timeline-compact": "Leave it out: a timeline is a column.",
    "timeline-horizontal": "Leave it out: a timeline is a column.",
    "menu-title": "Write <li><strong>…</strong></li>.",
    "menu-horizontal": "Use tabs, or a layout-row of links.",
    "menu-vertical": "Leave it out: a menu is a column.",
    "dropdown": _POPOVER,
    "collapse": _DETAILS,
    "collapse-title": "Write a <summary>, first in its <details>.",
    "collapse-content": "Leave it out: what follows the <summary> shows when it opens.",
    "collapse-arrow": "Leave it out: a <details> shows its arrow.",
    "collapse-plus": "Leave it out: a <details> shows its arrow.",
    "tooltip": "Write title, or the words beside it: a tooltip opens only on hover, so never "
    "on a phone.",
    "kbd": "Leave it out: a <kbd> is drawn as it is.",
    "breadcrumbs": "Write a <nav> of links in a layout-row.",
    "text-base-content": "Leave it out: text is in the text's colour already.",
    "text-primary": "Write <strong>, or a badge, to set a word apart.",
    "text-neutral": "Use muted.",
    **{f"text-{tone}": f'Write data-variant="{tone}" on the element.' for tone in _NAMED_TONES},
    "toast": _TOAST,
    "drawer": _SIDE,
    "sidebar": _SIDE,
    "file-input": _FILE,
    "upload": _FILE,
    "modal": _MODAL,
    "dock": _DOCK,
    "fab": "A floating button is fixed to a page: put the button in its form.",
    "theme-controller": "A screen follows the person's light or dark: the accent is set on "
    "App(..., accent=...).",
    "mockup": _MOCKUP,
    "countdown": "Show the number as text.",
    "radial-progress": "Use a <progress>.",
    "calendar": _DATE,
    "cally": _DATE,
    "pika": _DATE,
    "react-day-picker": _DATE,
    "navbar": _PAGE,
    "footer": _PAGE,
    "hero": _PAGE,
    "carousel": _PAGE,
    "chat": _PAGE,
    "rating": _RATING,
    "swap": _SWAP,
    "stack": "Use layout-stack.",
    "filter": "Use a <select>, or link tabs.",
    "avatar": _IMAGE,
    "mask": _IMAGE,
    "diff": _IMAGE,
    "hover-3d": _IMAGE,
    "hover-gallery": _IMAGE,
    "image-full": _IMAGE,
    "skeleton-text": _NO_STATE,
}
# The rest of each daisyUI component's classes, by how they start: the first that matches.
_DAISYUI_STARTS = [
    ("btn-", "A <button> has outline, ghost, small and icon, and a tone with data-variant."),
    ("badge-", f"A badge has outline. {_SOFT}"),
    ("alert-", _ALERT),
    ("card-", "Leave it out: a card is one box, its heading first."),
    ("stat-", _STAT),
    ("stats-", _STAT),
    (
        "list-",
        "Leave it out: each <li> of a list is a row. Use layout-grow for its part that "
        "takes the room.",
    ),
    ("table-", "Leave it out, or use small for a table with short rows."),
    ("tabs-", _TABS),
    ("tab-", _TABS),
    ("input-", _FIELD),
    ("select-", _FIELD),
    ("textarea-", _FIELD),
    ("checkbox-", _FIELD),
    ("radio-", _FIELD),
    ("range-", _FIELD),
    ("toggle-", _SWITCH),
    ("file-input-", _FILE),
    ("fieldset-", _LABEL),
    ("label-", _LABEL),
    ("link-", _LINK),
    ("loading-", _NO_STATE),
    ("progress-", "Leave it out: a <progress> takes a tone with data-variant."),
    ("step-", 'Write aria-current="step" on the step the flow is at.'),
    ("timeline-", "Leave it out: each <li> of a timeline is a <time> and its text."),
    ("divider-", "Leave it out: a divider is a line across."),
    ("menu-", "Leave it out: a menu is a column of links or buttons."),
    ("dropdown-", _POPOVER),
    ("collapse-", _DETAILS),
    ("tooltip-", "Write title, or the words beside it."),
    ("kbd-", _SIZE),
    ("status-", "Use status, with data-variant for its tone."),
    ("indicator-", "Leave it out: a badge in an indicator sits on its top corner."),
    ("join-", "Leave it out: a group joins its parts."),
    ("toast-", _TOAST),
    ("drawer-", _SIDE),
    ("modal-", _MODAL),
    ("dock-", _DOCK),
    ("navbar-", _PAGE),
    ("footer-", _PAGE),
    ("hero-", _PAGE),
    ("carousel-", _PAGE),
    ("chat-", _PAGE),
    ("rating-", _RATING),
    ("swap-", _SWAP),
    ("mask-", _IMAGE),
    ("avatar-", _IMAGE),
    ("mockup-", _MOCKUP),
    ("text-base-content/", "Use muted."),
    ("text-primary-content", "Leave it out: text on the accent takes its colour already."),
    (
        "bg-",
        "A screen colours by its components, such as a card, a badge or an alert, and by "
        "data-variant.",
    ),
    ("border-", "A card, a table and a field draw their own borders."),
]

# What a Tailwind utility an agent reaches for is, here.
_MUTED = "muted"
_OWN_DISPLAY = (
    f"nothing: a part keeps its own display. To show it only from {BREAKPOINTS['sm']} pixels "
    "wide, use layout-only-wide"
)
_OWN_WIDTH = "a layout-row around it, so that it keeps its own width"
_PRE = "<pre>, which keeps every space, or layout-lines, which keeps the line breaks only"
_TAILWIND = {
    "flex": "layout-row (a row) or layout-stack (a column)",
    "flex-row": "layout-row",
    "flex-col": "layout-stack",
    "flex-wrap": "layout-row, which wraps already",
    "grid": "layout-grid",
    "grid-cols-1": "layout-stack",
    "inline-flex": "layout-row",
    "items-center": "layout-row, which centres its items already",
    "items-start": "layout-top",
    "items-baseline": "layout-baseline",
    "items-end": "layout-bottom",
    "justify-between": "layout-between",
    "justify-end": "layout-end",
    "justify-center": "layout-center",
    "flex-1": "layout-grow",
    "grow": "layout-grow",
    "w-full": "layout-fill",
    "text-right": "layout-end, which aligns a cell's text to the end",
    "text-end": "layout-end, which aligns a cell's text to the end",
    "text-center": "layout-center",
    "tabular-nums": "nothing: a table's figures line up already",
    "whitespace-nowrap": "layout-nowrap",
    "font-bold": "<strong>",
    "font-semibold": "<strong>",
    "font-medium": "<strong>",
    "text-sm": "<small>",
    "text-xs": "<small>",
    "text-lg": "a heading such as <h3>",
    "text-xl": "a heading such as <h2>",
    "text-2xl": "a heading such as <h2>",
    "text-3xl": 'the number of a <dl class="stats">',
    "opacity-70": _MUTED,
    "opacity-60": _MUTED,
    "text-gray-500": _MUTED,
    "text-muted": _MUTED,
    "text-muted-foreground": _MUTED,
    "hidden": "the hidden attribute, or layout-only-wide or layout-only-narrow to hide it on a "
    f"phone or from {BREAKPOINTS['sm']} pixels wide",
    "block": _OWN_DISPLAY,
    "inline": _OWN_DISPLAY,
    "inline-block": _OWN_DISPLAY,
    "table-cell": _OWN_DISPLAY,
    "truncate": "layout-truncate",
    "text-ellipsis": "layout-truncate",
    "whitespace-pre-line": "layout-lines",
    "whitespace-pre-wrap": _PRE,
    "whitespace-pre": _PRE,
    "w-fit": _OWN_WIDTH,
    "self-start": _OWN_WIDTH,
    "self-end": "a layout-row layout-end around it",
    "self-center": "a layout-row layout-center around it",
    "sticky": "a layout-scroll, which keeps a table's header in sight",
    "break-words": "nothing: a long word wraps already",
    "break-all": "nothing: a long word wraps already",
    "sr-only": "!Name it with aria-label instead: a screen reader reads that, and nobody sees it.",
}
_TAILWIND_PATTERNS = [
    (re.compile(r"^gap-([0-9]{1,3})$"), "layout-gap-{0}"),
    (re.compile(r"^grid-cols-([0-9]{1,3})$"), "layout-cols-{0}"),
    (re.compile(r"^space-y-([0-9]{1,3})$"), "layout-stack layout-gap-{0}"),
    (re.compile(r"^space-x-([0-9]{1,3})$"), "layout-row layout-gap-{0}"),
    (re.compile(r"^col-span-(\d+)$"), "layout-span-2, or layout-span-all"),
    (
        re.compile(r"^-?(m|p)[xytrbl]?-"),
        "!A screen has no margins or padding: space its parts with layout-stack, layout-row or "
        "layout-grid, and layout-gap-N.",
    ),
    (re.compile(r"^overflow-x-(auto|scroll)$"), "layout-scroll-x, which scrolls sideways"),
    (
        re.compile(r"^overflow-(y-)?(auto|scroll)$"),
        "layout-scroll, which keeps a part to 20rem and scrolls it",
    ),
    (
        re.compile(r"^overflow-"),
        "!A part shows all of its content: leave the class out, or use layout-truncate to cut a "
        "line of text short.",
    ),
    (
        re.compile(r"^(h|min-h|max-h)-"),
        "!A part is as tall as its content: leave the height out, or use layout-scroll to keep "
        "a long one to 20rem and scroll it.",
    ),
    (
        re.compile(r"^(w|min-w|max-w|size)-"),
        "!A part takes the width of its column: leave the size out, or use layout-fill for the "
        "whole width.",
    ),
    (
        re.compile(r"^(shadow|rounded|ring|outline)"),
        "!Cliquet's components have their own borders and shadows, such as a card.",
    ),
    (re.compile(r"^line-clamp-"), "layout-truncate, which keeps the text to one line"),
    (re.compile(r"^(uppercase|lowercase|capitalize)$"), "!Write the text as it should read."),
    (re.compile(r"^order-"), "!Write the parts in the order a phone shows them."),
    (
        re.compile(r"^(absolute|relative|fixed|inset-|top-|bottom-|left-|right-|z-)"),
        "!A screen places nothing by position: lay its parts out with layout-stack, layout-row "
        "or a grid.",
    ),
    (re.compile(r"^divide-"), "!A list and a table draw a line between their rows."),
]


def renderer_file(name: str) -> str:
    """A file of the renderer's, such as `screen.js` or `oat/card.css`, as text."""
    return (files("cliquet") / "renderer" / name).read_text()


@cache
def oat_css() -> str:
    """Cliquet's fork of Oat, its files in order, as the renderer draws with it."""
    return "\n".join(renderer_file(f"oat/{name}.css") for name in OAT_FILES)


@cache
def classes() -> frozenset[str]:
    """Every class a screen may use."""
    cliquet = set(LAYOUT) | set(SHOWN_BY_WIDTH)
    cliquet |= {f"{size}:{name}" for size in BREAKPOINTS for name in LAYOUT}
    return frozenset(CLASSES) | cliquet


@cache
def _sorted_classes() -> tuple[str, ...]:
    return tuple(sorted(classes()))


def closest(name: str, choices: Iterable[str], n: int = 1) -> list[str]:
    """The `n` choices spelt most like `name`, closest first, among those spelt much like
    it: the "did you mean" of an unknown class or icon."""
    return difflib.get_close_matches(name, list(choices), n=n, cutoff=0.75)


def _daisyui(name: str) -> str | None:
    """What to write instead of a class of daisyUI's, which screens were drawn with, if it is
    one."""
    if name in _DAISYUI:
        return _DAISYUI[name]
    if name in _TAILWIND:  # such as table-cell, which starts as daisyUI's table- classes do
        return None
    return next((use for start, use in _DAISYUI_STARTS if name.startswith(start)), None)


def _nearest(numbered: re.Match[str]) -> str:
    """The layout class whose number is the nearest to this one's, such as layout-gap-4 for
    layout-gap-5: only some exist."""
    start, number = numbered[1], int(numbered[2])
    numbers = [int(name.removeprefix(start)) for name in LAYOUT if name.startswith(start)]
    return f"{start}{min(numbers, key=lambda one: abs(one - number))}"


def _tailwind(name: str) -> str | None:
    """What to write instead of a Tailwind utility, if it is one: a sentence."""
    use = _TAILWIND.get(name)
    if use is None:
        use = next(
            (
                re.sub(r"(layout-(?:gap|cols)-)([0-9]+)", _nearest, use.format(*found.groups()))
                for pattern, use in _TAILWIND_PATTERNS
                if (found := pattern.match(name))
            ),
            None,
        )
    if use is None:
        return None
    return use[1:] if use.startswith("!") else f"Use {use}."


def class_problem(name: str, *, hint: bool = True) -> str | None:
    """Why a class can't be used on a screen, with what to write instead, or None. Without
    `hint`, an unknown class gets no "did you mean", which costs a search of every class."""
    if name in classes():
        return None
    prefix, _, bare = name.rpartition(":")
    if prefix in NEVER_REACHED:
        return (
            f"class {name!r} never applies: a screen is at most about 700 pixels wide. Use sm: "
            f"(from {BREAKPOINTS['sm']}px) or md: (from {BREAKPOINTS['md']}px)."
        )
    if prefix and prefix not in BREAKPOINTS:
        return (
            f"class {name!r}: a class takes no {prefix}: variant here. Only sm: and md: exist, "
            "on the layout- classes."
        )
    if prefix and bare in classes():
        return f"class {name!r}: {bare} has no {prefix}: variant. Write {bare} alone."
    daisyui = _daisyui(bare)
    if daisyui is not None:
        return f"class {name!r} is daisyUI's, which screens don't use. {daisyui}"
    tailwind = _tailwind(bare)
    if tailwind is not None:
        return f"class {name!r} is Tailwind's, which a screen doesn't have. {tailwind}"
    close = closest(name, _sorted_classes()) if hint else []
    suggestion = f" Did you mean {close[0]!r}?" if close else ""
    return (
        f"class {name!r} isn't one of Cliquet's.{suggestion} A screen uses Cliquet's few "
        "classes and its layout- classes: builder.find_classes(text) lists them."
    )


def class_place_problem(name: str, tag: str) -> str | None:
    """Why a class can't go on this element, or None."""
    tags = CLASSES.get(name, (None, ""))[0]
    if tags is None or tag in tags:
        return None
    where = " or ".join(f"<{one}>" for one in sorted(tags))
    return f'<{tag} class="{name}">: {name} goes on {where}, as {CLASSES[name][1]}.'


def element_problem(tag: str) -> str | None:
    """Why an element can't be used on a screen, or None."""
    if tag in ELEMENTS:
        return None
    why = NOT_ELEMENTS.get(tag)
    if why is not None:
        return f"<{tag}> isn't allowed: {why}."
    return f"<{tag}> isn't an element a screen may use."


def allows(tag: str, attribute: str) -> bool:
    """Whether the element `tag` may carry `attribute`."""
    return (
        attribute in GLOBAL
        or attribute in ELEMENTS.get(tag, frozenset())
        or re.fullmatch(r"aria-[a-z]+", attribute) is not None
    )


# A cut-short table cell takes the room its row leaves, instead of growing to its text.
_CUT_CELL = "width:100%;max-width:0"


def _layout_rules(prefix: str) -> list[str]:
    """The layout classes' rules, each class's name after `prefix`, such as `sm\\:`."""
    rules = [f":where(.{prefix}{name}){{gap:{gap}}}" for name, gap in DEFAULT_GAPS.items()]
    rules += [f".{prefix}{name}{{{body}}}" for name, body in LAYOUT.items()]
    spaced = ",".join(f".{prefix}{name}" for name in DEFAULT_GAPS)
    rules.append(f":is({spaced})>.s-problem{{margin-top:0}}")
    rules.append(f":is(td,th).{prefix}layout-truncate{{{_CUT_CELL}}}")
    return rules


@cache
def layout_css() -> str:
    """Cliquet's layout classes as CSS, with their `sm:` and `md:` variants.

    A refusal the renderer shows in a form (`.s-problem`) keeps its distance from the form's
    fields by a margin, except in a container that spaces its parts already. A table cell
    grows to its text, so a cut-short cell takes the room its row leaves instead.
    """
    rules = _layout_rules("")
    rules += [
        f"@media ({width}){{.{name}{{display:none!important}}}}"
        for name, width in SHOWN_BY_WIDTH.items()
    ]
    rules += [
        f"@media (width>={width}px){{{''.join(_layout_rules(f'{size}\\:'))}}}"
        for size, width in BREAKPOINTS.items()
    ]
    return "\n".join(rules)


def for_renderer() -> dict[str, Any]:
    """The list the renderer page builds from, as JSON."""
    return {
        "elements": {name: sorted(attributes) for name, attributes in ELEMENTS.items()},
        "global": sorted(GLOBAL),
        "void": sorted(VOID),
        "input_types": sorted(INPUT_TYPES),
        "button_types": sorted(BUTTON_TYPES),
        "link_schemes": list(LINK_SCHEMES),
    }
