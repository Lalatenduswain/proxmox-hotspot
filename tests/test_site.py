import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("site_config", ROOT/"scripts/site.py")
site = importlib.util.module_from_spec(spec)
spec.loader.exec_module(site)
EXAMPLE = (ROOT/"examples/site.env.example").read_text()


class InstallTests(unittest.TestCase):
    def test_examples_are_disarmed(self):
        cfg = site.parse(EXAMPLE)
        self.assertEqual(cfg["HOTSPOT_ENABLE"], "0")
        self.assertEqual(cfg["HOTSPOT_PROBES"], "0")
        self.assertEqual(cfg["HOTSPOT_PBS_VMID"], "")

    def test_malformed_site_settings(self):
        for bad in [EXAMPLE.replace("wlan0", "vmbr0"), EXAMPLE.replace("eno1", "wlan0"),
                    EXAMPLE.replace("8099", "0"), EXAMPLE.replace("192.0.2.1", "invalid"),
                    EXAMPLE+"HOTSPOT_ENABLE=1\n", EXAMPLE+"UNEXPECTED=value\n",
                    EXAMPLE.replace("HOTSPOT_PBS_IP=", "HOTSPOT_PBS_IP=192.0.2.3")]:
            with self.assertRaises(ValueError):
                site.parse(bad)

    def test_route_preconditions(self):
        cfg = site.parse(EXAMPLE)
        good = dict(dev="vmbr0", gateway="192.0.2.1")
        site.check_routes(cfg, [good], [good])
        for defaults, actual in [([], []), ([good, good], [good]), ([dict(good, metric=100)], [good]),
                                 ([good], [dict(good, dev="wlan0")]), ([dict(good, gateway="192.0.2.5")], [good])]:
            with self.assertRaises(ValueError):
                site.check_routes(cfg, defaults, actual)

    def test_install_stages_without_activation_or_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp)/"stage"
            cmd = ["bash", str(ROOT/"install.sh"), "--stage", str(stage)]
            subprocess.run(cmd, check=True, capture_output=True)
            self.assertNotEqual(subprocess.run(cmd, capture_output=True).returncode, 0)
            folder = stage/"etc/hotspot-console"
            self.assertEqual([p.name for p in folder.iterdir()], ["site.env"])
            self.assertEqual((folder/"site.env").stat().st_mode & 0o777, 0o600)
            self.assertEqual((folder/"site.env").read_text(), EXAMPLE)
            self.assertTrue(os.access(stage/"usr/local/sbin/hotspot-failover.sh", os.X_OK))
            self.assertFalse(any(p.is_symlink() for p in stage.rglob("*")))

    def test_demo_has_no_actions_or_real_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.check_output([sys.executable, "-IB", str(ROOT/"scripts/demo.py")],
                                             text=True, env={"PATH": "/nonexistent", "CONSOLE_DIR": tmp})
            self.assertFalse(list(Path(tmp).iterdir()))
            self.assertIn("340 GB remaining", result)
            self.assertIn("Fictional data", result)
            self.assertIn("Switching history", result)
            self.assertNotIn("<form", result)
            self.assertNotIn("href=/", result)
            self.assertNotIn("http-equiv=refresh", result)

    def test_release_check_rejects_private_or_unexpected_files(self):
        import shutil
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp)/"source"
            import runpy
            for name in runpy.run_path(str(ROOT/"scripts/release_check.py"))["FILES"]:
                (sample/name).parent.mkdir(exist_ok=True, parents=True)
                shutil.copyfile(ROOT/name, sample/name)
            cmd = [sys.executable, "-IB", str(sample/"scripts/release_check.py")]
            subprocess.run(cmd, check=True, capture_output=True)
            for filename in ("dashboard.gif", "dashboard.png"):
                asset = sample/"docs/images"/filename
                original = asset.read_bytes()
                asset.write_bytes(original + b"changed")
                result = subprocess.run(cmd, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"unreviewed dashboard media", result.stderr)
                asset.write_bytes(original)
            license_path = sample/"LICENSE"
            notice = license_path.read_bytes()
            license_path.unlink()
            self.assertNotEqual(subprocess.run(cmd, capture_output=True).returncode, 0)
            license_path.write_text("MIT License")
            self.assertNotEqual(subprocess.run(cmd, capture_output=True).returncode, 0)
            license_path.write_bytes(notice)
            unlisted = sample/"hidden.local"
            unlisted.write_text("test-only value")
            self.assertNotEqual(subprocess.run(cmd, capture_output=True).returncode, 0)
            unlisted.unlink()
            target = sample/"README.md"
            target.write_text(".".join(["192", "168", "66", "5"]))
            self.assertNotEqual(subprocess.run(cmd, capture_output=True).returncode, 0)
            target.unlink()
            target.symlink_to(sample/"SECURITY.md")
            self.assertNotEqual(subprocess.run(cmd, capture_output=True).returncode, 0)

    def test_private_setup_refuses_to_replace_account(self):
        import contextlib
        import io
        import runpy
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"CONSOLE_DIR": tmp}):
            setup = runpy.run_path(str(ROOT/"console/hotspot-console.py"))["setup"]
            private = Path(tmp)/"auth.json"
            mask = os.umask(0o077)
            try:
                with patch("sys.stdin.isatty", return_value=True), contextlib.redirect_stdout(io.StringIO()), \
                     patch("sys.stdout.isatty", return_value=True), patch("getpass.getpass", return_value="fixture-only-password"):
                    setup()
                    original = private.read_bytes()
                    with self.assertRaises(SystemExit):
                        setup()
                    self.assertEqual(private.read_bytes(), original)
                    for path in [private, Path(tmp)/"key.pem"]:
                        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                    subprocess.run(["openssl", "x509", "-in", str(Path(tmp)/"cert.pem"),
                                    "-noout", "-checkip", "127.0.0.1"], check=True, capture_output=True)
            finally:
                os.umask(mask)
