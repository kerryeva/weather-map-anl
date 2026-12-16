"""Build a local, read-only 120-cycle ANL time index from explicitly selected runs."""

import argparse
import json
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

from source import validate_cycle
from archive import SLOTS

STEP = timedelta(hours=6)


def index(reports):
    ready = {}
    catalog = None
    for report in reports:
        if report.get("dataset") != "GFS ANL" or report.get("schema") != 1:
            raise ValueError("资料类型或版本不兼容")
        if (not report["coreReady"] or report["supplement"] != "ready"
                or report.get("special") != "ready"
                or any(p["status"] != "verified" for p in report["products"])):
            continue
        stamp = validate_cycle(report["cycle"])
        if stamp.strftime("%Y-%m-%dT%H:00Z") != report["valid"]:
            raise ValueError("时次不匹配")
        if stamp in ready:
            raise ValueError("同一时次有多份成品，请明确选择其中一份")
        if catalog is not None and report["catalogSha256"] != catalog:
            raise ValueError("不可混用不同配置版本")
        catalog = report["catalogSha256"]
        rows = {
            p["key"]: dict(file=p["file"], source=p["source"], bytes=p["bytes"], sha256=p["sha256"])
            for p in report["products"]
            if p["status"] == "verified"
        }
        if not any(p["source"] == "anl" for p in rows.values()):
            raise ValueError("缺少主分析场")
        ready[stamp] = dict(
            supplement=report["supplement"],
            special=report.get("special", "disabled"),
            products=rows,
        )
    if not ready:
        raise ValueError("没有可用时次")
    ready = {stamp: ready[stamp] for stamp in sorted(ready)[-SLOTS:]}
    latest = max(ready)
    length = max(SLOTS, (latest - min(ready)) // STEP + 1)
    slots = []
    for i in reversed(range(length)):
        stamp = latest - i * STEP
        slots.append(
            dict(
                cycle=stamp.strftime("%Y%m%d%H"),
                valid=stamp.strftime("%Y-%m-%dT%H:00Z"),
                available=stamp in ready,
                **ready.get(stamp, {}),
            )
        )
    return dict(
        schema=1,
        dataset="GFS ANL",
        catalogSha256=catalog,
        defaultCycle=slots[-1]["cycle"],
        stepHours=6,
        slots=slots,
    )


def load(path):
    report = json.loads(path.read_text())
    if report["coreReady"]:
        for product in report["products"]:
            if product["status"] != "verified":
                continue
            file = path.parent / product["file"]
            if file.resolve().parent != path.parent.resolve() or not file.is_file():
                raise ValueError(f"产品路径无效 {product['key']}")
            if (
                file.stat().st_size != product["bytes"]
                or sha256(file.read_bytes()).hexdigest() != product["sha256"]
            ):
                raise ValueError(f"产品校验失败 {product['key']}")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifests", type=Path, nargs="+")
    args = parser.parse_args()
    print(json.dumps(index(map(load, args.manifests)), ensure_ascii=False, indent=2))
