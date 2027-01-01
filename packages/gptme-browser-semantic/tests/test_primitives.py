"""Tests for the Path A semantic browser primitives.

No live browser: ``gptme.tools.browser`` is stubbed in ``sys.modules`` so
observe/act/extract run against a recorded ARIA snapshot and a recording
dispatch layer. The suite is therefore deterministic and dependency-free.
"""

from __future__ import annotations

import sys
import types

import pytest
from gptme_browser_semantic import (
    ObserveResult,
    browser_act,
    browser_extract,
    browser_observe,
)

SNAPSHOT_V1 = """\
- link "Home" [ref=e1]
- textbox "Search the news" [ref=e2]
- button "Search" [ref=e3]
- link "First story" [ref=e4]
- button "Submit" [ref=e5]
- button "Submit again" [ref=e6]
- textbox "Email" [ref=e7]
"""

# Re-render: the "Submit" button got a new ref, everything else stable.
SNAPSHOT_SUBMIT_MOVED = SNAPSHOT_V1.replace("[ref=e5]", "[ref=e9]")
# Re-render: the search box moved.
SNAPSHOT_SEARCH_MOVED = SNAPSHOT_V1.replace(
    '- textbox "Search the news" [ref=e2]',
    '- textbox "Search the news" [ref=e8]',
)


class BrowserStub:
    """Recording stand-in for ``gptme.tools.browser``.

    ``snapshots`` is a queue: every ``snapshot_page()`` call pops the next
    snapshot, and the last one sticks once the queue is exhausted (models a
    stable page).

    ``custom_errors`` maps a selector to a specific exception to raise instead
    of the default ``TimeoutError("locator '...' not found")``.  Use this to
    test failure types that should NOT trigger the stale-selector retry.
    """

    def __init__(
        self, snapshots: list[str], *, raise_on_snapshot: bool = False
    ) -> None:
        self.snapshots = snapshots
        self.snapshot_calls = 0
        self.clicks: list[str] = []
        self.fills: list[tuple[str, str]] = []
        self.fail_selectors: set[str] = set()
        self.custom_errors: dict[str, Exception] = {}
        self.raise_on_snapshot = raise_on_snapshot

    def snapshot_page(self) -> str:
        if self.raise_on_snapshot:
            raise RuntimeError("browser page closed")
        self.snapshot_calls += 1
        idx = min(self.snapshot_calls - 1, len(self.snapshots) - 1)
        return self.snapshots[idx]

    def click_element(self, selector: str) -> None:
        # Record the attempt *before* the failure check: tests assert on the
        # dispatch sequence, including the stale attempt that raised.
        self.clicks.append(selector)
        if selector in self.custom_errors:
            raise self.custom_errors[selector]
        if selector in self.fail_selectors:
            raise TimeoutError(f"locator '{selector}' not found")

    def fill_element(self, selector: str, value: str) -> None:
        self.fills.append((selector, value))
        if selector in self.fail_selectors:
            raise TimeoutError(f"locator '{selector}' not found")

    def press_key(self, key: str) -> None:
        pass

    def select_option(self, selector: str, value: str) -> None:  # pragma: no cover
        pass

    def hover_element(self, selector: str) -> None:  # pragma: no cover - passthrough
        pass


def _wire_stub(stub: BrowserStub, monkeypatch: pytest.MonkeyPatch) -> None:
    """Wire a BrowserStub into sys.modules so the semantic module uses it."""
    browser_mod = types.ModuleType("gptme.tools.browser")
    setattr(browser_mod, "snapshot_page", stub.snapshot_page)
    setattr(browser_mod, "click_element", stub.click_element)
    setattr(browser_mod, "fill_element", stub.fill_element)
    setattr(browser_mod, "press_key", stub.press_key)
    setattr(browser_mod, "select_option", stub.select_option)
    setattr(browser_mod, "hover_element", stub.hover_element)
    tools_mod = types.ModuleType("gptme.tools")
    setattr(tools_mod, "browser", browser_mod)
    gptme_mod = types.ModuleType("gptme")
    setattr(gptme_mod, "tools", tools_mod)
    monkeypatch.setitem(sys.modules, "gptme", gptme_mod)
    monkeypatch.setitem(sys.modules, "gptme.tools", tools_mod)
    monkeypatch.setitem(sys.modules, "gptme.tools.browser", browser_mod)


@pytest.fixture
def browser_stub(monkeypatch: pytest.MonkeyPatch) -> BrowserStub:
    stub = BrowserStub([SNAPSHOT_V1])
    _wire_stub(stub, monkeypatch)
    return stub


@pytest.fixture
def failing_browser_stub(monkeypatch: pytest.MonkeyPatch) -> BrowserStub:
    """A stub whose snapshot_page raises RuntimeError (browser closed)."""
    stub = BrowserStub([], raise_on_snapshot=True)
    _wire_stub(stub, monkeypatch)
    return stub


# ---------------------------------------------------------------------------
# browser_observe — ranking
# ---------------------------------------------------------------------------


def test_observe_ranks_best_match_first(browser_stub: BrowserStub) -> None:
    results = browser_observe("type into the search box")
    assert results, "expected at least one match"
    assert results[0].selector == "[ref=e2]"


