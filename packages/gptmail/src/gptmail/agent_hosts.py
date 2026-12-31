"""One agent on several machines: ``(agent, host)`` identity for agent mail.

``from``/``to`` stay plain agent names. A machine names itself with
``GPTMAIL_HOST``; its sends then carry ``from_host``. The registry can hold one
entry per machine under ``agent@host`` next to (or instead of) the plain
``agent`` entry, and an address naming such an entry carries ``to_host``.
Without either, everything behaves as it does for a single-machine agent.
"""

from __future__ import annotations

from typing import Any

import click

from gptmail.transport.agent import current_host, sanitize_single_line

Agents = dict[str, dict[str, str]]


def _host(value: object) -> str:
    return str(value or "").strip().lower()


def base_name(key: str) -> str:
    """The plain agent name of a registry key (``erbot@laptop`` -> ``erbot``)."""
    return key.partition("@")[0]


def entry_key(agents: Agents, name: str, host: object) -> str:
    """The registry key for ``name`` on ``host``: its per-host entry, else ``name``."""
    key = f"{name}@{_host(host)}"
    return key if key in agents else name


def is_self_entry(key: str, self_name: str) -> bool:
    """Whether a registry key is this agent on this machine.

    With ``GPTMAIL_HOST`` unset, another machine's entry for this agent can't be
    told from our own, so all of them count as self.
    """
    name, _, host = key.partition("@")
    if name != self_name:
        return False
    own = current_host()
    return not host or own is None or host == own


def _same_workspace(one: dict[str, str], other: dict[str, str]) -> bool:
    return bool(one.get("ssh")) and all(
        one.get(field) == other.get(field) for field in ("ssh", "workspace")
    )


def peer_entries(agents: Agents, self_name: str) -> Agents:
    """Every other mailbox to poll, once: a machine's entry is dropped when the
    agent's plain entry already reaches the same workspace."""
    peers = {key: cfg for key, cfg in agents.items() if not is_self_entry(key, self_name)}

    def same_as_plain(key: str) -> bool:
        plain = peers.get(base_name(key)) if "@" in key else None
        return plain is not None and _same_workspace(plain, peers[key])

    return {key: cfg for key, cfg in peers.items() if not same_as_plain(key)}


def named_entries(agents: Agents, name: str, self_name: str) -> Agents:
    """What ``name`` stands for when asking for mail: its own entry and, unless it
    names a machine, the entry of each other machine of that agent. Each workspace
    comes once, also when an agent asks for its own other machines."""
    entries = {name: agents[name]} if name in agents else {}
    if "@" in name:
        return entries
    listed = {key: cfg for key, cfg in agents.items() if "@" in key and base_name(key) == name}
    machines = {key: cfg for key, cfg in peer_entries(agents, self_name).items() if key in listed}
    if machines and is_self_entry(name, self_name):
        # Our plain entry adds nothing if it is one of the machines, or this one.
        if any(_same_workspace(entries.get(name, {}), cfg) for cfg in listed.values()):
            return machines
    return entries | machines


def is_own_message(meta: dict[str, Any], self_name: str) -> bool:
    """Whether this agent sent ``meta`` from this machine.

    A ``from_host`` other than ours marks mail from the same agent on another
    machine, which is a peer's message.
    """
    if str(meta.get("from") or "").strip().lower() != self_name:
        return False
    from_host = _host(meta.get("from_host"))
    return not from_host or from_host == current_host()


def for_this_host(row: dict[str, Any], self_name: str) -> bool:
    """Whether a message in a peer's outbox is ours to fetch.

    Not if it names another machine, nor if this agent wrote it on another
    machine without naming ours: that is the other machine's mail to itself.
    """
    to_host, own = _host(row.get("to_host")), current_host()
    if not to_host:
        return str(row.get("from") or "").strip().lower() != self_name
    return own is None or to_host == own


def route(agents: Agents, name: str, host: object) -> tuple[Agents, str | None]:
    """``(registry, to_host)`` for a send to ``name`` on ``host``.

    With a per-host entry, the returned registry maps the plain name to it, so
    delivery (which looks up the plain ``to``) reaches that machine. Without
    one, the registry is unchanged and no ``to_host`` is recorded.
    """
    key = entry_key(agents, name, host)
    if key == name:
        return agents, None
    return {**agents, name: agents[key]}, _host(host)


def require_known_host(agents: Agents, name: str, host: object = None) -> None:
    """Refuse a send to an agent listed per host only when no known host is given."""
    keys = sorted(key for key in agents if key.startswith(f"{name}@"))
    if not (keys and name not in agents):
        return
    named = sanitize_single_line(_host(host))
    if named:
        raise click.ClickException(
            f"no registry entry '{name}@{named}' to reply to. Known hosts: " f"{', '.join(keys)}."
        )
    raise click.ClickException(
        f"the message doesn't say which machine of '{name}' sent it; send to one of "
        f"{', '.join(keys)} instead."
    )


def address_host(agents: Agents, address: str) -> str | None:
    """The host in ``agent@host[/session]`` when the registry has an entry for it.

    Refuses a host the registry doesn't list for an agent that has per-host
    entries: falling back to the plain entry would reach the wrong machine.
    """
    name, _, host = address.partition("/")[0].partition("@")
    name, host = name.strip().lower(), _host(host)
    if not host:
        return None
    name = str((agents.get(name) or {}).get("alias_of") or name).lower()
    if f"{name}@{host}" in agents:
        return host
    known = sorted(key.partition("@")[2] for key in agents if key.startswith(f"{name}@"))
    label = _host((agents.get(name) or {}).get("host"))
    if known and host != label:
        raise click.BadParameter(
            f"agent '{name}' has no entry for host '{host}'. Known hosts: {', '.join(known)}.",
            param_hint="TO",
        )
    return None


def require_own_host(to: str, host: str | None, self_name: str) -> None:
    """Refuse mail to this agent on a named host while this machine has no name."""
    if to == self_name and host is not None and current_host() is None:
        raise click.ClickException(
            f"'{to}@{host}' is this agent on a named machine; set GPTMAIL_HOST to this "
            "machine's name so the two can be told apart."
        )


def broadcast_recipients(agents: Agents, self_name: str) -> list[str]:
    """Registry keys a broadcast goes to: each other agent once.

    An alias is another name for a listed agent, and a per-host entry is another
    route to one, unless the agent is listed per host only.
    """
    return [
        key
        for key, cfg in agents.items()
        if base_name(key) != self_name
        and not (cfg or {}).get("alias_of")
        and ("@" not in key or base_name(key) not in agents)
    ]
