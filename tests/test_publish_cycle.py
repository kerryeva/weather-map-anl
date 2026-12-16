"""Exercise the single-cycle adapter with a conditional in-memory S3 endpoint."""

import io
import unittest
from unittest.mock import patch

import test_archive
import archive
import publish_cycle as publisher


class FakeS3:
    def __init__(self):
        self.objects = {"weather-v1/ifs/sentinel": b"protected"}
        self.corrupt = False

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self

    def paginate(self, *, Bucket, Prefix=""):
        assert Bucket == publisher.BUCKET and not Prefix
        rows = [dict(Key=k, Size=len(v)) for k, v in self.objects.items() if k.startswith(Prefix)]
        for i in range(0, len(rows), 20):
            yield dict(Contents=rows[i:i+20])

    def get_object(self, *, Bucket, Key):
        assert Bucket == publisher.BUCKET and Key.startswith(publisher.PREFIX)
        raw = self.objects[Key]
        return dict(ETag=archive.digest(raw), Body=io.BytesIO(b"bad" if self.corrupt else raw))

    def put_object(self, *, Bucket, Key, Body, **guard):
        assert Bucket == publisher.BUCKET and Key.startswith(publisher.PREFIX)
        if Key in self.objects:
            if guard != dict(IfMatch=archive.digest(self.objects[Key])):
                raise ValueError("lost race")
        else:
            assert guard == dict(IfNoneMatch="*")
        self.objects[Key] = Body

    def delete_object(self, *, Bucket, Key):
        assert Bucket == publisher.BUCKET and Key.startswith(publisher.PREFIX+"runs/")
        del self.objects[Key]


class PublisherTests(unittest.TestCase):
    fixture = test_archive.ArchiveTests.fixture

    def setUp(self):
        test_archive.ArchiveTests.setUp(self)
        self.api = FakeS3()

    def reopen(self):
        return publisher.CycleStore(self.api)

    def test_offline_by_default_and_wrong_cycle_never_connect(self):
        with patch.object(publisher, "connect") as connect, patch("builtins.print"):
            publisher.main([str(self.path)])
            with self.assertRaisesRegex(ValueError, "cycle mismatch"):
                publisher.main([str(self.path), "--publish-cycle", "2026113012"])
            connect.assert_not_called()

    def test_publish_reopen_backfill_and_reclaim(self):
        self.assertEqual(43, archive.publish(self.reopen(), self.path, False))
        self.assertEqual(4, archive.publish(self.reopen(), self.path))
        s = self.reopen()
        self.assertEqual(0, archive.publish(s, self.path))
        self.assertEqual(0, s.writes)
        self.assertEqual(s.size(), sum(map(len, self.api.objects.values())))
        for i in range(1, archive.SLOTS):
            self.fixture(i)
            archive.publish(s, self.path)
            s = self.reopen()
        latest = self.fixture(archive.SLOTS + 1)
        s = self.reopen()
        self.assertEqual(47, archive.publish(s, self.path))
        with patch.object(self.api, "delete_object", side_effect=RuntimeError("unavailable")):
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                archive.cleanup_expired(s)
        self.assertEqual(48, archive.cleanup_expired(self.reopen()))
        self.assertEqual(latest, max(self.reopen().index()[0]))
        self.assertEqual(archive.SLOTS * 48 + 1, len(self.reopen().objects))
        self.assertEqual(self.api.objects["weather-v1/ifs/sentinel"], b"protected")

    def test_readback_precedes_index_and_recovery(self):
        self.api.corrupt = True
        with self.assertRaisesRegex(ValueError, "changed"):
            archive.publish(self.reopen(), self.path)
        self.assertNotIn(publisher.PREFIX+"index.json", self.api.objects)
        self.api.corrupt = False
        self.assertEqual(46, archive.publish(self.reopen(), self.path))

    def test_scope_and_preconditions(self):
        s = self.reopen()
        for key in ["../index.json", "weather-v1/ifs/sentinel", "runs/2026121118/other"]:
            with self.assertRaises(ValueError):
                s.location(key)
        archive.publish(s, self.path)
        with self.assertRaisesRegex(ValueError, "lost race"):
            s.commit(b"stale", "incorrect")
        with self.assertRaisesRegex(ValueError, "unsafe"):
            s.retire("index.json")
        self.assertTrue(s.index()[0])
