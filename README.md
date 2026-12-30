# Lab Hotspot for Proxmox VE

A self-hosted dashboard for a single Proxmox VE node with wired broadband and an optional dedicated Wi-Fi adapter. See seven days of interface usage, track a provider allowance, inspect recent route changes and optionally compare traffic from a local Proxmox Backup Server VM. The dashboard uses Python's standard library and inline graphics. No web build, package registry, CDN or cloud account is required.

<picture>
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/images/dashboard.png">
  <img src="docs/images/dashboard.gif" alt="Lab Hotspot dashboard showing broadband quota, LAN and Wi-Fi usage, PBS traffic, switching history and connection details">
</picture>

This preview uses fictional readings, network names and addresses. [Watch the 15-second tour](docs/images/dashboard.gif) or [open the still screenshot](docs/images/dashboard.png).

**Start in monitor mode.** Installation copies files and leaves every service stopped. The dashboard binds to IPv4 loopback. You can try it without root or a Proxmox host. Wi-Fi failover is experimental and requires separate enrollment and activation. This community project is unaffiliated with Proxmox.

**Experimental release.** The automated checks exercise simulated routes and a staged installation. Physical Wi-Fi failover has not been verified on a separate Proxmox node. Start with the offline demo and use a noncritical standalone node for your first trial.

## 1. Try it without installing

Download the source archive, extract it and open a terminal in the folder containing this README. Use Linux with Python 3.11 or newer. Run the following as a regular user.

```sh
python3 --version
preview=$(mktemp -d)
python3 -IB scripts/demo.py > "$preview/hotspot-preview.html"
printf 'Open %s/hotspot-preview.html in your browser.\n' "$preview"
```

Open the HTML file in a browser. Try **Connections → Connection details** and **Switching history**. The preview uses [fictional counters and balances](examples/usage.json). It does not import data, start a server, send mail, probe networks or change routes.

For the test suite use Bash, OpenSSL, standard Linux utilities and a writable temporary directory that permits execution of shell fixtures. The tests create their own temporary certificates and use loopback HTTPS and simulated network commands.

```sh
bash scripts/test.sh
work=$(mktemp -d)
bash install.sh --stage "$work/root"
find "$work/root" -type f
```

This last command lists the proposed installation. Staging writes to a new directory only. To review a distribution, run `python3 -IB scripts/release_check.py` from an unmodified source tree.

## 2. Check the target

Use a standalone Proxmox VE 9 node with a working wired IPv4 default route. The project was developed against the PVE 9 family. This portable distribution has been exercised in isolated tests. It has not been through a live switchover on your hardware.

Use a protected management connection. Review the scripts before running privileged commands. Keep a working local console and an independent configuration backup. Avoid changing a cluster's management, storage, migration or quorum path. Do not mix this installation with another hotspot daemon, a cron watchdog or existing units using these names.

Run on the node as root, from the extracted source directory.

```sh
pveversion
python3 --version
command -v python3 openssl ip systemctl
ip -br link
ip -4 route show default
ip -4 route get 9.9.9.9
bridge link
timedatectl status
ss -ltn
```

Identify the **wired route device**, **wired gateway**, **physical Ethernet port** and **Wi-Fi interface**. For example, a route of `default via 192.0.2.1 dev vmbr0` uses bridge `vmbr0`. A bridge member such as `eno1` is the physical counter source. The example addresses are reserved for documentation. Replace them. Timing matters for login codes. Choose an unused loopback port, normally 8099.

The basic install needs Python 3.11+, OpenSSL, Bash, systemd and iproute2. An SSH client and an account permitted to forward local ports are needed on your workstation. Wi-Fi status uses `iw` when available. Missing Wi-Fi readings are expected if no adapter is installed. No third-party Python modules are needed. Optional features have additional requirements below.

## 3. Install and configure monitoring

```sh
bash install.sh --install
editor /etc/hotspot-console/site.env
```

The installer refuses existing targets. If it stops, review the conflicting files before continuing. Never overwrite another installation. The installed [settings template](examples/site.env.example) is root-only. Use plain unquoted values, one assignment per line. Keep all keys, including empty ones. No spaces around the equals sign. Do not add credentials or shell commands.

