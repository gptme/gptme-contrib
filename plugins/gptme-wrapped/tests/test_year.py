"""Five made-up conversations of 2026, compared with `gptme-util chats stats`."""

import json
import logging
import os
import time
from collections.abc import Iterator
from datetime import datetime
from importlib.metadata import version
from pathlib import Path

import pytest
from click.testing import CliRunner
from gptme.tools.chats import conversation_stats
from gptme_wrapped.__main__ import main
from gptme_wrapped.page import fmt_count, render_page, short_model
from gptme_wrapped.stats import _price, wrapped_stats
from gptme_wrapped.tools import wrapped_heatmap

SONNET = "anthropic/claude-sonnet-4-6"  # $3 in, $15 out, $0.30 cache read, $3.75 write


def msg(role: str, at: str, content: str = "SECRET-TEXT", **metadata) -> dict:
    row = {"role": role, "content": content, "timestamp": at}
    return row | ({"metadata": metadata} if metadata else {})


def usage(fresh: int, out: int, read: int = 0, written: int = 0) -> dict:
    return {
        "input_tokens": fresh,
        "output_tokens": out,
        "cache_read_tokens": read,
        "cache_creation_tokens": written,
    }


def write(logs: Path, name: str, rows: list[dict]) -> Path:
    path = logs / name / "conversation.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


@pytest.fixture
def logs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("GPTME_LOGS_HOME", str(tmp_path / "logs"))
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    logs = tmp_path / "logs"
    save = '@save(call-1): {"path": "secret-plan.py", "content": "x"}'
    write(
        logs,
        "2026-03-02-running-red-cat",
        [
            msg("user", "2026-03-02T10:00:00"),
            # 1000 * 3 + 100 * 15 + 18000 * 0.3 + 0 = 9900 per million
            msg(
                "assistant",
                "2026-03-02T10:10:00",
                save,
                model=SONNET,
                cost=0.0099,
                usage=usage(1000, 100, 18000),
            ),
            msg("system", "2026-03-02T10:10:05", "Saved to secret-plan.py"),
            msg(
                "system", "2026-03-02T10:10:09", "Saved to secret-plan.py (overwritten)"
            ),
            msg("user", "2026-03-02T15:00:00"),  # hours later: not time with gptme
        ],
    )
    web = write(
        logs,
        "chat-2026-05-04T08-00-00-000Z",
        [
            msg("user", "2026-05-04T08:00:00Z"),
            msg(
                "assistant",
                "2026-05-04T08:01:00+00:00",
                "```shell\nls\n```",
                model="openai-subscription/gpt-6.1-sol",
                usage=usage(500, 50, 400),
            ),
        ],
    )
    (web.parent / "branches").mkdir()
    (web.parent / "branches" / "main-edit-0.jsonl").write_text(web.read_text())
    write(
        logs,
        "my-own-name",
        [
            msg("user", "2026-05-04T09:00:00"),
            # Older gptme wrote the token fields without "usage".
            msg(
                "assistant",
                "2026-05-04T09:02:00",
                model="mycorp/secret-model@eu",
                **usage(10, 5),
            ),
        ],
    )
    write(logs, "1767225600000", [msg("user", "2026-01-01T12:00:00")])
    write(
        logs,
        "several-models",
        [
            msg("assistant", "2026-12-24T23:59:00", '@weird secret.csv(c-1): {"a": 1}'),
            # Written by a gptme that knew other prices: not comparable.
            msg(
                "assistant",
                "2026-12-24T23:59:30",
                model="openai/gpt-5",
                cost=5.0,
                usage=usage(1000, 10, 100),
            ),
            msg(
                "assistant",
                "2026-12-24T23:59:40",
                model=SONNET,
                cost=0.003,
                usage=usage(1000, 0),
            ),
        ],
    )
    write(logs, "test-left-out", [msg("user", "2026-06-01T12:00:00")])
    old = write(logs, "2025-12-01-old", [msg("user", "2025-12-01T12:00:00")])
    os.utime(old, (1764590400, 1764590400))
    yield logs
    monkeypatch.undo()
    time.tzset()


