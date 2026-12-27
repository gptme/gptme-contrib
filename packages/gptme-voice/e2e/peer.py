"""Inert peer fixture: actual lifetime lock, no agent, no queue consumer."""

import fcntl
import os
import sys
from pathlib import Path

with Path(".lock").open("w", encoding="utf-8") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    lock.write(str(os.getpid()))
    lock.flush()
    print("locked", flush=True)
    sys.stdin.read()
