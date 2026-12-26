"""In-sandbox loopback forwarder for isolated generation.

Runs as the sandbox's first process: ``loopback_forward.py PORT SOCKET -- AGENT...``.
It binds ``127.0.0.1:PORT`` inside the sandbox's own network namespace before
the agent starts, forks a child that relays each TCP connection to the bound
proxy ``SOCKET`` (AF_UNIX), and then execs the agent in its place. SDKs that
only accept a TCP base URL can then use ``http://127.0.0.1:PORT``.

The forwarder has no authority the agent lacks: it holds only a path to the
socket, which the agent can reach anyway, and no credential. The agent is
bwrap's main process. Killing the forwarder therefore cuts off only the agent's
own TCP access: the port is then closed and connections are refused. When the
agent exits, the PID namespace ends and takes the forwarder with it.

Stdlib only, because it runs on the sandbox's read-only /usr python.
"""

from __future__ import annotations

import os
import socket
import sys
import threading

MAX_CONNECTIONS = 32
CHUNK = 65536


def _pump(src: socket.socket, dst: socket.socket) -> None:
    try:
        while chunk := src.recv(CHUNK):
            dst.sendall(chunk)
    except OSError:
        pass
    finally:
        for s, how in ((dst, socket.SHUT_WR), (src, socket.SHUT_RD)):
            try:
                s.shutdown(how)
            except OSError:
                pass


def _relay(client: socket.socket, target: str, slots: threading.Semaphore) -> None:
    try:
        with client, socket.socket(socket.AF_UNIX) as upstream:
            try:
                upstream.connect(target)
            except OSError:
                return  # proxy gone: drop the client, never fall back
            back = threading.Thread(target=_pump, args=(upstream, client), daemon=True)
            back.start()
            _pump(client, upstream)
            back.join()
    finally:
        slots.release()


def serve(listener: socket.socket, target: str) -> None:
    slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
    while True:
        client, _ = listener.accept()
        if not slots.acquire(blocking=False):
            client.close()
            continue
        threading.Thread(
            target=_relay, args=(client, target, slots), daemon=True
        ).start()


def main(argv: list[str]) -> int:
    if len(argv) < 4 or argv[2] != "--":
        print("usage: loopback_forward.py PORT SOCKET -- AGENT...", file=sys.stderr)
        return 2
    port, target, agent = int(argv[0]), argv[1], argv[3:]
    if not 1024 <= port <= 65535 or not target.startswith("/run/"):
        print("refusing port or socket path", file=sys.stderr)
        return 2
    listener = socket.socket(socket.AF_INET)
    listener.bind(("127.0.0.1", port))  # bound before the agent exists: no race
    listener.listen(MAX_CONNECTIONS)
    if os.fork() == 0:
        try:
            serve(listener, target)
        finally:
            os._exit(0)
    listener.close()  # the agent never holds the listening socket
    os.execvp(agent[0], agent)  # PATH search, like bwrap's own exec
    return 127  # unreachable unless execvp raised


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
