# Charts and data grids

Read this guide before a screen with a chart, or with a table people sort, search and filter, after `docs("views")`. A chart and a data grid are each an empty element with Cliquet's format in a `data-` attribute: the renderer draws them with the app's colours, the same in every app and on a phone too, and you write no library's options and no sorting or paging.

## Charts

A chart is an empty element with Cliquet's chart format in `data-chart`. The renderer draws it with the app's colours, and a table of its numbers for screen readers. You never write a chart library's options.

```python
chart = {
    "kind": "stacked-bar",  # bar, stacked-bar, line, area, donut or scatter
    "labels": ["Jun", "Jul", "Aug"],
    "series": [
        {"name": "Food", "values": [412.5, 380.0, 455.2]},
        {"name": "Rent", "values": [950, 950, 950]},
    ],
    "y": {"format": "currency:EUR"},  # number, integer, percent, duration or currency:XXX
    "title": "Spending by category and month",
}
```

A number format's digits and its sign work as `docs("views", "Number formats")` says, here as in a `<data>`. `percent` writes 0.25 as 25%, and `duration` writes seconds as a length of time, such as 5700 as 1 h 35 min. A duration axis ticks whole lengths of time, such as every 30 minutes or every day.

```html
<div data-chart='{{ chart | tojson }}'></div>
```

- One value per label in each series: give a month without spending a zero.
- A click on a legend item shows its series alone, and a second click shows them all again; Cmd on a Mac, or Ctrl elsewhere, with a click adds a series to those shown, or takes it away. So a view needs no button to switch between series: draw them all.
- A series without a tone takes its colour from its name, so it keeps it in every chart of the app, a donut's slices included: name a category the same way in every chart. No such colour is close to a tone, such as a green or a red, or is the app's accent, so a category never reads as a tone, and keeps its colour beside any tone.
- When a series' colour means something, give it a `tone`: `success`, `error`, `warning`, `info` or `neutral`, the grey of a total or a baseline. Income is `{"name": "Income", "values": [...], "tone": "success"}` and spending `"tone": "error"`. A tone looks right in the light and dark themes. Two series of a chart can't share a tone.
- In a stacked chart of income and spending, give the income `success` and leave its parts, the categories of spending, without a tone: each keeps its colour by name, and none looks like income. A line of the balance over them takes `neutral`.

```python
chart = {
    "kind": "stacked-bar",
    "labels": ["Jun", "Jul", "Aug"],
    "series": [
        {"name": "Income", "values": [3200, 3100, 3250], "tone": "success", "kind": "line"},
        {"name": "Rent", "values": [950, 950, 950]},
        {"name": "Food", "values": [412.5, 380.0, 455.2]},
        {"name": "Extras", "values": [180, 240, 95]},
        {"name": "Balance", "values": [1657.5, 1530.0, 1749.8], "kind": "line", "tone": "neutral"},
    ],
    "y": {"format": "currency:EUR"},
}
```
- A donut has one series: its labels are the slices, and its series has no tone. It has no axes, so it takes its `format` at the top: `{"kind": "donut", "format": "currency:EUR", ...}`. Its total, in its middle, is written in that format, and a currency without digits shows at most its cents.
- Write the axis as people read it: give the labels as the values the chart shows, in text, and let the `x` axis's `format` write them. A month's number, a weekday's or a date, as `"1"` to `"12"`, `"1"` to `"7"` from Monday, or `"2026-11-03"`: `"x": {"format": "month:short"}` writes `1` to `12` as `Jan` to `Dec`, and `:long` writes a date whole, as `3 November 2026`. No format leaves the labels as the view wrote them.

```python
chart = {
    "kind": "bar",
    "labels": [str(month) for month in range(1, 13)],
    "series": [{"name": "Spent", "values": spending_by_month}],
    "x": {"title": "Month", "format": "month:short"},
    "y": {"format": "currency:EUR"},
}
```
- A line or area chart shows a point under the pointer. A value alone, with no value on either side, always shows its point.
- A bar, stacked-bar or area chart's axis starts at zero. A line chart's axis fits its values, so an uptime from 99% to 100% shows its trend. Ticks show as many decimals as they need to differ.
- To draw a line over bars, give its series `"kind": "line"` in a `bar` or `stacked-bar` chart. The line is drawn on top and never stacked. Only a bar chart's series take a kind.
- A line on another scale, such as a margin next to amounts, goes on the second axis, `y2`, on the right: give it `"axis": "y2"`. Only a line goes there: a line chart's series, or a line over bars. `y2` takes a `title`, a `format` and a span, as `y` does.

