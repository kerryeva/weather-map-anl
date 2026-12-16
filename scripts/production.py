"""Ongoing GFS ANL production runner: rolling 120-cycle archive under 9 GB guard."""

import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cycle_runner as runner
from archive import MAX_STORE, SLOTS, cleanup_expired
from publish_cycle import CycleStore, connect
from source import validate_cycle

UTC = timezone.utc
RECENT_GAP_WINDOW = timedelta(hours=48)


def now():
    return datetime.now(UTC)


def latest_due(at):
    utc = at.astimezone(UTC).replace(tzinfo=None)
    due = utc - runner.DELAY
    return due.replace(hour=due.hour // 6 * 6, minute=0, second=0, microsecond=0).strftime("%Y%m%d%H")


def report(**data):
    line = json.dumps(data, sort_keys=True)
    print("Production", line, flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
            print("    " + line, file=out)


class ProductionStore(CycleStore):
    def __init__(self, client):
        super().__init__(client)
        self.gets = 0

    def read(self, key):
        self.gets += 1
        return super().read(key)

    def index(self):
        entries, etag = super().index()
        self.gets += 1
        return entries, etag


def inspect(client, at, verify_latest=False):
    store = ProductionStore(client)
    entries, _ = store.index()
    if store.size() >= MAX_STORE:
        raise ValueError("production storage budget exceeded")
    checked = 0
    if verify_latest and entries:
        runner.verify_snapshot(store, max(entries))
        checked = entries[max(entries)]["count"]
    missing = list(runner.eligible(at, entries))
    report(
        utc=at.isoformat(),
        latest=max(entries) if entries else None,
        cycles=len(entries),
        slots=SLOTS,
        missing=missing,
        totalBytes=store.size(),
        maxStore=MAX_STORE,
        puts=store.writes,
        gets=store.gets,
        checkedProducts=checked,
    )
    return missing


def is_recent_gap(at, cycle):
    utc = at.astimezone(UTC).replace(tzinfo=None)
    return utc - validate_cycle(cycle) <= RECENT_GAP_WINDOW


def produce(client, at, generate, check=runner.probe, sleep=time.sleep):
    # 先回收上一轮可能中断遗留的过期文件，避免误触发 9 GB 警戒上限。
    reclaimed = cleanup_expired(ProductionStore(client))
    if reclaimed:
        report(utc=now().isoformat(), status="reclaimed", retired=reclaimed)
    target = latest_due(at)
    completed = 0
    waits = iter((120, 300))
    waiting = False
    while completed < 2:
        store = ProductionStore(client)
        result = runner.run_once(at, store, generate, check)
        retired = cleanup_expired(store) if result["status"] == "verified" else 0
        report(utc=now().isoformat(), puts=store.writes, gets=store.gets, retired=retired, **result)
        if result["status"] == "current":
            break
        if result["status"] == "waiting":
            waiting = True
            # 当最新应到时次已发布、只剩更早缺口在等源时，直接结束本轮，不占满 7 分钟 runner。
            if not any(p["cycle"] == target for p in result["probes"]):
                break
            delay = next(waits, None)
            if delay is None:
                break
            sleep(delay)
            continue
        waiting = False
        completed += 1
    missing = inspect(client, at)
    recent_missing = [c for c in missing if is_recent_gap(at, c)]
    if recent_missing:
        if waiting:
            report(status="pending", missing=recent_missing)
            if target in recent_missing and os.getenv("GITHUB_OUTPUT"):
                with open(os.environ["GITHUB_OUTPUT"], "a") as out:
                    print("waiting_latest=true", file=out)
            return False
        if completed >= 2:
            # 单轮上限 2 期，剩余缺口留给下一轮继续补齐，不判红。
            report(status="backfilling", missing=recent_missing)
            return False
        raise RuntimeError("due ANL cycles still missing")
    if missing:
        report(status="aged_gaps", missing=missing)
    return True


def main(mode):
    at = now()
    if (
        os.getenv("GITHUB_REPOSITORY") != "kerryeva/weather-map-anl"
        or os.getenv("GITHUB_REF") != "refs/heads/main"
        or os.getenv("GITHUB_RUN_ATTEMPT") != "1"
        or (mode, os.getenv("GITHUB_EVENT_NAME"))
        not in {("inspect", "push"), ("publish", "schedule"), ("publish", "workflow_dispatch")}
    ):
        raise ValueError("unexpected production event")
    client = connect()
    # 凭据只留在 boto 客户端内存，绝不暴露给渲染子进程。
    for key in list(os.environ):
        if key.startswith("ANL_R2_"):
            del os.environ[key]
    if mode == "inspect":
        inspect(client, at, verify_latest=True)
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
        reason = str(exc) if type(exc) in (ValueError, RuntimeError) else type(exc).__name__
        print("Production stopped", reason[:160])
        sys.exit(1)
