"""The worker process: a `Worker` behind a pipe, one JSON object per line."""

import base64
import importlib.util
import json
import math
import sys
import time
import traceback
from collections.abc import Callable, Iterable
from dataclasses import fields
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

from cliquet.context import Caller
from cliquet.errors import AppError, AppFailed, Denied, Refused
from cliquet.files import MIGRATION
from cliquet.inputs import Input
from cliquet.logs import answers_apart, log_to_stderr
from cliquet.outcomes import Changes, InvalidArguments, Refusal
from cliquet.tools import PUBLISH
from cliquet.wire import MAX_TRACEBACK, NAMED_OPS, claims_of, effects_of, error_json, needs_you_of

from .engine import Worker

_MIGRATE_ERROR = "migrate.py must define migrate()"


class _UnknownOp(Exception):
    def __init__(self, op: object) -> None:
        self.op = op


class _MissingMigration(Exception):
    pass


def handle(worker: Worker, folder: Path, request: dict[str, Any]) -> dict[str, Any]:
    """Run one request and return its answer, without the `id`."""
    op = request.get("op") if isinstance(request, dict) else None
    if not isinstance(op, str):
        return error_json("unknown", "the request names no op")
    named = NAMED_OPS.get(op)
    if named is not None:
        noun, kind = named
        name = request.get("name")
        if not isinstance(name, str) or name not in worker.names[kind]:
            return error_json("unknown", f"there is no {noun} named {name}")
    try:
        return _answer(worker, folder, request)
    except InvalidArguments as e:
        return error_json("invalid_arguments", str(e))
    except Refused as e:
        return error_json("refused", e.message)
    except Denied as e:
        return error_json("denied", str(e))
    except _MissingMigration:
        return error_json("failed", _MIGRATE_ERROR)
    except AppFailed as e:
        return _failed(str(e), e.kind, e.__cause__)
    except AppError as e:
        return _app_error(e, folder)
    except _UnknownOp as e:
        return error_json("unknown", f"unknown op {e.op}")
    except Exception as e:
        return _failed(f"{type(e).__name__}: {e}", type(e).__name__, e)


def _allow_cpu(seconds: int) -> None:
    """Let this process use `seconds` more of CPU, from now: past them, the system stops it.

    A soft limit, which the process sets on itself: whoever started it needs no right over it.
    """
    try:
        import resource

        _, hard = resource.getrlimit(resource.RLIMIT_CPU)
        soft = math.ceil(time.process_time()) + seconds
        if hard != resource.RLIM_INFINITY:
            soft = min(soft, hard)
        resource.setrlimit(resource.RLIMIT_CPU, (soft, hard))
    except ImportError, OSError, ValueError:
        pass


def serve(folder: Path, lines: Iterable[str], out: TextIO, cpu_seconds: int | None = None) -> None:
    """Load the app in `folder`, then answer each request line on `out`. With `cpu_seconds`,
    each request may use that much CPU."""
    try:
        worker = Worker(folder / "app.py")
    except AppError as e:
        _write(out, {"id": None, **_app_error(e, folder)})
        return
    try:
        for line in lines:
            if not line.strip():
                continue
            if cpu_seconds is not None:
                _allow_cpu(cpu_seconds)
            try:
                request = json.loads(line)
            except json.JSONDecodeError:
                _write(out, {"id": None, **error_json("failed", "not JSON")})
                continue
            answer = handle(worker, folder, request)
            _write(out, {"id": request.get("id") if isinstance(request, dict) else None, **answer})
    finally:
        worker.close()


