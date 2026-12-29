"""A quote can only be called invented when the whole file was read."""

import subprocess
from pathlib import Path

import pytest
from gptme_review import core

REAL = "shutil.rmtree(user.home)"


def preload(repo: Path, text: str) -> dict[str, str]:
    (repo / "app.py").write_text(text)
    for args in (
        ["init", "-q"],
        ["add", "."],
        [
            *("-c", "user.name=t", "-c", "user.email=t@example.invalid"),
            *("-c", "core.hooksPath=/dev/null", "commit", "-qm", "x"),
        ],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    return core.fetch_file_preload("o/r", "HEAD", ["app.py"], checkout=repo).contents


@pytest.mark.parametrize("lines_before", [10, 90_000])
def test_true_quote_is_kept_whatever_the_file_size(tmp_path, lines_before):
    contents = preload(tmp_path, "x = 1\n" * lines_before + REAL + "\n")
    finding = {"file": "app.py", "severity": "P0", "quote": REAL}
    assert core.drop_misquoted_findings([finding], contents) == ([finding], [])


def test_invented_quote_in_a_fully_read_file_is_still_dropped(tmp_path):
    contents = preload(tmp_path, "x = 1\n")
    finding = {"file": "app.py", "severity": "P0", "quote": REAL}
    assert core.drop_misquoted_findings([finding], contents) == ([], [finding])