```python
chart = {
    "kind": "bar",
    "labels": ["Jun", "Jul", "Aug"],
    "series": [
        {"name": "Revenue", "values": [12400, 13100, 11800]},
        {"name": "Margin", "values": [0.31, 0.28, 0.34], "kind": "line", "axis": "y2"},
    ],
    "y": {"format": "currency:EUR"},
    "y2": {"title": "Margin", "format": "percent"},
}
```

- To show a target or a budget, add a series with the same value at every label, `"tone": "neutral"` and `"kind": "line"`, in a bar chart. It reads as a flat grey line across the bars.

```python
chart = {
    "kind": "stacked-bar",
    "labels": ["Jun", "Jul", "Aug"],
    "series": [
        {"name": "Food", "values": [412.5, 380.0, 455.2]},
        {"name": "Rent", "values": [950, 950, 950]},
        {"name": "Budget", "values": [1400, 1400, 1400], "kind": "line", "tone": "neutral"},
    ],
    "y": {"format": "currency:EUR"},
}
```

### Axes

Each axis describes itself. `y`, also spelled `y1`, takes a `title`, drawn along the axis, a `format`, `number` when it has none, and a `min` and `max`. The axis covers at least that span, and grows to show the values beyond it. So `"y": {"min": 0}` makes a line chart start at zero, and `"max": 1` keeps a percent axis up to 100%.

```python
chart = {
    "kind": "line",
    "labels": ["Jul", "Aug", "Sep"],
    "series": [{"name": "Uptime", "values": [0.991, 0.995, 0.999]}],
    "x": {"title": "Month"},
    "y": {"title": "Uptime", "format": "percent", "min": 0.9, "max": 1},
}
```

- Only a donut takes a `format` at the top, and no series takes one: a series is in the format of its axis.
- A bar, stacked-bar, line or area chart's `x` holds its labels, so it takes a `title` and the `format` its labels are written in: `date`, `month` or `weekday`, each with `:short` or `:long`, such as `month:short`. It takes no `min`, `max` or number format, and a label its format doesn't read is refused.
- A bar, stacked-bar or area chart's `y` can't have a `min` above zero: a bar cut short misrepresents its value. Draw a line chart instead.

### Scatter

A scatter shows how two numbers go together, one point per item. It has no `labels`: each series has `points`, each with an `x`, a `y` and an optional `label`, which its tooltip shows. Its `x` is a span of numbers, and takes a `format`, a `min` and a `max`, as `y` does. A series has a `name` and an optional `tone`, and no `kind` or `axis`. A scatter has at most 1,000 points, and no `y2`.

```python
chart = {
    "kind": "scatter",
    "x": {"title": "Units sold a month", "format": "integer"},
    "y": {"title": "Margin", "format": "percent", "min": 0},
    "series": [
        {"name": "Green tea", "points": [{"x": 140, "y": 0.42, "label": "Sencha"}]},
        {"name": "Black tea", "points": [{"x": 210, "y": 0.28, "label": "Assam"}]},
    ],
}
```

## Data grids

A list of records, such as expenses, orders or members, is a data grid: an empty `<div>` with Cliquet's grid format in `data-grid`. The renderer draws a table and its tools, the same in every app and on a phone too: a click on a header sorts its rows up, then down, then back; a search box matches any cell; a Filters button opens a filter for each column; 25 rows a page; and a footer of totals. You write none of it.

```python
grid = {
    "columns": [
        {"field": "day", "header": "Day", "format": "date"},
        {"field": "amount", "header": "Amount", "format": "currency:EUR", "total": "sum"},
        {"field": "paid_to", "header": "Paid to"},
        {"field": "category", "header": "Category"},
    ],
    "rows": [
        {"day": e.day, "amount": e.amount, "paid_to": e.payee, "category": e.category}
        for e in expenses
    ],
}
```

```html
<div data-grid='{{ grid | tojson }}' aria-label="Expenses"></div>
```

