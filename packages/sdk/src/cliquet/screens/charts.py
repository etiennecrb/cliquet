"""Cliquet's chart format: what a `data-chart` may hold."""

import json
import re
from typing import Any

from cliquet import vocabulary

from .formats import format_problem, is_iso_date, is_number, json_object, label_kind

_BARS = ("bar", "stacked-bar")
_CHART_KINDS = frozenset({*_BARS, "line", "area", "donut", "scatter"})
# A month or a weekday label: a whole number, which may keep a leading zero, as 03 for March.
_LABEL_NUMBER = re.compile(r"[0-9]{1,2}")
_CHART_KEYS = frozenset({"kind", "labels", "series", "format", "title", "x", "y", "y1", "y2"})
_SERIES_KEYS = frozenset({"name", "values", "tone", "kind", "axis", "format"})
_SCATTER_SERIES_KEYS = frozenset({"name", "points", "tone"})
# What a series of a chart with labels is, as the check says when one isn't.
_SERIES_SHAPE = (
    'each series of a chart is {"name": "Food", "values": [...]}, and a "tone" when its colour '
    'means something. A line over bars also takes "kind": "line", and "axis": "y2" to draw it '
    "against a second axis."
)


def chart_problem(value: str) -> str | None:
    """What is wrong with a chart's `data-chart`, by Cliquet's chart format, or None."""
    chart, wrong = json_object(value, "data-chart")
    if chart is None:
        return wrong
    unknown = sorted(set(chart) - _CHART_KEYS)
    if unknown:
        return (
            "a chart takes kind, labels, series, format, title, x, y (or y1) and y2, not "
            f"{', '.join(unknown)}."
        )
    kind = chart.get("kind")
    if not isinstance(kind, str) or kind not in _CHART_KINDS:
        return f"a chart's kind is one of {', '.join(sorted(_CHART_KINDS))}, not {kind!r}."
    if "format" in chart and (wrong := _top_format_problem(chart["format"], kind)):
        return wrong
    if chart.get("y") is not None and chart.get("y1") is not None:
        return "the chart has both y and y1, which are the same axis: give one."
    for key in ("x", "y", "y1", "y2"):
        if wrong := _axis_problem(chart.get(key), key, kind):
            return wrong
    wrong = _scatter_problem(chart) if kind == "scatter" else _series_problem(chart, kind)
    if wrong:
        return wrong
    title = chart.get("title")
    if title is not None and not isinstance(title, str):
        return "a chart's title is text."
    return None


def _top_format_problem(form: object, kind: str) -> str | None:
    """What is wrong with a format at the top of a chart, which only a donut takes, or None."""
    if kind == "donut":
        return format_problem(form, "the donut")
    shown = json.dumps(form)
    if label_kind(form):
        # A label's format belongs to a chart's x axis, which holds its labels, and a scatter
        # has none.
        if kind == "scatter":
            return (
                f"the chart has the format {shown} at the top, which a scatter doesn't take: "
                "a scatter's points are numbers, so give its axes a number format."
            )
        axes = f'"x": {{"format": {shown}}}'
    else:
        axes = f'"y": {{"format": {shown}}}'
        if kind == "scatter":
            axes += f' or "x": {{"format": {shown}}}'
    return (
        "the chart has a format at the top, which only a donut takes: give it to the axis it "
        f"describes, as {axes}."
    )


def _series_problem(chart: dict[str, Any], kind: str) -> str | None:
    """What is wrong with the labels and series of a chart other than a scatter, or None."""
    labels = chart.get("labels")
    if not isinstance(labels, list) or not all(isinstance(one, str) for one in labels):
        return 'a chart\'s labels are a list of text, such as ["Jun", "Jul"].'
    if not labels or len(labels) > 400:
        return "a chart has from 1 to 400 labels."
    if wrong := _chart_labels_problem(labels, chart.get("x")):
        return wrong
    series, wrong = _series_of(chart, "chart", '{"name": ..., "values": [...]}')
    if series is None:
        return wrong
    names: set[str] = set()
    tones: set[str] = set()
    for one in series:
        if not isinstance(one, dict):
            return _SERIES_SHAPE
        if wrong := _one_series_problem(one, kind, names, tones):
            return wrong
        if not {"name", "values"} <= set(one) <= _SERIES_KEYS:
            return _SERIES_SHAPE
        wrong = (
            _values_problem(one, len(labels))
            or _line_problem(one, kind)
            or _series_axis_problem(one, kind)
        )
        if wrong:
            return wrong
    if kind == "donut" and len(series) != 1:
        return "a donut has one series: its labels are the slices."
    return _second_axis_problem(chart, series)


def _values_problem(series: dict[str, Any], count: int) -> str | None:
    """What is wrong with the values of a series, for a chart of `count` labels, or None."""
    name, values = series["name"], series["values"]
    if not isinstance(values, list) or len(values) != count:
        has = len(values) if isinstance(values, list) else "no"
        return (
            f"the series {name!r} has {has} values for {count} labels: give one value per label, "
            "0 where there is none."
        )
    if not all(value is None or is_number(value) for value in values):
        return f"the series {name!r} has a value that isn't a finite number."
    return None


