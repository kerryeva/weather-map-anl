"""Run identical ANL products on one, two or four hosted runners."""

from pathlib import Path
from hashlib import sha256
import argparse
import json
import time
import os
from analyze import ROOT, load_catalog, plan, render, write_json
from source import fetch, replay, validate_cycle
from fields import decode

WORK = ROOT / "work"
COUNTS = (1, 2, 4)


def products():
    catalog, _ = load_catalog(True)
    return plan(catalog, set(catalog["levels"]), True)


def groups(items, count):
    if count not in COUNTS:
        raise ValueError(count)

    def cost(row):
        key = row["key"]
        return {
            "surface-cin": 15,
            "surface-cape": 9,
            "850-rh": 12,
            "700-rh": 8,
            "surface-rh": 7,
            "maxwind-height": 3,
            "tropopause-temp": 4,
        }.get(key, 0.15 if row["style"]["kind"] == "wind" else 1.2)

    bins = [[] for _ in range(count)]
    weights = [0.0] * count
    for row in sorted(items, key=cost, reverse=True):
        i = weights.index(min(weights))
        bins[i].append(row)
        weights[i] += cost(row)
    return bins


def prepare(cycle, offline=False):
    validate_cycle(cycle)
    start = time.time()
    items = products()
    for name in ("anl", "f000"):
        keys = {k for p in items if p["source"] == name for k in p["inputs"]}
        records, meta = (replay if offline else fetch)(cycle, name, keys, WORK / "cache")
        if set(records) != keys:
            raise ValueError(f"{name} missing {keys - set(records)}")
        print(name, len(records), sum(len(b) for b, _ in records.values()), "bytes", flush=True)
    print("source seconds", round(time.time() - start, 2))


def shard(cycle, count, part):
    start = time.time()
    pending = groups(products(), count)[part]
    out = WORK / f"run-{count}-{part}"
    out.mkdir(exist_ok=False, parents=True)
    inputs = {}
    for name in ("anl", "f000"):
        keys = {k for p in pending if p["source"] == name for k in p["inputs"]}
        if not keys:
            continue
        records, _ = replay(cycle, name, keys, WORK / "cache")
        for n, key in enumerate(sorted(keys)):
            path = out / f"{name}-{n}.f32"
            meta = decode(records[key][0], cycle, key, path, name)
            inputs[name, key] = dict(meta, path=path.name)
    rows = {}
    for p in pending:
        before = time.monotonic()
        stats = render(p, [inputs[p["source"], k] for k in p["inputs"]], out, cycle, 5)
        rows[p["key"]] = {k: stats[k] for k in ("sha256", "bytes", "file")}
        print(p["key"], round(time.monotonic() - before, 3), flush=True)
    reports = WORK / "reports"
    reports.mkdir(exist_ok=True)
    write_json(
        reports / f"{count}-{part}.json",
        dict(cycle=cycle, count=count, part=part, start=start, finish=time.time(), products=rows),
    )


def summary(cycle):
    lines = [
        "| Jobs | Products | Bytes | Render wall s | Summed worker s | SHA-256 |",
        "|---:|---:|---:|---:|---:|---|",
    ]
    base = None
    for count in COUNTS:
        rows = {}
        timings = []
        for part in range(count):
            r = json.loads((WORK / f"reports/{count}-{part}.json").read_text())
            if (r["count"], r["part"], r["cycle"]) != (count, part, cycle) or rows.keys() & r[
                "products"
            ].keys():
                raise ValueError("invalid shard")
            rows.update(r["products"])
            timings.append((r["start"], r["finish"]))
        if set(rows) != {p["key"] for p in products()} or (base is not None and base != rows):
            raise ValueError("inconsistent outputs")
        base = rows
        wall = max(b for a, b in timings) - min(a for a, b in timings)
        cpu = sum(b - a for a, b in timings)
        size = sum(p["bytes"] for p in rows.values())
        digest = sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()[:16]
        lines.append(f"| {count} | {len(rows)} | {size} | {wall:.2f} | {cpu:.2f} | {digest} |")
        if os.getenv("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                print(f"wall{count}={wall:.2f}", file=f)
    result = "\n".join(lines) + "\n"
    print(result)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "shard", "summary"])
    parser.add_argument("cycle")
    parser.add_argument("--count", type=int, choices=COUNTS, default=1)
    parser.add_argument("--part", type=int, default=0)
    parser.add_argument("--offline", action="store_true")
    a = parser.parse_args()
    if a.action == "prepare":
        prepare(a.cycle, a.offline)
    elif a.action == "shard":
        shard(a.cycle, a.count, a.part)
    else:
        summary(a.cycle)
