"""Python types for JSON schemas: what a program reads and passes, and the records it names."""

from typing import Any

from cliquet.schema_types import ANY, INT, NONE, STR, Literal, Named, Types, note, render, union


def test_json_schema_gives_python_types() -> None:
    types = Types()
    assert types.of({"type": "string", "format": "date"}) == STR
    assert types.of({"type": "integer"}) == INT
    assert types.of({"type": "null"}) == NONE
    assert types.of({}) == ANY
    assert types.of({"not": {"type": "string"}}) == ANY
    assert render(types.of({"enum": ["a", "b", None]})) == 'Literal["a", "b"] | None'
    assert render(types.of({"const": 3})) == "Literal[3]"
    # A decimal number can't be a literal: its type says what it is.
    assert render(types.of({"enum": [1.5, 2.5], "type": "number"})) == "float"
    assert render(types.of({"type": ["string", "null"]})) == "str | None"
    assert render(types.of({"anyOf": [{"type": "number"}, {"type": "string"}]})) == "float | str"
    assert render(types.of({"anyOf": [{"type": "string"}, {}]})) == "Any"
    assert render(types.of({"type": "array"})) == "list[Any]"
    tuple_schema = {"type": "array", "prefixItems": [{"type": "integer"}, {"type": "string"}]}
    assert render(types.of(tuple_schema)) == "list[int | str]"
    counts = {"type": "object", "additionalProperties": {"type": "integer"}}
    assert render(types.of(counts)) == "dict[str, int]"
    assert render(types.of({"type": "object"})) == "dict[str, Any]"
    assert render(types.of({"$ref": "#/$defs/Missing"})) == "Any"
    assert not types.records
    assert union([Literal(("a",)), NONE, Literal(("b",)), STR]) == union(
        [Literal(("a", "b")), STR, NONE]
    )
    assert render(Named("list", (union([INT, NONE]),))) == "list[int | None]"


def test_a_model_is_one_record_wherever_it_is() -> None:
    types = Types()
    booking = {
        "title": "Booking",
        "type": "object",
        "properties": {"id": {"type": "string"}, "note": {"type": "string", "default": ""}},
        "required": ["id"],
    }
    listed = {"type": "array", "items": {"$ref": "#/$defs/Booking"}, "$defs": {"Booking": booking}}
    assert render(types.of(booking)) == "Booking"
    assert render(types.of(listed)) == "list[Booking]"
    # The same title with other keys is another record, numbered.
    answered = {**booking, "required": ["id", "note"]}
    assert render(types.of(answered)) == "Booking2"
    # A title no name may take is numbered too, and a title of no letter takes its holder's.
    assert render(types.of({**booking, "title": "str"})) == "Str"
    assert render(types.of({**booking, "title": "Any"})) == "Any2"
    assert render(types.of({**booking, "title": "…"}, hint="Slot")) == "Slot"
    assert [record.name for record in types.records] == [
        "Booking",
        "Booking2",
        "Str",
        "Any2",
        "Slot",
    ]
    declared = types.records[0].declaration(notes=False)
    assert declared == "class Booking(TypedDict):\n    id: str\n    note: NotRequired[str]"
    # In an answer, a key with a default is always there.
    assert render(types.of(listed, answer=True)) == "list[Booking2]"


def test_a_model_that_holds_itself_is_declared_once() -> None:
    node = {
        "title": "Node",
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "children": {"type": "array", "items": {"$ref": "#/$defs/Node"}},
        },
        "required": ["name", "children"],
    }
    types = Types()
    assert render(types.of({"$ref": "#/$defs/Node", "$defs": {"Node": node}})) == "Node"
    assert [render(key.type) for key in types.records[0].keys] == ["str", "list[Node]"]
    # A type that holds itself without a record, as a JSON value does, is Any inside itself.
    json_value = {
        "anyOf": [{"type": "array", "items": {"$ref": "#/$defs/Json"}}, {"type": "string"}]
    }
    assert render(types.of({"$ref": "#/$defs/Json", "$defs": {"Json": json_value}})) == (
        "list[Any] | str"
    )


def test_types_past_a_limit_are_any() -> None:
    # Each model holds the next one twice, and a model is typed wherever it is met: 14 of them
    # make 65,000 schemas, and 40 would take months.
    for levels in (14, 40):
        nested: dict[str, Any] = {f"M{levels}": {"type": "string"}}
        for level in range(levels):
            held = {"$ref": f"#/$defs/M{level + 1}"}
            nested[f"M{level}"] = {"type": "object", "properties": {"left": held, "right": held}}
        types = Types()
        assert render(types.of({"$ref": "#/$defs/M0", "$defs": nested})) == "M0"
        assert [render(key.type) for key in types.records[-1].keys] == ["M1", "Any"], levels
    # Nor do references that lead to one another go deeper than Python can follow.
    chain: dict[str, Any] = {f"R{n}": {"$ref": f"#/$defs/R{n + 1}"} for n in range(1_000)}
    chain["R1000"] = {"type": "string"}
    assert render(Types().of({"$ref": "#/$defs/R990", "$defs": chain})) == "str"
    assert render(Types().of({"$ref": "#/$defs/R0", "$defs": chain})) == "Any"


def test_a_note_says_what_a_format_asks_for_once() -> None:
    day = {"anyOf": [{"type": "string", "format": "date"}, {"type": "null"}]}
    assert note({**day, "description": "The new day"}) == "The new day (YYYY-MM-DD)"
    assert note({**day, "description": "The day, as YYYY-MM-DD"}) == "The day, as YYYY-MM-DD"
    assert note(day) == "YYYY-MM-DD"
    assert note({"type": "integer"}) == ""


def test_a_record_with_a_key_python_reads_otherwise_is_declared_by_a_call() -> None:
    types = Types()
    window = {
        "title": "Window",
        "type": "object",
        "properties": {
            "from": {"type": "string", "format": "date"},
            "to": {"type": "string", "description": "The last day"},
        },
        "required": ["from"],
    }
    assert render(types.of(window)) == "Window"
    assert types.records[0].declaration(notes=True) == (
        'Window = TypedDict("Window", {\n'
        '    "from": str,  # YYYY-MM-DD\n'
        '    "to": NotRequired[str],  # The last day\n'
        "})"
    )
