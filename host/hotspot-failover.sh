#!/bin/bash
# IPv4 failover for a dedicated Wi-Fi interface and a metric-zero wired default.
# Configuration is supplied by the service environment. Dry runs inspect the
# current routes and send probes, but never acquire leases or change state.
umask 077
export PATH="${PATH:+$PATH:}/usr/sbin:/usr/bin:/sbin:/bin"

reject() { printf 'hotspot-failover: %s\n' "$*" >&2; exit 2; }
DRY=0
if [[ $# == 1 && $1 == --dry-run ]]; then
  DRY=1
elif (( $# )); then
  reject 'usage: hotspot-failover.sh [--dry-run]'
fi

WIF="${HOTSPOT_WIFI:-}"
WIRED="${HOTSPOT_WIRED:-}"
WIRED_GW="${HOTSPOT_GATEWAY:-}"
ARM_FILE="${HOTSPOT_ARM_FILE:-/etc/hotspot-console/armed}"
NOTIFY="${HOTSPOT_NOTIFY:-}"
NAT_NET="${HOTSPOT_NAT_NET:-}"
CONF="${HOTSPOT_CONF:-/etc/hotspot-console/wpa.conf}"
STATE="${HOTSPOT_STATE_DIR:-/run/hotspot}"
DHCP_DIR="${HOTSPOT_DHCP_DIR:-/run}"
WPA_CTRL="${HOTSPOT_WPA_CTRL:-/run/wpa_supplicant-hotspot}"
ROTATE_COOLDOWN="${HOTSPOT_ROTATE_COOLDOWN:-600}"
FAILS_NEEDED=3
OKS_NEEDED=3
TARGETS="${TARGETS:-1.1.1.1 8.8.8.8 9.9.9.9}"
LOG="${HOTSPOT_LOG:-/var/log/hotspot-failover.log}"

valid_ipv4() {
  local octet
  [[ $1 =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || return 1
  for octet in ${1//./ }; do
    [[ $octet == 0 || $octet != 0* ]] && (( octet <= 255 )) || return 1
  done
}
valid_host() {
  valid_ipv4 "$1" && (( ${1%%.*} > 0 && ${1%%.*} != 127 && ${1%%.*} < 224 ))
}

[[ $WIF =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}$ && $WIF != lo ]] || reject 'set HOTSPOT_WIFI to a Wi-Fi interface'
[[ $WIRED =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,14}$ && $WIRED != lo && $WIRED != "$WIF" ]] || reject 'set HOTSPOT_WIRED to a distinct wired interface'
valid_host "$WIRED_GW" || reject 'set HOTSPOT_GATEWAY to a wired IPv4 gateway'
[[ $ROTATE_COOLDOWN =~ ^(0|[1-9][0-9]{0,8})$ ]] || reject 'invalid HOTSPOT_ROTATE_COOLDOWN'
if [[ -n $NAT_NET ]]; then
  valid_ipv4 "${NAT_NET%/*}" && [[ $NAT_NET =~ /([1-9]|[12][0-9]|3[0-2])$ ]] || reject 'invalid HOTSPOT_NAT_NET IPv4 CIDR'
fi
if [[ -n $NOTIFY ]]; then
  [[ $NOTIFY == /* && -f $NOTIFY && -x $NOTIFY ]] || reject 'HOTSPOT_NOTIFY must name an absolute executable file'
fi
read -r -a probes <<< "$TARGETS"
(( ${#probes[@]} )) || reject 'empty TARGETS'
for target in "${probes[@]}"; do valid_host "$target" || reject 'invalid IPv4 probe target'; done
PROBE_IP=${probes[0]}
LOOKUP_IP=${probes[-1]}
if [[ $LOOKUP_IP == "$PROBE_IP" ]]; then
  LOOKUP_IP=9.9.9.9
  [[ $PROBE_IP != "$LOOKUP_IP" ]] || LOOKUP_IP=1.1.1.1
fi

if (( !DRY )); then
  [[ ${HOTSPOT_ENABLE:-} == 1 && $ARM_FILE == /* && -f $ARM_FILE && ! -L $ARM_FILE ]] ||
    reject 'disarmed: live operation requires HOTSPOT_ENABLE=1 and an arm file'
  for interface in "$WIF" "$WIRED"; do
    ip link show dev "$interface" >/dev/null 2>&1 || reject "interface unavailable: $interface"
  done
  mkdir -p -- "$STATE" || reject 'cannot create state directory'
  exec 9>"$STATE/lock" || reject 'cannot open lock'
  flock -n 9 || exit 0
fi

dry() { echo "DRY: $*" >&2; }
log()  { if [ "$DRY" = 1 ]; then dry "$*"; else echo "$(date '+%F %T') $*" >> "$LOG"; fi; }
notify() {
  [[ -n $NOTIFY ]] || return 0
  if (( DRY )); then dry "would notify: $*"
  else "$NOTIFY" "$*" >/dev/null 2>&1 || log "notification hook failed"; fi
}
run()  { if [ "$DRY" = 1 ]; then dry "$*"; else "$@"; fi; }
run_quiet() { if [ "$DRY" = 1 ]; then run "$@"; else "$@" 2>/dev/null; fi; }
write_state() {
  if [ "$DRY" = 1 ]; then dry "would write $STATE/$1: $2"; else printf '%s\n' "$2" > "$STATE/$1"; fi
}

if [ "${FORCE_WIRED_FAIL:-}" = 1 ] && [ "${HOTSPOT_ALLOW_FORCE:-}" != 1 ]; then
  log "REFUSED: ignoring FORCE_WIRED_FAIL=1 without HOTSPOT_ALLOW_FORCE=1"
fi

wired_probe_skipped() {
  # A manual request or explicit test hook simulates a wired failure.
  [ "$FORCED" = 1 ] || { [ "${FORCE_WIRED_FAIL:-}" = 1 ] && [ "${HOTSPOT_ALLOW_FORCE:-}" = 1 ]; }
}
probe() {  # probe <dev>  -> 0 if internet reachable through that device
  local dev=$1 t
  [ "$dev" = "$WIRED" ] && wired_probe_skipped && return 1
  for t in "${probes[@]}"; do ping -I "$dev" -c1 -W2 "$t" >/dev/null 2>&1 && return 0; done
  return 1
}

counter() {
  local n
  n=$(cat "$STATE/$1" 2>/dev/null || echo 0)
  [[ $n =~ ^[1-9][0-9]{0,8}$ ]] || n=0
  case "$2" in inc) n=$((n + 1));; reset) n=0;; esac
  write_state "$1" "$n"
  printf '%s\n' "$n"
}

# A temporary Wi-Fi probe installs a host route. Check a different destination
# so that probe cannot masquerade as the active default route.
selected_device() {
  local route
  route=$(ip route get "$LOOKUP_IP" 2>/dev/null) || return 1
  awk 'NR == 1 {for (i=1; i<NF; i++) if ($i == "dev") {print $(i+1); exit} exit 1}' <<< "$route"
}

cur_ssid() { iw dev "$WIF" link 2>/dev/null | awk -F'SSID: ' '/SSID:/{print $2; exit}'; }

wpa_cmd() {  # change wpa_supplicant state (previewed in dry-run)
  if [ "$DRY" = 1 ]; then dry "wpa_cli $*"; else wpa_cli -p "$WPA_CTRL" -i "$WIF" "$@" >/dev/null 2>&1; fi
}

# Move on to the next configured Wi-Fi network (home networks first, phone
# hotspot last). Returns 1 when every network was tried without internet; the
# choice is then handed back to wpa_supplicant and retried after a cool-down.
rotate_wifi() {
  local nets count now n tried cur next nid nssid
  # a manual request is pinned to the phone hotspot
  [ "$FORCED" = 1 ] && return 1
  nets=$(wpa_cli -p "$WPA_CTRL" -i "$WIF" list_networks 2>/dev/null | awk -F'\t' '$1 ~ /^[0-9]+$/ {print $1 "\t" $2}')
  count=$(printf '%s\n' "$nets" | grep -c .)
  [ "$count" -gt 1 ] || return 1
  now=$(date +%s)
  if [ -s "$STATE/rot_wait" ] && [ "$now" -lt "$(cat "$STATE/rot_wait")" ]; then return 1; fi
  n=$(cat "$STATE/rot" 2>/dev/null || echo 0)
  [[ $n =~ ^[1-9][0-9]{0,8}$ ]] || n=0
  tried=$((n + 1))
  if [ "$tried" -ge "$count" ]; then
    log "every Wi-Fi network was tried without internet; pausing rotation"
    wpa_cmd enable_network all
    write_state rot_wait "$((now + ROTATE_COOLDOWN))"; write_state rot 0
    return 1
  fi
  cur=$(cur_ssid)
  next=$(printf '%s\n' "$nets" | awk -F'\t' -v cur="$cur" '{id[NR]=$1; ss[NR]=$2; if ($2==cur) c=NR} END{i=(c ? c % NR + 1 : 1); print id[i] "\t" ss[i]}')
  nid=${next%%$'\t'*}; nssid=${next#*$'\t'}
  log "trying Wi-Fi network '$nssid' next"
  wpa_cmd select_network "$nid"
  write_state rot "$tried"; write_state ssid ""
  return 0
}

# Use only the lease data. Suppress dhclient's default route and resolver
# script on acquisition and shutdown. A fresh directory scopes -x to this run.
fetch_lease() {
  local dir rc=0
  dir=$(mktemp -d "$DHCP_DIR/hotspot.XXXXXXXX") || return 1
  local -a options=(-sf /bin/true -pf "$dir/client.pid" -lf "$dir/client.leases" "$WIF")
  dhclient -4 -1 "${options[@]}" 9>&- >/dev/null 2>&1 || rc=1
  if [[ -s $dir/client.pid ]]; then
    if ! dhclient -4 -x "${options[@]}" 9>&- >/dev/null 2>&1; then
      log "could not stop dedicated DHCP client in $dir"
      return 1
    fi
  else
    rc=1
  fi
  if (( !rc )); then
    awk '/^lease[[:space:]]*\{/ {address=router=""}
         $1=="fixed-address" {address=$2}
         $1=="option" && $2=="routers" {router=$3}
         END {sub(/;.*/, "", address); sub(/[,;].*/, "", router); print address,router}' "$dir/client.leases" || rc=1
  fi
  rm -rf -- "$dir"
  return "$rc"
}

ensure_lease() {
  [[ -f $CONF ]] || return 1
  local ssid age=99999 lease address gateway previous
  ssid=$(cur_ssid)
  [[ -n $ssid ]] || return 1
  if [[ -s $STATE/gw ]] && valid_host "$(cat "$STATE/gw")"; then
    age=$(( $(date +%s) - $(stat -c %Y "$STATE/gw") ))
  fi
  previous=$(cat "$STATE/address" 2>/dev/null)
  if (( age > 1500 )) || ! valid_host "$previous" || [[ $(cat "$STATE/ssid" 2>/dev/null) != "$ssid" ]] ||
      ! ip -4 addr show dev "$WIF" | grep -Fq "inet $previous/32 "; then
    if (( DRY )); then
      dry "would acquire a dedicated DHCP lease on $WIF"
      dry "would apply the $WIF address and write $STATE/gw after a valid lease"
      dry "fresh lease required; cannot verify hotspot availability without changes"
      return 1
    fi
    lease=$(fetch_lease) || return 1
    read -r address gateway <<< "$lease"
    valid_host "$address" && valid_host "$gateway" && [[ $address != "$gateway" ]] || return 1
    [[ $(cur_ssid) == "$ssid" ]] || return 1
    # A /32 avoids installing a second connected route for overlapping LANs.
    # Retire only the address previously installed by this watchdog.
    ip -4 addr replace "$address/32" dev "$WIF" || return 1
    if valid_host "$previous" && [[ $previous != "$address" ]]; then
      ip -4 addr del "$previous/32" dev "$WIF" 2>/dev/null || log "previous Wi-Fi address unavailable"
    fi
    write_state address "$address" && write_state ssid "$ssid" && write_state gw "$gateway" || return 1
    RENEWED=1
  fi
  [[ -s $STATE/gw ]]
}

device=$(selected_device)
case "$device" in
  "$WIF") ACTIVE=hotspot ;;
  "$WIRED") ACTIVE=wired ;;
  *)
    log "cannot determine active route (observed=${device:-unknown}); skipping failover"
    exit 0
    ;;
esac

# Manual "use the hotspot now" (set by the web console): $STATE/force holds the
# expiry time. It never removes a route, and it cancels itself when it expires or
# when the hotspot has not worked for FORCE_TRIES runs.
FORCED=0
# the console saves the chosen hotspot name here
SSID_FILE="${HOTSPOT_SSID_FILE:-/etc/hotspot-console/hotspot-ssid}"
FORCE_SSID="${HOTSPOT_FORCE_SSID:-$(cat "$SSID_FILE" 2>/dev/null)}"
FORCE_TRIES=5
ALWAYS=0
read -r a_from a_to 2>/dev/null < "${HOTSPOT_SCHEDULE_FILE:-/etc/hotspot-console/schedule}" && [ "$a_from" = "$a_to" ] && ALWAYS=1
end_force() {
  log "manual hotspot request ended: $1"
  run rm -f "$STATE/force" "$STATE/pinned" "$STATE/ffails"
  wpa_cmd enable_network all
}
# Mobile-data window, switched on from the web console ("FROM TO" hours, e.g. "22 8";
# equal hours such as "0 0" mean always, with the LAN as backup).
# Inside the window it keeps a short manual request alive; outside it the request
# simply runs out. Paused after a failure or after "Back to automatic".
SCHED_FILE="${HOTSPOT_SCHEDULE_FILE:-/etc/hotspot-console/schedule}"
in_window() {
  local from to hour
  read -r from to 2>/dev/null < "$SCHED_FILE" || return 1
  [[ $from =~ ^([01]?[0-9]|2[0-3])$ && $to =~ ^([01]?[0-9]|2[0-3])$ ]] || return 1
  hour=$((10#$(date +%H)))
  [ "$from" != "$to" ] || return 0
  if [ "$from" -gt "$to" ]; then [ "$hour" -ge "$from" ] || [ "$hour" -lt "$to" ]
  else [ "$hour" -ge "$from" ] && [ "$hour" -lt "$to" ]; fi
}
pause_night() {  # try again in 30 minutes, or in 5 when mobile data is the normal path
  local from to wait=1800
  read -r from to 2>/dev/null < "$SCHED_FILE" && [ "$from" = "$to" ] && wait=300
  write_state sched_wait "$(($(date +%s) + wait))"
}
# Optional connection cleanup for guests routed through this host.
flush_nat() {
  [[ -n $NAT_NET ]] || return 0
  run_quiet conntrack -D -s "$NAT_NET" >/dev/null
  return 0
}

# The target probe describes reachability before the switch. The route lookup
# checks the kernel's choice independently, including when a command failed.
begin_switch() {
  SWITCH="$1 reason=$2 probe=$3"
  log "SWITCH ATTEMPT $SWITCH"
}
switch_failed() {
  log "SWITCH FAILED $SWITCH observed=${1:-unknown} error=$2"
}
check_route() {
  local observed
  if [ "$DRY" = 1 ]; then
    dry "would verify ip route get $LOOKUP_IP selects $1 before continuing"
    return 0
  fi
  observed=$(selected_device)
  if [ "$observed" != "$1" ]; then
    switch_failed "$observed" route-mismatch
    return 1
  fi
  [ "$2" = final ] && log "SWITCH CONFIRMED $SWITCH observed=$observed"
  return 0
}

switch_mobile() {
  begin_switch mobile failover ok
  if ! run ip route replace default via "$GW" dev "$WIF" onlink metric 100; then
    switch_failed "$(selected_device)" install-mobile
    return 1
  fi
  # Retain the wired fallback before removing the preferred metric-0 route.
  if ! run ip route replace default via "$WIRED_GW" dev "$WIRED" onlink metric 900; then
    switch_failed "$(selected_device)" install-lan-backup
    return 1
  fi
  if ! run_quiet ip route del default via "$WIRED_GW" dev "$WIRED" metric 0; then
    switch_failed "$(selected_device)" demote-lan
    return 1
  fi
  if ! check_route "$WIF" final; then
    # We removed this route ourselves. Restore its priority and keep both
    # fallback routes, since an inconclusive lookup cannot justify deleting one.
    if run ip route replace default via "$WIRED_GW" dev "$WIRED" onlink; then
      log "wired rollback requested; observed=$(selected_device || echo unknown)"
    else
      log "wired rollback failed"
    fi
    return 1
  fi
}

switch_lan() {
  local -a mobile_route=(default dev "$WIF" metric 100)
  # A lost lease may leave no gateway file on the failsafe path.
  if [ -n "$GW" ]; then mobile_route=(default via "$GW" dev "$WIF" metric 100); fi
  begin_switch lan "$1" "$2"
  if ! run ip route replace default via "$WIRED_GW" dev "$WIRED" onlink; then
    switch_failed "$(selected_device)" install-lan
    return 1
  fi
  # Never remove the existing Wi-Fi default based on a command exit code alone.
  check_route "$WIRED" before-cleanup || return 1
  if ! run_quiet ip route del default via "$WIRED_GW" dev "$WIRED" metric 900; then
    switch_failed "$(selected_device)" remove-lan-backup
    return 1
  fi
  if ! run_quiet ip route del "${mobile_route[@]}"; then
    switch_failed "$(selected_device)" remove-mobile
    return 1
  fi
  check_route "$WIRED" final
}

SKIP_FILE="${SCHED_FILE%/*}/schedule-skip"  # "Back to automatic", kept across reboots
lease_secs() {  # 180 seconds, but never past the end of the window
  local from to left=180
  read -r from to < "$SCHED_FILE"
  if [ "$from" != "$to" ] && [ "$((10#$(date +%H)))" -eq "$(((10#$to + 23) % 24))" ]; then left=$((3600 - 10#$(date +%M) * 60)); fi
  [ "$left" -lt 180 ] || left=180
  echo "$left"
}
if [[ -n $FORCE_SSID ]] && in_window && [ "$(date +%s)" -ge "$(cat "$STATE/sched_wait" 2>/dev/null || echo 0)" ] \
   && [ "$(date +%s)" -ge "$(cat "$SKIP_FILE" 2>/dev/null || echo 0)" ] \
   && [ "$(cat "$STATE/force" 2>/dev/null || echo 0)" -lt "$(($(date +%s) + 180))" ]; then
  write_state force "$(($(date +%s) + $(lease_secs)))"
  [ "$DRY" = 1 ] || [ -e "$STATE/pinned" ] || log "mobile data window: requesting the hotspot"
fi

if [ -s "$STATE/force" ] && [ "$(date +%s)" -lt "$(cat "$STATE/force")" ] 2>/dev/null; then
  nid=
  if [[ -n $FORCE_SSID ]]; then
    nid=$(wpa_cli -p "$WPA_CTRL" -i "$WIF" list_networks 2>/dev/null | awk -F'\t' -v s="$FORCE_SSID" '$1 ~ /^[0-9]+$/ && $2==s {print $1; exit}')
  fi
  if [ -z "$nid" ]; then
    end_force "'$FORCE_SSID' is not configured"
  elif [ "$ACTIVE" = hotspot ] && [ -n "$(cur_ssid)" ] && [ "$(cur_ssid)" != "$FORCE_SSID" ]; then
    # Wi-Fi is carrying the traffic right now; switching networks could cut access
    end_force "already on Wi-Fi, leaving the working connection alone"
    pause_night
  else
    # FORCED is still 0 here, so this is the real state of the wired line
    limit=$FORCE_TRIES
    [ "$ACTIVE" = wired ] && ! probe "$WIRED" && limit=2
    FORCED=1
    write_state pinned 1
    if [ "$ACTIVE" = hotspot ] && probe "$WIF"; then
      counter ffails reset >/dev/null
    elif [ "$(counter ffails inc)" -gt "$limit" ]; then
      FORCED=0
      end_force "no internet through '$FORCE_SSID'"
      pause_night
    fi
  fi
  if [ "$FORCED" = 1 ]; then
    FAILS_NEEDED=1
    if [ "$(cur_ssid)" != "$FORCE_SSID" ]; then
      log "manual request: joining Wi-Fi '$FORCE_SSID'"
      wpa_cmd select_network "$nid"
      write_state ssid ""
      # while traffic is on Wi-Fi, carry on so the failsafe can count the outage
      [ "$ACTIVE" = hotspot ] || exit 0
    fi
  fi
elif [ -e "$STATE/force" ] || [ -e "$STATE/pinned" ]; then
  end_force "expired or cancelled"
fi

if [ "$ACTIVE" = wired ]; then
  # ---- wired is the active path
  if probe "$WIRED"; then counter fails reset >/dev/null; ensure_lease; exit 0; fi
  n=$(counter fails inc)
  if wired_probe_skipped; then log "wired probe skipped by request"
  else log "wired probe failed ($n/$FAILS_NEEDED)"; fi
  [ "$n" -lt "$FAILS_NEEDED" ] && exit 0
  if ! ensure_lease; then log "hotspot lease unavailable"; rotate_wifi; exit 0; fi
  GW=$(cat "$STATE/gw")
  if ! probe "$WIF"; then
    # the path via the hotspot must work before we commit to it
    if [ "$DRY" = 1 ]; then
      run ip route add "$PROBE_IP/32" via "$GW" dev "$WIF" onlink
      dry "would probe $PROBE_IP through $WIF, then remove the temporary route"
      run ip route del "$PROBE_IP/32" via "$GW" dev "$WIF"
      dry "hotspot verification requires a temporary route; skipping conditional failover"
      exit 0
    fi
    # A stale probe route would also affect the switch verification below.
    if ! ip route add "$PROBE_IP/32" via "$GW" dev "$WIF" onlink 2>/dev/null; then
      log "could not install temporary Wi-Fi probe route; skipping failover"
      exit 0
    fi
    ping -I "$WIF" -c2 -W3 "$PROBE_IP" >/dev/null 2>&1; ok=$?
    if ! ip route del "$PROBE_IP/32" via "$GW" dev "$WIF" 2>/dev/null; then
      log "could not remove temporary Wi-Fi probe route; skipping failover"
      exit 0
    fi
    if [ $ok -ne 0 ]; then
      log "no internet through Wi-Fi '$(cur_ssid)'"
      counter mok reset >/dev/null
      rotate_wifi
      exit 0
    fi
  fi
  # mobile as the normal path: with a healthy LAN, leave it only for a hotspot
  # that has worked three runs in a row, so a weak signal does not flap
  if [ "$ALWAYS" = 1 ] && FORCED=0 probe "$WIRED"; then
    [ "$(counter mok inc)" -ge 3 ] || { counter ffails reset >/dev/null; exit 0; }
  fi
  counter mok reset >/dev/null
  switch_mobile || exit 0
  flush_nat
  write_state since "$(date +%s)"
  write_state rot 0; run rm -f "$STATE/rot_wait"
  counter oks reset >/dev/null; counter fails reset >/dev/null
  if wired_probe_skipped; then notify "requested switch to the Wi-Fi hotspot confirmed ($GW)."
  else notify "internet down on the wired link; switched to the Wi-Fi network '$(cur_ssid)' ($GW)."; fi
else
  # ---- hotspot is the active path
  # A renewed lease may have changed the gateway.
  RENEWED=0
  if ensure_lease && (( RENEWED )); then
    run ip route replace default via "$(cat "$STATE/gw")" dev "$WIF" onlink metric 100
  fi
  GW=$(cat "$STATE/gw" 2>/dev/null)
  valid_host "$GW" || GW=
  if probe "$WIRED"; then
    n=$(counter oks inc)
    if [ "$n" -ge "$OKS_NEEDED" ]; then
      switch_lan recovery ok || exit 0
      flush_nat
      wpa_cmd enable_network all
      write_state rot 0; run rm -f "$STATE/rot_wait"
      counter oks reset >/dev/null; run rm -f "$STATE/since"
      notify "wired internet is back; default route restored, hotspot idle."
    fi
    exit 0
  fi
  counter oks reset >/dev/null
  # Failsafe: hotspot dead too (or lease lost) -> put the wired route back so
  # we never sit on a worse path than the one we left.
  if ! probe "$WIF"; then
    m=$(counter hfails inc)
    [ "$FORCED" = 1 ] && FAILS_NEEDED=3
    if [ "$m" -ge "$FAILS_NEEDED" ]; then
      lan_probe=failed
      if wired_probe_skipped; then lan_probe=skipped; fi
      if switch_lan failsafe "$lan_probe"; then
        flush_nat
        run rm -f "$STATE/since"
        counter hfails reset >/dev/null
        if ! rotate_wifi; then
          notify "Wi-Fi hotspot stopped working; wired route selected. Wired connectivity unverified."
          wpa_cmd enable_network all
        fi
      fi
      if [ "$FORCED" = 1 ]; then end_force "hotspot stopped working"; pause_night; fi
    fi
  else
    counter hfails reset >/dev/null
  fi
fi
exit 0