- Each column shows one `field` of the rows, a name of letters, digits and `_`, under its `header`. Without a header, it reads as its field: `paid_to` reads "Paid to". A grid has 1 to 30 columns.
- A column's `format` is `text`, the default; a chart's number format: `number`, `integer`, `percent` (0.25 is 25%), `duration` (seconds, 5700 is 1 h 35 min) or `currency:XXX`; or a label's, as a chart's `x` takes it: `date`, `month` or `weekday`, each with `:short` or `:long`, such as `month:short` for `Nov`; or `custom:` and a field, below. A column in any date format, `date` included, holds days as `YYYY-MM-DD`, as `tojson` writes a `date`. The renderer writes each cell in it, numbers on the right. A number format with digits, such as `currency:EUR:1.0-0`, rounds to them, as in a chart. Without digits, a cell shows every decimal its value has, and a currency at least its cents: an uptime of `0.99998` reads 99.998%, never 100%. Give cells as values, never as formatted text: `12.5`, not `"€12.50"`, so that they sort and add up.
- A `month` or `weekday` column still holds dates: its cells are `YYYY-MM-DD`, and it sorts, filters and totals by its date, while it shows only what its format names.
- A cell is text, a number, `true`, `false`, or `null` for none. A number column holds numbers, and a date column dates.
- `link` names a field of the rows that holds the address a cell opens, whole, with its scheme: `https://`, `http://`, `mailto:` or `tel:`. `{"field": "title", "link": "page"}` with `"page": "https://films.example/carnage"` makes each film's title open its page, through the assistant. Write an email or a phone number's address in Python, as `f"mailto:{email}"`, even for a cell that shows the email itself. A row whose address is empty, `null` or not a link shows its text alone. It goes with any format. Use it to reach a record's page, or to write or call someone, rather than showing a column of addresses.
- `detail` names a field of the rows whose text shows on a second line under the cell's, small and muted, as a list's detail: `{"field": "title", "detail": "about"}` with `"about": "2011 · Polanski · Canal+"`. A long one is cut short on its line, and shows whole, with the cell's text, on hover. The search reads it, but sorting and filters read the cell alone. Use it for what helps tell rows apart but deserves no column of its own.
- `custom:` and a field is the format of a text column that shows that field's text and sorts by its own value, for what no format writes yet: `{"field": "rank", "header": "Priority", "format": "custom:priority"}` with `"rank": 1, "priority": "High"` shows `High` and sorts by 1, so High, Medium and Low keep their order. It sorts numbers as numbers and `YYYY-MM-DD` dates as dates, with empty values last. Otherwise it is a text column: the search and the filters read the text it shows, and it takes no `total`, `tone` or `tones`. It goes with `link` and `detail`. Use it only when no format fits: a currency or a date written through `custom:` loses its total, its range filter and its place on the right, so give a number or a date its own format.
- A row holds the fields its columns show, and those their `link`, `detail`, `custom:` or `edit`'s `args` name, or its actions' `args` and `when`, below, which need no column of their own. An address is text, and a detail or a `custom:` column's text is text or a number. Any other field is refused, so a misspelled one is caught.
- `total` adds a footer row: `sum`, `avg`, `min`, `max` or `count`. `sum` and `avg` are for numbers, `min` and `max` for numbers and dates. A total counts the column's values, of the rows that pass the search and the filters, on every page. `sum`, `avg`, `min` and `max` are written in the column's own format, so a `min` or `max` on a column that shows only a month or a weekday reads `Nov`, not the date it came from: give that column `date:short`, or leave the total out, when the footer must say which day it is. `count` is always a whole number. An `avg` is in the column's digits when it has some; without, an `avg` of whole numbers has decimals too.
- A column can colour its cells, each case with one look. An amount is coloured by its text: a number column takes `"tone": "signed"`, a positive in green and a negative in red, for a result or a transaction that is income or spending, or `"tone": "negative"`, only the negatives in red, for a balance that must not fall below zero. Zero stays plain, the number keeps its minus, and the total takes the same tone. A state is a soft badge: a text column takes `"tones"`, a map from a cell's value to a tone, `success`, `error`, `warning`, `info` or `neutral`, as a chart's series takes it: `{"field": "status", "tones": {"Paid": "success", "Late": "error"}}`. Other values stay plain text, and sorting, search and filters still read the value. A column takes one or the other, never both.
- A long grid scrolls in its own box, with its header row and its totals always in sight. The first column stays in sight as the table scrolls sideways: make it the one that names a row, such as a day or a name. Put the column people look at most, such as an amount, right after it: a phone shows two or three columns at once.
- Each column's filter follows its data: from and to for numbers and dates, values to tick for text with few of them, such as a category, and "contains" for other text. A `duration` column is filtered in minutes.
- The bar above the table holds the search box, with a button that clears it, and the Filters button, with how many filters are on in a badge. Each filter on shows under the bar as a chip, such as "Category: Food, Rent", that removes it, so a filter shows while its panel is closed. On a phone, the Filters button shows only its icon and the badge.
- Send the rows in the order people read first, such as the latest first: the grid shows that order until a header is clicked.
- `tools` lists the tools a grid shows: any of `"sort"`, `"search"`, `"filters"` and `"pages"`, or `[]` for none. It shows exactly those, however many rows it has. Without `tools`, a grid of 10 rows or fewer only sorts, and a longer one has every tool. A grid without `"pages"` shows every row in its scrolling box, with no count under it.
- `"density": "compact"` gives a grid the short rows and small text of a `<table class="small">`; `"normal"` is the default. A small table of figures, such as 12 months or ten asset classes, wants `"tools": ["sort"]` and `"density": "compact"`: it reads at a glance, and sits beside the app's other compact tables.
- A grid holds at most 5,000 rows. For more, narrow them in the view, such as to a month, with an argument to choose another.
- Put nothing inside the `<div>`, and no `<table>` around it. Its `aria-label` names the table for screen readers.
- The grid's own words, such as Search, Filters and "1–25 of 42", and its numbers and dates are in the app's `language`: a `month:short` column reads `Jan` in English, `janv.` in French. Write the headers in the same language.

