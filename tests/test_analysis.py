import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import analyze  # noqa: E402
import fields  # noqa: E402
import source  # noqa: E402

CYCLE = "2026121118"
KEY = ("TMP", "500 mb")
INDEX = """1:0:d=2026121118:TMP:500 mb:anl:
2:100:d=2026121118:RH:500 mb:anl:
3:200:d=2026121118:TMP:850 mb:anl:
"""


class SourceTests(unittest.TestCase):
    def test_selected_ranges(self):
        groups, pos = source.ranges(INDEX, CYCLE, 300, {KEY, ("RH", "500 mb")})
        self.assertEqual(groups, [[0, 200]])
        self.assertEqual(pos[KEY], (0, 100))
        self.assertEqual(
            source.ranges(INDEX.replace("2:100", "2:0"), CYCLE, 300, {KEY})[0], [[0, 200]]
        )

    def test_invalid_index(self):
        for idx in [
            INDEX.replace(CYCLE, "2026121112"),
            INDEX.replace("100:", "400:"),
            INDEX.replace("RH", "TMP"),
            INDEX.replace("1:0", "1:7"),
        ]:
            with self.assertRaises(ValueError):
                source.ranges(idx, CYCLE, 300, {KEY})

    def test_cycle(self):
        for value in ["2026121103", "2026023000", "../2026121118"]:
            with self.assertRaises(ValueError):
                source.validate_cycle(value)

    def test_range_guard(self):
        headers = {"Content-Range": "bytes 0-99/300", "Content-Length": "100", "ETag": "a"}

        def check(status=206, **overrides):
            response = SimpleNamespace(status_code=status, headers=headers | overrides)
            source.check_range(response, 0, 100, 300, "a")

        check()
        for args in [
            dict(status=200),
            {"Content-Length": "101"},
            {"Content-Range": "bytes 1-100/300"},
            dict(ETag="b"),
        ]:
            with self.assertRaises(ValueError):
                check(**args)

    def test_cache_integrity(self):
        data = b"GRIB\0\0\0\2" + (100).to_bytes(8, "big") + bytes(80) + b"7777"
        source.check_message(data)
        for broken in (data[:-1], data[:-1] + b"0", data + b"7777"):
            with self.assertRaises(ValueError):
                source.check_message(broken)
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            with patch.object(
                source,
                "request",
                side_effect=[{"Content-Length": "300", "ETag": "a"}, INDEX.encode(), data],
            ):
                source.fetch(CYCLE, "anl", {KEY}, cache)
            self.assertEqual(source.replay(CYCLE, "anl", {KEY}, cache)[0][KEY][0], data)
            next(cache.rglob("*.grib2")).write_bytes(data[:-1] + b"1")
            with self.assertRaises(ValueError):
                source.replay(CYCLE, "anl", {KEY}, cache)