def test_observe_top_k_limits_results(browser_stub: BrowserStub) -> None:
    results = browser_observe("type into the search box", top_k=1)
    assert [r.selector for r in results] == ["[ref=e2]"]


def test_observe_no_match_returns_empty(browser_stub: BrowserStub) -> None:
    # Zero token overlap with every element name, and no role keyword.
    assert browser_observe("purple elephant") == []


def test_observe_llm_rerank_raises_before_snapshot(browser_stub: BrowserStub) -> None:
    # llm_rerank=True must raise immediately, even when no elements would match.
    with pytest.raises(NotImplementedError, match="Path-B"):
        browser_observe("purple elephant", llm_rerank=True)
    with pytest.raises(NotImplementedError, match="Path-B"):
        browser_observe("submit button", llm_rerank=True)


def test_observe_results_are_reusable_observations(browser_stub: BrowserStub) -> None:
    results = browser_observe("the first story link", top_k=1)
    result = results[0]
    assert isinstance(result, ObserveResult)
    assert result.selector == "[ref=e4]"
    assert result.method == "click"


# ---------------------------------------------------------------------------
# browser_observe — ambiguous labels
# ---------------------------------------------------------------------------


def test_observe_surfaces_all_ambiguous_matches_deterministically(
    browser_stub: BrowserStub,
) -> None:
    first = browser_observe("submit button")
    second = browser_observe("submit button")
    # Same snapshot in => identical ranking out (no hidden nondeterminism).
    selectors = [r.selector for r in first]
    assert selectors == [r.selector for r in second]
    # The two "Submit"-labelled buttons are the top two, tied, and ties
    # resolve in document order (stable sort).
    assert selectors[:2] == ["[ref=e5]", "[ref=e6]"]
    # The "Search" button also surfaces: the role boost fires on the
    # "submit" keyword even without name overlap. Pin that behavior.
    assert set(selectors) == {"[ref=e5]", "[ref=e6]", "[ref=e3]"}


def test_act_string_form_dispatches_first_ambiguous_match(
    browser_stub: BrowserStub,
) -> None:
    result = browser_act("click submit")
    assert result.success
    assert result.selector_used == "[ref=e5]"
    assert browser_stub.clicks == ["[ref=e5]"]


# ---------------------------------------------------------------------------
# browser_act — string form basics
# ---------------------------------------------------------------------------


def test_act_string_form_observes_then_dispatches(browser_stub: BrowserStub) -> None:
    result = browser_act("open the first story")
    assert result.success
    assert result.selector_used == "[ref=e4]"
    assert browser_stub.clicks == ["[ref=e4]"]


def test_act_no_match_fails_without_dispatch(browser_stub: BrowserStub) -> None:
    # Zero token overlap with every element name, and no role keyword.
    result = browser_act("purple elephant")
    assert not result.success
    assert "no elements matched" in result.message
    assert browser_stub.clicks == []
    assert browser_stub.fills == []


def test_act_unknown_method_fails(browser_stub: BrowserStub) -> None:
    result = browser_act("open the first story", method="dance")
    assert not result.success
    assert "unknown method" in result.message
    assert browser_stub.clicks == []


# ---------------------------------------------------------------------------
# browser_act — stale selectors + re-observe-on-failure
# ---------------------------------------------------------------------------


def _observe_submit(browser_stub: BrowserStub) -> ObserveResult:
    observed = browser_observe("submit button", top_k=1)
    assert observed
    return observed[0]


def test_stale_selector_reobserves_and_retries(browser_stub: BrowserStub) -> None:
    observed = _observe_submit(browser_stub)
    assert observed.selector == "[ref=e5]"
    # Page re-renders: the observed ref no longer resolves; the button now
    # lives at [ref=e9].
    browser_stub.snapshots = [SNAPSHOT_SUBMIT_MOVED]
    browser_stub.fail_selectors.add("[ref=e5]")

    result = browser_act(observed)

    assert result.success
    assert result.selector_used == "[ref=e9]"
    assert browser_stub.clicks == ["[ref=e5]", "[ref=e9]"]


def test_stale_selector_retry_disabled_returns_first_failure(
    browser_stub: BrowserStub,
) -> None:
    observed = _observe_submit(browser_stub)
    browser_stub.snapshots = [SNAPSHOT_SUBMIT_MOVED]
    browser_stub.fail_selectors.add("[ref=e5]")

    result = browser_act(observed, retry_on_stale=False)

    assert not result.success
    assert result.selector_used == "[ref=e5]"
    # Exactly one dispatch — no retry happened.
    assert browser_stub.clicks == ["[ref=e5]"]


def test_stale_selector_retry_fires_when_element_reappears_with_same_selector(
    browser_stub: BrowserStub,
) -> None:
    observed = _observe_submit(browser_stub)
    # The snapshot still shows [ref=e5], so re-observe returns the same selector.
    # The element may have been transiently absent (DOM flicker) — since re-observe
    # confirms it exists, the code must retry even when the selector is unchanged.
    # Here the element still fails in dispatch (permanently in fail_selectors),
    # so result is False, but both the original and retry dispatches must fire.
    browser_stub.fail_selectors.add("[ref=e5]")

    result = browser_act(observed)

    assert not result.success
    # Original attempt + retry with the same selector.
    assert browser_stub.clicks == ["[ref=e5]", "[ref=e5]"]


