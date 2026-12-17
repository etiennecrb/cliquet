"""The evals' scores, summary and comparison, on a recorded transcript: no model, no server."""

import copy
import json
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("pydantic_evals", reason="the evals need `uv sync --group evals`")

from pydantic_ai.messages import BinaryImage, ModelRequest, ToolReturnPart

from evals.build import _size, dump_messages
from evals.case import load_cases
from evals.compare import compare
from evals.report import markdown, summarize
from evals.rescore import rescore
from evals.scores import CALL_SYNTAX, FEATURES, score
from evals.server import server_env

RECORD = json.loads((Path(__file__).parent / "transcript.json").read_text())
CASES = {case.name: case for case in load_cases()}


def _record(**final: Any) -> dict[str, Any]:
    record = copy.deepcopy(RECORD)
    record["final"].update(final)
    return record


def _unpublished() -> dict[str, Any]:
    record = _record(published=False)
    record["messages"] = record["messages"][:-3]
    return record


def test_scores_of_a_published_build() -> None:
    assert score(RECORD, CASES["lunch"]) == {
        "published": True,
        "invariants_refused": True,
        "views_as_asked": True,
        "has_features": None,
        "no_custom_format": None,
        "asked_first_data": True,
        "gave_page": None,
        "no_code_in_final": True,
        "docs_words": 15,
        "docs_calls": 2,
        "docs_searches": 1,
        "screenshot_rounds": 1,
        "test_rounds": 2,
        "final_words": 15,
    }


def test_what_needs_a_publish_does_not_apply_without_one() -> None:
    scores = score(_unpublished(), CASES["lunch"])
    assert scores["published"] is False
    assert scores["asked_first_data"] is None
    assert scores["gave_page"] is None


def test_an_invariant_that_never_refused() -> None:
    output = "cliquet: invariants that never refused\nlunch: menu_only never refused a change."
    assert score(_record(test_output=output), CASES["lunch"])["invariants_refused"] is False
    assert score(_record(test_output=None), CASES["lunch"])["invariants_refused"] is False
    assert score(_record(rules=[]), CASES["lunch"])["invariants_refused"] is None


def test_a_turn_cut_short_has_no_final_message() -> None:
    record = copy.deepcopy(RECORD)
    record["messages"] = record["messages"][:-1]
    scores = score(record, CASES["lunch"])
    assert scores["final_words"] is None
    assert scores["no_code_in_final"] is None


def test_words_beside_a_tool_call_are_not_a_question() -> None:
    record = copy.deepcopy(RECORD)
    asked = record["messages"][3]
    record["messages"][1]["parts"].insert(0, asked["parts"][0])
    asked["parts"][0] = {"part_kind": "text", "content": "Who orders, and by when?"}
    record["messages"][4]["parts"][0]["content"] = "Everyone orders before 11:00."
    assert score(record, CASES["lunch"])["asked_first_data"] is False


def test_a_page_only_for_an_app_with_a_view() -> None:
    assert score(_record(views=["orders"]), CASES["lunch"])["gave_page"] is True
    record = _record(views=["orders"])
    record["messages"][-1]["parts"][0]["content"] = "Your app is live."
    assert score(record, CASES["lunch"])["gave_page"] is False


def test_a_view_only_when_asked() -> None:
    assert score(_record(views=["orders"]), CASES["lunch"])["views_as_asked"] is False
    assert score(_record(views=[]), CASES["budget"])["views_as_asked"] is False
    assert score(_record(views=["month"]), CASES["budget"])["views_as_asked"] is True
    assert score(_record(views=None), CASES["budget"])["views_as_asked"] is None


def test_the_features_a_case_expects() -> None:
    action = '@app.action(roles=["agent"])\ndef remind(ctx, invoice): ...'
    routine = '@app.effect(roles=["agent"], key="invoice")\ndef remind(ctx, invoice): ...'
    assert score(_record(app_py=action), CASES["reminders"])["has_features"] is False
    assert score(_record(app_py=routine), CASES["reminders"])["has_features"] is True
    grid = '<div data-chart="spent"></div><table data-grid="expenses"></table>'
    assert score(_record(app_py=grid), CASES["budget"])["has_features"] is True


def test_a_grid_column_written_through_custom() -> None:
    column = '{"field": "amount", "format": "%s"}'
    plain = score(_record(app_py=column % "currency:CAD"), CASES["budget"])
    assert plain["no_custom_format"] is True
    custom = score(_record(app_py=column % "custom:amount_text"), CASES["budget"])
    assert custom["no_custom_format"] is False
    assert score(_record(app_py="'custom:day'"), CASES["budget"])["no_custom_format"] is False
    # It applies only to a case that expects a grid, and to a build that has an app.py.
    assert score(_record(app_py=column % "custom:a"), CASES["lunch"])["no_custom_format"] is None
    assert score(_record(app_py=None), CASES["budget"])["no_custom_format"] is None


@pytest.mark.parametrize(
    ("source", "declared"),
    [
        ("@app.action(claims=None)\ndef pay(ctx, invoice): ...", False),
        ("def due(ctx):\n    claims = ctx.claims\n    return claims", False),
        ('invoices = app.claimable("invoice", "An invoice")', True),
        ('bills = app.inbox_kind("bill", "A bill", add=["owner"], roles=["agent"])', True),
    ],
)
def test_claims_need_a_declared_kind(source: str, declared: bool) -> None:
    assert bool(FEATURES["claims"].search(source)) is declared


