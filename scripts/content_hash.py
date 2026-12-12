"""Audit actual vector tile payloads and wind components independently of gzip."""

import gzip
import hashlib
import json
import struct
import sys
import zlib
from pathlib import Path

from pmtiles.reader import MmapSource, all_tiles
from archive import package, filename, encoded, digest


def fingerprints(folder):
    data = package(folder)
    fields = json.loads((folder / "manifest.json").read_bytes())["fields"]
    grids = digest(encoded({k: f["f32_sha256"] for k, f in fields.items()}))
    results = {}
    for p in data["products"]:
        path = folder / filename(p)
        if p["kind"] == "wind":
            results[p["key"]] = digest(gzip.decompress(path.read_bytes()))
            continue
        tiles = {}
        with path.open("rb") as stream:
            for coords, blob in all_tiles(MmapSource(stream)):
                if coords in tiles:
                    raise ValueError("duplicate XYZ coordinate")
                tiles[coords] = hashlib.sha256(gzip.decompress(blob)).digest()
        if not tiles:
            raise ValueError("empty archive")
        hashed = hashlib.sha256()
        for coords, sha in sorted(tiles.items()):
            hashed.update(struct.pack(">III", *coords))
            hashed.update(sha)
        results[p["key"]] = hashed.hexdigest()
    return dict(cycle=data["cycle"], grids=grids, products=results)


if __name__ == "__main__":
    folder = Path(sys.argv[1])
    record = fingerprints(folder)
    print("Python zlib", zlib.ZLIB_RUNTIME_VERSION)
    print("Content fingerprint", digest(encoded(record)))
    print("Grid fingerprint", record["grids"])
    for key, value in sorted(record["products"].items()):
        print("Payload", key, value)
    if len(sys.argv) > 2:
        expected = json.loads(Path(sys.argv[2]).read_bytes())
        if expected != record:
            raise ValueError("payload differs from reference")
