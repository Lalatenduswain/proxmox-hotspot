# Optional Wi-Fi failover

Run only on a standalone test node with a dedicated unmanaged Wi-Fi adapter. Keep physical console access throughout activation and the first switchover. Read [wired recovery](OPERATIONS.md) before proceeding.

## Requirements

- One IPv4 default route through the configured wired gateway with metric 0. No other gateway managers, policy routing, competing defaults, or existing routes using metrics 100 and 900. Do not use a clustered production management path.
- A supported USB or internal Wi-Fi radio with firmware, a separate WPA2-Personal hotspot with DHCPv4, and working DNS that remains reachable after a switch. Use different LAN and hotspot subnets. No captive portals, guest bridge, IPv6 failover, bonding or WPA3-only enrollment is provided.
- The watchdog operates on the host. A bridged guest using its own router will not automatically follow it. A USB disconnect may leave only the lower-priority wired default until manual recovery.

Inspect from the local console as root.

```sh
ip -4 rule show
ip -4 route show table main
iw dev
rfkill list
command -v iw wpa_cli wpa_supplicant ip ping dhclient flock awk sysctl
```

Verify the interface is dedicated, outside bridges, has no IPv4 address and is not owned by another network manager. The radio unit disables IPv6 on that adapter for this boot. The watchdog uses ICMP to 1.1.1.1, 8.8.8.8 and 9.9.9.9. A network that blocks all three may be misclassified.

On a compatible Debian-based PVE node, check missing packages with the following simulation. Install only missing packages after reviewing the proposed changes. Stop if PVE packages would be removed.

```sh
apt-get -s install iw wpasupplicant iputils-ping isc-dhcp-client rfkill
```

If needed and the reviewed transaction is acceptable, run the same command without `-s`. The [Debian DHCP client package](https://packages.debian.org/trixie/isc-dhcp-client) is deprecated. This version requires its dhclient interface. The watchdog suppresses the normal lease script with `-sf /bin/true` and uses temporary files under /run. If your host cannot support this or denies the operation, stay in monitor mode. Do not disable host protection. Firmware and driver installation are hardware specific.

## Enroll and preview

1. Complete monitor setup. Confirm the settings match the route and the actual radio. Keep HOTSPOT_ENABLE at 0. Record the original `ip -4 route show default` for recovery.
2. Run the following on the node. Use a simple printable SSID and an 8–63 character WPA2 passphrase. The generated private configuration contains a reusable network key. Enrollment refuses to overwrite a saved network.

```sh
python3 -IB /opt/proxmox-hotspot/scripts/site.py enroll
systemctl start wpa-hotspot.service
systemctl is-active wpa-hotspot.service
```

3. Wait for association. Replace WLAN_DEVICE with the configured Wi-Fi name. Confirm that the reported network is the intended hotspot.

```sh
iw dev WLAN_DEVICE link
wpa_cli -p /run/wpa_supplicant-hotspot -i WLAN_DEVICE status
python3 -IB /opt/proxmox-hotspot/scripts/site.py dry-run
```

The dry run sends probes without taking a lease, changing routes or writing watchdog state. A message requesting a fresh lease is normal. **Neither association nor this preview proves backup internet connectivity.** If the checks fail, stop the radio with `systemctl stop wpa-hotspot.service` and troubleshoot.

## Enable only after reviewing the preview

Use a noncritical maintenance window. Set HOTSPOT_ENABLE to 1 in the root-owned site file, then run these commands while the wired route is healthy. Do not put an arm file in your repository.

```sh
editor /etc/hotspot-console/site.env
python3 -IB /opt/proxmox-hotspot/scripts/site.py dry-run &&
  install -m 600 /dev/null /etc/hotspot-console/armed &&
  systemctl start hotspot-failover.service
systemctl status --no-pager hotspot-failover.service
ip -4 addr show dev WLAN_DEVICE
ip -4 route get 9.9.9.9
cat /run/hotspot/gw
```

Check the output before taking the next step. A successful one-shot service can show inactive afterward. The initial check should leave wired selected and acquire a Wi-Fi address and gateway. If either is missing, if DNS changed, or if the selected device is unexpected, disarm and follow [recovery](OPERATIONS.md). Do not rely solely on exit status.

```sh
systemctl enable wpa-hotspot.service
systemctl enable --now hotspot-failover.timer
systemctl restart hotspot-console.service
systemctl list-timers hotspot-failover.timer
```

The timer checks at roughly one-minute intervals. Three consecutive failed wired probes normally trigger a hotspot check. If Wi-Fi succeeds, the watchdog preserves wired fallback at metric 900, selects Wi-Fi at metric 100 and verifies the route. Three good wired runs restore the primary route. If Wi-Fi fails too, the watchdog attempts a wired fallback. A confirmed route and internet reachability are different observations.

## First controlled test

With the local console still available, use **Controls → Hotspot for 30 minutes**. The wired route will intentionally change. Check the selected device with `ip -4 route get 9.9.9.9`, DNS with `getent ahostsv4 debian.org`, and an application you normally use. Check Switching history for a confirmed result. Then select **Back to automatic** and verify wired recovery after three good runs. Do not unplug the wired link for this first test.

**Always use mobile data** persists across restarts. It can incur substantial charges. Use **Go back to LAN as normal path** to stop that preference. **Wi-Fi networks** can add another protected network while wired is selected. Use the hotspot-buttons checkbox to select the network for manual requests.

Disarm before changing devices, network ownership or gateway settings. The timer is not an independent hardware recovery mechanism.
