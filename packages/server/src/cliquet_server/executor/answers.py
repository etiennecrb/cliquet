"""What a sandbox answers, read and checked: it may run another version of Cliquet, or the code
of an app may have written it, so nothing in it is taken as it comes."""

import base64
import json
from dataclasses import dataclass
from typing import Any

from cliquet.files import declared_problem
from cliquet_server.manifest import claim_problems, reads_problems

from .errors import (
    BuildProblems,
    CaptureFailed,
    MissingWheels,
    SandboxError,
    SandboxFault,
    TooManyPrograms,
    UnknownProgram,
    UnknownVersion,
    WrongShard,
)

# What the server takes from a sandbox at most, besides a whole answer (`MAX_ANSWER`) and
# test output (`TEST_OUTPUT`): a lock file, pictures, and error messages.
MAX_LOCK = 1024 * 1024
MAX_PICTURES = 50
MAX_PICTURE = 8 * 1024 * 1024
MAX_ERROR = 2_000
# The most calls a script's answer may list: the builder makes its actions again. A step
# may make several, as a click that records a sale and then refreshes three lists.
MAX_SCRIPT_CALLS = 1000


@dataclass(frozen=True)
class Built:
    """A version the sandbox has built: its manifest and its lock file."""

    manifest: dict[str, Any]
    lock: bytes


@dataclass(frozen=True)
class SuiteRun:
    """What running an app's tests gave."""

    passed: bool
    output: str


@dataclass(frozen=True)
class Picture:
    """One picture of a view, taken at one width, and how tall the view's screen is, as the
    sandbox says, when it says."""

    view: str
    width: int
    png: bytes
    height: int | None = None

    @property
    def shown(self) -> int:
        """How tall the picture is, in pixels: 0 if it isn't a PNG."""
        return png_height(self.png)


@dataclass(frozen=True)
class Scripted:
    """What a script on a screen gave: a picture, the calls the screen made, and any error.

    Each call has its `tool`, its `arguments`, its `error` (None when it was done) and its
    `result`.
    """

    png: bytes
    calls: list[dict[str, Any]]
    error: str | None
    # How tall the view's screen is, as the sandbox says, when it says.
    height: int | None = None

    @property
    def shown(self) -> int:
        """How tall the picture is, in pixels: 0 if it isn't a PNG."""
        return png_height(self.png)


def png_height(png: bytes) -> int:
    """A PNG's height in pixels, from its header: 0 if it isn't a PNG."""
    if png[:8] != b"\x89PNG\r\n\x1a\n" or len(png) < 24:
        return 0
    return int.from_bytes(png[20:24])


def answered(status: int, content: bytes) -> dict[str, Any]:
    """What the sandbox answered, or raise what its status says. Every answer of a sandbox is an
    object: anything else comes from something else, such as a proxy's page."""
    try:
        body = json.loads(content)
    except ValueError:
        body = None
    if status == 200 and isinstance(body, dict):
        return body
    if status == 404 and isinstance(body, dict) and body.get("error") == "unknown version":
        raise UnknownVersion("unknown version")
    if status == 404 and isinstance(body, dict) and body.get("error") == "unknown program":
        raise UnknownProgram("unknown program")
    if status == 429:
        raise TooManyPrograms(
            "the sandbox runs as many programs at once as it may: wait for one to end, then "
            "run this one again"
        )
    if status == 409 and isinstance(body, dict) and isinstance(body.get("missing"), list):
        raise MissingWheels([str(name) for name in body["missing"]])
    if status == 422 and isinstance(body, dict):
        problems = body.get("problems")
        if isinstance(problems, list):
            raise BuildProblems([cut(str(problem)) for problem in problems])
        error = body.get("error")
        if isinstance(error, str) and body.get("capture_failed") is True:
            raise CaptureFailed(cut(error))
        if isinstance(error, str):
            raise BuildProblems([cut(error)])
    if status == 401:
        raise SandboxFault("the sandbox refused the token")
    if status == 421:
        raise WrongShard(
            "the sandbox answered that the call was meant for another one, and did nothing. "
            "The server looks for the right one: try again in a minute."
        )
    text = content[:300].decode(errors="replace")
    raise SandboxError(f"the sandbox answered {status}: {text}")


