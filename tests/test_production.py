"""Test ongoing 120-cycle ANL production with rolling cleanup and 9 GB guard."""

import os
import re
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, call, patch

import archive
import cycle_runner as runner
import production
import test_cycle_runner
import test_publish_cycle
from publish_cycle import CycleStore, PREFIX


class ProductionTests(unittest.TestCase):
    fixture = test_cycle_runner.PassTests.fixture
    generate = test_cycle_runner.PassTests.generate
    checked = test_cycle_runner.PassTests.checked

    def setUp(self):
        test_cycle_runner.PassTests.setUp(self)
        self.clock = datetime(2026, 12, 11, 6)
        self.api = test_publish_cycle.FakeS3()
        for slot in range(4):
            self.fixture(slot)
            archive.publish(CycleStore(self.api), self.path)
        self.start = datetime(2026, 12, 12, 6, tzinfo=production.UTC) + runner.DELAY
        self.enterContext(patch.dict(os.environ, GITHUB_OUTPUT=""))
        self.log = self.enterContext(patch.object(production, "report"))
        self.time = self.enterContext(patch.object(production, "now", return_value=self.start))
        self.wait = Mock()
        self.build = Mock(side_effect=self.generate)

    def run_at(self, i, check=lambda c: "ready"):
        at = self.start + i * runner.STEP
        self.time.return_value = at
        return production.produce(self.api, at, self.build, check, self.wait)

    def test_rolling_120_cycles_and_cleanup_under_9gb_guard(self):
        self.assertEqual(archive.SLOTS, 120)
        self.assertEqual(archive.MAX_STORE, 9_000_000_000)
        # 已有 4 期基线；再连续发 117 期，总计 121 期，第 121 期应淘汰最旧 1 期并清理 48 个对象。
        for i in range(117):
            self.assertTrue(self.run_at(i))
        entries, _ = CycleStore(self.api).index()
        self.assertEqual(len(entries), 120)
        self.assertNotIn("2026121106", entries)
        self.assertIn("2026121112", entries)
        self.assertEqual(len(CycleStore(self.api).objects), 120 * 48 + 1)
        self.assertEqual(self.api.objects["weather-v1/ifs/sentinel"], b"protected")
        # 重复跑当前窗口不重写也不探测
        self.build.reset_mock()
        with patch.object(self.api, "put_object", side_effect=AssertionError):
            self.assertTrue(self.run_at(116, lambda _: self.fail("unexpected probe")))
        self.build.assert_not_called()

    def test_nine_gb_budget_blocks_writes_and_reclaims_interrupted_expiry_first(self):
        with patch.object(production.ProductionStore, "size", return_value=archive.MAX_STORE):
            with self.assertRaisesRegex(ValueError, "budget"):
                self.run_at(0)
        self.build.assert_not_called()
        # 模拟满 120 期后上次清理中断，下轮开工前应先回收过期对象
        for i in range(116):
            self.fixture(4 + i)
            archive.publish(CycleStore(self.api), self.path)
        self.fixture(120)
        archive.publish(CycleStore(self.api), self.path)
        self.assertEqual(len(CycleStore(self.api).objects), 121 * 48 + 1)
        self.assertTrue(self.run_at(116))
        self.assertEqual(len(CycleStore(self.api).objects), 120 * 48 + 1)

    def test_waiting_marker_only_for_latest_cycle_and_backfills_two_per_run(self):
        with tempfile.NamedTemporaryFile() as output, patch.dict(os.environ, GITHUB_OUTPUT=output.name):
            self.assertFalse(self.run_at(0, lambda c: "waiting-f000"))
            self.assertEqual(self.wait.call_args_list, [call(120), call(300)])
            self.assertEqual(output.read(), b"waiting_latest=true\n")
            self.wait.reset_mock()
            # 最新期就绪但前一期 404 时：发完最新期后不空等 7 分钟，不输出 waiting_latest
            self.assertFalse(self.run_at(1, lambda c: "ready" if c == "2026121212" else "waiting-anl"))
            self.assertEqual(output.read(), b"")
            self.wait.assert_not_called()
            self.build.assert_called_once_with("2026121212")

        # 连续缺 5 期时：单轮最多补 2 期，不抛红，后续轮次逐步补齐并确认
        self.build.reset_mock()
        self.assertFalse(self.run_at(5))
        self.assertEqual(self.build.call_count, 2)
        self.assertFalse(self.run_at(5))
        self.assertEqual(self.build.call_count, 4)
        self.assertTrue(self.run_at(5))
        self.assertEqual(self.build.call_count, 5)

    def test_aged_gap_beyond_48h_does_not_block_confirmation_forever(self):
        # 12/12 06Z 永久 404，超过 48 小时后（12/14 18Z 窗口）其余近期均齐，应可正常确认休眠
        missing_forever = "2026121206"
        for i in range(1, 11):
            self.fixture(4 + i)
            archive.publish(CycleStore(self.api), self.path)
        self.assertTrue(
            self.run_at(10, lambda c: "waiting-anl" if c == missing_forever else "ready")
        )
        self.assertEqual(self.log.call_args.kwargs["status"], "aged_gaps")

    def test_push_inspect_readonly_and_scrubs_secrets(self):
        env = dict(
            GITHUB_RUN_ATTEMPT="1",
            GITHUB_REPOSITORY="kerryeva/weather-map-anl",
            GITHUB_REF="refs/heads/main",
            GITHUB_EVENT_NAME="push",
            ANL_R2_SECRET_ACCESS_KEY="test",
        )
        with patch.dict(os.environ, env), patch.object(production, "connect", return_value=self.api), \
                patch.object(self.api, "put_object", side_effect=AssertionError):
            production.main("inspect")
            self.assertEqual(self.log.call_args.kwargs["checkedProducts"], 47)
            self.assertNotIn("ANL_R2_SECRET_ACCESS_KEY", os.environ)
            with self.assertRaisesRegex(ValueError, "unexpected"):
                production.main("publish")

    def test_schedule_publishes_and_emits_confirmed(self):
        with tempfile.NamedTemporaryFile() as output:
            env = dict(
                GITHUB_RUN_ATTEMPT="1",
                GITHUB_REPOSITORY="kerryeva/weather-map-anl",
                GITHUB_REF="refs/heads/main",
                GITHUB_EVENT_NAME="schedule",
                ANL_R2_SECRET_ACCESS_KEY="test",
                GITHUB_OUTPUT=output.name,
            )

            def generate(stamp, work):
                self.assertFalse(any(k.startswith("ANL_R2_") for k in os.environ))
                self.assertTrue(work.is_dir())
                return self.generate(stamp)

            with patch.dict(os.environ, env), patch.object(production, "connect", return_value=self.api), \
                    patch.object(runner, "build", side_effect=generate), \
                    patch.object(runner, "request", return_value={"Content-Length": "512", "ETag": "x"}):
                production.main("publish")
            self.assertEqual(max(CycleStore(self.api).index()[0]), "2026121206")
            self.assertEqual(output.read(), b"confirmed=true\n")

    def test_workflow_cron_and_markers(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/publish-anl.yml").read_text()
        self.assertIn("cron: '42 * * * *'", workflow)
        self.assertIn("cron: '12 0,4,5,6,10,11,12,16,17,18,22,23 * * *'", workflow)
        self.assertIn("name: Waiting for current NOAA cycle", workflow)
        self.assertIn("name: All due cycles verified", workflow)
        self.assertIn("group: anl-publish", workflow)
        self.assertIn("cancel-in-progress: false", workflow)
        self.assertIn("python -u scripts/production.py publish", workflow)
        # 核对半小时加密时段恰好覆盖每个 6 小时应到窗口（03:42/09:42/15:42/21:42）后 2.5 小时
        match = re.search(r"cron: '12 ([0-9,]+) \* \* \*'", workflow)
        self.assertIsNotNone(match)
        hours = sorted(map(int, match.group(1).split(",")))
        expected = sorted({(start + offset) % 24 for start in (4, 10, 16, 22) for offset in (0, 1, 2)})
        self.assertEqual(hours, expected)
