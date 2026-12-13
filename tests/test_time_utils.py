import os
import re
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from utils.time_utils import utc_iso  # noqa: E402


class TestAgentUtcTimestamps(unittest.TestCase):
    ISO_UTC_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$")

    def test_utc_iso_always_ends_with_z_and_is_timezone_aware(self):
        ts = utc_iso()
        self.assertRegex(ts, self.ISO_UTC_Z_RE)
        parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        self.assertIsNotNone(parsed.tzinfo)
        self.assertEqual(parsed.utcoffset(), timedelta(0))

    def test_utc_iso_converts_warsaw_offset_datetime_to_true_utc(self):
        # 22:13 CET (+01:00) must become 21:13Z
        cet = timezone(timedelta(hours=1))
        sample_cet = datetime(2026, 12, 13, 22, 13, 13, 123456, tzinfo=cet)
        self.assertEqual(utc_iso(sample_cet), "2026-12-13T21:13:13.123456Z")

        # 20:00 CEST (+02:00) must become 18:00Z
        cest = timezone(timedelta(hours=2))
        sample_cest = datetime(2026, 7, 15, 20, 0, 0, tzinfo=cest)
        self.assertEqual(utc_iso(sample_cest), "2026-07-15T18:00:00Z")

    def test_utc_iso_invariant_to_process_tz(self):
        original_tz = os.environ.get("TZ")
        try:
            for tz_name in ("UTC", "Europe/Warsaw", "America/New_York"):
                os.environ["TZ"] = tz_name
                if hasattr(time, "tzset"):
                    time.tzset()
                before = datetime.now(timezone.utc)
                generated = utc_iso()
                after = datetime.now(timezone.utc)

                self.assertTrue(generated.endswith("Z"))
                parsed = datetime.fromisoformat(generated.replace("Z", "+00:00"))
                self.assertGreaterEqual(parsed, before - timedelta(milliseconds=5))
                self.assertLessEqual(parsed, after + timedelta(milliseconds=5))
        finally:
            if original_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = original_tz
            if hasattr(time, "tzset"):
                time.tzset()


if __name__ == "__main__":
    unittest.main()
