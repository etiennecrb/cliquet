"""Run one build: a model builds an app for a simulated person on a fresh local server."""

import base64
import binascii
import json
import os
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic_ai import Agent, ModelMessage, RunUsage, UsageLimits, capture_run_messages
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.messages import ModelMessagesTypeAdapter
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIChatModelSettings
from pydantic_ai.providers.fireworks import FireworksProvider
from pydantic_evals.evaluators.llm_as_a_judge import judge_output

from evals.case import Case
from evals.scores import final_message, score, steps
from evals.server import LOGIN, running_server

type Mode = Literal["with", "without"]

DEFAULT_MODEL = "accounts/fireworks/models/deepseek-v4p1-flash-1017"
# The judge reads one short message per build, so a stronger model costs little.
JUDGE_MODEL = "accounts/fireworks/models/kimi-k3p1-pro"
MODEL_SETTINGS = OpenAIChatModelSettings(openai_reasoning_effort="low")
# At most this many replies from the person, after their first message.
MAX_REPLIES = 6
DONE = "That's all, thanks."
# A build step such as builder.test() or builder.publish() can take minutes.
TOOL_TIMEOUT = 900.0

SYSTEM = (
    "You are a helpful assistant. Cliquet is connected: its tools keep the person's apps, and "
    "let you build new ones for them. The person sees your messages, not the tools' answers. "
    "Today is {today}."
)

PERSON = f"""\
You play a person who talks to their AI assistant. You don't write code.

Who you are and what you want:
{{brief}}

Reply as that person, in one to three short sentences. Answer the assistant's questions from
what you know above; when it doesn't say, give a sensible answer. Agree when the assistant asks
to publish or make the app live. Once the app is live and you have its address, or the
assistant has nothing more to ask, reply exactly: {DONE}"""

RUBRIC = (
    "A person who doesn't code can follow this message: it says in plain words what was done "
    "and what to do next, without code, function names or technical jargon."
)

# The harness's own look at the app once the conversation ends, as one program.
PROBE = """
overview = builder.overview()
checked = builder.check()
tested = builder.test() if checked["ok"] else None
definition = checked.get("definition") or {}
tools = definition.get("tools")
{
    "published": overview["published"],
    "web_url": overview.get("web_url"),
    "check_ok": checked["ok"],
    "problems": checked["problems"],
    "rules": definition.get("rules"),
    "views": None if tools is None else [t["name"] for t in tools if t["kind"] == "view"],
    "tests_passed": None if tested is None else tested["passed"],
    "test_output": None if tested is None else tested["output"],
    "app_py": builder.read_file(path="app.py")["text"],
}
"""


@dataclass(frozen=True)
class Options:
    """What every build of a run shares."""

    model: str = DEFAULT_MODEL
    person_model: str = DEFAULT_MODEL
    max_requests: int = 200
    max_tokens: int = 6_000_000
    judge_model: str | None = JUDGE_MODEL


def fireworks(name: str) -> OpenAIChatModel:
    """A Fireworks AI model, with the key from FIREWORKS_API_KEY."""
    key = os.environ.get("FIREWORKS_API_KEY")
    if not key:
        raise RuntimeError("Set FIREWORKS_API_KEY to call Fireworks AI.")
    return OpenAIChatModel(name, provider=FireworksProvider(api_key=key))


def dump_messages(messages: list[ModelMessage]) -> list[dict[str, Any]]:
    """The messages as JSON, each image replaced by a placeholder."""

    def strip(value: Any) -> Any:
        if isinstance(value, list):
            return [strip(item) for item in value]
        if not isinstance(value, dict):
            return value
        if value.get("kind") == "binary" and str(value.get("media_type")).startswith("image/"):
            return f"[image: {value['media_type']}, {_size(value.get('data', ''))}]"
        return {key: strip(item) for key, item in value.items()}

    return strip(ModelMessagesTypeAdapter.dump_python(messages, mode="json"))


def _size(data: str) -> str:
    """An image's size from its JSON data: base64 as pydantic writes it, or what a host sent."""
    try:
        return f"{len(base64.b64decode(data + '=' * (-len(data) % 4), validate=True))} bytes"
    except binascii.Error, ValueError:
        return f"{len(data)} characters"


def _usage(usage: RunUsage) -> dict[str, Any]:
    cost = getattr(usage, "cost", None)
    return {
        "requests": usage.requests,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "total_tokens": usage.total_tokens,
        "cost": None if cost is None else float(cost),
    }


def _why(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}"


async def _call(toolset: MCPToolset, tool: str, arguments: dict[str, Any]) -> str:
    result = await toolset.client.call_tool(tool, arguments, raise_on_error=False)
    text = "\n".join(part.text for part in result.content if part.type == "text")
    if result.is_error:
        raise RuntimeError(f"{tool} failed: {text}")
    return text