### Groups

A statement, such as income, then living costs, then savings, is a grid that groups its rows. `group_by` names the field of the rows that holds each one's group. Each group gets a title row, which stays pinned under the header while its rows scroll, and, when a column has a `total`, a subtotal row where it ends, such as "Total Income". The footer keeps the grand total. A row may give `"indent": 1` or `2` to sit in under the row above it, such as a line of spending under its heading.

```python
grid = {
    "group_by": "section",
    "tools": ["sort"],
    "columns": [
        {"field": "line", "header": "Line"},
        {"field": "amount", "header": "Amount", "format": "currency:EUR", "total": "sum"},
    ],
    "rows": [
        {"section": "Income", "line": "Salary", "amount": 3200},
        {"section": "Living costs", "line": "Essentials", "amount": None},
        {"section": "Living costs", "line": "Rent", "amount": 950, "indent": 1},
        {"section": "Living costs", "line": "Groceries", "amount": 420, "indent": 1},
        {"section": "Living costs", "line": "Extras", "amount": None},
        {"section": "Living costs", "line": "Restaurants", "amount": 120, "indent": 1},
        {"section": "Savings", "line": "Emergency fund", "amount": 300},
    ],
}
```

- The groups follow the order of their first row, and the rows of each the order you send them. A group's value is text, or `null` for none: the rows with none, or with an empty text `""`, form one group, titled "—".
- The group's field needs no column, and may not have one: its title shows it. A grouped grid keeps `indent` for how far a row sits in, so no column or group may use that field.
- An `indent` is 0, 1 or 2, and only a grouped grid takes one. A row sits under the nearest row above it, in its group, with a smaller indent.
- A sort never moves a group: it sorts the rows within each. Rows under the same row sort among themselves, and move with it.
- A heading row, such as Essentials, leaves its figures empty, with `null`: a figure there would count twice in the subtotal, once for the heading and once for its lines. A `count` subtotal counts the heading rows too, so count a column the headings leave empty.
- Search and filters hide rows, and the subtotals add up the rows left. A group with no row left is hidden. The search matches a group's title too.
- A page holds 25 rows, titles and subtotals aside. A group cut by a page shows its title again at the top of the next, and its subtotal, of all its rows, where it ends.

### Row actions

A list people act on row by row, such as invoices to pay or films to mark seen, gives its grid `actions`: a last column of buttons that call the app's actions, or open its views, with each row's values. The grid keeps its sort, search, filters and pages, so a grid with actions needs no `<table>` of your own and no form per row.

