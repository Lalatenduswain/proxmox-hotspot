#!/usr/bin/env python3
"""Small web console for the hotspot failover. Standard library only.

It never changes routes itself: it sets or clears a flag in /run/hotspot and
runs hotspot-failover.sh, which stays the single writer.

  hotspot-console.py setup   create password, TOTP secret and TLS certificate
  hotspot-console.py serve   run the web server
"""
import base64, contextlib, datetime, fcntl, getpass, hashlib, hmac, html, http.server, ipaddress, json, os, re
import secrets, socketserver, ssl, struct, subprocess, sys, threading, time, urllib.parse
from decimal import Decimal
import math
import socket

CONF_DIR = os.environ.get("CONSOLE_DIR", "/etc/hotspot-console")
STATE = os.environ.get("HOTSPOT_STATE_DIR", "/run/hotspot")
LOG = os.environ.get("HOTSPOT_LOG", "/var/log/hotspot-failover.log")
SCRIPT = os.environ.get("HOTSPOT_SCRIPT", "/usr/local/sbin/hotspot-failover.sh")
WIF = os.environ.get("HOTSPOT_WIFI", "wlan0")
WIRED = os.environ.get("HOTSPOT_WIRED", "vmbr0")
LAN_PORT = os.environ.get("HOTSPOT_LAN_PORT", WIRED)
GATEWAY = os.environ.get("HOTSPOT_GATEWAY", "")
PORT = int(os.environ.get("CONSOLE_PORT", "8099"))
NODE = os.environ.get("HOTSPOT_NODE") or socket.gethostname().split(".")[0]
VMID = os.environ.get("HOTSPOT_PBS_VMID", "")
PROBES = os.environ.get("HOTSPOT_PROBES") == "1"
WPA_CONF = os.environ.get("HOTSPOT_CONF", CONF_DIR + "/wpa.conf")
WPA_CTRL = os.environ.get("HOTSPOT_WPA_CTRL", "/run/wpa_supplicant-hotspot")
SCAN_WAIT, JOIN_TRIES = 6, 20
NETS = [ipaddress.ip_network("127.0.0.0/8")]


def armed():
    return os.environ.get("HOTSPOT_ENABLE") == "1" and os.path.isfile(CONF_DIR + "/armed") and not os.path.islink(CONF_DIR + "/armed")


SESSIONS, FAILS, USED_CODES = {}, {}, {}
SESSION_TTL, LOCK_AFTER, LOCK_SECONDS = 1800, 5, 900
LOGIN_LOCK = threading.Lock()  # one attempt at a time, so limits cannot be raced


def hash_password(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1).hex()


def totp(secret, step):
    mac = hmac.new(base64.b32decode(secret), struct.pack(">Q", step), "sha1").digest()
    off = mac[-1] & 15
    return "%06d" % ((struct.unpack(">I", mac[off:off + 4])[0] & 0x7FFFFFFF) % 10**6)


def check_login(conf, password, code, now):
    good = hmac.compare_digest(hash_password(password, bytes.fromhex(conf["salt"])), conf["hash"])
    step = int(now // 30)
    for s in (step - 1, step, step + 1):
        if hmac.compare_digest(totp(conf["totp"], s), code) and s not in USED_CODES and good:
            USED_CODES[s] = now
            return True
    return False


def setup():
    os.makedirs(CONF_DIR, mode=0o700, exist_ok=True)
    os.umask(0o077)
    if os.stat(CONF_DIR).st_mode & 0o077 or os.path.islink(CONF_DIR):
        sys.exit("Use a private configuration directory with mode 0700.")
    if any(os.path.lexists(CONF_DIR + "/" + name) for name in ("auth.json", "cert.pem", "key.pem")):
        sys.exit("Authentication is already configured. See the recovery guide.")
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        sys.exit("Run setup at a private interactive terminal.")
    password = getpass.getpass("New console password (12+ characters): ")
    if len(password) < 12 or password != getpass.getpass("Repeat it: "):
        sys.exit("Too short or did not match; nothing changed.")
    salt, secret = os.urandom(16), base64.b32encode(os.urandom(20)).decode()
    path = os.path.join(CONF_DIR, "auth.json")
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        json.dump({"salt": salt.hex(), "hash": hash_password(password, salt), "totp": secret}, f)
    print("Add this private setup key to your authenticator app:", secret)
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "825",
                    "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost", "-keyout", CONF_DIR + "/key.pem",
                    "-out", CONF_DIR + "/cert.pem"], check=True, capture_output=True)
    os.chmod(CONF_DIR + "/key.pem", 0o600)
    print("Done. Restart the service: systemctl restart hotspot-console")


def read(path, default=""):
    try:
        with open(path, errors="replace") as f:
            return f.read().strip()
    except OSError:
        return default


def output(*cmd, timeout=8):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


WIFI_STATS = os.environ.get("HOTSPOT_WIFI_STATS", f"/sys/class/net/{WIF}/statistics")
# Physical port of vmbr0. The bridge's own counters miss switched guest traffic.
LAN_STATS = os.environ.get("HOTSPOT_LAN_STATS", f"/sys/class/net/{LAN_PORT}/statistics")
USAGE_LOCK = threading.Lock()


def usage_pair(value):
    return isinstance(value, list) and len(value) == 2 and all(type(n) is int and n >= 0 for n in value)


def sample_interface(stats, filename):
    """Keep independent baselines, including the original Wi-Fi history format."""
    path = CONF_DIR + "/" + filename
    with USAGE_LOCK:
        try:
            with open(path) as f:
                data = json.load(f)
        except FileNotFoundError:
            data = {}
        if not isinstance(data, dict) or not isinstance(data.get("since", ""), str):
            raise ValueError("Invalid history")
        days = data.setdefault("days", {})
        if (not isinstance(days, dict) or not all(usage_pair(pair) for pair in days.values())
                or ("last" in data and not usage_pair(data["last"]))):
            raise ValueError("Invalid counters")
        counters = [read(stats + "/" + n + "_bytes") for n in ("rx", "tx")]
        if not all(c.isdigit() for c in counters):
            return data, "Counters unavailable. Showing recorded usage only."
        now, last = [int(c) for c in counters], data.get("last")
        boot = read("/proc/sys/kernel/random/boot_id")
        index = read(os.path.join(stats, "..", "ifindex"))
        day = datetime.date.today().isoformat()
        if last is not None:
            reset = data.get("boot") != boot or data.get("index", index) != index
            old = days.get(day, [0, 0])
            for i in (0, 1):
                old[i] += now[i] if reset or now[i] < last[i] else now[i] - last[i]
            days[day] = old
        data.update(last=now, boot=boot, index=index, since=data.get("since") or day)
        write_private(path, json.dumps(data))
        return data, "" if last is not None else "Waiting for the next reading."


def update_usage():
    readings = {}
    for link, stats, filename in (("lan", LAN_STATS, "lan-usage.json"),
                                  ("mob", WIFI_STATS, "usage.json")):
        try:
            readings[link] = sample_interface(stats, filename)
        except (OSError, ValueError):
            readings[link] = {}, "Usage history unavailable."
    return readings


def size(n):
    if n < 1000:
        return "%d B" % n
    if n < 1e6:
        return "%.1f kB" % (n / 1e3)
    return "%.2f GB" % (n / 1e9) if n >= 1e9 else "%.1f MB" % (n / 1e6)


def usage_card(link, title, note, data, message):
    days = data.get("days", {})
    today = datetime.date.today()
    month = [k for k in days if k.startswith(today.strftime("%Y-%m-"))]
    rows = [("Today", [today.isoformat()]), ("Yesterday", [(today - datetime.timedelta(days=1)).isoformat()]),
            ("This month", month)]
    table = []
    for name, keys in rows:
        values = [days[k] for k in keys if k in days]
        if values:
            down, up = map(sum, zip(*values))
            cells = "<td>%s</td><td>%s</td><td><b>%s</b></td>" % (size(down), size(up), size(down + up))
        else:
            cells = "<td colspan=3>No readings</td>"
        table.append("<tr><th scope=row>%s</th>%s</tr>" % (name, cells))
    week = [today - datetime.timedelta(days=i) for i in range(6, -1, -1)]
    sizes = [sum(days.get(d.isoformat(), [])) for d in week]
    top = max(sizes + [1])
    chart = "".join("<div class=col><span>%s</span><i style=height:%d%%></i>%s</div>"
                    % (size(n) if d.isoformat() in days else "–", max(1, round(70 * n / top)) if n else 0,
                       d.strftime("%a")) for d, n in zip(week, sizes))
    since = "Tracking since %s. " % html.escape(data["since"]) if data.get("since") else ""
    return ("<section class='card usage %s'><h2>%s%s</h2>"
            "<div class=usage-now><strong>%s</strong> today</div><div class=chart>%s</div>"
            "<table><thead><tr><th>Period<th>Down<th>Up<th>Total</thead><tbody>%s</tbody></table>"
            "<p class=sub>%s%s</p>%s</section>"
            % (link, icon("cable" if link == "lan" else "phone"), title,
               size(sizes[-1]) if today.isoformat() in days else "—", chart, "".join(table), since, note,
               "<strong>%s</strong>" % message if message else ""))


def usage_html():
    readings = update_usage()
    return ("<div class=usage-grid id=usage>" +
            usage_card("lan", "LAN data usage", "Wired port traffic includes guests and local transfers. "
                       "Your ISP may count less.", *readings["lan"]) +
            usage_card("mob", "Mobile data used by the Wi-Fi adapter",
                       "Your phone's own figure may differ.", *readings["mob"]) + "</div>")


def sample_usage():
    while True:
        update_usage()
        time.sleep(60)


ROUTE_TARGET = "9.9.9.9"  # Exclude the watchdog’s temporary 1.1.1.1/32 probe route.
PBS_LINK_IP = os.environ.get("HOTSPOT_PBS_IP", "")  # PBS's private link to this host


def host_path():
    route = output("ip", "route", "get", ROUTE_TARGET)
    if " dev %s " % WIF in route:
        return "MOBILE data"
    return "LAN (broadband)" if f" dev {WIRED} " in route else "no internet route"