def field(answer: Any, name: str, kind: type = object) -> Any:
    """A field of what a sandbox answered, which must be there and of this kind: a sandbox may
    run another version of Cliquet, or answer anything."""
    if not isinstance(answer, dict) or name not in answer or not isinstance(answer[name], kind):
        raise SandboxFault(f"the sandbox answered without a valid `{name}`")
    return answer[name]


def checked_build(answer: dict[str, Any], lock: bytes | None) -> Built:
    """Check a built version's answer. `lock` is the server's own, when it locked the version."""
    manifest = field(answer, "manifest", dict)
    declared = manifest.get("files")
    if not isinstance(declared, list):
        raise BuildProblems(["the sandbox answered a manifest without a list of files"])
    problems = [_file_problem(name) for name in declared]
    problems = [problem for problem in problems if problem is not None]
    problems += claim_problems(manifest)
    problems += reads_problems(manifest)
    if problems:
        raise BuildProblems(problems)
    if lock is None:
        lock = decoded(field(answer, "lock", str), MAX_LOCK, "the lock file", BuildProblems)
    return Built(manifest, lock)


def script_calls(calls: Any) -> list[dict[str, Any]]:
    """The calls a script's answer lists, each a tool's name, its arguments as an object, and
    its error or its result. At most `MAX_SCRIPT_CALLS`."""
    if calls is None:
        return []
    if not isinstance(calls, list):
        raise SandboxFault("the sandbox answered a script whose calls aren't a list")
    if len(calls) > MAX_SCRIPT_CALLS:
        raise SandboxFault(f"the sandbox answered more than {MAX_SCRIPT_CALLS} calls")
    checked = []
    for call in calls:
        if not (
            isinstance(call, dict)
            and isinstance(call.get("tool"), str)
            and isinstance(call.get("arguments"), dict)
            and isinstance(call.get("error"), str | None)
        ):
            raise SandboxFault(
                "the sandbox answered a call without a tool's name, its arguments as an "
                "object, and its error as text or null"
            )
        error = call["error"]
        checked.append(
            {
                "tool": call["tool"],
                "arguments": call["arguments"],
                "error": None if error is None else cut(error),
                "result": call.get("result"),
            }
        )
    return checked


def _file_problem(name: Any) -> str | None:
    if not isinstance(name, str):
        return f"the manifest's files must be names or patterns, not {name!r}"
    return declared_problem(name)


def cut(message: str) -> str:
    """An error message from a sandbox, such as a build's, cut to its last `MAX_ERROR`
    characters: the end of a tool's output says what failed."""
    return message[-MAX_ERROR:]


def decoded(text: Any, limit: int, what: str, error: type[Exception] = SandboxError) -> bytes:
    """Base64 from a sandbox, refused with `error` when it holds more than `limit` bytes."""
    if not isinstance(text, str) or len(text) > limit * 4 // 3 + 4:
        raise _limit_error(error, what, limit)
    content = base64.b64decode(text)
    if len(content) > limit:
        raise _limit_error(error, what, limit)
    return content


def screen_height(value: Any) -> int | None:
    """A screen's height from a sandbox, or None when it isn't a sensible number of pixels."""
    if isinstance(value, int) and not isinstance(value, bool) and 0 < value < 10_000_000:
        return value
    return None


def _limit_error(error: type[Exception], what: str, limit: int) -> Exception:
    message = f"the sandbox answered more than {limit // 2**20} MB for {what}"
    return BuildProblems([message]) if error is BuildProblems else error(message)


def encoded(files: dict[str, bytes]) -> dict[str, str]:
    """A map of files as base64, as a sandbox takes them."""
    return {name: base64.b64encode(content).decode() for name, content in files.items()}