def test_stale_selector_retry_uses_method_and_arguments_override(
    browser_stub: BrowserStub,
) -> None:
    observed = browser_observe("type into the search box", top_k=1)[0]
    assert observed.selector == "[ref=e2]"
    browser_stub.snapshots = [SNAPSHOT_SEARCH_MOVED]
    browser_stub.fail_selectors.add("[ref=e2]")

    result = browser_act(observed, method="fill", arguments=["rust async"])

    assert result.success
    assert result.selector_used == "[ref=e8]"
    # The stale attempt is recorded too, followed by the successful retry.
    assert browser_stub.fills == [
        ("[ref=e2]", "rust async"),
        ("[ref=e8]", "rust async"),
    ]


# ---------------------------------------------------------------------------
# P1 fix: method inferred from role, not hardcoded to "click"
# ---------------------------------------------------------------------------


def test_observe_textbox_returns_fill_method(browser_stub: BrowserStub) -> None:
    # SNAPSHOT_V1 has '- textbox "Search the news" [ref=e2]' and
    # '- textbox "Email" [ref=e7]'. Observing either must return method="fill".
    results = browser_observe("type into the search box")
    assert results, "expected at least one match"
    textbox_results = [r for r in results if r.selector in ("[ref=e2]", "[ref=e7]")]
    assert textbox_results, "expected textbox results"
    for r in textbox_results:
        assert (
            r.method == "fill"
        ), f"textbox should yield method='fill', got {r.method!r}"


# ---------------------------------------------------------------------------
# P1 fix: non-ref bracket attributes are ignored; fallback uses role-name format
# ---------------------------------------------------------------------------

SNAPSHOT_NO_REFS = """\
- heading "Welcome" [level=1]
- link "Home"
- textbox "Search"
- button "Submit"
"""


@pytest.fixture
def no_ref_browser_stub(monkeypatch: pytest.MonkeyPatch) -> BrowserStub:
    stub = BrowserStub([SNAPSHOT_NO_REFS])
    _wire_stub(stub, monkeypatch)
    return stub


def test_non_ref_bracket_ignored_uses_role_name_selector(
    no_ref_browser_stub: BrowserStub,
) -> None:
    # The heading has [level=1] — that is NOT a ref= attribute and must be
    # ignored. The fallback selector must be role=heading[name='Welcome'].
    results = browser_observe("welcome heading", top_k=5)
    heading_results = [r for r in results if "Welcome" in r.description]
    assert heading_results, "expected a match for the heading"
    r = heading_results[0]
    assert (
        r.selector == "role=heading[name='Welcome']"
    ), f"non-ref bracket should produce role-name selector, got {r.selector!r}"
    assert "[level=" not in r.selector


def test_no_ref_element_uses_role_name_selector(
    no_ref_browser_stub: BrowserStub,
) -> None:
    # Elements without any bracket content also fall back to role-name format.
    results = browser_observe("home link", top_k=5)
    link_results = [r for r in results if "Home" in r.description]
    assert link_results, "expected a match for the Home link"
    assert link_results[0].selector == "role=link[name='Home']"


SNAPSHOT_APOSTROPHE = """\
- button "What's new"
- link "John's story"
"""


@pytest.fixture
def apostrophe_browser_stub(monkeypatch: pytest.MonkeyPatch) -> BrowserStub:
    stub = BrowserStub([SNAPSHOT_APOSTROPHE])
    _wire_stub(stub, monkeypatch)
    return stub


def test_selector_escapes_single_quotes_in_name(
    apostrophe_browser_stub: BrowserStub,
) -> None:
    # Names with apostrophes must produce valid Playwright selectors.
    # "role=button[name='What's new']" is invalid — apostrophe breaks the
    # CSS attribute selector. The selector must escape it.
    results = browser_observe("new button", top_k=5)
    matches = [r for r in results if "What" in r.description]
    assert matches, "expected a match for the apostrophe button"
    sel = matches[0].selector
    # Must not contain an unescaped bare ' that would break the selector.
    assert "\\'" in sel, f"apostrophe must be escaped in selector: {sel!r}"


SNAPSHOT_DQUOTE = '- button "Say \\"Hello\\""\n- link "Normal"\n'
# The above string value is: - button "Say \"Hello\""
# Representing a button whose accessible name is: Say "Hello"


@pytest.fixture
def dquote_browser_stub(monkeypatch: pytest.MonkeyPatch) -> BrowserStub:
    stub = BrowserStub([SNAPSHOT_DQUOTE])
    _wire_stub(stub, monkeypatch)
    return stub


def test_observe_handles_double_quote_in_element_name(
    dquote_browser_stub: BrowserStub,
) -> None:
    # An element whose ARIA name contains a double quote (escaped as \" in the
    # snapshot) must not be silently dropped by the parser.
    results = browser_observe("say hello button", top_k=5)
    assert results, "button with double-quoted name must not be silently dropped"
    assert any("Hello" in r.description for r in results)