def _line_problem(series: dict[str, Any], kind: str) -> str | None:
    """What is wrong with a series' kind, which draws it as a line over the bars of a chart of
    this `kind`, or None."""
    name, own = series["name"], series.get("kind")
    if own is None:
        return None
    if own != "line":
        return f"the series {name!r} has the kind {own!r}: a series' kind is line."
    if kind == "line":
        return f"the series {name!r} is a line already, in a line chart: leave its kind out."
    if kind not in _BARS:
        return (
            f"the series {name!r} has a kind, which only a bar chart's series take: to draw bars "
            'with a line, make the chart a bar chart and give the line "kind": "line".'
        )
    return None


def _series_axis_problem(series: dict[str, Any], kind: str) -> str | None:
    """What is wrong with the axis a series is drawn against, in a chart of this `kind`, or
    None: y, or y2 for a line."""
    # An axis of None is no axis, as a tone of None is no tone.
    name, axis = series["name"], "y" if series.get("axis") is None else series["axis"]
    if axis not in ("y", "y1", "y2"):
        return (
            f'the series {name!r} has the axis {axis!r}: give "y2" to draw it against the second '
            "axis, or leave its axis out."
        )
    if axis == "y2" and "line" not in (kind, series.get("kind")):
        fix = "leave its axis out"
        if kind in _BARS:
            fix = f'give it "kind": "line", or {fix}'
        return f"the series {name!r} is on y2, a second axis that only a line takes: {fix}."
    return None


def _second_axis_problem(chart: dict[str, Any], series: list[dict[str, Any]]) -> str | None:
    """What is wrong with how the series of a chart share its two axes, or None."""
    on_y2 = sum(one.get("axis") == "y2" for one in series)
    if on_y2 == len(series):
        return "every series of the chart is on y2: leave their axis out to draw them on y."
    if chart.get("y2") is not None and not on_y2:
        return (
            'the chart has a y2 axis and no series on it: give a line "axis": "y2", or leave '
            "y2 out."
        )
    return None


def _chart_labels_problem(labels: list[str], axis: object) -> str | None:
    """What is wrong with a chart's labels in the format its x axis gives them, or None."""
    form = axis.get("format") if isinstance(axis, dict) else None
    kind = label_kind(form)
    # No format is no rule, and another format is the axis's own problem.
    if kind is None or not isinstance(form, str):
        return None
    for label in labels:
        if not _label_fits(label, kind):
            return _label_refusal(label, form, kind)
    return None


# What a label of each kind is, as the check says when one isn't: what it names, the numbers it
# runs from and to (None when a label isn't one), and what the x axis's format reads.
_LABEL_RULES = {
    "date": ("a date", None, "a date as YYYY-MM-DD, such as 2026-11-03"),
    "month": ("a month", (1, 12), "a whole number from 1 to 12, such as 11 for November"),
    "weekday": ("a weekday", (1, 7), "a whole number from 1 to 7, where 1 is Monday"),
}


def _label_fits(label: str, kind: str) -> bool:
    """Whether a label is what its kind reads: a date, a month or a weekday."""
    _, bounds, _ = _LABEL_RULES[kind]
    if bounds is None:
        return is_iso_date(label)
    low, high = bounds
    return bool(_LABEL_NUMBER.fullmatch(label)) and low <= int(label) <= high


def _label_refusal(label: str, form: str, kind: str) -> str:
    """What to say of a label the x axis's format doesn't read."""
    named, _, reads = _LABEL_RULES[kind]
    return (
        f"the label {label!r} isn't {named}: the x axis's format is {form!r}, which takes {reads}."
    )


def _scatter_problem(chart: dict[str, Any]) -> str | None:
    """What is wrong with the series of a scatter, or None."""
    if "labels" in chart:
        return "a scatter has no labels: each point has its own x and y. Leave labels out."
    example = '{"name": ..., "points": [{"x": 140, "y": 0.42}]}'
    series, wrong = _series_of(chart, "scatter", example)
    if series is None:
        return wrong
    names: set[str] = set()
    tones: set[str] = set()
    count = 0
    for one in series:
        if not isinstance(one, dict):
            return 'each series of a scatter is {"name": "Green tea", "points": [...]}.'
        if wrong := _one_series_problem(one, "scatter", names, tones):
            return wrong
        name = one["name"]
        if "values" in one:
            return (
                f"the series {name!r} has values, and a scatter's series have points instead, "
                'such as "points": [{"x": 140, "y": 0.42}].'
            )
        if "kind" in one:
            return f"the series {name!r} has a kind: every series of a scatter is drawn as points."
        if not set(one) <= _SCATTER_SERIES_KEYS:
            unknown = ", ".join(sorted(set(one) - _SCATTER_SERIES_KEYS))
            return f"the series {name!r} takes name, points and tone, not {unknown}."
        points = one.get("points")
        if not isinstance(points, list):
            return f'the series {name!r} has no points: give "points": [{{"x": 140, "y": 0.42}}].'
        count += len(points)
        if count > 1000:
            total = sum(
                len(other["points"])
                for other in series
                if isinstance(other, dict) and isinstance(other.get("points"), list)
            )
            return (
                f"a scatter has at most 1,000 points in all, and this one has {total:,}: show "
                "fewer, such as the largest or the latest."
            )
        for point in points:
            if (
                not isinstance(point, dict)
                or not {"x", "y"} <= set(point) <= {"x", "y", "label"}
                or not (is_number(point["x"]) and is_number(point["y"]))
                or not isinstance(point.get("label", ""), str)
            ):
                return (
                    f'a point of the series {name!r} isn\'t {{"x": 140, "y": 0.42}}: its x and '
                    'y are finite numbers, and it may have a "label" of text.'
                )
    return None