| Key | What to set |
| --- | --- |
| HOTSPOT_WIRED | Interface selected for the primary IPv4 route |
| HOTSPOT_LAN_PORT | Physical port to count. A bridge's own counters can miss guest traffic |
| HOTSPOT_GATEWAY | Actual wired router IPv4 address |
| HOTSPOT_WIFI | Dedicated wireless interface. Leave a distinct unused name for wired-only monitoring |
| CONSOLE_PORT | Free port from 1024 through 65535 |
| HOTSPOT_PROBES | Keep 0 to avoid external latency and speed requests |
| HOTSPOT_ENABLE | Leave 0 for monitoring |
| HOTSPOT_NODE | Blank selects the short host name. Otherwise use this node's exact PVE name |
| HOTSPOT_PBS_VMID | Blank disables PBS. Otherwise use the ID of a local QEMU guest |
| HOTSPOT_PBS_IP | Blank unless the guest already uses a private IPv4 NAT link through this host |

```sh
python3 -IB /opt/proxmox-hotspot/scripts/site.py check
python3 -IB /opt/proxmox-hotspot/console/hotspot-console.py setup
systemctl enable --now hotspot-console.service
systemctl is-active hotspot-console.service
ss -ltn | grep '127.0.0.1:8099'
openssl x509 -in /etc/hotspot-console/cert.pem -noout -fingerprint -sha256
```

Enter a unique password of at least 12 characters. Enroll the displayed secret in a TOTP authenticator with six digits and a 30-second period. Keep an offline recovery copy. Treat the enrollment screen as secret. Do not include it in screenshots or support tickets. Change 8099 throughout if you chose a different port.

## 4. Sign in

On your workstation substitute your existing SSH destination for NODE and run the following. Leave the tunnel running.

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18099:127.0.0.1:8099 NODE
```

Open **https://127.0.0.1:18099/**. Compare the browser certificate's SHA-256 fingerprint with the value obtained on the node. Stop on any mismatch. The bundled certificate is self-signed. Trust it only after verification. Enter the password and current authenticator code. No inbound firewall opening is necessary. Never expose the dashboard directly on the Internet. Close the tunnel when finished.

## 5. Use the dashboard

- **Usage** starts with a baseline. Wait for the next minute sample. The bars use decimal units and include local transfers. Reboots, missing samples and changes of adapter can affect totals. Keep the same counter source within a reporting period.
- **Broadband quota → Update balance** stores readings from your provider. Enter the full allowance, remaining amount, reading date and inclusive cycle end. Update on separate days. Corrections, top-ups and renewals start fresh comparisons. A current forecast needs a reading today and an earlier comparable one. Refreshing the page does not contact the provider.
- **Connections** expands the local addresses and route history independently. Open and closed preferences survive 30-second refreshes if browser storage is enabled. The recent activity log may contain network names.
- **PBS** reads the local guest's weekly RRD via pvesh and summarizes the last 48 finished half-hours. Without an existing NAT link and the optional conntrack utility, connection attribution stays unknown. Matched windows require continuous samples. Guest totals can include local backups and overlap host totals. This software creates no guest routes or NAT rules.
- **Line quality** is optional. Set HOTSPOT_PROBES to 1 only if curl is available and external checks are acceptable. Restart the console after changing settings. It checks Cloudflare connectivity every five minutes. A manual speed test transfers approximately 12 MB per reachable line. It uses existing interface routes. A standby adapter without an internet route can fail the check.
- **Daily report** prints the preceding complete UTC day by default. See [daily reports and optional mail](docs/DAILY-REPORT.md). Delivery requires a separately configured local mail transport, explicit addresses and an opt-in flag.

## 6. Optional failover and maintenance

- [Set up the dedicated radio, preview the watchdog and activate it](docs/FAILOVER.md)
- [Recover wired access, troubleshoot, upgrade, back up or uninstall](docs/OPERATIONS.md)
- [Keep credentials and saved data private](SECURITY.md)

These steps are independent of ordinary monitoring. Enabling failover can interrupt sessions, change the public source address and consume mobile data. An adapter, a working hotspot and a local recovery console are essential. Do not enable it simply to view charts.

## License

Lab Hotspot is distributed under the [MIT License](LICENSE). Keep the copyright and permission notice with copies or substantial portions of the software.