SNAPSHOT_MIXED_ATTRS = """\
- button "Submit" [ref=e5, level=1]
- heading "Title" [ref=e6, expanded]
"""


@pytest.fixture
def mixed_attr_browser_stub(monkeypatch: pytest.MonkeyPatch) -> BrowserStub:
    stub = BrowserStub([SNAPSHOT_MIXED_ATTRS])
    _wire_stub(stub, monkeypatch)
    return stub


def test_multi_attr_bracket_extracts_only_ref(
    mixed_attr_browser_stub: BrowserStub,
) -> None:
    # When a snapshot line has multiple bracket attributes like "[ref=e5, level=1]",
    # only the ref=VALUE token must appear in the selector. "[ref=e5, level=1]" is
    # not a valid Playwright selector and would break click_element/fill_element.
    results = browser_observe("submit button", top_k=1)
    assert results, "expected a match"
    r = results[0]
    assert r.selector == "[ref=e5]", f"expected only ref token, got {r.selector!r}"
    assert "level" not in r.selector
    assert "," not in r.selector


# ---------------------------------------------------------------------------
# browser_extract
# ---------------------------------------------------------------------------


def test_extract_without_instruction_returns_raw_snapshot(
    browser_stub: BrowserStub,
) -> None:
    result = browser_extract()
    assert result.success
    assert result.data == SNAPSHOT_V1
    assert result.llm_calls == 0


def test_extract_with_instruction_returns_raw_snapshot_in_path_a(
    browser_stub: BrowserStub,
) -> None:
    # Path A ignores the instruction and always returns the raw ARIA snapshot.
    # LLM-backed instruction-based extraction is a Path-B feature.
    result = browser_extract("all comment counts")
    assert result.success
    assert isinstance(result.data, str)
    assert result.llm_calls == 0


def test_extract_with_schema_returns_clear_path_b_error(
    browser_stub: BrowserStub,
) -> None:
    # Passing schema= in Path A must return a clear error, not silently return
    # raw untyped data while the caller believes schema validation ran.
    class FakeSchema:
        pass

    result = browser_extract(schema=FakeSchema)
    assert not result.success
    assert isinstance(result.data, dict)
    assert "error" in result.data
    # Must not have fetched a snapshot (schema check is before I/O).
    assert browser_stub.snapshot_calls == 0


# ---------------------------------------------------------------------------
# P1 fix: snapshot failures return graceful results, not unhandled exceptions
# ---------------------------------------------------------------------------


def test_observe_snapshot_failure_returns_empty(
    failing_browser_stub: BrowserStub,
) -> None:
    # If the browser raises (closed page, PlaywrightError, etc.), observe
    # must return [] instead of propagating the exception to the caller.
    result = browser_observe("the submit button")
    assert result == []


def test_extract_snapshot_failure_returns_failed_result(
    failing_browser_stub: BrowserStub,
) -> None:
    # If the browser raises, extract must return ExtractResult(success=False)
    # instead of propagating the exception.
    result = browser_extract()
    assert not result.success
    assert isinstance(result.data, dict)
    assert "error" in result.data


# ---------------------------------------------------------------------------
# P2 fix: press focuses input elements before pressing the key
# P1 fix: press does NOT click button/link elements (avoids double-activation)
# ---------------------------------------------------------------------------


def test_act_press_focuses_input_element_before_pressing(
    browser_stub: BrowserStub,
) -> None:
    # For input-type elements (textbox → element_method="fill"), click to focus
    # before pressing so the key lands on the correct element.
    observed = browser_observe("search the news", top_k=1)[0]
    assert observed.method == "fill", "expected textbox with fill method"
    result = browser_act(observed, method="press", arguments=["Enter"])
    assert result.success
    # click_element(sel) must have been called to focus the input element.
    assert observed.selector in browser_stub.clicks


def test_act_press_on_button_returns_clear_error(
    browser_stub: BrowserStub,
) -> None:
    # For button/link elements (element_method="click"), pressing a key requires
    # focusing the element first — but gptme's browser tool has no focus-only
    # primitive. Calling click_element would activate the button (double-action).
    # The correct behaviour is to return a clear error directing the caller to
    # use method='click' instead.
    observed = browser_observe("submit button", top_k=1)[0]
    assert observed.method == "click", "expected button with click method"
    result = browser_act(observed, method="press", arguments=["Enter"])
    assert not result.success
    assert "press" in result.message.lower()
    assert "click" in result.message.lower()
    # click_element must NOT have been called (would double-activate the button).
    assert observed.selector not in browser_stub.clicks


# ---------------------------------------------------------------------------
# P2 fix: stale-selector retry uses original instruction, not vague description
# ---------------------------------------------------------------------------


def test_observe_result_stores_original_instruction(browser_stub: BrowserStub) -> None:
    instruction = "the submit button at the bottom of the form"
    results = browser_observe(instruction, top_k=1)
    assert results
    assert results[0].instruction == instruction


