"""Inspect temperature MVT layers in finished PMTiles (requires preview dependencies)."""

import argparse
import gzip
import json
from pathlib import Path
from collections import Counter

from mapbox_vector_tile.Mapbox.vector_tile_pb2 import tile as VectorTile
from pmtiles.reader import MmapSource, Reader, all_tiles


def read_properties(layer, feature):
    result = {}
    for k, v in zip(feature.tags[::2], feature.tags[1::2], strict=True):
        value = layer.values[v]
        (field,) = value.ListFields()
        result[layer.keys[k]] = field[1]
    return result


def check(path, row):
    cold = row["style"].get("coldFill")
    palette = dict(zip(cold["breaks"], cold["colors"], strict=True)) if cold else {}
    layers = set()
    fills = Counter()
    lines = 0
    with path.open("rb") as stream:
        data = MmapSource(stream)
        expected = {v["id"] for v in Reader(data).metadata()["vector_layers"]}
        for _, raw in all_tiles(data):
            vt = VectorTile.FromString(gzip.decompress(raw))
            for layer in vt.layers:
                layers.add(layer.name)
                if layer.name == "weather":
                    for f in layer.features:
                        if (
                            f.type != 2
                            or read_properties(layer, f)["value"] % row["style"]["interval"]
                        ):
                            raise ValueError(f"{path.name} 等温线间隔或几何类型异常")
                        lines += 1
                elif layer.name == "weather_fill" and cold:
                    for f in layer.features:
                        props = read_properties(layer, f)
                        t = props["value"]
                        if t not in palette or props["color"] != palette[t] or f.type != 3:
                            raise ValueError(f"{path.name} 低温面属性异常 {props}")
                        fills[int(t)] += 1
                else:
                    raise ValueError(f"{path.name} 意外出现图层 {layer.name}")
    if not lines or expected != layers or set(row["layers"]) != layers:
        raise ValueError(f"{path.name} 图层元数据不一致")
    return dict(lineFragments=lines, fillFragments=dict(fills))


def inspect(folder):
    meta = json.loads((folder / "manifest.json").read_text())
    return {
        r["key"]: check(folder / r["file"], r)
        for r in meta["products"]
        if r["id"] in ("temp", "dewpoint") and r["status"] == "verified"
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    print(json.dumps(inspect(parser.parse_args().folder), indent=2))
