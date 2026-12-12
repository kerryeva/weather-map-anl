"""Bounded December 2026 ANL pilot. Only main schedules and dispatches can publish."""

import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cycle_runner as runner
from archive import MAX_STORE
from publish_cycle import CycleStore, connect

UTC = timezone.utc
FIRST = datetime(2026, 12, 12, 6, tzinfo=UTC)
START = FIRST + runner.DELAY
STOP = datetime(2026, 12, 15, 6, tzinfo=UTC)
PILOT = tuple((FIRST + i * runner.STEP).strftime("%Y%m%d%H") for i in range(12))
BASE = {
    "2026121106": "3b6f21d90fa6", "2026121112": "a4052b2b51db",
    "2026121118": "69f2bc5ba245", "2026121200": "aa388e8c1896",
}


def now():
    return datetime.now(UTC)


def due(at):
    return {stamp for i, stamp in enumerate(PILOT) if START + i * runner.STEP <= at}


def report(**data):
    line = json.dumps(data, sort_keys=True)
    print("Pilot", line, flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
            print("    " + line, file=out)


class PilotStore(CycleStore):
    def __init__(self, client, at, writable=False):
        super().__init__(client)
        self.at = at
        self.allowed = due(at)
        self.writable = writable
        self.gets = 0

    def read(self, key):
        self.gets += 1
        return super().read(key)

    def index(self):
        entries, etag = super().index()
        self.gets += 1
        if (not BASE.keys() <= entries.keys() <= (BASE.keys() | self.allowed)
                or any(not entries[c]["revision"].startswith(h) for c, h in BASE.items())
                or any(row["count"] != 47 for row in entries.values())):
            raise ValueError("unexpected pilot baseline or cycle")
        return entries, etag

    def put(self, key, body, **condition):
        if not self.writable or not START <= self.at <= now() < STOP:
            raise ValueError("pilot write window closed")
        if key != "index.json" and key.split("/")[1] not in self.allowed:
            raise ValueError("out-of-scope cycle")
        if self.size() + len(body) > MAX_STORE:
            raise ValueError("pilot storage budget")
        super().put(key, body, **condition)

    def commit(self, body, etag):
        before, current = self.index()
        after = json.loads(body)["cycles"]
        added = after.keys() - before.keys()
        if (not etag or current != etag or len(added) != 1 or not added <= self.allowed
                or any(after.get(c) != row for c, row in before.items())):
            raise ValueError("pilot index must only append one due cycle")
        super().commit(body, etag)

    def retire(self, key):
        raise ValueError("pilot never retires objects")


def inspect(client, at, full=False):
    store = PilotStore(client, at)
    entries, _ = store.index()
    if store.size() >= MAX_STORE:
        raise ValueError("pilot storage budget")
    if full:
        for stamp in sorted(entries):
            runner.verify_snapshot(store, stamp)
    missing = sorted(store.allowed - entries.keys())
    report(utc=at.isoformat(), latest=max(entries), cycles=len(entries), missing=missing,
           totalBytes=store.size(), puts=store.writes, gets=store.gets,
           checkedProducts=sum(row["count"] for row in entries.values()) if full else 0)
    return missing


def produce(client, at, generate, check=runner.probe, sleep=time.sleep):
    if not START <= at < STOP:
        raise ValueError("outside pilot")
    completed = 0
    waits = iter((120, 300))
    waiting = False
    while completed < 2:
        store = PilotStore(client, at, writable=True)
        result = runner.run_once(at, store, generate, check)
        report(utc=now().isoformat(), puts=store.writes, gets=store.gets, **result)
        if result["status"] == "current":
            break
        if result["status"] == "waiting":
            waiting = True
            # Once the newest cycle is safe, let the next recovery run
            # revisit old gaps without occupying a runner for seven minutes.
            if (not any(p["cycle"] == max(due(at)) for p in result["probes"])
                    and now() < STOP - timedelta(minutes=30)):
                break
            delay = next(waits, None)
            if delay is None or (STOP - now()).total_seconds() <= delay:
                break
            sleep(delay)
            continue
        waiting = False
        completed += 1
    missing = inspect(client, at, full=at >= START + 11 * runner.STEP)
    if missing:
        if waiting and now() < STOP - timedelta(minutes=30):
            report(status="pending", missing=missing)
            if max(due(at)) in missing and os.getenv("GITHUB_OUTPUT"):
                with open(os.environ["GITHUB_OUTPUT"], "a") as out:
                    print("waiting_latest=true", file=out)
            return False
        raise RuntimeError("due pilot cycles still missing")
    return True


def main(mode):
    at = now()
    if (os.getenv("GITHUB_REPOSITORY") != "kerryeva/weather-map-anl"
            or os.getenv("GITHUB_REF") != "refs/heads/main"
            or os.getenv("GITHUB_RUN_ATTEMPT") != "1"
            or (mode, os.getenv("GITHUB_EVENT_NAME")) not in
            {("inspect", "push"), ("publish", "schedule"), ("publish", "workflow_dispatch")}):
        raise ValueError("unexpected pilot event")
    if at >= STOP or (mode == "publish" and at < START):
        print("Outside pilot window. No connection.")
        return
    client = connect()
    # The boto client holds its own credentials. Never pass them to the renderer.
    for key in list(os.environ):
        if key.startswith("ANL_R2_"):
            del os.environ[key]
    if mode == "inspect":
        inspect(client, at, full=True)
        return
    with tempfile.TemporaryDirectory() as directory:
        confirmed = produce(client, at, lambda stamp: runner.build(stamp, Path(directory)))
    if confirmed and os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as out:
            print("confirmed=true", file=out)


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as exc:
        # Avoid URLs, connection details and credentials in public logs.
        reason = str(exc) if type(exc) in (ValueError, RuntimeError) else type(exc).__name__
        print("Pilot stopped", reason[:160])
        sys.exit(1)
