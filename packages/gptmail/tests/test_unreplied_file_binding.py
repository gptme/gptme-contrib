"""Auto-reply consumers must read the stored file the unreplied listing admitted."""

import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from gptmail import cli, watcher
from gptmail.lib import AgentEmail

REAL_ID = "<real@allowed.example>"
REAL = f"From: erik@allowed.example\nTo: bob@agent.example\nMessage-ID: {REAL_ID}\n\nDeploy?"

OUTSIDER = "From: mallory@evil.example\nTo: bob@agent.example\nMessage-ID: <other@evil.example>\n{}"
CLAIMS = {
    "case-variant-header": OUTSIDER.format(f"MESSAGE-ID: {REAL_ID}\n\nEVIL"),
    "second-header": OUTSIDER.format(f"Message-ID: {REAL_ID}\n\nEVIL"),
    "body-quote": OUTSIDER.format(f"\nEVIL, re {REAL_ID}"),
}


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("AGENT_EMAIL", "bob@agent.example")
    monkeypatch.setenv("EMAIL_ALLOWLIST", "erik@allowed.example")
    for folder in ("inbox", "sent", "archive", "drafts", "filters"):
        (tmp_path / "email" / folder).mkdir(parents=True)
    monkeypatch.setattr(watcher, "WORKSPACE_DIR", tmp_path)
    monkeypatch.setattr(cli, "get_workspace_dir", lambda *, quiet=False: tmp_path)
    # Directory order is arbitrary; sort so both file orders are exercised.
    real_glob = Path.glob
    monkeypatch.setattr(Path, "glob", lambda self, pat: iter(sorted(real_glob(self, pat))))
    return tmp_path


@pytest.fixture
def handed(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Files named in the gptme prompt, one per run."""
    files: list[Path] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        files.append(Path(cmd[-1].split("`")[1]))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return files


def process(sink: str, workspace: Path) -> None:
    if sink == "watcher":
        AgentEmail(workspace).process_unreplied_emails(watcher.process_single_email)
    elif sink == "watcher-limit-1":
        watcher.process_unreplied_emails(limit=1)
    else:
        result = CliRunner().invoke(cli.process_unreplied, [])
        assert result.exit_code == 0, result.output


@pytest.mark.parametrize("sink", ["watcher", "watcher-limit-1", "cli"])
@pytest.mark.parametrize("outsider_name", ["a.md", "z.md"], ids=["outsider-first", "real-first"])
@pytest.mark.parametrize("claim", CLAIMS.values(), ids=CLAIMS.keys())
def test_outsider_file_cannot_stand_in_for_allowlisted_mail(
    workspace: Path, handed: list[Path], claim: str, outsider_name: str, sink: str
) -> None:
    inbox = workspace / "email" / "inbox"
    (inbox / outsider_name).write_text(claim)
    real = inbox / "real.md"
    real.write_text(REAL)

    process(sink, workspace)

    assert handed == [real]


@pytest.mark.parametrize("sink", ["watcher", "watcher-limit-1", "cli"])
def test_mail_with_duplicate_message_id_headers_is_processed(
    workspace: Path, handed: list[Path], sink: str
) -> None:
    dup = workspace / "email" / "inbox" / "dup.md"
    dup.write_text(REAL.replace("Message-ID:", "Message-ID: <first@allowed.example>\nMessage-ID:"))

    process(sink, workspace)

    assert handed == [dup]
