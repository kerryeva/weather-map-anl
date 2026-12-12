"""Bounded GFS range reads. No credentials or publication code."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import json
import re
import time

import requests

MAX_BLOCK = 12_000_000


def validate_cycle(cycle):
    if not re.fullmatch(r"\d{8}(00|06|12|18)", cycle):
        raise ValueError("请指定 YYYYMMDDHH，UTC 00/06/12/18")
    return datetime.strptime(cycle, "%Y%m%d%H")


def source_url(cycle, source):
    validate_cycle(cycle)
    if source not in ("anl", "f000"):
        raise ValueError(source)
    day, hour = cycle[:8], cycle[8:]
    return (
        f"https://noaa-gfs-bdp-pds.s3.amazonaws.com/gfs.{day}/{hour}/atmos/"
        f"gfs.t{hour}z.pgrb2.0p25.{source}"
    )


def ranges(index, cycle, size, wanted):
    # An IDX submessage can share its parent's offset. Slice at the next
    # distinct offset, never in the middle of a GRIB message.
    offsets = []
    selected = {}
    for line in index.splitlines():
        parts = line.split(":")
        if len(parts) < 6 or parts[2] != "d=" + cycle:
            raise ValueError(f"IDX 格式或时间不符: {line[:80]}")
        start = int(parts[1])
        if not 0 <= start < size or (offsets and start < offsets[-1]):
            raise ValueError("IDX 越界或顺序不符")
        if not offsets or start != offsets[-1]:
            offsets.append(start)
        selector = (parts[3], parts[4])
        if selector in wanted and parts[5] == "anl":
            if selector in selected:
                raise ValueError(f"IDX 重复字段: {selector}")
            selected[selector] = start
    if not offsets or offsets[0] != 0:
        raise ValueError("IDX 不完整")
    ends = dict(zip(offsets, offsets[1:] + [size]))
    groups = []
    for start in sorted(set(selected.values())):
        stop = ends[start]
        if stop - start > MAX_BLOCK:
            raise ValueError("单消息过大，检查 IDX")
        if groups and groups[-1][1] == start and stop - groups[-1][0] <= MAX_BLOCK:
            groups[-1][1] = stop
        else:
            groups.append([start, stop])
    return groups, {key: (pos, ends[pos]) for key, pos in selected.items()}


def check_range(response, start, stop, size, etag):
    expected = f"bytes {start}-{stop - 1}/{size}"
    if (
        response.status_code != 206
        or response.headers.get("Content-Range") != expected
        or response.headers.get("ETag") != etag
        or int(response.headers.get("Content-Length", -1)) != stop - start
    ):
        raise ValueError(f"拒绝非预期分段响应: {response.status_code}, 期望 {expected}")


def check_message(data):
    if (
        len(data) < 20
        or data[:4] != b"GRIB"
        or data[7] != 2
        or int.from_bytes(data[8:16], "big") != len(data)
        or data[-4:] != b"7777"
    ):
        raise ValueError("GRIB2 消息边界或长度不符")


def request(url, method="GET", *, block=None, size=None, etag=None):
    headers = {"Accept-Encoding": "identity"}
    if block:
        start, stop = block
        headers.update({"Range": f"bytes={start}-{stop - 1}", "If-Match": etag})
    for attempt in range(3):
        try:
            with requests.request(
                method, url, headers=headers, stream=True, timeout=(12, 35), allow_redirects=False
            ) as resp:
                resp.raise_for_status()
                if block:
                    check_range(resp, start, stop, size, etag)
                elif resp.status_code != 200:
                    raise ValueError("非预期 HTTP 状态")
                if method == "HEAD":
                    return resp.headers
                limit = stop - start if block else 2_000_000
                declared = int(resp.headers.get("Content-Length", -1))
                if (
                    not 0 < declared <= limit
                    or resp.headers.get("Content-Encoding", "identity") != "identity"
                ):
                    raise ValueError("无效的长度或编码")
                data = resp.content
                if len(data) != declared:
                    raise ValueError("响应长度不符")
                return data
        except requests.RequestException as exc:
            if attempt == 2 or (
                exc.response is not None
                and exc.response.status_code < 500
                and exc.response.status_code not in (408, 429)
            ):
                raise
            time.sleep(0.6 * (attempt + 1))


def fetch(cycle, source, wanted, cache: Path):
    url = source_url(cycle, source)
    head = request(url, "HEAD")
    size, tag = int(head["Content-Length"]), head["ETag"]
    idx = request(url + ".idx")
    groups, positions = ranges(idx.decode("ascii"), cycle, size, wanted)
    folder = cache / cycle / source / sha256(tag.encode()).hexdigest()[:16]
    folder.mkdir(parents=True, exist_ok=True)
    meta = {
        "url": url,
        "etag": tag,
        "size": size,
        "modified": head.get("Last-Modified"),
        "checkedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "index_sha256": sha256(idx).hexdigest(),
        "index_bytes": len(idx),
    }
    (folder / "source.json").write_text(json.dumps(meta, indent=2))
    (folder / "source.idx").write_bytes(idx)

    def download(block):
        start, stop = block
        target = folder / f"{start}-{stop}.grib2"
        checksum = target.with_suffix(".sha256")
        before = time.monotonic()
        cached = False
        if target.is_file() and checksum.is_file():
            data = target.read_bytes()
            cached = len(data) == stop - start and sha256(data).hexdigest() == checksum.read_text()
        if not cached:
            data = request(url, block=block, size=size, etag=tag)
        records = {}
        for key, (lo, hi) in positions.items():
            if start <= lo < stop:
                message = data[lo - start : hi - start]
                check_message(message)
                records[key] = (message, lo)
        digest = sha256(data).hexdigest()
        if not cached:
            target.write_bytes(data)
            checksum.write_text(digest)
        return records, {
            "start": start,
            "bytes": len(data),
            "cached": cached,
            "seconds": round(time.monotonic() - before, 3),
            "sha256": digest,
        }

    result = {}
    meta["blocks"] = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        for records, block in pool.map(download, groups):
            result.update(records)
            meta["blocks"].append(block)
    return result, meta


def replay(cycle, source, wanted, cache: Path):
    """Explicit offline replay only. Require a single unambiguous snapshot."""
    url = source_url(cycle, source)
    folders = list((cache / cycle / source).glob("*/source.json"))
    if len(folders) != 1:
        raise ValueError(f"{source} 缓存缺失或有多个版本")
    folder = folders[0].parent
    meta = json.loads(folders[0].read_text())
    idx = (folder / "source.idx").read_bytes()
    if meta["url"] != url or meta["index_sha256"] != sha256(idx).hexdigest():
        raise ValueError("源文件索引校验失败")
    _, positions = ranges(idx.decode("ascii"), cycle, meta["size"], wanted)
    records = {}
    meta["blocks"] = []
    for path in sorted(folder.glob("*.grib2")):
        start, stop = map(int, path.stem.split("-"))
        keys = [
            key
            for key, (lo, hi) in positions.items()
            if start <= lo < hi <= stop and key not in records
        ]
        if not keys:
            continue
        data = path.read_bytes()
        digest = sha256(data).hexdigest()
        if len(data) != stop - start or digest != path.with_suffix(".sha256").read_text():
            raise ValueError(f"本地文件校验失败: {path.name}")
        meta["blocks"].append(dict(start=start, bytes=len(data), cached=True, sha256=digest))
        for key in keys:
            lo, hi = positions[key]
            message = data[lo - start : hi - start]
            check_message(message)
            records[key] = message, lo
    return records, meta
