"""Offline publication tests use small fixtures, never an external bucket."""

import json
import sys
import unittest
import tempfile
from pathlib import Path
from datetime import datetime, timedelta
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import archive  # noqa: E402
from benchmark import groups, products  # noqa: E402


class MemoryStore:
    def __init__(self):
        self.data = {}
        self.writes = 0
        self.limit = 10000
        self.fail = False

    def size(self):
        return sum(map(len, self.data.values()))

    def remaining(self):
        return self.limit - self.writes

    def keys(self):
        return list(self.data)

    def read(self, key):
        return self.data[key]

    def retire(self, key):
        del self.data[key]

    def matches(self, key, sha, length):
        return (
            key in self.data
            and len(self.data[key]) == length
            and archive.digest(self.data[key]) == sha
        )

    def create(self, key, body):
        if key in self.data:
            raise ValueError("collision")
        self.data[key] = body
        self.writes += 1

    def index(self):
        if "index.json" not in self.data:
            return {}, None
        raw = self.data["index.json"]
        return json.loads(raw)["cycles"], archive.digest(raw)

    def commit(self, body, etag):
        if self.fail or self.index()[1] != etag:
            raise ValueError("lost lease")
        self.data["index.json"] = body
        self.writes += 1


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.clock = datetime(2026, 11, 30, 18)
        self.fixture(0)

    def fixture(self, slot):
        dt = self.clock + timedelta(hours=slot * 6)
        catalog, version = archive.load_catalog(True)
        data = dict(
            dataset="GFS ANL",
            coreReady=True,
            cycle=dt.strftime("%Y%m%d%H"),
            valid=dt.strftime("%Y-%m-%dT%H:00Z"),
            catalogSha256=version,
            products=[],
        )
        for row in archive.plan(catalog, set(catalog["levels"]), True):
            raw = (data["cycle"] + row["key"]).encode()
            f = archive.filename(dict(key=row["key"], kind=row["style"]["kind"]))
            (self.path / f).write_bytes(raw)
            data["products"].append(
                dict(
                    row,
                    file=f,
                    sha256=archive.digest(raw),
                    bytes=len(raw),
                    tiles=1,
                    verified_tiles=1,
                    maxzoom=5,
                    status="verified",
                )
            )
        (self.path / "manifest.json").write_bytes(archive.encoded(data))
        return data["cycle"]

    def test_rollover_and_missing_cycle(self):
        s = self.store
        s.data["weather-v1/ifs/full/keep"] = b"protected"
        s.data["runs/2025010100/" + 64 * "a" + "/unrelated.pmtiles"] = b"protected"
        for i in range(archive.SLOTS + 1):
            if i == 10:
                continue
            cycle = self.fixture(i)
            self.assertEqual(47, archive.publish(s, self.path))
        entries, _ = s.index()
        self.assertEqual(len(entries), archive.SLOTS)
        self.assertIn("2026113018", entries)
        self.assertEqual(0, archive.cleanup_expired(s))
        before = s.data["index.json"]
        cycle = self.fixture(archive.SLOTS + 1)
        self.assertEqual(43, archive.publish(s, self.path, False))
        self.assertEqual(before, s.data["index.json"])
        s.fail = True
        with self.assertRaisesRegex(ValueError, "lost lease"):
            archive.publish(s, self.path)
        self.assertEqual(before, s.data["index.json"])
        self.assertEqual(0, archive.cleanup_expired(s))
        s.fail = False
        self.assertEqual(0, archive.publish(s, self.path))
        entries, _ = s.index()
        self.assertEqual(len(entries), archive.SLOTS)
        self.assertEqual(max(entries), cycle)
        self.assertNotIn("2026113018", entries)
        self.assertEqual(48, archive.cleanup_expired(s))
        self.assertEqual(0, archive.cleanup_expired(s))
        self.assertEqual(list(s.data.values()).count(b"protected"), 2)
        self.fixture(0)
        with self.assertRaisesRegex(ValueError, "expired"):
            archive.publish(s, self.path)

    def test_unavailable_f000_or_special_never_replaces_a_cycle(self):
        s = self.store
        archive.publish(s, self.path)
        before = s.data.copy()
        for name in ("surface-wind", "tropopause-temp"):
            self.fixture(1)
            path = self.path / "manifest.json"
            report = json.loads(path.read_text())
            next(p for p in report["products"] if p["key"] == name)["status"] = "unavailable"
            path.write_bytes(archive.encoded(report))
            with self.assertRaisesRegex(ValueError, "incomplete cycle"):
                archive.publish(s, self.path)
            self.assertEqual(before, s.data)

    def test_nine_gb_limit_includes_files_pending_retirement(self):
        self.assertEqual(archive.MAX_STORE, 9_000_000_000)
        with patch.object(self.store, "size", return_value=8_999_999_999):
            with self.assertRaisesRegex(ValueError, "budget"):
                archive.publish(self.store, self.path)
            self.assertEqual(0, self.store.writes)

    def test_partial_and_duplicate(self):
        s = self.store
        self.assertEqual(43, archive.publish(s, self.path, False))
        self.assertEqual(4, archive.publish(s, self.path))
        writes = s.writes
        self.assertEqual(0, archive.publish(s, self.path, False))
        self.assertEqual(0, archive.publish(s, self.path))
        self.assertEqual(writes, s.writes)

    def test_interruption_and_resume(self):
        s = self.store
        s.fail = True
        with self.assertRaisesRegex(ValueError, "lost lease"):
            archive.publish(s, self.path)
        self.assertNotIn("index.json", s.data)
        s.fail = False
        self.assertEqual(0, archive.publish(s, self.path))
        self.assertEqual(49, s.writes)

    def test_budgets_and_corruption_before_write(self):
        s = self.store
        s.limit = 1
        with self.assertRaisesRegex(ValueError, "budget"):
            archive.publish(s, self.path)
        s.limit = 200
        with patch.object(archive, "MAX_STORE", 10):
            with self.assertRaisesRegex(ValueError, "budget"):
                archive.publish(s, self.path)
        (self.path / "surface-pressure.pmtiles").write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "invalid product"):
            archive.publish(s, self.path)
        self.assertEqual(0, s.writes)

    def test_shards(self):
        all_rows = products()
        for count in (1, 2, 4):
            result = groups(all_rows, count)
            self.assertEqual(count, len(result))
            self.assertCountEqual(
                [p["key"] for group in result for p in group], [p["key"] for p in all_rows]
            )
