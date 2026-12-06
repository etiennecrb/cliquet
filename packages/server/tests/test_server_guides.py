import ast
import re
from pathlib import Path

import anyio
import pytest
from fastmcp import Client as BuilderClient

from cliquet import vocabulary
from cliquet.manifest import MAX_TITLE
from cliquet.scaffold import sdk_pin
from cliquet.tools import MAX_APP_NAME, MAX_FULL_NAME, MAX_KEY
from cliquet_server.builder import Builder, BuilderError, docs
from cliquet_server.builder.docs import EXAMPLES as BUILDER_EXAMPLES
from cliquet_server.builder.server import INSTRUCTIONS
from cliquet_server.builder.steps import STEPS
from cliquet_server.me import INSTRUCTIONS as ME_INSTRUCTIONS

from .server_helpers import EXAMPLES, SDK, draft_example, me_server, text
from .test_server_builder import APP_ONLY

RULES = (
    "### Views and tabs",
    "### Friendly",
    "### Hierarchy",
    "### The accent",
)

TOPICS = docs.GUIDES


def test_every_topic_has_a_guide(builder: Builder) -> None:
    for topic in TOPICS:
        assert len(builder.docs(topic)) > 200

    with pytest.raises(BuilderError) as error:
        builder.docs("nope")
    for topic in TOPICS:
        assert topic in str(error.value)
    # Prefab's guide went with Prefab.
    with pytest.raises(BuilderError):
        builder.docs("prefab")


def test_start_is_the_default(builder: Builder) -> None:
    start = builder.docs("start")
    assert builder.docs() == start
    for name in (
        "build_app",
        "builder.create()",
        "builder.check()",
        "builder.test()",
        "builder.restart_preview()",
        "builder.screenshot(",
        "builder.click",
        "preview_app",
        'docs("views")',
        # Each part an app may not need, with when to read it.
        'docs("routines")',
        'docs("views", "Charts")',
        'docs("views", "Data grids")',
        "builder.find_classes(",
        "builder.find_icons(",
        "builder.publish(remark)",
    ):
        assert name in start


def test_no_guide_speaks_of_a_shell(builder: Builder) -> None:
    forbidden = (
        "cliquet new",
        "cliquet test",
        "cliquet check",
        "cliquet manifest",
        "cliquet preview",
        "cliquet serve",
        "tool.uv.sources",
        "/tmp/",
        "browser tool",
        "](../",
    )
    words = ("git", "uv", "shell", "terminal")
    for topic in TOPICS:
        text = builder.docs(topic)
        for phrase in forbidden:
            assert phrase not in text, (topic, phrase)
        for line in text.splitlines():
            assert not line.startswith("```bash"), topic
        for word in words:
            assert re.search(rf"\b{word}\b", text) is None, (topic, word)


def test_the_guides_keep_the_app_rules(builder: Builder) -> None:
    assert "ctx.now" in builder.docs("app")
    assert "Refused" in builder.docs("app")
    assert "expect_refused" in builder.docs("tests")
    views = builder.docs("views")
    for part in ("-> Screen", "Screen(", "data-call", "data-view", "find_classes"):
        assert part in views, part
    assert "prefab" not in views.lower()
    assert "migrate.py" in builder.docs("publishing")


def test_the_instructions_guide_asks_for_a_remark_with_every_write(builder: Builder) -> None:
    guide = builder.docs("instructions")
    assert "## Ask for `remark` with every write" in guide
    assert "in each procedure that writes, say what this app's remark holds" in guide
    assert '"statement of March, line 14"' in guide
    assert "Never people's names or the values" in guide


def test_the_guides_state_the_limits_the_sdk_checks(builder: Builder) -> None:
    app, views = builder.docs("app"), builder.docs("views")
    assert f"an app's name is at most {MAX_APP_NAME} characters" in app
    assert f"A full tool name over {MAX_FULL_NAME} characters" in app
    assert f"starting with a letter, or over {MAX_KEY} characters" in app
    assert "of every field of a model they take or return" in app
    assert f"A title is one line of at most {MAX_TITLE} characters" in views
    assert "title=" in views and "follow the order the views are written" in views


