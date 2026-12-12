"""Compare decompressed data, keeping tile positions and product keys significant."""

import gzip
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pmtiles.tile import Compression, TileType, zxy_to_tileid
from pmtiles.writer import write
from content_hash import fingerprints


class FingerprintTests(unittest.TestCase):
    def test_recompression_and_data_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            meta = {"fields": {"f": {"f32_sha256": "a" * 64}}}
            (folder / "manifest.json").write_text(json.dumps(meta))
            info = {"cycle": "2026121200", "products": [
                {"key": "500-wind", "kind": "wind"},
                {"key": "500-height", "kind": "line"},
            ]}

            def run(level, x=0, tile=b"tile", wind=b"wind"):
                (folder / "500-wind.wind.f32.gz").write_bytes(
                    gzip.compress(wind * 200, compresslevel=level, mtime=0)
                )
                with write(str(folder / "500-height.pmtiles")) as writer:
                    writer.write_tile(zxy_to_tileid(1, x, 0),
                                      gzip.compress(tile * 100, compresslevel=level, mtime=0))
                    writer.finalize({"tile_type": TileType.MVT, "tile_compression": Compression.GZIP}, {})
                with patch("content_hash.package", return_value=info):
                    return fingerprints(folder)

            first = run(1)
            self.assertEqual(first, run(9))
            self.assertNotEqual(first, run(9, x=1))
            self.assertNotEqual(first, run(9, tile=b"other"))
            self.assertNotEqual(first, run(9, wind=b"other"))