def test_stale_selector_retry_uses_original_instruction(
    browser_stub: BrowserStub,
) -> None:
    # Observe with a specific instruction, then simulate a page re-render that
    # moves the selector. The retry re-observe must use the original instruction
    # (not the vague description like "button 'Submit'") to find the element.
    observed = browser_observe("submit button", top_k=1)[0]
    assert observed.instruction == "submit button"
    assert observed.selector == "[ref=e5]"
    browser_stub.snapshots = [SNAPSHOT_SUBMIT_MOVED]
    browser_stub.fail_selectors.add("[ref=e5]")

    result = browser_act(observed)

    assert result.success
    assert result.selector_used == "[ref=e9]"


# ---------------------------------------------------------------------------
# P1 fix: non-locator failures must not trigger stale-selector retry
# (avoids double-acting on partially-executed non-idempotent actions)
# ---------------------------------------------------------------------------


def test_stale_selector_retry_triggered_on_pure_timeout(
    browser_stub: BrowserStub,
) -> None:
    """A plain 'Timeout Xms exceeded.' without navigation/detach markers MUST retry.

    Playwright raises 'Timeout 30000ms exceeded.' when a locator never resolved
    and gptme's browser backend only surfaces the first exception line (stripping
    the 'waiting for locator(...)' call log). The inverted guard must not block
    the retry for this case.
    """
    observed = browser_observe("submit button", top_k=1)[0]
    assert observed.selector == "[ref=e5]"

    # Simulate Playwright's first-line-only locator-not-found timeout.
    browser_stub.custom_errors["[ref=e5]"] = TimeoutError("Timeout 30000ms exceeded.")
    # Page re-renders with the submit button at a fresh ref.
    browser_stub.snapshots = [SNAPSHOT_SUBMIT_MOVED]

    result = browser_act(observed)

    # Original attempt + retry on the fresh selector — both dispatches must fire.
    assert browser_stub.clicks == ["[ref=e5]", "[ref=e9]"]
    assert result.success  # retry on [ref=e9] succeeds


def test_stale_selector_retry_skipped_on_non_locator_failure(
    browser_stub: BrowserStub,
) -> None:
    """A navigation timeout (with 'navigation' in the message) must NOT be retried.

    If a click triggered navigation and then timed out, the action may have
    already executed.  Retrying would double-act (double form submission, double
    navigation).  The guard must recognise that "Timeout: navigation to '...'"
    is a post-action failure and return the first result immediately.
    """
    observed = browser_observe("submit button", top_k=1)[0]
    assert observed.selector == "[ref=e5]"

    # Page re-renders so retry *would* find a different selector — but should not.
    browser_stub.snapshots = [SNAPSHOT_SUBMIT_MOVED]
    browser_stub.custom_errors["[ref=e5]"] = TimeoutError(
        "Timeout: navigation to 'https://example.com/' exceeded 30000ms"
    )

    result = browser_act(observed)

    assert not result.success
    # Only one dispatch — no retry.
    assert browser_stub.clicks == ["[ref=e5]"]


# ---------------------------------------------------------------------------
# P1 fix: DOM-detach phrases do NOT trigger stale-selector retry (double-action
# guard: a click that triggers navigation produces "not attached" AFTER the
# action already executed; retrying would double-submit the form).
# ---------------------------------------------------------------------------


def test_stale_selector_retry_skipped_on_dom_detach(
    browser_stub: BrowserStub,
) -> None:
    """'Element is not attached to the DOM' must NOT trigger the stale-selector retry.

    A click that triggers a page navigation causes the old element to detach
    AFTER the click already executed.  Retrying would double-submit the form or
    double-navigate.  The guard must treat this as a non-locator failure and
    return the original failure immediately.
    """
    observed = browser_observe("submit button", top_k=1)[0]
    assert observed.selector == "[ref=e5]"
    # Action executes (navigation), then the element detaches.
    browser_stub.custom_errors["[ref=e5]"] = RuntimeError(
        "Element is not attached to the DOM"
    )

    result = browser_act(observed)

    # Must not retry — only the original click attempt, no second click.
    assert not result.success
    assert browser_stub.clicks == ["[ref=e5]"]


# ---------------------------------------------------------------------------
# P1 fix: string-form browser_act with fill element returns clear error
# ---------------------------------------------------------------------------


def test_act_string_form_fill_without_value_returns_clear_error(
    browser_stub: BrowserStub,
) -> None:
    """browser_act(str) matching a fill element must return a helpful error.

    When the instruction matches a textbox (method='fill') but no value was
    provided via arguments=, the code has no value to fill in.  It must return
    a clear message instructing the caller to use explicit arguments= instead
    of propagating an opaque AssertionError.
    """
    # "type into the search box" matches the textbox [ref=e2] with method=fill.
    result = browser_act("type into the search box")
    assert not result.success
    assert "fill" in result.message.lower()
    assert "arguments" in result.message.lower()
    # Must not have dispatched to fill_element at all (no value to fill).
    assert browser_stub.fills == []


