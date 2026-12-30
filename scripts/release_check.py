#!/usr/bin/env python3
"""Check an explicit source allowlist. Never print matched private values."""
import argparse
import hashlib
from pathlib import Path
import re
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
FILES = set("""
.gitignore LICENSE README.md SECURITY.md install.sh
console/hotspot-console.py console/test_console.py console/test_quota.py
docs/DAILY-REPORT.md docs/FAILOVER.md docs/OPERATIONS.md
examples/site.env.example examples/usage.json host/hotspot-failover.sh
packaging/hotspot-console.service packaging/hotspot-failover.service
packaging/hotspot-failover.timer packaging/wpa-hotspot.service
scripts/daily_usage.py scripts/demo.py scripts/release_check.py scripts/site.py scripts/test.sh
tests/test_daily_usage.py tests/test_failover.sh tests/test_site.py
""".split())
# Only these reviewed captures with fictional data may ship as binary files.
MEDIA = {
    "docs/images/dashboard.gif": "9f4c81a2e8126ac8778f065d0080336bbf993321e71c5d707c7b6c5bfa4a719a",
    "docs/images/dashboard.png": "0a805da90cd8b69db98ef5faf962c896a32c58c32b8623ae6917db75a3c0e771",
}
FILES.update(MEDIA)
RULES = {
    "private IPv4": r"(?<![.\d])(?:10\.\d+|192\.168|172\.(?:1[6-9]|2\d|3[01])|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))\.\d+\.\d+\b",
    "device address": r"\bwlx[0-9a-f]{12}\b|\b(?!02:00:00:00:00:01\b)(?:[a-f0-9]{2}:){5}[a-f0-9]{2}\b",
    "private directory": r"/(?:home|Users)/[\w.-]+/",
    "mail identity": r"[\w.+-]+@(?!example\.invalid\b)[\w.-]+\.[a-z]{2,}",
    "private key": r"-----BEGIN (?:OPENSSH |RSA |EC |ENCRYPTED )?PRIVATE KEY-----",
    "access token": r"\b(?:gh[pousr]_[\w-]{26,}|github_pat_[\w-]{40,}|AKIA[A-Z0-9]{16}|sk-[\w-]{26,}|xox[baprs]-[\w-]{15,}|AIza[\w-]{35})\b",
    "saved Wi-Fi key": r'(?m)^\s*psk\s*=\s*(?:[a-f0-9]{64}|"[^"\n]{8,}")',
    "stored secret": r'"(?:totp|api_key|access_token|refresh_token|client_secret|password)"\s*:\s*"[^"\s]{12,}"',
}


def inspect(root, staged=False):
    expected = FILES.copy()
    found = set()
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if rel.parts[0] == ".git":
            continue
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError("Unexpected symlink or special file")
        if path.is_file():
            found.add(rel.as_posix())
    if found != expected:
        raise ValueError(f"Unexpected file set. Extra files: {len(found-expected)}. Missing files: {len(expected-found)}.")
    if staged:
        names = subprocess.check_output(["git", "ls-files", "-z"], cwd=root).decode().split("\0")
        if set(names[:-1]) != expected:
            raise ValueError("Git index differs from allowlist")
    files = {}
    for name in sorted(expected):
        path = root/name
        data = path.read_bytes()
        if staged:
            record = subprocess.check_output(["git", "ls-files", "--stage", "--", name], cwd=root)
            if not record.startswith((b"100644 ", b"100755 ")) or data != subprocess.check_output(
                    ["git", "show", ":"+name], cwd=root):
                raise ValueError(f"Staged file mismatch: {name}")
        if name in MEDIA:
            if hashlib.sha256(data).hexdigest() != MEDIA[name]:
                raise ValueError(f"{name}: unreviewed dashboard media")
            files[name] = data
            continue
        if b"\0" in data or len(data) > 400000:
            raise ValueError(f"{name}: binary or oversized file")
        text = data.decode("utf-8")
        if name == "LICENSE" and not (text.startswith("MIT License\n\nCopyright (c) ")
                                      and "Permission is hereby granted, free of charge" in text
                                      and text.rstrip().endswith("SOFTWARE.")):
            raise ValueError("Expected the MIT license and a copyright notice")
        for reason, pattern in RULES.items():
            if re.search(pattern, text, re.I):
                raise ValueError(f"{name}: possible {reason}")
        if name.endswith(".md"):
            for link in re.findall(r"\]\(([^)#]+)", text):
                if not link.startswith("https://") and not (path.parent/link).is_file():
                    raise ValueError(f"{name}: missing local link")
        files[name] = data
    return files


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--staged", action="store_true", help="also compare every file with the Git index")
    parser.add_argument("--zip", type=Path, help="write a new ZIP outside this tree")
    args = parser.parse_args()
    files = inspect(ROOT, args.staged)
    print(f"Checked {len(files)} distribution files. Review the content and publication identity manually.")
    if args.zip:
        if args.zip.resolve().is_relative_to(ROOT):
            raise ValueError("Choose an archive destination outside the source tree")
        with zipfile.ZipFile(args.zip, "x") as archive:
            for name, data in files.items():
                entry = zipfile.ZipInfo("proxmox-hotspot/"+name)
                entry.create_system = 3
                entry.external_attr = (0o100755 if name.endswith(".sh") else 0o100644) << 16
                archive.writestr(entry, data, compress_type=zipfile.ZIP_DEFLATED)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(str(error))