class FieldTests(unittest.TestCase):
    def test_layout(self):
        raw = np.zeros((721, 1440))
        raw[0, 720] = 100500
        raw[-1, 0] = 99000
        grid = fields.normalize(raw, "PRMSL")
        self.assertEqual(grid[720, 0], 1005)
        self.assertEqual(grid[0, 720], 990)
        wind = np.frombuffer(analyze.wind_bytes(grid, -grid), "<f4").reshape(2, 361, 720)
        self.assertEqual(wind[0, 0, 0], 1005)
        self.assertEqual(wind[1, -1, 360], -990)
        raw[1, 2] = np.nan
        with self.assertRaises(ValueError):
            fields.normalize(raw, "TMP")

    def test_levels(self):
        keys = fields.expected(CYCLE, KEY)
        self.assertEqual((keys["validityTime"], keys["level"], keys["endStep"]), (1800, 500, 0))
        self.assertEqual(
            fields.expected(CYCLE, ("UGRD", "10 m above ground"))["uvRelativeToGrid"], 0
        )
        self.assertEqual(fields.normalize(np.full(721 * 1440, 273.15), "TMP")[0, 0], 0)

    def test_catalog(self):
        cfg = json.loads((ROOT / "catalog/core.json").read_text())
        self.assertEqual(len(analyze.plan(cfg, set(cfg["levels"]), True)), 34)
        self.assertEqual(
            {p["key"] for p in analyze.plan(cfg, {500}, False)},
            {"surface-pressure", "500-height", "500-temp", "500-wind"},
        )
        with self.assertRaises(ValueError):
            analyze.plan(cfg, {123}, True)
        cfg["products"].append(cfg["products"][0])
        with self.assertRaises(ValueError):
            analyze.plan(cfg, {500}, True)

    def test_failed_sources(self):
        def load(cycle, source_name, wanted, cache):
            if source_name == failed:
                raise ValueError("missing")
            return {key: (b"", 0) for key in wanted}, {}

        for failed in ("anl", "f000"):
            with (
                tempfile.TemporaryDirectory() as tmp,
                patch.object(analyze, "replay", side_effect=load),
                patch.object(analyze, "decode", return_value={}),
                patch.object(analyze, "render", return_value={}),
                patch.object(sys, "argv", ["test", CYCLE, "--offline", "--work", tmp]),
                contextlib.redirect_stderr(io.StringIO()),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(analyze.main(), int(failed == "anl"))
                report = json.loads(next(Path(tmp).rglob("manifest.json")).read_text())
                self.assertEqual(report["coreReady"], failed != "anl")
                if failed == "f000":
                    self.assertEqual(report["supplement"], "unavailable")
                else:
                    self.assertNotIn("f000", report["sources"])


class ReviewTests(unittest.TestCase):
    def test_wrapped_direction(self):
        from compare import metrics

        a, b = np.array([[359.0, 1.0, 0.0]]), np.array([[1.0, 359.0, 120.0]])
        r = metrics(a, b, directional=True, valid=np.array([[True, True, False]]))
        self.assertEqual((r["count"], r["bias"], r["mae"], r["maximum"]), (2, 0, 2, 2))

    def test_timeline(self):
        from timeline import index

        def make(cycle):
            valid = source.validate_cycle(cycle).strftime("%Y-%m-%dT%H:00Z")
            row = dict(
                key="surface-pressure",
                status="verified",
                file="pressure.pmtiles",
                source="anl",
                bytes=42,
                sha256="a",
            )
            return dict(
                schema=1,
                dataset="GFS ANL",
                coreReady=True,
                cycle=cycle,
                valid=valid,
                catalogSha256="abc",
                products=[row],
                supplement="ready", special="ready",
            )

        samples = [make(c) for c in ["2026121118", "2026120700", "2026120618", "2026121106"]]
        samples.append(dict(make("2026121200"), coreReady=False))
        samples.append(dict(make("2026121206"), supplement="unavailable"))
        result = index(samples)
        slots = result["slots"]
        self.assertEqual(len(slots), 120)
        self.assertEqual(slots[0]["cycle"], "2026111200")
        self.assertEqual(result["defaultCycle"], "2026121118")
        self.assertFalse(slots[-2]["available"])
        self.assertNotIn("products", slots[-2])
        self.assertEqual(sum(s["available"] for s in slots), 4)
        self.assertEqual(slots[-1]["supplement"], "ready")
        with self.assertRaises(ValueError):
            index(samples + [samples[0]])
        with self.assertRaises(ValueError):
            index([samples[-1]])


class ProcessTests(unittest.TestCase):
    def test_no_f000_substitution(self):
        metadata = dict(fields.expected(CYCLE, KEY), typeOfGeneratingProcess=2)
        with (
            patch.object(fields.ec, "codes_new_from_message", return_value=123),
            patch.object(fields.ec, "codes_get", side_effect=lambda _, k: metadata[k]),
            patch.object(fields.ec, "codes_release") as release,
        ):
            with self.assertRaisesRegex(ValueError, "typeOfGeneratingProcess"):
                fields.decode(b"", CYCLE, KEY, None, "anl")
            release.assert_called_once_with(123)


class SpecialTests(unittest.TestCase):
    def test_field_mapping(self):
        self.assertEqual(
            fields.expected(CYCLE, ("HGT", "0C isotherm"))["typeOfLevel"], "isothermZero"
        )
        self.assertEqual(
            fields.expected(CYCLE, ("HGT", "highest tropospheric freezing level"))["typeOfLevel"],
            "highestTroposphericFreezing",
        )
        self.assertEqual(fields.expected(CYCLE, ("PRES", "max wind"))["typeOfLevel"], "maxWind")
        self.assertEqual(fields.expected(CYCLE, ("TMP", "tropopause"))["typeOfLevel"], "tropopause")
        self.assertEqual(fields.expected(CYCLE, ("CAPE", "surface"))["typeOfLevel"], "surface")
        self.assertEqual(fields.normalize(np.full(721 * 1440, 19500), "PRES")[0, 0], 195)

    def test_optional_profile(self):
        catalog, digest = analyze.load_catalog(True)
        base, core_digest = analyze.load_catalog()
        self.assertNotEqual(digest, core_digest)
        rows = analyze.plan(catalog, set(catalog["levels"]), True)
        self.assertEqual(
            [r for r in rows if r["stage"] != "special"],
            analyze.plan(base, set(base["levels"]), True),
        )
        self.assertEqual(len(rows), 47)
        self.assertEqual(
            {r["key"] for r in rows if r["style"].get("coldFill")},
            {r["key"] for r in rows if r["id"] == "temp"},
        )
        self.assertEqual(len({k for r in rows if r["stage"] == "special" for k in r["inputs"]}), 14)

    def test_mismatched_anl_version_does_not_block_core(self):
        def load(cycle, source_name, wanted, cache):
            tag = "new" if ("CAPE", "surface") in wanted else "original"
            return {key: (b"", 0) for key in wanted}, {"etag": tag, "index_sha256": "same"}

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(analyze, "replay", side_effect=load),
            patch.object(analyze, "decode", return_value={}),
            patch.object(analyze, "render", return_value={}),
            patch.object(sys, "argv", ["test", CYCLE, "--offline", "--work", tmp, "--special"]),
            contextlib.redirect_stderr(io.StringIO()),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(analyze.main(), 0)
            report = json.loads(next(Path(tmp).rglob("manifest.json")).read_text())
            self.assertTrue(report["coreReady"])
            self.assertEqual(report["supplement"], "ready")
            self.assertEqual(report["special"], "unavailable")
            self.assertIn("版本", report["errors"]["special"])
            self.assertFalse(
                any(
                    p["stage"] == "special" and p["status"] == "verified"
                    for p in report["products"]
                )
            )


class TemperaturePackageTests(unittest.TestCase):
    def test_combined_temperature_package(self):
        """Exercise the actual renderer, MVT cleaner and PMTiles metadata on a latitude ramp."""
        from pmtiles.reader import Reader, MmapSource
        from importlib.util import find_spec

        catalog, _ = analyze.load_catalog()
        row = next(p for p in analyze.plan(catalog, {200}, False) if p["id"] == "temp")
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for low, layers in [(-90, {"weather", "weather_fill"}), (-65, {"weather"})]:
                field = np.linspace(low, -40, 721, dtype="<f4")[:, None]
                np.broadcast_to(field, (721, 1440)).tofile(folder / "ramp.f32")
                result = analyze.render(row, [{"unit": "°C", "path": "ramp.f32"}], folder, CYCLE, 1)
                with (folder / result["file"]).open("rb") as f:
                    meta = Reader(MmapSource(f)).metadata()
                    self.assertEqual({x["id"] for x in meta["vector_layers"]}, layers)
                if find_spec("mapbox_vector_tile"):
                    from check_cold import check

                    actual = check(folder / result["file"], row | result)
                    self.assertEqual(
                        set(actual["fillFragments"]), {-68, -72, -76, -80} if low == -90 else set()
                    )
