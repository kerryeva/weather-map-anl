"""Test a full 4+12 pilot against conditional in-memory storage."""

import json
import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, call, patch

import test_cycle_runner
import test_publish_cycle
import archive
import pilot
import cycle_runner as runner
from publish_cycle import CycleStore, PREFIX


class PilotTests(unittest.TestCase):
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
        self.baseline = CycleStore(self.api).index()[0]
        self.assertEqual(set(self.baseline), set(pilot.BASE))
        self.enterContext(patch.object(pilot, "BASE", {
            c: row["revision"][:12] for c, row in self.baseline.items()
        }))
        self.log = self.enterContext(patch.object(pilot, "report"))
        self.time = self.enterContext(patch.object(pilot, "now", return_value=pilot.START))
        self.enterContext(patch.object(self.api, "delete_object", side_effect=AssertionError))
        self.wait = Mock()
        self.build = Mock(side_effect=self.generate)

    def run_at(self, i, check=lambda c: "ready"):
        at = pilot.START + i * runner.STEP
        self.time.return_value = at
        pilot.produce(self.api, at, self.build, check, self.wait)

    def test_all_slots_repeat_and_preserve_existing(self):
        before = self.api.objects.copy()
        self.assertEqual(pilot.PILOT[0], "2026121206")
        self.assertEqual(pilot.PILOT[-1], "2026121500")
        self.assertFalse(pilot.due(pilot.START - timedelta(seconds=1)))
        for i in range(12):
            self.run_at(i)
            self.assertEqual(len(CycleStore(self.api).index()[0]), 5+i)
        self.assertEqual(self.log.call_args.kwargs["checkedProducts"], 16 * 47)
        self.assertEqual(self.build.call_args_list, [call(c) for c in pilot.PILOT])
        for k, v in before.items():
            if k != PREFIX+"index.json":
                self.assertEqual(self.api.objects[k], v)
        self.assertEqual(len(self.api.objects), len(before) + 12 * 48)
        self.build.reset_mock()
        with patch.object(self.api, "put_object", side_effect=AssertionError):
            self.run_at(11, lambda _: self.fail("unexpected probe"))
        self.build.assert_not_called()

    def test_missing_supplement_then_newest_and_gap(self):
        before = self.api.objects.copy()
        with self.assertRaisesRegex(RuntimeError, "missing"):
            self.run_at(0, lambda c: "waiting-f000")
        self.assertEqual(self.wait.call_args_list, [call(120), call(300)])
        self.assertEqual(self.api.objects, before)
        self.run_at(1)
        self.assertEqual(self.build.call_args_list, [call("2026121212"), call("2026121206")])
        self.assertEqual(max(CycleStore(self.api).index()[0]), "2026121212")

    def test_at_most_two_cycles_per_run(self):
        with self.assertRaisesRegex(RuntimeError, "missing"):
            self.run_at(2)
        self.assertEqual(self.build.call_count, 2)
        self.run_at(3)
        self.assertEqual(len(CycleStore(self.api).index()[0]), 8)

    def test_push_readonly_and_no_secrets_in_generation(self):
        env = dict(GITHUB_RUN_ATTEMPT="1", GITHUB_REPOSITORY="kerryeva/weather-map-anl",
                   GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME="push", ANL_R2_SECRET_ACCESS_KEY="test")
        with patch.dict(os.environ, env), patch.object(pilot, "connect", return_value=self.api), \
                patch.object(self.api, "put_object", side_effect=AssertionError):
            pilot.main("inspect")
            self.assertEqual(self.log.call_args.kwargs["checkedProducts"], 188)
            self.assertNotIn("ANL_R2_SECRET_ACCESS_KEY", os.environ)
            with self.assertRaisesRegex(ValueError, "unexpected"):
                pilot.main("publish")

    def test_late_schedule_early_schedule_and_rerun_never_connect(self):
        env = dict(GITHUB_RUN_ATTEMPT="1", GITHUB_REPOSITORY="kerryeva/weather-map-anl",
                   GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME="schedule")
        with patch.dict(os.environ, env), patch.object(pilot, "connect") as connect, patch("builtins.print"):
            for at in (pilot.START - timedelta(seconds=1), pilot.STOP, pilot.START.replace(year=2027)):
                self.time.return_value = at
                pilot.main("publish")
            self.time.return_value = pilot.START
            os.environ["GITHUB_RUN_ATTEMPT"] = "2"
            with self.assertRaisesRegex(ValueError, "unexpected"):
                pilot.main("publish")
            connect.assert_not_called()

    def test_window_closes_during_build(self):
        def late(cycle):
            self.time.return_value = pilot.STOP
            return self.generate(cycle)
        self.build.side_effect = late
        before = self.api.objects.copy()
        with self.assertRaisesRegex(ValueError, "closed"):
            self.run_at(0)
        self.assertEqual(self.api.objects, before)

    def test_changed_baseline_unexpected_future_and_full_bucket(self):
        key = PREFIX + "index.json"
        original = self.api.objects[key]
        for stamp in ("2026121106", "2026121212"):
            data = json.loads(original)
            row = dict(data["cycles"]["2026121106"], revision="0" * 64,
                       valid=runner.validate_cycle(stamp).strftime("%Y-%m-%dT%H:00Z"))
            data["cycles"][stamp] = row
            data["latest"] = max(data["cycles"])
            self.api.objects[key] = archive.encoded(data)
            with self.assertRaisesRegex(ValueError, "baseline"):
                self.run_at(0)
        self.api.objects[key] = original
        with patch.object(pilot.PilotStore, "size", return_value=archive.MAX_STORE):
            with self.assertRaisesRegex(ValueError, "budget"):
                self.run_at(0)
        self.build.assert_not_called()

    def test_forbidden_changes(self):
        store = pilot.PilotStore(self.api, pilot.START, True)
        before, tag = store.index()
        before.pop("2026121106")
        before["2026121206"] = {}
        with self.assertRaisesRegex(ValueError, "append"):
            store.commit(archive.encoded(dict(cycles=before)), tag)
        with self.assertRaisesRegex(ValueError, "out-of-scope"):
            store.create("runs/2026121212/invalid", b"")
        with self.assertRaisesRegex(ValueError, "never retires"):
            store.retire("index.json")

    def test_schedule_reaches_real_publisher_with_scrubbed_build_environment(self):
        env = dict(GITHUB_RUN_ATTEMPT="1", GITHUB_REPOSITORY="kerryeva/weather-map-anl",
                   GITHUB_REF="refs/heads/main", GITHUB_EVENT_NAME="schedule", ANL_R2_SECRET_ACCESS_KEY="test")

        def generate(stamp, work):
            self.assertFalse(any(k.startswith("ANL_R2_") for k in os.environ))
            self.assertTrue(work.is_dir())
            return self.generate(stamp)

        with patch.dict(os.environ, env), patch.object(pilot, "connect", return_value=self.api), \
                patch.object(runner, "build", side_effect=generate), \
                patch.object(runner, "request", return_value={"Content-Length": "512", "ETag": "x"}):
            pilot.main("publish")
        self.assertEqual(max(CycleStore(self.api).index()[0]), "2026121206")
        self.assertEqual(self.log.call_args_list[0].kwargs["puts"], 49)

    def test_workflow_utc_triggers_match_allowed_slots(self):
        from pathlib import Path
        import re
        workflow = Path(__file__).resolve().parents[1] / ".github/workflows/pilot-anl.yml"
        actual = []
        for minute, hours, days, month in re.findall(
                r"cron: '(\d+) ([\d,]+) ([\d,]+) (\d+) \*'", workflow.read_text()):
            for day in days.split(","):
                for hour in hours.split(","):
                    actual.append(datetime(2026, int(month), int(day), int(hour), int(minute),
                                           tzinfo=pilot.UTC))
        self.assertEqual(actual, [pilot.START + i * runner.STEP for i in range(12)])