def test_the_app_guide_pins_this_sdk(builder: Builder) -> None:
    assert sdk_pin() in builder.docs("app")


def test_every_tool_is_named_in_a_guide(builder: Builder) -> None:
    async def names() -> list[str]:
        async with BuilderClient(me_server(builder.apps)) as client:
            return [tool.name for tool in await client.list_tools()]

    tools = anyio.run(names)
    guides = "\n".join(builder.docs(topic) for topic in TOPICS)
    for name in tools:
        if name in {"delete_app"} | APP_ONLY:
            continue
        assert name in guides, name


# The old names, which no guide may use any more.
OLD_NAMES = (
    "read_guide",
    "read_example",
    "app_info",
    "try_tool",
    "try_screen",
    "show_screen",
    "take_pictures",
    "show_view",
    "discard_changes",
    "`publish`",
    "`publish(",
    "list_my_apps",
    "open_app",
    "`read`",
    "`read(",
    "`write`",
    "`write(",
    "`show`",
    "`show(",
)
# Names in the guides' code spans that look like a tool, but are the SDK's or Python's.
NOT_TOOLS = {"model_dump", "expect_refused"}


def test_the_guides_name_only_tools_that_exist(builder: Builder) -> None:
    async def names() -> set[str]:
        async with BuilderClient(me_server(builder.apps)) as client:
            return {tool.name for tool in await client.list_tools()}

    tools = anyio.run(names)
    texts = {topic: builder.docs(topic) for topic in TOPICS}
    texts["server"] = INSTRUCTIONS
    for topic, written in texts.items():
        prose = re.sub(r"```.*?```", "", written, flags=re.DOTALL)
        # A tool's name is a verb and a noun: `name(` with an underscore in a code span.
        for name in re.findall(r"`([a-z]+_[a-z_]+)\(", prose):
            assert name in tools or name in NOT_TOOLS, (topic, name)
        assert re.search(r"(?<![a-z_])guide\(", prose) is None, topic
        for old in OLD_NAMES:
            assert old not in written, (topic, old)
        assert "confirm=" not in written.replace("confirm=<the app's name>", ""), topic


# The tools an agent used an app with before programs: nothing Cliquet says may name them.
GONE = ("read_app_data", "write_app_data", "show_app_view")
# The built-ins a program calls on `cliquet`: none is a tool of its own any more.
BUILT_INS = (
    "history",
    "changes_since",
    "revert",
    "begin_transaction",
    "transaction_calls",
    "commit_transaction",
    "rollback_transaction",
    "needs_you",
    "dismiss",
    "effect_done",
    "effect_failed",
    "effects",
    "inbox_add",
    "inbox",
    "inbox_item",
)
# Where Cliquet's words are: its code, its guides and examples, its pages and its docs.
SOURCES = (
    SDK / "src" / "cliquet",
    Path(__file__).parents[1] / "src" / "cliquet_server",
    Path(__file__).parents[3] / "website" / "docs",
)


def test_no_guide_example_or_answer_names_a_tool_that_went(builder: Builder) -> None:
    texts = {topic: builder.docs(topic) for topic in TOPICS}
    texts |= {name: builder.docs(name, "instructions.md") for name in BUILDER_EXAMPLES}
    texts |= {"builder": INSTRUCTIONS, "me": ME_INSTRUCTIONS}
    for where, written in texts.items():
        for name in GONE:
            assert name not in written, (where, name)
        # A built-in is called on `cliquet` in a program, never as a tool.
        for name in BUILT_INS:
            assert re.search(rf"(?<![.\w]){name}\(", written) is None, (where, name)
    for folder in SOURCES:
        for path in folder.rglob("*"):
            if path.suffix in {".py", ".md", ".js", ".html"} and "__pycache__" not in path.parts:
                found = [name for name in GONE if name in path.read_text()]
                assert found == [], path


# The builder's tools that `build_app` replaced, whose function has another name or none:
# nothing Cliquet says may name them. `builder.read_file` and the like keep their tool's name.
BUILDER_TOOLS = (
    "create_app",
    "read_app_overview",
    "publish_app",
    "restore_version",
    "discard_draft",
    "check_app",
    "run_tests",
    "take_screenshots",
    "try_view",
    "start_preview",
    "try_call",
)


