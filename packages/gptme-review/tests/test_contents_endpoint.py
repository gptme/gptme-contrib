"""Contents API reads address exactly the path named by the PR."""

from __future__ import annotations

import subprocess
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from gptme_review import core

HEAD = "a" * 40
CHILD = "b" * 40


@pytest.fixture
def endpoints(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.append(cmd[2])
        return subprocess.CompletedProcess(cmd, 0, "body\n", "")

    monkeypatch.setattr(core.subprocess, "run", fake_run)
    return seen


@pytest.mark.parametrize(
    "path",
    [
        "src/app.py",
        "docs/a b.md",
        ".env?ref=master&x=",
        "notes#1.md",
        "100%25.txt",
        "%2e%2e/README.md",
        "{owner}/ø.txt",
    ],
)
def test_preload_requests_the_named_path_at_head(
    endpoints: list[str], path: str
) -> None:
    result = core.fetch_file_preload("o/r", HEAD, [path])

    (endpoint,) = endpoints
    url = urlsplit(endpoint)
    assert unquote(url.path) == f"repos/o/r/contents/{path}"
    assert parse_qs(url.query) == {"ref": [HEAD]}
    assert url.fragment == ""
    assert "{" not in endpoint  # `gh api` expands {owner}-style placeholders
    assert result.contents == {path: "body\n"}


@pytest.mark.parametrize("path", ["../x", "a/../../b", "a/./b", "a/.."])
def test_preload_skips_dot_segments_and_reports_them_unread(
    endpoints: list[str], path: str
) -> None:
    result = core.fetch_file_preload("o/r", HEAD, [path, "ok.py"])

    assert endpoints == [f"repos/o/r/contents/ok.py?ref={HEAD}"]
    assert result.truncated_paths == [path]


def _submodule_endpoints(endpoints: list[str], import_path: str) -> list[str]:
    diff = (
        "diff --git a/gptme b/gptme\n"
        f"index {'c' * 40}..{CHILD} 160000\n--- a/gptme\n+++ b/gptme\n"
    )
    core.fetch_submodule_context(
        {"src/App.tsx": f'import {{ X }} from "{import_path}";\n'},
        diff,
        "gptme/gptme-cloud",
        head_sha=HEAD,
    )
    return [endpoint for endpoint in endpoints if "/contents/" in endpoint]


def test_submodule_import_is_quoted(endpoints: list[str]) -> None:
    assert _submodule_endpoints(endpoints, "gptme-webui/src/X?ref=main&x=") == [
        f"repos/gptme/gptme/contents/webui/src/X%3Fref%3Dmain%26x%3D.tsx?ref={CHILD}"
    ]


def test_submodule_import_with_dot_segments_is_skipped(endpoints: list[str]) -> None:
    path = "gptme-webui/../../../other/contents/README.md"
    assert _submodule_endpoints(endpoints, path) == []


def test_plain_submodule_import_still_resolves(endpoints: list[str]) -> None:
    assert _submodule_endpoints(endpoints, "gptme-webui/src/components/X") == [
        f"repos/gptme/gptme/contents/webui/src/components/X.tsx?ref={CHILD}"
    ]
