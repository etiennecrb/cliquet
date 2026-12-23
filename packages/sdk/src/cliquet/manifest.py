"""Load an app module and build its manifest: the JSON the runner relies on.

Building the manifest is also where an app's definition is checked, with the tests beside
it, so every way to build an app checks the same. Every problem is collected, then raised
together in one `AppError`, each saying what to fix.
"""

import ast
import importlib.util
import inspect
import json
import keyword
import os
import re
import sys
import tomllib
import unicodedata
import weakref
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

from pydantic import BaseModel, ConfigDict, TypeAdapter, create_model

from cliquet import __version__
from cliquet.app import ActionSpec, App, Claimable, Effect, InboxKind, ViewSpec
from cliquet.checks import (
    check_clock,
    check_environment,
    check_markup,
    check_randomness,
    check_result,
    check_tests,
)
from cliquet.claim_rules import (
    DEFAULT_MAX_MINUTES,
    DEFAULT_MINUTES,
    is_text_schema,
    is_wait_minutes,
    kind_name_problem,
    lengths,
    lengths_problem,
)
from cliquet.context import SHOWN, ActionContext, InboxItem, InvariantContext, QueryContext
from cliquet.errors import AppError, Problem
from cliquet.files import holds_file, is_file_schema
from cliquet.json_schema import properties_of
from cliquet.screens import Screen
from cliquet.tools import (
    MAX_FULL_NAME,
    MAX_KEY,
    PREFIX,
    REVERT_ACTION,
    full_name,
    reserved,
)

# Why no name of an app's own may start with `app_`.
KEPT = (
    f"which is kept for what Cliquet does itself, such as {REVERT_ACTION}, an undo, as the "
    "history reads it"
)
_ARGUMENTS = ConfigDict(validate_by_name=True, validate_by_alias=True, extra="forbid")
_SCRIPT_BLOCK = re.compile(
    r"(?m)^# /// (?P<type>[a-zA-Z0-9-]+)$\s(?P<content>(^#(| .*)$\s)+)^# ///$"
)
# The SDK's distribution. Its import is `cliquet`.
SDK_DISTRIBUTION = "cliquet-sdk"

_REQUIREMENT_NAME = re.compile(r"^\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)")


# A name every MCP client accepts for a tool, an argument or a field, in any app's language.
_PLAIN_NAME = re.compile(r"[a-z][a-z0-9_]*")
# How long a view's title may be: it is a tab's wording.
MAX_TITLE = 40


def title_problem(title: object, what: str = "the tab's wording") -> str | None:
    """Why `title` can't be a view's title, or None when it can. `what` says what it words,
    such as the tab's wording or the app's name as people read it."""
    if not isinstance(title, str):
        return f'title={title!r} isn\'t text. Write {what}, such as title="Sales".'
    title = _title(title)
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


def _title(title: str) -> str:
    """A title as the manifest keeps it: without the spaces around it, and each accented letter
    as one character, so its length is the one a person counts."""
    return unicodedata.normalize("NFC", title).strip()


def _app_title(app: App, problems: list[Problem]) -> str | None:
    """The app's name as people read it, or None when it chose none: its pages then read its
    name."""
    if app.title is None:
        return None
    problem = title_problem(app.title, "the app's name as people read it")
    if problem is not None:
        problems.append(Problem(f"App({app.name!r})", problem))
        return None
    return _title(app.title)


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


def _name_problem(
    name: str, what: str, keep: str = "", *, longest: int | None = None, nested: bool = False
) -> str | None:
    """Why some MCP clients would refuse `name`, the name of `what`, and what to name it
    instead, or None when every client accepts it: the one rule for every name an app sends.

    `keep` says how to keep the wording a name that isn't ASCII gave, with a title (`_keep`).
    A name is at most `longest` characters, when given. Outside a model (`nested`), a name
    that starts with `app_` is Cliquet's, and is refused for that with its own words, so it
    has no problem here.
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


def _keep(wording: str, view: bool = False) -> str:
    """How to keep `wording`, the words a name gave, with a view's title or a field's."""
    title = json.dumps(wording, ensure_ascii=False)
    if view:
        return f"for the tab's wording, pass title={title} to its view decorator"
    return f"for its wording, write its type as Annotated[..., Field(title={title})]"


# The keywords of a JSON schema whose value is a schema or a list of schemas, and those whose
# value maps keys to schemas. Any other keyword's value is data, such as a `default`, or words.
_SUBSCHEMAS = frozenset(
    {"items", "prefixItems", "additionalItems", "unevaluatedItems", "contains"}
    | {"additionalProperties", "unevaluatedProperties", "propertyNames"}
    | {"allOf", "anyOf", "oneOf", "not", "if", "then", "else", "contentSchema"}
)
_SCHEMA_MAPS = frozenset({"$defs", "definitions", "patternProperties", "dependentSchemas"})


def _properties(schema: Any, twin: Any) -> Iterator[tuple[dict[str, Any], str, str]]:
    """Each property of a JSON schema, at any depth, as the schema of its object, its key, and
    its field's Python name, read from `twin`: the same schema made with Python names
    (`by_alias=False`). So a key that differs from that name is an alias.

    The keys of `$defs` aren't properties: pydantic makes them from the models' names, in
    ASCII, for `$ref` to point at. A `dict`'s keys aren't either: they are data.
    """
    if not isinstance(schema, dict):
        return
    if not isinstance(twin, dict):
        twin = schema  # no Python names to read: each key stands for its own field
    for word, value in schema.items():
        other = twin.get(word)
        if word == "properties" and isinstance(value, dict):
            same = isinstance(other, dict) and len(other) == len(value)
            for (key, sub), name in zip(value.items(), other if same else value, strict=True):
                yield schema, key, name
                yield from _properties(sub, other.get(name) if same else None)
        elif word in _SCHEMA_MAPS and isinstance(value, dict):
            for key, sub in value.items():
                yield from _properties(sub, other.get(key) if isinstance(other, dict) else None)
        elif word in _SUBSCHEMAS:
            subs = value if isinstance(value, list) else [value]
            twins = other if isinstance(other, list) else [other]
            for i, sub in enumerate(subs):
                yield from _properties(sub, twins[i] if i < len(twins) else None)


def _label(name: str) -> str:
    """A name as a page shows it: `stock_levels` reads "Stock levels"."""
    return name.replace("_", " ").strip().capitalize()


def _wording(holder: dict[str, Any], key: str) -> str:
    """The words a client may show for a property of `holder`: its title, or its key's label."""
    prop = properties_of(holder).get(key)
    title = prop.get("title") if isinstance(prop, dict) else None
    return title if isinstance(title, str) else _label(key)


