"""One agent on two machines, and status notes that are not answers (gptme-contrib#2796)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner, Result

from gptmail import agent_cli
from gptmail.agent_cli import agent
from gptmail.transport.agent import AgentTransport, meta_of
from gptmail.transport.receive import ReceiveError, validate_message

pytestmark = pytest.mark.usefixtures("clean_agent_scanner")


class Fleet:
    """erbot on ``laptop`` and ``workstation`` plus bob, delivering by local copy."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.monkeypatch = monkeypatch
        self.registry = {
            "erbot": {"delivery": "pull-only"},
            "erbot@laptop": {"ssh": "laptop", "workspace": str(root / "laptop")},
            "erbot@workstation": {"ssh": "workstation", "workspace": str(root / "workstation")},
            "bob": {"ssh": "bob", "workspace": str(root / "bob")},
        }
        for machine in ("laptop", "workstation", "bob"):
            for folder in ("inbox", "outbox"):
                (root / machine / "messages" / folder).mkdir(parents=True)
        self.write_registry()
        monkeypatch.setattr(agent_cli, "_ssh_deliver", self._deliver)

    def write_registry(self) -> None:
        for machine in ("laptop", "workstation", "bob"):
            (self.root / machine / "messages" / "agents.yaml").write_text(yaml.dump(self.registry))

    @staticmethod
    def _deliver(agents, *, mailbox="default"):
        def deliver(local_path: Path, recipient: str) -> bool:
            entry = agents[recipient]
            if entry.get("delivery") == "pull-only":
                return True
            inbox = AgentTransport.mailbox_dir(Path(entry["workspace"]) / "messages", mailbox)
            return AgentTransport.local_deliver(inbox / "inbox")(local_path, recipient)

        return deliver

    def on(self, machine: str, *args: str, host: str | None = "") -> Result:
        name = "bob" if machine == "bob" else "erbot"
        self.monkeypatch.setenv("AGENT_NAME", name)
        host = (None if machine == "bob" else machine) if host == "" else host
        if host is None:
            self.monkeypatch.delenv("GPTMAIL_HOST", raising=False)
        else:
            self.monkeypatch.setenv("GPTMAIL_HOST", host)
        self.monkeypatch.setattr(agent_cli, "_repo_root", lambda: self.root / machine)
        return CliRunner().invoke(agent, list(args))

    def files(self, machine: str, folder: str = "inbox") -> list[Path]:
        return sorted((self.root / machine / "messages" / folder).glob("*.md"))


@pytest.fixture
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fleet:
    return Fleet(tmp_path, monkeypatch)


def test_handoff_between_two_machines_of_one_agent(fleet: Fleet) -> None:
    sent = fleet.on("laptop", "send", "erbot@workstation", "Rebase 12", "please")
    assert sent.exit_code == 0, sent.output
    assert "Sent to erbot@workstation" in sent.output
    (ask,) = fleet.files("workstation")
    meta = meta_of(ask) or {}
    assert (meta["from"], meta["to"]) == ("erbot", "erbot")
    assert (meta["from_host"], meta["to_host"]) == ("laptop", "workstation")
    assert "1 message(s) awaiting reply" in fleet.on("workstation", "pending").output

    started = fleet.on("workstation", "reply", ask.name, "started", "--progress")
    assert started.exit_code == 0, started.output
    # Still owed here, still unanswered there.
    assert "1 message(s) awaiting reply" in fleet.on("workstation", "pending").output
    (note,) = fleet.files("laptop")
    note_meta = meta_of(note) or {}
    assert note_meta["receipt_for"] == meta["message_id"]
    assert "in_reply_to" not in note_meta
    assert note_meta["reply_expected"] is False
    assert not note_meta["subject"].lower().startswith("re:")
    assert json.loads(fleet.on("laptop", "answers", "--json").output) == []
    assert "No messages awaiting reply" in fleet.on("laptop", "pending").output

    done = fleet.on("workstation", "reply", ask.name, "done")
    assert done.exit_code == 0, done.output
    assert "No messages awaiting reply" in fleet.on("workstation", "pending").output
    (answer,) = json.loads(fleet.on("laptop", "answers", "--json").output)
    assert answer["in_reply_to"] == meta["message_id"]

    # A second answer is still refused; a further status note is not.
    again = fleet.on("workstation", "reply", ask.name, "done again")
    assert "--progress" in again.output
    assert len(fleet.files("laptop")) == 2
    assert fleet.on("workstation", "reply", ask.name, "CI green", "--progress").exit_code == 0
    assert len(fleet.files("laptop")) == 3


