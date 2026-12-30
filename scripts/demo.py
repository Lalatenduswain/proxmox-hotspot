#!/usr/bin/env python3
"""Write a self-contained HTML preview using fictional values only."""
import datetime as dt
import json
import os
from pathlib import Path
import re
import runpy
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def render(folder):
    os.environ.update(CONSOLE_DIR=folder, HOTSPOT_STATE_DIR=folder, HOTSPOT_LOG=folder+"/events",
                      HOTSPOT_WIFI="wlan0", HOTSPOT_WIRED="vmbr0", HOTSPOT_NODE="example-node",
                      HOTSPOT_PBS_VMID="410", HOTSPOT_GATEWAY="192.0.2.1", CONSOLE_PORT="8099")
    app = runpy.run_path(str(ROOT/"console/hotspot-console.py"))["main_page"].__globals__
    data = json.loads((ROOT/"examples/usage.json").read_text())
    today = dt.date.today()
    days = [(today - dt.timedelta(days=i)).isoformat() for i in reversed(range(7))]
    end = (today + dt.timedelta(days=12)).isoformat()
    for day, left in zip((days[-3], days[-1]), data["balance_gb"]):
        app["save_quota"](dict(plan=data["plan_gb"], left=left, asof=day, end=end))
    def sample(key):
        return {"days": dict(zip(days, data[key])), "since": days[0]}, ""
    app["update_usage"] = lambda: {"lan": sample("lan"), "mob": sample("wifi")}
    app["output"] = lambda *a, **k: ""
    rows = [("Proxmox VE internet", "LAN (broadband)"), ("Backup server (PBS) internet", "Path not configured"),
            ("Wi-Fi network", "Example hotspot"), ("Signal", "-62 dBm"), ("Hotspot readiness", "Connected · internet unverified")]
    log = (days[-2] + " 13:15:00 SWITCH CONFIRMED mobile observed=wlan0 probe=ok\n" +
           days[-2] + " 14:30:00 SWITCH CONFIRMED lan observed=vmbr0 probe=ok")
    body = app["main_page"]("preview", rows, False, False, app["usage_html"](), app["addresses_html"](), log)
    body = body.replace("<meta http-equiv=refresh content=30>", "").replace("Dashboard refreshes every 30 seconds", "Offline preview")
    body = re.sub(r' href=/[^ >]*', ' aria-disabled=true', body)
    body = body.replace("</nav>", "</nav><strong>Offline preview · Fictional data · Network actions disabled</strong>")
    page = (app["PAGE"] % body).replace("href=/>", "href='#top'>").replace("<header>", "<header id=top>")
    return page.replace("</html>", "<script>" + app["PAGE_JS"] + "</script></html>")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work:
        print(render(work))
