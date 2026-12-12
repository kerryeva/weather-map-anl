"""Five-day index and immutable products. No storage credentials in this module."""

import json
from datetime import timedelta
from hashlib import sha256
from source import validate_cycle
from analyze import load_catalog, plan

MAX_FILE = 16_000_000
MAX_CYCLE = 240_000_000
MAX_STORE = 8_000_000_000
SLOTS = 20


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def digest(data):
    return sha256(data).hexdigest()


def window(entries, cycle):
    stamps = [validate_cycle(c) for c in entries] + [validate_cycle(cycle)]
    end = max(stamps)
    start = end - timedelta(hours=6 * (SLOTS - 1))
    if validate_cycle(cycle) < start:
        raise ValueError("expired cycle")
    return {c: entries[c] for c in sorted(entries) if validate_cycle(c) >= start}


def package(folder, with_surface=True):
    report = json.loads((folder / "manifest.json").read_text())
    cycle = report["cycle"]
    if (
        report["dataset"] != "GFS ANL"
        or not report["coreReady"]
        or report["valid"] != validate_cycle(cycle).strftime("%Y-%m-%dT%H:00Z")
    ):
        raise ValueError("invalid cycle")
    catalog, version = load_catalog(True)
    if report["catalogSha256"] != version:
        raise ValueError("configuration mismatch")
    expected = {p["key"]: p for p in plan(catalog, set(catalog["levels"]), True)}
    rows = {}
    for p in report["products"]:
        if p["status"] != "verified" or not with_surface and p["source"] == "f000":
            continue
        key = p["key"]
        item = expected[key]
        kind = item["style"]["kind"]
        file = key + (".wind.f32.gz" if kind == "wind" else ".pmtiles")
        path = folder / file
        if (
            key in rows
            or file != p["file"]
            or path.is_symlink()
            or p["source"] != item["source"]
            or p["style"] != item["style"]
            or (
                kind != "wind"
                and (p["maxzoom"] != 5 or not p["tiles"] or p["tiles"] != p["verified_tiles"])
            )
            or not 0 < p["bytes"] <= MAX_FILE
            or path.stat().st_size != p["bytes"]
            or digest(path.read_bytes()) != p["sha256"]
        ):
            raise ValueError("invalid product " + key)
        rows[key] = dict(
            key=key, kind=kind, source=p["source"], bytes=p["bytes"], sha256=p["sha256"]
        )
    if not all(p["key"] in rows for p in expected.values() if p["stage"] == "anl"):
        raise ValueError("missing core products")
    if sum(p["bytes"] for p in rows.values()) > MAX_CYCLE:
        raise ValueError("cycle budget exceeded")
    return dict(schema=1, cycle=cycle, valid=report["valid"], products=list(rows.values()))


def filename(p):
    return p["key"] + (".wind.f32.gz" if p["kind"] == "wind" else ".pmtiles")


def object_key(cycle, p):
    return f"runs/{cycle}/{p['sha256']}/{filename(p)}"


def publish(store, folder, with_surface=True):
    data = package(folder, with_surface)
    cycle = data["cycle"]
    index, etag = store.index()
    kept = window(index, cycle)
    previous = kept.get(cycle)
    if previous:
        old = store.read(f"runs/{cycle}/{previous['revision']}/manifest.json")
        if digest(old) != previous["revision"]:
            raise ValueError("bad previous digest")
        before = {p["key"]: p for p in json.loads(old)["products"]}
        # A late F000 can extend a cycle. Never replace already published fields here.
        for p in data["products"]:
            if before.setdefault(p["key"], p) != p:
                raise ValueError("conflicting product")
        data["products"] = list(before.values())
    data["products"].sort(key=lambda p: p["key"])
    body = encoded(data)
    revision = digest(body)
    if previous and previous["revision"] == revision:
        return 0
    pending = {}
    for p in data["products"]:
        key = object_key(cycle, p)
        if not store.matches(key, p["sha256"], p["bytes"]):
            pending[key] = p
    index_key = f"runs/{cycle}/{revision}/manifest.json"
    summary = dict(
        revision=revision,
        valid=data["valid"],
        count=len(data["products"]),
        bytes=sum(p["bytes"] for p in data["products"]),
    )
    kept[cycle] = summary
    document = encoded(dict(schema=1, latest=max(kept), cycles=kept))
    reserve = sum(p["bytes"] for p in pending.values()) + len(body) + len(document)
    if (
        summary["bytes"] > MAX_CYCLE
        or store.size() + reserve > MAX_STORE
        or len(pending) + 2 > store.remaining()
    ):
        raise ValueError("publication budget exceeded")
    for key, p in pending.items():
        blob = (folder / filename(p)).read_bytes()
        if digest(blob) != p["sha256"]:
            raise ValueError("file changed")
        store.create(key, blob)
    if not store.matches(index_key, revision, len(body)):
        store.create(index_key, body)
    if store.read(index_key) != body:
        raise ValueError("manifest readback failed")
    store.commit(document, etag)
    return len(pending)


def cleanup_expired(store):
    """Retire only validated run objects older than the published 20-slot window.

    The store is already scoped to this dataset. A gap in the last five days never
    makes an in-progress or interrupted upload eligible for deletion.
    """
    import re

    entries, etag = store.index()
    if not entries or not etag:
        raise ValueError("missing index")
    latest = max(entries)
    if entries != window(entries, latest):
        raise ValueError("index still references expired data")
    for cycle, summary in entries.items():
        if not re.fullmatch("[a-f0-9]{64}", summary.get("revision", "")) or validate_cycle(
            cycle
        ).strftime("%Y-%m-%dT%H:00Z") != summary.get("valid"):
            raise ValueError("invalid index")
    cutoff = validate_cycle(latest) - timedelta(hours=6 * (SLOTS - 1))
    catalog, _ = load_catalog(True)
    names = {
        filename(dict(key=p["key"], kind=p["style"]["kind"]))
        for p in plan(catalog, set(catalog["levels"]), True)
    }
    names.add("manifest.json")
    expired = []
    for key in store.keys():
        match = re.fullmatch(r"runs/([0-9]{10})/[a-f0-9]{64}/([a-z0-9.-]+)", key)
        if match and match[2] in names and validate_cycle(match[1]) < cutoff:
            expired.append(key)
    if not expired:
        return 0
    if len(expired) > 2000 or store.index()[1] != etag:
        raise ValueError("unsafe cleanup")
    for key in expired:
        store.retire(key)
    return len(expired)
