#!/usr/bin/env python3
"""Check local configuration, enroll a dedicated radio or preview the watchdog."""
import getpass
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

CONF = Path("/etc/hotspot-console")
WATCH = "/usr/local/sbin/hotspot-failover.sh"
KEYS = set("HOTSPOT_WIRED HOTSPOT_LAN_PORT HOTSPOT_WIFI HOTSPOT_GATEWAY HOTSPOT_NODE "
           "HOTSPOT_PBS_VMID HOTSPOT_PBS_IP HOTSPOT_PROBES HOTSPOT_ENABLE CONSOLE_PORT".split())


def require(ok, message):
    if not ok:
        raise ValueError(message)


def parse(text):
    cfg = {}
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        require(key in KEYS and key not in cfg and sep and re.fullmatch(r"[a-zA-Z0-9._-]*", value),
                "Unknown, duplicate or invalid site setting. Use the plain example format.")
        cfg[key] = value
    require(set(cfg) == KEYS, "Missing settings. Compare site.env with the example.")
    for key in ("HOTSPOT_WIRED", "HOTSPOT_LAN_PORT", "HOTSPOT_WIFI"):
        require(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}", cfg[key]) and cfg[key] != "lo", "Invalid " + key)
    require(cfg["HOTSPOT_WIFI"] not in (cfg["HOTSPOT_WIRED"], cfg["HOTSPOT_LAN_PORT"]), "Wi-Fi must be dedicated")
    for key in ("HOTSPOT_ENABLE", "HOTSPOT_PROBES"):
        require(cfg[key] in ("0", "1"), "Use 0 or 1 for " + key)
    require(1024 <= int(cfg["CONSOLE_PORT"]) <= 65535, "Invalid console port")
    require(re.fullmatch(r"(?:[a-zA-Z0-9][a-zA-Z0-9-]{0,62})?", cfg["HOTSPOT_NODE"]), "Use a short node name")
    vm = cfg["HOTSPOT_PBS_VMID"]
    require(not vm or re.fullmatch(r"[1-9][0-9]{2,8}", vm), "Invalid PBS VM ID")
    gateway = ipaddress.IPv4Address(cfg["HOTSPOT_GATEWAY"])
    require(not (gateway.is_multicast or gateway.is_loopback or gateway.is_unspecified), "Invalid gateway")
    if cfg["HOTSPOT_PBS_IP"]:
        require(vm and ipaddress.IPv4Address(cfg["HOTSPOT_PBS_IP"]), "Specify PBS VM ID with the private IP")
    return cfg


def get_json(*args):
    return json.loads(subprocess.check_output(["ip", "-j", "-4", *args], text=True, timeout=5))


def check_routes(cfg, defaults, selected):
    require(len(defaults) == 1 and len(selected) == 1, "Expected a single IPv4 default route and selected route")
    require(defaults[0].get("metric", 0) == 0, "Primary default must have metric zero")
    for route in (defaults[0], selected[0]):
        require(route.get("dev") == cfg["HOTSPOT_WIRED"] and route.get("gateway") == cfg["HOTSPOT_GATEWAY"],
                "Wired gateway or interface does not match the live route")


def enroll():
    require(not (CONF/"wpa.conf").exists() and not (CONF/"hotspot-ssid").exists(), "Already enrolled")
    require(sys.stdin.isatty(), "Use a local interactive terminal")
    ssid = input("Backup SSID (printable ASCII, 1–32 bytes): ")
    require(re.fullmatch(r"[ -~]{1,32}", ssid) and ssid.strip() == ssid and not set(ssid) & {'"', chr(92)},
            "Use a simple printable SSID")
    phrase = getpass.getpass("WPA2 passphrase: ")
    require(re.fullmatch(r"[ -~]{8,63}", phrase) and phrase == getpass.getpass("Repeat: "), "Invalid or mismatched passphrase")
    key = hashlib.pbkdf2_hmac("sha1", phrase.encode(), ssid.encode(), 4096, 32).hex()
    os.umask(0o077)
    with (CONF/"wpa.conf").open("x") as f:
        f.write("ctrl_interface=/run/wpa_supplicant-hotspot\nnetwork={\n ssid=" +
                ssid.encode().hex() + "\n psk=" + key + "\n scan_ssid=1\n priority=60\n}\n")
    with (CONF/"hotspot-ssid").open("x") as f:
        f.write(ssid + "\n")
    print("Network saved privately. Association is still stopped.")


def main(action):
    require(action in ("check", "radio", "enroll", "dry-run"), "Usage: site.py check|radio|enroll|dry-run")
    for f in (CONF, CONF/"site.env"):
        require(not f.is_symlink() and f.stat().st_uid == 0 and not f.stat().st_mode & 0o077, "Unsafe ownership or permissions on " + str(f))
    cfg = parse((CONF/"site.env").read_text())
    for key in ("HOTSPOT_WIRED", "HOTSPOT_LAN_PORT"):
        require((Path("/sys/class/net")/cfg[key]).is_dir(), "Device missing for " + key)
    if action == "check":
        print("Monitor configuration valid. Route changes require separate arming.")
        return
    for cmd in ("dhclient", "ip", "ping", "iw", "wpa_cli", "wpa_supplicant", "flock", "awk"):
        require(shutil.which(cmd), "Missing command " + cmd)
    wifi = cfg["HOTSPOT_WIFI"]
    net = Path("/sys/class/net") / wifi
    require((net/"phy80211").exists() and not (net/"master").exists(), "Expected an unbridged wireless adapter")
    if action == "radio":
        if not (CONF/"armed").exists():
            require(not any(item.get("addr_info") for item in get_json("addr", "show", "dev", wifi)),
                    "Dedicated radio already has IPv4 configuration")
        return
    require(not (CONF/"armed").exists(), "Already armed. Follow recovery instructions first.")
    check_routes(cfg, get_json("route", "show", "default"), get_json("route", "get", "9.9.9.9"))
    require(not any(item.get("addr_info") for item in get_json("addr", "show", "dev", wifi)), "Expected a dedicated adapter with no IPv4 address")
    if action == "enroll":
        enroll()
        return
    status = subprocess.check_output(["wpa_cli", "-p", "/run/wpa_supplicant-hotspot", "-i", wifi, "status"], text=True, timeout=5)
    require("wpa_state=COMPLETED" in status.splitlines(), "Association is incomplete")
    require((CONF/"wpa.conf").is_file() and (CONF/"hotspot-ssid").is_file(), "Missing enrollment")
    subprocess.run([WATCH, "--dry-run"], env=dict(cfg, PATH="/usr/sbin:/usr/bin:/sbin:/bin"), check=True)
    print("Dry run complete. Lease acquisition and backup connectivity are still untested.")


if __name__ == "__main__":
    try:
        main(sys.argv[1] if len(sys.argv) == 2 else "")
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
