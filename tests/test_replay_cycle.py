"""A replay has the deployed directory layout but no remote writes."""

import json
import test_archive
import unittest
from unittest.mock import patch

from archive import digest
from publish_cycle import PREFIX
from replay_cycle import snapshot


class ReplayTests(unittest.TestCase):
    fixture = test_archive.ArchiveTests.fixture

    def test_offline_snapshot_uses_complete_immutable_manifest(self):
        test_archive.ArchiveTests.setUp(self)
        with patch("publish_cycle.connect") as connect:
            path = snapshot(self.path, self.path) / PREFIX
            connect.assert_not_called()
        index = json.loads((path / "index.json").read_bytes())
        self.assertEqual(len(index["cycles"]), 1)
        cycle = index["latest"]
        entry = index["cycles"][cycle]
        self.assertEqual(entry["count"], 47)
        raw = (path / "runs" / cycle / entry["revision"] / "manifest.json").read_bytes()
        self.assertEqual(digest(raw), entry["revision"])
        self.assertEqual(len(json.loads(raw)["products"]), 47)
        self.assertEqual(sum(p.is_file() for p in path.rglob("*")), 49)