```python
grid = {
    "columns": [
        {"field": "title", "header": "Film"},
        {"field": "added", "header": "Added", "format": "date"},
    ],
    "rows": [
        {"title": f.title, "added": f.added, "to_see": not f.seen, "seen": f.seen} for f in films
    ],
    "actions": [
        {
            "call": "mark_seen",
            "label": "Seen",
            "icon": "check",
            "args": {"title": "title"},
            "when": "to_see",
        },
        {
            "call": "mark_unseen",
            "label": "Not seen",
            "icon": "rotate-ccw",
            "args": {"title": "title"},
            "when": "seen",
        },
        {
            "call": "remove_film",
            "label": "Remove",
            "icon": "trash",
            "args": {"title": "title"},
            "confirm": "Remove this film from the list?",
        },
    ],
}
```

- Each entry calls one of the app's actions, `call`, or opens one of its views, `view`, under a `label`: its button's words, at most 40 characters, its own among the rows' entries. `icon` is one of Cliquet's icons, as `data-icon` takes it. A grid has at most 8 entries.
- `args` maps each argument of the action or view to the field of the row that gives it: `{"title": "title"}` calls `mark_seen` with the row's `title` as its `title`. It gives every argument the action requires. A row without a value, `null` or missing, leaves its argument out, so the argument's default applies.
- `when` names a field of the rows that is `true` where the entry shows, and `false` or `null` where it doesn't: a film to see shows Seen, and a film seen shows Not seen. Without `when`, an entry shows on every row.
- An entry with `view` opens the view with the row's values, as a `data-view` link does: `{"view": "film", "label": "Open", "args": {"title": "title"}}` opens each film's own screen. It changes nothing, so it takes no `confirm`.
- The fields `args` and `when` name need no column: put them in the rows, as `to_see` and `seen` above.
- `confirm` asks a question before the call, of at most 200 characters: the click opens it by the button, with a button under the entry's label that calls, and Cancel, which doesn't. Give it to what is hard to undo by hand, such as removing a record; an entry without it calls at once, and the app's history can undo any change.
- Each row shows the first entry it has as a button, and the others in a menu behind a ⋯ button: put first the one people press most. The column has no header, and stays in sight on the right as the table scrolls sideways. On a phone, the button shows only its icon.
- A click calls the action, as a form's button does: the button shows that it works, and a refusal shows above the table, in the action's own words. Once the action is done, the view is laid out again: the grid keeps its sort, search, filters, page and scroll, and the row moves to where its new values sort it.
- Each control is named for screen readers by its label and the row's first cell, such as "Seen: Chinatown", and its ⋯ button "More: Chinatown". The ⋯ button's word is in the app's language: "Plus: Chinatown" in French. `builder.click` takes these names to reach the one row's: `{"click": "Seen: Chinatown"}`.
- The check reads each entry as it reads a form: the action or view exists, `args` names only arguments it takes and gives each one it requires, none of an action's is a file, and each row's values fit their arguments' types where the entry shows. A query or a built-in is refused, as is a view in `call` or an action in `view`.
- `when` and the menu only decide what a row shows. What may happen is the role's and the action's rule: an entry whose action or view the role may not use is left out of that role's screen, not refused, and the action still refuses what its own checks refuse. So one grid serves every role, with no `{% if %}` around it.

### Bulk actions on the rows ticked

What people do to many rows at once, such as marking five films seen or settling a month of expenses, is one action that takes a list, never a loop of calls. Give its entry in `actions` the list as its one argument: it is then a bulk action, and the person ticks the rows it acts on.

```python
"actions": [
    {
        "call": "mark_seen_all",
        "label": "Seen",
        "icon": "check",
        "args": {"titles": "title"},
        "when": "to_see",
        "confirm": "Mark these films seen?",
    },
]
```

Here the app's action `mark_seen_all` takes `titles: list[str]`, and marks each film seen in one change. Its label is its own among the bulk actions, and may be a row action's too, as here: the bar's button reads "Seen", and a row's is named "Seen: Chinatown".

