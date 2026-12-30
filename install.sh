#!/bin/bash
# New installations only. No package installation, service enablement or live routing.
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
case ${1:-} in
  --stage)
    [[ $# == 2 && $2 == /* && ! -e $2 && ! -L $2 ]] || { echo 'Use a new absolute staging directory' >&2; exit 2; }
    root=$2
    mkdir -m 700 -- "$root" ;;
  --install)
    [[ $# == 1 && $EUID == 0 ]] || { echo 'Run --install as root on the target node' >&2; exit 2; }
    root=
    command -v pveversion >/dev/null || { echo 'Expected a Proxmox VE node' >&2; exit 1; }
    for command in python3 openssl ip systemctl; do command -v "$command" >/dev/null || exit 1; done
    python3 -IB -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else "Python 3.11+ required")'
    for name in hotspot-console.service wpa-hotspot.service hotspot-failover.service hotspot-failover.timer; do
      if systemctl cat "$name" >/dev/null 2>&1; then echo "Existing unit $name. Stop and review." >&2; exit 1; fi
    done ;;
  *) echo "Usage: bash install.sh --stage /new/absolute/path | --install"; exit 2 ;;
esac
opt="$root/opt/proxmox-hotspot"
etc="$root/etc/hotspot-console"
units="$root/etc/systemd/system"
watch="$root/usr/local/sbin/hotspot-failover.sh"
for dest in "$opt" "$etc" "$watch" "$root/run/hotspot" "$root/usr/local/sbin/hotspot-console.py" \
  "$root/etc/cron.d/hotspot-failover" "$root/var/log/hotspot-failover.log" \
  "$units"/{hotspot-console.service,wpa-hotspot.service,hotspot-failover.service,hotspot-failover.timer}; do
  [[ ! -e $dest && ! -L $dest ]] || { echo "Refusing to overwrite $dest" >&2; exit 1; }
done
install -d -m 700 "$etc" "$opt" "$opt/console" "$opt/scripts"
install -m 600 examples/site.env.example "$etc/site.env"
install -m 700 console/hotspot-console.py "$opt/console/"
install -m 700 scripts/{site,daily_usage}.py "$opt/scripts/"
install -D -m 700 host/hotspot-failover.sh "$watch"
for unit in hotspot-console.service wpa-hotspot.service hotspot-failover.service hotspot-failover.timer; do
  install -D -m 644 "packaging/$unit" "$units/$unit"
done
if [[ -z $root ]]; then systemctl daemon-reload; fi
printf 'Files installed under %s. Services remain stopped. Follow README.md.\n' "${root:-/}"