def test_act_observed_form_fill_without_value_returns_clear_error(
    browser_stub: BrowserStub,
) -> None:
    """browser_act(ObserveResult) with method=fill and no value must not assert.

    The string-form guard used to be exclusive to `isinstance(..., str)`, so
    callers who correctly reused an observed textbox selector without
    arguments=['value'] got an opaque AssertionError from _dispatch_action.
    Both invocation forms must share the same clear error contract.
    """
    observed = browser_observe("type into the search box", top_k=1)[0]
    assert observed.method == "fill"
    result = browser_act(observed)
    assert not result.success
    assert "fill" in result.message.lower()
    assert "arguments" in result.message.lower()
    assert "AssertionError" not in result.message
    assert browser_stub.fills == []


# ---------------------------------------------------------------------------
# browser_act — string form must not dispatch an element the request never named
# (gptme/gptme-contrib#3738)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("snapshot", "instruction"),
    [
        ('- button "Delete account" [ref=e1]\n', "click Cancel"),
        ('- button "Delete account" [ref=e1]\n', "click the Cancel button"),
        ('- button "Delete project" [ref=e1]\n', "click the Checkout link"),
        ('- button "Click here to delete" [ref=e1]\n', "click Cancel"),
        ('- textbox "Password" [ref=e1]\n', "type into the email field"),
        ('- button "Sign in" [ref=e1]\n', "click Log in"),
        # Role-only request, but two buttons: which one is meant is unknown.
        (
            '- button "Cancel" [ref=e1]\n- button "Delete" [ref=e2]\n',
            "click the button",
        ),
        # One shared word is not a name: each side adds its own (review finding).
        ('- button "Delete account" [ref=e1]\n', "cancel my account"),
        ('- button "Delete account" [ref=e1]\n', "click the Delete project button"),
        # An action word is a label only when it is the whole label.
        ('- button "Click here to delete" [ref=e1]\n', "click"),
        # A locative word ("here") is not identifying either.
        (
            '- button "Click here to delete" [ref=e1]\n',
            "click cancel here",
        ),
        (
            '- button "Delete account" [ref=e1]\n- link "Settings" [ref=e2]\n',
            "click cancel account",
        ),
        # The shared word with another particle is another action (#4300).
        ('- button "Log out" [ref=e1]\n', "click log in"),
        ('- button "Log out" [ref=e1]\n', "log into my account"),
        ('- button "Log in" [ref=e1]\n', "click log out in the header"),
        ('- button "Sign up" [ref=e1]\n', "sign in"),
        ('- button "Sign out" [ref=e1]\n', "sign in"),
        ('- button "Turn on notifications" [ref=e1]\n', "turn notifications off"),
        *[
            ('- button "Turn on notifications" [ref=e1]\n', instruction)
            for instruction in (
                "turn notifications off on this page",
                "turn notifications off here on the screen",
                "turn notifications off now on the form",
            )
        ],
        (
            '- button "Turn off notifications" [ref=e1]\n',
            "turn notifications on in this page",
        ),
        # Only login verbs treat "in" and "on" as interchangeable.
        ('- button "Turn in assignment" [ref=e1]\n', "turn on"),
        ('- button "Turn on" [ref=e1]\n', "turn in assignment"),
        ('- button "Check in" [ref=e1]\n', "check on"),
        ('- button "Check on" [ref=e1]\n', "check in"),
        ('- button "Put in" [ref=e1]\n', "put on"),
        ('- button "Put on" [ref=e1]\n', "put in"),
        ('- button "Put on jacket" [ref=e1]\n', "put jacket in the box"),
        ('- button "Put on jacket" [ref=e1]\n', "put the jacket into the box"),
        ('- button "Put it on" [ref=e1]\n', "put it in"),
        ('- button "Check guests in" [ref=e1]\n', "check on guests"),
        ('- button "Check on guests" [ref=e1]\n', "check the guests in on this page"),
        (
            '- button "Put on jacket" [ref=e1]\n',
            "put the jacket in the box on this page",
        ),
        ('- button "Check it on" [ref=e1]\n', "check it in button"),
        ('- button "Turn in lamp" [ref=e1]\n', "turn on the lamp in this room"),
        # A shared particle alone does not name the element.
        ('- button "Log out" [ref=e1]\n', "click check out"),
        ('- button "Check out" [ref=e1]\n', "log out"),
        ('- button "Log out of account" [ref=e1]\n', "check out account"),
        ('- button "Log me out" [ref=e1]\n', "check me out"),
        # A negated word is not a request for it.
        ('- button "Delete" [ref=e1]\n', "do not delete"),
        # Every identifying word in a negated clause stays excluded.
        ('- button "File" [ref=e1]\n', "don't delete the file"),
        ('- button "Account" [ref=e1]\n', "do not delete the account"),
        ('- button "Project" [ref=e1]\n', "never delete the project"),
        # Contractions, with either apostrophe or none.
        ('- button "File" [ref=e1]\n', "dont delete the file"),
        ('- button "File" [ref=e1]\n', "can't delete the file"),
        ('- button "File" [ref=e1]\n', "won't delete the file"),
        ('- button "Account" [ref=e1]\n', "shouldn't delete the account"),
        ('- button "File" [ref=e1]\n', "isn’t it the file to delete"),
        # A role mentioned only in an exclusion cannot supply a fallback target.
        ('- link "Home" [ref=e1]\n', "click Save, not the link"),
        # "Check out" is not the instruction to check a box in a drawer.
        ('- button "Check out" [ref=e1]\n', "check the box in the drawer"),
        ('- button "Delete" [ref=e1]\n', "don’t click the delete button"),
        ('- button "Delete" [ref=e1]\n', "do not click the button"),
        ('- button "Do not disturb" [ref=e1]\n', "do not click the button"),
        ('- button "Do not submit" [ref=e1]\n', "click the submit button"),
        ('- button "Do not archive (yet)" [ref=e1]\n', "archive"),
        ('- button "(Don\'t archive)" [ref=e1]\n', "archive"),
        ('- button "Account (sign out)" [ref=e1]\n', "sign in"),
        ('- link "Don\'t open" [ref=e1]\n', "open the link"),
        ('- button "Don\'t save" [ref=e1]\n', "click save"),
        ('- button "Submit" [ref=e1]\n', "please do not submit"),
        ('- button "Enter" [ref=e1]\n', "press submit, don't press enter"),
        # If only the excluded variant exists, do not fall back to it.
        ('- button "Save as draft" [ref=e1]\n', "click Save, not Save as draft"),
        ('- button "Save" [ref=e1]\n', "click Save as draft, not Save"),
        ('- button "Save" [ref=e1]\n', "click Save, not Save"),
        ('- button "Delete" [ref=e1]\n', "do not delete, not Save"),
        ('- button "Delete account" [ref=e1]\n', "click the button, not Delete"),
        ('- button "Save and publish" [ref=e1]\n', "click Save, not Save"),
    ],
)
def test_act_string_form_refuses_unnamed_element(
    monkeypatch: pytest.MonkeyPatch, snapshot: str, instruction: str
) -> None:
    stub = BrowserStub([snapshot])
    _wire_stub(stub, monkeypatch)
    result = browser_act(instruction, arguments=["x"], retry_on_stale=False)
    assert not result.success
    assert "no elements matched" in result.message
    assert stub.clicks == []
    assert stub.fills == []