def test_numbers_agree_with_chats_stats(
    logs: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    stats = wrapped_stats(2026)
    capsys.readouterr()
    conversation_stats(since="2026-01-01", as_json=True)
    theirs = json.loads(capsys.readouterr().out)

    assert stats["conversations"] == theirs["total_conversations"] == 5
    assert stats["messages"] == theirs["total_messages"] == 13
    assert stats["cost"] == pytest.approx(theirs["total_cost"], abs=1e-4)
    for key in ("input_tokens", "output_tokens", "cache_read_tokens"):
        assert stats[key] == theirs[f"total_{key}"]
    # Each request counts for its own model, not the conversation's.
    assert stats["models"][SONNET]["cost"] == pytest.approx(0.0129)
    assert stats["models"]["openai/gpt-5"]["cost"] == pytest.approx(5.0)
    # gptme before 0.36 (gptme/gptme#4583) gave a chat's whole cost to one model.
    if tuple(map(int, version("gptme").split(".")[:2])) >= (0, 36):
        for name, model in stats["models"].items():
            assert model["cost"] == pytest.approx(theirs["by_model"][name]["cost"])


def test_what_the_year_holds(logs: Path) -> None:
    stats = wrapped_stats(2026)
    assert stats["cache_hit_rate"] == pytest.approx(18500 / 22010)
    assert stats["files_changed"] == 1
    assert stats["tools"] == {"save": 1, "shell": 1, "other": 1}
    assert stats["by_day"]["2026-05-04"]["conversations"] == 2
    assert stats["active_seconds"] == 609 + 60 + 120 + 40
    assert stats["longest"] == {"seconds": 609, "day": "2026-03-02", "tool_calls": 1}


def test_money_without_the_cache_only_at_a_known_price(logs: Path) -> None:
    meta = _price(SONNET)
    if meta is None or (meta.price_input, meta.price_output) != (3, 15):
        pytest.skip("this gptme does not list Sonnet 4.6 at $3/$15")
    stats = wrapped_stats(2026)
    # 19000 * 3 + 100 * 15 = 58500 per million, and 1000 * 3 for the other request
    assert stats["models"][SONNET]["cost_uncached"] == pytest.approx(0.0615)
    assert stats["models"]["openai/gpt-5"]["cost_uncached"] is None
    assert stats["cost_compared"] == pytest.approx(0.0129)
    assert stats["cost_uncached"] == pytest.approx(0.0615)
    pricing = {name: model["pricing"] for name, model in stats["models"].items()}
    assert pricing["openai-subscription/gpt-6.1-sol"] == "subscription"
    assert pricing["mycorp/secret-model@eu"] == "unknown"


def test_a_conversation_over_new_year_counts_in_both(tmp_path: Path) -> None:
    rows = [msg("user", "2025-12-31T23:59:00"), msg("user", "2026-01-01T00:01:00")]
    write(tmp_path, "party", rows)
    for year in (2025, 2026):
        stats = wrapped_stats(year, logs_dir=tmp_path)
        assert (stats["conversations"], stats["messages"]) == (1, 1)


def test_broken_rows_do_not_stop_the_count(tmp_path: Path) -> None:
    good = msg("user", "2026-02-02T10:00:00")
    odd = {"role": "assistant", "content": None, "timestamp": 5, "metadata": "x"}
    bad_usage = msg("assistant", "2026-02-02T10:00:01", cost="1", usage={"a": 1})
    path = write(tmp_path, "broken", [good, odd, bad_usage])
    with path.open("ab") as f:
        f.write(b'[]\n{"role": "us\xff\n')
    assert wrapped_stats(2026, logs_dir=tmp_path)["messages"] == 3


def test_page_has_no_private_text_and_loads_nothing(logs: Path) -> None:
    page = render_page(wrapped_stats(2026))
    assert "Your 2026 with gptme" in page
    for private in ("SECRET", "secret-plan", "secret.csv", "mycorp", "my-own-name"):
        assert private not in page
    assert "http" not in page.replace("http://www.w3.org/2000/svg", "")
    picture = page[page.index("<svg") : page.index("</svg>")]
    assert "$" not in picture
    for level in range(1, 5):  # four different days, four shades
        assert f'<b class="l{level}" title' in page


def test_picture_rounds_the_hours(tmp_path: Path) -> None:
    # 1.9 hours: a message every ten minutes, and a last one after four
    times = [f"2026-02-02T{10 + n // 6}:{n % 6}0:00" for n in range(12)]
    rows = [msg("user", at) for at in [*times, "2026-02-02T11:54:00"]]
    write(tmp_path, "long", rows)
    page = render_page(wrapped_stats(2026, logs_dir=tmp_path))
    assert "1 h 54 min" in page
    assert ">2</text>" in page and ">hours</text>" in page


def test_picture_and_tile_agree_just_under_an_hour(tmp_path: Path) -> None:
    times = [f"2026-02-02T10:{n}0:00" for n in range(6)]
    write(tmp_path, "hour", [msg("user", at) for at in [*times, "2026-02-02T10:59:50"]])
    page = render_page(wrapped_stats(2026, logs_dir=tmp_path))
    assert "1 h 0 min" in page
    assert ">1</text>" in page and ">hour</text>" in page


@pytest.mark.parametrize(
    ("n", "text"),
    [(9_999, "9,999"), (10_000, "10.0K"), (999_940, "999.9K"), (999_960, "1.0M")]
    + [(999_960_000, "1.0B")],
)
def test_fmt_count_never_says_1000(n: int, text: str) -> None:
    assert fmt_count(n) == text


@pytest.mark.parametrize(
    ("tail", "text"),
    [
        (["openai-subscription/a", "openai-subscription/b"], "subscription"),
        (["mycorp/a", "openai-subscription/b"], "cost unknown"),
        (["mycorp/a", SONNET], "at least $0.50"),
        (["local/a", "openai-subscription/b"], "local or subscription"),
    ],
)
def test_the_other_models_never_cost_zero(
    tmp_path: Path, tail: list[str], text: str
) -> None:
    models = [f"mycorp/big-{n}" for n in range(8)]
    rows = [
        msg("assistant", "2026-02-02T10:00:00", model=m, usage=usage(9000, 0))
        for m in models
    ]
    for m in tail:
        cost = {"cost": 0.5} if m == SONNET else {}
        rows.append(
            msg("assistant", "2026-02-02T10:00:01", model=m, usage=usage(10, 0), **cost)
        )
    write(tmp_path, "many-models", rows)
    page = render_page(wrapped_stats(2026, logs_dir=tmp_path))
    assert f'2 more</span><span class="value">20 tokens · {text}</span>' in page


def test_heatmap_shows_every_active_day(tmp_path: Path) -> None:
    rows = [msg("user", f"2026-03-0{day}T10:00:00") for day in (2, 3, 4)]
    write(tmp_path, "three-days", rows)
    grid = wrapped_heatmap(2026, logs_dir=tmp_path).split("Legend")[0]
    assert grid.count("█") == 3


def test_page_escapes_model_names(tmp_path: Path) -> None:
    rows = [
        msg(
            "assistant",
            "2026-02-02T10:00:00",
            model="<img src=x>",
            usage=usage(1, 1),
        )
    ]
    write(tmp_path, "odd", rows)
    assert "<img" not in render_page(wrapped_stats(2026, logs_dir=tmp_path))


def test_one_row_for_a_model_with_and_without_a_recorded_cost(tmp_path: Path) -> None:
    rows = [
        msg(
            "assistant",
            "2026-02-02T10:00:00",
            model=SONNET,
            usage=usage(10, 0),
            cost=0.5,
        ),
        msg(
            "assistant",
            "2026-02-02T10:00:01",
            model=f"openrouter/{SONNET}",
            usage=usage(10, 0),
        ),
    ]
    write(tmp_path, "two-routes", rows)
    page = render_page(wrapped_stats(2026, logs_dir=tmp_path))
    assert page.count(">claude-sonnet-4-6<") == 1
    assert "20 tokens · at least $0.50" in page


@pytest.mark.parametrize(
    ("name", "short"),
    [
        ("openrouter/anthropic/claude-sonnet-4@bedrock", "claude-sonnet-4"),
        ("openai-subscription/gpt-5.6-sol:high", "gpt-5.6-sol"),
        ("local/llama3:8b", "llama3:8b"),
        ("openai/ft:gpt-4o-mini:org::abc", "ft:gpt-4o-mini:org::abc"),
    ],
)
def test_short_model_keeps_what_names_the_model(name: str, short: str) -> None:
    assert short_model(name) == short


def test_command_writes_the_page(logs: Path, tmp_path: Path) -> None:
    out = tmp_path / "year.html"
    level = logging.getLogger("gptme").level
    result = CliRunner().invoke(
        main, ["page", "2026", "--no-open", "--output", str(out)]
    )
    assert result.exit_code == 0, result.output
    assert logging.getLogger("gptme").level == level
    assert "5 conversations in 2026" in result.output
    assert out.read_text().startswith("<!DOCTYPE html>")

    empty = CliRunner().invoke(main, ["page", "2019", "--no-open", "-o", str(out)])
    assert empty.exit_code == 0
    assert "No conversations from 2019" in out.read_text()


def test_a_token_count_too_large_for_a_float_counts_as_zero(tmp_path: Path) -> None:
    huge = msg("assistant", "2026-02-02T10:00:00", usage={"input_tokens": 10**400})
    write(tmp_path, "huge", [msg("user", "2026-02-02T09:59:00"), huge])
    assert wrapped_stats(2026, logs_dir=tmp_path)["messages"] == 2


def test_picture_rounds_half_an_hour_up(tmp_path: Path) -> None:
    # 2 h 30 min: a message every ten minutes from 10:00 to 12:30
    times = [f"2026-02-02T{10 + n // 6}:{n % 6}0:00" for n in range(16)]
    write(tmp_path, "long", [msg("user", at) for at in times])
    page = render_page(wrapped_stats(2026, logs_dir=tmp_path))
    assert "2 h 30 min" in page
    assert ">3</text>" in page and ">hours</text>" in page


def test_picture_and_tile_agree_over_a_hundred_hours(tmp_path: Path) -> None:
    write(tmp_path, "one", [msg("user", "2026-02-02T10:00:00")])
    stats = wrapped_stats(2026, logs_dir=tmp_path)
    stats["active_seconds"] = 6059 * 60  # 100 h 59 min: the tile drops the minutes
    page = render_page(stats)
    assert "100 h<" in page or "100 h " in page
    assert ">100</text>" in page and ">hours</text>" in page


def test_a_row_without_time_takes_the_files_first_time(tmp_path: Path) -> None:
    rows = [msg("user", "not a time"), msg("assistant", "2025-12-30T10:00:00")]
    path = write(tmp_path, "old", rows)
    jan_2 = datetime(2026, 1, 2, 12).timestamp()
    os.utime(path, (jan_2, jan_2))  # last written in the new year
    assert wrapped_stats(2026, logs_dir=tmp_path)["messages"] == 0
    assert wrapped_stats(2025, logs_dir=tmp_path)["messages"] == 2