def _prose(path: Path) -> list[str]:
    """What a file says to a person or an agent: a page or a script whole, and of Python code,
    each string with a space in it but the docstrings."""
    if path.suffix != ".py":
        return [path.read_text()]
    tree = ast.parse(path.read_text())
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    said = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and " " in node.value
        and id(node) not in docstrings
    ]
    # An f-string whole, each value in it written as `x`.
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            parts = [one.value if isinstance(one, ast.Constant) else "x" for one in node.values]
            said.append("".join(map(str, parts)))
    return said


def _placeholder(node: ast.expr) -> bool:
    """Whether an argument's value is written `...`, a placeholder."""
    return isinstance(node, ast.Constant) and node.value is Ellipsis


def _positional(said: str) -> list[str]:
    """Each builder call in `said` written with a positional argument: the guides name each
    one. A list of what one takes, `builder.read_file(path, offset=1, limit=None)`, names its
    arguments in their order, each optional one with its default: it isn't a call."""
    wrong = []
    for found in re.finditer(r"\bbuilder\.(\w+)\(([^()]*)\)", said):
        step = STEPS.get(found[1])
        try:
            call = ast.parse(found[0].replace("<", "_").replace(">", "_"), mode="eval").body
        except SyntaxError:
            continue
        if step is None or not isinstance(call, ast.Call) or not call.args:
            continue
        fields = step.arguments.model_fields
        names = [one.id if isinstance(one, ast.Name) else None for one in call.args]
        # A keyword given as `...` names the argument, whatever its value.
        given = [one for one in call.keywords if not _placeholder(one.value)]
        defaults = {
            one.arg: one.value.value
            for one in given
            if one.arg in fields and isinstance(one.value, ast.Constant)
        }
        listed = names == list(fields)[: len(names)] and len(defaults) == len(given)
        if not listed or any(fields[name].default != value for name, value in defaults.items()):
            wrong.append(found[0])
    return wrong


def test_no_guide_answer_or_page_names_a_builder_tool_that_went() -> None:
    # The website's home page too, never its built docs, which website/docs makes.
    home = Path(__file__).parents[3] / "website" / "public" / "index.html"
    for path in [home, *(one for folder in SOURCES for one in folder.rglob("*"))]:
        if path.suffix not in {".py", ".md", ".js", ".html"} or "__pycache__" in path.parts:
            continue
        for said in _prose(path):
            found = [name for name in BUILDER_TOOLS if re.search(rf"\b{name}\b", said)]
            assert found == [], (path, said)
            # And each builder function it names is one of the table's.
            named = set(re.findall(r"\bbuilder\.(\w+)\(", said))
            assert named <= set(STEPS), (path, named - set(STEPS))
            # With its arguments by name, as the guides write each call.
            assert _positional(said) == [], path


def test_a_builder_call_with_a_positional_argument_is_found() -> None:
    assert _positional("builder.read_error('e-1a2b3c4d5e6f') and builder.read_error(x)") == [
        "builder.read_error('e-1a2b3c4d5e6f')",
        "builder.read_error(x)",
    ]
    assert _positional("builder.read_file(path, limit=20)") == ["builder.read_file(path, limit=20)"]
    listed = "builder.read_file(path, offset=1, limit=None), builder.click(view, steps, role=...)"
    assert _positional(f"{listed}, builder.read_file(path=..., limit=20), builder.check()") == []


def test_find_classes(builder: Builder) -> None:
    stats = builder.find_classes("stat")
    assert stats.startswith("Cliquet's classes")
    assert "stats, on <dl>: numbers side by side" in stats and "status, on <span>" in stats
    assert "badge" not in stats and "data-variant: success, error" in stats
    layout = builder.find_classes("layout-")
    assert "layout-stack" in layout and "sm:layout-row" in layout
    # A breakpoint that never applies on a screen isn't offered.
    assert "lg:" not in layout.split("\n", 1)[1]
    everything = builder.find_classes()
    assert all(f"{name}, on " in everything for name in vocabulary.CLASSES)
    assert builder.find_classes("zzzz").startswith("No class holds 'zzzz'.")


