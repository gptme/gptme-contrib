"""Session-routing signals in the normalized transcript (gptme/gptme-contrib#3323).

Claude Code title / PR links / git branch, user-turn origin, and agy
``<USER_REQUEST>`` unwrapping. All fixtures are synthetic.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gptme_sessions.agy_transcript import normalize_agy, unwrap_user_request
from gptme_sessions.transcript import cc_session_metadata, read_transcript


def _cc(tmp_path: Path, records: list[dict]) -> Path:
    path = tmp_path / "abc12345-0000-0000-0000-000000000002.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    return path


def _user(text: str, ts: str, **extra: object) -> dict:
    return {
        "type": "user",
        "timestamp": ts,
        "gitBranch": extra.pop("gitBranch", None),
        "message": {"role": "user", "content": text},
        **extra,
    }


def _assistant(text: str, ts: str, branch: str | None = None) -> dict:
    return {
        "type": "assistant",
        "timestamp": ts,
        "gitBranch": branch,
        "message": {"role": "assistant", "model": "claude-test", "content": text},
    }


SESSION = [
    _user("fix the router", "2026-12-16T10:00:00Z", gitBranch="master", origin={"kind": "human"}),
    {"type": "ai-title", "aiTitle": "Old generated title", "sessionId": "s"},
    _assistant("on it", "2026-12-16T10:00:05Z", branch="feat/router"),
    {"type": "ai-title", "aiTitle": "Router fix", "sessionId": "s"},
    {
        "type": "pr-link",
        "prNumber": 7,
        "prUrl": "https://github.com/acme/w/pull/7",
        "prRepository": "acme/w",
        "timestamp": "2026-12-16T10:01:00Z",
    },
    # Repeated pr-link records for the same PR collapse to one entry.
    {
        "type": "pr-link",
        "prNumber": 7,
        "prUrl": "https://github.com/acme/w/pull/7",
        "prRepository": "acme/w",
        "timestamp": "2026-12-16T10:02:00Z",
    },
    _user(
        "please also rebase #7",
        "2026-12-16T10:03:00Z",
        origin={"kind": "peer"},
    ),
    _user(
        "<task-notification>done</task-notification>",
        "2026-12-16T10:04:00Z",
        origin={"kind": "task-notification", "producer": "session-task"},
    ),
]


def test_cc_title_pr_links_and_branch(tmp_path: Path):
    t = read_transcript(_cc(tmp_path, SESSION))
    assert t.harness == "claude-code"
    assert (t.title, t.title_source) == ("Router fix", "ai")
    assert t.pr_links == [
        {"url": "https://github.com/acme/w/pull/7", "number": 7, "repo": "acme/w"}
    ]
    assert t.git_branch == "feat/router"
    d = t.to_dict()
    assert d["title"] == "Router fix" and d["git_branch"] == "feat/router"


def test_custom_title_wins_over_later_ai_title():
    meta = cc_session_metadata(
        [
            {"type": "custom-title", "customTitle": "Mine"},
            {"type": "ai-title", "aiTitle": "Generated later"},
        ]
    )
    assert (meta["title"], meta["title_source"]) == ("Mine", "custom")


def test_no_metadata_records():
    meta = cc_session_metadata([_assistant("hi", "2026-12-16T10:00:00Z")])
    assert meta == {"title": None, "title_source": None, "pr_links": [], "git_branch": None}


def test_user_turn_origins(tmp_path: Path):
    t = read_transcript(_cc(tmp_path, SESSION))
    user_side = [(m.role, m.origin, m.content) for m in t.messages if m.origin]
    assert user_side == [
        ("user", "human", "fix the router"),
        # A peer delivery is not the user's request.
        ("system", "peer", "please also rebase #7"),
        ("system", "task-notification", "<task-notification>done</task-notification>"),
    ]


def test_legacy_turn_origin_peer_and_injected(tmp_path: Path):
    t = read_transcript(
        _cc(
            tmp_path,
            [
                _user("typed", "2026-12-16T10:00:00Z"),
                _user("from a peer", "2026-12-16T10:01:00Z", turnOrigin="peer"),
                _user("caveat", "2026-12-16T10:02:00Z", isMeta=True),
            ],
        )
    )
    assert [(m.role, m.origin) for m in t.messages] == [
        ("user", "human"),
        ("system", "peer"),
        ("system", "injected"),
    ]


def test_other_harnesses_leave_routing_fields_empty(tmp_path: Path):
    path = tmp_path / "conversation.jsonl"
    path.write_text(json.dumps({"role": "user", "content": "hi"}) + "\n")
    t = read_transcript(path)
    assert (t.title, t.pr_links, t.git_branch) == (None, [], None)


WRAPPED = (
    "<USER_REQUEST>\nfix the parser\n</USER_REQUEST>\n"
    "<ADDITIONAL_METADATA>\nThe current local time is: 2026-12-16T10:00:00Z\n"
    "</ADDITIONAL_METADATA>"
)


QUOTED = "Explain <USER_REQUEST>hello</USER_REQUEST> and fix the parser"
WRAPPED_WITH_TAG = (
    "<USER_REQUEST>\nwhy is </USER_REQUEST> sent? fix it\n</USER_REQUEST>\n"
    "<ADDITIONAL_METADATA>\nlocal time\n</ADDITIONAL_METADATA>"
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (WRAPPED, "fix the parser"),
        ("fix the parser", "fix the parser"),
        # A plain turn that only mentions the tags is not a wrapped one.
        (
            "why does agy send <USER_REQUEST>x</USER_REQUEST>? please fix it",
            "why does agy send <USER_REQUEST>x</USER_REQUEST>? please fix it",
        ),
        # A wrapped request that quotes the closing tag keeps its tail.
        (
            "<USER_REQUEST>\nexplain </USER_REQUEST> handling in agy\n</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>\nx\n</ADDITIONAL_METADATA>",
            "explain </USER_REQUEST> handling in agy",
        ),
    ],
)
def test_unwrap_user_request(raw: str, expected: str):
    assert unwrap_user_request(raw) == expected


def test_agy_native_user_turn_is_unwrapped():
    msgs = normalize_agy(
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-12-16T10:00:00Z",
                "content": WRAPPED,
            },
            {
                "step_index": 1,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "status": "DONE",
                "created_at": "2026-12-16T10:01:00Z",
                "content": "plain follow-up",
            },
        ]
    )
    assert [(m.role, m.content) for m in msgs] == [
        ("user", "fix the parser"),
        ("user", "plain follow-up"),
    ]
