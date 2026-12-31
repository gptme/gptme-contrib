"""Tests for ``gptmail agent pull`` — pull-only recipient delivery path.

Covers the missing human-side delivery introduced in issue #1476:
- ``pull`` fetches messages from SSH-reachable agents' outboxes into local inbox
- ``pull`` deduplicates by filename (re-pull is idempotent)
- ``pull`` skip-if-exists preserves local ``read``/``replied`` stamps on re-pull
- ``pull --json`` emits machine-readable count + file list
- ``pull --notify-cmd`` invokes the hook with NEW_COUNT + SUMMARY env vars
- ``pull --dry-run`` shows what would be fetched without writing
- ``pull --as IDENTITY`` overrides the self-name for cross-identity polls
- Agents missing ssh/workspace keys are skipped silently
- Pull-only agents in the registry are skipped (they have no outbox to SSH into)
"""

import json
import shlex
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from gptmail.transport.agent import AgentTransport
from gptmail import agent_cli, received_ids
from gptmail.agent_cli import agent

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


# A well-formed gordon -> erik message, for stubs that fake the SCP copy.
_PULLED_MSG = "---\nfrom: gordon\nto: erik\nsubject: stub\n---\n\n{body}\n"


def _write_outbox_msg(
    outbox_dir: Path,
    *,
    sender: str,
    recipient: str,
    subject: str,
    mailbox: str = "default",
) -> str:
    """Write a message file into ``outbox_dir``; return filename."""
    outbox_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    name = f"{ts}-{sender}-{subject[:20].replace(' ', '_')}.md"
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (outbox_dir / name).write_text(
        f"---\nfrom: {sender}\nto: {recipient}\n"
        f"timestamp: {timestamp}\nsubject: {subject}\nmailbox: {mailbox}\n"
        f"reply_expected: true\n---\n\nPlease advise.\n"
    )
    return name


@pytest.fixture
def pull_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Workspace simulating 'erik' (pull-only) pulling from 'gordon' (SSH-reachable).

    Layout:
      tmp_path/
        erik/messages/inbox/          ← local inbox (where pull writes)
        gordon/messages/outbox/       ← remote outbox (what pull reads)
      erik/messages/agents.yaml       ← gordon registered with ssh+workspace
    """
    erik_dir = tmp_path / "erik"
    gordon_dir = tmp_path / "gordon"

    # Erik's local workspace
    (erik_dir / "messages" / "inbox").mkdir(parents=True)
    (erik_dir / "messages" / "outbox").mkdir(parents=True)
    (erik_dir / "messages" / "agents.yaml").write_text(
        yaml.dump(
            {
                "gordon": {
                    "ssh": "gordon@gordon.lxc",
                    "workspace": str(gordon_dir),
                },
                "alice": {
                    "delivery": "pull-only",
                },
            }
        )
    )

    # Gordon's remote outbox (local stub — no real SSH needed)
    (gordon_dir / "messages" / "outbox").mkdir(parents=True)

    # Patch seams: _repo_root → erik_dir, AGENT_NAME → erik
    monkeypatch.setenv("AGENT_NAME", "erik")
    monkeypatch.setattr(agent_cli, "_repo_root", lambda: erik_dir)

    # Replace _remote_pending_rows with a local-filesystem scan of gordon's outbox
    # (avoids SSH; returns the same dict shape _remote_pending_rows produces).
    def _local_remote_pending_rows(agent_name, agent_cfg, *, recipient, mailboxes, all_mailboxes):
        outbox = Path(agent_cfg["workspace"]) / "messages" / "outbox"
        rows = []
        if not outbox.exists():
            return rows
        for f in sorted(outbox.glob("*.md")):
            content = f.read_text()
            if not content.startswith("---"):
                continue
            parts = content.split("---", 2)
            if len(parts) < 3:
                continue
            import yaml as _yaml

            meta = _yaml.safe_load(parts[1]) or {}
            to = meta.get("to")
            hit = (isinstance(to, list) and recipient.lower() in [str(t).lower() for t in to]) or (
                isinstance(to, str) and to.lower() == recipient.lower()
            )
            if not hit:
                continue
            rows.append(
                {
                    "file": f.name,
                    "subject": str(meta.get("subject", "")),
                    "from": str(meta.get("from", "")),
                    "timestamp": str(meta.get("timestamp", "")),
                    "mailbox": "default",
                    "agent": agent_name,
                    "workspace": agent_cfg["workspace"],
                    # The real listing is the whole frontmatter (``dict(meta)``).
                    **({"to_session": meta["to_session"]} if meta.get("to_session") else {}),
                }
            )
        return rows

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _local_remote_pending_rows)

    # Run the remote ``cat`` of _fetch_from_agent on this machine instead.
    original_run = __import__("subprocess").run

    def _stub_run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[0] == "ssh" and cmd[-1].startswith("cat "):
            # The remote command crosses a shell, so let a shell read it here too.
            return original_run(["sh", "-c", cmd[-1]], **kwargs)
        return original_run(cmd, **kwargs)

    import subprocess

    monkeypatch.setattr(subprocess, "run", _stub_run)

    return tmp_path


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_pull_fetches_addressed_messages(pull_workspace: Path) -> None:
    """``pull`` copies outbox messages addressed to self into local inbox."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    name = _write_outbox_msg(
        gordon_outbox, sender="gordon", recipient="erik", subject="Action required"
    )

    result = CliRunner().invoke(agent, ["pull"])
    assert result.exit_code == 0, result.output
    assert "1 new message(s) fetched" in result.output
    assert "Action required" in result.output

    local_inbox = pull_workspace / "erik" / "messages" / "inbox"
    assert (local_inbox / name).exists(), "message file must be present in local inbox"


