# Operations and recovery

All node commands assume a root shell on the **local console**. Read the commands first. Substitute the gateway and interface names you recorded before installation. Do not copy example addresses into live route commands.

## Return to wired service

If the portal works, first select **Back to automatic** while broadband is healthy. Allow three successful checks. Verify `ip -4 route get 9.9.9.9` and `ip -4 route show default` against your original wired route.

If access is uncertain or the adapter disappeared, use the physical console. Stop further switches, retain the current fallback and wait for an in-progress watchdog to finish.

```sh
rm -f /etc/hotspot-console/armed
systemctl disable --now hotspot-failover.timer
systemctl stop hotspot-console.service
systemctl is-active hotspot-failover.service
ip -4 route show default
ip -4 route get 9.9.9.9
```

If the one-shot is active or activating, wait for it to leave that state. **Only if the intended wired route is absent**, first confirm the wired link and gateway are usable. Restore the original single gateway from the console. The following template applies only to the supported simple metric-zero setup.

```sh
ip -4 route replace default via WIRED_GATEWAY dev WIRED_DEVICE metric 0
ip -4 route get 9.9.9.9
ping -I WIRED_DEVICE -c 3 WIRED_GATEWAY
getent ahostsv4 debian.org
```

Confirm actual management and internet connectivity over wired before releasing Wi-Fi. Compare the table with the saved baseline. Remove **only** matching entries introduced by this watchdog. Skip any entry that is absent or not positively identified.

```sh
ip -4 route show table main
cat /run/hotspot/gw /run/hotspot/address
ip -4 route del default via WIFI_GATEWAY dev WLAN_DEVICE metric 100
ip -4 route del default via WIRED_GATEWAY dev WIRED_DEVICE metric 900
ip -4 addr del WIFI_ADDRESS/32 dev WLAN_DEVICE
```

The watchdog can temporarily use 1.1.1.1/32 for a Wi-Fi probe. If interrupted, compare with your baseline before removing a leftover probe route. Never flush the entire table. If the wired path is still unavailable, preserve the working path and troubleshoot locally.

After verified recovery disable the optional radio, set HOTSPOT_ENABLE back to 0 in site.env and clear pending manual requests. The radio unit changes per-interface IPv6 settings for the running boot. Restore the original values if you repurpose the adapter. Keep unrelated network services untouched.

```sh
systemctl disable --now wpa-hotspot.service
editor /etc/hotspot-console/site.env
rm -f /etc/hotspot-console/schedule /run/hotspot/force /run/hotspot/pinned
python3 -IB /opt/proxmox-hotspot/scripts/site.py check
systemctl start hotspot-console.service
```

## Backup, restore and account recovery

Back up after disarming, with the console, timer and any optional daily timer stopped. Do not put backups inside a checkout. Choose a private root-only destination on encrypted storage. The following creates a private directory on the current system for a short-lived snapshot. Transfer it securely to your backup storage.

```sh
umask 077
snapshot=$(mktemp -d /var/backups/hotspot.XXXXXXXX)
cp -a /etc/hotspot-console "$snapshot/"
cp -a /opt/proxmox-hotspot /usr/local/sbin/hotspot-failover.sh "$snapshot/"
cp -a /etc/systemd/system/hotspot-console.service /etc/systemd/system/wpa-hotspot.service "$snapshot/"
cp -a /etc/systemd/system/hotspot-failover.service /etc/systemd/system/hotspot-failover.timer "$snapshot/"
printf '%s\n' "$snapshot"
```

If used, separately protect the optional mail units, submission markers in /var/lib/hotspot-daily-usage and the watchdog log. Runtime lock files and DHCP state under /run are temporary. Keep the old source archive or tag for rollback.

- **Restore data on the same host** with the console stopped. Restore the saved lan-usage.json, usage.json, broadband-quota.json and pbs-paths.json as needed, owned by root with mode 0600. A file may not exist until first use. Check site settings before starting. Never restore an arm file, schedule or pending force request automatically. Use new counter baselines and fresh credentials on different hardware.
- **Lost authenticator or password** requires trusted local access. Stop the console, make the backup above and move auth.json, cert.pem and key.pem into a separate private directory. Run the setup command from the README and restart the console. Verify the new certificate fingerprint and enroll the new key. The same procedure rotates the self-signed certificate. Do not delete the usage files.
- **Change radio credentials** after disarming and stopping the radio. Move wpa.conf, its backup if present and hotspot-ssid into a private backup. Repeat enrollment. Rotate a compromised passphrase at the access point too.
- **Upgrade** with failover disarmed. Run the test suite and stage the new release into a new directory. Compare staged scripts, units and site template against installed copies. Stop the console, preserve a snapshot, then install the reviewed replacement scripts and units at their matching paths using their staged permissions. Merge settings by hand. Keep the private site file and credentials. Run `systemctl daemon-reload`, repeat the configuration check and restart monitoring. Verify login, history and counters before following the activation guide again. For rollback use the matching snapshot and code together, retaining a copy of any newer readings. The fresh installer refuses upgrades by design.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Cannot open the portal | Confirm the SSH tunnel is running, both port numbers match, and the node listens on loopback. Inspect `systemctl status hotspot-console` and `journalctl -u hotspot-console -n 40` locally. |
| Code rejected | Check both clocks and wait for a new code. A code is single-use. Five failed attempts in the window can lock attempts for 15 minutes. |
| Wrong usage | Check the physical port and counter availability. Local LAN transfers are included. A large backup does not prove a provider charge. |
| PBS unknown | Verify the guest ID, local node and private guest address. A directly bridged VM does not provide NAT evidence. Allow a complete 30-minute window and a later RRD refresh. |
| Standby fails | Check radio association, firmware, the dedicated interface, ICMP policy and DHCP support. Review the system journal for access denials. Do not weaken host protection. |
| No change after arming | Check both activation controls, timer and log. A radio removed mid-switch can leave the metric-900 fallback. Use wired recovery. |

## Uninstall

Return to wired service first. Verify it from the local console and take a backup. Stop and disable the optional daily timer if installed. Remove only project-owned files installed by this distribution.

```sh
systemctl disable --now hotspot-console.service
systemctl disable --now hotspot-failover.timer wpa-hotspot.service
rm -f /etc/systemd/system/hotspot-console.service /etc/systemd/system/wpa-hotspot.service
rm -f /etc/systemd/system/hotspot-failover.timer /etc/systemd/system/hotspot-failover.service
rm -f /usr/local/sbin/hotspot-failover.sh
rm -f /opt/proxmox-hotspot/console/hotspot-console.py
rm -f /opt/proxmox-hotspot/scripts/site.py /opt/proxmox-hotspot/scripts/daily_usage.py
rmdir /opt/proxmox-hotspot/console /opt/proxmox-hotspot/scripts /opt/proxmox-hotspot
systemctl daemon-reload
ip -4 route show default
```

If you installed the daily units, remove those two unit files separately and reload systemd again. This leaves private settings, historical data, logs and delivery markers in place. Archive those outside the installation paths before a fresh install. Do not blindly remove directories or packages that might be shared.