def test_watch_waits_for_the_answer_not_the_status_note(fleet: Fleet) -> None:
    fleet.on("laptop", "send", "erbot@workstation", "Build", "please")
    (sent,) = fleet.files("laptop", "outbox")
    (ask,) = fleet.files("workstation")
    fleet.monkeypatch.setattr(agent_cli, "_remote_pending_rows", lambda *a, **k: [])
    watch = ("watch", "--thread", sent.name, "--once", "--timeout", "0.05s", "--interval", "1")

    fleet.on("workstation", "reply", ask.name, "started", "--progress")
    assert fleet.on("laptop", *watch).exit_code == agent_cli.WATCH_TIMEOUT_EXIT
    fleet.on("workstation", "reply", ask.name, "done")
    result = fleet.on("laptop", *watch)
    assert result.exit_code == 0, result.output
    assert "reply from erbot@workstation" in result.output


@pytest.mark.parametrize(
    ("host", "to", "message"),
    [
        ("laptop", "erbot@laptop", "yourself"),
        ("laptop", "erbot", "yourself"),
        (None, "erbot@workstation", "set GPTMAIL_HOST"),
        ("laptop", "erbot@desktop", "Known hosts: laptop, workstation"),
        ("no spaces", "bob", "invalid GPTMAIL_HOST"),
    ],
)
def test_send_refuses_an_ambiguous_or_own_address(
    fleet: Fleet, host: str | None, to: str, message: str
) -> None:
    result = fleet.on("laptop", "send", to, "Hi", "body", host=host)
    assert result.exit_code != 0
    assert message in result.output
    assert not fleet.files("laptop", "outbox")


def test_same_subject_to_two_machines_is_two_messages(fleet: Fleet) -> None:
    for host in ("laptop", "workstation", "laptop"):
        assert fleet.on("bob", "send", f"erbot@{host}", "Pull first", "x").exit_code == 0
    assert len(fleet.files("laptop")) == 1
    assert len(fleet.files("workstation")) == 1


def test_reply_goes_to_the_machine_that_asked(fleet: Fleet) -> None:
    fleet.on("workstation", "send", "bob", "Question", "?")
    (ask,) = fleet.files("bob")
    result = fleet.on("bob", "reply", ask.name, "answer")
    assert result.exit_code == 0, result.output
    assert len(fleet.files("workstation")) == 1
    assert not fleet.files("laptop")


def test_failed_status_note_leaves_the_ask_pending(fleet: Fleet) -> None:
    # A session send from a pull-only sender: the one case where a failed *answer* is stamped.
    fleet.registry["erbot@laptop"] = {"delivery": "pull-only"}
    fleet.write_registry()
    fleet.on("laptop", "send", "bob/review", "Build", "please")
    (ask,) = (fleet.root / "bob/messages/mailboxes/session-review/inbox").glob("*.md")
    fleet.monkeypatch.setattr(agent_cli, "_ssh_deliver", lambda *a, **k: lambda *_: False)
    assert fleet.on("bob", "reply", ask.name, "started", "--progress").exit_code == 1
    assert not (meta_of(ask) or {}).get("replied")
    assert fleet.on("bob", "reply", ask.name, "done").exit_code == 1
    assert (meta_of(ask) or {}).get("replied") is True


