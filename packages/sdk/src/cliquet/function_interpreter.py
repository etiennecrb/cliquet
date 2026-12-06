"""An interpreter that runs a Python function as a program, to test without a real one.

The program is `def program(app) -> value`: each of its parameters named like one of the
program's namespaces gets an object whose every method call goes through `answer`, as a call
of a real interpreter's program does, and `Refused` and `Denied` get the exceptions a program
names so. It runs in this process, with no limit and no type check: it is for tests only,
never for an agent's code.
"""

import inspect
import json
import linecache
from collections.abc import Callable
from types import CodeType, FunctionType, TracebackType
from typing import Any

from cliquet.execution import (
    ALIASES,
    Answer,
    Call,
    Ended,
    Failed,
    Finished,
    Kind,
    Program,
    Raised,
    named_call,
    signatures,
)

_BUILT_IN: dict[Kind, type[Exception]] = {
    "AssertionError": AssertionError,
    "NotImplementedError": NotImplementedError,
    "TypeError": TypeError,
    "ValueError": ValueError,
}


class _Stop(BaseException):
    """What `answer` raised: it stops the program, and `run` raises it again. A
    `BaseException`, so a program's `except Exception` can't catch it, as a real one can't."""

    def __init__(self, error: BaseException) -> None:
        super().__init__(error)
        self.error = error


class FunctionInterpreter:
    """Runs `function` whatever a program's code says, its namespaces given as arguments."""

    def __init__(self, function: FunctionType) -> None:
        self.function = function
        self.runs = 0

    def run(self, person: str, program: Program, answer: Callable[[Call], Answer]) -> Ended:
        """Run the function as the program of `person`, each call going through `answer`."""
        self.runs += 1
        code = self.function.__code__
        raised: dict[int, Call] = {}
        known = signatures(program.namespaces)

        def call(
            namespace: str, function: str, values: tuple[Any, ...], arguments: dict[str, Any]
        ) -> Any:
            frame = inspect.currentframe()
            # The program's frame: the one of `function`, two above this one.
            caller = frame.f_back.f_back if frame and frame.f_back else None
            line = caller.f_lineno - code.co_firstlineno + 1 if caller else 1
            given = Call(namespace, function, _json(arguments), line, tuple(_json(values)))
            made = named_call(given, known)
            try:
                got = answer(made)
            except BaseException as error:
                raise _Stop(error) from error
            if isinstance(got, Raised):
                error = _BUILT_IN[got.kind](got.message)
                raised[id(error)] = made
                raise error
            return got.value

        given: dict[str, Any] = {ns.name: _Namespace(ns.name, call) for ns in program.namespaces}
        given |= {alias: _BUILT_IN[kind] for alias, kind in ALIASES.items()}
        wanted = inspect.signature(self.function).parameters
        try:
            value = self.function(**{k: v for k, v in given.items() if k in wanted})
        except _Stop as stop:
            raise stop.error from None
        except Exception as error:
            line = _line(error.__traceback__, code)
            source = None
            if line is not None:
                text = linecache.getline(code.co_filename, line + code.co_firstlineno - 1)
                source = text.strip() or None
            return Failed(type(error).__name__, str(error), line, source, raised.get(id(error)))
        return Finished(_json(value))


class _Namespace:
    """A namespace's functions: any attribute is one, which calls `call` with its name."""

    def __init__(self, name: str, call: Callable[..., Any]) -> None:
        self._name, self._call = name, call

    def __getattr__(self, function: str) -> Callable[..., Any]:
        if function.startswith("__"):
            raise AttributeError(function)

        def made(*values: Any, **arguments: Any) -> Any:
            return self._call(self._name, function, values, arguments)

        return made


def _line(traceback: TracebackType | None, code: CodeType) -> int | None:
    """The last line of the program's own `code` in `traceback`, from 1, or None."""
    line = None
    while traceback is not None:
        if traceback.tb_frame.f_code is code:
            line = traceback.tb_lineno - code.co_firstlineno + 1
        traceback = traceback.tb_next
    return line


def _json(value: Any) -> Any:
    """`value` as JSON values, as a real interpreter gives them: a tuple is a list."""
    return json.loads(json.dumps(value, default=str))