@pytest.mark.parametrize(
    "instruction",
    [
        "click Save, not the link",
        "click Save, not Save as draft",
        "click Save as draft but not Save",
        "click Save instead of Save as draft",
        "don't press enter, click save",
        "click save, not now",
        "scroll down and click sign in",
        "turn notifications off with the toggle on this page",
        "log out and sign in",
    ],
)
def test_browser_act_refuses_an_exclusion_or_unmatched_direction(
    monkeypatch: pytest.MonkeyPatch, instruction: str
) -> None:
    # The string form names one element; it never works out which of two is meant,
    # not even when the wanted one is on the page (#4300 review).
    stub = BrowserStub(
        [
            '- link "Save" [ref=e1]\n- button "Save" [ref=e2]\n'
            '- button "Save as draft" [ref=e3]\n- button "Sign in" [ref=e4]\n'
            '- button "Turn on notifications" [ref=e5]\n- button "Not now" [ref=e6]\n'
        ]
    )
    _wire_stub(stub, monkeypatch)
    result = browser_act(instruction, retry_on_stale=False)
    assert not result.success
    assert stub.clicks == []
    assert stub.fills == []


def test_browser_act_says_that_an_exclusion_is_not_supported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub = BrowserStub(['- button "Save" [ref=e1]\n'])
    _wire_stub(stub, monkeypatch)
    excluded = browser_act("click Save, not the link", retry_on_stale=False)
    assert "exclusions are not supported" in excluded.message
    absent = browser_act("click Cancel", retry_on_stale=False)
    assert "exclusions" not in absent.message