def pbs_path():
    """Which uplink PBS's live connections actually leave through."""
    if not VMID or not PBS_LINK_IP:
        return "Path not configured"
    mobile_addr = re.findall(r"inet ([\d.]+)", output("ip", "-4", "-o", "addr", "show", "dev", WIF))
    lan_addr = re.findall(r"inet ([\d.]+)", output("ip", "-4", "-o", "addr", "show", "dev", WIRED))
    seen = set()
    for line in output("conntrack", "-L", "-s", PBS_LINK_IP).splitlines():
        replies = re.findall(r"dst=(\S+)", line)
        if len(replies) == 2 and replies[1] != PBS_LINK_IP:
            if replies[1] in mobile_addr and replies[1] not in lan_addr:
                seen.add("MOBILE data")
            elif replies[1] in lan_addr and replies[1] not in mobile_addr:
                seen.add("LAN (broadband)")
            else:
                seen.add("unknown PBS route")
    if len(seen) > 1:
        return "switching over"
    return seen.pop() if seen else "not seen through this host (PBS off, or going out by LAN directly)"


# Keep the VM's traffic and route observations separate. A complete window with
# matching evidence means the transfer coincided with that path, not ISP usage.
PBS_STEP = 1800
PBS_OBSERVATIONS = CONF_DIR + "/pbs-paths.json"
PBS_SUMMARY = None


def observed_path():
    host, guest = host_path(), pbs_path()
    if guest == "switching over":
        return "mixed"
    if host != guest:
        return "unknown"
    return {"LAN (broadband)": "lan", "MOBILE data": "mobile"}.get(guest, "unknown")


def observe_window(now, path):
    """Compress consecutive minute samples. Never bridge a missing minute or a reboot."""
    try:
        data = json.loads(read(PBS_OBSERVATIONS) or "{}")
        spans = data["spans"]
        if not isinstance(spans, list) or not all(
                type(a) is int and type(b) is int and a <= b <= now and
                label in ("lan", "mobile", "mixed", "unknown") for a, b, label in spans):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        spans, data = [], {}
    boot = read("/proc/sys/kernel/random/boot_id")
    spans = [span for span in spans if span[1] >= now - 26 * 3600]
    if (spans and boot and boot == data.get("boot") and spans[-1][2] == path
            and 0 <= now - spans[-1][1] <= 90):
        spans[-1][1] = now
    else:
        spans.append([now, now, path])
    write_private(PBS_OBSERVATIONS, json.dumps({"boot": boot, "spans": spans}))
    return spans


def switch_times(log):
    for line in log.splitlines():
        if not re.match(r"^.{19} (SWITCH |FAILOVER |RECOVER:|FAILSAFE:)", line):
            continue
        try:
            yield int(datetime.datetime.fromisoformat(line[:19]).timestamp())
        except (ValueError, OverflowError, OSError):
            continue


def interval_path(start, end, spans, switches):
    if any(start < t <= end for t in switches):
        return "mixed"
    seen = {label for a, b, label in spans if a < end and b > start}
    if "mixed" in seen or {"mobile", "lan"} <= seen:
        return "mixed"
    if len(seen) == 1:
        for a, b, label in spans:
            if a <= start and b >= end:
                return label
    return "unknown"


def pbs_intervals(rows, now, spans, log):
    """Weekly Proxmox averages are bytes/second, timestamped at interval end."""
    end = now // PBS_STEP * PBS_STEP
    switches = list(switch_times(log))
    points = {}
    if not isinstance(rows, list) or len(rows) < 2:
        raise ValueError("Missing VM history")
    for row in rows:
        t = row["time"]
        if type(t) is not int or t % PBS_STEP or t in points:
            raise ValueError("Unexpected VM history")
        points[t] = row
    if not any(t - PBS_STEP in points for t in points):
        raise ValueError("Unexpected sample spacing")
    result = []
    for t in range(end - 47 * PBS_STEP, end + 1, PBS_STEP):
        row = points.get(t, {})
        pair = row.get("netin"), row.get("netout")
        if not all(type(v) in (float, int) and math.isfinite(v) and v >= 0 for v in pair):
            continue
        link = interval_path(t - PBS_STEP, t, spans, switches)
        result.append((t, round(sum(pair) * PBS_STEP), link))
    return result


def sample_pbs():
    global PBS_SUMMARY
    next_fetch = 0
    rows = []
    while True:
        try:
            path = observed_path()
            now = int(time.time())
            spans = observe_window(now, path)
            if time.monotonic() >= next_fetch:
                next_fetch = time.monotonic() + 300
                rows = json.loads(output("pvesh", "--noproxy", "get", f"/nodes/{NODE}/qemu/{VMID}/rrddata",
                                         "--timeframe", "week", "--cf", "AVERAGE",
                                         "--output-format", "json", timeout=20) or "[]")
            PBS_SUMMARY = now, pbs_intervals(rows, now, spans, read(LOG))
        except (OSError, KeyError, ValueError, TypeError, OverflowError):
            PBS_SUMMARY = None
            rows = []
        time.sleep(60)


def pbs_html():
    if not VMID:
        return ""
    title = "<section class='card pbs'><h2>PBS traffic by connection · last 24 hours</h2>"
    snapshot = PBS_SUMMARY
    if not snapshot or not snapshot[1] or time.time() - snapshot[0] > 180:
        return title + "<p>Waiting for recent Proxmox traffic readings.</p></section>"
    _, samples = snapshot
    names = {"lan": "Broadband", "mobile": "Mobile", "mixed": "Switching", "unknown": "Unknown"}
    totals = []
    for link, label in names.items():
        values = [n for _, n, key in samples if key == link]
        total = size(sum(values)) if values else "—"
        totals.append(f"<div><span class=sub>{label}</span><b>{total}</b></div>")

    def interval(t):
        return time.strftime("%d %b %H:%M", time.localtime(t - PBS_STEP)) + "–" + time.strftime("%H:%M", time.localtime(t))

    peaks = sorted(samples, key=lambda row: (row[1], row[0]), reverse=True)
    wired = next((r for r in peaks if r[2] == "lan" and r[1] > 0), None)
    if wired:
        hint = (f"Peak while on broadband · <b>{size(wired[1])}</b> on {interval(wired[0])}. "
                "Check which backup jobs ran then before moving a sync to mobile.")
    else:
        hint = "No complete window with confirmed broadband traffic yet."
    rows = "".join(f"<tr><th scope=row>{interval(t)}</th><td>{names[link]}</td><td>{size(n)}</td></tr>"
                   for t, n, link in peaks[:5])
    return (title + "<div class=pbs-totals>" + "".join(totals) + "</div>"
            f"<p>{hint}</p><h3>Largest half-hour windows</h3>"
            "<table><thead><tr><th>Local time<th>Connection<th>Traffic</thead>"
            f"<tbody>{rows}</tbody></table><p class=sub>{len(samples)} of 48 windows available. "
            "Totals include all PBS traffic, including local transfers. They may overlap with host totals. "
            "A connection requires matching host and PBS observations throughout the window. "
            "Switches and gaps stay separate. These figures cannot determine ISP charges.</p></section>")


DOWN_BYTES, UP_BYTES = 10_000_000, 2_000_000
LATENCY = {"mobile": [], "lan": []}  # last readings in ms, None when the line did not answer
MOBILE_CHECK = None
TESTING = threading.Lock()


def line_curl(line, *args, limit=20):
    """Keep the exit status. Curl can print transfer metrics even on a failed request."""
    mobile = line == "mobile"
    device = WIF if mobile else WIRED
    try:
        # Use only an already-routable interface. No temporary routes or UID rules.
        result = subprocess.run(["curl", "-q", "-4", "--noproxy", "*", "--interface", "if!" + device,
                                 "-s", "--max-time", str(limit), *args],
                                capture_output=True, text=True, timeout=limit + 5)
        return result.returncode, result.stdout.strip()
    except subprocess.TimeoutExpired:
        return 28, ""
    except (OSError, UnicodeError):
        return 1, ""


def mobile_identity(link):
    # The same address and gateway can be leased by two different phones.
    if not link.startswith("Connected to "):
        return None
    address, gateway = address_of(WIF), read(STATE + "/gw")
    return (link.splitlines()[0], address, gateway) if address and gateway else None


def measure_latency(line):
    global MOBILE_CHECK
    identity = mobile_identity(output("iw", "dev", WIF, "link")) if line == "mobile" else None
    code, found = line_curl(line, "-o", "/dev/null", "-w", "%{time_connect}", "https://1.1.1.1/cdn-cgi/trace", limit=8)
    try:
        ms = float(found) * 1000
        value = ms if code == 0 and math.isfinite(ms) and ms > 0 else None
    except ValueError:
        value = None
    LATENCY[line] = (LATENCY[line] + [value])[-12:]
    if line == "mobile":
        MOBILE_CHECK = time.monotonic(), identity, value


def measure_speed(line):
    """Report Mbit/s only after the full expected payload was transferred."""
    result = []
    for size, args, field in (
            (DOWN_BYTES, ["-o", "/dev/null", "https://speed.cloudflare.com/__down?bytes=%d" % DOWN_BYTES], "speed_download"),
            (UP_BYTES, ["-o", "/dev/null", "-H", "Content-Type: application/octet-stream", "--data-binary",
                        "@" + STATE + "/upload.bin", "https://speed.cloudflare.com/__up"], "speed_upload")):
        direction = field.removeprefix("speed_")
        code, raw = line_curl(line, "-w", "%{http_code} %{size_" + direction + "} %{speed_" + direction + "}",
                              *args, limit=40)
        if code:
            result.append("Timed out" if code == 28 else "Failed")
            continue
        try:
            status, count, rate = raw.split()
            measured = float(rate) * 8 / 1e6
            if status != "200" or not math.isfinite(measured) or measured < 0:
                result.append("Failed")
            elif int(count) != size:
                result.append("Incomplete")
            else:
                result.append(measured)
        except ValueError:
            result.append("Failed")
    return result