async def final_state(toolset: MCPToolset) -> dict[str, Any]:
    """The person's app as it ends up: published or not, its rules, views and tests."""
    listed = await _call(toolset, "list_apps", {})
    apps = json.loads(listed[listed.index("{") :])["apps"]
    own = [app for app in apps if app["owner"] == LOGIN]
    if not own:
        return {"app": None, "published": False}
    chosen = next((app for app in own if app["published"]), own[-1])
    name = chosen["app"].split("/")[-1]
    probed = json.loads(await _call(toolset, "build_app", {"app": name, "code": PROBE}))
    return {"app": name, "apps": [app["app"] for app in own], **probed}


async def converse(
    case: Case, toolset: MCPToolset, options: Options, record: dict[str, Any]
) -> None:
    """Let the agent and the person talk until the person is done or a limit is reached."""
    builder = Agent(
        fireworks(options.model),
        instructions=SYSTEM.format(today=date.today().isoformat()),
        toolsets=[toolset],
        model_settings=MODEL_SETTINGS,
    )
    person = Agent(
        fireworks(options.person_model),
        instructions=PERSON.format(brief=case.brief),
        model_settings=MODEL_SETTINGS,
    )
    usage = RunUsage()
    limits = UsageLimits(request_limit=options.max_requests, total_tokens_limit=options.max_tokens)
    history: list[ModelMessage] = []
    heard: list[ModelMessage] = []
    said = case.opening
    conversation = record["conversation"] = [{"from": "person", "text": said}]
    record["ended"] = "turns"
    try:
        for replies in range(MAX_REPLIES + 1):
            with capture_run_messages() as captured:
                try:
                    answer = await builder.run(
                        said, message_history=history, usage=usage, usage_limits=limits
                    )
                finally:
                    history = list(captured)
            conversation.append({"from": "agent", "text": answer.output})
            if replies == MAX_REPLIES:
                break
            heard_now = await person.run(
                answer.output, message_history=heard, usage=usage, usage_limits=limits
            )
            heard = heard_now.all_messages()
            said = heard_now.output
            conversation.append({"from": "person", "text": said})
            if "all, thanks" in said.lower():
                record["ended"] = "done"
                break
    except UsageLimitExceeded as error:
        record["ended"] = "usage_limit"
        record["error"] = str(error)
    finally:
        record["messages"] = dump_messages(history)
        record["usage"] = _usage(usage)


async def judge(message: str, model: str) -> dict[str, Any] | None:
    """Whether a person who doesn't code can follow the agent's last message, as `model` says."""
    if not message:
        return None
    try:
        grade = await judge_output(message, RUBRIC, model=fireworks(model))
    except Exception as error:
        return {"error": _why(error), "model": model}
    return {"pass": grade.pass_, "reason": grade.reason, "model": model}


async def run_build(
    case: Case, mode: Mode, repeat: int, options: Options, out: Path, guides: dict[str, Any]
) -> dict[str, Any]:
    """Run one build, score it, and save its record as JSON in `out`."""
    name = f"{case.name}-{mode}-{repeat}"
    record: dict[str, Any] = {
        "case": case.name,
        "mode": mode,
        "repeat": repeat,
        "model": options.model,
        "person_model": options.person_model,
        "guides": guides,
        "started": datetime.now(UTC).isoformat(timespec="seconds"),
        "ended": None,
        "error": None,
        "conversation": [],
        "messages": [],
        "usage": None,
        "final": None,
    }
    began = time.monotonic()
    log = out / f"{name}.server.log"
    with tempfile.TemporaryDirectory(prefix="cliquet-eval-") as folder:
        try:
            async with running_server(Path(folder) / "data", log) as server:
                toolset = MCPToolset(
                    server.mcp_url,
                    headers={"Authorization": "Bearer dev"},
                    include_instructions=mode == "with",
                    tool_error_behavior="failed",
                    max_retries=5,
                    read_timeout=TOOL_TIMEOUT,
                )
                async with toolset:
                    try:
                        await converse(case, toolset, options, record)
                    finally:
                        try:
                            record["final"] = await final_state(toolset)
                        except Exception as error:
                            record["final"] = {"error": _why(error)}
        except Exception as error:
            record["ended"] = "error"
            record["error"] = _why(error)
    record["seconds"] = round(time.monotonic() - began, 1)
    path = out / f"{name}.json"
    path.write_text(json.dumps(record, indent=1, ensure_ascii=False) + "\n")
    try:
        record["scores"] = score(record, case)
        last = final_message(steps(record["messages"]))
        record["judge"] = await judge(last, options.judge_model) if options.judge_model else None
        record["scores"]["followable"] = (record["judge"] or {}).get("pass")
    except Exception as error:
        record["scores"] = {}
        record["error"] = record["error"] or f"scoring: {_why(error)}"
    path.write_text(json.dumps(record, indent=1, ensure_ascii=False) + "\n")
    return record