def test_pull_skips_messages_for_others(pull_workspace: Path) -> None:
    """``pull`` ignores outbox messages addressed to a different recipient."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    _write_outbox_msg(gordon_outbox, sender="gordon", recipient="alice", subject="Not for Erik")

    result = CliRunner().invoke(agent, ["pull"])
    assert result.exit_code == 0, result.output
    assert "No new messages." in result.output

    local_inbox = pull_workspace / "erik" / "messages" / "inbox"
    assert not list(local_inbox.glob("*.md")), "inbox must remain empty"


def test_pull_refuses_message_claiming_another_sender(pull_workspace: Path) -> None:
    """A peer cannot deliver a message claiming to be from someone else."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    _write_outbox_msg(gordon_outbox, sender="carol", recipient="erik", subject="Forged sender")

    result = CliRunner().invoke(agent, ["pull"])
    assert result.exit_code == 0, result.output
    # The filename embeds "carol" too, so pin the refusal reason itself.
    assert "'from' is 'carol', not the peer 'gordon'" in result.output

    local_inbox = pull_workspace / "erik" / "messages" / "inbox"
    assert not list(local_inbox.glob("*.md")), "forged message must not be imported"
    assert not list(local_inbox.glob(".delivery-*")), "temp file must be cleaned up"


@pytest.mark.parametrize(("host", "imported"), [(None, False), ("laptop", False), ("server", True)])
def test_pull_from_a_per_host_entry_imports_only_that_hosts_mail(
    pull_workspace: Path, host: str | None, imported: bool
) -> None:
    registry = pull_workspace / "erik" / "messages" / "agents.yaml"
    entry = yaml.safe_load(registry.read_text())["gordon"]
    registry.write_text(yaml.dump({"gordon@server": entry}))
    outbox = pull_workspace / "gordon" / "messages" / "outbox"
    name = _write_outbox_msg(outbox, sender="gordon", recipient="erik", subject="From a machine")
    if host:
        message = outbox / name
        message.write_text(message.read_text().replace("to: erik", f"to: erik\nfrom_host: {host}"))

    result = CliRunner().invoke(agent, ["pull"])
    assert result.exit_code == 0, result.output
    assert ("refusing" in result.output) is not imported

    inbox = pull_workspace / "erik" / "messages" / "inbox"
    assert [f.name for f in inbox.glob("*.md")] == ([name] if imported else [])


