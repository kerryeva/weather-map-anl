"""Local-only ANL experiment. Each run gets its own directory; never overwrite another cycle."""

import argparse
import gzip
import json
import re
import subprocess
import sys
import tempfile
import time
from hashlib import sha256
from pathlib import Path

import numpy as np

from fields import decode
from source import fetch, replay, validate_cycle

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
GRID = dict(nx=1440, ny=721, lonMin=-180, latMin=-90, dx=0.25, dy=0.25)


def load_catalog(special=False):
    raw = (ROOT / "catalog/core.json").read_bytes()
    catalog = json.loads(raw)
    if special:
        extra = (ROOT / "catalog/special.json").read_bytes()
        addon = json.loads(extra)
        if (
            catalog["schema"] != addon["schema"]
            or catalog["styles"].keys() & addon["styles"].keys()
        ):
            raise ValueError("专项配置版本或样式冲突")
        catalog["styles"].update(addon["styles"])
        for product in addon["products"]:
            if product["source"] != "anl":
                raise ValueError("专项数据仅支持 ANL")
            catalog["products"].append(dict(product, special=True))
        raw += b"\0" + extra
    return catalog, sha256(raw).hexdigest()


def plan(catalog, levels, supplement):
    if not levels <= set(catalog["levels"]):
        raise ValueError("未配置的等压面")
    items = {}
    for definition in catalog["products"]:
        d = definition.copy()
        if not d.get("enabled", True) or (d["source"] == "f000" and not supplement):
            continue
        if d["source"] not in ("anl", "f000") or d["group"] not in catalog["groups"]:
            raise ValueError("非法来源或分类")
        style = catalog["styles"][d.get("style", d["id"])]
        if style["kind"] not in ("line", "fill", "wind"):
            raise ValueError("未知绘图类型")
        pressure = "{p}" in d["level"]
        for level in (
            d.get("levels", catalog["levels"]) if pressure else [d.get("scope", "surface")]
        ):
            if pressure and level not in levels:
                continue
            key = f"{level}-{d['id']}"
            if key in items or not re.fullmatch("[a-z0-9-]+", key):
                raise ValueError(f"产品标识冲突或无效: {key}")
            if style["kind"] == "wind" or d["id"] == "speed":
                if d["fields"] != ["UGRD", "VGRD"]:
                    raise ValueError("风场分量顺序应为 UGRD、VGRD")
            elif len(d["fields"]) != 1:
                raise ValueError("标量产品必须指定单一字段")
            inputs = [(f, d["level"].format(p=level)) for f in d["fields"]]
            items[key] = dict(
                key=key,
                group=d["group"],
                label=d["label"],
                level=level,
                source=d["source"],
                style=style,
                inputs=inputs,
                id=d["id"],
                stage="special" if d.get("special") else d["source"],
            )
    if not any(item["source"] == "anl" for item in items.values()):
        raise ValueError("未选择任何 ANL 核心产品")
    return list(items.values())


def wind_bytes(u, v):
    # Match the existing EWINS wind reader: 0.5 degrees, N -> S, first U then V.
    if any(a.shape != (721, 1440) or not np.isfinite(a).all() for a in (u, v)):
        raise ValueError("风场无效")
    return np.stack([a[::-2, ::2] for a in (u, v)]).astype("<f4").tobytes()


def run_json(args):
    result = subprocess.run(args, capture_output=True, text=True, timeout=480)
    if result.returncode:
        raise ValueError(result.stderr[-1400:] or f"渲染进程退出 {result.returncode}")
    return json.loads(result.stdout)


def render(item, inputs, out, cycle, zoom):
    key, style = item["key"], item["style"]
    if any(x["unit"] != style["unit"] for x in inputs):
        raise ValueError("输出单位与目录不符")
    paths = [out / x["path"] for x in inputs]
    metrics = {}
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        directory = Path(tmp)
        if style["kind"] == "wind" or item["id"] == "speed":
            u, v = [np.fromfile(p, "<f4").reshape(721, 1440) for p in paths]
        if style["kind"] == "wind":
            target = directory / (key + ".wind.f32.gz")
            raw = wind_bytes(u, v)
            target.write_bytes(gzip.compress(raw, mtime=0))
            if gzip.decompress(target.read_bytes()) != raw:
                raise ValueError("风场回读失败")
            metrics["windGrid"] = dict(nx=720, ny=361, step=0.5, order="N-S", components=["u", "v"])
        else:
            target = directory / (key + ".pmtiles")
            field = paths[0]
            if item["id"] == "speed":
                field = directory / "speed.f32"
                np.hypot(u, v).astype("<f4").tofile(field)
            config = directory / "render.json"
            config.write_text(
                json.dumps(
                    dict(
                        grid=GRID,
                        style=style,
                        field=str(field),
                        folder=tmp,
                        python=sys.executable,
                        maxzoom=zoom,
                    )
                )
            )
            metrics = run_json(["node", HERE / "render.mjs", config])
            packed = run_json(
                [
                    sys.executable,
                    HERE / "pack_one.py",
                    directory,
                    target,
                    str(zoom),
                    item["source"],
                    ",".join(metrics["layers"]),
                    cycle,
                ]
            )
            if packed["verified_tiles"] != metrics["tiles"]:
                raise ValueError("打包片数错误")
            metrics.update(packed, maxzoom=zoom)
        path = out / target.name
        target.replace(path)
    return dict(
        metrics,
        file=path.name,
        bytes=path.stat().st_size,
        sha256=sha256(path.read_bytes()).hexdigest(),
    )