- An entry whose `args` maps one argument, a list, takes that field of each row ticked: `{"titles": "title"}` calls `mark_seen_all` with the titles of the rows ticked, in the order you sent them. Its other arguments need defaults: nothing else gives them. A `view` takes no list.
- One call is one change: the action keeps it or refuses it whole, and the app's history holds it as one entry, which one undo reverts. A loop of calls can stop halfway.
- Each row a bulk action takes, where its `when` is true, starts its first cell with a box that ticks it, that row alone, even beside a row with the same values. The first header's box ticks every such row the search and the filters leave, on every page. Once rows are ticked, a bar above the table says how many, such as "3 selected", with the bulk actions as buttons, the others past three in a ⋯ menu, and a cross that clears the ticks. A grid with no bulk action the role may call has no boxes.
- The ticks stay as the person sorts, searches, filters and turns pages, and the action takes every row ticked, shown or not. `when` narrows it: the action takes only the rows ticked where its field is `true`, and its button shows while one of them is.
- `confirm` asks first, as a row action's does. A refusal keeps the ticks and shows above the table. Once the change is kept, the ticks clear and the view is laid out again, the grid keeping its sort, search, filters, page and scroll.
- Each box is named for screen readers by the row's first cell, such as "Select: Chinatown" ("Sélectionner: Chinatown" in French), and the header's "Select all". `builder.click` ticks rows by these names, then presses the bar's button by its label: `[{"click": "Select: Chinatown"}, {"click": "Select: Carnage"}, {"click": "Seen"}]`. Once rows are ticked, the bar comes first, so `{"click": "Seen"}` presses its button, not the first row's.
- The check reads a bulk action as a row's, and holds each row's value to the type of the list's items where its `when` is true, `null` included: it needs a value in every row it may take.

### Cells people change

One value of one row that people change by hand, such as who a film is for, a task's state, or whether an invoice is paid, is a column's `edit`: its cell calls one of the app's actions with the new value. It takes no menu entry per value and no form per row.

```python
grid = {
    "columns": [
        {"field": "title", "header": "Film"},
        {
            "field": "who",
            "header": "For",
            "edit": {"call": "set_who", "arg": "who", "args": {"title": "title"}},
        },
        {
            "field": "seen",
            "header": "Seen",
            "edit": {"call": "set_seen", "arg": "seen", "args": {"title": "title"}},
        },
    ],
    "rows": [{"title": f.title, "who": f.who, "seen": f.seen} for f in films],
}
```

Here the app's action `set_who` takes `title: str` and `who: Literal["Marion", "Etienne", "Both"]`, and `set_seen` takes `title: str` and `seen: bool`.

- `call` names the action, `arg` its argument that takes the cell's new value, and `args` its other arguments, each from a field of the row, as a row action's `args` does. The fields `args` names need no column.
- The argument's type makes the cell. A choice, a `Literal` or an enum, is a button that shows the cell's value: a click opens a menu of the values the type allows, the current one checked, and picking another calls the action. A `bool` is a checkbox, which calls as it is clicked. The values come from the action's own type, so you never list them twice.
- An optional choice, `Literal[...] | None`, may hold `null`: its cell shows no value, and its menu offers only the type's other values, so a cell can't be set back to `null`.
- Only a choice or a `bool` changes in a cell. Text, numbers and dates are refused: change them through a view's form, which a row action with `view` can open.
- Each row's value fits the argument's type: one of the choice's values, or `true` or `false`, and `null` only where the argument is optional.
- The column keeps its sort, search and filters, by its values. `tones` colour them, in the cell and in its menu, and `detail` shows under the cell. It takes no `link` and no `custom:` format: its cell is the control.
- A change calls the action as a row action does: the control shows that it works, and a refusal puts the old value back and shows above the table, in the action's own words. Once the change is kept, the view is laid out again: the grid keeps its sort, search, filters, page and scroll, the row moves to where its new value sorts it, and the focus goes back to its cell.
- Each control is named for screen readers by the column's header and the row's first cell, such as "For: Chinatown". `builder.click` takes this name: `{"click": "For: Chinatown"}` opens the menu, then `{"click": "Marion"}` picks a value. An edit may be the first column, but its controls are then named by their own values, which rows share: keep a column that tells the rows apart, such as a title, first.
- The check reads the edit as it reads a row action: the action exists, `arg` is one of its arguments and a choice or a `bool`, `args` gives each other argument it requires, none is a file, and each row's values fit. A role that may not call the action sees the cell's value, with no control, and the action still refuses what its own checks refuse.
