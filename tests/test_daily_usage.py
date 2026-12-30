import datetime as dt
from email import policy
from email.headerregistry import Address
from email.parser import BytesParser
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import daily_usage as usage


class DailyTest(unittest.TestCase):
    def setUp(self):
        self.day = dt.date(2026, 1, 2)
        self.start = int(dt.datetime(2026, 1, 2, tzinfo=dt.timezone.utc).timestamp())
        self.rows = [
            {"time": self.start + 1800 * i, "netin": 1000, "netout": 100}
            for i in range(1, 49)
        ]
        self.sender = Address(addr_spec="sender@example.invalid")
        self.recipient = Address(addr_spec="recipient@example.invalid")

    def test_calendar_boundaries_and_byte_rates(self):
        self.rows[-1]["netin"] = 2000
        self.rows += [
            {"time": self.start + offset, "netin": 9000, "netout": 9000}
            for offset in (0, 88200)
        ]
        self.assertEqual(usage.totals(self.rows, self.day), (88_200_000, 8_640_000, 48))

    def test_partial_samples_and_no_guest_readings(self):
        del self.rows[0]["netin"]
        self.rows[1]["netout"] = -1
        self.rows[2]["netout"] = float("nan")
        self.rows[3]["netin"] = None
        self.rows.pop(4)
        body = usage.report(self.day, "node-test", self.rows[:-1], "100", [])
        self.assertIn("42 of 48", body)
        self.assertIn("Proxmox Backup Server VM 100\nNo readings available", body)

    def test_separate_node_and_guest(self):
        guest = [dict(row, netout=0) for row in self.rows]
        text = usage.report(self.day, "node-test", self.rows, "100", guest)
        self.assertIn("Total     95.04 MB", text)
        self.assertIn("Total     86.40 MB", text)
        self.assertIn("Host and guest totals can overlap", text)
        self.assertNotIn("181.44", text)

    def test_rejects_bad_resolution_or_duplicate(self):
        for rows in (self.rows[::2], self.rows + self.rows[:1]):
            with self.subTest(row_count=len(rows)), self.assertRaises(ValueError):
                usage.totals(rows, self.day)

    def test_fetch_rejects_malformed_result(self):
        for result in ('{}', '[null]', '[{"time":"1800"}]'):
            with self.subTest(result=result), patch.object(usage.subprocess, "check_output", return_value=result):
                with self.assertRaises(ValueError):
                    usage.fetch("/nodes/node-test/rrddata")

    def test_default_print_uses_local_short_hostname_and_skips_mail(self):
        with patch.dict(usage.os.environ, {}, clear=True), patch.object(usage.sys, "argv", ["report"]), \
                patch.object(usage.socket, "gethostname", return_value="node-test.example.invalid"), \
                patch.object(usage.subprocess, "check_output", return_value=json.dumps([])) as read, \
                patch.object(usage.subprocess, "run") as send, patch("builtins.print") as output:
            self.assertEqual(usage.main(), 0)
        read.assert_called_once_with(
            ["pvesh", "--noproxy", "get", "/nodes/node-test/rrddata", "--timeframe", "week",
             "--cf", "AVERAGE", "--output-format", "json"],
            text=True,
            timeout=30,
        )
        send.assert_not_called()
        self.assertIn("Proxmox VE node node-test", output.call_args.args[0])
        self.assertNotIn("Backup Server", output.call_args.args[0])

    def test_site_settings_enable_guest_query_with_mail_still_disabled(self):
        settings = {
            "HOTSPOT_NODE": "node-test",
            "HOTSPOT_PBS_VMID": "100",
            "HOTSPOT_REPORT_FROM": self.sender.addr_spec,
            "HOTSPOT_REPORT_TO": self.recipient.addr_spec,
        }
        with patch.dict(usage.os.environ, settings, clear=True), patch.object(usage.sys, "argv", ["report"]), \
                patch.object(usage, "fetch", return_value=[]) as read, \
                patch.object(usage, "deliver") as send, patch("builtins.print"):
            self.assertEqual(usage.main(), 0)
        self.assertEqual([call.args[0] for call in read.call_args_list],
                         ["/nodes/node-test/rrddata", "/nodes/node-test/qemu/100/rrddata"])
        send.assert_not_called()

    def test_invalid_mail_address_is_rejected_before_fetching(self):
        settings = {"HOTSPOT_REPORT_FROM": self.sender.addr_spec, "HOTSPOT_REPORT_TO": "user@"}
        with patch.dict(usage.os.environ, settings, clear=True), \
                patch.object(usage.sys, "argv", ["report", "--send"]), patch.object(usage, "fetch") as read, \
                patch("sys.stderr"), self.assertRaises(SystemExit) as error:
            usage.main()
        self.assertEqual(error.exception.code, 2)
        read.assert_not_called()

    def test_explicit_send_uses_configured_addresses_and_state_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = {
                "HOTSPOT_NODE": "node-test",
                "HOTSPOT_REPORT_FROM": self.sender.addr_spec,
                "HOTSPOT_REPORT_TO": self.recipient.addr_spec,
                "STATE_DIRECTORY": tmp,
            }
            with patch.dict(usage.os.environ, settings, clear=True), \
                    patch.object(usage.sys, "argv", ["report", "--send"]), \
                    patch.object(usage, "fetch", return_value=[]), \
                    patch.object(usage.subprocess, "run") as send:
                self.assertEqual(usage.main(), 0)
                self.assertEqual(usage.main(), 0)
            send.assert_called_once()
            markers = list(Path(tmp).iterdir())
            self.assertEqual(len(markers), 1)
            self.assertEqual(markers[0].read_text(), "submitted\n")

    def test_sendmail_uses_one_explicit_recipient_and_guard_prevents_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(usage.subprocess, "run") as send:
            state = Path(tmp)
            self.assertEqual(usage.deliver(self.day, "body", self.sender, self.recipient, state), 0)
            self.assertEqual(usage.deliver(self.day, "body", self.sender, self.recipient, state), 0)
            self.assertEqual((state / self.day.isoformat()).read_text(), "submitted\n")
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.args[0], [
            "/usr/sbin/sendmail", "-oi", "-f", self.sender.addr_spec, self.recipient.addr_spec,
        ])
        message = BytesParser(policy=policy.default).parsebytes(send.call_args.kwargs["input"])
        self.assertEqual(message["To"], self.recipient.addr_spec)
        self.assertEqual(message.get_content(), "body\n")

    def test_ambiguous_submission_keeps_guard(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            usage.subprocess, "run", side_effect=subprocess.TimeoutExpired("sendmail", 30)
        ) as send, patch("sys.stderr"):
            state = Path(tmp)
            with self.assertRaises(subprocess.TimeoutExpired):
                usage.deliver(self.day, "body", self.sender, self.recipient, state)
            self.assertEqual(usage.deliver(self.day, "body", self.sender, self.recipient, state), 1)
            self.assertEqual((state / self.day.isoformat()).read_text(), "pending\n")
        self.assertEqual(send.call_count, 1)
