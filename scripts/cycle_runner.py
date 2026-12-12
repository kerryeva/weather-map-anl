"""Select and verify one complete GFS analysis. CLI only writes local snapshots."""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from analyze import ROOT, load_catalog
from archive import (
    MAX_STORE, SLOTS, digest, object_key, package, publish, validate_index,
)
from replay_cycle import Snapshot
from source import request, source_url, validate_cycle
from verify import verify

STEP = timedelta(hours=6)
DELAY = timedelta(hours=3, minutes=42)
MAX_PROBES = 4
MIN_FREE = 2_000_000_000


def eligible(now, entries):
    """Newest first. Do not backfill before the first enrolled analysis."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("UTC offset required")
    utc = now.astimezone(timezone.utc).replace(tzinfo=None)
    if entries:
        validate_index(entries)
        if validate_cycle(max(entries)) > utc:
            raise ValueError("future index")
    due = utc - DELAY
    latest = due.replace(hour=due.hour // 6 * 6, minute=0, second=0, microsecond=0)
    first = validate_cycle(min(entries)) if entries else latest - STEP * (MAX_PROBES - 1)
    for i in range(SLOTS):
        dt = latest - STEP * i
        if dt < first or utc - dt >= SLOTS * STEP:
            break
        cycle = dt.strftime("%Y%m%d%H")
        if cycle not in entries:
            yield cycle


def probe(cycle):
    """Only a 404 means pending. Never treat an access failure as a missing cycle."""
    for source in ("anl", "f000"):
        url = source_url(cycle, source)
        for suffix in ("", ".idx"):
            try:
                headers = request(url + suffix, "HEAD")
            except requests.HTTPError as exc:
                if exc.response is not None and exc.response.status_code == 404:
                    return "waiting-" + source + suffix
                raise
            size = int(headers.get("Content-Length", 0))
            if size <= 0 or (suffix and size > 2_000_000) or (not suffix and not headers.get("ETag")):
                raise ValueError(f"invalid source headers: {cycle} {source}{suffix}")
    return "ready"


def select_cycle(now, entries, check=probe):
    attempts = []
    for cycle in eligible(now, entries):
        state = check(cycle)
        attempts.append(dict(cycle=cycle, state=state))
        if state != "ready" and not state.startswith("waiting-"):
            raise ValueError("unrecognized source state")
        if state == "ready":
            return cycle, attempts
        if len(attempts) == MAX_PROBES:
            break
    return None, attempts


def build(cycle, work):
    if shutil.disk_usage(work).free < MIN_FREE:
        raise ValueError("insufficient free disk space")
    catalog, _ = load_catalog(True)
    command = [sys.executable, "-u", str(ROOT / "scripts/analyze.py"), cycle,
               "--work", str(work), "--special", "--levels", *map(str, catalog["levels"])]
    with tempfile.NamedTemporaryFile(dir=work, mode="w+", prefix=cycle+"-", suffix=".log",
                                     delete=False) as log:
        print("Build log", log.name, flush=True)
        result = subprocess.run(command, stdout=log, timeout=900, check=False)
        log.seek(0)
        folder = Path(log.readline().strip()).resolve()
        if result.returncode:
            raise RuntimeError(f"analysis generation failed for {cycle}")
    if folder.parent != work.resolve() or not folder.name.startswith(cycle+"-"):
        raise ValueError("unexpected build directory")
    return folder


def check_folder(folder, cycle):
    meta = json.loads((folder / "manifest.json").read_bytes())
    if (meta["cycle"] != cycle or meta.get("errors") or meta.get("supplement") != "ready"
            or meta.get("special") != "ready"):
        raise ValueError("incomplete or mismatched analysis")
    data = package(folder)
    checked = verify(folder)
    if (checked["cycle"] != cycle or checked["productHashes"] != len(data["products"])
            or checked["bytes"] != sum(p["bytes"] for p in data["products"])):
        raise ValueError("inconsistent analysis verification")
    blocks = [b for source in meta.get("sources", {}).values() for b in source["blocks"]]
    checked.update(sourceBlocks=len(blocks), cachedBlocks=sum(b["cached"] for b in blocks),
                   downloadedBytes=sum(b["bytes"] for b in blocks if not b["cached"]))
    return checked


def verify_snapshot(store, cycle):
    entries, _ = store.index()
    validate_index(entries)
    selected = entries[cycle]
    revision = selected["revision"]
    body = store.read(f"runs/{cycle}/{revision}/manifest.json")
    manifest = json.loads(body)
    rows = manifest["products"]
    if (digest(body) != revision or manifest["cycle"] != cycle
            or manifest["valid"] != selected["valid"] or len(rows) != selected["count"]
            or len({p["key"] for p in rows}) != len(rows)
            or sum(p["bytes"] for p in rows) != selected["bytes"]):
        raise ValueError("snapshot manifest mismatch")
    for row in rows:
        if not store.matches(object_key(cycle, row), row["sha256"], row["bytes"]):
            raise ValueError("snapshot product missing")
    return revision


def run_once(now, store, generate, check=probe):
    """One bounded pass. Never delete data or expose an incomplete cycle."""
    entries, etag = store.index()
    cycle, attempts = select_cycle(now, entries, check)
    if cycle is None:
        return dict(status="waiting" if attempts else "current", probes=attempts)
    if store.size() >= MAX_STORE or store.remaining() < 2:
        raise ValueError("publication budget exhausted")
    selected_at = time.monotonic()
    folder = generate(cycle)
    generated = time.monotonic()
    checked = check_folder(folder, cycle)
    verified = time.monotonic()
    if store.index()[1] != etag:
        raise ValueError("index changed during generation")
    created = publish(store, folder)
    revision = verify_snapshot(store, cycle)
    return dict(status="verified", selected=cycle, probes=attempts,
                generationSeconds=round(generated-selected_at, 2),
                verificationSeconds=round(verified-generated, 2),
                snapshotSeconds=round(time.monotonic()-verified, 2),
                products=checked["productHashes"], created=created,
                sourceBlocks=checked["sourceBlocks"], cachedBlocks=checked["cachedBlocks"],
                downloadedBytes=checked["downloadedBytes"],
                sourceValues=checked["sourceValues"], tiles=checked["tiles"],
                windComponents=checked["windComponents"], productBytes=checked["bytes"],
                totalBytes=store.size(), revision=revision)


def rehearse(now, work, replay=None):
    started = time.monotonic()
    work.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(dir=work, prefix="rehearsal-"))
    store = Snapshot(root)
    # A replay takes UTC from the verified folder. It never contacts NOAA.
    if replay:
        stamp = json.loads((replay / "manifest.json").read_bytes())["cycle"]
        now = validate_cycle(stamp).replace(tzinfo=timezone.utc) + DELAY
    report = run_once(now, store, lambda cycle: replay or build(cycle, work),
                      (lambda c: "ready") if replay else probe)
    if report["status"] != "verified":
        raise RuntimeError(f"no complete source pair found: {report['probes']}")
    cycle = report["selected"]
    if (report["created"] != report["products"] or report["totalBytes"] > MAX_STORE
            or cycle in eligible(now, store.index()[0])):
        raise ValueError("invalid dry run result")
    # Replay at this slot's own due time, excluding newer, still-pending sources.
    def unexpected(*args):
        raise ValueError("attempted duplicate generation")

    due = validate_cycle(cycle).replace(tzinfo=timezone.utc) + DELAY
    if (run_once(due, store, unexpected, unexpected)["status"] != "current"
            or store.size() != report["totalBytes"]):
        raise ValueError("non-idempotent snapshot")
    if replay:
        report.pop("generationSeconds")
    report.update(mode="replay" if replay else "dry-run", repeatCreated=0,
                  elapsedSeconds=round(time.monotonic()-started, 2))
    (root / "report.json").write_text(json.dumps(report, indent=2)+"\n")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", type=Path, help="use a locally verified build with GRIB cache")
    parser.add_argument("--work", type=Path, default=ROOT / "work")
    args = parser.parse_args()
    print("Rehearsal", json.dumps(rehearse(datetime.now(timezone.utc), args.work, args.replay)))