def test_broadcast_reaches_each_other_agent_once(fleet: Fleet) -> None:
    result = fleet.on("bob", "broadcast", "Notice", "x")
    assert result.output.count("Sent to") == 1
    assert "Sent to erbot:" in result.output
    # Listed per host only: every machine is its own recipient.
    del fleet.registry["erbot"]
    fleet.write_registry()
    result = fleet.on("bob", "broadcast", "Notice 2", "x")
    assert result.exit_code == 0, result.output
    assert len(fleet.files("laptop")) == len(fleet.files("workstation")) == 1
    assert "Sent to bob" in fleet.on("laptop", "broadcast", "Notice 3", "x").output


def test_pull_takes_mail_for_this_machine_only(fleet: Fleet) -> None:
    # Both machines are pull-only, so bob's copies wait in his outbox.
    for host in ("laptop", "workstation"):
        fleet.registry[f"erbot@{host}"] = {"delivery": "pull-only"}
    fleet.write_registry()
    for to in ("erbot@laptop", "erbot@workstation", "erbot"):
        assert fleet.on("bob", "send", to, f"For {to}", "x").exit_code == 0
    rows = json.loads(fleet.on("bob", "pending", "--for", "erbot", "--json").output)
    assert len(rows) == 3

    run = agent_cli.subprocess.run

    def fetch(cmd, **kwargs):
        return run(["sh", "-c", cmd[-1]], **kwargs)

    fleet.monkeypatch.setattr(agent_cli, "_remote_pending_rows", lambda *a, **k: rows)
    fleet.monkeypatch.setattr(agent_cli.subprocess, "run", fetch)
    dry = json.loads(fleet.on("laptop", "pull", "--from", "bob", "--dry-run", "--json").output)
    assert dry["new_count"] == 2
    assert fleet.on("laptop", "pull", "--from", "bob").exit_code == 0
    assert {(meta_of(f) or {}).get("to_host") for f in fleet.files("laptop")} == {None, "laptop"}


def test_pull_from_own_other_machine_checks_its_host(fleet: Fleet, tmp_path: Path) -> None:
    message = tmp_path / "m.md"
    message.write_text("---\nfrom: erbot\nto: erbot\nfrom_host: desktop\nsubject: s\n---\n\nb\n")
    check = agent_cli._pulled_binding_error
    assert check(message, peer="erbot@desktop", recipient="erbot") is None
    assert "from_host" in str(check(message, peer="erbot@laptop", recipient="erbot"))


@pytest.mark.parametrize("line", ["", "from_host:\n", 'from_host: ""\n', 'from_host: " "\n'])
def test_pull_from_a_per_host_peer_needs_its_host(tmp_path: Path, line: str) -> None:
    message = tmp_path / "m.md"
    message.write_text(f"---\nfrom: bob\nto: erbot\n{line}subject: s\n---\n\nb\n")
    check = agent_cli._pulled_binding_error
    refusal = str(check(message, peer="bob@server", recipient="erbot"))
    assert "'from_host' is missing" in refusal
    assert "GPTMAIL_HOST=server" in refusal
    # A plain entry names no machine, so there is nothing to bind to.
    assert check(message, peer="bob", recipient="erbot") is None


def test_pulled_file_for_another_machine_is_refused(fleet: Fleet, tmp_path: Path) -> None:
    message = tmp_path / "m.md"
    message.write_text("---\nfrom: bob\nto: erbot\nto_host: workstation\nsubject: s\n---\n\nb\n")
    fleet.monkeypatch.setenv("GPTMAIL_HOST", "laptop")
    refusal = agent_cli._pulled_binding_error(message, peer="bob", recipient="erbot")
    assert refusal is not None
    assert "to_host" in refusal


def test_receive_binds_a_key_to_one_machine() -> None:
    raw = "---\nfrom: erbot\nto: bob\nfrom_host: laptop\nsubject: s\n---\n\nbody\n"
    assert validate_message(raw, expected_sender="erbot", expected_host="laptop")
    with pytest.raises(ReceiveError, match="bound to host 'workstation'"):
        validate_message(raw, expected_sender="erbot", expected_host="workstation")
    with pytest.raises(ReceiveError, match="bound to host"):
        validate_message(raw.replace("from_host: laptop\n", ""), expected_host="laptop")
    with pytest.raises(ReceiveError, match="'from_host' must be a string"):
        validate_message(raw.replace("laptop", "[laptop]"))
    with pytest.raises(ReceiveError, match="'from_host' is not a valid host name"):
        validate_message(raw.replace("laptop", '"a\\nNEW message"'))