def main(argv: list[str] | None = None) -> int:
    """`python -m cliquet.worker <folder> [cpu seconds]`: answer on the pipe, everything else
    on stderr. With the seconds, each request may use that much CPU."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) not in (1, 2) or (len(args) == 2 and not args[1].isdigit()):
        print("usage: python -m cliquet.worker <folder> [cpu seconds]", file=sys.stderr)
        return 2
    cpu_seconds = int(args[1]) if len(args) == 2 else None
    with answers_apart() as out:
        log_to_stderr(("cliquet",))
        serve(Path(args[0]), sys.stdin, out, cpu_seconds)
    return 0


def _answer(worker: Worker, folder: Path, request: dict[str, Any]) -> dict[str, Any]:
    """What the worker does for a request, by its op, as the answer's JSON. Raises what the
    app's code raises, and `_UnknownOp`."""
    op = request["op"]  # a string: `handle` checked it
    if op == "manifest":
        return {"result": worker.manifest}
    if op == "call":
        result = worker.run_action(
            _caller(request),
            _now(request),
            request["name"],
            request["arguments"],
            _decode(request["files"]),
            _inputs_of(request.get("inputs")),
        )
        return _change(result)
    if op == "apply":
        result = worker.apply(
            _caller(request),
            request["label"],
            _decode(request["files"]),
            _decode(request["result"]),
        )
        return _change(result)
    if op == "migrate":
        # The publish keeps the migration's change, so the invariants check it as the publish.
        result = worker.edit(
            _caller(request), PUBLISH, _decode(request["files"]), _migration(folder)
        )
        return _change(result)
    if op in ("query", "view"):
        read = worker.query_json if op == "query" else worker.view
        result = read(
            _caller(request),
            _now(request),
            request["name"],
            request["arguments"],
            _decode(request["files"]),
            request.get("state"),
            claims_of(request.get("claims")),
            needs_you_of(request.get("needs_you")),
            effects_of(request.get("effects")),
            _unbuilt(request),
        )
        return {"result": result}
    if op == "check":
        checked = worker.check(_now(request), _decode(request["files"]))
        refusal = None if checked.refusal is None else _refusal(checked.refusal)
        views = [{"where": p.where, "message": p.message} for p in checked.views]
        return {"result": {"refusal": refusal, "views": views}}
    raise _UnknownOp(op)


def _caller(request: dict[str, Any]) -> Caller:
    """The caller a request names, from the fields this version knows: an app's worker runs
    the SDK its lock pins, which a newer server may send more to."""
    data = request["caller"]
    return Caller(**{one.name: data[one.name] for one in fields(Caller) if one.name in data})


def _now(request: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(request["now"])


def _unbuilt(request: dict[str, Any]) -> frozenset[str]:
    """What Cliquet didn't build for a query or a view, as the request names it: nothing when
    it names nothing, as from a server that builds everything."""
    return frozenset(request.get("unbuilt") or ())


def _decode(files: dict[str, str]) -> dict[str, bytes]:
    return {name: base64.b64decode(text) for name, text in files.items()}


def _inputs_of(inputs: dict[str, dict[str, str]] | None) -> dict[str, Input]:
    """The files of a call, as the request carries them: each argument's name and base64."""
    return {
        argument: Input(str(one["name"]), base64.b64decode(one["content"]))
        for argument, one in (inputs or {}).items()
    }


def _encode(changes: dict[str, bytes | None]) -> dict[str, str | None]:
    return {
        name: None if content is None else base64.b64encode(content).decode()
        for name, content in changes.items()
    }


def _change(result: Changes | Refusal) -> dict[str, Any]:
    if isinstance(result, Refusal):
        return {"refusal": _refusal(result)}
    answer = {"changes": _encode(result.files), "result": result.result}
    if result.keyed is not None:
        answer["keyed"] = result.keyed
    return answer


def _refusal(refusal: Refusal) -> dict[str, Any]:
    return {
        "message": refusal.message,
        "invariants": refusal.invariants,
        "descriptions": refusal.descriptions,
    }


def _migration(folder: Path) -> Callable[[], None]:
    path = folder / MIGRATION
    if not path.is_file():
        raise _MissingMigration
    spec = importlib.util.spec_from_file_location("cliquet_migration", path)
    if spec is None or spec.loader is None:
        raise _MissingMigration
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    migrate = getattr(module, "migrate", None)
    if not callable(migrate):
        raise _MissingMigration
    return migrate


def _failed(
    message: str, exception: str | None, raised: BaseException | None = None
) -> dict[str, Any]:
    """The answer of a call the app's code failed: `type` is the exception's, as Cliquet read
    it from the exception, so the server never takes it from the text. With what the code
    `raised`, `traceback` is the end of its traceback, which says where in app.py: the
    server keeps it for the app's owner."""
    error = {"kind": "failed", "message": message, "type": exception}
    if raised is not None:
        error["traceback"] = "".join(traceback.format_exception(raised))[-MAX_TRACEBACK:]
    return {"error": error}


def _app_error(error: AppError, folder: Path) -> dict[str, Any]:
    """An app's problems, each with where it is in the app's folder, so the builder and the
    engine name the line, and as one text."""
    inside = f"{folder.resolve()}/"
    answer = error_json("app_error", "\n".join(f"- {p.message}" for p in error.problems))
    answer["error"]["problems"] = [
        {"where": p.where.removeprefix(inside), "message": p.message} for p in error.problems
    ]
    return answer


def _write(out: TextIO, answer: dict[str, Any]) -> None:
    out.write(json.dumps(answer, separators=(",", ":")) + "\n")
    out.flush()
