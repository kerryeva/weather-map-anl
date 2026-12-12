"""Compare same-cycle ANL and F000 core fields on the normalized EWINS grid."""

import argparse
import json
from pathlib import Path

import numpy as np

from analyze import ROOT, plan, write_json
from fields import decode
from source import fetch, replay, validate_cycle


def metrics(a, b, *, directional=False, valid=None):
    delta = b.astype(np.float64) - a.astype(np.float64)
    if directional:
        delta = (delta + 180) % 360 - 180
    if valid is None:
        valid = np.ones(delta.shape, dtype=bool)
    if not valid.any():
        return dict(count=0)
    diff = delta[valid]
    absolute = np.abs(diff)
    peak = np.argmax(np.where(valid, np.abs(delta), -1))
    y, x = np.unravel_index(peak, delta.shape)
    p95, p99 = np.percentile(absolute, [95, 99])
    return dict(
        count=diff.size,
        equalFraction=float(np.mean(diff == 0)),
        bias=float(diff.mean()),
        mae=float(absolute.mean()),
        rmse=float(np.sqrt(np.mean(diff**2))),
        p95=float(p95),
        p99=float(p99),
        maximum=float(absolute.max()),
        maxLatLon=[float(y * 0.25 - 90), float(x * 0.25 - 180)] if absolute.max() else None,
    )


def compare(cycle, work, offline):
    validate_cycle(cycle)
    catalog = json.loads((ROOT / "catalog/core.json").read_text())
    products = plan(catalog, set(catalog["levels"]), True)
    core = {k for p in products if p["source"] == "anl" for k in p["inputs"]}
    supplement = {k for p in products if p["source"] == "f000" for k in p["inputs"]}
    folder = work / "comparison" / cycle
    folder.mkdir(parents=True, exist_ok=True)
    result = dict(
        cycle=cycle,
        difference="F000 minus ANL, normalized Float32",
        minWindForDirection=0.5,
        sources={},
        fields={},
        comparisons=[],
    )
    files = {}
    loader = replay if offline else fetch
    for name, wanted in [("anl", core), ("f000", core | supplement)]:
        records, meta = loader(cycle, name, wanted, work / "cache")
        result["sources"][name] = meta
        for i, key in enumerate(sorted(wanted)):
            fname = f"{name}-{i:03}.f32"
            if key not in records:
                raise ValueError(f"{cycle} {name} 缺少 {key}")
            data, offset = records[key]
            field = decode(data, cycle, key, folder / fname, name)
            result["fields"][fname] = dict(field, offset=offset, selector=key, source=name)
            files[name, key] = folder / fname

    def pair(key):
        return [
            np.memmap(files[source, key], mode="r", dtype="<f4", shape=(721, 1440))
            for source in ("anl", "f000")
        ]

    def add(key, unit, values, **kwargs):
        result["comparisons"].append(
            dict(field=key[0], level=key[1], unit=unit, **metrics(*values, **kwargs))
        )

    for key in sorted(core):
        add(key, result["fields"][files["anl", key].name]["unit"], pair(key))
        if key[0] == "UGRD":
            vectors = list(zip(pair(key), pair(("VGRD", key[1]))))
            speeds = [np.hypot(u.astype(float), v.astype(float)) for u, v in vectors]
            add(("speed", key[1]), "m/s", speeds)
            direction = [
                np.degrees(np.arctan2(-u.astype(float), -v.astype(float))) for u, v in vectors
            ]
            add(
                ("direction", key[1]),
                "°",
                direction,
                directional=True,
                valid=np.minimum(*speeds) >= result["minWindForDirection"],
            )
    write_json(folder / "comparison.json", result)
    print(cycle, len(result["comparisons"]), "项对比完成", folder / "comparison.json", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cycles", nargs="+")
    parser.add_argument("--work", type=Path, default=ROOT / "work")
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    for cycle in args.cycles:
        compare(cycle, args.work, args.offline)