def test_find_icons(builder: Builder) -> None:
    films = builder.find_icons("film")
    assert films.startswith("Lucide's icons")
    names = [line.split(":")[0] for line in films.splitlines()[1:]]
    assert {"clapperboard", "film"} <= set(names)
    assert "clapperboard: movie, film" in films, "each icon with its tags"
    assert "more: use a more specific word" in builder.find_icons("arrow")
    assert builder.find_icons("zzzz").startswith("No icon holds 'zzzz'.")
    todo = builder.find_icons("todo list check").splitlines()[1:]
    assert todo[0].startswith("list-check: "), "the icons that hold every word first"
    assert any(line.startswith("layout-list: ") for line in todo), "any of the words"
    assert builder.find_icons("zzzz yyyy").startswith("No icon holds 'zzzz yyyy'.")
    several = builder.find_icons("film, money or delete").splitlines()[1:]
    names = [line.split(":")[0] for line in several]
    assert {"film", "delete", "banknote-x"} <= set(names), "a comma ends a word"
    assert "door-open" not in names, "or counts only alone"


def test_docs_lists_and_reads_an_example(builder: Builder) -> None:
    listing = builder.docs("meeting-rooms")
    assert "app.py" in listing
    assert "data/bookings.csv" in listing

    source = builder.docs("meeting-rooms", "app.py")
    assert "App(" in source
    assert "tool.uv.sources" not in source


def test_docs_serves_every_example_folder() -> None:
    assert sorted(BUILDER_EXAMPLES) == sorted(
        path.name for path in EXAMPLES.iterdir() if path.is_dir()
    )


def test_docs_stays_inside_the_example(builder: Builder) -> None:
    with pytest.raises(BuilderError):
        builder.docs("meeting-rooms", "../ledger/app.py")
    with pytest.raises(BuilderError):
        builder.docs("nope")


def test_docs_reads_one_section_by_its_heading(builder: Builder) -> None:
    section = builder.docs("publishing", "Who can use the app")

    assert section.startswith("## Who can use the app\n")
    assert "## When the live app fails" not in section
    assert section in builder.docs("publishing")
    # A section holds its subsections, up to the next heading of its level.
    rules = builder.docs("views", "Design rules")
    assert "### The accent" in rules and "## A complete view" not in rules
    # Its words, whatever their case or code marks.
    assert builder.docs("instructions", "ask for remark with every write").startswith(
        "## Ask for `remark` with every write"
    )
    # A heading inside a block of code is no section.
    with pytest.raises(BuilderError) as missing:
        builder.docs("app", "/// script")
    assert "The app guide has no section '/// script'. Its sections are:\n- The draft's" in str(
        missing.value
    )


def test_docs_searches_every_word(builder: Builder) -> None:
    found = builder.docs(search="data grid")
    parts = found.splitlines()

    assert re.match(r"\d+ parts of the docs hold every word of 'data grid': read", parts[0])
    assert 'docs("views", "Data grids")' in parts
    assert 'docs("ledger", "app.py")' in parts
    # Each part with the lines that hold one of the words, by their number in the guide.
    lines = builder.docs("views").splitlines()
    number = next(n for n, line in enumerate(lines, 1) if line == "## Data grids")
    assert f"  {number}: ## Data grids" in found
    # Only where every word is.
    assert 'docs("publishing", "Who can use the app")' not in parts
    # Within one topic only.
    ledger = builder.docs("ledger", search="grid").splitlines()
    assert 'docs("ledger", "app.py")' in ledger and 'docs("views", "Data grids")' not in ledger
    nothing = builder.docs(search="zzzz qqqq")
    assert nothing.startswith("Nothing in the docs holds every word of 'zzzz qqqq'. Search for")
    with pytest.raises(BuilderError):
        builder.docs(search="  ")


