import datetime
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("quota_console", Path(__file__).with_name("hotspot-console.py"))
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)


class QuotaTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name) / "quota.json"
        target = patch.object(c, "QUOTA_FILE", str(self.path))
        target.start()
        self.addCleanup(target.stop)
        self.today = datetime.date.today()

    def date(self, offset):
        return (self.today + datetime.timedelta(days=offset)).isoformat()

    def reading(self, **changes):
        return dict(plan="1000", left="300", asof=self.date(0), end=self.date(10)) | changes

    def reject(self, **changes):
        original = self.path.read_bytes()
        with self.assertRaises(ValueError):
            c.save_quota(self.reading(**changes))
        self.assertEqual(self.path.read_bytes(), original)

    def test_import_only_on_valid_save_preserves_date_and_unknown_time(self):
        legacy = self.reading(asof=self.date(-2), left="340")
        original = json.dumps(legacy)
        self.path.write_text(original)
        self.assertIn("Updated 2 days ago", c.quota_html())
        self.assertIn("save time unknown", c.quota_form("token"))
        self.assertEqual(self.path.read_text(), original)
        self.reject(asof=self.date(-3))
        c.save_quota(self.reading())
        data = json.loads(self.path.read_text())
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["readings"][0], dict(legacy, action="reading", cycle=1, recorded_at=None))
        saved = datetime.datetime.fromisoformat(data["readings"][1]["recorded_at"])
        self.assertIsNotNone(saved.utcoffset())
        self.assertEqual(saved.date(), self.today)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertIn("40 GB used since", c.quota_html())
        self.assertIn("At 20.00 GB/day, expect about 100.00 GB left", c.quota_html())
        self.reject()
        self.reject(left="290")
        self.assertIn("expect about 100.00 GB left", c.quota_html())
        c.save_quota(self.reading(left="290", action="correction"))
        self.assertEqual(len(c.quota_history()), 3)
        self.assertNotIn("used since", c.quota_html())
        self.assertNotIn("expect about", c.quota_html())

    def test_one_reading_and_stale_balances(self):
        self.assertIn("No broadband balance", c.quota_html())
        self.assertFalse(self.path.exists())
        c.save_quota(self.reading(asof=self.date(-2), left="500"))
        self.assertNotIn("used since", c.quota_html())
        self.assertNotIn("expect about", c.quota_html())
        c.save_quota(self.reading(asof=self.date(-1), left="330"))
        page = c.quota_html()
        self.assertIn("Updated 1 day ago", page)
        self.assertIn("Last balance · 330 GB", page)
        self.assertIn("30.00 GB/day", page)
        self.assertIn("over 11 full days", page)
        self.assertIn("170 GB used since", page)
        self.assertIn("Current balance unknown", page)
        self.assertNotIn("expect about", page)
        c.save_quota(self.reading(left="230"))
        self.assertIn("Recorded today", c.quota_html())
        self.assertIn("expect about 770.00 GB short", c.quota_html())

    def test_budget_counts_full_calendar_days_through_leap_day(self):
        fields = self.reading(asof="2024-02-28", end="2024-03-01")
        self.path.write_text(json.dumps(fields))
        budget = c.quota_budget(c.quota_history(), datetime.date(2024, 2, 28))
        self.assertIn("150.00 GB/day", budget)
        self.assertIn("over 2 full days", budget)

    def test_tiny_balances_and_rates_never_look_exhausted(self):
        c.save_quota(self.reading(asof=self.date(-1), left="0.002"))
        c.save_quota(self.reading(left="0.001"))
        page = c.quota_html()
        self.assertIn("&gt;99.9% used", page)
        self.assertIn("under 0.01 GB/day", page)
        self.assertIn("under 0.01 GB short", page)
        self.assertNotIn("0.00 GB/day", page)

    def test_last_valid_day_and_same_day_renewal(self):
        c.save_quota(self.reading(asof=self.date(-1), end=self.date(0)))
        c.save_quota(self.reading(end=self.date(0), left="0"))
        page = c.quota_html()
        self.assertIn("Last day", page)
        self.assertIn("0 GB remaining", page)
        self.assertNotIn("GB/day", page)
        self.reject(action="renewal", end=self.date(0))
        self.reject()
        c.save_quota(self.reading(action="renewal"))
        self.assertEqual([x["cycle"] for x in c.quota_history()], [1, 1, 2])
        self.assertNotIn("used since", c.quota_html())
        self.assertIn("Cycle 1", c.quota_form("token"))
        self.assertIn("Cycle 2", c.quota_form("token"))

    def test_expired_history_is_separate_from_new_cycle(self):
        self.path.write_text(json.dumps(self.reading(asof=self.date(-2), end=self.date(-1))))
        self.assertIn("plan ended", c.quota_html())
        self.assertNotIn("300 GB", c.quota_html())
        self.assertIn("300 GB", c.quota_form("token"))
        self.reject(asof=self.date(-1), end=self.date(-1))
        self.reject(action="topup")
        c.save_quota(self.reading(left="910"))
        self.assertEqual(c.quota_history()[-1]["cycle"], 2)
        self.assertNotIn("used since", c.quota_html())
        self.assertNotIn("expect about", c.quota_html())

    def test_explicit_adjustments_preserve_records_and_restart_comparisons(self):
        c.save_quota(self.reading(asof=self.date(-2)))
        self.reject(left="310")
        self.reject(plan="1100")
        self.reject(end=self.date(11))
        self.reject(action="unknown")
        self.reject(action="topup", plan="900")
        c.save_quota(self.reading(asof=self.date(-1), left="380", plan="1100", action="topup"))
        self.assertIn("Top-up recorded", c.quota_html())
        self.assertNotIn("used since", c.quota_html())
        c.save_quota(self.reading(left="360", plan="1100"))
        self.assertIn("20 GB used since", c.quota_html())
        c.save_quota(self.reading(left="370", plan="1100", action="correction"))
        self.assertIn("Correction recorded", c.quota_html())
        self.assertNotIn("used since", c.quota_html())
        self.assertNotIn("expect about", c.quota_html())
        rows = c.quota_history()
        self.assertEqual([x["cycle"] for x in rows], [1, 1, 1, 1])
        self.assertEqual([x["left"] for x in rows], ["300", "380", "360", "370"])

    def test_invalid_or_unreadable_history_is_never_replaced(self):
        c.save_quota(self.reading())
        first = c.quota_history()[0]
        for data in ("", "null", "[]", "invalid", json.dumps(dict(self.reading(), extra=1)),
                     json.dumps(dict(version=9, readings=[first])),
                     json.dumps(dict(version=True, readings=[first])),
                     json.dumps(dict(version=1, readings=[dict(first, cycle=True)])),
                     json.dumps(dict(version=1, readings=[dict(first, asof=self.date(-1)), dict(first, left="310")])),
                     json.dumps(dict(version=1, readings=[dict(first, recorded_at="unsafe")]))):
            self.path.write_text(data)
            self.assertIn("No broadband balance", c.quota_html())
            self.assertNotIn("<form", c.quota_form("token"))
            self.reject()
        with patch("builtins.open", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                c.save_quota(self.reading())

    def test_old_form_cannot_change_a_newer_balance(self):
        self.assertIn("name=revision value='0'", c.quota_form("token"))
        c.save_quota(self.reading(revision="0"))
        self.reject(left="250", revision="0", action="correction")
        self.assertIn("name=revision value='1'", c.quota_form("token"))
        self.assertIn("Entry type<select", c.quota_form("token"))
        self.assertIn("&lt;message&gt;", c.quota_form("token", "<message>"))

    def test_interrupted_migration_preserves_original_snapshot(self):
        snapshot = json.dumps(self.reading(asof=self.date(-1)))
        self.path.write_text(snapshot)
        with patch.object(c.os, "replace", side_effect=OSError):
            with self.assertRaises(OSError):
                c.save_quota(self.reading())
        self.assertEqual(self.path.read_text(), snapshot)
        c.save_quota(self.reading())
        self.assertEqual(len(c.quota_history()), 2)


if __name__ == "__main__":
    unittest.main()
