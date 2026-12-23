"""One edit of a draft's file: the exact text, or the range of lines, it replaces."""

from dataclasses import dataclass
from typing import Any, NamedTuple

from cliquet.errors import shortened

from .errors import BuilderError

# Why an edit without `new` is refused.
NO_NEW = (
    "`new` wasn't given. Give the text that replaces `old` or the lines, or an empty `new` to "
    "remove them."
)


class LineRange(NamedTuple):
    """Lines `first` to `last` of a file, counted from 1, with the text read on those two.

    The text guards the edit: a range read before another edit moved the lines no longer
    reads the same, so it is refused rather than applied to the wrong lines.
    """

    first: int
    last: int
    first_text: str
    last_text: str


@dataclass(frozen=True)
class Edit:
    """One edit of a draft's file, as `builder.edit_file` takes it: the exact text `old`, every
    one with `replace_all`, or lines `first_line` to `last_line`, given with their whole text,
    replaced by `new`, refused when left out, before anything is read or written. With `size`,
    the file's size as it was read, an edit of a file changed since is refused."""

    path: str
    old: str = ""
    new: str | None = None
    replace_all: bool = False
    first_line: int | None = None
    last_line: int | None = None
    first_text: str | None = None
    last_text: str | None = None
    size: int | None = None

    def __post_init__(self) -> None:
        if self.new is None:
            raise BuilderError(NO_NEW)

    def lines(self) -> LineRange | None:
        """The range of lines it replaces, or None when it replaces `old`: refused when only
        some of the range's four are given, or both are."""
        given = (self.first_line, self.last_line, self.first_text, self.last_text)
        if all(one is None for one in given):
            if not self.old:
                raise BuilderError(
                    "`old` can't be empty: give the text to replace, or a range of lines."
                )
            return None
        if any(one is None for one in given):
            raise BuilderError(
                "A range of lines takes first_line, last_line, first_text and last_text: the "
                "whole text of its first and last lines, as builder.read_file returned them."
            )
        if self.old or self.replace_all:
            raise BuilderError(
                "Give either `old` or a range of lines, not both. replace_all is for `old` only."
            )
        first, last, first_text, last_text = given
        assert isinstance(first, int) and isinstance(last, int)
        assert isinstance(first_text, str) and isinstance(last_text, str)
        return LineRange(first, last, first_text, last_text)

    def made(self, text: str, lines: LineRange | None) -> tuple[str, dict[str, Any]]:
        """The file's `text` once edited, and what the edit did. `lines` is the range it
        replaces, as `lines` gave it."""
        assert self.new is not None  # refused when the edit was made
        if lines is None:
            return _replace_text(text, self.path, self.old, self.new, self.replace_all)
        return _replace_lines(text, self.path, lines, self.new)


def _replace_text(
    text: str, path: str, old: str, new: str, replace_all: bool
) -> tuple[str, dict[str, Any]]:
    """The text with `old` replaced by `new`, once or everywhere, and how many were replaced."""
    count = text.count(old)
    if count == 0:
        raise BuilderError(
            f"{old!r} was not found in {path}. Read the file again with builder.read_file(path)."
        )
    if count > 1 and not replace_all:
        raise BuilderError(
            f"{old!r} appears {count} times in {path}. Give more of the text around it, "
            "or pass replace_all."
        )
    changed = text.replace(old, new) if replace_all else text.replace(old, new, 1)
    return changed, {"replaced": count if replace_all else 1}


def _replace_lines(text: str, path: str, lines: LineRange, new: str) -> tuple[str, dict[str, Any]]:
    """The text with the range of lines replaced by `new`, and how many lines it has now.

    Lines end at "\\n" only, and keep it, as `builder.read_file` counts them. When the range's
    last line ends with "\\n", so does `new`, so that it doesn't run into the line after it.
    """
    if not 1 <= lines.first <= lines.last:
        raise BuilderError("first_line is counted from 1, and last_line is at least first_line.")
    rows = _split_lines(text)
    if lines.last > len(rows):
        raise BuilderError(
            f"{path} has {len(rows):,} lines, so it has no line {lines.last:,}. "
            "Read the lines again with builder.read_file(path)."
        )
    for number, given in ((lines.first, lines.first_text), (lines.last, lines.last_text)):
        found = rows[number - 1].removesuffix("\n")
        if given.removesuffix("\n") != found:
            raise BuilderError(
                f"Line {number:,} of {path} reads {shortened(found, 200)!r}, not "
                f"{shortened(given, 200)!r}. Read the lines again with builder.read_file(path), "
                "then give each line's whole text."
            )
    if new and rows[lines.last - 1].endswith("\n") and not new.endswith("\n"):
        new += "\n"
    rows[lines.first - 1 : lines.last] = [new]
    changed = "".join(rows)
    return changed, {"removed": lines.last - lines.first + 1, "lines": len(_split_lines(changed))}


def _split_lines(text: str) -> list[str]:
    """The text's lines, each with its "\\n" but the last, which may have none."""
    rows = text.split("\n")
    return [row + "\n" for row in rows[:-1]] + ([rows[-1]] if rows[-1] else [])
