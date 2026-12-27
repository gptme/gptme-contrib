"""What the /browser page does with queued speech when a call ends."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import gptme_voice
import pytest

PAGE = Path(gptme_voice.__file__).parent / "static" / "index.html"
HARNESS = Path(__file__).parent / "browser_page_harness.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="needs node")


def _run(scenario: str) -> dict:
    result = subprocess.run(
        ["node", str(HARNESS), str(PAGE), scenario],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize("scenario", ["close", "hangup"])
def test_goodbye_plays_to_the_end_when_the_agent_hangs_up(scenario: str):
    page = _run(scenario)
    assert page["queued"] == 3
    assert page["cut_off"] == 0
    assert page["mic_stopped"]
    assert page["status"] == "Call ended."
    # The indicator goes out once the speech has played.
    assert page["speaking"] and not page["speaking_after"]


@pytest.mark.parametrize("scenario", ["disconnect", "error", "crash"])
def test_speech_stops_at_once_when_the_call_does_not_end_normally(scenario: str):
    page = _run(scenario)
    assert page["queued"] == 3
    assert page["cut_off"] == 3
    assert page["mic_stopped"]
    assert page["open_contexts"] == 0


def test_a_new_call_silences_the_last_goodbye():
    page = _run("redial")
    assert page["cut_off"] == 0
    assert page["cut_off_by_next_call"] == 3


def test_a_normal_close_after_the_speech_has_played_closes_playback():
    page = _run("played")
    assert page["open_before"] == 1
    assert not page["speaking"]
    assert page["open_contexts"] == 0
