# Daily network usage report

Run `scripts/daily_usage.py` on the Proxmox VE node with Python 3.9 or newer and an account permitted to use local `pvesh` (usually root). It reads the previous complete UTC day from weekly RRD network averages and writes a text report to standard output. The default node is the local short hostname. Set `HOTSPOT_NODE` to override it and leave `HOTSPOT_PBS_VMID` empty to report only the node. To include a Proxmox Backup Server QEMU VM on this node, set `HOTSPOT_PBS_VMID` to its actual VM ID.

```sh
python3 scripts/daily_usage.py --help
sudo python3 -IB /opt/proxmox-hotspot/scripts/daily_usage.py
```

The report expects epoch-aligned half-hour samples. Missing readings reduce coverage and are shown in the report. An incompatible archive resolution or failed query returns an error. Host and guest totals can overlap. Interface totals may include local traffic and differ from provider billing.

## Optional systemd timer

Keep the report in its own system service and timer. Save the following service as `/etc/systemd/system/hotspot-daily-usage.service` on the reporting node if you want to schedule it. Adjust the script path to match your installation. The service loads optional settings from `/etc/hotspot-console/site.env`, for example `HOTSPOT_NODE=node-example` and `HOTSPOT_PBS_VMID=`.

```ini
[Unit]
Description=Proxmox daily network usage report

[Service]
Type=oneshot
EnvironmentFile=/etc/hotspot-console/site.env
EnvironmentFile=-/etc/hotspot-console/report.env
ExecStart=/usr/bin/python3 /opt/proxmox-hotspot/scripts/daily_usage.py
```

Save the timer as `/etc/systemd/system/hotspot-daily-usage.timer`. It runs at 08:00 UTC and reports the previous day. Following downtime, a catch-up run covers the most recent complete UTC day.

```ini
[Unit]
Description=Run the Proxmox network usage report daily

[Timer]
OnCalendar=*-*-* 08:00:00 UTC
Persistent=true

[Install]
WantedBy=timers.target
```

After saving the units, run the following as root. Preview one actual report in the local journal before enabling a timer or configuring delivery.

```sh
systemd-analyze verify /etc/systemd/system/hotspot-daily-usage.{service,timer}
systemctl daemon-reload
systemctl start hotspot-daily-usage.service
journalctl -u hotspot-daily-usage.service -n 25
systemctl enable --now hotspot-daily-usage.timer
systemctl list-timers hotspot-daily-usage.timer
```

## Optional local mail

For delivery through an existing `/usr/sbin/sendmail`-compatible mail transport, set `HOTSPOT_REPORT_FROM` and `HOTSPOT_REPORT_TO` to one valid address each in a separate root-only `/etc/hotspot-console/report.env` (mode 0600) and add `--send` to its `ExecStart`. The timer shown above writes to the journal. Both settings and `--send` are required for submission. Run `systemctl daemon-reload` after editing the unit. Do not include real addresses in the source tree. Use the same plain assignment format, one address per value, with no display names. For example, replace these deliberately invalid addresses only on the target node.

```ini
HOTSPOT_REPORT_FROM=monitor@example.invalid
HOTSPOT_REPORT_TO=operator@example.invalid
```

Check the next timer run and the local mail queue to confirm submission. Stop scheduling with `systemctl disable --now hotspot-daily-usage.timer`.

The script keeps one submission marker per UTC report date in `/var/lib/hotspot-daily-usage`. A successful marker records acceptance by the local mail transport. A pending marker preserves the date after ambiguous submission failures. Check the local mail logs and queue before removing a pending marker or retrying delivery.

## Verify with fixtures

Run this from the checkout. The tests mock both the Proxmox query and local mail command.

```sh
python3 -B -m unittest discover -s tests -p test_daily_usage.py
```
