"""UTC selection and one-pass rehearsal using a local-only object store."""

import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import requests

import test_archive
import archive
import cycle_runner as runner

UTC = timezone.utc
NOW = datetime(2026, 12, 12, 3, 42, tzinfo=UTC)


def index(*cycles):
    return {
        c: dict(revision="a" * 64, count=47,
                valid=runner.validate_cycle(c).strftime("%Y-%m-%dT%H:00Z"))
        for c in cycles
    }


class SelectionTests(unittest.TestCase):
    def test_start_boundary_and_zone(self):
        before = NOW - timedelta(seconds=1)
        self.assertEqual(next(runner.eligible(before, {})), "2026121118")
        for hour in range(0, 24, 6):
            as_local = (NOW + timedelta(hours=hour)).astimezone(timezone(timedelta(hours=8)))
            self.assertEqual(next(runner.eligible(as_local, {})), f"20261212{hour:02}")
        with self.assertRaisesRegex(ValueError, "UTC offset"):
            list(runner.eligible(NOW.replace(tzinfo=None), {}))

    def test_missing_latest_does_not_prevent_backfill(self):
        entries = index("2026121106", "2026121118")
        check = Mock(side_effect=["waiting-f000", "ready"])
        cycle, attempts = runner.select_cycle(NOW, entries, check)
        self.assertEqual(cycle, "2026121112")
        self.assertEqual([p["cycle"] for p in attempts], ["2026121200", "2026121112"])
        self.assertEqual(runner.select_cycle(NOW, index("2026121200"), check), (None, []))
        self.assertEqual(check.call_count, 2)

    def test_bounded_search_and_invalid_index(self):
        entries = index("2026110100")
        self.assertEqual(len(list(runner.eligible(NOW, entries))), archive.SLOTS)
        self.assertEqual(len(list(runner.eligible(NOW + timedelta(hours=3), entries))), archive.SLOTS - 1)
        check = Mock(return_value="waiting-anl")
        self.assertIsNone(runner.select_cycle(NOW, entries, check)[0])
        self.assertEqual(check.call_count, 4)
        with self.assertRaisesRegex(ValueError, "future index"):
            runner.select_cycle(NOW, index("2026121212"), check)
        entries["2026110100"]["count"] = 43
        with self.assertRaisesRegex(ValueError, "invalid index"):
            runner.select_cycle(NOW, entries, check)

    def test_only_404_means_pending(self):
        headers = {"Content-Length": "1000", "ETag": "version"}
        for code in (404, 403, 429, 503):
            response = requests.Response()
            response.status_code = code
            error = requests.HTTPError(response=response)
            with patch.object(runner, "request", side_effect=[headers] * 3 + [error]):
                if code == 404:
                    self.assertEqual(runner.probe("2026121200"), "waiting-f000.idx")
                else:
                    with self.assertRaises(requests.HTTPError):
                        runner.probe("2026121200")
        with patch.object(runner, "request", return_value=headers) as mock:
            self.assertEqual(runner.probe("2026121200"), "ready")
            self.assertEqual(mock.call_count, 4)
        with patch.object(runner, "request", return_value={}):
            with self.assertRaisesRegex(ValueError, "source headers"):
                runner.probe("2026121200")


class PassTests(unittest.TestCase):
    fixture = test_archive.ArchiveTests.fixture

    def setUp(self):
        test_archive.ArchiveTests.setUp(self)
        self.now = self.clock.replace(tzinfo=UTC) + runner.DELAY
        self.stub = patch.object(runner, "verify", side_effect=self.checked)
        self.stub.start()
        self.addCleanup(self.stub.stop)

    def checked(self, folder):
        rows = archive.package(folder)
        return dict(cycle=rows["cycle"], productHashes=47, tiles=36, sourceValues=378,
                    windComponents=154, bytes=sum(p["bytes"] for p in rows["products"]))

    def generate(self, cycle):
        slot = (runner.validate_cycle(cycle) - self.clock) // runner.STEP
        self.fixture(slot)
        path = self.path / "manifest.json"
        report = json.loads(path.read_text())
        report.update(supplement="ready", special="ready", errors={})
        path.write_bytes(archive.encoded(report))
        return self.path

    def run_slot(self, i, check=lambda c: "ready"):
        return runner.run_once(self.now + i * runner.STEP, self.store, self.generate, check)

    def test_rollover_with_gap_and_no_duplicates(self):
        self.store.limit = 20000
        for i in range(archive.SLOTS + 1):
            if i == 3:
                continue
            report = self.run_slot(i)
            self.assertEqual(report["created"], 47)
            self.assertEqual(report["selected"], (self.clock + i * runner.STEP).strftime("%Y%m%d%H"))
        before = self.store.writes
        missing = self.run_slot(archive.SLOTS)
        self.assertEqual(missing["selected"], "2026120112")
        self.assertEqual(self.store.writes - before, 49)
        self.assertEqual(len(self.store.index()[0]), archive.SLOTS)
        self.assertEqual(archive.cleanup_expired(self.store), 48)
        self.assertEqual(self.run_slot(archive.SLOTS)["status"], "current")
        self.assertEqual(self.store.writes - before, 49)

    def test_wait_retry_and_budget(self):
        self.assertEqual(self.run_slot(0, lambda c: "waiting-f000")["status"], "waiting")
        self.assertEqual(self.store.writes, 0)
        self.store.limit = 1
        with self.assertRaisesRegex(ValueError, "budget"):
            self.run_slot(0)
        self.assertEqual(self.store.writes, 0)
        self.store.limit = 64
        self.assertEqual(self.run_slot(0)["created"], 47)
        self.assertEqual(self.run_slot(0)["status"], "current")
        self.assertEqual(self.store.writes, 49)

    def test_invalid_output_cannot_replace_a_good_index(self):
        self.run_slot(0)
        before = self.store.data.copy()
        with patch.object(runner, "verify", side_effect=ValueError("bad grid")):
            with self.assertRaisesRegex(ValueError, "bad grid"):
                self.run_slot(1)
        self.assertEqual(before, self.store.data)
        with self.assertRaisesRegex(ValueError, "mismatched"):
            runner.run_once(self.now+2*runner.STEP, self.store, lambda _: self.path, lambda _: "ready")
        self.assertEqual(before, self.store.data)

    def test_competing_index_update_rejects_stale_pass(self):
        self.run_slot(0)

        def concurrent(cycle):
            folder = self.generate(cycle)
            archive.publish(self.store, folder)
            return folder

        with self.assertRaisesRegex(ValueError, "index changed"):
            runner.run_once(self.now + runner.STEP, self.store, concurrent, lambda _: "ready")
        self.assertEqual(self.store.writes, 98)
        self.assertEqual(self.run_slot(1)["status"], "current")

    def test_interrupted_upload_resumes_without_rewriting_the_43_anl_files(self):
        cycle = self.clock.strftime("%Y%m%d%H")
        self.generate(cycle)
        archive.publish(self.store, self.path, with_surface=False)
        self.assertNotIn("index.json", self.store.data)
        self.assertEqual(self.run_slot(0)["created"], 4)
        self.assertEqual(self.store.writes, 49)