def _field_names(
    schema: dict[str, Any],
    twin: dict[str, Any],
    file: str,
    problems: list[Problem],
    arguments: bool = False,
    result: bool = False,
) -> None:
    """Refuse a field of a model in a tool's schema, at any depth, whose key some MCP clients
    refuse: its alias, when it has one, or its name. With `arguments`, the top's properties
    are a function's arguments, which `_argument_names` checks with their Python names. With
    `result`, the top's properties are the fields of a result: one that starts with `app_`,
    which is kept for Cliquet's own names, is refused too.

    The problem names the model and the field, wherever the model is used, so it is said
    once for the file."""
    for holder, key, name in _properties(schema, twin):
        if arguments and holder is schema:
            continue
        title = holder.get("title")
        model = f"the model `{title}`" if isinstance(title, str) else "a model"
        what = f"the field of {model}"
        if key != name:
            what = f"the alias of the field `{name}` of {model}"
        if result and holder is schema and reserved(key):
            problems.append(
                Problem(
                    file,
                    f"`{key}` starts with {PREFIX}, {KEPT}. Rename {what}.",
                )
            )
        keep = _keep(_wording(holder, key))
        problem = _name_problem(key, what, keep, longest=MAX_KEY, nested=True)
        if problem is not None:
            problems.append(Problem(file, problem))


@dataclass(frozen=True)
class LoadedApp:
    app: App
    module: ModuleType
    path: Path
    source: str


def read_script_metadata(source: str) -> dict[str, Any] | None:
    """Parse the PEP 723 `script` block of a source file, or return None if it has none.

    Raises `ValueError` for a block that isn't TOML, or whose dependencies or settings for uv
    aren't what uv reads, so its readers find a list and tables there.
    """
    blocks = [m for m in _SCRIPT_BLOCK.finditer(source) if m.group("type") == "script"]
    if len(blocks) > 1:
        raise ValueError("there is more than one `# /// script` block")
    if not blocks:
        return None
    lines = blocks[0].group("content").splitlines(keepends=True)
    meta = tomllib.loads("".join(line[2:] if line.startswith("# ") else line[1:] for line in lines))
    dependencies = meta.get("dependencies", [])
    if not isinstance(dependencies, list) or not all(isinstance(d, str) for d in dependencies):
        raise ValueError(f'dependencies must be a list of strings, such as ["{sdk_pin()}"]')
    table: Any = meta
    for name in ("tool", "tool.uv", "tool.uv.sources"):
        table = table.get(name.rpartition(".")[2], {})
        if not isinstance(table, dict):
            raise ValueError(f"{name} must be a table, as `[tool.uv.sources]` is")
    return meta


def sdk_pin() -> str:
    """The dependency an app written for this SDK pins, such as `cliquet-sdk>=0.1.2,<0.2`."""
    major, minor = (int(part) for part in __version__.split(".")[:2])
    return f"{SDK_DISTRIBUTION}>={__version__},<{major}.{minor + 1}"


def sdk_source_problem(source: str, sdk: Path | None) -> str | None:
    """Why uv could take the SDK of this `app.py` from a package index, or None if it can't.

    The SDK isn't on an index, and a package there with its name isn't this SDK. So
    the block must depend on `cliquet-sdk`, give it a plain `path` source, and not depend on
    `cliquet`. Nor may it have another `[tool.uv]` setting, such as `no-sources`, or a direct
    reference: a server refuses them. `sdk` is the local SDK's folder, for the line the message
    asks to add.
    """
    try:
        meta = read_script_metadata(source)
    except (ValueError, tomllib.TOMLDecodeError) as e:
        return f"app.py's `# /// script` block can't be read: {e}"
    if meta is None:
        return (
            "app.py has no `# /// script` block, so uv can't find the SDK. Start the file with "
            f'one that depends on "{sdk_pin()}", with a local source for it.'
        )
    names = required_names(meta)
    # Named after the import, but on PyPI it is somebody else's package.
    if "cliquet" in names:
        return (
            "app.py depends on `cliquet`, a package on PyPI that isn't this SDK. "
            f'Depend on "{sdk_pin()}" instead, with a local source for it.'
        )
    if SDK_DISTRIBUTION not in names:
        return (
            "app.py doesn't depend on the SDK. Add "
            f'"{sdk_pin()}" to the dependencies of its `# /// script` block.'
        )
    settings = _uv_settings(meta)
    sources = settings.get("sources", {})
    entries = [
        value for key, value in sources.items() if _requirement_name(key) == SDK_DISTRIBUTION
    ]
    # A path, and `editable` at most: a `marker` or an `extra` sends uv to an index where it fails.
    entry = entries[0] if len(entries) == 1 else None
    if isinstance(entry, dict) and "path" in entry and set(entry) <= {"path", "editable"}:
        return _elsewhere_problem(meta)
    folder = json.dumps(str(sdk)) if sdk is not None else '"/path/to/cliquet/packages/sdk"'
    # `cliquet` would fill in the folder itself, had it found one.
    unknown = (
        " Or set CLIQUET_SDK_PATH to the SDK's folder." if sdk is None and not settings else ""
    )
    return (
        f"app.py gives `{SDK_DISTRIBUTION}` no local folder, so uv would look for it on a "
        "package index, where the SDK isn't published. Add "
        f"`# {SDK_DISTRIBUTION} = {{ path = {folder}, editable = true }}` under "
        f"`# [tool.uv.sources]` in its `# /// script` block.{unknown}"
    )


def _elsewhere_problem(meta: dict[str, Any]) -> str | None:
    """Why the block would send uv elsewhere than PyPI and the SDK's folder, or None.

    A server's uv runs with its network and its files, so an app may not choose an index, a
    folder of wheels, a direct URL for a library, or to skip its sources. Its `sources` are
    replaced anyway.
    """
    settings = sorted(key for key in _uv_settings(meta) if key != "sources")
    if settings:
        return (
            f"app.py's [tool.uv] sets {', '.join(settings)}. Cliquet takes the SDK from its folder "
            "and every other library from PyPI: remove those settings."
        )
    for dependency in meta.get("dependencies", []):
        if "@" in str(dependency).split(";", 1)[0]:
            return (
                f"app.py depends on {dependency!r}, a direct reference. Cliquet takes every "
                "library from PyPI: depend on it by name and version."
            )
    return None


def lock_source_problem(lock: str) -> str | None:
    """Why uv could install the SDK from elsewhere than a folder by this `app.py.lock`, or None.

    uv installs what a lock says while its requirements match the block's, whatever source it
    gives a package. So a lock written while uv skipped the sources would take the SDK from an
    index.
    """
    try:
        packages = tomllib.loads(lock).get("package", [])
    except tomllib.TOMLDecodeError as e:
        return f"app.py.lock can't be read: {e}. Remove it, and uv writes it again."
    for package in packages if isinstance(packages, list) else [packages]:
        name = package.get("name") if isinstance(package, dict) else None
        if not isinstance(name, str) or _requirement_name(name) != SDK_DISTRIBUTION:
            continue
        source = package.get("source")
        if not isinstance(source, dict) or not {"editable", "directory"} & set(source):
            return (
                f"app.py.lock takes `{SDK_DISTRIBUTION}` from elsewhere than a local folder, "
                "such as a package index. Remove app.py.lock, and uv writes it again."
            )
    return None


# What makes uv take the SDK from an index whatever the block says: skipping its sources, or a
# configuration file that does. Any uv.toml or pyproject.toml uv finds counts, the app's folder's
# included, so uv reads none.
_SKIPPING_SOURCES = ("UV_NO_SOURCES", "UV_NO_SOURCES_PACKAGE", "UV_CONFIG_FILE")


