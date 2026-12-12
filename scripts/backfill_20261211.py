"""One-time validation of three earlier cycles, preserving the pinned latest cycle."""

import json
import sys
from pathlib import Path

from archive import MAX_STORE, digest, encoded, object_key, package, publish
from first_cycle import CYCLE, REVISION
from publish_cycle import CycleStore, connect

# Raw GFS inputs independently decoded on the local system, newest first.
GRIDS = {
    "2026121118": "be58eece7247021da59def380f08117c07033c43c87775a2bfc945abe7ceb360",
    "2026121112": "173ef40d984c9b78e01d3a85b0a5379cce5800c33f0855e65e6d46d11a590e60",
    "2026121106": "33f13d3319a094df5b85c9d9c1fffbbe42553d2d3bc1177f2b7115d7c52044c7",
}


def preflight(folders):
    revisions = {CYCLE: REVISION}
    reserve = 0
    for stamp, folder in zip(GRIDS, folders, strict=True):
        report = json.loads((folder / "manifest.json").read_bytes())
        data = package(folder)
        grids = digest(encoded({k: f["f32_sha256"] for k, f in report["fields"].items()}))
        if (data["cycle"] != stamp or len(data["products"]) != 47
                or report["special"] != "ready" or report["supplement"] != "ready"
                or report["errors"] or grids != GRIDS[stamp]):
            raise ValueError("wrong cycle or source fields")
        data["products"].sort(key=lambda p: p["key"])
        revisions[stamp] = digest(encoded(data))
        reserve += sum(p["bytes"] for p in data["products"]) + len(encoded(data)) + 4096
        print("Ready", stamp, grids[:12], revisions[stamp][:12])
    return revisions, reserve


def verify_index(store, revisions, required):
    index, _ = store.index()
    if not set(required) <= set(index) <= set(revisions) or max(index) != CYCLE:
        raise ValueError("unexpected destination")
    for cycle, row in index.items():
        if row["revision"] != revisions[cycle]:
            raise ValueError("conflicting version")
    return index


def verify_payload(store, stamp, revision):
    raw = store.read(f"runs/{stamp}/{revision}/manifest.json")
    if digest(raw) != revision:
        raise ValueError("manifest checksum")
    manifest = json.loads(raw)
    products = manifest["products"]
    if manifest["cycle"] != stamp or len({p["key"] for p in products}) != 47:
        raise ValueError("manifest mismatch")
    for p in products:
        key = object_key(stamp, p)
        if not store.matches(key, p["sha256"], p["bytes"]):
            raise ValueError("missing product")
        if p["key"] == "surface-pressure":
            result = store.client.get_object(**store.location(key), Range="bytes=0-126")
            if (result["ResponseMetadata"]["HTTPStatusCode"] != 206
                    or result["Body"].read() != store.read(key)[:127]):
                raise ValueError("range read")
    print("Readback", stamp, len(products), "products", sum(p["bytes"] for p in products), "bytes HTTP 206")


def backfill(folders):
    revisions, reserve = preflight(folders)
    client = connect()
    initial = CycleStore(client)
    required = set(verify_index(initial, revisions, {CYCLE}))
    if initial.size() + reserve > MAX_STORE:
        raise ValueError("insufficient headroom")
    verify_payload(initial, CYCLE, REVISION)
    writes = 0
    for stamp, folder in zip(GRIDS, folders, strict=True):
        store = CycleStore(client)
        verify_index(store, revisions, required)
        created = publish(store, folder)
        writes += store.writes
        required.add(stamp)
        verify_index(CycleStore(client), revisions, required)
        print("Published", stamp, created, "new products", store.writes, "writes")
    final = CycleStore(connect())
    verify_index(final, revisions, revisions)
    for stamp, revision in revisions.items():
        verify_payload(final, stamp, revision)
    print("Verified", len(revisions), "cycles latest", CYCLE, "writes", writes,
          "initial", initial.size(), "final", final.size(), "delta", final.size()-initial.size())


if __name__ == "__main__":
    if len(sys.argv) != 5 or sys.argv[1] != "--backfill-20261211":
        sys.exit("requires the explicit trial flag and the three ordered folders")
    try:
        backfill(list(map(Path, sys.argv[2:])))
    except Exception as exc:
        print("Stopped", type(exc).__name__, getattr(exc, "response", {}).get("Error", {}).get("Code", ""))
        sys.exit(1)