def test_a_search_of_the_docs_groups_its_parts_by_guide(builder: Builder) -> None:
    parts = builder.docs(search="data grid").splitlines()

    # By guide, in their order, then by example, each part under the path of its headings.
    groups = [line for line in parts if line.startswith("In the ")]
    guides = [one for one in docs.GUIDES if f"In the {one} guide:" in groups]
    assert groups[: len(guides)] == [f"In the {one} guide:" for one in guides]
    assert groups[len(guides) :] == [
        f"In the {one} example:" for one in docs.EXAMPLES if f"In the {one} example:" in groups
    ]
    grids = parts.index('docs("views", "Data grids")')
    assert parts[grids - 1] == "views \u203a Data grids"
    assert parts.index("In the views guide:") < grids < parts.index("In the ledger example:")
    hierarchy = parts.index('docs("views", "Hierarchy")')
    assert parts[hierarchy - 1] == "views \u203a Design rules \u203a Hierarchy"
    # An example's files need no path: their call names them.
    ledger = parts.index('docs("ledger", "app.py")')
    assert parts[ledger - 1] == ""
    # A search that finds too many says how to narrow it.
    many = builder.docs(search="the").splitlines()
    assert len([line for line in many if line.startswith("docs(")]) == docs.MAX_FOUND
    assert many[-1].endswith("more: add a word, or name a topic.")


def test_a_search_of_one_guide_answers_its_outline(builder: Builder) -> None:
    found = builder.docs("views", search="scatter").splitlines()
    marks = docs.sections("views")

    assert found[0] == (
        f"2 of the views guide's {len(marks) + 1} parts hold every word of 'scatter'. Its "
        "outline, with the call and the lines of each part found:"
    )
    # Every heading, in order and marked by its level, the guide's title first.
    outline = [line for line in found[2:] if not line.startswith("  ")]
    assert outline == [
        builder.docs("views").splitlines()[0],
        *(f"{'#' * one.level} {one.heading}" for one in marks),
    ]
    # Under each part found, its call and its lines; under the others, nothing.
    scatter = found.index("### Scatter")
    assert found[scatter + 1] == '  docs("views", "Scatter")'
    number = next(one.start for one in marks if one.heading == "Scatter") + 1
    assert found[scatter + 2] == f"  {number}: ### Scatter"
    axes = found.index("### Axes")
    assert found[axes + 1] == "### Scatter"
    assert '  docs("views", "Charts")' in found


def test_a_search_without_every_word_answers_those_with_the_most(builder: Builder) -> None:
    # Within one guide, the outline still, with the parts that hold the most of the words.
    found = builder.docs("views", search="scatter grid zzzz").splitlines()
    assert found[0].startswith(
        "Nothing in the views guide holds every word of 'scatter grid zzzz'; "
    )
    parts = len(docs.sections("views")) + 1
    assert f"; 1 of its {parts} parts holds 2 of the 3. Its outline" in found[0]
    # Charts names a scatter and a grid; Scatter, a scatter alone.
    assert '  docs("views", "Charts")' in found
    assert '  docs("views", "Scatter")' not in found
    # Across the docs, a part holding one word only is listed when none holds more.
    one = builder.docs(search="scatter zzzz").splitlines()
    assert re.fullmatch(
        r"Nothing in the docs holds every word of 'scatter zzzz'; \d+ parts hold 1 of the 2: "
        r"read one with its call\.",
        one[0],
    )
    # The part whose heading holds the word first.
    calls = [line for line in one if line.startswith("docs(")]
    assert calls[0] == 'docs("views", "Scatter")' and 'docs("views", "Charts")' in calls


def test_a_search_of_one_example_lists_its_files(builder: Builder) -> None:
    found = builder.docs("meeting-rooms", search="room").splitlines()

    assert found[0].endswith(
        " of the meeting-rooms example hold every word of 'room': read one with its call."
    )
    calls = [line for line in found if line.startswith("docs(")]
    assert 'docs("meeting-rooms", "app.py")' in calls
    assert all(line.startswith('docs("meeting-rooms", ') for line in calls)
    # Flat: no group, and no path of headings.
    heads = [line for line in found[1:] if line and not line.startswith("  ")]
    assert heads == calls


def _pointers(text: str) -> list[str]:
    """Every call of docs written in a text: docs(), or with literal arguments."""
    literal = r'(?:search=)?"[^"{}<>]*"'
    return re.findall(rf"\bdocs\((?:{literal}(?:, {literal})*)?\)", text)