def uv_environment() -> dict[str, str]:
    """This process's environment for uv, without what could make it take the SDK elsewhere."""
    kept = {key: value for key, value in os.environ.items() if key not in _SKIPPING_SOURCES}
    return kept | {"UV_NO_CONFIG": "1"}


def without_uv_settings(source: str) -> bool:
    """Whether app.py's `# /// script` block has no `[tool.uv]` settings, as the server keeps it.

    Its SDK has no source then. `cliquet` gives uv a copy that names the SDK's folder.
    """
    try:
        meta = read_script_metadata(source)
    except ValueError, tomllib.TOMLDecodeError:
        return False
    return meta is not None and not _uv_settings(meta)


def _uv_settings(meta: dict[str, Any]) -> dict[str, Any]:
    return meta.get("tool", {}).get("uv", {})


def required_names(meta: dict[str, Any]) -> set[str]:
    """The packages a script block depends on, by their names as uv compares them."""
    return {_requirement_name(one) for one in meta.get("dependencies", [])}


def _requirement_name(requirement: str) -> str:
    match = _REQUIREMENT_NAME.match(requirement)
    return re.sub(r"[-_.]+", "-", match.group(1)).lower() if match else ""


def load_app(path: str | Path, module_name: str = "app") -> LoadedApp:
    """Import an app module from its file, under `module_name`.

    Tests import the same file as `app`. Loading reuses that module when it is already
    imported, so the harness and the tests share the same functions.
    """
    path = Path(path).resolve()
    source = path.read_text()
    module = sys.modules.get(module_name)
    if module is not None:
        loaded_from = getattr(module, "__file__", None)
        if loaded_from is None or Path(loaded_from).resolve() != path:
            message = (
                f"the module name {module_name!r} is already used by {loaded_from}. "
                "Load this app under another name."
            )
            raise AppError([Problem(str(path), message)])
    else:
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            raise AppError([Problem(str(path), "this file can't be imported as a module")])
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            del sys.modules[module_name]
            raise
    apps = list({id(v): v for v in vars(module).values() if isinstance(v, App)}.values())
    if len(apps) != 1:
        found = "none" if not apps else ", ".join(a.name for a in apps)
        message = f'define exactly one App, such as `shop = App("shop", ...)` (found {found})'
        raise AppError([Problem(path.name, message)])
    return LoadedApp(apps[0], module, path, source)


def build_manifest(path: str | Path, module_name: str = "app") -> dict[str, Any]:
    """Load an app and return its manifest, or raise `AppError` listing every problem."""
    return manifest_of(load_app(path, module_name))


def manifest_of(loaded: LoadedApp) -> dict[str, Any]:
    app, file = loaded.app, loaded.path.name
    problems: list[Problem] = []
    script = _script(loaded.source, file, problems)
    description = inspect.getdoc(loaded.module) or ""
    if not description:
        message = (
            "add a docstring at the top of app.py, after the `# /// script` block: one "
            "sentence saying what the app keeps. Agents see it first."
        )
        problems.append(Problem(file, message))
    problems += check_clock(loaded.source, file)
    problems += check_markup(loaded.source, file)
    problems += check_randomness(loaded.source, file)
    problems += check_environment(loaded.source, file)
    problems += check_tests(loaded.path.parent, app.files)
    claimables = _claimables(app, file, problems)
    actions = [_action(app, spec, file, problems) for spec in app.actions]
    claimables += _effect_claimables(app, actions, file, problems)
    inbox, inbox_claimables = _inbox(app, actions, file, problems)
    claimables += inbox_claimables
    queries = [_query(app, spec.fn, spec.roles, file, problems) for spec in app.queries]
    invariants = [_invariant(spec.fn, spec.description, file, problems) for spec in app.invariants]
    views = [_view(app, spec.fn, spec.roles, file, problems, spec.title) for spec in app.views]
    title = _app_title(app, problems)
    _check_names(app, file, problems)
    if problems:
        # A model several tools use has the same problem in each: it is said once.
        raise AppError(list(dict.fromkeys(problems)))
    manifest = {
        "sdk_version": __version__,
        "name": app.name,
        "title": title,
        "description": description,
        "files": list(app.files),
        "roles": list(app.roles),
        "accent": app.accent,
        "icon": app.icon,
        "timezone": app.timezone,
        "language": app.language,
        "script": script,
        "actions": actions,
        "invariants": invariants,
        "queries": queries,
        "views": views,
    }
    # Only an app that declares a kind of item has an inbox: an app with none keeps its manifest.
    if inbox:
        manifest["inbox"] = inbox
    # Likewise, only an app that declares a kind, or an effect, or an inbox, has them.
    if claimables:
        manifest["claimables"] = claimables
        # Its queries and views list what they read of `SHOWN`, which only such an app builds:
        # a manifest without it, written before they did, has them all built.
        manifest["reads_listed"] = True
        definitions = _definitions(loaded.source)
        for spec, entry in zip([*app.queries, *app.views], [*queries, *views], strict=True):
            reads = _reads(_name(spec.fn), definitions)
            if reads:
                entry["reads"] = reads
    return manifest


_FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)


def _definitions(source: str) -> dict[str, list[ast.stmt]]:
    """The functions and classes the app's module defines at its top level, by name: those
    the same name defines again too."""
    definitions: dict[str, list[ast.stmt]] = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            definitions.setdefault(node.name, []).append(node)
    return definitions


def _reads(name: str, definitions: Mapping[str, list[ast.stmt]]) -> list[str]:
    """What the query or the view `name` reads of `SHOWN`, sorted: any attribute of that name,
    or `getattr` with that name written out, in its code or in that of the module's functions
    and classes it names, followed through those they name. Its context is its first
    parameter, and in a function of the module it is handed to, the parameter that receives
    it. Counting too much only builds more, so it is all of them when its code isn't found, or
    when the context goes anywhere else, such as into a screen, a class or a lambda."""
    first = [_parameters(one)[0] for one in definitions.get(name, []) if _parameters(one)]
    if not first:
        return list(SHOWN)
    found: set[str] = set()
    todo: list[tuple[str, frozenset[str]]] = [(name, frozenset(first))]
    done: set[tuple[str, frozenset[str]]] = set()
    while todo:
        item = todo.pop()
        if item in done:
            continue
        done.add(item)
        for definition in definitions[item[0]]:
            for node in ast.walk(definition):
                attribute = _read_attribute(node)
                if attribute in SHOWN:
                    found.add(attribute)
                elif isinstance(node, ast.Name) and node.id in definitions:
                    todo.append((node.id, frozenset()))
            handed = _handed(definition, item[1], definitions)
            if handed is None:
                return list(SHOWN)
            todo += handed
    return sorted(found)


def _parameters(node: ast.AST) -> list[str]:
    """The names of a function's parameters that may be given by position, or none for what
    isn't a function."""
    if not isinstance(node, _FUNCTION):
        return []
    return [one.arg for one in [*node.args.posonlyargs, *node.args.args]]