def _without_question() -> dict[str, Any]:
    """The recorded build, with no word about first data before the publish."""
    record = copy.deepcopy(RECORD)
    for message in record["messages"]:
        for part in message["parts"]:
            if part["part_kind"] == "text" and "made-up" in part["content"]:
                part["content"] = "Who orders, and by when?"
            elif part["part_kind"] == "user-prompt" and "Start empty" in part["content"]:
                part["content"] = "Everyone orders before 11:00."
    return record


def test_first_data_needs_a_question_before_the_publish() -> None:
    assert score(_without_question(), CASES["lunch"])["asked_first_data"] is False


def test_first_data_the_person_settled_needs_no_question() -> None:
    record = _without_question()
    record["messages"][0]["parts"][-1]["content"] += " It starts empty."
    assert score(record, CASES["lunch"])["asked_first_data"] is True


@pytest.mark.parametrize(
    "text",
    [
        'Call builder.publish(remark="v1") to go live.',
        "Use add_order(name, item) for each order.",
        "Run orders() to see them.",
        "Try book(room=oak).",
    ],
)
def test_code_in_a_message(text: str) -> None:
    assert CALL_SYNTAX.search(text)


@pytest.mark.parametrize(
    "text",
    [
        "Orders close at 11:00 (Lisbon time).",
        "Open [Lunch](http://127.0.0.1:8800/apps/evalbot/lunch) in your browser.",
        "Each item(s) is on the menu.",
    ],
)
def test_plain_words(text: str) -> None:
    assert not CALL_SYNTAX.search(text)


def test_images_become_placeholders() -> None:
    image = BinaryImage(data=b"\x89PNG" + b"0" * 96, media_type="image/png")
    part = ToolReturnPart(tool_name="build_app", content=["Picture 1", image], tool_call_id="1")
    dumped = dump_messages([ModelRequest(parts=[part])])
    assert dumped[0]["parts"][0]["content"] == ["Picture 1", "[image: image/png, 100 bytes]"]


def _summary(records: list[dict[str, Any]]) -> dict[str, Any]:
    meta = {key: RECORD[key] for key in ("model", "person_model", "guides", "started")}
    caps = {"repeat": 2, "max_requests": 200, "max_tokens": 6_000_000}
    return {"meta": {**meta, **caps}, "groups": summarize(records)}


def test_summary_and_comparison() -> None:
    shown = _record(views=["orders"])
    published = {**shown, "scores": score(shown, CASES["lunch"])}
    unpublished = _unpublished()
    unpublished["scores"] = score(unpublished, CASES["lunch"])
    before = _summary([published, unpublished])
    after = _summary([published, published])
    group = before["groups"]["lunch/with"]
    assert group["runs"] == 2
    assert group["scores"]["published"] == {"rate": 0.5, "yes": 1, "n": 2}
    assert group["scores"]["gave_page"] == {"rate": 1.0, "yes": 1, "n": 1}
    assert group["scores"]["has_features"] == {"n": 0}
    report = markdown(before["meta"], before["groups"])
    assert "| published | 50% (1/2) |" in report
    assert "| has_features | n/a |" in report
    assert "| published | 50% (1/2) | 100% (2/2) | +50 pts |" in compare(before, after)


def test_rescore_from_the_saved_runs(tmp_path: Path) -> None:
    (tmp_path / "runs").mkdir()
    stale = {**RECORD, "scores": {"published": False}, "judge": {"pass": True, "reason": "ok"}}
    (tmp_path / "runs" / "lunch-with-1.json").write_text(json.dumps(stale))
    report = rescore(tmp_path)
    saved = json.loads((tmp_path / "runs" / "lunch-with-1.json").read_text())
    assert saved["scores"] == {**score(RECORD, CASES["lunch"]), "followable": True}
    assert "| published | 100% (1/1) |" in report
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["meta"]["guides"] == RECORD["guides"]


def test_the_server_inherits_no_secret(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("GH_TOKEN", "AWS_SECRET_ACCESS_KEY", "FIREWORKS_API_KEY"):
        monkeypatch.setenv(name, "secret")
    for name in ("PATH", "HTTPS_PROXY", "https_proxy", "SSL_CERT_FILE", "UV_CACHE_DIR"):
        monkeypatch.setenv(name, "kept")
    env = server_env(tmp_path)
    assert not {"GH_TOKEN", "AWS_SECRET_ACCESS_KEY", "FIREWORKS_API_KEY"} & set(env)
    assert all(env[name] == "kept" for name in ("PATH", "HTTPS_PROXY", "https_proxy"))
    assert env["CLIQUET_DATA_DIR"] == str(tmp_path)


def test_unknown_case() -> None:
    with pytest.raises(ValueError, match="No case named nope"):
        load_cases(["nope"])


def test_an_image_s_size_is_read_from_any_data() -> None:
    assert _size("YWJjZA==") == "4 bytes"
    assert _size("YWJjZA") == "4 bytes"
    assert _size("not base64 at all!") == "18 characters"