def test_every_pointer_to_the_docs_resolves(builder: Builder) -> None:
    source = Path(docs.__file__).parent.parent
    texts = {topic: builder.docs(topic) for topic in TOPICS}
    texts["server"] = INSTRUCTIONS
    texts |= {str(path): path.read_text() for path in sorted(source.rglob("*.py"))}
    seen = set()
    for where, written in texts.items():
        for pointer in _pointers(written):
            call = ast.parse(pointer).body[0]
            assert isinstance(call, ast.Expr) and isinstance(call.value, ast.Call)
            given = [ast.literal_eval(one) for one in call.value.args]
            search = {one.arg: ast.literal_eval(one.value) for one in call.value.keywords}
            answer = builder.docs(*given, search=search.get("search"))
            assert not answer.startswith("Nothing"), (where, pointer)
            seen.add(pointer)
    # The guides point to sections, and the answers too.
    assert 'docs("publishing", "Who can use the app")' in seen
    assert 'docs("publishing", "Changing the format of the data")' in seen
    for topic in TOPICS:
        # A section is pointed to by its call, never by its heading alone.
        assert re.search(r'"[A-Z][^"]*" (below|above|there|in `)', texts[topic]) is None, topic
        # docs reads the first section a heading names: no two may share their words.
        headings = [docs.plain(one.heading) for one in docs.sections(topic)]
        repeated = sorted({one for one in headings if headings.count(one) > 1})
        assert repeated == [], (topic, repeated)


def test_the_guide_is_served_over_mcp(builder: Builder) -> None:
    async def main() -> None:
        async with BuilderClient(me_server(builder.apps)) as client:
            start = await client.session.call_tool("docs", {})
            assert text(start).startswith("# Building a Cliquet app")
            # Once, as text: never again as structured content, nor with a schema saying so.
            assert len(start.content) == 1 and start.structured_content is None
            example = await client.session.call_tool("docs", {"topic": "meeting-rooms"})
            assert "app.py" in text(example)
            found = await client.session.call_tool("docs", {"search": "data grid"})
            assert 'docs("views", "Data grids")' in text(found)
            listed = (await client.session.list_tools()).tools
            assert next(tool for tool in listed if tool.name == "docs").output_schema is None

    anyio.run(main)


def test_the_tests_guide_s_sample_runs(builder: Builder) -> None:
    draft_example(builder, "rooms", EXAMPLES / "meeting-rooms")
    builder.delete_file("etienne", "rooms", "tests/test_meeting_rooms.py")
    match = re.search(r"```python\n(.*?)```", builder.docs("tests"), re.DOTALL)
    assert match is not None
    builder.write_file("etienne", "rooms", "tests/test_guide.py", match.group(1))

    result = builder.run_tests("etienne", "rooms")

    assert "6 passed" in result["output"]
    assert result["passed"] is False
    assert "never refused" in result["output"]


def _design_rules(text: str) -> str:
    """The "Design rules" section of a views guide."""
    start = text.index("## Design rules")
    return text[start : text.index("\n## ", start)]


def test_the_start_guide_points_at_the_design_rules(builder: Builder) -> None:
    assert "Design rules" in builder.docs("start")
    builder_rules = _design_rules(builder.docs("views"))
    for heading in RULES:
        assert heading in builder_rules


def test_the_guides_explain_views_tabs_and_pages(builder: Builder) -> None:
    rules = _design_rules(builder.docs("views"))
    for phrase in (
        "One job per view",
        "one per audience or workflow",
        "hold sections of one destination",
        "short flow where only one step should show",
        "The main thing fits a phone's first screen",
    ):
        assert phrase in rules, phrase


def test_the_guides_name_the_hierarchy_and_the_examples_follow_it(builder: Builder) -> None:
    rules = _design_rules(builder.docs("views"))
    for part in ("<header><h2>", '<dl class="stats">', '<section class="card">', 'class="muted"'):
        assert part in rules, part
    for example in sorted(path.name for path in EXAMPLES.iterdir() if path.is_dir()):
        source = (EXAMPLES / example / "app.py").read_text()
        # Each screen opens with its header, and the app has an accent.
        assert re.search(r"<header>\s*<h2>", source), example
        assert '<p class="muted">' in source, example
        assert re.search(r'accent="#[0-9a-f]{6}"', source), example