def _read_attribute(node: ast.AST) -> str | None:
    """The attribute `node` reads by name: `x.name`, or `getattr(x, "name")`."""
    if isinstance(node, ast.Attribute):
        return node.attr
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and isinstance(node.args[1].value, str)
    ):
        return node.args[1].value
    return None


def _handed(
    definition: ast.stmt, contexts: frozenset[str], definitions: Mapping[str, list[ast.stmt]]
) -> list[tuple[str, frozenset[str]]] | None:
    """The module's functions a definition hands its `contexts` to, each with the names of the
    parameters that receive them, or None when a context goes where the scan can't follow it:
    anywhere but an attribute read by name, or a function of the module."""
    if not contexts:
        return []
    followed: set[int] = set()
    handed: list[tuple[str, frozenset[str]]] = []
    for node in ast.walk(definition):
        if isinstance(node, ast.Attribute):
            followed.add(id(node.value))
        elif isinstance(node, ast.Call) and _read_attribute(node) is not None:
            followed.add(id(node.args[0]))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            receivers = _receivers(node, contexts, definitions.get(node.func.id, []))
            if receivers is None:
                continue
            followed.update(id(one) for one in [*node.args, *(k.value for k in node.keywords)])
            if receivers:
                handed.append((node.func.id, receivers))
    lost = [
        node
        for node in ast.walk(definition)
        if isinstance(node, ast.Name)
        and isinstance(node.ctx, ast.Load)
        and node.id in contexts
        and id(node) not in followed
    ]
    return None if lost else handed


def _receivers(
    call: ast.Call, contexts: frozenset[str], functions: list[ast.stmt]
) -> frozenset[str] | None:
    """The parameters of the module's functions `functions` that receive one of the `contexts`
    in `call`, or None when it can't be told, such as for a class, a starred argument or one
    caught by `*args` or `**kwargs`."""
    if not functions or not all(isinstance(one, _FUNCTION) for one in functions):
        return None
    receivers: set[str] = set()
    for function in functions:
        assert isinstance(function, _FUNCTION)
        positional = _parameters(function)
        by_name = {one.arg for one in function.args.kwonlyargs} | set(positional)
        for index, argument in enumerate(call.args):
            if isinstance(argument, ast.Starred):
                return None
            if isinstance(argument, ast.Name) and argument.id in contexts:
                if index >= len(positional):
                    return None
                receivers.add(positional[index])
        for given in call.keywords:
            if given.arg is None:
                return None
            if isinstance(given.value, ast.Name) and given.value.id in contexts:
                if given.arg not in by_name:
                    return None
                receivers.add(given.arg)
    return frozenset(receivers)


def arguments_model(fn: Callable[..., Any], context: type) -> type[BaseModel]:
    """The pydantic model of a function's arguments, after `ctx`. Raises `AppError`."""
    problems: list[Problem] = []
    where = _where(fn, "app.py")
    sig = _signature(fn, context, where, problems)
    model = _arguments(fn, sig, where, problems) if sig else None
    if problems or model is None:
        raise AppError(problems)
    return model


def _name(fn: Callable[..., Any]) -> str:
    return getattr(fn, "__name__", repr(fn))


def _where(fn: Callable[..., Any], file: str) -> str:
    code = getattr(fn, "__code__", None)
    line = f":{code.co_firstlineno}" if code else ""
    return f"{file}{line} {_name(fn)}"


_RETURN_ADAPTERS: weakref.WeakKeyDictionary[Callable[..., Any], TypeAdapter[Any]] = (
    weakref.WeakKeyDictionary()
)


def return_adapter(fn: Callable[..., Any]) -> TypeAdapter[Any]:
    """The adapter of what an action or a query returns, made once per function.

    The manifest's `output_schema` and the JSON callers get both come from it.
    """
    try:
        adapter = _RETURN_ADAPTERS.get(fn)
    except TypeError:  # not weak-referenceable or not hashable: build it each time
        return _make_return_adapter(fn)
    if adapter is None:
        adapter = _RETURN_ADAPTERS[fn] = _make_return_adapter(fn)
    return adapter


def _make_return_adapter(fn: Callable[..., Any]) -> TypeAdapter[Any]:
    annotation = inspect.signature(fn, eval_str=True).return_annotation
    if annotation is inspect.Signature.empty:
        raise TypeError(f"{_name(fn)} has no return annotation: annotate what it returns")
    return TypeAdapter(annotation)


def _script(source: str, file: str, problems: list[Problem]) -> dict[str, Any] | None:
    try:
        meta = read_script_metadata(source)
    except (ValueError, tomllib.TOMLDecodeError) as e:
        problems.append(Problem(file, f"the `# /// script` block can't be read: {e}"))
        return None
    if meta is None:
        message = (
            "start the file with a PEP 723 block that pins the SDK: "
            f'`# /// script`, `# dependencies = ["{sdk_pin()}"]`, `# ///`'
        )
        problems.append(Problem(file, message))
        return None
    if SDK_DISTRIBUTION not in required_names(meta):
        message = f'add the SDK to the block\'s dependencies, such as "{sdk_pin()}"'
        problems.append(Problem(file, message))
    return meta


def _signature(
    fn: Callable[..., Any], context: type, where: str, problems: list[Problem]
) -> inspect.Signature | None:
    try:
        sig = inspect.signature(fn, eval_str=True)
    except Exception as e:
        problems.append(Problem(where, f"its signature can't be read: {e}"))
        return None
    params = list(sig.parameters.values())
    positional = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    if not params or params[0].kind not in positional:
        problems.append(Problem(where, f"take `ctx: {context.__name__}` as the first argument"))
        return None
    if params[0].annotation is not context:
        message = f"annotate the first argument as `{params[0].name}: {context.__name__}`"
        problems.append(Problem(where, message))
    return sig


def _arguments(
    fn: Callable[..., Any], sig: inspect.Signature, where: str, problems: list[Problem]
) -> type[BaseModel] | None:
    fields: dict[str, Any] = {}
    ok = True
    for p in list(sig.parameters.values())[1:]:
        if p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            problems.append(Problem(where, f"`{p}`: name each argument instead"))
            ok = False
        elif p.kind is inspect.Parameter.POSITIONAL_ONLY:
            problems.append(Problem(where, f"`{p.name}` must not be positional-only"))
            ok = False
        elif p.annotation is p.empty:
            problems.append(Problem(where, f"annotate `{p.name}` with its type"))
            ok = False
        else:
            fields[p.name] = (p.annotation, ... if p.default is p.empty else p.default)
    if not ok:
        return None
    try:
        model = create_model(f"{_name(fn)}_arguments", __config__=_ARGUMENTS, **fields)
        model.model_json_schema()
        model.model_json_schema(by_alias=False)  # the check of names reads it
    except Exception as e:
        problems.append(Problem(where, f"its arguments can't be described as JSON: {e}"))
        return None
    return model


def _description(fn: Callable[..., Any], where: str, problems: list[Problem]) -> str:
    doc = inspect.getdoc(fn)
    if not doc:
        problems.append(Problem(where, "add a docstring: it is the tool's description for agents"))
        return ""
    return doc