def _series_of(
    chart: dict[str, Any], what: str, example: str
) -> tuple[list[Any], None] | tuple[None, str]:
    """A chart's list of 1 to 12 series, or what is wrong with it."""
    series = chart.get("series")
    if isinstance(series, list) and 1 <= len(series) <= 12:
        return series, None
    return None, f"a {what} has from 1 to 12 series, each {example}."


def _one_series_problem(
    series: dict[str, Any], kind: str, names: set[str], tones: set[str]
) -> str | None:
    """What is wrong with a series' name or tone, given the series before it, or None."""
    name = series.get("name")
    if not isinstance(name, str) or not name:
        return "each series of a chart has a name, which keeps its colour across the app."
    if name in names:
        return "two series of a chart have the same name."
    names.add(name)
    if series.get("format") is not None:
        return _series_format_problem(name, kind, series.get("kind") == "line")
    tone = series.get("tone")
    if tone is None:
        return None
    if kind == "donut":
        return "a donut's slices are coloured by their labels: give its series no tone."
    if tone not in vocabulary.TONES:
        return (
            f"the series {name!r} has the tone {tone!r}: give one of "
            f"{', '.join(vocabulary.TONES)}, or no tone to colour it by its name."
        )
    if tone in tones:
        return (
            f"two series of a chart have the tone {tone!r}, and the same colour: "
            "give one of them another tone, or none."
        )
    tones.add(tone)
    return None


def _series_format_problem(name: str, kind: str, line: bool) -> str:
    """Where a series' format goes instead, by the kind of chart and of series it is."""
    wrong = f"the series {name!r} has a format: "
    if kind == "scatter":
        return wrong + (
            'a scatter\'s points are in the formats of its axes, such as "y": {"format": '
            '"percent"}.'
        )
    if kind == "donut":
        return wrong + (
            'a donut takes its format at the top of the chart, such as "format": "currency:EUR".'
        )
    if kind == "line" or line:
        return wrong + (
            "a series is in the format of its axis. To give a line a format of its own, put it "
            'on a second axis with "axis": "y2", and give the chart "y2": {"format": ...}.'
        )
    return wrong + ('a series is in the format of its axis: give the chart "y": {"format": ...}.')


def _axis_problem(axis: object, key: str, kind: str) -> str | None:
    """What is wrong with a chart's `x`, `y` (or `y1`) or `y2` axis, or None."""
    if axis is None:
        return None
    if kind == "donut":
        return f"a donut has no axes: leave its {key} out."
    if kind == "scatter" and key == "y2":
        return "a scatter has one y axis: leave its y2 out."
    if not isinstance(axis, dict):
        return f'a chart\'s {key} is its axis, such as {{"title": "Margin", "min": 0}}.'
    # The x axis of a chart with labels holds them; every other axis is a span of numbers.
    labels = key == "x" and kind != "scatter"
    if labels:
        if unknown := sorted(set(axis) - {"title", "format"}):
            return (
                f"the x axis of a {kind} chart holds its labels, so it takes a title and a "
                f"label's format: leave out its {', '.join(unknown)}."
            )
    elif unknown := sorted(set(axis) - {"title", "min", "max", "format"}):
        return f"a chart's {key} takes title, min, max and format, not {', '.join(unknown)}."
    title = axis.get("title")
    if title is not None and (not isinstance(title, str) or not title):
        return f'the {key} axis\'s title is text, such as "Margin".'
    low, high = axis.get("min"), axis.get("max")
    if not all(bound is None or is_number(bound) for bound in (low, high)):
        return f"the {key} axis's min and max are finite numbers."
    if low is not None and high is not None and low >= high:
        return f"the {key} axis has a min of {low} and a max of {high}: give a min below the max."
    first = key in ("y", "y1")
    if first and low is not None and low > 0 and kind in (*_BARS, "area"):
        return (
            f"a {kind} chart's {key} axis starts at zero, since a bar or an area cut short "
            "misrepresents its value: leave its min out, or draw a line chart."
        )
    if "format" in axis:
        if labels:
            return _label_problem(axis["format"])
        return format_problem(axis["format"], f"the {key} axis")
    return None


def _label_problem(form: object) -> str | None:
    """What is wrong with the format of a chart's labels, which its x axis gives them, or None."""
    if label_kind(form):
        return None
    return (
        f"the x axis has the format {form!r}: give the format of its labels, date, month or "
        "weekday, with :short or :long, such as month:short."
    )
