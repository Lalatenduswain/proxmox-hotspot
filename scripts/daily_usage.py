#!/usr/bin/env python3
"""Report the previous UTC day's Proxmox network usage on the local node."""

import argparse
import datetime as dt
from email.errors import HeaderParseError
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import format_datetime
import json
import math
import os
from pathlib import Path
import re
import socket
import subprocess
import sys

STEP = 1800
UTC = dt.timezone.utc


def fetch(path):
    output = subprocess.check_output(
        ["pvesh", "--noproxy", "get", path, "--timeframe", "week",
         "--cf", "AVERAGE", "--output-format", "json"],
        text=True,
        timeout=30,
    )
    rows = json.loads(output)
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or type(row.get("time")) is not int for row in rows
    ):
        raise ValueError("Unexpected RRD response")
    return rows


def totals(rows, day):
    start = int(dt.datetime.combine(day, dt.time(), UTC).timestamp())
    if not rows:
        return 0, 0, 0
    points = {row["time"]: row for row in rows}
    times = sorted(points)
    gaps = [b - a for a, b in zip(times, times[1:])]
    if (len(points) != len(rows) or any(t % STEP for t in times)
            or (gaps and math.gcd(*gaps) != STEP)):
        raise ValueError("Unexpected weekly sample spacing or duplicate timestamps")

    # RRD timestamps mark the end of each interval. Include the next midnight.
    received = sent = 0.0
    count = 0
    for end in range(start + STEP, start + 86401, STEP):
        row = points.get(end, {})
        pair = row.get("netin"), row.get("netout")
        if not all(type(rate) in (float, int) and math.isfinite(rate) and rate >= 0 for rate in pair):
            continue
        received += pair[0] * STEP
        sent += pair[1] * STEP
        count += 1
    return round(received), round(sent), count


def size(n):
    if n >= 10**9:
        return f"{n / 10**9:.2f} GB"
    if n >= 10**6:
        return f"{n / 10**6:.2f} MB"
    return f"{n:,} B"


def report(day, node, node_rows, vmid=None, guest_rows=None):
    sections = [f"Proxmox network usage for {day} (UTC)"]
    sources = [(f"Proxmox VE node {node}", node_rows)]
    if vmid is not None:
        sources.append((f"Proxmox Backup Server VM {vmid}", guest_rows))
    for title, rows in sources:
        received, sent, count = totals(rows, day)
        if not count:
            sections.append(f"{title}\nNo readings available.")
            continue
        section = (f"{title}\nReceived  {size(received)}\nSent      {size(sent)}"
                   f"\nTotal     {size(received + sent)}")
        if count < 48:
            section += f"\nPartial data ({count} of 48 half-hour intervals available)."
        sections.append(section)
    note = "These estimates use Proxmox half-hour averages. ISP billing may differ."
    if vmid is not None:
        note += " Host and guest totals can overlap. Guest traffic can include local transfers."
    sections.append(note)
    return "\n\n".join(sections)


def mail_address(var):
    value = os.environ.get(var, "")
    try:
        if not value.isascii():
            raise ValueError
        address = Address(addr_spec=value)
        if not address.domain or address.addr_spec.startswith("-"):
            raise ValueError
        return address
    except (HeaderParseError, ValueError):
        raise ValueError(f"{var} must contain one email address") from None


def deliver(day, body, sender, recipient, state_dir):
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = f"Proxmox network usage for {day} (UTC)"
    message["Date"] = format_datetime(dt.datetime.now(UTC))
    message.set_content(body)

    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker = state_dir / day.isoformat()
    try:
        with marker.open("x") as attempt:
            attempt.write("pending\n")
    except FileExistsError:
        if marker.read_text().strip() == "submitted":
            return 0
        print(f"Mail submission already attempted for {day}. Check the local mail log.", file=sys.stderr)
        return 1

    # A timeout may leave the submission queued. Keep its marker for manual review.
    subprocess.run(
        ["/usr/sbin/sendmail", "-oi", "-f", sender.addr_spec, recipient.addr_spec],
        input=message.as_bytes(),
        check=True,
        timeout=30,
    )
    marker.write_text("submitted\n")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "HOTSPOT_NODE defaults to the short hostname. Set HOTSPOT_PBS_VMID to include "
        "a local QEMU guest. Mail requires --send and HOTSPOT_REPORT_FROM and HOTSPOT_REPORT_TO."
    ))
    parser.add_argument("--send", action="store_true", help="submit the report once using local sendmail")
    args = parser.parse_args()
    node = os.environ.get("HOTSPOT_NODE") or socket.gethostname().split(".", 1)[0]
    vmid = os.environ.get("HOTSPOT_PBS_VMID", "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", node):
        parser.error("HOTSPOT_NODE must be a short Proxmox node name")
    if vmid and not re.fullmatch(r"[1-9][0-9]{2,8}", vmid):
        parser.error("HOTSPOT_PBS_VMID must be a Proxmox VM ID or empty")
    if args.send:
        try:
            sender = mail_address("HOTSPOT_REPORT_FROM")
            recipient = mail_address("HOTSPOT_REPORT_TO")
        except ValueError as error:
            parser.error(str(error))

    day = dt.datetime.now(UTC).date() - dt.timedelta(days=1)
    base_path = f"/nodes/{node}"
    try:
        node_rows = fetch(f"{base_path}/rrddata")
        guest_rows = fetch(f"{base_path}/qemu/{vmid}/rrddata") if vmid else None
        body = report(day, node, node_rows, vmid or None, guest_rows)
    except (subprocess.SubprocessError, OSError, ValueError, OverflowError) as error:
        print(f"Could not read Proxmox usage: {error}", file=sys.stderr)
        return 1

    if not args.send:
        print(body)
        return 0

    state_dir = Path(os.environ.get("STATE_DIRECTORY") or "/var/lib/hotspot-daily-usage")
    try:
        return deliver(day, body, sender, recipient, state_dir)
    except (subprocess.SubprocessError, OSError) as error:
        print(f"Mail submission failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
