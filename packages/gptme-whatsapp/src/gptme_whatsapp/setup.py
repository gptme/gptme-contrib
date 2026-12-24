"""
Setup helpers for gptme-whatsapp.

Checks Node.js availability and installs npm dependencies.
"""

import shutil
import subprocess
import sys
from pathlib import Path

import click


def _find_node_dir() -> Path:
    """Locate the bridge sources.

    An installed wheel bundles ``gptme_whatsapp/node``; a source or editable
    checkout keeps ``node/`` beside ``src/`` (package root).
    """
    here = Path(__file__).resolve()
    bundled = here.parent / "node"
    return bundled if bundled.is_dir() else here.parents[2] / "node"


NODE_DIR = _find_node_dir()


def check_node():
    """Check that Node.js >= 18 is available."""
    node = shutil.which("node")
    if not node:
        print(
            "Error: Node.js not found. Install with: nvm install --lts", file=sys.stderr
        )
        return False

    result = subprocess.run(["node", "--version"], capture_output=True, text=True)
    version = result.stdout.strip().lstrip("v")
    major = int(version.split(".")[0])
    if major < 18:
        print(f"Error: Node.js {version} is too old. Need >= 18.", file=sys.stderr)
        return False

    return True


def install_npm_deps():
    """Install npm dependencies for the whatsapp bridge."""
    if not check_node():
        return False

    npm = shutil.which("npm")
    if not npm:
        print("Error: npm not found.", file=sys.stderr)
        return False

    print(f"Installing npm dependencies in {NODE_DIR}...")
    result = subprocess.run(["npm", "install"], cwd=NODE_DIR)
    return result.returncode == 0


def _systemd_quote(value: str | Path) -> str:
    """Quote an ``ExecStart=`` argument so whitespace is not a field split.

    systemd expands ``%``-specifiers here too, so a literal ``%`` must be
    escaped to ``%%`` just as it is in ``Environment=``.
    """
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{escaped}"'


def _env_line(key: str, value: str) -> str:
    """Render a quoted systemd ``Environment=`` line.

    Unquoted, systemd splits the assignment on whitespace, so a workspace path
    with a space was truncated.
    """
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'Environment="{key}={escaped}"'


def _resolve_node(node_path: str) -> tuple[str, str]:
    """Return ``(node_binary, bin_dir)`` for the unit's ``ExecStart``/``PATH``.

    ``node_path`` is the directory containing ``node`` (the ``--node-path``
    value). A path to the ``node`` binary itself is accepted too. Without it,
    fall back to the absolute ``node`` found on ``PATH`` at setup time, so the
    unit runs the same interpreter ``check_node`` accepted; ``/usr/bin/node`` is
    only the last resort when node is not installed yet.
    """
    if node_path:
        path = Path(node_path).absolute()
        if path.name != "node" or path.is_dir():
            path /= "node"
    else:
        found = shutil.which("node")
        if not found:
            return "/usr/bin/node", "/usr/bin"
        path = Path(found)
    # Resolve temporary PATH directories, but preserve argv[0]-based launchers
    # such as /snap/bin/node -> /usr/bin/snap.
    bin_dir = path.parent.resolve()
    return str(bin_dir / path.name), str(bin_dir)


def generate_systemd_service(
    agent_name: str,
    workspace: str,
    allowed_contacts: list[str],
    node_path: str = "",
    backend: str = "gptme",
    claude_path: str = "",
    gptme_cmd: str = "",
) -> str:
    """Generate a systemd service file for the WhatsApp bridge.

    The unit's ``PATH`` holds only node and the system directories, so a gptme
    installed into ``~/.local/bin`` (pipx, ``uv tool``, ``pip --user``) is
    reachable only through ``GPTME_CMD``.
    """
    allowed = ",".join(allowed_contacts)
    # The unit runs in the bridge's node/ directory, so a relative workspace
    # would point there instead of where the user ran the command.
    workspace = str(Path(workspace).expanduser().absolute())
    env_lines = [
        _env_line("GPTME_AGENT", agent_name),
        _env_line("AGENT_WORKSPACE", workspace),
        _env_line("ALLOWED_CONTACTS", allowed),
        _env_line("BACKEND", backend),
    ]
    if gptme_cmd:
        env_lines.append(_env_line("GPTME_CMD", gptme_cmd))
    node_bin, node_bin_dir = _resolve_node(node_path)
    path_parts = [node_bin_dir]
    if claude_path:
        path_parts.append(claude_path)
    path_parts.extend(
        ["/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"]
    )
    env_lines.append(_env_line("PATH", ":".join(path_parts)))

    # WorkingDirectory= takes the whole value as one path and does not unquote:
    # a quoted value is "not absolute" and systemd refuses to start the unit.
    working_directory = str(NODE_DIR).replace("%", "%%")

    service = f"""[Unit]
Description=gptme WhatsApp bridge for {agent_name}
After=network.target

[Service]
Type=simple
WorkingDirectory={working_directory}
{chr(10).join(env_lines)}
ExecStart={_systemd_quote(node_bin)} {_systemd_quote(NODE_DIR / "index.js")}
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
"""
    return service


@click.group()
def main():
    """gptme-whatsapp setup."""


@main.command()
def install():
    """Install npm dependencies."""
    if install_npm_deps():
        print("npm dependencies installed successfully.")
    else:
        sys.exit(1)


@main.command()
@click.option("--agent", required=True, help="Agent name (e.g. sven)")
@click.option("--workspace", required=True, help="Agent workspace path")
@click.option("--contacts", multiple=True, help="Allowed phone numbers")
@click.option(
    "--node-path",
    default="",
    help="Directory containing node (default: node found on PATH)",
)
@click.option(
    "--backend",
    default="gptme",
    type=click.Choice(["gptme", "claude-code"]),
    help="Agent backend",
)
@click.option("--claude-path", default="", help="Claude Code bin path")
@click.option(
    "--gptme-cmd",
    default="",
    help="Path to the gptme binary (default: resolved from the current PATH)",
)
def service(
    agent: str,
    workspace: str,
    contacts: tuple,
    node_path: str,
    backend: str,
    claude_path: str,
    gptme_cmd: str,
):
    """Generate systemd service."""
    if backend == "gptme":
        resolved = shutil.which(gptme_cmd or "gptme")
        if not resolved:
            print(
                f"Error: {gptme_cmd or 'gptme'} not found. Install gptme or pass "
                "--gptme-cmd /path/to/gptme.",
                file=sys.stderr,
            )
            sys.exit(1)
        gptme_cmd = str(Path(resolved).absolute())
    service_text = generate_systemd_service(
        agent,
        workspace,
        list(contacts),
        node_path,
        backend,
        claude_path,
        gptme_cmd,
    )
    print(service_text)


if __name__ == "__main__":
    main()
