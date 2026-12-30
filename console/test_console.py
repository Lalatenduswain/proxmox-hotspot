import base64, contextlib, datetime, http.client, importlib.util, io, json, os, ssl, subprocess, tempfile, threading, time, unittest, urllib.parse
from unittest.mock import patch

import atexit
import shutil
work = tempfile.mkdtemp()
atexit.register(shutil.rmtree, work)
os.environ.update(HOTSPOT_WIRED="vmbr0", HOTSPOT_WIFI="wlan0", HOTSPOT_NODE="pve-test",
                  HOTSPOT_PBS_VMID="410", HOTSPOT_PBS_IP="203.0.113.2", HOTSPOT_ENABLE="0",
                  HOTSPOT_PROBES="0", HOTSPOT_LOG=work+"/watchdog.log")
os.environ.update(CONSOLE_DIR=work, HOTSPOT_STATE_DIR=work + "/state", HOTSPOT_SCRIPT=work + "/watchdog",
                  HOTSPOT_WIFI_STATS=work + "/wifi", HOTSPOT_LAN_STATS=work + "/lan")
with open(work + "/watchdog", "w") as f:
    f.write("#!/bin/sh\n# FORCE_SSID\n")
os.chmod(work + "/watchdog", 0o700)
spec = importlib.util.spec_from_file_location("c", os.path.join(os.path.dirname(__file__), "hotspot-console.py"))
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)


class ConsoleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.secret = base64.b32encode(os.urandom(20)).decode()
        salt = os.urandom(16)
        with open(work + "/auth.json", "w") as f:
            json.dump({"salt": salt.hex(), "hash": c.hash_password("fixture-password", salt), "totp": cls.secret}, f)
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=t",
                        "-keyout", work + "/key.pem", "-out", work + "/cert.pem"], check=True, capture_output=True)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(work + "/cert.pem", work + "/key.pem")
        cls.server = c.Server(("127.0.0.1", 0), ctx)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        c.FAILS.clear()
        c.USED_CODES.clear()

    def request(self, method, path, form=None, cookie=None):
        conn = http.client.HTTPSConnection("127.0.0.1", self.server.server_port, context=ssl._create_unverified_context())
        with contextlib.redirect_stderr(io.StringIO()):
            conn.request(method, path, urllib.parse.urlencode(form or {}), {"Cookie": cookie} if cookie else {})
            r = conn.getresponse()
            body = r.read().decode()
        return r.status, r.getheader("Set-Cookie"), body

    def login(self, password="fixture-password"):
        code = c.totp(self.secret, int(time.time() // 30))
        return self.request("POST", "/login", {"password": password, "code": code})

    def test_rfc6238_vector(self):
        self.assertEqual(c.totp(base64.b32encode(b"12345678901234567890").decode(), 1), "287082")

    @patch.object(c, "armed", return_value=True)
    def test_login_act_and_csrf(self, _armed):
        status, cookie, _ = self.login()
        self.assertEqual(status, 303)
        cookie = cookie.split(";")[0]
        with patch.object(c, "output", return_value=""):
            page = self.request("GET", "/", cookie=cookie)[2]
        self.assertIn("LAN data usage", page)
        self.assertIn("Mobile data used", page)
        csrf = page.split("name=csrf value=")[1].split(">")[0]
        self.assertEqual(self.request("POST", "/act", {"action": "use30", "csrf": "x"}, cookie)[0], 403)
        self.assertFalse(os.path.exists(work + "/state/force"))
        self.assertEqual(self.request("POST", "/act", {"action": "use30", "csrf": csrf}, cookie)[0], 303)
        self.assertTrue(os.path.exists(work + "/state/force"))
        with patch.object(c, "wpa", return_value="OK"):
            self.request("POST", "/act", {"action": "auto", "csrf": csrf}, cookie)
        self.assertFalse(os.path.exists(work + "/state/force"))

    def test_monitor_mode_denies_network_writes_even_with_session(self):
        cookie = self.login()[1].split(";")[0]
        with patch.object(c, "output", return_value=""), patch.object(c, "act") as actions:
            page = self.request("GET", "/", cookie=cookie)[2]
            self.assertIn("Monitor mode", page)
            self.assertEqual(self.request("GET", "/wifi", cookie=cookie)[0], 403)
            csrf = self.request("GET", "/quota", cookie=cookie)[2].split("name=csrf value='")[1].split("'")[0]
            for action in ("use30", "retry", "speed"):
                self.assertEqual(self.request("POST", "/act", dict(csrf=csrf, action=action), cookie)[0], 403)
            self.assertEqual(self.request("POST", "/wifi", dict(csrf=csrf, do="scan"), cookie)[0], 403)
            actions.assert_not_called()

    def test_anonymous_cannot_act(self):
        self.assertEqual(self.request("POST", "/act", {"action": "use30"})[0], 403)
        page = self.request("GET", "/")[2]
        self.assertIn("Sign in", page)
        self.assertNotIn("LAN data usage", page)
        self.assertNotIn("Broadband quota", page)
        self.assertIn("Sign in", self.request("GET", "/quota")[2])
        self.assertEqual(self.request("POST", "/quota", {})[0], 403)

    def test_quota_update_requires_session_and_token(self):
        self.addCleanup(c.remove, c.QUOTA_FILE)
        cookie = self.login()[1].split(";")[0]
        page = self.request("GET", "/quota", cookie=cookie)[2]
        self.assertNotIn("http-equiv=refresh", page)
        today = datetime.date.today()
        fields = dict(plan="1000", left="437.2", asof=today.isoformat(),
                      end=(today + datetime.timedelta(days=15)).isoformat())
        self.assertEqual(self.request("POST", "/quota", fields, cookie)[0], 403)
        fields["csrf"] = page.split("name=csrf value='")[1].split("'")[0]
        self.assertEqual(self.request("POST", "/quota", fields, cookie)[0], 303)
        self.assertEqual(os.stat(c.QUOTA_FILE).st_mode & 0o777, 0o600)
        with patch.object(c, "output", return_value=""):
            page = self.request("GET", "/", cookie=cookie)[2]
        self.assertLess(page.index("Broadband quota"), page.index("Where your traffic goes"))
        self.assertIn("437.2 GB remaining", page)
        self.assertIn("562.8 GB used of 1,000 GB", page)
        self.assertIn("56.3% used", page)
        original = c.read(c.QUOTA_FILE)
        for change in (dict(left="1001"), dict(left="-1"), dict(plan="0"), dict(left="NaN"),
                       dict(asof=fields["end"]), dict(end="bad"), dict(plan="<script>"),
                       dict(asof=(today - datetime.timedelta(days=1)).isoformat())):
            self.assertEqual(self.request("POST", "/quota", dict(fields, **change), cookie)[0], 400)
            self.assertEqual(c.read(c.QUOTA_FILE), original)
        revised = dict(fields, left="430", revision="1")
        status, _, page = self.request("POST", "/quota", revised, cookie)
        self.assertEqual(status, 400)
        self.assertIn("A reading already exists", page)
        self.assertEqual(c.read(c.QUOTA_FILE), original)
        revised["action"] = "correction"
        self.assertEqual(self.request("POST", "/quota", revised, cookie)[0], 303)
        page = self.request("GET", "/quota", cookie=cookie)[2]
        self.assertIn("437.2 GB remaining", page)
        self.assertIn("430 GB remaining", page)
        self.assertIn("name=revision value='2'", page)

    def test_expired_or_invalid_balance_is_never_current(self):
        self.addCleanup(c.remove, c.QUOTA_FILE)
        c.write_private(c.QUOTA_FILE, '{"plan":"1000","left":"437.2","asof":"2020-01-01","end":"2020-02-01"}')
        self.assertIn("plan ended", c.quota_html())
        self.assertNotIn("437.2", c.quota_html())
        c.write_private(c.QUOTA_FILE, "invalid")
        self.assertIn("No broadband balance", c.quota_html())

    def test_code_cannot_be_replayed_and_lockout(self):
        self.assertEqual(self.login()[0], 303)
        self.assertEqual(self.login()[0], 401)
        for _ in range(4):
            self.login("wrong")
        self.assertEqual(self.login()[0], 429)


class UsageTest(unittest.TestCase):
    def setUp(self):
        c.remove(work + "/usage.json", work + "/lan-usage.json")
        for stats in (c.LAN_STATS, c.WIFI_STATS):
            os.makedirs(stats, exist_ok=True)
            c.remove(stats + "/rx_bytes", stats + "/tx_bytes")
        self.today = datetime.date.today().isoformat()

    def write_stats(self, stats, rx, tx):
        for name, value in (("rx", rx), ("tx", tx)):
            with open("%s/%s_bytes" % (stats, name), "w") as f:
                f.write(str(value))

    def test_counts_deltas_and_survives_restarts(self):
        def counters(rx, tx):
            self.write_stats(c.WIFI_STATS, rx, tx)
            return c.update_usage()["mob"][0]["days"].get(self.today)

        self.assertIsNone(counters(1000, 100))
        self.assertEqual(counters(3000, 400), [2000, 300])
        self.assertEqual(counters(500, 50), [2500, 350])  # counters restarted
        self.assertIn("This month", c.usage_html())

    def test_independent_lan_and_existing_wifi(self):
        c.write_private(work + "/usage.json", json.dumps({
            "days": {self.today: [4, 5]}, "last": [10, 20], "boot": c.read("/proc/sys/kernel/random/boot_id")}))
        self.write_stats(c.WIFI_STATS, 20, 40)
        self.write_stats(c.LAN_STATS, 100, 200)
        self.assertIn("Waiting for the next reading", c.usage_html())
        self.write_stats(c.LAN_STATS, 2_000_000_100, 500_000_200)
        page = c.usage_html()
        self.assertIn("2.00 GB</td><td>500.0 MB</td><td><b>2.50 GB", page)
        result = c.update_usage()
        self.assertEqual(result["mob"][0]["days"][self.today], [14, 25])
        self.assertEqual(result["lan"][0]["days"][self.today], [2_000_000_000, 500_000_000])
        self.assertEqual(os.stat(work + "/lan-usage.json").st_mode & 0o777, 0o600)
        self.write_stats(c.LAN_STATS, 3, 500_000_210)
        self.assertEqual(c.update_usage()["lan"][0]["days"][self.today], [2_000_000_003, 500_000_010])

    def test_missing_counters_and_damaged_history(self):
        self.write_stats(c.LAN_STATS, 100, 200)
        c.update_usage()
        self.write_stats(c.LAN_STATS, 110, 220)
        c.update_usage()
        self.write_stats(c.LAN_STATS, "bad", 222)
        c.write_private(work + "/usage.json", '{"days":{"old":[42]}}')
        page = c.usage_html()
        self.assertIn("Counters unavailable", page)
        self.assertIn("30 B", page)
        self.assertIn("Usage history unavailable", page)
        self.assertEqual(c.read(work + "/usage.json"), '{"days":{"old":[42]}}')
        self.write_stats(c.LAN_STATS, 120, 230)
        self.assertEqual(c.update_usage()["lan"][0]["days"][self.today], [20, 30])

    def test_month_boundary_and_empty_days(self):
        days = {"2026-12-31": [700, 80], "2027-01-01": [30, 40]}
        today = datetime.date(2027, 1, 1)
        with patch.object(c.datetime, "date") as clock:
            clock.today.return_value = today
            page = c.usage_card("lan", "LAN", "", {"days": days}, "")
        self.assertEqual(page.count("<b>70 B</b>"), 2)
        self.assertIn("<b>780 B</b>", page)
        self.assertEqual(page.count("class=col>"), 7)
        self.assertEqual(page.count("<span>–</span>"), 5)


class MobileFirstTest(unittest.TestCase):
    @patch.object(c, "wpa", return_value="OK")
    def test_on_and_off(self, _wpa):
        os.makedirs(work + "/state", exist_ok=True)
        c.change_request("mobile_on")
        with open(work + "/schedule") as f:
            self.assertEqual(f.read(), "0 0\n")
        c.change_request("mobile_off")
        self.assertFalse(os.path.exists(work + "/schedule"))
        c.change_request("mobile_on")
        c.change_request("auto")
        self.assertFalse(os.path.exists(work + "/schedule"))


class PathTest(unittest.TestCase):
    def test_paths_come_from_live_routes_and_connections(self):
        real = c.output
        entry = "udp 17 10 src=203.0.113.2 dst=192.0.2.44 sport=1 dport=2 src=192.0.2.44 dst=%s sport=2 dport=1"
        wifi = "3: w inet 198.51.100.10/32 scope global"

        def fake(reply_to, dev):
            return lambda *a, **k: (entry % reply_to if a[0] == "conntrack" else
                                    (wifi if a[-1] == c.WIF else "4: b inet 192.0.2.20/24 scope global") if "addr" in a else "1.1.1.1 via x dev %s src y" % dev)
        try:
            c.output = fake("198.51.100.10", c.WIF)
            self.assertEqual((c.host_path(), c.pbs_path()), ("MOBILE data", "MOBILE data"))
            c.output = fake("192.0.2.20", "vmbr0")
            self.assertEqual((c.host_path(), c.pbs_path()), ("LAN (broadband)", "LAN (broadband)"))
            c.output = lambda *a, **k: ""
            self.assertIn("not seen", c.pbs_path())
        finally:
            c.output = real


class PageTest(unittest.TestCase):
    def test_dashboard_panels_are_independent_native_disclosures(self):
        log = "2026-01-01 10:00:00 SWITCH FAILED mobile observed=vmbr0\n" + "\n".join(
            "line-%02d" % i for i in range(13))
        page = c.main_page("token", [("Wi-Fi network", "<fixture>")], True, False,
                           "usage-chart", "network-addresses", log)
        for key, title, content in (
            ("connection-details", "Connection details", "network-addresses"),
            ("switching-history", "Switching history", "Switch to mobile data failed"),
            ("activity-log", "Activity log", "line-12"),
        ):
            start = f"<details class='card panel' id='{key}'><summary>"
            self.assertEqual(page.count(start), 1)
            panel = page.split(start)[1].split("</details>")[0]
            summary, body = panel.split("</summary>")
            self.assertIn(title, summary)
            self.assertIn("Expand", summary)
            self.assertIn("Collapse", summary)
            self.assertIn(content, body)
            self.assertNotIn("usage-chart", body)
        self.assertIn("&lt;fixture&gt;", page)
        self.assertNotIn("line-00", page)
        self.assertIn("href=#connections", page)
        self.assertIn("http-equiv=refresh content=30", page)

    def test_history_can_expand_even_before_the_first_switch(self):
        panel = c.history_html("")
        self.assertIn("id='switching-history'", panel)
        self.assertIn("No switches recorded yet", panel)

    def test_main_page_renders_and_escapes(self):
        rows = [("Proxmox VE internet", "MOBILE data"), ("Backup server (PBS) internet", "LAN (broadband)"),
                ("Mobile public IP", "203.0.113.7"), ("Wi-Fi network", "<b>x</b>")]
        page = c.PAGE % c.main_page("tok", rows, True, True, "", "", "<script>")
        self.assertIn("tile mob", page)
        self.assertIn("tile lan", page)
        self.assertNotIn("<script>", page)
        self.assertNotIn("<b>x</b>", page)


class AddressTest(unittest.TestCase):
    def test_only_local_address_queries(self):
        with patch.object(c, "output", return_value="3: x inet 192.0.2.15/24 scope global") as query:
            page = c.addresses_html()
            self.assertIn("192.0.2.15", page)
            self.assertIn("203.0.113.2", page)
            self.assertTrue(all(call.args[0] == "ip" for call in query.call_args_list))

    def test_no_pbs_required(self):
        with patch.object(c, "VMID", ""), patch.object(c, "output", return_value=""):
            self.assertEqual(c.pbs_html(), "")
            self.assertNotIn("Backup server", c.addresses_html())


class LinesTest(unittest.TestCase):
    def test_line_quality_keeps_each_speed_under_the_correct_connection(self):
        results = {"version": 2, "lan": [81, 14], "mobile": [30, "Incomplete"]}
        with patch.object(c, "read", return_value=json.dumps(results)):
            page = c.lines_html("token")
        self.assertIn("<th>Broadband<th>Mobile", page)
        self.assertIn("Down (Mbit/s)</th><td>81.0</td><td>30.0</td>", page)
        self.assertIn("Up (Mbit/s)</th><td>14.0</td><td>Incomplete</td>", page)

    def test_latency_speed_and_history(self):
        def fake(cmd, **kwargs):
            result = "0.050" if "%{time_connect}" in cmd else (
                "200 2000000 1250000" if "--data-binary" in cmd else "200 10000000 1250000")
            return subprocess.CompletedProcess(cmd, 0, stdout=result)

        with patch.object(subprocess, "run", side_effect=fake):
            c.measure_latency("lan")
            self.assertEqual(c.LATENCY["lan"][-1], 50)
            c.TESTING.acquire()
            c.run_speed_test()
            self.assertFalse(c.TESTING.locked())
            self.assertEqual(c.lines_html("tok").count("10.0"), 4)
        legacy = ("2026-01-01 10:00:00 FAILOVER to hotspot via x\n"
                  "2026-01-01 10:00:01 could not add the hotspot route; wired route left alone\n"
                  "2026-01-01 11:00:00 RECOVER: wired link is back\n"
                  "2026-01-01 12:00:00 FAILSAFE: hotspot path dead\n")
        page = c.history_html(legacy)
        self.assertNotIn("Moved to mobile data", page)
        self.assertNotIn("Returned to broadband", page)
        self.assertEqual(page.count("legacy record"), 3)
        self.assertIn("Route change failed", page)

    def test_only_confirmed_switches_are_successes(self):
        log = ("2026-01-01 10:00:00 SWITCH ATTEMPT mobile reason=failover probe=ok\n"
               "2026-01-01 10:00:00 SWITCH FAILED mobile observed=vmbr0 error=install-mobile\n"
               "2026-01-01 10:15:00 SWITCH CONFIRMED mobile probe=ok observed=vmbr0\n"
               f"2026-01-01 10:30:00 SWITCH CONFIRMED mobile reason=failover probe=ok observed={c.WIF}\n"
               "2026-01-01 11:00:00 SWITCH CONFIRMED lan reason=failsafe probe=failed observed=vmbr0\n")
        page = c.history_html(log)
        self.assertEqual(page.count("Moved to mobile data"), 1)
        self.assertIn("Switch to mobile data failed", page)
        self.assertLess(page.index("Returned to broadband · internet unverified"), page.index("Moved to mobile"))

    def test_transfer_requires_exit_status_http_and_full_bytes(self):
        for code, text, expected in ((28, "200 10000000 1250000", "Timed out"),
                                     (18, "200 10000000 1250000", "Failed"),
                                     (0, "000 10000000 1250000", "Failed"),
                                     (0, "200 999 1250000", "Incomplete"),
                                     (0, "200 10000000 nan", "Failed"),
                                     (0, "200 10000000 0", 0.0),
                                     (0, "", "Failed")):
            with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], code, stdout=text)):
                self.assertEqual(c.measure_speed("mobile")[0], expected)
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("curl", 30)):
            self.assertEqual(c.measure_speed("lan"), ["Timed out", "Timed out"])

    def test_unverified_old_speeds_are_not_shown(self):
        with patch.object(c, "read", return_value='{"mobile":[55,55],"at":"old"}'):
            page = c.lines_html("token")
            self.assertIn("No verified", page)
            self.assertNotIn("55.0", page)

    def test_hotspot_readiness(self):
        self.assertIn("Disconnected", c.mobile_readiness("Not connected."))
        self.assertIn("unknown", c.mobile_readiness(""))
        link = "Connected to fixture"
        with patch.object(c, "address_of", return_value=""), patch.object(c, "read", return_value=""):
            self.assertIn("waiting", c.mobile_readiness(link))
        with patch.object(c, "address_of", return_value="ip"), patch.object(c, "read", return_value="gw"):
            for age, addr, value, label in ((0, "ip", 10, "passed"), (0, "ip", None, "failed"),
                                             (660, "ip", 10, "stale"), (0, "old", 10, "unverified")):
                with patch.object(c, "MOBILE_CHECK", (time.monotonic() - age, (link, addr, "gw"), value)):
                    self.assertIn(label, c.mobile_readiness(link))
                    self.assertIn("unverified", c.mobile_readiness("Connected to another-phone"))


