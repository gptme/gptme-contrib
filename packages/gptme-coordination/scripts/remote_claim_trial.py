#!/usr/bin/env python3
"""Two-machine trial for the home-host claim verb (gptme/gptme-contrib#2797).

Run on the non-home machine. The home machine needs this package importable and
a scratch DB; ``--serve-command`` says how to reach it, e.g.::

    remote_claim_trial.py --home ct102 \\
        --serve-command 'PYTHONPATH=/tmp/p/src python3 -m gptme_coordination.cli --db /tmp/p/c.db claim-serve' \\
        --home-local-command 'PYTHONPATH=/tmp/p/src python3 -m gptme_coordination.cli --db /tmp/p/c.db remote-claim --home local' \\
        --trials 200

Each race starts contenders at once: ``--local`` of them claim on the home host
itself (the workstation path, ``--home local``), ``--remote`` of them claim from
this machine through the SSH verb (the laptop path). A double-claim is a race
with more than one grant. Then it checks the offline cases: an unreachable home
must fail closed, and a holder that sleeps through its TTL must lose to the
takeover and be unable to complete late.
"""

from __future__ import annotations

import argparse
import json
import shlex
import statistics
import subprocess
import sys
import threading
import time
import uuid

from gptme_coordination.remote import request


def _local_claim(home: str, cmd: str, key: str, agent: str) -> dict:
    started = time.monotonic()
    try:
        proc = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                home,
                f"{cmd} claim {shlex.quote(key)} {shlex.quote(agent)}",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        try:
            out = json.loads(proc.stdout)
            if not isinstance(out, dict):
                raise ValueError("response is not an object")
        except ValueError:
            out = {"ok": False, "unreachable": True, "error": proc.stderr.strip()}
    except (subprocess.TimeoutExpired, OSError) as exc:
        out = {"ok": False, "unreachable": True, "error": str(exc)}
    out["wall_ms"] = round((time.monotonic() - started) * 1000, 1)
    out["path"] = "local"
    return out


def _latency(samples: list[float]) -> dict | None:
    if len(samples) < 2:
        return {"n": len(samples), "max": max(samples)} if samples else None
    q = statistics.quantiles(samples, n=20)
    return {
        "n": len(samples),
        "p50": round(statistics.median(samples), 1),
        "p95": round(q[18], 1),
        "max": max(samples),
    }


def race(args: argparse.Namespace, run: str) -> dict:
    double, none, unreachable = 0, 0, 0
    remote_ms: list[float] = []
    for i in range(args.trials):
        key = f"agent-msg:reply:trial-{run}-{i}"
        results: list[dict] = []
        barrier = threading.Barrier(args.local + args.remote)

        def remote(n: int, key: str = key) -> None:
            barrier.wait()
            out = request(
                args.home,
                {"op": "claim", "key": key, "agent": f"bob-laptop{n}"},
                serve_command=args.serve_command,
            )
            out["path"] = "remote"
            results.append(out)

        def local(n: int, key: str = key) -> None:
            barrier.wait()
            results.append(
                _local_claim(args.home, args.home_local_command, key, f"bob-home{n}")
            )

        threads = [
            threading.Thread(target=remote, args=(n,)) for n in range(args.remote)
        ]
        threads += [
            threading.Thread(target=local, args=(n,)) for n in range(args.local)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        grants = [r for r in results if r.get("ok")]
        unreachable += sum(1 for r in results if r.get("unreachable"))
        double += len(grants) > 1
        none += len(grants) == 0
        remote_ms += [r["latency_ms"] for r in results if r["path"] == "remote"]
    return {
        "trials": args.trials,
        "contenders": {"home_local": args.local, "remote_ssh": args.remote},
        "double_claims": double,
        "no_winner": none,
        "unreachable_responses": unreachable,
        "remote_latency_ms": _latency(remote_ms),
    }


def offline_home(args: argparse.Namespace) -> dict:
    grants, elapsed = 0, []
    for i in range(args.offline_trials):
        out = request(
            args.dead_home,
            {"op": "claim", "key": f"agent-msg:reply:dead-{i}", "agent": "bob-laptop"},
            connect_timeout=args.connect_timeout,
            timeout=args.connect_timeout + 5,
        )
        grants += bool(out.get("ok"))
        assert out.get("unreachable"), out
        elapsed.append(out["latency_ms"])
    return {
        "dead_home": args.dead_home,
        "trials": args.offline_trials,
        "grants": grants,
        "fail_closed_ms": {"min": min(elapsed), "max": max(elapsed)},
    }


def sleeping_holder(args: argparse.Namespace, run: str) -> dict:
    key = f"agent-msg:reply:sleep-{run}"
    ttl_s = 6.0

    def call(agent: str, op: str = "claim", **extra: object) -> dict:
        payload = {"op": op, "key": key, "agent": agent, "ttl_minutes": ttl_s / 60}
        return request(
            args.home, {**payload, **extra}, serve_command=args.serve_command
        )

    laptop = call("bob-laptop")
    during = call("bob-workstation")
    time.sleep(ttl_s + 2)
    takeover = call("bob-workstation")
    late = call("bob-laptop", "complete", fence=laptop.get("fence"))
    done = call("bob-workstation", "complete", fence=takeover.get("fence"))
    return {
        "laptop_grant": [laptop["ok"], laptop.get("fence")],
        "workstation_during_lease": [during["ok"], during.get("reason")],
        "workstation_after_expiry": [takeover["ok"], takeover.get("fence")],
        "laptop_late_complete": [late["ok"], late.get("reason")],
        "workstation_complete": [done["ok"], done.get("status")],
    }


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--home", required=True)
    p.add_argument("--serve-command", required=True)
    p.add_argument("--home-local-command", required=True)
    p.add_argument("--trials", type=int, default=200)
    p.add_argument("--local", type=int, default=1)
    p.add_argument("--remote", type=int, default=1)
    p.add_argument("--dead-home", default="root@192.0.2.1")
    p.add_argument("--offline-trials", type=int, default=5)
    p.add_argument("--connect-timeout", type=float, default=3)
    args = p.parse_args()
    run = uuid.uuid4().hex[:8]
    report = {
        "run": run,
        "race": race(args, run),
        "offline_home": offline_home(args),
        "sleeping_holder": sleeping_holder(args, run),
    }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