def test_without_a_host_nothing_new_is_written(fleet: Fleet) -> None:
    fleet.on("bob", "send", "erbot", "Plain", "x")
    (sent,) = fleet.files("bob", "outbox")
    assert not {"from_host", "to_host", "receipt_for"} & set(meta_of(sent) or {})


@pytest.mark.parametrize("own_entry", [True, False])
def test_reply_to_a_session_on_this_machine(fleet: Fleet, own_entry: bool) -> None:
    fleet.registry["erbot"] = {"ssh": "laptop", "workspace": str(fleet.root / "laptop")}
    if not own_entry:
        del fleet.registry["erbot@laptop"]
    fleet.write_registry()
    assert fleet.on("laptop", "send", "erbot/review", "Look", "x").exit_code == 0
    (ask,) = (fleet.root / "laptop/messages/mailboxes/session-review/inbox").glob("*.md")
    result = fleet.on("laptop", "reply", ask.name, "done")
    assert result.exit_code == 0, result.output
    assert len(fleet.files("laptop")) == 1


def test_reply_to_an_unlisted_machine_of_this_agent_is_refused(fleet: Fleet) -> None:
    fleet.on("laptop", "send", "erbot@workstation", "Build", "x")
    (ask,) = fleet.files("workstation")
    del fleet.registry["erbot@laptop"]
    fleet.write_registry()
    result = fleet.on("workstation", "reply", ask.name, "done")
    assert result.exit_code == 1
    assert "no registry entry 'erbot@laptop'" in result.output


def test_session_on_this_machine_with_a_pull_only_home_entry(fleet: Fleet) -> None:
    # The README layout: the plain entry is pull-only, each machine has its own entry.
    sent = fleet.on("laptop", "send", "erbot@laptop/review", "Look", "x")
    assert sent.exit_code == 0, sent.output
    (ask,) = (fleet.root / "laptop/messages/mailboxes/session-review/inbox").glob("*.md")
    assert fleet.on("laptop", "reply", ask.name, "done").exit_code == 0
    assert len(fleet.files("laptop")) == 1
    # A pull-only entry for this machine would leave the message in our own outbox.
    fleet.registry["erbot@laptop"] = {"delivery": "pull-only"}
    fleet.write_registry()
    refused = fleet.on("laptop", "send", "erbot@laptop/review", "Look again", "x")
    assert "yourself" in refused.output


def test_reply_to_an_old_name_of_this_agent(fleet: Fleet) -> None:
    fleet.registry["erbot"] = {"ssh": "laptop", "workspace": str(fleet.root / "laptop")}
    fleet.registry["oldname"] = {"alias_of": "erbot"}
    fleet.write_registry()
    (fleet.root / "laptop/messages/inbox/m.md").write_text(
        "---\nfrom: oldname\nto: erbot\nsubject: s\n---\n\nb\n"
    )
    result = fleet.on("laptop", "reply", "m.md", "done")
    assert result.exit_code == 0, result.output


def test_pull_leaves_the_other_machines_own_mail_alone(fleet: Fleet) -> None:
    rows = [
        {"file": "own.md", "from": "erbot", "to": "erbot", "from_host": "laptop"},
        {"file": "mine.md", "from": "erbot", "to": "erbot", "to_host": "workstation"},
    ]
    fleet.monkeypatch.setattr(agent_cli, "_remote_pending_rows", lambda *a, **k: rows)
    pull = ("pull", "--from", "erbot@laptop", "--dry-run", "--json")
    assert json.loads(fleet.on("workstation", *pull).output)["files"] == ["mine.md"]


