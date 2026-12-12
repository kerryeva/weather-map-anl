"""Cross-check a local run with ecCodes geographic lookup on its cached source messages."""

import argparse
import gzip
import json
from hashlib import sha256
from pathlib import Path

import eccodes as ec
import numpy as np

from source import replay

POINTS = [(40, 116.5), (32, 88), (0, 0), (-35, -60), (30, -180), (-20, 179.5), (55, -0.5)]


def verify(folder):
    report = json.loads((folder / "manifest.json").read_text())
    if not report["coreReady"]:
        raise ValueError("ANL 核心不完整")
    products = [p for p in report["products"] if p["status"] == "verified"]
    checks = {}
    for row in products:
        if sha256((folder / row["file"]).read_bytes()).hexdigest() != row["sha256"]:
            raise ValueError(row["file"])
        for name, key in zip(row["fields"], row["inputs"], strict=True):
            checks[name] = tuple(key)
    sampled = {}
    for source in {report["fields"][name]["source"] for name in checks}:
        wanted = {key for name, key in checks.items() if report["fields"][name]["source"] == source}
        data, _ = replay(report["cycle"], source, wanted, folder.parent / "cache")
        for name, key in checks.items():
            field = report["fields"][name]
            if field["source"] != source:
                continue
            message, _ = data[key]
            raw = (folder / field["path"]).read_bytes()
            if (
                sha256(raw).hexdigest() != field["f32_sha256"]
                or sha256(message).hexdigest() != field["sha256"]
            ):
                raise ValueError(name)
            grid = np.frombuffer(raw, "<f4").reshape(721, 1440)
            handle = ec.codes_new_from_message(message)
            try:
                values = []
                for lat, lon in POINTS:
                    (found,) = ec.codes_grib_find_nearest(handle, lat, lon % 360)
                    if found.distance > 0.001:
                        raise ValueError("抽样点不在源格点上")
                    expected = found.value
                    if field["units"] == "K":
                        expected -= 273.15
                    elif field["units"] == "Pa":
                        expected /= 100
                    actual = grid[int((lat + 90) * 4), int((lon + 180) * 4)]
                    np.testing.assert_equal(actual, np.float32(expected), err_msg=name)
                    values.append(actual)
                sampled[name] = values
            finally:
                ec.codes_release(handle)
    winds = 0
    for row in products:
        if row["style"]["kind"] != "wind":
            continue
        raw = gzip.decompress((folder / row["file"]).read_bytes())
        wind = np.frombuffer(raw, "<f4").reshape(2, 361, 720)
        for i, (lat, lon) in enumerate(POINTS):
            np.testing.assert_array_equal(
                wind[:, int((90 - lat) * 2), int((lon + 180) * 2)],
                [sampled[name][i] for name in row["fields"]],
            )
        winds += 1
    return dict(
        cycle=report["cycle"],
        productHashes=len(products),
        pointsLatLon=POINTS,
        sourceValues=len(sampled) * len(POINTS),
        windComponents=winds * 2 * len(POINTS),
        tiles=sum(p.get("verified_tiles", 0) for p in products),
        bytes=report["bytes"],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    result = verify(parser.parse_args().folder)
    print(json.dumps(result, indent=2))