def write_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cycle", help="YYYYMMDDHH UTC")
    parser.add_argument("--levels", type=int, nargs="+", default=[850, 500, 250])
    parser.add_argument("--maxzoom", type=int, choices=range(6), default=5)
    parser.add_argument("--no-f000", action="store_true")
    parser.add_argument("--special", action="store_true", help="在核心产品后独立生成专项产品")
    parser.add_argument("--offline", action="store_true", help="仅重放本机已校验的同一时次缓存")
    parser.add_argument("--work", type=Path, default=ROOT / "work")
    args = parser.parse_args()
    dt = validate_cycle(args.cycle)
    catalog, digest = load_catalog(args.special)
    items = plan(catalog, set(args.levels), not args.no_f000)
    work = args.work.resolve()
    work.mkdir(exist_ok=True, parents=True)
    out = Path(tempfile.mkdtemp(prefix=args.cycle + "-", dir=work))
    (out / "fields").mkdir()
    print(out, flush=True)
    report = dict(
        schema=1,
        cycle=args.cycle,
        valid=dt.strftime("%Y-%m-%dT%H:00Z"),
        dataset="GFS ANL",
        grid=GRID,
        terrainMask=False,
        localOnly=True,
        catalogSha256=digest,
        sources={},
        fields={},
        products=[],
        errors={},
    )
    report["supplement"] = "pending" if any(p["source"] == "f000" for p in items) else "disabled"
    report["special"] = "pending" if args.special else "disabled"
    loader = replay if args.offline else fetch
    for stage in ("anl", "f000", "special"):
        source = "anl" if stage == "special" else stage
        pending = [p for p in items if p["stage"] == stage]
        if not pending:
            continue
        before = time.monotonic()
        wanted = {key for item in pending for key in item["inputs"]}
        try:
            records, meta = loader(args.cycle, source, wanted, work / "cache")
            if stage == "special":
                core = report["sources"]["anl"]
                if any(meta.get(k) != core.get(k) for k in ("etag", "index_sha256")):
                    raise ValueError("ANL 源版本已变化，拒绝拼接不同版本")
            report["sources"][stage] = dict(
                meta, source=source, seconds=round(time.monotonic() - before, 3)
            )
        except Exception as exc:
            report["errors"][stage] = str(exc)
            records = {}
        available = {}
        for i, key in enumerate(sorted(wanted)):
            name = f"{stage}-{i:03}"
            path = out / "fields" / (name + ".f32")
            try:
                if key not in records:
                    raise ValueError(f"缺少 {key}")
                message, offset = records[key]
                info = decode(message, args.cycle, key, path, source)
                report["fields"][name] = dict(
                    info, source=source, offset=offset, path=str(path.relative_to(out))
                )
                available[key] = name
            except Exception as exc:
                report["errors"][name] = str(exc)
        for item in pending:
            start = time.monotonic()
            try:
                names = [available[key] for key in item["inputs"]]
                stats = render(
                    item, [report["fields"][n] for n in names], out, args.cycle, args.maxzoom
                )
                row = dict(item, fields=names, status="verified", **stats)
            except Exception as exc:
                report["errors"][item["key"]] = str(exc)
                row = dict(item, status="unavailable", error=str(exc))
            row["seconds"] = round(time.monotonic() - start, 3)
            print(
                row["key"],
                row["status"],
                row.get("bytes", row.get("error")),
                row["seconds"],
                flush=True,
            )
            report["products"].append(row)
        # Finalize ANL independently, before attempting any optional supplement.
        report["bytes"] = sum(row.get("bytes", 0) for row in report["products"])
        report["coreReady"] = all(
            row["status"] == "verified" for row in report["products"] if row["stage"] == "anl"
        )
        if stage != "anl":
            count = sum(
                r["status"] == "verified" for r in report["products"] if r["stage"] == stage
            )
            report["special" if stage == "special" else "supplement"] = (
                "ready" if count == len(pending) else ("partial" if count else "unavailable")
            )
        write_json(out / "manifest.json", report)
        if not report["coreReady"]:
            print(report["errors"], file=sys.stderr)
            return 1
    if report["errors"]:
        print("部分扩展产品不可用，已保留同一时次 ANL 核心。", report["errors"], file=sys.stderr)
    print("总成品字节", report["bytes"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