@pytest.mark.parametrize(
    ("snapshot", "instruction", "selector"),
    [
        # A role-only request naming the page's only button.
        (
            '- link "Home" [ref=e1]\n- button "Delete account" [ref=e2]\n',
            "click the button",
            "[ref=e2]",
        ),
        # It says nothing about the action, so the button's name can't contradict it.
        ('- button "Sign up" [ref=e1]\n', "click the button", "[ref=e1]"),
        ('- button "Sign up" [ref=e1]\n', "click the button on this page", "[ref=e1]"),
        ('- button "Don\'t save" [ref=e1]\n', "press the button", "[ref=e1]"),
        # A note in brackets does not negate the label.
        ('- button "Archive (not recommended)" [ref=e1]\n', "archive", "[ref=e1]"),
        ('- button "Continue (opens pop-up)" [ref=e1]\n', "continue", "[ref=e1]"),
        ('- link "Sign up" [ref=e1]\n', "open the link", "[ref=e1]"),
        ('- link "Open pop-up" [ref=e1]\n', "open the link", "[ref=e1]"),
        # The action word is itself the label.
        ('- button "Submit" [ref=e1]\n', "submit", "[ref=e1]"),
        # The requested action is there, next to its opposite (#4300).
        (
            '- button "Log out" [ref=e1]\n- button "Log in" [ref=e2]\n',
            "click log in",
            "[ref=e2]",
        ),
        # "in" and "on" usually say where.
        ('- button "Sign in" [ref=e1]\n', "sign in on this page", "[ref=e1]"),
        ('- button "Log out" [ref=e1]\n', "click log out in the header", "[ref=e1]"),
        ('- button "Log on" [ref=e1]\n', "click log in", "[ref=e1]"),
        ('- button "Log in" [ref=e1]\n', "click log on", "[ref=e1]"),
        ('- button "Sign on" [ref=e1]\n', "click sign in", "[ref=e1]"),
        ('- button "Sign in" [ref=e1]\n', "click sign on", "[ref=e1]"),
        ('- link "Open in new tab" [ref=e1]\n', "click new tab", "[ref=e1]"),
        ('- button "Move up" [ref=e1]\n', "click up", "[ref=e1]"),
        ('- button "Check out" [ref=e1]\n', "check out my cart", "[ref=e1]"),
        # A negation that is part of the label.
        ('- button "Don\'t save" [ref=e1]\n', "click don't save", "[ref=e1]"),
        ('- button "Not now" [ref=e1]\n', "click not now", "[ref=e1]"),
        ('- link "No thanks" [ref=e1]\n', "open the No thanks link", "[ref=e1]"),
        # A negated label may say where it is.
        ('- button "Not now" [ref=e1]\n', "click not now in the header", "[ref=e1]"),
        (
            '- button "Don\'t save" [ref=e1]\n',
            "press the don’t save button on this page",
            "[ref=e1]",
        ),
        # The request is one whole part of a longer label.
        ('- link "Sign in or sign up" [ref=e1]\n', "click sign in", "[ref=e1]"),
        ('- link "Sign up for free" [ref=e1]\n', "click sign up", "[ref=e1]"),
        ('- link "Sign in to work on it" [ref=e1]\n', "sign in to work", "[ref=e1]"),
        *[
            (f'- button "{name}" [ref=e1]\n', instruction, "[ref=e1]")
            for name in ("Turn on notifications", "Notifications on")
            for instruction in (
                "turn notifications on in the settings",
                "turn on notifications in the settings",
                "in the settings turn on notifications",
            )
        ],
        ('- button "Log me out" [ref=e1]\n', "log out", "[ref=e1]"),
        (
            '- button "Notifications off" [ref=e1]\n',
            "turn off notifications",
            "[ref=e1]",
        ),
        # The role boost ranks the unrelated button first; act skips to the
        # element the request names.
        (
            '- button "Delete account" [ref=e1]\n- link "Cancel" [ref=e2]\n',
            "click cancel at the very bottom of the page here now",
            "[ref=e2]",
        ),
        # A locative word shared with a boosted button must not pick the button.
        (
            '- button "Click here to delete" [ref=e1]\n- link "Cancel" [ref=e2]\n',
            "click cancel here",
            "[ref=e2]",
        ),
        # The query names only part of the name.
        ('- button "Save and publish" [ref=e1]\n', "click save", "[ref=e1]"),
        # Descriptive words the name lacks do not veto a name the query covers.
        (
            '- button "Cancel" [ref=e1]\n',
            "click the big blue cancel button",
            "[ref=e1]",
        ),
        # The docstring's own example: only locative words besides the label.
        (
            '- button "Submit" [ref=e1]\n',
            "the submit button at the bottom of the form",
            "[ref=e1]",
        ),
        # A boosted unrelated button that shares a noun loses to the named link.
        (
            '- button "Delete account" [ref=e1]\n- link "Cancel" [ref=e2]\n',
            "click cancel account",
            "[ref=e2]",
        ),
    ],
)
def test_act_string_form_dispatches_named_element(
    monkeypatch: pytest.MonkeyPatch, snapshot: str, instruction: str, selector: str
) -> None:
    stub = BrowserStub([snapshot])
    _wire_stub(stub, monkeypatch)
    result = browser_act(instruction, retry_on_stale=False)
    assert result.success, result.message
    assert stub.clicks == [selector]


def test_observe_still_surfaces_zero_overlap_role_boost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # observe() is a ranking for the caller to inspect, so the role boost stays.
    stub = BrowserStub(['- button "Delete account" [ref=e1]\n'])
    _wire_stub(stub, monkeypatch)
    assert [r.selector for r in browser_observe("click Cancel")] == ["[ref=e1]"]


# ---------------------------------------------------------------------------
# Ranking ties: an exact name beats a longer one (gptme/gptme-contrib#3739)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("snapshot", "instruction", "selector"),
    [
        (
            '- button "Save and publish" [ref=e1]\n- button "Save" [ref=e2]\n',
            "Save",
            "[ref=e2]",
        ),
        (
            '- button "Sign in with Google" [ref=e1]\n- button "Sign in" [ref=e2]\n',
            "click the Sign in button",
            "[ref=e2]",
        ),
    ],
)
def test_exact_name_beats_longer_name(
    monkeypatch: pytest.MonkeyPatch, snapshot: str, instruction: str, selector: str
) -> None:
    stub = BrowserStub([snapshot])
    _wire_stub(stub, monkeypatch)
    assert browser_observe(instruction, top_k=1)[0].selector == selector
    result = browser_act(instruction, retry_on_stale=False)
    assert result.success, result.message
    assert stub.clicks == [selector]