def test_reply_needs_a_machine_when_the_agent_is_listed_per_host_only(fleet: Fleet) -> None:
    del fleet.registry["erbot"]
    fleet.write_registry()
    assert fleet.on("laptop", "send", "bob", "Question", "?", host=None).exit_code == 0
    (ask,) = fleet.files("bob")
    result = fleet.on("bob", "reply", ask.name, "answer")
    assert result.exit_code == 1
    assert "erbot@laptop, erbot@workstation" in result.output
    # Nothing was written, so the ask is still owed.
    assert not fleet.files("bob", "outbox")
    assert "1 message(s) awaiting reply" in fleet.on("bob", "pending").output


def test_reply_names_the_missing_machine_entry(fleet: Fleet) -> None:
    del fleet.registry["erbot"]
    fleet.write_registry()
    (fleet.root / "bob/messages/inbox/m.md").write_text(
        "---\nfrom: erbot\nto: bob\nfrom_host: desktop\nsubject: s\n---\n\nb\n"
    )
    result = fleet.on("bob", "reply", "m.md", "answer")
    assert result.exit_code == 1
    assert "erbot@desktop" in result.output
    assert "doesn't say which machine" not in result.output
    assert not fleet.files("bob", "outbox")
    assert "1 message(s) awaiting reply" in fleet.on("bob", "pending").output


def test_reply_error_prints_a_peers_host_on_one_line(fleet: Fleet) -> None:
    (fleet.root / "laptop/messages/inbox/m.md").write_text(
        '---\nfrom: erbot\nto: erbot\nfrom_host: "x\\n\\e[31mforged"\nsubject: s\n---\n\nb\n'
    )
    result = fleet.on("laptop", "reply", "m.md", "done")
    assert result.exit_code == 1
    assert len(result.output.strip().splitlines()) == 1
    assert "\x1b" not in result.output


def test_a_home_entry_on_a_listed_machine_is_polled_once(fleet: Fleet) -> None:
    fleet.registry["erbot"] = fleet.registry["erbot@laptop"]
    fleet.write_registry()
    polled: list[str] = []

    def rows(name: str, *_args, **_kwargs) -> list[dict]:
        polled.append(name)
        return []

    fleet.monkeypatch.setattr(agent_cli, "_remote_pending_rows", rows)
    commands = (
        ("pull", "--dry-run"),
        ("pending", "--for", "bob", "--fleet"),
        ("watch", "--timeout", "0.05s", "--interval", "1"),
    )
    for command in commands:
        polled.clear()
        fleet.on("bob", *command)
        assert sorted(set(polled)) == ["erbot", "erbot@workstation"], command
        # From the agent's other machine, the home entry is self and the machine entry a peer.
        polled.clear()
        fleet.on("workstation", *command)
        assert sorted(set(polled)) == ["bob", "erbot@laptop"], command


