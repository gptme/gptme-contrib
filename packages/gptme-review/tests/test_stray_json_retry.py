"""A JSON object that is not a review is retried on a host that can answer."""

import json

import pytest
from gptme_review import core
from gptme_review.endpoint_faults import is_stray_json_object

MODEL = "deepseek/deepseek-v4-flash-0731"
REVIEW = json.dumps({"findings": [], "summary": "ok", "files": []})
ALL_IGNORED = (
    'OpenRouter HTTP 404: {"error":{"message":"All providers have been ignored."'
)

#: A host outside the 0731 allowlist, so skipping it cannot empty the pin.
#: (The second pin host moved from Inceptron to DeepInfra in #4463; naming a
#: host the pin never contains keeps these tests about routing, not the list.)
FOREIGN_HOST = "CoreWeave"


def _answer(content, provider, finish_reason="stop"):
    return {
        "choices": [{"message": {"content": content}, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        "provider": provider,
    }


@pytest.fixture
def logged():
    """The usage-ledger rows written during the test."""
    return []


@pytest.fixture
def dumped():
    """The unreadable answers kept during the test."""
    return []


@pytest.fixture
def review(monkeypatch, logged, dumped):
    """Run one review against scripted answers; return the provider blocks sent."""

    def run(answers, *, no_train=False):
        sent: list[dict] = []
        script = iter(answers)

        def responder(payload, *, api_key, timeout):
            sent.append(json.loads(json.dumps(payload))["provider"])
            answer = next(script)
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(core, "_post_openrouter", responder)
        core.openrouter_review(
            "review this diff",
            model=MODEL,
            api_key="test-key",
            timeout=5,
            max_tokens=4096,
            structured=True,
            no_train=no_train,
            _usage_ctx={"consumer": "sweep"},
        )
        return sent

    monkeypatch.setattr(core, "quarantined_provider_names", lambda model=None: [])
    monkeypatch.setattr(core, "_log_usage_record", lambda *a, **k: logged.append(k))
    monkeypatch.setattr(core, "_log_failed_attempt", lambda *a, **k: None)
    monkeypatch.setattr(
        core, "dump_parse_failure", lambda text, **k: dumped.append(text)
    )
    return run


def _folded(names):
    return [name.casefold() for name in names]


@pytest.mark.parametrize(
    "stray",
    [
        ' { "2": "..." }',
        '{ "grant_type": "refresh_token" }',
        '{"role": "assistant", "content": "Let me check."}',
    ],
)
def test_stray_object_is_retried_on_another_host(review, logged, dumped, stray):
    sent = review([_answer(stray, "Wafer"), _answer(REVIEW, "Inceptron")])
    assert len(sent) == 2
    assert "ignore" not in sent[0]
    assert _folded(sent[1]["ignore"]) == ["wafer"]
    assert "stray JSON object" in [row.get("error") for row in logged]
    assert dumped == [stray]


def test_empty_object_is_retried_without_a_copy(review, dumped):
    assert len(review([_answer("{}", "Wafer"), _answer(REVIEW, "Inceptron")])) == 2
    assert dumped == []


def test_second_stray_object_is_a_parse_failure(review):
    stray = _answer('{"a": 1}', "Wafer")
    with pytest.raises(core.ReviewError, match="no parseable findings block"):
        review([stray, stray])


def test_retry_leaves_a_pin_whose_other_host_is_gone(review):
    sent = review(
        [
            _answer('{"a": 1}', "Wafer"),
            core.ReviewError(ALL_IGNORED),
            _answer(REVIEW, "DeepInfra"),
        ]
    )
    assert len(sent) == 3
    assert sent[1]["only"] == list(core.DEEPSEEK_V4_FLASH_0731_PROVIDERS)
    last = sent[2]
    assert "only" not in last
    assert "order" not in last
    assert last["data_collection"] == "deny"
    # The pin's own hosts are what the retry had skipped, whatever they are:
    # the blamed host first, then the gone one.
    assert _folded(last["ignore"]) == [
        "wafer",
        *[
            host
            for host in _folded(core.DEEPSEEK_V4_FLASH_0731_PROVIDERS)
            if host != "wafer"
        ],
    ]


def test_hard_deadline_then_dead_pin_does_not_send_a_third_request(review):
    """The hang recovery already spent the attempt's one bounded retry."""
    with pytest.raises(core.ReviewError, match="have been ignored"):
        review(
            [
                core.ReviewError("OpenRouter hard deadline exceeded"),
                core.ReviewError(ALL_IGNORED),
                _answer(REVIEW, "DeepInfra"),
            ]
        )


def test_quarantined_host_and_a_gone_host_leave_the_pin(review, monkeypatch):
    monkeypatch.setattr(
        core, "quarantined_provider_names", lambda model=None: ["wafer"]
    )
    sent = review([core.ReviewError(ALL_IGNORED), _answer(REVIEW, "DeepInfra")])
    assert len(sent) == 2
    # The quarantined host plus the rest of the pin, whatever the pin holds.
    assert _folded(sent[1]["ignore"]) == [
        "wafer",
        *[
            host
            for host in _folded(core.DEEPSEEK_V4_FLASH_0731_PROVIDERS)
            if host != "wafer"
        ],
    ]


@pytest.mark.parametrize("no_train", [False, True])
def test_dead_pin_detection_uses_the_failed_request(review, monkeypatch, no_train):
    """Routing can remove accumulated ignores that would empty the pin."""
    quarantined = [*core.DEEPSEEK_V4_FLASH_0731_PROVIDERS, FOREIGN_HOST]
    monkeypatch.setattr(
        core, "quarantined_provider_names", lambda model=None: quarantined
    )
    observed = []
    detect = core.dead_pin_hosts

    def record(error, allowed, ignored, fold):
        observed.append((list(allowed), list(ignored)))
        return detect(error, allowed, ignored, fold)

    monkeypatch.setattr(core, "dead_pin_hosts", record)
    with pytest.raises(core.ReviewError, match="have been ignored"):
        review([core.ReviewError(ALL_IGNORED)], no_train=no_train)
    # Pinned routing removes conflicting ignores. No-train has no pin and
    # bypasses detection entirely, so an account 404 cannot trigger failover.
    expected = (
        []
        if no_train
        else [(list(core.DEEPSEEK_V4_FLASH_0731_PROVIDERS), [FOREIGN_HOST])]
    )
    assert observed == expected


def test_pin_is_left_only_once(review):
    gone = core.ReviewError(ALL_IGNORED)
    with pytest.raises(core.ReviewError, match="have been ignored"):
        review([_answer("{}", "Wafer"), gone, gone])


def test_no_train_review_does_not_repeat_the_404(review):
    """Already without a pin, so there is no wider route to fall back to."""
    with pytest.raises(core.ReviewError, match="have been ignored"):
        review([_answer("{}", "Wafer"), core.ReviewError(ALL_IGNORED)], no_train=True)


def test_first_request_404_is_not_a_dead_pin(review):
    """Nothing was skipped, so the 404 is about the account, not our retry."""
    with pytest.raises(core.ReviewError, match="have been ignored"):
        review([core.ReviewError(ALL_IGNORED)])


def test_404_with_only_a_foreign_host_skipped_keeps_the_pin(review, monkeypatch):
    """A host outside the allowlist was skipped, so it can't have emptied the pin."""
    monkeypatch.setattr(
        core, "quarantined_provider_names", lambda model=None: [FOREIGN_HOST]
    )
    with pytest.raises(core.ReviewError, match="have been ignored"):
        review([core.ReviewError(ALL_IGNORED)])


@pytest.mark.parametrize(
    "answer",
    [
        REVIEW,
        '{"findings": "none"}',
        "not json",
        '["a"]',
        "",
        f"```json\n{REVIEW}\n```",
    ],
)
def test_reviews_and_non_objects_are_not_stray(answer):
    assert is_stray_json_object(answer) is False


def test_truncated_stray_object_is_not_retried(review):
    """A spent token budget is ours; the same request would end the same way."""
    with pytest.raises(core.ReviewError, match="TRUNCATED"):
        review([_answer('{"a": 1}', "Wafer", finish_reason="length")])