def _effective_roles(app: App, roles: tuple[str, ...] | None) -> list[str] | None:
    """The roles that may use a function. None means anyone: the app declares no roles."""
    if not app.roles:
        return None
    if roles is None:
        return list(app.roles) if len(app.roles) == 1 else []
    return [r for r in app.roles if r in roles]


def _roles(
    app: App, roles: tuple[str, ...] | None, where: str, problems: list[Problem]
) -> list[str] | None:
    if not app.roles:
        if roles is not None:
            message = "the app declares no roles. Declare them in App(roles=[...]) or drop roles="
            problems.append(Problem(where, message))
        return None
    if roles is None:
        if len(app.roles) > 1:
            message = (
                f"the app has several roles ({', '.join(app.roles)}). "
                "Say which may use it with roles=[...]"
            )
            problems.append(Problem(where, message))
        return _effective_roles(app, roles)
    if not roles:
        problems.append(Problem(where, "roles=[] lets nobody use it. Name at least one role."))
    for role in roles:
        if role not in app.roles:
            message = f"role {role!r} is not declared in App (roles: {', '.join(app.roles)})"
            problems.append(Problem(where, message))
    return _effective_roles(app, roles)


def _action(app: App, spec: ActionSpec, file: str, problems: list[Problem]) -> dict[str, Any]:
    fn = spec.fn
    where = _where(fn, file)
    sig = _signature(fn, ActionContext, where, problems)
    schema, names = _input_schema(fn, sig, where, file, problems)
    file_argument = _file_argument(schema, where, problems)
    output = None
    if sig:
        result = sig.return_annotation
        if result is sig.empty:
            message = "annotate what it returns: `-> None`, or a model such as `-> Imported`"
            problems.append(Problem(where, message))
        elif result is not None:
            output = _output_schema(fn, where, file, problems)
            problems += check_result(result, file)
    action = {
        "name": _name(fn),
        "description": _description(fn, where, problems),
        "roles": _roles(app, spec.roles, where, problems),
        "destructive": spec.destructive,
        "input_schema": schema,
        "output_schema": output,
        # The argument that is a file the person uploads, by its name in the schema, or None.
        "file_argument": file_argument,
    }
    claimed = _claims(app, spec.claims, schema, names, where, problems)
    # Only an action that claims something says so: an app that claims nothing keeps its
    # manifest.
    if claimed:
        action["claims"] = claimed
    completed = _completes(app, spec.completes, schema, names, where, problems)
    # Likewise, only an action that completes something says so.
    if completed:
        action["completes"] = completed
    # And only an effect says it is one, with its key: the argument whose value names it.
    if spec.effect is not None:
        action["effect"] = {"key": _effect_key(spec.effect, schema, names, where, problems)}
    return action


def _effect_key(
    effect: Effect,
    schema: dict[str, Any] | None,
    names: dict[str, str],
    where: str,
    problems: list[Problem],
) -> str | None:
    """The name in its schema of the argument an effect's `key` names, by its Python name or
    its alias, or None for one it doesn't have. It must be plain text."""
    unknown = (
        f"key={effect.key!r} names no argument of it. Name the argument whose value names "
        "the event, such as `decision` for `decision: str`."
    )
    not_text = (
        f"its key, `{effect.key}`, isn't plain text: an effect's key is its name and the "
        "argument's value, such as tell_customer:d-7. Type it as `str`, a `Literal` or an "
        "enum of strings, without None, or key it by another argument."
    )
    return _text_argument(effect.key, schema, names, where, problems, unknown, not_text)


def _effect_claimables(
    app: App, actions: list[dict[str, Any]], file: str, problems: list[Problem]
) -> list[dict[str, Any]]:
    """The claimable of each effect, named after it, for its roles, which the agent that asked
    for it holds while it performs it, and which is claimed once. Its name is a plain word, as
    a kind's, and none the app declares, and its length is within a claim's."""
    declared = {kind.name for kind in app.claimables}
    kinds = []
    for spec, action in zip(app.actions, actions, strict=True):
        if spec.effect is None:
            continue
        name, where = action["name"], _where(spec.fn, file)
        problem = kind_name_problem(name)
        if problem is not None:
            message = (
                f"an effect's name makes its keys, such as {name}:d-7, so it is a plain word: "
                "lower-case letters, digits and _, starting with a letter. Rename the function."
            )
            problems.append(Problem(where, message))
        if any(name in kinds for kinds in action.get("completes", {}).values()):
            message = (
                f"it completes itself, {name}: an effect is done once its agent reports it. "
                "Complete it from another action, such as one that withdraws the event."
            )
            problems.append(Problem(where, message))
        if name in declared:
            message = (
                f"a kind of claim is named {name!r} too. Rename one: an effect's keys are its own."
            )
            problems.append(Problem(where, message))
        minutes = spec.effect.minutes
        # A kind's None is its default, but an effect's default is `App.effect`'s own.
        problem = (
            "minutes=None isn't a whole number of minutes. Give one, or leave it out."
            if minutes is None
            else lengths_problem(minutes, None)
        )
        if problem is not None:
            problems.append(Problem(where, problem))
            longest = None
        else:
            minutes, longest = lengths(minutes, None)
        kinds.append(
            {
                "name": name,
                "description": next(iter(action["description"].splitlines()), ""),
                "roles": action["roles"],
                "minutes": minutes,
                "max_minutes": longest,
                "once": True,
            }
        )
    return kinds


def _claimables(app: App, file: str, problems: list[Problem]) -> list[dict[str, Any]]:
    """The kinds of keys the app's agents may claim, as `App.claimable` declared them, each
    with the roles that may claim it and its lengths, defaults filled in."""
    kinds = []
    for kind in app.claimables:
        where = f"{file} claimable {kind.name!r}"
        problem = kind_name_problem(kind.name)
        if problem is not None:
            problems.append(Problem(where, problem))
        if not isinstance(kind.description, str) or not kind.description.strip():
            message = (
                "describe what its values are in one line, for agents, such as "
                '"A customer request, by its id as `requests` lists it"'
            )
            problems.append(Problem(where, message))
        problem = lengths_problem(kind.minutes, kind.max_minutes)
        if problem is not None:
            problems.append(Problem(where, problem))
            minutes, longest = kind.minutes, kind.max_minutes
        else:
            minutes, longest = lengths(kind.minutes, kind.max_minutes)
        kinds.append(
            {
                "name": kind.name,
                "description": kind.description,
                "roles": _roles(app, kind.roles, where, problems),
                "minutes": minutes,
                "max_minutes": longest,
            }
        )
    names = [kind.name for kind in app.claimables if isinstance(kind.name, str)]
    for name in _repeated(names):
        problems.append(Problem(file, f"two kinds of claim are named {name!r}. Rename one."))
    return kinds


