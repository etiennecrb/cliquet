"""Screens: what a view returns, how it is laid out, and how it is checked.

A view returns a `Screen`: an HTML template written with Jinja against Cliquet's vocabulary,
its values, and the arguments that draw it again. The worker renders it with Cliquet's own
Jinja environment, where every value is escaped, and parses the HTML into a tree: lists of
`[tag, {attributes}, ...children]` and strings. The browser builds that tree element by
element and never parses HTML. `check` holds the tree to the vocabulary and to the caller's
role: the worker runs it, and the runtime runs it again on what the sandbox answered, which
it doesn't trust. See the builder's views guide and the Screens principles in ARCHITECTURE.md.
"""

from .layout import FORMAT, finish, lay_out
from .rules import check
from .template import Screen, template_problems
from .tree import MAX_DEPTH, MAX_NODES, parse, text

__all__ = [
    "FORMAT",
    "MAX_DEPTH",
    "MAX_NODES",
    "Screen",
    "check",
    "finish",
    "lay_out",
    "parse",
    "template_problems",
    "text",
]
