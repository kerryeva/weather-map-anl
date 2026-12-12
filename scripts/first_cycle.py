"""Publish only the independently checked trial to an empty ANL index. No retirement."""

import json
import sys
from pathlib import Path

from archive import digest, object_key, publish
from content_hash import fingerprints
from archive import encoded
from publish_cycle import CycleStore, connect

CYCLE = "2026121200"
CONTENT = "f787d28dbe11c225d850e5e5f87f27dad377d72e217b1f7fc8de74967e4f8dca"
REVISION = "aa388e8c1896190ee93fc29f268a02197eb23e072311d309a8aee608e51d909a"


def trial(folder):
    record = fingerprints(folder)
    if record["cycle"] != CYCLE or digest(encoded(record)) != CONTENT:
        raise ValueError("unverified trial content")
    from archive import package
    data = package(folder)
    data["products"].sort(key=lambda p: p["key"])
    if digest(encoded(data)) != REVISION:
        raise ValueError("packaging differs from verified probe")
    store = CycleStore(connect())
    entries, _ = store.index()
    if entries and (set(entries) != {CYCLE} or entries[CYCLE]["revision"] != REVISION):
        raise ValueError("not an empty destination")
    written = publish(store, folder)
    check = CycleStore(store.client)
    entries, _ = check.index()
    if set(entries) != {CYCLE} or entries[CYCLE]["revision"] != REVISION:
        raise ValueError("index verification failed")
    body = check.read(f"runs/{CYCLE}/{REVISION}/manifest.json")
    if digest(body) != REVISION:
        raise ValueError("manifest readback failed")
    products = json.loads(body)["products"]
    for p in products:
        if not check.matches(object_key(CYCLE, p), p["sha256"], p["bytes"]):
            raise ValueError("product not found")
    sample = next(row for row in products if row["key"] == "surface-pressure")
    res = check.client.get_object(
        **check.location(object_key(CYCLE, sample)), Range="bytes=0-126"
    )
    if (res["ResponseMetadata"]["HTTPStatusCode"] != 206
            or res["Body"].read() != (folder / "surface-pressure.pmtiles").read_bytes()[:127]):
        raise ValueError("range validation failed")
    print("Trial verified", CYCLE, len(products), "products", written, "new",
          store.writes, "writes", check.size(), "bucket bytes, HTTP 206")


if __name__ == "__main__":
    if sys.argv[2:] != ["--publish", CYCLE]:
        sys.exit("Missing explicit trial cycle")
    try:
        trial(Path(sys.argv[1]))
    except Exception as exc:
        print("Trial failed:", type(exc).__name__,
              str(exc) if type(exc) is ValueError else
              getattr(exc, "response", {}).get("Error", {}).get("Code", ""))
        sys.exit(1)