def test_receive_refuses_mail_addressed_to_another_machine(
    fleet: Fleet, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = "---\nfrom: bob\nto: erbot\nto_host: workstation\nsubject: s\n---\n\nbody\n"
    assert validate_message(raw, self_host="workstation")
    assert validate_message(raw)  # no machine name here: cannot tell, as for sends
    with pytest.raises(ReceiveError, match="addressed to host 'workstation', not 'laptop'"):
        validate_message(raw, self_host="laptop")
    # The real entry point: GPTMAIL_HOST names this machine.
    monkeypatch.setenv("GPTMAIL_HOST", "laptop")
    monkeypatch.setenv("AGENT_NAME", "erbot")
    result = CliRunner().invoke(
        agent, ["receive", "--workspace", str(tmp_path / "laptop")], input=raw
    )
    assert result.exit_code != 0
    assert "not 'laptop'" in result.output
    assert not fleet.files("laptop")


def test_an_answer_to_one_machine_leaves_the_other_machines_ask_pending(fleet: Fleet) -> None:
    # Two machines of erbot ask bob with the same logical message id.
    for host in ("laptop", "workstation"):
        (fleet.root / "bob/messages/inbox" / f"{host}.md").write_text(
            f"---\nfrom: erbot\nto: bob\nfrom_host: {host}\nmessage_id: task-1\n"
            f"subject: Q {host}\n---\n\nbody\n"
        )
    first = fleet.files("bob")[0]
    assert fleet.on("bob", "reply", first.name, "answer").exit_code == 0
    left = fleet.on("bob", "pending").output
    assert "1 message(s) awaiting reply" in left
    assert "Q workstation" in left


def test_the_same_message_id_from_two_machines_is_two_messages(fleet: Fleet) -> None:
    from gptmail.transport.receive import publish_message

    inbox = fleet.root / "bob/messages/inbox"
    for host in ("laptop", "workstation", "laptop"):
        raw = (
            f"---\nfrom: erbot\nto: bob\nfrom_host: {host}\nmessage_id: task-1\n"
            f"subject: Q\n---\n\nbody\n"
        )
        publish_message(raw, inbox)
    assert sorted(str(meta_of(f)["from_host"]) for f in fleet.files("bob")) == [
        "laptop",
        "workstation",
    ]


def test_a_local_thread_candidate_for_another_machine_is_not_ours(fleet: Fleet) -> None:
    """The filter ``watch --thread`` now applies to local inbox files, as to remote rows."""
    from gptmail.agent_hosts import for_this_host

    fleet.monkeypatch.setenv("GPTMAIL_HOST", "laptop")
    answer = {"from": "bob", "to": "erbot", "to_host": "workstation", "in_reply_to": "x"}
    assert not for_this_host(answer, "erbot")
    assert for_this_host({**answer, "to_host": "laptop"}, "erbot")


def test_an_old_name_reaches_an_agent_listed_per_host_only(fleet: Fleet) -> None:
    fleet.registry.pop("erbot")
    fleet.registry["old"] = {"alias_of": "erbot"}
    fleet.write_registry()
    result = fleet.on("bob", "send", "old@laptop", "Q", "body")
    assert result.exit_code == 0, result.output
    (message,) = fleet.files("laptop")
    assert (meta_of(message) or {})["to_host"] == "laptop"


@pytest.mark.parametrize("home_entry", [True, False])
def test_a_plain_name_asks_every_machine_of_the_agent(fleet: Fleet, home_entry: bool) -> None:
    """gptme-contrib#4346: the reply lay on the laptop and nobody asked there."""
    fleet.on("bob", "send", "erbot", "Which branch?", "?")
    (sent,) = fleet.files("bob", "outbox")
    if not home_entry:
        fleet.registry.pop("erbot")
        fleet.write_registry()
    polled: list[str] = []

    def rows(name: str, *_args, **_kwargs) -> list[dict]:
        polled.append(name)
        return []

    fleet.monkeypatch.setattr(agent_cli, "_remote_pending_rows", rows)
    machines = {"erbot@laptop", "erbot@workstation"}

    def one_round(_seconds: float) -> None:
        raise SystemExit(0)  # everybody was asked; no deadline that a slow host can miss

    fleet.monkeypatch.setattr(agent_cli.time, "sleep", one_round)
    for args, expected in (
        (("pull", "--dry-run", "--from", "erbot"), machines),
        (("pull", "--dry-run", "--from", "erbot@laptop"), {"erbot@laptop"}),
        (("watch", "--from", "erbot"), machines),
        (("watch", "--from", "erbot@laptop"), {"erbot@laptop"}),
        (("watch", "--thread", sent.name), machines),
    ):
        polled.clear()
        result = fleet.on("bob", *args)
        assert set(polled) == expected, (args, result.output)
        assert "unknown agent" not in result.output
    # The agent itself asks its other machine, not this one.
    polled.clear()
    fleet.on("laptop", "pull", "--dry-run", "--from", "erbot")
    assert polled == ["erbot@workstation"]
    if home_entry:  # the plain entry may name either machine, and is not asked as well
        for machine in ("workstation", "laptop"):
            fleet.registry["erbot"] = dict(fleet.registry[f"erbot@{machine}"])
            fleet.write_registry()
            polled.clear()
            fleet.on("laptop", "watch", "--from", "erbot")
            assert polled == ["erbot@workstation"], machine


def test_an_unknown_name_is_still_refused(fleet: Fleet) -> None:
    for name in ("nobody", "erbot@desktop"):
        assert "unknown agent" in fleet.on("bob", "pull", "--from", name).output
        watch = ("watch", "--from", name, "--timeout", "0.05s")
        assert "unknown agent" in fleet.on("bob", *watch).output


def test_a_pushed_reply_without_a_machine_counts_for_the_plain_name(fleet: Fleet) -> None:
    fleet.on("bob", "send", "erbot", "Which branch?", "?")
    (sent,) = fleet.files("bob", "outbox")
    fleet.registry.pop("erbot")
    fleet.write_registry()
    fleet.monkeypatch.setattr(agent_cli, "_remote_pending_rows", lambda *a, **k: [])
    (fleet.root / "bob/messages/inbox/r.md").write_text(
        f"---\nfrom: erbot\nto: bob\nsubject: 'Re: Q'\nin_reply_to: {sent.name}\n---\n\nmaster\n"
    )
    watch = ("watch", "--thread", sent.name, "--once", "--timeout", "0.05s")
    assert fleet.on("bob", *watch, "--from", "erbot@laptop").exit_code == (
        agent_cli.WATCH_TIMEOUT_EXIT
    )
    result = fleet.on("bob", *watch)
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize(
    ("delivery", "asked", "seen"),
    [
        ("receive-only", "erbot", True),
        ("receive-only", None, True),  # default watch includes every peer
        ("receive-only", "erbot@laptop", False),
        (None, "erbot", False),  # its outbox is polled, which reports it once
        (None, None, False),
    ],
)
def test_watch_reports_a_push_that_names_no_machine(
    fleet: Fleet, delivery: str | None, asked: str | None, seen: bool
) -> None:
    fleet.registry.pop("erbot")
    if delivery:
        for host in ("laptop", "workstation"):
            fleet.registry[f"erbot@{host}"]["delivery"] = delivery
    else:  # another peer pushes, so the inbox is watched
        fleet.registry["carol"] = {"delivery": "receive-only"}
        if asked is not None:
            asked += ",carol"
    fleet.write_registry()
    fleet.monkeypatch.setattr(agent_cli, "_remote_pending_rows", lambda *a, **k: [])
    pushed = fleet.root / "bob/messages/inbox/p.md"

    def arrives(_seconds: float) -> None:
        if pushed.exists():
            raise SystemExit(3)
        pushed.write_text("---\nfrom: erbot\nto: bob\nsubject: Done\n---\n\nb\n")

    fleet.monkeypatch.setattr(agent_cli.time, "sleep", arrives)
    args = ("--from", asked) if asked is not None else ()
    result = fleet.on("bob", "watch", "--once", *args)
    assert ("NEW message from erbot: Done" in result.output) is seen, result.output
    assert result.exit_code == (0 if seen else 3)


@pytest.mark.parametrize(
    "command",
    [
        ("watch", "--from", "erbot"),
        ("watch", "--from", "erbot", "--thread", "request.md"),
        ("pull", "--from", "erbot", "--dry-run"),
    ],
)
def test_asking_our_plain_name_does_not_poll_this_machine(
    fleet: Fleet, command: tuple[str, ...]
) -> None:
    # The laptop is listed only by the plain entry, not by erbot@laptop.
    fleet.registry["erbot"] = fleet.registry.pop("erbot@laptop")
    fleet.write_registry()
    polled: list[str] = []

    def rows(name: str, *_args, **_kwargs) -> list[dict]:
        polled.append(name)
        return []

    def one_round(_seconds: float) -> None:
        raise SystemExit(0)

    fleet.monkeypatch.setattr(agent_cli, "_remote_pending_rows", rows)
    fleet.monkeypatch.setattr(agent_cli.time, "sleep", one_round)
    result = fleet.on("laptop", *command)
    assert result.exit_code == 0, result.output
    assert polled == ["erbot@workstation"], result.output
