"""Analysis-layer tests with a mocked Anthropic client."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import anthropic
import pytest

from pitch_analyzer.analyze import (
    DEFAULT_MODEL,
    InvalidJSONResponseError,
    MissingAPIKeyError,
    RateLimitExceededError,
    _extract_json,
    analyze_deck,
    build_user_content,
    build_user_prompt,
)
from pitch_analyzer.ingest import DeckContent
from pitch_analyzer.models import AnalysisResult


def _text_response(text: str) -> MagicMock:
    block = MagicMock()
    block.type = "text"
    block.text = text
    response = MagicMock()
    response.content = [block]
    return response


def _stream(text: str) -> MagicMock:
    """A context manager standing in for `client.messages.stream(...)`."""
    context = MagicMock()
    context.__enter__.return_value.get_final_message.return_value = _text_response(text)
    context.__exit__.return_value = False
    return context


def _fake_client(*responses) -> MagicMock:
    """A client whose `messages.stream` returns/raises the given items in order."""
    client = MagicMock()
    client.messages.stream.side_effect = [
        _stream(item) if isinstance(item, str) else item for item in responses
    ]
    return client


def _rate_limit_error() -> anthropic.RateLimitError:
    return anthropic.RateLimitError(
        "rate limited", response=MagicMock(status_code=429, headers={}), body=None
    )


@pytest.fixture
def deck() -> DeckContent:
    return DeckContent(
        text="[Slide 1]\nAcme Robotics\n\n[Slide 2]\nThe problem",
        slide_count=2,
        images=[b"\xff\xd8\xff-fake-jpeg"],
    )


# --------------------------------------------------------------------------- #
# Happy path
# --------------------------------------------------------------------------- #


def test_valid_json_validates_into_model(deck, analysis_payload):
    client = _fake_client(json.dumps(analysis_payload))

    result = analyze_deck(deck, client=client, include_images=False)

    assert isinstance(result, AnalysisResult)
    assert result.recommendation == "Investigate Further"
    assert result.assessment.problem_validation.score == 7
    assert len(result.risk_register) == 3
    assert client.messages.stream.call_count == 1


def test_request_uses_expected_model_and_system_prompt(deck, analysis_payload):
    client = _fake_client(json.dumps(analysis_payload))

    analyze_deck(deck, client=client, include_images=False)

    kwargs = client.messages.stream.call_args.kwargs
    assert kwargs["model"] == DEFAULT_MODEL
    assert "decision intelligence analyst" in kwargs["system"]
    assert kwargs["messages"][0]["role"] == "user"


@pytest.mark.parametrize("retired", ["claude-sonnet-4-5", " claude-sonnet-4-5 "])
def test_a_retired_model_is_replaced_not_sent(deck, analysis_payload, retired):
    """A form loaded before the upgrade still posts the retired ID; the API 404s it."""
    client = _fake_client(json.dumps(analysis_payload))
    logged: list[str] = []

    analyze_deck(
        deck, model=retired, client=client, include_images=False, log=logged.append
    )

    assert client.messages.stream.call_args.kwargs["model"] == DEFAULT_MODEL
    assert any("retired" in line for line in logged)


def test_images_are_sent_as_base64_blocks_before_text(deck, analysis_payload):
    client = _fake_client(json.dumps(analysis_payload))

    analyze_deck(deck, client=client, include_images=True)

    blocks = client.messages.stream.call_args.kwargs["messages"][0]["content"]
    assert blocks[0]["type"] == "image"
    assert blocks[0]["source"]["media_type"] == "image/jpeg"
    assert blocks[-1]["type"] == "text"


def test_no_images_flag_sends_text_only(deck, analysis_payload):
    client = _fake_client(json.dumps(analysis_payload))

    analyze_deck(deck, client=client, include_images=False)

    blocks = client.messages.stream.call_args.kwargs["messages"][0]["content"]
    assert [block["type"] for block in blocks] == ["text"]


def test_fenced_json_is_parsed(deck, analysis_payload):
    fenced = "Here you go:\n```json\n" + json.dumps(analysis_payload) + "\n```"
    client = _fake_client(fenced)

    result = analyze_deck(deck, client=client, include_images=False)

    assert result.weighted_overall == pytest.approx(4.59)


# --------------------------------------------------------------------------- #
# Retry logic
# --------------------------------------------------------------------------- #


def test_invalid_json_triggers_one_retry(deck, analysis_payload):
    client = _fake_client(
        "I cannot produce JSON right now.",
        json.dumps(analysis_payload),
    )

    result = analyze_deck(deck, client=client, include_images=False)

    assert isinstance(result, AnalysisResult)
    assert client.messages.stream.call_count == 2

    retry_messages = client.messages.stream.call_args.kwargs["messages"]
    assert retry_messages[-1]["content"].startswith(
        "Your previous response could not be used"
    )


def test_schema_violation_also_triggers_retry(deck, analysis_payload):
    broken = dict(analysis_payload)
    broken.pop("scenarios")
    client = _fake_client(
        json.dumps(broken),
        json.dumps(analysis_payload),
    )

    analyze_deck(deck, client=client, include_images=False)

    assert client.messages.stream.call_count == 2


def test_two_failures_raise_with_raw_response(deck):
    client = _fake_client(
        "nope",
        "still nope",
    )

    with pytest.raises(InvalidJSONResponseError) as excinfo:
        analyze_deck(deck, client=client, include_images=False)

    assert excinfo.value.raw_response == "still nope"
    assert client.messages.stream.call_count == 2


def test_rate_limit_retries_then_succeeds(deck, analysis_payload):
    client = _fake_client(
        _rate_limit_error(),
        json.dumps(analysis_payload),
    )

    with patch("pitch_analyzer.analyze.time.sleep") as sleep:
        result = analyze_deck(deck, client=client, include_images=False)

    assert isinstance(result, AnalysisResult)
    assert sleep.call_count == 1


def test_rate_limit_gives_up_after_three_attempts(deck):
    client = _fake_client(*[_rate_limit_error() for _ in range(3)])

    with patch("pitch_analyzer.analyze.time.sleep"):
        with pytest.raises(RateLimitExceededError):
            analyze_deck(deck, client=client, include_images=False)

    assert client.messages.stream.call_count == 3


# --------------------------------------------------------------------------- #
# Output limit
# --------------------------------------------------------------------------- #


def _truncated_stream(text: str) -> MagicMock:
    context = _stream(text)
    context.__enter__.return_value.get_final_message.return_value.stop_reason = (
        "max_tokens"
    )
    return context


def test_truncated_reply_is_continued_not_restarted(deck, analysis_payload):
    from pitch_analyzer.analyze import CONTINUE_MESSAGE

    whole = json.dumps(analysis_payload)
    cut = len(whole) // 2
    client = _fake_client(_truncated_stream(whole[:cut]), whole[cut:])

    result = analyze_deck(deck, client=client, include_images=False)

    assert isinstance(result, AnalysisResult)
    assert client.messages.stream.call_count == 2
    # The partial answer goes back unchanged, followed by a user turn asking
    # for the rest - never a prefill, which current models reject with a 400.
    resumed = client.messages.stream.call_args.kwargs["messages"]
    assert resumed[-1] == {"role": "user", "content": CONTINUE_MESSAGE}
    assert resumed[-2]["role"] == "assistant"
    assert resumed[-2]["content"][-1].text == whole[:cut]


def test_reply_truncated_in_a_tool_call_is_not_continued(deck, analysis_payload):
    tool_call = MagicMock()
    tool_call.type = "server_tool_use"
    truncated = _truncated_stream("")
    truncated.__enter__.return_value.get_final_message.return_value.content = [
        tool_call
    ]
    client = _fake_client(truncated, json.dumps(analysis_payload))

    result = analyze_deck(deck, client=client, include_images=False)

    assert isinstance(result, AnalysisResult)
    # Falls through to the correction retry rather than continuing a tool call.
    retry = client.messages.stream.call_args.kwargs["messages"]
    assert retry[-1]["role"] == "user"


# --------------------------------------------------------------------------- #
# Client construction and prompt assembly
# --------------------------------------------------------------------------- #


def test_missing_api_key_raises(deck, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    with pytest.raises(MissingAPIKeyError, match="ANTHROPIC_API_KEY"):
        analyze_deck(deck)


def test_user_prompt_contains_deck_text_and_schema():
    prompt = build_user_prompt("[Slide 1]\nAcme")

    assert "SOURCE MATERIAL:" in prompt
    assert "[Slide 1]" in prompt
    assert '"risk_register"' in prompt
    assert "Not disclosed" in prompt


def test_build_user_content_orders_images_first():
    blocks = build_user_content("text", [b"a", b"b"])

    assert [block["type"] for block in blocks] == ["image", "image", "text"]


@pytest.mark.parametrize(
    "raw",
    [
        '{"a": 1}',
        '```json\n{"a": 1}\n```',
        'Sure!\n{"a": 1}\nHope that helps.',
        '```\n{"a": 1}\n```',
    ],
)
def test_extract_json_handles_wrapping(raw):
    assert _extract_json(raw) == {"a": 1}


def test_extract_json_rejects_non_json():
    with pytest.raises(json.JSONDecodeError):
        _extract_json("there is no object here")


def test_a_validation_message_quotes_the_rejected_value():
    """Naming only the field leaves the model to guess which part was wrong."""
    import pydantic

    from pitch_analyzer.analyze import _describe_validation
    from pitch_analyzer.models import RiskRow

    try:
        RiskRow(
            category="FINANCIAL",
            risk="r",
            probability="Astronomical",
            impact="High",
            mitigation="m",
        )
    except pydantic.ValidationError as error:
        described = _describe_validation(error)

    assert "probability" in described
    assert "Astronomical" in described