def test_pull_refuses_message_addressed_to_someone_else(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fetched file's ``to`` must name us even if the remote listing claims it."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    name = _write_outbox_msg(gordon_outbox, sender="gordon", recipient="alice", subject="Misrouted")
    monkeypatch.setattr(
        agent_cli,
        "_remote_pending_rows",
        lambda *args, **kwargs: [{"file": name, "mailbox": "default", "subject": "Misrouted"}],
    )

    result = CliRunner().invoke(agent, ["pull"])
    assert result.exit_code == 0, result.output
    assert "'to' does not name 'erik'" in result.output

    local_inbox = pull_workspace / "erik" / "messages" / "inbox"
    assert not list(local_inbox.glob("*.md"))


def test_pull_refuses_undecodable_message_and_keeps_pulling(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pulled file with invalid UTF-8 is refused alone; later messages still import."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    bad = "20260101-000000-000000-gordon-Bad_bytes.md"
    (gordon_outbox / bad).write_bytes(b"---\nfrom: gordon\nto: erik\n---\n\n\xff\xfe\n")
    good = _write_outbox_msg(gordon_outbox, sender="gordon", recipient="erik", subject="Fine")
    monkeypatch.setattr(
        agent_cli,
        "_remote_pending_rows",
        lambda *args, **kwargs: [
            {"file": bad, "mailbox": "default", "subject": "Bad bytes"},
            {"file": good, "mailbox": "default", "subject": "Fine"},
        ],
    )

    result = CliRunner().invoke(agent, ["pull"])
    assert result.exit_code == 0, result.output
    assert f"refusing {bad} from gordon: not valid UTF-8 text" in result.output

    local_inbox = pull_workspace / "erik" / "messages" / "inbox"
    assert sorted(p.name for p in local_inbox.glob("*.md")) == [good]
    assert not list(local_inbox.glob(".delivery-*")), "temp file must be cleaned up"


def test_pull_accepts_message_addressed_to_a_recipient_list(pull_workspace: Path) -> None:
    """A ``to`` list that contains us is imported — the binding check is not list-blind."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    name = "20260101-000000-000001-gordon-List_recipients.md"
    (gordon_outbox / name).write_text(
        "---\nfrom: gordon\nto: [alice, erik]\nsubject: List recipients\n---\n\nPlease advise.\n"
    )

    result = CliRunner().invoke(agent, ["pull"])
    assert result.exit_code == 0, result.output
    assert "1 new message(s) fetched" in result.output

    local_inbox = pull_workspace / "erik" / "messages" / "inbox"
    assert (local_inbox / name).exists(), "listed recipient must be imported"


def test_pull_refuses_message_without_a_recipient(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fetched file with no ``to`` at all is refused, not treated as addressed to us."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    name = "20260101-000000-000002-gordon-No_recipient.md"
    (gordon_outbox / name).write_text("---\nfrom: gordon\nsubject: No recipient\n---\n\nHi.\n")
    # The remote listing lies: it claims the file is for us.
    monkeypatch.setattr(
        agent_cli,
        "_remote_pending_rows",
        lambda *args, **kwargs: [{"file": name, "mailbox": "default", "subject": "No recipient"}],
    )

    result = CliRunner().invoke(agent, ["pull"])
    assert result.exit_code == 0, result.output
    assert "'to' does not name 'erik'" in result.output

    local_inbox = pull_workspace / "erik" / "messages" / "inbox"
    assert not list(local_inbox.glob("*.md")), "recipient-less message must not be imported"
    assert not list(local_inbox.glob(".delivery-*")), "temp file must be cleaned up"


def test_pull_deduplicates_on_repull(pull_workspace: Path) -> None:
    """Re-running ``pull`` does not duplicate already-fetched messages."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    _write_outbox_msg(gordon_outbox, sender="gordon", recipient="erik", subject="Dedup test")

    CliRunner().invoke(agent, ["pull"])  # first pull
    result = CliRunner().invoke(agent, ["pull"])  # second pull
    assert result.exit_code == 0, result.output
    assert "No new messages." in result.output

    local_inbox = pull_workspace / "erik" / "messages" / "inbox"
    assert len(list(local_inbox.glob("*.md"))) == 1, "only one copy must exist"


def test_pull_preserves_local_read_state_on_repull(pull_workspace: Path) -> None:
    """Re-pull must not clobber local read/replied stamps (gptme/gptme-contrib#1476).

    Read/replied state lives only in the local inbox copy; the sender's outbox
    never carries it. Skip-if-exists is the required guard: a recopy would
    silently reset tracking even if filenames are stable.
    """
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    name = _write_outbox_msg(
        gordon_outbox, sender="gordon", recipient="erik", subject="Decision request"
    )

    first = CliRunner().invoke(agent, ["pull"])
    assert first.exit_code == 0, first.output

    local = pull_workspace / "erik" / "messages" / "inbox" / name
    assert local.exists()

    marked = CliRunner().invoke(agent, ["read", name])
    assert marked.exit_code == 0, marked.output
    assert "read: true" in local.read_text()

    # Remote outbox is still the unread original; rewrite it so a recopy
    # would be observable (new body, no read stamp).
    remote = gordon_outbox / name
    remote.write_text(remote.read_text() + "\nUpdated upstream body.\n")

    second = CliRunner().invoke(agent, ["pull"])
    assert second.exit_code == 0, second.output
    assert "No new messages." in second.output

    text = local.read_text()
    assert "read: true" in text
    assert "Updated upstream body." not in text


def test_pull_json_output(pull_workspace: Path) -> None:
    """``pull --json`` emits machine-readable new_count + files list."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    name = _write_outbox_msg(gordon_outbox, sender="gordon", recipient="erik", subject="JSON test")

    result = CliRunner().invoke(agent, ["pull", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["new_count"] == 1
    assert name in payload["files"]
    assert "gordon" in payload["agents_polled"]


def test_pull_json_zero_when_empty(pull_workspace: Path) -> None:
    """``pull --json`` returns new_count=0 when outbox is empty."""
    result = CliRunner().invoke(agent, ["pull", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["new_count"] == 0
    assert payload["files"] == []


def test_pull_notify_cmd_invoked_with_env(
    pull_workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--notify-cmd`` is invoked with NEW_COUNT and SUMMARY env vars when there are new messages."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    _write_outbox_msg(gordon_outbox, sender="gordon", recipient="erik", subject="Urgent")

    sentinel = tmp_path / "notify_fired.txt"
    notify_cmd = f'sh -c \'printf "%s %s" "$NEW_COUNT" "$SUMMARY" > {sentinel}\''

    result = CliRunner().invoke(agent, ["pull", "--notify-cmd", notify_cmd])
    assert result.exit_code == 0, result.output
    assert sentinel.exists(), "--notify-cmd must have been invoked"
    content = sentinel.read_text()
    assert content.startswith("1 ")
    assert "Urgent" in content


def test_pull_json_still_invokes_notify_cmd(pull_workspace: Path, tmp_path: Path) -> None:
    """Machine-readable output and notification hooks can be combined."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    _write_outbox_msg(gordon_outbox, sender="gordon", recipient="erik", subject="Urgent")
    sentinel = tmp_path / "notify_fired.txt"

    result = CliRunner().invoke(agent, ["pull", "--json", "--notify-cmd", f"touch {sentinel}"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["new_count"] == 1
    assert sentinel.exists(), "--json must not suppress --notify-cmd"


def test_pull_notify_cmd_failure_warns_after_fetch(pull_workspace: Path) -> None:
    """A missing notification executable must not discard a successful pull."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    name = _write_outbox_msg(
        gordon_outbox, sender="gordon", recipient="erik", subject="Still fetched"
    )

    result = CliRunner().invoke(agent, ["pull", "--notify-cmd", "missing-notifier"])

    assert result.exit_code == 0, result.output
    assert "Warning: --notify-cmd failed" in result.output
    local_inbox = pull_workspace / "erik" / "messages" / "inbox"
    assert (local_inbox / name).exists()


def test_pull_notify_cmd_malformed_value_warns_after_fetch(pull_workspace: Path) -> None:
    """Malformed notification syntax cannot turn a successful pull into failure."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    name = _write_outbox_msg(
        gordon_outbox, sender="gordon", recipient="erik", subject="Still fetched"
    )

    result = CliRunner().invoke(agent, ["pull", "--notify-cmd", "unterminated '"])

    assert result.exit_code == 0, result.output
    assert "Warning: --notify-cmd failed" in result.output
    local_inbox = pull_workspace / "erik" / "messages" / "inbox"
    assert (local_inbox / name).exists()


def test_pull_notify_cmd_not_invoked_when_empty(pull_workspace: Path, tmp_path: Path) -> None:
    """``--notify-cmd`` must NOT be invoked when there are no new messages."""
    sentinel = tmp_path / "notify_fired.txt"
    notify_cmd = f"touch {sentinel}"

    result = CliRunner().invoke(agent, ["pull", "--notify-cmd", notify_cmd])
    assert result.exit_code == 0, result.output
    assert not sentinel.exists(), "--notify-cmd must not fire when new_count=0"


def test_pull_notify_cmd_does_not_shell_expand_message_subject(
    pull_workspace: Path, tmp_path: Path
) -> None:
    """Message subjects stay data even when the hook invokes a shell explicitly."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    injected = tmp_path / "injected"
    filename = _write_outbox_msg(
        gordon_outbox,
        sender="gordon",
        recipient="erik",
        subject="safe filename",
    )
    message = gordon_outbox / filename
    message.write_text(message.read_text().replace("safe filename", f"$(touch {injected})"))

    sentinel = tmp_path / "summary.txt"
    notify_cmd = f"sh -c 'printf %s \"$SUMMARY\" > {sentinel}'"
    result = CliRunner().invoke(agent, ["pull", "--notify-cmd", notify_cmd])

    assert result.exit_code == 0, result.output
    assert not injected.exists()
    assert f"$(touch {injected})" in sentinel.read_text()


def test_pull_dry_run_does_not_write(pull_workspace: Path) -> None:
    """``pull --dry-run`` shows what would be fetched but does not write to inbox."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    name = _write_outbox_msg(
        gordon_outbox, sender="gordon", recipient="erik", subject="Dry run msg"
    )

    result = CliRunner().invoke(agent, ["pull", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "dry-run" in result.output
    assert "Dry run msg" in result.output

    local_inbox = pull_workspace / "erik" / "messages" / "inbox"
    assert not (local_inbox / name).exists(), "dry-run must not write files"


@pytest.mark.parametrize("json_output", [False, True])
def test_pull_dry_run_marks_binding_unverified(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch, json_output: bool
) -> None:
    """A listing-only preview must not promise that hostile bytes will be imported."""
    name = _write_outbox_msg(
        pull_workspace / "gordon" / "messages" / "outbox",
        sender="carol",
        recipient="erik",
        subject="Forged sender",
    )

    def _no_transfer(*args, **kwargs):
        pytest.fail("dry-run must not SCP files to verify binding")

    monkeypatch.setattr(agent_cli.subprocess, "run", _no_transfer)
    args = ["pull", "--dry-run"] + (["--json"] if json_output else [])
    result = CliRunner().invoke(agent, args)

    assert result.exit_code == 0, result.output
    if json_output:
        payload = json.loads(result.stdout)
        assert payload["binding_verified"] is False
        assert payload["new_count"] == 1
        assert payload["files"] == [name]
    else:
        assert "message binding is not verified" in result.output
        assert "candidate from gordon" in result.output
        assert "would fetch" not in result.output
    assert not list((pull_workspace / "erik" / "messages" / "inbox").iterdir())


def test_pull_dry_run_json_is_machine_readable(pull_workspace: Path) -> None:
    """``--dry-run --json`` emits JSON only and lists prospective messages."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    name = _write_outbox_msg(
        gordon_outbox, sender="gordon", recipient="erik", subject="Dry run msg"
    )

    result = CliRunner().invoke(agent, ["pull", "--dry-run", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "new_count": 1,
        "recipient": "erik",
        "files": [name],
        "agents_polled": ["gordon"],
        "failed_agents": [],
        "binding_verified": False,
    }
    local_inbox = pull_workspace / "erik" / "messages" / "inbox"
    assert not (local_inbox / name).exists()


def test_pull_skips_pull_only_agents(pull_workspace: Path) -> None:
    """Agents with ``delivery: pull-only`` are skipped (they have no SSH outbox to poll)."""
    # alice is registered as pull-only in the fixture — polling alice should be a no-op.
    # Drop a file in a fake alice outbox to confirm nothing is fetched.
    alice_outbox = pull_workspace / "alice" / "messages" / "outbox"
    _write_outbox_msg(alice_outbox, sender="alice", recipient="erik", subject="Skipped")

    result = CliRunner().invoke(agent, ["pull", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert "alice" not in payload["agents_polled"]
    assert payload["new_count"] == 0


def test_pull_as_override(pull_workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``pull --as IDENTITY`` overrides the effective self-name for the pull."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    _write_outbox_msg(gordon_outbox, sender="gordon", recipient="bob", subject="For Bob")

    # Self is still 'erik', but we pull --as bob — should fetch messages to bob.
    result = CliRunner().invoke(agent, ["pull", "--as", "bob", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["new_count"] == 1, "pull --as bob must fetch message addressed to bob"


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    "filename",
    [
        "../../../../escaped.md",
        "subdir/message.md",
        "20261207-1015",
        "x.md.txt",
        "a\x00b.md",
        "a\nb.md",
        "\ud800.md",
        "\udfff.md",
        "x" * 300 + ".md",
    ],
)
def test_pull_refuses_unsafe_remote_filename(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch, filename: str, dry_run: bool
) -> None:
    """A remote row cannot escape either the source outbox or local inbox."""
    outside = pull_workspace / "escaped.md"
    fetch_calls: list[list[str]] = []
    monkeypatch.setattr(
        agent_cli,
        "_remote_pending_rows",
        lambda *args, **kwargs: [{"file": filename, "mailbox": "default"}],
    )
    monkeypatch.setattr(
        agent_cli.subprocess,
        "run",
        lambda cmd, **kwargs: fetch_calls.append(cmd),
    )

    result = CliRunner().invoke(agent, ["pull"] + (["--dry-run"] if dry_run else []))

    assert result.exit_code == 0, result.output
    assert "refusing unsafe filename" in result.output
    assert not outside.exists()
    assert fetch_calls == []


def test_pull_all_mailboxes_preserves_mailbox_destination(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rows from a named mailbox are copied into that mailbox's local inbox."""
    gordon_root = pull_workspace / "gordon" / "messages"
    default_name = _write_outbox_msg(
        gordon_root / "outbox",
        sender="gordon",
        recipient="erik",
        subject="Default",
    )
    ops_name = _write_outbox_msg(
        gordon_root / "mailboxes" / "ops" / "outbox",
        sender="gordon",
        recipient="erik",
        subject="Ops",
        mailbox="ops",
    )
    (pull_workspace / "erik" / "messages" / "mailboxes" / "ops").mkdir(parents=True)
    monkeypatch.setattr(
        agent_cli,
        "_remote_pending_rows",
        lambda *args, **kwargs: [
            {"file": default_name, "mailbox": "default"},
            {"file": ops_name, "mailbox": "ops"},
        ],
    )

    result = CliRunner().invoke(agent, ["pull", "--all-mailboxes"])

    assert result.exit_code == 0, result.output
    messages = pull_workspace / "erik" / "messages"
    assert (messages / "inbox" / default_name).exists()
    assert (messages / "mailboxes" / "ops" / "inbox" / ops_name).exists()
    assert not (messages / "inbox" / ops_name).exists()


def test_pull_all_mailboxes_queries_remote_for_remote_only_mailboxes(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--all-mailboxes`` reaches mailboxes that do not exist locally yet."""
    calls: list[tuple[list[str], bool]] = []

    def _remote_rows(*args, **kwargs):
        calls.append((kwargs["mailboxes"], kwargs["all_mailboxes"]))
        return [{"file": "remote-only.md", "mailbox": "ops"}]

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _remote_rows)

    result = CliRunner().invoke(agent, ["pull", "--all-mailboxes", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert calls == [([], True)]


def test_pull_quotes_remote_workspace_with_spaces(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The remote path remains one path when the workspace contains spaces."""
    filename = "message.md"
    workspace = "/Users/John Doe/workspace"
    fetch_calls: list[list[str]] = []
    monkeypatch.setattr(
        agent_cli,
        "_remote_pending_rows",
        lambda *args, **kwargs: [{"file": filename, "mailbox": "default"}],
    )

    def _record_fetch(cmd, **kwargs):
        fetch_calls.append(cmd)
        kwargs["stdout"].write(_PULLED_MSG.format(body="message").encode())
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(agent_cli.subprocess, "run", _record_fetch)

    new_files, had_failure, was_unreachable = agent_cli._fetch_from_agent(
        "gordon",
        {"ssh": "gordon@example", "workspace": workspace},
        self_name="erik",
        mailboxes=["default"],
        all_mailboxes=False,
    )

    assert len(new_files) == 1
    assert not had_failure
    assert not was_unreachable
    assert fetch_calls[0][-1] == f"cat {shlex.quote(f'{workspace}/messages/outbox/{filename}')}"


def test_missing_ssh_warns_and_preserves_partial_results(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing ssh executable is a per-agent warning rather than a CLI crash."""
    filename = "message.md"
    monkeypatch.setattr(
        agent_cli,
        "_remote_pending_rows",
        lambda *args, **kwargs: [{"file": filename, "mailbox": "default"}],
    )
    monkeypatch.setattr(
        agent_cli.subprocess,
        "run",
        lambda cmd, **kwargs: (_ for _ in ()).throw(FileNotFoundError("ssh")),
    )

    result = CliRunner().invoke(agent, ["pull"])

    assert result.exit_code == 0, result.output
    assert "Warning: failed to fetch" in result.output
    destination = pull_workspace / "erik" / "messages" / "inbox" / filename
    assert not destination.exists()
    assert not list(destination.parent.glob(f".{filename}.*"))


def test_failed_fetch_removes_partial_destination(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed transfer cannot leave a file that suppresses the next retry."""
    filename = "partial.md"
    destination = pull_workspace / "erik" / "messages" / "inbox" / filename
    monkeypatch.setattr(
        agent_cli,
        "_remote_pending_rows",
        lambda *args, **kwargs: [{"file": filename, "mailbox": "default"}],
    )

    def _partial_fetch(cmd, **kwargs):
        kwargs["stdout"].write(b"partial")
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(agent_cli.subprocess, "run", _partial_fetch)

    result = CliRunner().invoke(agent, ["pull"])

    assert result.exit_code == 0, result.output
    assert "failed to fetch" in result.output
    assert not destination.exists()
    assert not list(destination.parent.glob(f".{filename}.*"))


def test_pull_concurrent_publish_deduplicates_atomically(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent winner is preserved rather than overwritten by this pull."""
    filename = "concurrent.md"
    destination = pull_workspace / "erik" / "messages" / "inbox" / filename
    monkeypatch.setattr(
        agent_cli,
        "_remote_pending_rows",
        lambda *args, **kwargs: [{"file": filename, "mailbox": "default"}],
    )

    def _concurrent_fetch(cmd, **kwargs):
        kwargs["stdout"].write(_PULLED_MSG.format(body="this pull").encode())
        destination.write_text("concurrent winner")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(agent_cli.subprocess, "run", _concurrent_fetch)

    result = CliRunner().invoke(agent, ["pull", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["new_count"] == 0
    assert destination.read_text() == "concurrent winner"
    assert not list(destination.parent.glob(f".{filename}.*"))


def test_pull_multiple_messages_fetched(pull_workspace: Path) -> None:
    """``pull`` fetches multiple messages in one run."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    names = [
        _write_outbox_msg(gordon_outbox, sender="gordon", recipient="erik", subject=f"Msg {i}")
        for i in range(3)
    ]

    result = CliRunner().invoke(agent, ["pull"])
    assert result.exit_code == 0, result.output
    assert "3 new message(s) fetched" in result.output

    local_inbox = pull_workspace / "erik" / "messages" / "inbox"
    for name in names:
        assert (local_inbox / name).exists()


# ---------------------------------------------------------------------------
# pending --as: identity override for pull-only recipients (issue #1476)
# ---------------------------------------------------------------------------


def _write_inbox_msg(
    inbox_dir: Path,
    *,
    sender: str,
    recipient: str,
    subject: str,
    replied: bool = False,
) -> str:
    """Write a message file into ``inbox_dir``; return filename."""
    inbox_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    name = f"{ts}-{sender}-to-{recipient}.md"
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    replied_line = "replied: true\n" if replied else ""
    (inbox_dir / name).write_text(
        f"---\nfrom: {sender}\nto: {recipient}\n"
        f"timestamp: {timestamp}\nsubject: {subject}\n"
        f"reply_expected: true\n{replied_line}---\n\nPlease advise.\n"
    )
    return name


def test_pending_as_shows_unreplied_for_identity(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``pending --as erik`` shows inbox messages addressed to erik awaiting a reply."""
    erik_inbox = pull_workspace / "erik" / "messages" / "inbox"
    _write_inbox_msg(erik_inbox, sender="gordon", recipient="erik", subject="Decision needed")

    monkeypatch.setattr(agent_cli, "_repo_root", lambda: pull_workspace / "erik")

    result = CliRunner().invoke(agent, ["pending", "--as", "erik"])
    assert result.exit_code == 0, result.output
    assert "Decision needed" in result.output


def test_pending_as_excludes_others_messages(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``pending --as erik`` ignores inbox messages addressed to a different recipient."""
    erik_inbox = pull_workspace / "erik" / "messages" / "inbox"
    _write_inbox_msg(erik_inbox, sender="gordon", recipient="alice", subject="For Alice")

    monkeypatch.setattr(agent_cli, "_repo_root", lambda: pull_workspace / "erik")

    result = CliRunner().invoke(agent, ["pending", "--as", "erik"])
    assert result.exit_code == 0, result.output
    assert "For Alice" not in result.output
    assert "No messages awaiting reply" in result.output


def test_pending_as_excludes_already_replied(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``pending --as`` omits messages already marked ``replied: true``."""
    erik_inbox = pull_workspace / "erik" / "messages" / "inbox"
    _write_inbox_msg(
        erik_inbox, sender="gordon", recipient="erik", subject="Old thread", replied=True
    )

    monkeypatch.setattr(agent_cli, "_repo_root", lambda: pull_workspace / "erik")

    result = CliRunner().invoke(agent, ["pending", "--as", "erik"])
    assert result.exit_code == 0, result.output
    assert "Old thread" not in result.output
    assert "No messages awaiting reply" in result.output


def test_pending_as_overrides_env_agent_name(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--as <identity>`` overrides AGENT_NAME for the pending check."""
    erik_inbox = pull_workspace / "erik" / "messages" / "inbox"
    _write_inbox_msg(erik_inbox, sender="gordon", recipient="erik", subject="For Erik only")

    monkeypatch.setattr(agent_cli, "_repo_root", lambda: pull_workspace / "erik")
    # AGENT_NAME is overridden to 'bob' — without --as, pending would look for bob's messages
    monkeypatch.setenv("AGENT_NAME", "bob")

    result = CliRunner().invoke(agent, ["pending", "--as", "erik"])
    assert result.exit_code == 0, result.output
    assert "For Erik only" in result.output


# ---------------------------------------------------------------------------
# pull --json: failed_agents and recipient fields (issue #1476)
# ---------------------------------------------------------------------------


def test_pull_json_includes_recipient(pull_workspace: Path) -> None:
    """``pull --json`` emits ``recipient`` identifying who was pulled for."""
    result = CliRunner().invoke(agent, ["pull", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["recipient"] == "erik"


def test_pull_json_as_includes_recipient(pull_workspace: Path) -> None:
    """``pull --as bob --json`` emits the overridden identity in ``recipient``."""
    result = CliRunner().invoke(agent, ["pull", "--as", "bob", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["recipient"] == "bob"


def test_pull_json_failed_agents_empty_on_success(pull_workspace: Path) -> None:
    """``pull --json`` reports an empty ``failed_agents`` list when all fetches succeed."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    _write_outbox_msg(gordon_outbox, sender="gordon", recipient="erik", subject="OK")

    result = CliRunner().invoke(agent, ["pull", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["failed_agents"] == []


def test_pull_json_failed_agents_populated_on_fetch_failure(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``pull --json`` lists agents where transfers failed in ``failed_agents``."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    _write_outbox_msg(gordon_outbox, sender="gordon", recipient="erik", subject="Failing transfer")

    # Simulate the transfer failing for every file
    def _failing_fetch(cmd, **kwargs):
        if isinstance(cmd, list) and cmd and cmd[0] == "ssh":
            raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(agent_cli.subprocess, "run", _failing_fetch)

    result = CliRunner().invoke(agent, ["pull", "--json"])
    assert result.exit_code == 0, result.output
    # CliRunner mixes stderr warnings into output; find the JSON line at the end.
    json_line = next(
        (line for line in reversed(result.output.splitlines()) if line.startswith("{")),
        None,
    )
    assert json_line is not None, f"No JSON in output: {result.output!r}"
    payload = json.loads(json_line)
    assert "gordon" in payload["failed_agents"]
    assert (
        "gordon" in payload["agents_polled"]
    ), f"Agent whose transfer failed was reachable and should appear in agents_polled: {payload}"
    assert payload["new_count"] == 0


def test_pull_json_failed_agents_populated_on_ssh_failure(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``pull --json`` lists agents where SSH listing failed in ``failed_agents``.

    This covers the case where ``_remote_pending_rows`` returns None (SSH failure)
    rather than a list — previously the loop never ran so ``any_scp_failure``
    stayed False and the agent was silently omitted from ``failed_agents``.
    """

    # Simulate SSH failure: _remote_pending_rows returns None
    monkeypatch.setattr(
        agent_cli,
        "_remote_pending_rows",
        lambda *args, **kwargs: None,
    )

    result = CliRunner().invoke(agent, ["pull", "--json"])
    assert result.exit_code == 0, result.output
    json_line = next(
        (line for line in reversed(result.output.splitlines()) if line.startswith("{")),
        None,
    )
    assert json_line is not None, f"No JSON in output: {result.output!r}"
    payload = json.loads(json_line)
    assert (
        "gordon" in payload["failed_agents"]
    ), f"SSH-unreachable agent missing from failed_agents: {payload}"
    assert (
        "gordon" not in payload["agents_polled"]
    ), f"SSH-unreachable agent should not appear in agents_polled: {payload}"
    assert payload["new_count"] == 0


def test_remote_pending_rows_prepends_user_tool_dirs_to_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-interactive SSH shells lack ~/.local/bin, where `uv` lives.

    Regression for pull/watch failing with exit 127 ("uv: command not found")
    on every agent: the remote command must export a PATH that includes the
    user-local tool dirs before invoking `uv run gptmail ...`.
    """
    captured: dict[str, list[str]] = {}

    def _stub_run(cmd, *args, **kwargs):
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")

    monkeypatch.setattr(subprocess, "run", _stub_run)
    rows = agent_cli._remote_pending_rows(
        "gordon",
        {"ssh": "gordon@example", "workspace": "/home/gordon/gordon"},
        recipient="erik",
        mailboxes=["default"],
        all_mailboxes=False,
    )
    assert rows == []
    remote_cmd = captured["cmd"][-1]
    assert remote_cmd.startswith(agent_cli.REMOTE_PATH_PREFIX + " && ")
    assert "$HOME/.local/bin" in agent_cli.REMOTE_PATH_PREFIX
    assert "cd /home/gordon/gordon && AGENT_NAME=gordon uv run gptmail agent pending" in remote_cmd


def test_remote_command_resolves_uv_from_user_local_bin_in_noninteractive_shell(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Exercise the real failure mode: ``uv`` only exists under ``~/.local/bin``.

    Runs the exact remote command string through a non-interactive ``sh -c``
    (the same class of shell ``ssh host cmd`` spawns) with a scrubbed PATH and
    a fake HOME containing ``.local/bin/uv``. Without the PATH prefix this
    exits 127 ("uv: command not found") — precisely the bug being fixed.
    """
    real_run = subprocess.run
    captured: dict[str, list[str]] = {}

    def _stub_run(cmd, *args, **kwargs):
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")

    monkeypatch.setattr(subprocess, "run", _stub_run)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    agent_cli._remote_pending_rows(
        "gordon",
        {"ssh": "gordon@example", "workspace": str(workspace)},
        recipient="erik",
        mailboxes=["default"],
        all_mailboxes=False,
    )
    remote_cmd = captured["cmd"][-1]

    fake_home = tmp_path / "home"
    fake_uv = fake_home / ".local" / "bin" / "uv"
    fake_uv.parent.mkdir(parents=True)
    fake_uv.write_text('#!/bin/sh\necho "uv-invoked:$*"\n')
    fake_uv.chmod(0o755)
    env = {"HOME": str(fake_home), "PATH": "/usr/bin:/bin"}

    result = real_run(
        ["sh", "-c", remote_cmd], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, f"remote command failed: {result.stderr}"
    assert result.stdout.strip() == (
        "uv-invoked:run gptmail agent pending --for erik --json --local-only --mailbox default"
    )

    # Sanity: the same command without the prefix is exactly the reported bug (exit 127).
    without_prefix = remote_cmd.removeprefix(agent_cli.REMOTE_PATH_PREFIX + " && ")
    assert without_prefix != remote_cmd
    broken = real_run(
        ["sh", "-c", without_prefix], env=env, capture_output=True, text=True, check=False
    )
    assert broken.returncode == 127


@pytest.mark.parametrize("dry_run", [False, True])
def test_pull_from_limits_registry_before_any_probe(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    config = pull_workspace / "erik" / "messages" / "agents.yaml"
    registry = yaml.safe_load(config.read_text())
    registry["offline"] = {"ssh": "offline@offline", "workspace": "/offline"}
    config.write_text(yaml.dump(registry))
    name = _write_outbox_msg(
        pull_workspace / "gordon" / "messages" / "outbox",
        sender="gordon",
        recipient="erik",
        subject="Selected sender",
    )
    real_rows = agent_cli._remote_pending_rows
    probes: list[str] = []

    def _rows(agent_name: str, cfg: dict, **kw: object) -> list[dict] | None:
        probes.append(agent_name)
        assert agent_name == "gordon"
        return real_rows(agent_name, cfg, **kw)

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _rows)
    args = ["pull", "--from", "GORDON", "--json"]
    if dry_run:
        args.append("--dry-run")
    result = CliRunner().invoke(agent, args)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["new_count"] == 1
    assert probes == ["gordon"]
    assert (pull_workspace / "erik" / "messages" / "inbox" / name).exists() is not dry_run


def test_pull_unknown_from_fails_before_any_probe(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _unexpected(*_args: object, **_kw: object) -> None:
        pytest.fail("Unknown sender must not fall back to a fleet pull")

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _unexpected)
    result = CliRunner().invoke(agent, ["pull", "--from", "unknown"])
    assert result.exit_code == 2
    assert "unknown agent 'unknown'" in result.output


@pytest.mark.parametrize("dry_run", [False, True])
def test_pull_one_failing_peer_does_not_block_later_peers(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    agents_yaml = pull_workspace / "erik" / "messages" / "agents.yaml"
    agents = yaml.safe_load(agents_yaml.read_text())
    agents["aaa-broken"] = {"ssh": "aaa@host", "workspace": "/nonexistent"}
    agents_yaml.write_text(yaml.dump(agents))  # sorted: aaa-broken is polled first
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    _write_outbox_msg(gordon_outbox, sender="gordon", recipient="erik", subject="Still here")

    rows = agent_cli._remote_pending_rows

    def _rows(agent_name, *args, **kwargs):
        if agent_name == "aaa-broken":
            raise ValueError("embedded null character in path")
        return rows(agent_name, *args, **kwargs)

    monkeypatch.setattr(agent_cli, "_remote_pending_rows", _rows)
    args = ["pull", "--json"] + (["--dry-run"] if dry_run else [])
    result = CliRunner().invoke(agent, args)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["new_count"] == 1
    assert "aaa-broken" in payload["failed_agents"]
    assert "gordon" in payload["agents_polled"]


@pytest.mark.parametrize("failure", ["metadata", "mkdir", "mkstemp", "cleanup"])
def test_pull_preserves_deliveries_across_local_row_errors(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """One row's local I/O error cannot erase earlier delivery receipts or notifications."""
    outbox = pull_workspace / "gordon" / "messages" / "outbox"
    names = [
        _write_outbox_msg(outbox, sender="gordon", recipient="erik", subject=f"Row {i}")
        for i in range(3)
    ]
    monkeypatch.setattr(
        agent_cli,
        "_remote_pending_rows",
        lambda *args, **kwargs: [{"file": name} for name in names],
    )
    calls = 0

    def fail_second(original):
        def wrapped(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("local row failure")
            return original(*args, **kwargs)

        return wrapped

    if failure == "metadata":
        # Seed a file so the de-duplication scan reads metadata for every row.
        inbox = pull_workspace / "erik" / "messages" / "inbox"
        (inbox / "seed.md").write_text(_PULLED_MSG.format(body="already here"))
        original_meta = received_ids.meta_of

        def fail_next_scan(path):
            nonlocal calls
            if path.name == names[0] and calls == 0:
                calls += 1
                raise OSError("local row failure")
            return original_meta(path)

        monkeypatch.setattr(received_ids, "meta_of", fail_next_scan)
    elif failure == "mkdir":
        monkeypatch.setattr(Path, "mkdir", fail_second(Path.mkdir))
    elif failure == "mkstemp":
        monkeypatch.setattr(agent_cli.tempfile, "mkstemp", fail_second(agent_cli.tempfile.mkstemp))
    else:
        monkeypatch.setattr(Path, "unlink", fail_second(Path.unlink))
    notified = pull_workspace / "notified.txt"
    result = CliRunner().invoke(agent, ["pull", "--json", "--notify-cmd", f"touch {notified}"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    expected = names if failure == "cleanup" else [names[0], names[2]]
    assert payload["files"] == expected
    assert payload["new_count"] == len(expected)
    assert payload["agents_polled"] == ["gordon"]
    assert payload["failed_agents"] == ["gordon"]
    assert notified.exists()
    assert "local row failure" in result.stderr


@pytest.mark.parametrize("dry_run", [False, True])
def test_pull_continues_after_unencodable_filename(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    outbox = pull_workspace / "gordon" / "messages" / "outbox"
    name = _write_outbox_msg(outbox, sender="gordon", recipient="erik", subject="Valid row")
    monkeypatch.setattr(
        agent_cli,
        "_remote_pending_rows",
        lambda *args, **kwargs: [{"file": "\ud800.md"}, {"file": name}],
    )
    result = CliRunner().invoke(agent, ["pull", "--json"] + (["--dry-run"] if dry_run else []))
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["files"] == [name]
    assert payload["new_count"] == 1
    assert payload["agents_polled"] == ["gordon"]
    assert payload["failed_agents"] == []


# -- session sends (gptme/gptme-contrib#3349) --------------------------------


def _session_outbox_msg(outbox: Path, subject: str, to_session: str) -> str:
    name = _write_outbox_msg(outbox, sender="gordon", recipient="erik", subject=subject)
    path = outbox / name
    path.write_text(
        path.read_text().replace(
            "mailbox: default\n", f"mailbox: default\nto_session: {to_session}\n"
        )
    )
    return name


def test_pull_puts_a_session_send_in_the_session_mailbox_once(pull_workspace: Path) -> None:
    """A pulled session send lands where a push would, and a re-pull adds nothing."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    name = _session_outbox_msg(gordon_outbox, "For the reviewer", "review")
    erik = pull_workspace / "erik" / "messages"

    first = CliRunner().invoke(agent, ["pull"])
    assert first.exit_code == 0, first.output
    assert (erik / "mailboxes" / "session-review" / "inbox" / name).exists()
    assert not (erik / "inbox" / name).exists()

    second = CliRunner().invoke(agent, ["pull"])
    assert second.exit_code == 0, second.output
    assert "No new messages." in second.output


def test_pull_does_not_copy_a_session_send_that_was_already_pushed(pull_workspace: Path) -> None:
    """Push and pull both target ``session-<name>``: a pushed copy blocks a second one."""
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    name = _session_outbox_msg(gordon_outbox, "Pushed first", "review")
    session_inbox = pull_workspace / "erik" / "messages" / "mailboxes" / "session-review" / "inbox"
    session_inbox.mkdir(parents=True)
    shutil.copy2(gordon_outbox / name, session_inbox / name)  # what the SSH push wrote

    result = CliRunner().invoke(agent, ["pull"])
    assert result.exit_code == 0, result.output
    assert "No new messages." in result.output
    assert list(session_inbox.glob("*.md")) == [session_inbox / name]
    assert not list((pull_workspace / "erik" / "messages" / "inbox").glob("*.md"))


def test_pull_refuses_an_invalid_session_name_from_a_peer(pull_workspace: Path) -> None:
    gordon_outbox = pull_workspace / "gordon" / "messages" / "outbox"
    _session_outbox_msg(gordon_outbox, "Traversal", "../../escape")

    result = CliRunner().invoke(agent, ["pull"])
    assert result.exit_code == 0, result.output
    assert "refusing invalid mailbox" in result.output
    assert not list((pull_workspace / "erik" / "messages").rglob("*Traversal*.md"))


@pytest.mark.parametrize("subject", ["Möte på fredag", "会議", "it's $(touch pwned) `x`"])
def test_pull_fetches_any_subject(pull_workspace: Path, subject: str) -> None:
    """The file name carries the subject, so quoting must survive the transfer."""
    outbox = pull_workspace / "gordon" / "messages" / "outbox"
    sent = AgentTransport._make_filename("gordon", subject)
    (outbox / sent).write_text(_PULLED_MSG.format(body="the text"), encoding="utf-8")

    result = CliRunner().invoke(agent, ["pull"])

    assert "failed to fetch" not in result.output
    received = pull_workspace / "erik" / "messages" / "inbox" / sent
    assert "the text" in received.read_text(encoding="utf-8")


def test_failed_fetch_says_what_the_other_machine_said(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LC_ALL", "C")  # cat translates its message
    monkeypatch.setattr(
        agent_cli,
        "_remote_pending_rows",
        lambda *args, **kwargs: [{"file": "gone.md", "mailbox": "default"}],
    )

    result = CliRunner().invoke(agent, ["pull"])

    assert "gone.md" in result.output
    assert "No such file" in result.output


def test_pull_leaves_the_callers_input_alone(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In `while read peer; do gptmail agent pull ...`, ssh would eat the list."""
    outbox = pull_workspace / "gordon" / "messages" / "outbox"
    (outbox / AgentTransport._make_filename("gordon", "one")).write_text(
        _PULLED_MSG.format(body="x"), encoding="utf-8"
    )
    run = agent_cli.subprocess.run
    inputs = []

    def _run(cmd, **kwargs):
        if cmd[0] == "ssh" and cmd[-1].startswith("cat "):
            inputs.append(kwargs.get("stdin"))
        return run(cmd, **kwargs)

    monkeypatch.setattr(agent_cli.subprocess, "run", _run)
    CliRunner().invoke(agent, ["pull"])

    assert inputs == [agent_cli.subprocess.DEVNULL]


@pytest.mark.parametrize("failure", ["timeout", "exit"])
@pytest.mark.parametrize("stderr", [b"Warning: host key added\n", b" \n\t", b""])
def test_failed_fetch_keeps_exception_with_remote_stderr(
    pull_workspace: Path, monkeypatch: pytest.MonkeyPatch, failure: str, stderr: bytes
) -> None:
    outbox = pull_workspace / "gordon" / "messages" / "outbox"
    _write_outbox_msg(outbox, sender="gordon", recipient="erik", subject="fetch failure")
    run = agent_cli.subprocess.run

    def _run(cmd, **kwargs):
        if cmd[0] == "ssh" and cmd[-1].startswith("cat "):
            if failure == "timeout":
                raise subprocess.TimeoutExpired(cmd, 15, stderr=stderr)
            raise subprocess.CalledProcessError(23, cmd, stderr=stderr)
        return run(cmd, **kwargs)

    monkeypatch.setattr(agent_cli.subprocess, "run", _run)
    result = CliRunner().invoke(agent, ["pull", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["failed_agents"] == ["gordon"]
    assert (
        "timed out after 15 seconds" if failure == "timeout" else "exit status 23"
    ) in result.stderr
    if stderr.strip():
        assert "Warning: host key added" in result.stderr
    inbox = pull_workspace / "erik" / "messages" / "inbox"
    assert list(inbox.iterdir()) == []