def run_speed_test():
    try:
        os.makedirs(STATE, exist_ok=True)
        with open(STATE + "/upload.bin", "wb") as f:
            f.write(bytes(UP_BYTES))
        os.chmod(STATE + "/upload.bin", 0o600)
        result = {line: measure_speed(line) for line in ("mobile", "lan")}
        result["version"] = 2
        result["at"] = time.strftime("%d %b, %H:%M")
        write_private(CONF_DIR + "/speed.json", json.dumps(result))
    finally:
        TESTING.release()


def start_speed_test():
    if TESTING.acquire(blocking=False):
        threading.Thread(target=run_speed_test, daemon=True).start()


def lines_html(csrf):
    try:
        speed = json.loads(read(CONF_DIR + "/speed.json") or "{}")
    except ValueError:
        speed = {}
    if not isinstance(speed, dict) or speed.get("version") != 2:
        speed = {}

    def display(value):
        if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
            return "%.1f" % value
        return value if value in ("Timed out", "Failed", "Incomplete") else "—"
    columns = []
    for line in ("lan", "mobile"):
        readings = LATENCY[line]
        good = [v for v in readings if v]
        now = "%.0f ms" % readings[-1] if readings and readings[-1] else "no answer" if readings else "measuring"
        usual = "%.0f ms" % (sum(good) / len(good)) if good else "-"
        pair = speed.get(line)
        down, up = pair if isinstance(pair, list) and len(pair) == 2 else (None, None)
        columns.append((now, usual, display(down), display(up)))
    metrics = ("Latency", "Average latency", "Down (Mbit/s)", "Up (Mbit/s)")
    rows = "".join(f"<tr><th scope=row>{metric}</th><td>{lan}</td><td>{mobile}</td></tr>"
                   for metric, lan, mobile in zip(metrics, *columns))
    state = ("Speed test running, this takes about a minute." if TESTING.locked()
             else "Last speed test: %s." % speed["at"] if "at" in speed else "No verified speed test yet.")
    return ("<div class=card><h2>Line quality</h2><div class=line-table><table><thead>"
            "<tr><th>Metric<th>Broadband<th>Mobile</thead><tbody>%s</tbody></table></div>"
            "<p class=mute>%s A test uses about %d MB on each line.</p>"
            "<form method=post action=/act><input type=hidden name=csrf value=%s><input type=hidden name=action value=speed>"
            "<button>Run speed test</button></form></div>" % (rows, html.escape(state), (DOWN_BYTES + UP_BYTES) // 1_000_000, csrf))


def history_html(log=None):
    """Only explicit verified outcomes describe completed route changes."""
    events = []
    for line in (read(LOG) if log is None else log).splitlines():
        match = re.match(r"(\d{4}-\d\d-\d\d) (\d\d:\d\d):\d\d (.*)", line)
        if not match:
            continue
        day, at, message = match.groups()
        badge = ""
        switch = re.match(r"SWITCH (ATTEMPT|FAILED|CONFIRMED) (mobile|lan)\b", message)
        if switch:
            outcome, target = switch.groups()
            label = "mobile data" if target == "mobile" else "broadband"
            device = WIF if target == "mobile" else WIRED
            if outcome == "CONFIRMED" and "observed=" + device in message.split():
                badge = "mob" if target == "mobile" else "lan"
                text = "Moved to mobile data" if badge == "mob" else "Returned to broadband"
                if "probe=ok" not in message.split():
                    text += " · internet unverified"
            elif outcome == "FAILED":
                badge, text = "bad", "Switch to " + label + " failed"
            else:
                text = "Switch to " + label + " requested"
        elif message.startswith(("FAILOVER ", "RECOVER:", "FAILSAFE:")):
            label = "mobile data" if message.startswith("FAILOVER ") else "broadband"
            text = "Requested " + label + " · legacy record, unverified"
        elif message.startswith(("could not add the hotspot route", "could not restore the wired route")):
            badge, text = "bad", "Route change failed"
        else:
            continue
        events.append((day, at, text, badge))
    rows = "".join("<tr><th>%s, %s<td><span class='tag %s'>%s</span>" % (day, at, kind, text)
                   for day, at, text, kind in reversed(events[-15:]))
    body = "<table>%s</table>" % rows if rows else "<p>No switches recorded yet.</p>"
    return panel("switching-history", "Switching history", "clock", body)


def mobile_readiness(link):
    if "Not connected" in link:
        return "Disconnected · backup unavailable"
    if not link.startswith("Connected to"):
        return "Wi-Fi status unknown"
    identity = mobile_identity(link)
    if not identity:
        return "Connected · waiting for IP and gateway"
    check = MOBILE_CHECK
    if not check or check[1] != identity:
        return "Connected · internet unverified"
    age = int(time.monotonic() - check[0])
    if age > 600:
        return "Check stale · internet unverified"
    result = "Internet check passed" if check[2] else "Internet check failed"
    return result + (" · just now" if age < 60 else f" · {age // 60} min ago")


PAGE_JS = """document.querySelectorAll('details.panel').forEach(function(panel){
  var key='lab-hotspot.panel.'+panel.id;
  try { panel.open=localStorage.getItem(key)==='open'; } catch(e) {}
  panel.addEventListener('toggle',function(){
    try { localStorage.setItem(key,panel.open?'open':'closed'); } catch(e) {}
  });
});
document.querySelectorAll('code').forEach(function(c){
if(c.textContent==='not available')return;var b=document.createElement('button');b.type='button';b.className='copy';
b.textContent='Copy';b.onclick=function(){navigator.clipboard.writeText(c.textContent).then(function(){
b.textContent='Copied';setTimeout(function(){b.textContent='Copy'},1500)},function(){b.textContent='Select it'})};
c.after(b)});"""
PAGE_HASH = base64.b64encode(hashlib.sha256(PAGE_JS.encode()).digest()).decode()


def sample_latency():
    while True:
        for line in ("mobile", "lan"):
            try:
                measure_latency(line)
            except OSError:
                pass
        time.sleep(300)


def mobile_status():
    if not os.path.exists(CONF_DIR + "/schedule"):
        return "off"
    until = read(STATE + "/sched_wait")
    if until.isdigit() and int(until) > time.time():
        return "on, phone not reachable, using LAN, retry at " + time.strftime("%H:%M", time.localtime(int(until)))
    return "on"


def status():
    path = host_path()
    link = output("iw", "dev", WIF, "link")
    fields = dict(l.strip().split(": ", 1) for l in link.splitlines() if ": " in l)
    until = read(STATE + "/force")
    left = max(0, int(until) - int(time.time())) if until.isdigit() else 0
    return [
        ("Internet now goes through", "Wi-Fi hotspot" if path == "MOBILE data" else "Wired line" if path == "LAN (broadband)" else "Unknown"),
        ("Hotspot readiness", mobile_readiness(link)),
        ("Wi-Fi network", fields.get("SSID", "not connected")),
        ("Signal", fields.get("signal", "-")),
        ("Hotspot request", "%d minutes left" % ((left + 59) // 60) if left else "off (automatic)"),
        ("Proxmox VE internet", path),
        ("Backup server (PBS) internet", pbs_path()),
        ("Mobile data as normal path", mobile_status()),
    ]


def address_of(dev):
    found = re.search(r"inet ([\d.]+)", output("ip", "-4", "-o", "addr", "show", "dev", dev))
    return found.group(1) if found else ""


def addresses_html():
    def table(title, note, rows):
        body = "".join("<tr><th>%s<td><code>%s</code>" % (label, html.escape(value or "not available"))
                       for label, value in rows)
        return "<div class=group><h3>%s</h3><p class=mute>%s</p><table>%s</table></div>" % (title, note, body)

    groups = table("Proxmox VE", html.escape(NODE), [
        ("LAN", address_of(WIRED)), ("Wi-Fi", address_of(WIF)),
        ("Broadband router", GATEWAY), ("Hotspot gateway", read(STATE + "/gw"))])
    if VMID:
        groups += table("Backup server", "VM " + html.escape(VMID), [("Private link to host", PBS_LINK_IP)])
    return "<div class=addresses><h3>Network addresses</h3><div class=groups>%s</div></div>" % groups


def remove(*paths):
    for path in paths:
        if os.path.exists(path):
            os.remove(path)


def act(action):
    if action == "speed":
        return start_speed_test()
    if action not in ("use30", "use120", "auto", "retry", "mobile_on", "mobile_off"):
        return
    with watchdog_lock():
        change_request(action)
    subprocess.Popen([SCRIPT], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def change_request(action):
    if action == "mobile_on":  # equal hours: always, with the LAN as backup
        write_private(CONF_DIR + "/schedule", "0 0\n")
        remove(STATE + "/sched_wait", STATE + "/ffails")
        return
    if action in ("mobile_off", "auto"):
        remove(CONF_DIR + "/schedule", STATE + "/sched_wait")
    if action == "mobile_off":
        remove(STATE + "/force")
        return
    if action in ("use30", "use120"):
        if os.path.exists(STATE + "/ffails"):
            os.remove(STATE + "/ffails")
        with open(STATE + "/force", "w") as f:
            f.write("%d\n" % (time.time() + (1800 if action == "use30" else 7200)))
    elif action == "auto":
        wpa("enable_network", "all")
        if os.path.exists(STATE + "/force"):
            os.remove(STATE + "/force")
    elif action == "retry":
        for name in ("rot", "rot_wait", "ffails"):
            if os.path.exists(os.path.join(STATE, name)):
                os.remove(os.path.join(STATE, name))


def unescape(text):
    r"""wpa_cli prints unusual SSID bytes as \xNN, \\ or \"."""
    simple = {"n": b"\n", "r": b"\r", "t": b"\t", "e": b"\x1b", "\\": b"\\", '"': b'"'}
    out, i = bytearray(), 0
    while i < len(text):
        if text[i] == "\\" and i + 1 < len(text):
            if text[i + 1] == "x" and i + 3 < len(text):
                out.append(int(text[i + 2:i + 4], 16))
                i += 4
                continue
            out += simple.get(text[i + 1], text[i + 1].encode())
            i += 2
            continue
        out += text[i].encode()
        i += 1
    return bytes(out)


def wpa(*args):
    return output("wpa_cli", "-p", WPA_CTRL, "-i", WIF, *args, timeout=3)


def scan():
    wpa("scan")
    time.sleep(SCAN_WAIT)
    best = {}
    for line in wpa("scan_results").splitlines()[1:]:
        f = line.split("\t")
        if len(f) < 5:
            continue
        ssid, signal, flags = unescape(f[4]), int(f[2]), f[3]
        kind = "wpa" if "PSK" in flags else "open" if not any(x in flags for x in ("WPA", "RSN", "WEP", "SAE")) else "unsupported"
        if ssid.strip(b"\0") and (ssid not in best or signal > best[ssid][0]):
            best[ssid] = (signal, kind)
    return sorted(best.items(), key=lambda item: -item[1][0])


def network_blocks(text):
    """(start, end, block) for each network={...}; refuses an unfinished one."""
    found, start, offset = [], None, 0
    for line in text.splitlines(True):
        word = line.strip()
        if word == "network={":
            if start is not None:
                raise ValueError("nested network block")
            start = offset
        offset += len(line)
        if word == "}" and start is not None:
            found.append((start, offset, text[start:offset]))
            start = None
    if start is not None:
        raise ValueError("unfinished network block")
    return found


def block_ssid(block):
    m = re.search(r'^\s*ssid=("(.*)"|([0-9a-fA-F]+))\s*$', block, re.M)
    if not m:
        return None
    return m.group(2).encode() if m.group(3) is None else bytes.fromhex(m.group(3))


def new_config(old, ssid, password):
    """Config text with this network added or replaced. Only hex goes into the
    file, so no name or password can inject a setting."""
    previous = [(a, b) for a, b, text in network_blocks(old) if block_ssid(text) == ssid]
    if len(previous) > 1:
        raise ValueError("the same network is configured twice")
    if password:
        key = "psk=" + hashlib.pbkdf2_hmac("sha1", password.encode(), ssid, 4096, 32).hex()
    else:
        key = "key_mgmt=NONE"
    kept = re.search(r"^\s*priority=(\d+)", old[previous[0][0]:previous[0][1]], re.M) if previous else None
    block = "network={\n ssid=%s\n %s\n scan_ssid=1\n priority=%s\n}\n" % (ssid.hex(), key, kept.group(1) if kept else "60")
    if previous:
        a, b = previous[0]
        return old[:a] + block + old[b:]
    return old.rstrip("\n") + "\n" + block


def write_private(path, text):
    tmp = path + ".new"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)
    os.replace(tmp, path)


def network_id(ssid):
    for line in wpa("list_networks").splitlines():
        f = line.split("\t")
        if len(f) > 1 and f[0].isdigit() and unescape(f[1]) == ssid:
            return f[0]


def join(ssid):
    nid = network_id(ssid)
    if nid is None:
        return False
    wpa("select_network", nid)
    deadline = time.monotonic() + JOIN_TRIES
    while time.monotonic() < deadline:
        time.sleep(1)
        state = dict(l.split("=", 1) for l in wpa("status").splitlines() if "=" in l)
        if state.get("wpa_state") == "COMPLETED" and unescape(state.get("ssid", "")) == ssid:
            return True
    return False


@contextlib.contextmanager
def watchdog_lock():
    """The same lock the watchdog takes, so only one of us acts at a time."""
    os.makedirs(STATE, exist_ok=True)
    with open(STATE + "/lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def safe_to_switch(client):
    """Only when the routes to the internet and to this browser are known and
    neither uses the Wi-Fi adapter."""
    for target in (ROUTE_TARGET, client):
        route = output("ip", "route", "get", target).split()
        if "dev" not in route or WIF in route:
            return False
    return True


def reload_config():
    return wpa("reconfigure").strip() == "OK"


def printed_name(ssid):
    """The name as wpa_cli prints it, which is what the watchdog compares."""
    for line in wpa("list_networks").splitlines():
        f = line.split("\t")
        if len(f) > 1 and f[0].isdigit() and unescape(f[1]) == ssid:
            return f[1]


def connect(ssid, password, use_for_buttons, client="127.0.0.1"):
    """Join a network with the standby adapter; returns a message for the page."""
    if not 1 <= len(ssid) <= 32:
        return "The network name must be 1 to 32 bytes."
    if password and not (8 <= len(password) <= 63 and password.isascii() and password.isprintable()):
        return "A Wi-Fi password is 8 to 63 ordinary characters."
    with watchdog_lock():
        if not safe_to_switch(client):
            return "Wi-Fi may be carrying your connection, so it was left alone. Try when the wired line is back."
        with open(WPA_CONF) as f:
            old = f.read()
        current = dict(l.split("=", 1) for l in wpa("status").splitlines() if "=" in l).get("ssid")
        known = any(block_ssid(text) == ssid for _, _, text in network_blocks(old))
        if not known and not password:
            return "Enter the password for a new protected network."
        changed = bool(password) or not known
        new = new_config(old, ssid, password) if changed else old
        ok = False
        try:
            if changed:
                write_private(WPA_CONF + ".bak", old)
                write_private(WPA_CONF, new)
            ok = (not changed or reload_config()) and join(ssid)
            if ok and use_for_buttons:
                name = printed_name(ssid)
                if name:
                    write_private(CONF_DIR + "/hotspot-ssid", name + "\n")
        finally:
            if not ok:
                if changed:
                    write_private(WPA_CONF, old)
                    reload_config()
                if current:
                    join(unescape(current))
                wpa("enable_network", "all")
            for name in ("ssid", "rot", "rot_wait", "force", "ffails"):
                if os.path.exists(os.path.join(STATE, name)):
                    os.remove(os.path.join(STATE, name))
    if not ok:
        return "Could not connect. Check the password and that the hotspot is using a supported band."
    return "Connected. The standby Wi-Fi stays on this network until you press Back to automatic."


def wifi_page(csrf, message="", networks=None):
    def form(inner, label):
        return ("<form method=post action=/wifi><input type=hidden name=csrf value=%s>%s"
                "<button>%s</button></form>" % (csrf, inner, label))

    fields = ("<input type=password name=password placeholder='Password (blank if already saved)' autocomplete=off>"
              "<label><input type=checkbox name=buttons value=1 style=width:auto> Use for the hotspot buttons</label>")
    body = "<p><a href=/>Back</a></p><p>%s</p>%s" % (html.escape(message), form("<input type=hidden name=do value=scan>", "Scan for networks"))
    for ssid, (signal, kind) in networks or []:
        name = html.escape(ssid.decode("utf-8", "replace"))
        summary = "<summary><b>%s</b> (%d dBm%s)</summary>" % (name, signal, ", " + kind if kind != "wpa" else "")
        if kind == "unsupported":
            body += "<details>%s<p>This security type is not supported.</p></details>" % summary
            continue
        hidden = "<input type=hidden name=do value=connect><input type=hidden name=ssid value=%s>" % ssid.hex()
        body += "<details>%s%s</details>" % (summary, form(hidden + fields, "Connect"))
    hidden = "<input type=hidden name=do value=connect><input name=name placeholder='Network name' required maxlength=32>"
    return "<div class=card><h2>Wi-Fi networks</h2>%s<details><summary>Hidden network</summary>%s</details></div>" % (body, form(hidden + fields, "Connect"))


# Inline artwork keeps the console usable on an isolated LAN.
RACK_ART = """<svg class=rack viewBox="0 0 440 200" fill="none" aria-hidden=true>
<defs>
 <linearGradient id=top x2="0.8" y2="1"><stop stop-color="#94f0ff"/><stop offset="1" stop-color="#4678fc"/></linearGradient>
 <linearGradient id=front x2="0.9" y2="0.2"><stop stop-color="#4161d4"/><stop offset="1" stop-color="#1b3576"/></linearGradient>
 <linearGradient id=side x2="1" y2="1"><stop stop-color="#192f63"/><stop offset="1" stop-color="#4f79f9"/></linearGradient>
 <pattern id=dots width="24" height="14" patternUnits="userSpaceOnUse"><circle cx="2" cy="2" r="1" fill="#89caff" opacity=".34"/></pattern>
 <g id=unit stroke-linejoin="round">
  <path d="M-78 0L0 39 78 0v19L0 58-78 19Z" fill="url(#side)" stroke="#668af8"/>
  <path d="M-78 0L0 39v19l-78-39Z" fill="url(#front)" stroke="#719fff"/>
  <path d="M-78 0L0-39 78 0 0 39Z" fill="url(#top)" stroke="#adf5ff"/>
  <path d="M7 45L70 13" stroke="#90acff" stroke-width="5" stroke-dasharray="1 3"/>
  <path d="M-68 14l26 13m6 3 6 3" stroke="#8affec" stroke-width="3" stroke-linecap="round"/>
  <circle cx="-11" cy="43" r="2.6" fill="#67ffe4"/>
 </g>
</defs>
<path fill="url(#dots)" d="M0 0h440v200H0z"/>
<g stroke="#75a0ff" opacity=".38"><path d="M-10 110L210 0l230 115M0 190L328 26l112 56M80 200l310-155M60 0l380 190M-10 15l380 190M0 72l256 128"/></g>
<g stroke-linejoin="round" stroke-width="1.6">
 <path d="M0 138l54-27 56 28 93-47M165 200l72-36 51 25 139-70" stroke="#3edacb"/>
 <path d="M44 40l86 43 70-35 30 15M270 96l74-37 48 24 48-24" stroke="#93adff"/>
 <path d="M254 111l75 38 53-27 68 34" stroke="#45decf"/>
</g>
<g fill="#9ffff1" stroke="#52c0ff" stroke-width="2"><circle cx="54" cy="111" r="4"/><circle cx="110" cy="139" r="4"/><circle cx="344" cy="59" r="4"/><circle cx="382" cy="122" r="4"/><circle cx="329" cy="149" r="4"/></g>
<g transform="translate(217 72)">
 <path d="M0 118l-102-51 102-51 102 51z" fill="#102663" stroke="#5595ff"/>
 <path d="M0 110l-91-46 91-46 91 46z" fill="#2087ec" stroke="#6bfff9"/>
 <use href="#unit" y="40"/><use href="#unit" y="16"/><use href="#unit" y="-8"/>
 <path d="M-25-10L0-23 25-10 0 3Z" stroke="#d7feff" stroke-width="3"/><path d="M-17 1L0 10 17 1" stroke="#d7feff" stroke-width="3"/>
</g></svg>"""


PAGE = """<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>Lab Hotspot · Proxmox VE</title><style>
:root{color-scheme:light;--bg:#f4f6fb;--card:white;--line:#dde4ee;--text:#14213a;--mute:#52627d;--lan:#2857dd;--mob:#008375;--bad:#ba3548;--warn:#925007;--soft:#f6f8fc;--accent:#2453d7;--shadow:0 3px 6px #15294b04,0 8px 28px #15294b05}
@media(prefers-color-scheme:dark){:root{color-scheme:dark;--bg:#0b1220;--card:#141f33;--line:#293952;--text:#eff4ff;--mute:#aabbda;--soft:#1a293f;--lan:#89acff;--accent:#97b7ff;--mob:#5edbc9;--bad:#ff91a5;--warn:#ffd398;--shadow:none}}
*{box-sizing:border-box;min-width:0}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
header{background:var(--card);border-bottom:1px solid var(--line)}
header>div,main{max-width:72rem;margin:auto;padding:0 1.5rem}
header>div,nav,.brand,.pill,.heading,.toggle,.actions,.usage h2,.refresh,.panel>summary,.hero p,.eyebrow{display:flex;align-items:center;gap:.65rem}
header>div{height:4.5rem}.brand{font-size:1.16rem;font-weight:750;color:var(--text);letter-spacing:-.04em;text-decoration:none}
.brand svg{height:36px;width:36px}.place{border-left:1px solid var(--line);padding-left:.8rem;margin-left:.1rem;color:var(--mute);font-size:.87rem}
main{padding-bottom:2rem;display:grid;gap:1.2rem;grid-template-columns:1fr}
main:has(nav){margin-top:-4.5rem}nav{height:4.5rem;justify-content:flex-end;gap:1.5rem;margin-bottom:.3rem;justify-self:end}
nav a{font-size:.86rem;text-decoration:none;font-weight:600;color:var(--mute);padding:.7rem 0}nav a:hover{color:var(--accent)}
.refresh{gap:.4rem;color:var(--accent)}.icon,.node svg{width:1.25rem;height:1.25rem;flex:none;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
.card{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:1.45rem;box-shadow:var(--shadow)}
h1,h2,h3,p{margin:0}h2{font-size:1.12rem;letter-spacing:-.025em;line-height:1.3;margin-bottom:1rem}h3{font-size:.96rem;margin:.5rem 0}p{margin-top:.7rem}
.mute,.sub,footer{font-size:.84rem;color:var(--mute)}footer{text-align:center}.mob{--c:var(--mob)}.lan{--c:var(--lan)}.bad{--c:var(--bad)}
.hero{border-radius:21px;padding:1.8rem 2rem;position:relative;isolation:isolate;overflow:hidden;color:white;background:radial-gradient(ellipse at 82%% 110%%,#225d9f,transparent 58%%),linear-gradient(112deg,#0d1935,#16295b 75%%,#133169)}
.rack{position:absolute;height:104%%;max-width:50%%;right:0;top:-2%%;z-index:-1;mask-image:linear-gradient(90deg,transparent,black 24%%)}
.hero-text,.standby{max-width:54%%}.eyebrow{color:#c6d9fc;letter-spacing:.15em;font-size:.7rem;font-weight:700;text-transform:uppercase}
.eyebrow i{width:9px;height:9px;border-radius:50%%;background:#5ff4ce;box-shadow:0 0 0 5px #5ff4ce20}.bad i{background:#ff96a5;box-shadow:0 0 0 5px #ff96a524}
.hero h1{font-size:clamp(2rem,4vw,2.95rem);letter-spacing:-.055em;line-height:1.13;margin:.45rem 0}
.hero p{display:inline-flex;font-size:.89rem;gap:.38rem;margin:.3rem 1rem .2rem 0;color:#d4e4ff;vertical-align:middle}
.standby{margin-top:.9rem;font-size:.84rem;display:flex;flex-wrap:wrap;gap:.15rem .65rem;color:#c6d9fc}.standby b{color:#fff;font-weight:600}
.heading{justify-content:space-between;margin-bottom:1.1rem;flex-wrap:wrap}.heading h2{margin:0}.actions{flex-wrap:wrap;gap:.5rem}
.big,.usage-now strong{font-size:1.72rem;line-height:1.3;font-weight:720;letter-spacing:-.045em;color:var(--text)}
.quota-info{display:grid;align-items:center;gap:1.3rem;grid-template-columns:7rem 1fr 1.1fr;margin:.5rem 0 1rem;color:var(--mute);font-size:.91rem}
.quota-info .big{margin:.25rem 0}.meter{position:relative;display:grid;place-items:center;aspect-ratio:1}
.meter svg{width:100%%;transform:rotate(-90deg);fill:none;stroke:var(--line);stroke-width:8}.meter .fill{stroke:var(--accent)}
.meter b{position:absolute;width:4.4rem;text-align:center;line-height:1.2;font-size:1.1rem;color:var(--text)}
.fresh,.stale,.tag{font-size:.78rem;color:var(--c,var(--mute));background:color-mix(in srgb,currentColor 10%%,var(--card));border-radius:7px;display:inline-block;padding:.22rem .5rem;font-weight:600}
.fresh{--c:var(--mob)}.stale{--c:var(--warn)}.budget{border-left:1px solid var(--line);padding-left:1.5rem}.budget b{color:var(--text)}.budget p{margin-top:.3rem}
.warning,[role=alert]{color:var(--warn);font-size:.88rem;font-weight:600}.quota .sub{margin-top:.28rem}
.usage-grid,.paths,.tiles,.grid,.groups,.pbs-totals,.panels{display:grid;gap:1.2rem}.usage-grid,.paths{grid-template-columns:repeat(2,1fr)}
.usage h2{font-size:1.02rem}.usage .icon,.panel>summary>.icon{background:color-mix(in srgb,currentColor 10%%,var(--card));border-radius:10px;padding:7px;color:var(--c,var(--accent));width:35px;height:35px}
.usage-now{color:var(--mute);font-size:.85rem}.usage-now strong{margin-right:.16rem}
.chart{display:flex;gap:.18rem;height:144px;margin:.45rem 0 1rem;background:linear-gradient(var(--line),var(--line)) 0 calc(100%% - 1.5rem)/100%% 1px no-repeat}
.col{flex:1;display:flex;flex-direction:column;justify-content:flex-end;align-items:center;font-size:.73rem;color:var(--mute);text-align:center}
.col span{max-width:100%%;line-height:1.15}.col i{display:block;width:60%%;max-width:40px;border-radius:6px 6px 2px 2px;background:color-mix(in srgb,var(--c) 55%%,var(--card));margin:.4rem 0}
.col:last-child{font-weight:700;color:var(--c)}.col:last-child i{background:var(--c)}.usage td,.usage th:not(:first-child),.pbs td:last-child,.pbs th:last-child{text-align:right}
table{width:100%%;border-collapse:collapse;font-size:.89rem}td,th{padding:.68rem .25rem;border-bottom:1px solid var(--line);text-align:left;vertical-align:middle}
tbody tr:last-child>*{border-bottom:0}th{font-weight:500;color:var(--mute)}thead th{font-size:.8rem;background:var(--soft)}.line-table td,.line-table th:not(:first-child){text-align:right}.line-table + .mute{margin-bottom:.8rem}
.pbs-totals{grid-template-columns:repeat(4,1fr);gap:.65rem}.pbs-totals>div,.tile,.group{border-radius:12px;padding:1rem;background:var(--soft)}
.pbs-totals b{display:block;font-size:1.26rem}.pbs h3{margin-top:1.3rem}
.panels{gap:.65rem}.panel{padding:0}.panel>summary{list-style:none;padding:1rem 1.4rem;cursor:pointer;font-size:1.04rem;font-weight:650;letter-spacing:-.02em;border-radius:17px}
.panel>summary::-webkit-details-marker{display:none}.panel>summary:hover{background:var(--soft)}.panel-body{border-top:1px solid var(--line);padding:1rem 1.45rem}
.toggle{margin-left:auto;border:1px solid var(--line);border-radius:10px;font-size:.81rem;font-weight:600;letter-spacing:normal;color:var(--accent);padding:.45rem .7rem;gap:.3rem;flex:none}
.toggle .icon{width:17px;height:17px}.panel[open]>summary{position:sticky;top:0;background:var(--card);z-index:1}.panel[open] .toggle .icon{transform:rotate(180deg)}.collapse,.panel[open] .expand{display:none}.panel[open] .collapse{display:inline}
summary{cursor:pointer;padding:.8rem 0}details:not(.panel){border-top:1px solid var(--line)}.group{margin-top:.55rem}.group p{margin:0 0 .4rem;font-size:.8rem}
.groups{grid-template-columns:repeat(auto-fit,minmax(min(100%%,16rem),1fr));gap:.8rem}.addresses h3{margin:1rem 0 .25rem}
.group tr{display:block;padding:.42rem 0;border-bottom:1px solid var(--line)}.group tr:last-child{border:0}.group th,.group td{display:block;border:0;padding:0}.group th{font-size:.77rem}
code,pre{font:13px/1.6 ui-monospace,Menlo,Consolas,monospace}code{user-select:all}pre{white-space:pre-wrap;margin:0}
.flow{display:flex;align-items:center;gap:.45rem;margin:.5rem 0}.node{display:grid;justify-items:center;gap:.25rem;width:5.8rem;text-align:center;font-size:.8rem;font-weight:600}
.node svg{width:48px;height:48px;padding:10px;border-radius:14px;background:color-mix(in srgb,var(--c) 10%%,var(--card));color:var(--c)}
.wire{flex:1;text-align:center;color:var(--c);font-size:.76rem;font-weight:650}.wire em{display:block;height:2px;margin-top:.3rem;background:repeating-linear-gradient(90deg,currentColor 0 6px,transparent 6px 10px)}
.tiles{grid-template-columns:repeat(3,1fr);margin-top:1rem}.tile h3{color:var(--mute);font-size:.83rem;font-weight:500;margin:0 0 .3rem}.tile .big{font-size:1.05rem;letter-spacing:-.01em;color:var(--c,var(--text))}
.bars{display:inline-flex;align-items:flex-end;gap:3px;height:24px;margin-right:.6rem}.bars u{width:6px;border-radius:2px;background:var(--line)}.bars u.on{background:var(--mob)}
.grid{gap:.75rem;grid-template-columns:repeat(auto-fit,minmax(min(100%%,12rem),1fr));margin-top:.75rem}form.grid{align-items:end}form{margin:0;display:grid;gap:.6rem}label{display:block;font-size:.9rem;font-weight:550}
button,input,select,.pill,.pills a{font:inherit;padding:.7rem .95rem;border-radius:10px;border:1px solid var(--line);background:var(--card);color:var(--text);min-height:44px}
button,input,select{width:100%%}input,select{font-size:1rem;margin-top:.25rem}input[type=checkbox]{min-height:0}button,.pill,.pills a{cursor:pointer;font-weight:600;font-size:.87rem}
a{color:var(--accent)}.pills{display:flex;flex-wrap:wrap;gap:.5rem;list-style:none;margin:0;padding:0}.pills a,.pill{text-decoration:none;justify-content:center;display:inline-flex;align-items:center}
button:hover,.pill:hover,.pills a:hover{background:var(--soft);border-color:var(--accent)}.main{background:#2453d7;color:white;border:1px solid #2453d7}.main:hover{background:#173fae;color:white}
button.copy{width:auto;padding:.1rem .5rem;margin:0 0 0 .4rem;min-height:30px;font-size:.74rem;border-radius:6px}
:focus-visible{outline:3px solid var(--accent);outline-offset:3px}section,.panels,.usage-grid{scroll-margin:1rem}
main:not(:has(nav)){padding-top:2rem}.login{margin:5vh auto 0;width:min(100%%,26rem);padding:2rem}.login h1{font-size:1.7rem;letter-spacing:-.04em}.login form{margin-top:1rem;gap:1rem}
@media(max-width:940px){.usage-grid,.paths{grid-template-columns:1fr}.usage-grid{gap:1rem}.quota-info{gap:1rem;grid-template-columns:6rem 1fr 1fr}.budget{padding-left:1rem}.big{font-size:1.4rem}.tiles{gap:.6rem}.place{display:none}}
@media(max-width:720px){
 header>div,main{padding-inline:1rem}header>div{height:3.8rem}.place{display:block;margin-left:auto;border:0}
 main:has(nav){margin-top:0}main{gap:.85rem}nav{width:100%%;height:2.8rem;justify-content:space-between;margin:.25rem 0 -.3rem;gap:.4rem}nav a{font-size:.8rem}.refresh span{display:none}
 .hero{padding:1.35rem}.hero-text,.standby{max-width:none}.hero p{display:flex;font-size:.81rem;max-width:60%%}.rack{width:49%%;height:auto;max-width:230px;top:17%%}
 .standby{border-top:1px solid #ffffff36;padding-top:.7rem;font-size:.81rem}.hero h1{font-size:1.85rem}
 .card{padding:1.05rem}.panel{padding:0}.panel>summary{padding:1rem;font-size:.98rem}.panel-body{padding:.8rem 1rem}
 .quota:has(.actions){display:flex;flex-direction:column}.quota .heading{display:contents}.quota h2{margin-bottom:1rem}.actions{order:1;margin-top:1rem}.actions a{flex:auto}
 .quota-info{grid-template-columns:5.8rem 1fr;font-size:.86rem;gap:.85rem;margin:0 0 .6rem}.meter b{font-size:.96rem;width:3.5rem}.budget{grid-column:1/-1;border-left:0;border-top:1px solid var(--line);padding:.8rem 0 0}
 .tiles,.controls .grid,.pbs-totals{grid-template-columns:1fr 1fr}.tile,.pbs-totals>div{padding:.75rem}.tile:last-child{grid-column:1/-1}.pbs-totals b{font-size:1.06rem}
 .chart{height:132px}.line-table table{font-size:.82rem}.col{font-size:.68rem}
}
@media(max-width:440px){
 header>div,main{padding-inline:.75rem}.hero{padding:1rem}.hero h1{font-size:1.6rem}.rack{top:26%%;width:48%%}
 .card{padding:.95rem}.panel{padding:0}.panel>summary{gap:.4rem;padding:.9rem;font-size:.92rem}.panel>summary>.icon{width:28px;height:28px;padding:5px}.toggle{font-size:.74rem;padding:.4rem;gap:.1rem}
 .usage table,.pbs table,.panel table{font-size:.8rem}td,th{padding:.55rem .15rem}.col{font-size:.63rem}
 .quota-info{grid-template-columns:4.7rem 1fr;gap:.65rem}.meter b{width:3rem;font-size:.8rem}.big{font-size:1.24rem}
 .pill{padding:.55rem .68rem;font-size:.81rem}.node{width:4rem;font-size:.7rem}.flow{gap:.18rem}.wire{font-size:.66rem}.node svg{width:39px;height:39px;padding:7px}.grid{gap:.55rem}
}
@media(max-width:359px){.panel>summary>.icon{display:none}.hero h1{font-size:1.42rem}.rack{top:29%%}.actions{gap:.3rem}.pill{padding-inline:.52rem}.col{font-size:.6rem}}
</style><header><div><a class=brand href=/><svg viewBox="0 0 36 36" aria-hidden=true><rect width="36" height="36" rx="11" fill="#204ed6"/>
<path d="M7 14L18 8l11 6-11 6z" fill="#fff"/><path d="M8 19l10 5 10-5M8 24l10 5 10-5" fill="none" stroke="#92ffec" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg>Lab Hotspot</a><span class=place>Proxmox VE</span></div></header><main>%s</main></html>"""


ICONS = {
    "cable": "<rect x='3' y='4' width='18' height='16' rx='3'/><path d='M7 15v-5h2V8h6v2h2v5M10 15v-2m4 2v-2'/>",
    "refresh": "<path d='M20 6v5h-5M4 18v-5h5M5 9a7.5 7.5 0 0 1 13-2l2 4M4 13l2 4a7.5 7.5 0 0 0 13-2'/>",
    "sliders": "<path d='M4 7h3m5 0h8M4 17h8m5 0h3'/><circle cx='9.5' cy='7' r='2.5'/><circle cx='14.5' cy='17' r='2.5'/>",
    "clock": "<path d='M3 4v6h6M3 10a9 9 0 1 1 2 8M12 7v5l4 2'/>",
    "chevron": "<path d='M6 9l6 6 6-6'/>",
    "log": "<path d='M4 5l7 7-7 7m9-1h7'/>",
    "server": "<rect x=3 y=4 width=18 height=7 rx=2 /><rect x=3 y=13 width=18 height=7 rx=2 /><path d='M7 7.5h.01M7 16.5h.01'/>",
    "backup": "<ellipse cx=12 cy=5.5 rx=8 ry=2.8 /><path d='M4 5.5v13c0 1.5 3.6 2.8 8 2.8s8-1.3 8-2.8v-13M4 12c0 1.5 3.6 2.8 8 2.8s8-1.3 8-2.8'/>",
    "phone": "<rect x=6 y=2 width=12 height=20 rx=3 /><path d='M10.5 18.5h3'/>",
    "router": "<rect x=3 y=13 width=18 height=7 rx=2 /><path d='M7 16.5h.01M12 13V8M8.5 6.5a5 5 0 0 1 7 0M6 4a8.5 8.5 0 0 1 12 0'/>",
    "globe": "<circle cx=12 cy=12 r=9 /><path d='M3 12h18M12 3c3 3 3 15 0 18M12 3c-3 3-3 15 0 18'/>",
}


def icon(name):
    return f"<svg class=icon viewBox='0 0 24 24' aria-hidden=true>{ICONS[name]}</svg>"


def panel(key, title, symbol, content):
    """Native disclosure keeps keyboard and touch controls working without scripts."""
    return (f"<details class='card panel' id='{key}'><summary>{icon(symbol)}<span>{title}</span>"
            f"<span class=toggle><span class=expand>Expand</span><span class=collapse>Collapse</span>"
            f"{icon('chevron')}</span></summary><div class=panel-body>{content}</div></details>")


def kind_of(path):
    return "mob" if path == "MOBILE data" else "lan" if path.startswith("LAN") else "bad"


def node(icon, label):
    return "<div class=node><svg viewBox='0 0 24 24' aria-hidden=true>%s</svg>%s</div>" % (ICONS[icon], label)


def flow(icon, name, path):
    kind = kind_of(path)
    if kind == "bad":
        return "<div class='flow bad'>%s<span>%s</span></div>" % (node(icon, name), html.escape(path))
    via = ("phone", "Your phone") if kind == "mob" else ("router", "Broadband")
    return ("<div class='flow %s'>%s<div class=wire>%s<em></em></div>%s<div class=wire>&nbsp;<em></em></div>%s</div>"
            % (kind, node(icon, name), html.escape("Mobile" if kind == "mob" else "LAN" if kind == "lan" else "Down"), node(*via), node("globe", "Internet")))


def signal_bars(text):
    found = re.search(r"-\d+", text)
    dbm = int(found.group()) if found else -100
    lit = sum(dbm >= level for level in (-85, -75, -65, -55))
    word = ("no signal", "weak", "fair", "good", "excellent")[lit]
    return ("<span class=bars>%s</span>" % "".join(
        "<u class='%s' style=height:%dpx></u>" % ("on" if i < lit else "", 6 + 6 * i) for i in range(4))), word


QUOTA_FILE = CONF_DIR + "/broadband-quota.json"
QUOTA_LOCK = threading.Lock()
QUOTA_ACTIONS = {"reading": "New reading", "topup": "Top-up", "correction": "Correction",
                 "renewal": "New cycle"}


class QuotaError(ValueError):
    """A validation message safe to show on the balance form."""


def parse_quota(fields):
    """Only provider readings describe the whole connection. Never subtract LAN traffic."""
    plan, left = fields["plan"], fields["left"]
    if not all(isinstance(n, str) and re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,3})?", n)
               for n in (plan, left)):
        raise ValueError
    plan, left = Decimal(plan), Decimal(left)
    asof = datetime.date.fromisoformat(fields["asof"])
    end = datetime.date.fromisoformat(fields["end"])
    if not 0 < plan or left > plan or asof > datetime.date.today() or end < asof:
        raise ValueError
    return plan, left, asof, end


def quota_entry(fields, previous, action, recorded_at):
    plan, left, asof, end = parse_quota(fields)
    if action not in QUOTA_ACTIONS:
        raise ValueError
    cycle = 1
    if previous:
        old_plan, old_left, old_date, old_end = parse_quota(previous)
        if asof < old_date:
            raise QuotaError("Use the latest reading date or a later date.")
        cycle = previous["cycle"]
        if asof > old_end and action == "reading":
            action = "renewal"
        if action == "renewal":
            if end <= old_end:
                raise QuotaError("Enter the new cycle’s later end date.")
            cycle += 1
        elif asof > old_end:
            raise QuotaError("The previous cycle has ended. Choose New cycle.")
        elif action == "reading":
            if asof == old_date:
                raise QuotaError("A reading already exists for that day. "
                                 "Choose Correction, Top-up or New cycle to record a change.")
            if plan != old_plan or end != old_end or left > old_left:
                raise QuotaError("The balance increased or the plan changed. "
                                 "Choose Top-up, Correction or New cycle.")
        elif action == "topup" and (plan < old_plan or end != old_end):
            raise QuotaError("For a top-up, keep the cycle end and include added data in the plan size.")
    elif action != "reading":
        raise QuotaError("Start with a new reading.")
    return dict(cycle=cycle, action=action, recorded_at=recorded_at, plan=str(plan), left=str(left),
                asof=asof.isoformat(), end=end.isoformat())


def quota_history():
    """Read either format. Only an absent file can start an empty history."""
    try:
        with open(QUOTA_FILE, encoding="utf-8") as source:
            data = json.load(source)
        if set(data) == {"plan", "left", "asof", "end"}:
            return [quota_entry(data, None, "reading", None)]
        if (set(data) != {"version", "readings"} or type(data["version"]) is not int or data["version"] != 1
                or not isinstance(data["readings"], list) or not data["readings"]):
            raise ValueError
        previous = None
        for row in data["readings"]:
            stamp = row["recorded_at"]
            if stamp is None:
                if previous:
                    raise ValueError
            elif datetime.datetime.fromisoformat(stamp).tzinfo is None:
                raise ValueError
            if type(row["cycle"]) is not int or row != quota_entry(row, previous, row["action"], stamp):
                raise ValueError
            previous = row
        return data["readings"]
    except FileNotFoundError:
        return []
    except (ValueError, KeyError, TypeError, RecursionError):
        raise QuotaError("Saved history is unreadable. Restore a valid copy before saving.") from None


def quota_budget(history, today):
    def amount(value, prefix=""):
        return "under 0.01" if 0 < value < Decimal("0.01") else f"{prefix}{value:,.2f}"

    latest = history[-1]
    _, left, asof, end = parse_quota(latest)
    days = (end - asof).days  # The end date is inclusive. Exclude the partial reading day.
    parts = []
    if days:
        parts.append(f"Budget as of {asof:%d %b} · <b>{amount(left / days)} GB/day</b> "
                     f"over {days} full {'day' if days == 1 else 'days'} through {end:%d %b}.")
    else:
        parts.append("Last day of the cycle.")
    if len(history) > 1 and latest["action"] == "reading":
        _, prior, date, _ = parse_quota(history[-2])
        delta = prior - left
        parts.append(f"{delta:,f} GB used since the previous reading on {date:%d %b}.")
        elapsed = (asof - date).days
        if asof == today and elapsed and days:
            rate = delta / elapsed
            estimate = left - days * delta / elapsed
            outcome = "left" if estimate >= 0 else "short"
            parts.append(f"At {amount(rate)} GB/day, expect {amount(abs(estimate), 'about ')} "
                         f"GB {outcome} at cycle end.")
    elif latest["action"] != "reading":
        parts.append(f"{QUOTA_ACTIONS[latest['action']]} recorded. Usage tracking starts here.")
    return "<p>" + " ".join(parts) + "</p>"


def quota_html():
    try:
        history = quota_history()
        body = "<p>No broadband balance recorded. Enter the figures from your provider.</p>"
    except (OSError, ValueError):
        history = []
        body = "<p>No broadband balance available. Check the saved history.</p>"
    if history:
        plan, left, asof, end = parse_quota(history[-1])
        today = datetime.date.today()
        age = (today - asof).days
        freshness = "Recorded today" if not age else f"Updated {age} {'day' if age == 1 else 'days'} ago"
        if end < today:
            body = (f"<p>The plan ended on {end:%d %b %Y}. Last reading on {asof:%d %b %Y}. "
                    "Add the new cycle’s balance from your provider.</p>")
        else:
            used = plan - left
            pct = 100 * used / plan
            percent = f"{pct:.1f}"
            if left and percent == "100.0":
                percent = "&gt;99.9"
            elif used and percent == "0.0":
                percent = "&lt;0.1"
            balance = f"Last balance · {left:,f} GB" if age else f"{left:,f} GB remaining"
            status = "stale" if age else "fresh"
            body = (f"<div class=quota-info><div class=meter>"
                    f"<svg viewBox='0 0 100 100' aria-hidden=true><circle cx=50 cy=50 r=44 />"
                    f"<circle class=fill cx=50 cy=50 r=44 pathLength='100' stroke-dasharray='{pct:.5f} 100' /></svg>"
                    f"<b>{percent}% used</b></div>"
                    f"<div><span class='{status}'>{freshness} · {asof:%d %b %Y}</span>"
                    f"<div class=big>{balance}</div><span>{used:,f} GB used of {plan:,f} GB</span></div>"
                    f"<div class=budget><b>Cycle ends {end:%d %b %Y}</b>{quota_budget(history, today)}</div></div>")
            if age:
                body += "<p class=warning>Current balance unknown. Enter today’s reading to update the budget.</p>"
            body += ("<p class=sub>Provider readings cover all devices. Refreshing this page does not "
                     "update your balance.</p>")
    links = "<a class='pill main' href=/quota>Update balance</a>"
    if history:
        links += "<a class=pill href=/quota#history>View history</a>"
    return ("<section class='card quota'><div class=heading><h2>Broadband quota</h2>"
            f"<div class=actions>{links}</div></div>{body}</section>")


def quota_history_html(history):
    if not history:
        return ""
    rows = []
    cycle = None
    for row in reversed(history):
        if row["cycle"] != cycle:
            if cycle:
                rows.append("</details>")
            opened = "" if cycle else " open"
            cycle = row["cycle"]
            rows.append(f"<details{opened}><summary>Cycle {cycle} · ends {row['end']}</summary>")
        stamp = row["recorded_at"]
        saved = (f"Saved {datetime.datetime.fromisoformat(stamp):%d %b %Y %H:%M %z}"
                 if stamp else "Imported · save time unknown")
        rows.append(f"<div class=group><h3>{row['asof']} · {QUOTA_ACTIONS[row['action']]}</h3>"
                    f"<div>{row['left']} GB remaining of {row['plan']} GB</div>"
                    f"<div class=sub>Valid through {row['end']} · {saved}</div></div>")
    return ("<section class='card quota' id=history><h2>Provider reading history</h2>" +
            "".join(rows) + "</details></section>")


def quota_form(csrf, error=""):
    today = datetime.date.today().isoformat()
    try:
        history = quota_history()
    except (OSError, ValueError):
        return ("<section class=card><h2>Update broadband balance</h2>"
                "<p role=alert>Cannot read saved history. Restore a valid copy before saving.</p>"
                "<a href=/>Back to dashboard</a></section>")
    previous = history[-1] if history else {}
    plan = previous.get("plan", "")
    end = previous.get("end", "")
    earliest = f"min='{previous['asof']}' " if history else ""
    choice = ""
    if history:
        options = "".join(f"<option value={key}>{name}</option>" for key, name in QUOTA_ACTIONS.items())
        choice = f"<label>Entry type<select name=action>{options}</select></label>"
    if end < today:
        end = ""
    return ("<section class=card><h2>Update broadband balance</h2>"
            "<p>Enter the total allowance, balance and last valid day from your provider. "
            "Include top-ups in the plan size. To revise a reading for the same day, choose Correction. "
            "Earlier readings stay in your history.</p>"
            f"<strong role=alert>{html.escape(error)}</strong><form class=grid method=post action=/quota>"
            f"<input type=hidden name=csrf value='{html.escape(csrf)}'>"
            f"<input type=hidden name=revision value='{len(history)}'>{choice}"
            f"<label>Plan size (GB)<input required type=number min=0.001 step=0.001 name=plan value='{plan}'></label>"
            "<label>Remaining (GB)<input required type=number min=0 step=0.001 name=left></label>"
            f"<label>Reading date<input required type=date name=asof {earliest}max='{today}' value='{today}'></label>"
            f"<label>Cycle ends<input required type=date name=end min='{today}' value='{end}'></label>"
            "<button class=main>Save balance</button></form><p><a href=/>Cancel</a></p></section>"
            + quota_history_html(history))


def save_quota(form):
    with QUOTA_LOCK:
        history = quota_history()
        if "revision" in form and form["revision"] != str(len(history)):
            raise QuotaError("Another reading was saved. Check the new history before saving again.")
        now = datetime.datetime.now().astimezone()
        row = quota_entry(form, history[-1] if history else None,
                          form.get("action", "reading"), now.isoformat(timespec="seconds"))
        if row["end"] < now.date().isoformat():
            raise QuotaError("Enter a cycle that is still active.")
        history.append(row)
        write_private(QUOTA_FILE, json.dumps(dict(version=1, readings=history)))


def main_page(csrf, rows, manual, mobile, usage, links, log):
    info = dict(rows)
    pve = info.pop("Proxmox VE internet", "unknown")
    pbs = info.pop("Backup server (PBS) internet", "unknown")
    info.pop("Mobile public IP", None)
    wifi, signal = info.get("Wi-Fi network", "-"), info.get("Signal", "-")
    readiness = info.pop("Hotspot readiness", "Unknown")
    kind = kind_of(pve)
    title = {"mob": "Mobile data", "lan": "LAN broadband", "bad": "Route unknown"}[kind]

    def button(action, label, css=""):
        return ("<form method=post action=/act><input type=hidden name=csrf value=%s>"
                "<input type=hidden name=action value=%s><button class='%s'>%s</button></form>" % (csrf, action, css, label))

    def tile(cls, title, value, sub):
        return ("<div class='tile %s'><h3>%s</h3><div class=big>%s</div><div class=sub>%s</div></div>"
                % (cls, title, value, sub))

    bars, word = signal_bars(signal)
    hero = (f"<section class='hero {kind}'>{RACK_ART}<div class=hero-text>"
            f"<div class=eyebrow><i></i>Current route</div><h1>{title}</h1>"
            f"<p>{icon('router')} Wi-Fi &nbsp;{html.escape(wifi)}</p>"
            f"<p>{icon('phone')} Mobile first {'on' if mobile else 'off'}</p></div>"
            f"<div class=standby><span>Hotspot readiness</span><b>{html.escape(readiness)}</b></div></section>")
    tiles = tile(kind_of(pve), "Proxmox VE", html.escape(pve), "Host")
    if VMID:
        tiles += tile(kind_of(pbs), "Backup server", html.escape(pbs), "VM " + html.escape(VMID))
    tiles += tile("", "Wi-Fi signal", bars + html.escape(signal), word)
    path = ("<section class='card routes'><h2>Where your traffic goes</h2><div class=paths>"
            + flow("server", "Proxmox VE", pve) + (flow("backup", "Backup server", pbs) if VMID else "")
            + "</div><div class=tiles>" + tiles + "</div></section>")
    details = "".join("<tr><th scope=row>%s<td><b>%s</b>" % (html.escape(k), html.escape(v)) for k, v in info.items())
    main = ""
    if manual:
        main = button("mobile_off" if mobile else "mobile_on",
                      "Go back to LAN as normal path" if mobile else "Always use mobile data (LAN as backup)", "main")
    other = "".join(button(a, label) for a, label in (
        ("use30", "Hotspot for 30 minutes"), ("use120", "Hotspot for 2 hours"),
        ("auto", "Back to automatic"), ("retry", "Search for Wi-Fi again")) if manual or a == "retry")
    controls = ("<section class='card controls' id=controls><div class=heading><h2>Controls</h2>"
                f"<a class=pill href=/wifi>{icon('router')} Wi-Fi networks</a></div>"
                f"{main}<div class=grid>{other}</div>"
                "<p class=mute>Changes take up to 2 minutes.</p></section>")
    connection = panel("connection-details", "Connection details", "sliders",
                       "<table>" + details + "</table><p><a class=pill href=/wifi>Wi-Fi networks</a></p>" + links)
    if not manual:
        controls = ("<section class=card id=controls><h2>Monitor mode</h2>"
                    "<p>Wi-Fi changes and failover controls are disabled.</p></section>")
        connection = panel("connection-details", "Connection details", "sliders",
                           "<table>" + details + "</table>" + links)
    return ("<meta http-equiv=refresh content=30>"
            "<nav aria-label='Dashboard'><a href=#usage>Data usage</a><a href=#connections>Connections</a>"
            "<a href=#controls>Controls</a><a class=refresh href=/ aria-label='Refresh now'>"
            + icon("refresh") + "<span>Refresh now</span></a></nav>"
            + hero + quota_html() + usage
            + "<div id=connections class=panels>" + connection + history_html(log) + "</div>"
            + path + controls + panel("activity-log", "Activity log", "log", "<pre>" + html.escape(
                "\n".join(log.splitlines()[-12:])) + "</pre>")
            + "<footer>Proxmox VE &nbsp;·&nbsp; Dashboard refreshes every 30 seconds</footer>")


LOGIN = """<div class='card login'><h1>Sign in</h1><p role=alert>%s</p><form method=post action=/login>
<label>Password<input type=password name=password required autocomplete=current-password></label>
<label>6-digit code<input name=code inputmode=numeric required autocomplete=one-time-code></label>
<button class=main>Sign in</button></form></div>"""


class Handler(http.server.BaseHTTPRequestHandler):
    timeout = 20

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.client_address[0], fmt % args))

    def allowed(self):
        ip = ipaddress.ip_address(self.client_address[0])
        return any(ip in n for n in NETS)

    def send(self, body, code=200, cookie=None, location=None):
        data = (PAGE % body).replace("</html>", "<script>%s</script></html>" % PAGE_JS).encode()
        self.send_response(code)
        if location:
            self.send_header("Location", location)
        if cookie:
            self.send_header("Set-Cookie", "s=%s; Secure; HttpOnly; SameSite=Strict; Path=/" % cookie)
        for k, v in (("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(data))),
                     ("Cache-Control", "no-store"), ("X-Frame-Options", "DENY"),
                     ("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; script-src 'sha256-%s'; form-action 'self'" % PAGE_HASH)):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def session(self):
        for part in self.headers.get("Cookie", "").split(";"):
            s = SESSIONS.get(part.strip()[2:]) if part.strip().startswith("s=") else None
            if s and s["until"] > time.time():
                return s

    def do_GET(self):
        if not self.allowed():
            return self.send("Not allowed", 403)
        s = self.session()
        if not s:
            return self.send(LOGIN % "")
        if self.path == "/quota":
            return self.send(quota_form(s["csrf"]))
        if self.path == "/wifi":
            if not armed():
                return self.send("Monitor mode", 403)
            return self.send(wifi_page(s["csrf"]))
        log = read(LOG)
        self.send(main_page(s["csrf"], status(), armed(),
                            os.path.exists(CONF_DIR + "/schedule"), usage_html() + (lines_html(s["csrf"]) if PROBES else "") + pbs_html(), addresses_html(), log))

    def do_POST(self):
        if not self.allowed():
            return self.send("Not allowed", 403)
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self.send("Bad request", 400)
        if not 0 <= length <= 2048:
            return self.send("Bad request", 400)
        form = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", "replace")).items()}
        now, ip = time.time(), self.client_address[0]
        if self.path == "/login":
            with LOGIN_LOCK:
                return self.login(ip, form, now)
        s = self.session()
        if self.path not in ("/act", "/wifi", "/quota") or not s or not hmac.compare_digest(form.get("csrf", "").encode(), s["csrf"].encode()):
            return self.send("Not allowed", 403)
        if self.path == "/quota":
            try:
                save_quota(form)
            except QuotaError as exc:
                return self.send(quota_form(s["csrf"], str(exc)), 400)
            except (KeyError, ValueError):
                return self.send(quota_form(s["csrf"], "Check the plan, remaining GB and dates. Use the latest reading."), 400)
            except OSError:
                return self.send(quota_form(s["csrf"], "Could not save your reading."), 500)
            return self.send("", 303, location="/")
        if self.path == "/act" and form.get("action") == "speed":
            if not PROBES:
                return self.send("Tests disabled", 403)
        elif not armed():
            return self.send("Monitor mode", 403)
        if self.path == "/wifi":
            message = ""
            if form.get("do") == "connect":
                try:
                    ssid = bytes.fromhex(form["ssid"]) if "ssid" in form else form.get("name", "").encode()
                    message = connect(ssid, form.get("password", ""), form.get("buttons") == "1", ip)
                except (ValueError, OSError):
                    message = "That did not work. Your previous settings were kept."
            return self.send(wifi_page(s["csrf"], message, scan()))
        act(form.get("action", ""))
        self.send("", 303, location="/")

    def login(self, ip, form, now):
        count, since = FAILS.get(ip, (0, now))
        if now - since > LOCK_SECONDS:
            count, since = 0, now
        if count >= LOCK_AFTER:
            return self.send(LOGIN % "Too many attempts. Wait 15 minutes.", 429)
        conf = json.loads(read(CONF_DIR + "/auth.json", "{}"))
        if conf and check_login(conf, form.get("password", ""), form.get("code", ""), now):
            FAILS.pop(ip, None)
            sid = secrets.token_urlsafe(32)
            SESSIONS[sid] = {"until": now + SESSION_TTL, "csrf": secrets.token_urlsafe(24)}
            return self.send("", 303, cookie=sid, location="/")
        FAILS[ip] = (count + 1, since)
        return self.send(LOGIN % "Wrong password or code.", 401)


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True

    def __init__(self, address, context):
        self.context = context
        super().__init__(address, Handler)

    def finish_request(self, request, client_address):
        # handshake in the worker thread, so one slow client cannot block others
        request.settimeout(20)
        try:
            tls = self.context.wrap_socket(request, server_side=True)
        except (OSError, ssl.SSLError):
            return
        super().finish_request(tls, client_address)
        tls.close()


def serve():
    threading.Thread(target=sample_usage, daemon=True).start()
    if PROBES:
        threading.Thread(target=sample_latency, daemon=True).start()
    if VMID:
        threading.Thread(target=sample_pbs, daemon=True).start()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(CONF_DIR + "/cert.pem", CONF_DIR + "/key.pem")
    Server(("127.0.0.1", PORT), context).serve_forever()


if __name__ == "__main__":
    {"setup": setup, "serve": serve}.get(sys.argv[1] if len(sys.argv) > 1 else "", lambda: sys.exit(__doc__))()