def _inbox(
    app: App, actions: list[dict[str, Any]], file: str, problems: list[Problem]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The kinds of item the app's inbox takes, as `App.inbox_kind` declared them, and the
    claimable of each, for its roles, with a claim's default lengths. A kind's name is a plain
    word, and no other kind's, nor an effect's."""
    taken = {kind.name for kind in app.claimables}
    effects = {_name(spec.fn) for spec in app.actions if spec.effect is not None}
    kinds, claimables = [], []
    for kind in app.inbox_kinds:
        where = f"{file} inbox kind {kind.name!r}"
        problem = kind_name_problem(kind.name)
        if problem is not None:
            problems.append(Problem(where, problem))
        for other, names in (("a kind of claim", taken), ("an effect", effects)):
            if kind.name in names:
                message = f"{other} is named {kind.name!r} too. Rename one: its keys are its own."
                problems.append(Problem(where, message))
        if not isinstance(kind.description, str) or not kind.description.strip():
            message = (
                "describe what an item is in one line, for agents, such as "
                '"A helpdesk ticket, as the helpdesk sent it"'
            )
            problems.append(Problem(where, message))
        if not app.roles:
            message = (
                "the app declares no roles, and an inbox kind names who adds its items and who "
                'handles them. Declare them in App(roles=[...]), such as ["collector", "intake"].'
            )
            problems.append(Problem(where, message))
        add = _inbox_roles(app, "add", kind.add, where, problems)
        roles = _inbox_roles(app, "roles", kind.roles, where, problems)
        handler = _handler(app, kind, add, actions, where, problems)
        kinds.append(
            {
                "name": kind.name,
                "description": kind.description,
                "add": add,
                "roles": roles,
                "wait_minutes": _wait_minutes(kind.wait, where, problems),
                "handler": handler,
            }
        )
        claimables.append(
            {
                "name": kind.name,
                "description": kind.description,
                "roles": roles,
                "minutes": DEFAULT_MINUTES,
                "max_minutes": DEFAULT_MAX_MINUTES,
                "inbox": True,
            }
        )
    names = [kind.name for kind in app.inbox_kinds if isinstance(kind.name, str)]
    for name in _repeated(names):
        problems.append(Problem(file, f"two kinds of item are named {name!r}. Rename one."))
    return kinds, claimables


def _inbox_roles(
    app: App, word: str, roles: tuple[str, ...] | None, where: str, problems: list[Problem]
) -> list[str]:
    """The roles an inbox kind's `add` or `roles`, the `word`, names, in the app's order: at
    least one, each declared, or none in an app without roles, which can have no inbox."""
    if not app.roles:
        return []  # the kind's own problem, said once
    roles = roles or ()
    if not roles:
        message = f"{word}=[] names no role. Name at least one of {', '.join(app.roles)}."
        problems.append(Problem(where, message))
    for role in roles:
        if role not in app.roles:
            message = (
                f"role {role!r} in {word}= is not declared in App (roles: {', '.join(app.roles)})"
            )
            problems.append(Problem(where, message))
    return [role for role in app.roles if role in roles]


def _wait_minutes(wait: object, where: str, problems: list[Problem]) -> int | None:
    """How long an inbox kind's item waits before it needs someone, in whole minutes from 0 to
    30 days, or None with a problem."""
    minute = timedelta(minutes=1)
    if isinstance(wait, timedelta) and not wait % minute and is_wait_minutes(wait // minute):
        return wait // minute
    message = (
        f"wait={wait!r} isn't a whole number of minutes from 0 to 30 days. Give a timedelta "
        "within those, such as timedelta(hours=4), or leave wait out for a day."
    )
    problems.append(Problem(where, message))
    return None


def _handler(
    app: App,
    kind: InboxKind,
    add: list[str],
    actions: list[dict[str, Any]],
    where: str,
    problems: list[Problem],
) -> str | None:
    """The name of an inbox kind's handler, or None when it has none: one of the app's actions,
    not an effect, that takes the item alone, as `item: InboxItem`, may be called by every role
    in `add`, since it runs as the caller that added one, and doesn't complete its own
    kind, since its kept call completes the item already."""
    if kind.handler is None:
        return None
    name = _name(kind.handler)
    spec = app.find_action(kind.handler)
    if spec is None:
        message = (
            f"handler={name} isn't one of this app's actions. Pass a function decorated with "
            f"@{app.name}.action, or leave handler out."
        )
        problems.append(Problem(where, message))
        return None
    if spec.effect is not None:
        message = (
            f"handler={name} is an effect, which an agent performs outside. Pass an action that "
            "applies the item to the data, or leave handler out."
        )
        problems.append(Problem(where, message))
    action = next(one for one, of in zip(actions, app.actions, strict=True) if of is spec)
    problem = _handler_argument_problem(spec.fn)
    if problem is not None:
        problems.append(Problem(where, f"handler={name} {problem}"))
    missing = [role for role in add if role not in (action["roles"] or ())]
    if missing:
        message = (
            f"handler={name} isn't for {', '.join(missing)}, which may add items, and a handler "
            "runs as the caller that added the item. Give it those roles, or take them out of add."
        )
        problems.append(Problem(where, message))
    if any(kind.name in kinds for kinds in action.get("completes", {}).values()):
        message = (
            f"handler={name} completes {kind.name}, its own kind: its kept call completes the "
            "item already. Take the kind out of its completes."
        )
        problems.append(Problem(where, message))
    return name


def _handler_argument_problem(fn: Callable[..., Any]) -> str | None:
    """Why an action can't take an inbox item, or None when it takes it alone, as
    `item: InboxItem`, with no default. A signature that can't be read is the action's own
    problem."""
    try:
        parameters = list(inspect.signature(fn, eval_str=True).parameters.values())[1:]
    except Exception:
        return None
    if len(parameters) != 1:
        return (
            f"takes {len(parameters)} arguments besides ctx, and a handler takes the item alone. "
            "Give it one, `item: InboxItem`, from cliquet."
        )
    (one,) = parameters
    if one.annotation is not InboxItem or one.default is not one.empty:
        return (
            f"takes `{one.name}` as something else than the item. Annotate it "
            f"`{one.name}: InboxItem`, from cliquet, with no default."
        )
    return None


def _claims(
    app: App,
    claims: object,
    schema: dict[str, Any] | None,
    names: dict[str, str],
    where: str,
    problems: list[Problem],
) -> dict[str, str]:
    """The arguments an action claims, by their names in its schema, each with its kind's
    name. `claims` names each by its Python name or its alias, and `names` maps the Python
    names to the schema's. Each must be plain text, and each kind one this app declares."""
    if not claims:
        return {}
    example = 'such as claims={"request": REQUEST}, where REQUEST = app.claimable(...)'
    if not isinstance(claims, Mapping):
        message = f"claims= maps its arguments to the kinds the app declares, {example}"
        problems.append(Problem(where, message))
        return {}
    claimed = {}
    for argument, kind in claims.items():
        key = _key_argument("claims", argument, schema, names, where, problems)
        if _effect(app, kind):
            message = (
                f"it claims `{argument}` as the effect {_name(kind)}, whose keys are claimed only "
                f"once the change asking for one is kept, or with take_claim. Claim a kind this "
                f"app declares, {example}."
            )
            problems.append(Problem(where, message))
        elif not _declared(app, kind):
            what = _undeclared(kind)
            message = f"it claims `{argument}` as {what}. Pass a kind this app declares, {example}."
            problems.append(Problem(where, message))
        elif key in claimed:
            message = f"it claims `{key}` twice, by its name and its alias. Claim it once."
            problems.append(Problem(where, message))
        elif key is not None:
            claimed[key] = kind.name
    return claimed


def _completes(
    app: App,
    completes: object,
    schema: dict[str, Any] | None,
    names: dict[str, str],
    where: str,
    problems: list[Problem],
) -> dict[str, list[str]]:
    """The arguments whose keys an action completes, by their names in its schema, each with
    the names of its kinds, sorted, once each. `completes` names each argument as `claims`
    does, with one kind or a list of them, each one this app declares or one of its effects,
    named after it."""
    if not completes:
        return {}
    example = (
        'such as completes={"request": INVESTIGATION} or {"request": [DECISION, INVESTIGATION]}, '
        "where INVESTIGATION = app.claimable(...), or an effect's function"
    )
    if not isinstance(completes, Mapping):
        message = f"completes= maps its arguments to the kinds the app declares, {example}"
        problems.append(Problem(where, message))
        return {}
    completed: dict[str, list[str]] = {}
    for argument, given in completes.items():
        key = _key_argument("completes", argument, schema, names, where, problems)
        kinds = list(given) if isinstance(given, list | tuple) else [given]
        undeclared = [kind for kind in kinds if not _declared(app, kind) and not _effect(app, kind)]
        if not kinds:
            message = f"it completes `{argument}` as no kind. Name one at least, {example}."
            problems.append(Problem(where, message))
        elif undeclared:
            what = _undeclared(undeclared[0])
            message = (
                f"it completes `{argument}` as {what}. Pass a kind this app declares, or a "
                f"list of them, {example}."
            )
            problems.append(Problem(where, message))
        elif key in completed:
            message = f"it completes `{key}` twice, by its name and its alias. Name it once."
            problems.append(Problem(where, message))
        elif key is not None:
            named = [_name(kind) if _effect(app, kind) else kind.name for kind in kinds]
            # A kind's name that isn't text is the kind's own problem, said once.
            if all(isinstance(name, str) for name in named):
                completed[key] = sorted(set(named))
    return completed


def _key_argument(
    word: str,
    argument: object,
    schema: dict[str, Any] | None,
    names: dict[str, str],
    where: str,
    problems: list[Problem],
) -> str | None:
    """The name in its schema of an argument that `claims` or `completes`, the `word`, names
    by its Python name or its alias, or None for one it doesn't have. It must be plain text."""
    unknown = (
        f"{word}={{{argument!r}: ...}} names no argument of it. Name the argument whose "
        "value is a key, such as `request` for `request: str`."
    )
    not_text = (
        f"it {word} `{argument}`, which isn't plain text: a key is its kind and the "
        "argument's value, such as request:r-12. Type it as `str`, a `Literal` or an "
        f"enum of strings, without None, or {word.removesuffix('s')} another argument."
    )
    return _text_argument(argument, schema, names, where, problems, unknown, not_text)


def _text_argument(
    argument: object,
    schema: dict[str, Any] | None,
    names: dict[str, str],
    where: str,
    problems: list[Problem],
    unknown: str,
    not_text: str,
) -> str | None:
    """The name in its schema of the argument named `argument`, by its Python name or its
    alias, or None for one it doesn't have, with the problem `unknown`. One that isn't plain
    text has the problem `not_text`."""
    if schema is None:
        return None  # its arguments' own problem, said once
    properties = properties_of(schema)
    key = None
    if isinstance(argument, str):
        key = ({name: name for name in properties} | names).get(argument)
    if key is None:
        problems.append(Problem(where, unknown))
    elif not is_text_schema(properties[key], schema.get("$defs")):
        problems.append(Problem(where, not_text))
    return key


def _declared(app: App, kind: object) -> bool:
    """Whether `kind` is one this app declared, a kind of claim or of item, by identity."""
    declared = [*app.claimables, *app.inbox_kinds]
    return isinstance(kind, Claimable) and any(kind is one for one in declared)


def _effect(app: App, fn: object) -> bool:
    """Whether `fn` is the function of one of this app's effects."""
    spec = app.find_action(fn)
    return spec is not None and spec.effect is not None


def _undeclared(kind: object) -> str:
    """What a kind an action names, that the app didn't declare, is."""
    if isinstance(kind, Claimable):
        return f"the kind {kind.name!r}, which this app didn't declare"
    if callable(kind):
        return f"the function {getattr(kind, '__name__', '')!r}, which isn't a kind"
    return f"{kind!r}, which isn't a kind"


# What a file argument's description ends with, for the agent: the reference to pass. It is
# kept in the manifest, so it holds on every server: one with no upload page refuses
# ask_for_file at an app's own address, and the person's endpoint relays it.
FILE_TOLD = (
    "A file the person uploads: pass the reference ask_for_file gave for it, so you never "
    "copy the file's contents."
)


def _file_argument(
    schema: dict[str, Any] | None, where: str, problems: list[Problem]
) -> str | None:
    """The name of the action's argument that is a file, by its schema, or None. Its
    description says how to pass it. A file anywhere else in the arguments, or a second one,
    is refused."""
    properties = properties_of(schema)
    files = [name for name, one in properties.items() if is_file_schema(one)]
    others = {name: one for name, one in properties.items() if name not in files}
    if holds_file(others) or holds_file((schema or {}).get("$defs", {})):
        problems.append(Problem(where, _NESTED_FILE))
    if len(files) > 1:
        message = (
            f"it takes {len(files)} files ({', '.join(files)}), and an action takes one at most: "
            "split it into several actions, or let the person upload one file that holds them all"
        )
        problems.append(Problem(where, message))
    if len(files) != 1:
        return None
    told = properties[files[0]]
    told["description"] = " ".join(filter(None, [told.get("description", ""), FILE_TOLD]))
    return files[0]


# Why a file may be no part of a value, nor what a query or a view takes, nor any result.
_NESTED_FILE = (
    "a File is an action's own argument, such as `statement: File`, never part of a model, a "
    "list or a dict, nor what a query or a view takes, nor a result: the person uploads one file "
    "for one call"
)


def _no_file(schema: dict[str, Any] | None, where: str, problems: list[Problem]) -> None:
    """Refuse a file in what a query or a view takes, or in what a function returns."""
    if holds_file(schema):
        problems.append(Problem(where, _NESTED_FILE))


def _input_schema(
    fn: Callable[..., Any],
    sig: inspect.Signature | None,
    where: str,
    file: str,
    problems: list[Problem],
) -> tuple[dict[str, Any] | None, dict[str, str]]:
    """The JSON schema of what a function takes, by alias, once its arguments' names and its
    models' fields are checked, or None with a problem; and each argument's name in the schema,
    by its Python name."""
    model = _arguments(fn, sig, where, problems) if sig else None
    if model is None:
        _argument_names(sig, None, where, problems)
        return None, {}
    schema = model.model_json_schema()
    _argument_names(sig, schema, where, problems)
    twin = model.model_json_schema(by_alias=False)
    _field_names(schema, twin, file, problems, arguments=True)
    # A function's arguments are the top's properties, in the same order in both, unless two
    # share an alias.
    properties, twins = properties_of(schema), properties_of(twin)
    same = len(twins) == len(properties)
    return schema, dict(zip(twins, properties, strict=True)) if same else {}


def _argument_names(
    sig: inspect.Signature | None,
    schema: dict[str, Any] | None,
    where: str,
    problems: list[Problem],
) -> None:
    """Refuse an argument named, in Python or by its alias in `schema`, with Cliquet's prefix,
    or by a name some MCP clients refuse. Its Python name counts too, since an agent may send
    it."""
    if sig is None:
        return
    properties = properties_of(schema)
    used = set(list(sig.parameters)[1:]) | set(properties)
    for name in sorted(filter(reserved, used)):
        message = f"`{name}` starts with {PREFIX}, {KEPT}. Rename the argument."
        problems.append(Problem(where, message))
    for name in sorted(used):
        named = "the argument" if name in sig.parameters else "the argument's alias"
        # An aliased argument's wording comes from its alias, which renaming it keeps.
        keep = _keep(_wording(schema or {}, name)) if name in properties else ""
        problem = _name_problem(name, named, keep, longest=MAX_KEY)
        if problem is not None:
            problems.append(Problem(where, problem))


def _query(
    app: App,
    fn: Callable[..., Any],
    roles: tuple[str, ...] | None,
    file: str,
    problems: list[Problem],
) -> dict[str, Any]:
    where = _where(fn, file)
    sig = _signature(fn, QueryContext, where, problems)
    schema, _ = _input_schema(fn, sig, where, file, problems)
    _no_file(schema, where, problems)
    output = None
    if sig:
        result = sig.return_annotation
        if result is sig.empty or result is None:
            message = "annotate what it returns, such as `-> list[MonthTotal]`"
            problems.append(Problem(where, message))
        else:
            output = _output_schema(fn, where, file, problems)
            problems += check_result(result, file)
    return {
        "name": _name(fn),
        "description": _description(fn, where, problems),
        "roles": _roles(app, roles, where, problems),
        "input_schema": schema,
        "output_schema": output,
    }


def _output_schema(
    fn: Callable[..., Any], where: str, file: str, problems: list[Problem]
) -> dict[str, Any] | None:
    """The JSON schema of what an action or a query returns, by alias, once its models' fields
    are checked, or None with a problem. A field of the result itself may not start with
    `app_`, which is kept for Cliquet's own names."""
    try:
        adapter = return_adapter(fn)
        schema = adapter.json_schema(mode="serialization")
        twin = adapter.json_schema(mode="serialization", by_alias=False)
    except Exception as e:
        problems.append(Problem(where, f"its result can't be described as JSON: {e}"))
        return None
    _field_names(schema, twin, file, problems, result=True)
    _no_file(schema, where, problems)
    return schema


def _invariant(
    fn: Callable[..., Any], description: str, file: str, problems: list[Problem]
) -> dict[str, Any]:
    where = _where(fn, file)
    sig = _signature(fn, InvariantContext, where, problems)
    if sig:
        if len(sig.parameters) != 1:
            problems.append(Problem(where, "an invariant takes only `ctx: InvariantContext`"))
        if sig.return_annotation != list[str]:
            message = "annotate `-> list[str]`: the problems found, empty when the data is valid"
            problems.append(Problem(where, message))
    if not description.strip():
        problems.append(Problem(where, 'describe the rule in one line: @app.invariant("...")'))
    return {"name": _name(fn), "description": description}


def _view(
    app: App,
    fn: Callable[..., Any],
    roles: tuple[str, ...] | None,
    file: str,
    problems: list[Problem],
    title: str | None,
) -> dict[str, Any]:
    """A view's entry. Its layout isn't here: it depends on the data and its arguments."""
    where = _where(fn, file)
    sig = _signature(fn, QueryContext, where, problems)
    schema, _ = _input_schema(fn, sig, where, file, problems)
    _no_file(schema, where, problems)
    if sig:
        if sig.return_annotation is not Screen:
            message = "annotate `-> Screen`: the screen it lays out, from cliquet"
            problems.append(Problem(where, message))
        for p in list(sig.parameters.values())[1:]:
            if p.default is p.empty:
                message = (
                    f"give `{p.name}` a default: a view opens from the app's tabs with no "
                    "arguments, such as `month: Month | None = None`"
                )
                problems.append(Problem(where, message))
    if title is not None:
        problem = title_problem(title)
        if problem is not None:
            problems.append(Problem(where, problem))
    return {
        "name": _name(fn),
        # The wording of its tab, or None: the tab then reads as the name.
        "title": _title(title) if isinstance(title, str) else None,
        "description": _description(fn, where, problems),
        "roles": _roles(app, roles, where, problems),
        "input_schema": schema,
    }


def _check_names(app: App, file: str, problems: list[Problem]) -> None:
    tools = [_name(s.fn) for s in [*app.actions, *app.queries, *app.views]]
    # What is left of a full name for a view's tool, after the app's: an action and a query
    # are functions a program calls, not tools.
    room = MAX_FULL_NAME - len(full_name(app.name, ""))
    for spec in [*app.actions, *app.queries, *app.views]:
        name, where = _name(spec.fn), _where(spec.fn, file)
        keep = ""
        if isinstance(spec, ViewSpec):
            # The tab's wording until now: the name, as a page shows it.
            keep = _keep(_label(name), view=True)
        problem = _name_problem(name, "the function", keep)
        if problem is not None:
            problems.append(Problem(where, problem))
        if isinstance(spec, ViewSpec) and len(name) > room:
            full = full_name(app.name, name)
            # The app's name already leaves room for Cliquet's own tools: shorten the longer one.
            if len(app.name) > len(name):
                shorten = (
                    f"Shorten the app's name, the longer of the two, to at most "
                    f"{len(app.name) - (len(full) - MAX_FULL_NAME)} characters, or the function's"
                )
            else:
                shorten = "Shorten the function's name"
            message = (
                f"the name is too long. Some MCP clients accept a tool's full name only up to "
                f"{MAX_FULL_NAME} characters, and {full} is {len(full)}. {shorten} to at most "
                f"{room} characters."
            )
            problems.append(Problem(where, message))
    for name in _repeated(tools):
        message = f"two actions, queries or views are named {name!r}. Rename one."
        problems.append(Problem(file, message))
    for name in sorted(filter(reserved, set(tools))):
        message = f"{name!r} starts with {PREFIX}, {KEPT}. Rename the function."
        problems.append(Problem(file, message))
    for description in _repeated([rule.description for rule in app.invariants]):
        message = f"two invariants are described as {description!r}. Make each description unique."
        problems.append(Problem(file, message))


def _repeated(names: list[str]) -> list[str]:
    """The names given more than once, each once, sorted."""
    return sorted({name for name in names if names.count(name) > 1})