class PBSComparisonTest(unittest.TestCase):
    def setUp(self):
        self.end = int(time.time()) // c.PBS_STEP * c.PBS_STEP
        self.start = self.end - 1800
        self.rows = [dict(time=self.start, netin=1, netout=0),
                     dict(time=self.end, netin=500000, netout=100000)]

    def test_collector_reuses_history_and_rejects_stale_display(self):
        with (patch.object(c, "observed_path", return_value="lan"),
              patch.object(c, "observe_window", return_value=[[self.start, self.end, "lan"]]),
              patch.object(c, "output", return_value=json.dumps(self.rows)) as fetch,
              patch.object(c, "read", return_value=""),
              patch.object(c, "PBS_SUMMARY", None),
              patch.object(c.time, "time", return_value=self.end) as clock,
              patch.object(c.time, "sleep", side_effect=[None, StopIteration])):
            with self.assertRaises(StopIteration):
                c.sample_pbs()
            self.assertIn("Peak while on broadband", c.pbs_html())
            self.assertEqual(fetch.call_count, 1)
            self.assertIn("/nodes/pve-test/qemu/410/rrddata", fetch.call_args.args)
            clock.return_value += 181
            self.assertIn("Waiting", c.pbs_html())

    def test_comparison_and_coverage(self):
        spans = [[self.start - 1800, self.end, "lan"]]
        samples = c.pbs_intervals(self.rows, self.end, spans, "")
        self.assertEqual(samples[-1], (self.end, 1080000000, "lan"))
        with patch.object(c, "PBS_SUMMARY", (time.time(), samples)):
            page = c.pbs_html()
        self.assertIn("1.08 GB", page)
        self.assertIn("2 of 48", page)
        self.assertIn("Peak while on broadband", page)
        self.rows[-1]["netin"] = None
        self.assertEqual(len(c.pbs_intervals(self.rows, self.end, spans, "")), 1)
        with self.assertRaises(ValueError):
            c.pbs_intervals(self.rows + self.rows, self.end, spans, "")

    def test_missing_and_mixed_windows(self):
        a, b = self.start, self.end
        self.assertEqual(c.interval_path(a, b, [[a, b, "mobile"]], []), "mobile")
        self.assertEqual(c.interval_path(a, b, [[a + 60, b, "lan"]], []), "unknown")
        self.assertEqual(c.interval_path(a, b, [[a, a+120, "lan"], [b-120, b, "lan"]], []), "unknown")
        self.assertEqual(c.interval_path(a, b, [[a, a+600, "lan"], [a+660, b, "mobile"]], []), "mixed")
        stamp = datetime.datetime.fromtimestamp(a+900).strftime("%Y-%m-%d %H:%M:%S")
        samples = c.pbs_intervals(self.rows, b, [[a, b, "lan"]], stamp + " SWITCH ATTEMPT mobile")
        self.assertEqual(samples[-1][-1], "mixed")

    def test_compact_samples_break_on_gap_or_reboot(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(c, "PBS_OBSERVATIONS", tmp+"/spans.json"):
            c.observe_window(100, "mobile")
            self.assertEqual(c.observe_window(160, "mobile"), [[100, 160, "mobile"]])
            self.assertEqual(len(c.observe_window(300, "mobile")), 2)
            original = c.read
            with patch.object(c, "read") as reader:
                reader.side_effect = lambda name: "new-boot" if "boot_id" in name else original(name)
                self.assertEqual(len(c.observe_window(360, "mobile")), 3)
            self.assertEqual(c.observe_window(120000, "lan"), [[120000, 120000, "lan"]])

    def test_no_assumption_when_paths_differ(self):
        with patch.object(c, "host_path", return_value="LAN (broadband)"):
            for path, expected in (("LAN (broadband)", "lan"), ("MOBILE data", "unknown"),
                                   ("not seen", "unknown"), ("switching over", "mixed")):
                with patch.object(c, "pbs_path", return_value=path):
                    self.assertEqual(c.observed_path(), expected)


class WifiTest(unittest.TestCase):
    def setUp(self):
        saved = c.wpa, c.output, c.JOIN_TRIES, c.WPA_CONF
        self.addCleanup(lambda: (setattr(c, "wpa", saved[0]), setattr(c, "output", saved[1]),
                                 setattr(c, "JOIN_TRIES", saved[2]), setattr(c, "WPA_CONF", saved[3])))
        c.WPA_CONF, c.JOIN_TRIES = work + "/wpa.conf", 1
        c.wpa = lambda *a: "OK" if a[0] == "reconfigure" else ""
        c.output = lambda *a, **k: "1.1.1.1 dev vmbr0"
        with open(c.WPA_CONF, "w") as f:
            f.write("ctrl_interface=/x\n")

    def test_unescape(self):
        self.assertEqual(c.unescape(r"a\xc3\xa9\\b"), "a\u00e9\\b".encode())

    def test_config_is_injection_safe_and_replaces(self):
        old = 'ctrl_interface=/x\nnetwork={\n ssid="Home"\n psk="oldpassword"\n}\n'
        evil = b'x"\n}\nctrl_interface=/y'
        text = c.new_config(old, evil, 'pa"ss\\word1')
        self.assertIn("ssid=" + evil.hex(), text)
        self.assertNotIn("/y", text)
        self.assertNotIn("word1", text)
        replaced = c.new_config(old, b"Home", "newpassword")
        self.assertEqual(replaced.count("network={"), 1)
        self.assertNotIn("oldpassword", replaced)

    def test_new_password_keeps_priority(self):
        old = 'network={\n ssid="A"\n psk="aaaaaaaa"\n priority=110\n}\n'
        self.assertIn("priority=110", c.new_config(old, b"A", "cccccccc"))

    def test_failed_join_restores_config(self):
        self.assertIn("Could not connect", c.connect(b"Phone", "password123", True))
        with open(c.WPA_CONF) as f:
            self.assertEqual(f.read(), "ctrl_interface=/x\n")
        self.assertFalse(os.path.exists(work + "/hotspot-ssid"))

    def test_refuses_while_wifi_carries_traffic(self):
        for reply in ("1.1.1.1 dev " + c.WIF, ""):
            c.output = lambda *a, **k: reply
            self.assertIn("left alone", c.connect(b"Phone", "password123", False))
        c.output = lambda *a, **k: "x dev " + (c.WIF if a[-1] == "192.0.2.55" else "vmbr0")
        self.assertIn("left alone", c.connect(b"Phone", "password123", False, "192.0.2.55"))

    def test_indented_block_end_keeps_other_networks(self):
        old = 'network={\n ssid="A"\n psk="aaaaaaaa"\n }\nnetwork={\n ssid="B"\n psk="bbbbbbbb"\n}\n'
        text = c.new_config(old, b"A", "cccccccc")
        self.assertIn('ssid="B"', text)
        self.assertNotIn("aaaaaaaa", text)
        with self.assertRaises(ValueError):
            c.new_config('network={\n ssid="A"\n', b"A", "cccccccc")

    def test_error_midway_restores_config(self):
        def broken(*a):
            if a[0] == "select_network" or a[0] == "list_networks":
                raise OSError("boom")
            return "OK" if a[0] == "reconfigure" else ""
        c.wpa = broken
        with self.assertRaises(OSError):
            c.connect(b"Phone", "password123", False)
        with open(c.WPA_CONF) as f:
            self.assertEqual(f.read(), "ctrl_interface=/x\n")

    def test_success_keeps_the_chosen_network(self):
        calls = []
        def fake(*a):
            calls.append(a)
            if a[0] == "list_networks":
                return "0\tPhone\tany\t"
            if a[0] == "status":
                return "wpa_state=COMPLETED\nssid=Phone"
            return "OK"
        c.wpa, c.JOIN_TRIES = fake, 3
        self.assertIn("Connected", c.connect(b"Phone", "password123", False))
        self.assertNotIn(("enable_network", "all"), calls)
        c.change_request("auto")
        self.assertIn(("enable_network", "all"), calls)

    def test_names_are_escaped(self):
        self.assertNotIn("<script>", c.wifi_page("t", "", [(b"<script>", (-50, "wpa"))]))


if __name__ == "__main__":
    unittest.main()
