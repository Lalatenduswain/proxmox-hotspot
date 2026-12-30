#!/bin/bash
# All network/process commands are fixtures; no root or real network required.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
WORK=$(mktemp -d "${TMPDIR:-/tmp}/hotspot-test.XXXXXX")
trap 'rm -rf "$WORK"' EXIT
mkdir "$WORK/bin"
export TEST_WORK="$WORK" CONSOLE_DIR="$WORK" HOTSPOT_NODE=example HOTSPOT_PROBES=0
export PATH="$WORK/bin:$PATH"
export HOTSPOT_STATE_DIR="$WORK/state" HOTSPOT_DHCP_DIR="$WORK/dhcp"
export HOTSPOT_SSID_FILE="$WORK/hotspot-ssid"
export HOTSPOT_SCHEDULE_FILE="$WORK/schedule"
export HOTSPOT_CONF="$WORK/wpa.conf" HOTSPOT_LOG="$WORK/watchdog.log"
export HOTSPOT_WIFI=wlan0 HOTSPOT_WIRED=vmbr0 HOTSPOT_GATEWAY=198.51.100.1
export HOTSPOT_ENABLE=1 HOTSPOT_ARM_FILE="$WORK/armed"
export HOTSPOT_WPA_CTRL="$WORK/wpa-ctrl"
unset HOTSPOT_ROTATE_COOLDOWN
REAL_DATE=$(command -v date)
export TEST_NOW
TEST_NOW=$("$REAL_DATE" +%s)

cat > "$WORK/bin/stub" <<'STUB'
#!/bin/bash
set -eu
name=${0##*/}
printf '%s %s\n' "$name" "$*" >> "$TEST_WORK/calls"
mutate() { printf '%s %s\n' "$name" "$*" >> "$TEST_WORK/mutations"; }
case "$name" in
  ip)
    case "$*" in
      'link show dev wlan0'|'link show dev vmbr0') exit 0 ;;
      'route get 192.0.2.91'|'route get 198.51.100.91')
        selected=$TEST_ROUTE
        if [ -f "$TEST_WORK/selected" ]; then
          selected=${TEST_POST_ROUTE:-$(cat "$TEST_WORK/selected")}
          if [ -f "$TEST_WORK/cleanup" ]; then selected=${TEST_FINAL_ROUTE:-$selected}; fi
        fi
        case "$selected" in
          error) exit 2 ;;
          missing) echo '192.0.2.91 via 192.0.2.1'; exit 0 ;;
        esac
        printf '192.0.2.91 via 192.0.2.1 dev %s src 192.0.2.2 uid 1000\n    cache\n' "$selected"
        ;;
      'route show default')
        # A standby Wi-Fi default does not make it the selected route.
        printf 'default via 198.51.100.1 dev vmbr0\ndefault via 192.0.2.1 dev wlan0 metric 100\n'
        ;;
      '-4 addr show dev wlan0')
        [ "$TEST_ADDR" = yes ] && echo '    inet 192.0.2.2/32 scope global' || exit 0
        ;;
      'route add '*|'route del '*|'route replace '*)
        mutate "$@"
        [ "$*" != "${TEST_ROUTE_FAIL:-}" ] || exit 2
        case "$*" in
          'route del default via 198.51.100.1 dev vmbr0 metric 0') echo wlan0 > "$TEST_WORK/selected" ;;
          'route replace default via 198.51.100.1 dev vmbr0 onlink') echo vmbr0 > "$TEST_WORK/selected" ;;
          'route del default '*'dev wlan0 metric 100') touch "$TEST_WORK/cleanup" ;;
        esac
        ;;
      '-4 addr replace '*|'-4 addr del '*) mutate "$@"; exit "${TEST_ADDR_RC:-0}" ;;
      *) echo "unexpected ip command: $*" >&2; exit 90 ;;
    esac
    ;;
  ping)
    if [ "${TEST_TARGET_OK:-}" != '' ] && [ "${!#}" != "$TEST_TARGET_OK" ]; then exit 1; fi
    if [ "$2" = vmbr0 ]; then exit "$TEST_WIRED"; fi
    if [[ "$*" == *'-c2 -W3'* ]]; then exit "$TEST_FALLBACK"; fi
    exit "$TEST_WIFI"
    ;;
  iw) [ "$TEST_LINK" = yes ] && printf 'Connected to 02:00:00:00:00:01 (on wlan0)\n\tSSID: %s\n' "${TEST_SSID:-Example-A}" || exit 1 ;;
  wpa_cli)
    case "$*" in
      *list_networks*) printf 'network id / ssid / bssid / flags\n0\tExample-A\tany\t\n1\tExample-B\tany\t\n2\tExample-Mobile\tany\t\n' ;;
      *) mutate "$@" ;;
    esac
    ;;
  dhclient)
    mutate "$@"
    [[ "$*" == *" -sf /bin/true "* ]] || exit 91
    mode=$2
    while [ "$#" -gt 0 ]; do
      case "$1" in -lf) lease=$2; shift;; -pf) pid=$2; shift;; esac
      shift
    done
    [[ $pid == "$HOTSPOT_DHCP_DIR"/hotspot.*/client.pid && $lease == "${pid%/*}/client.leases" ]] || exit 92
    if [[ $mode == -x ]]; then [[ -s $pid ]]; exit; fi
    [[ $mode == -1 && ! -e $pid ]] || exit 93
    printf 'lease {\n fixed-address 192.0.2.2;\n option routers %s;\n option subnet-mask 255.255.255.0;\n}\n' "${TEST_ROUTER:-192.0.2.1}" > "$lease"
    echo 12345 > "$pid"
    ;;
  pkill|test-notify|conntrack) mutate "$@" ;;
  flock) mutate "$@" ;;
  date)
    case "$1" in +%H) echo "${TEST_HOUR:-12}";; +%M) echo "${TEST_MIN:-00}";; +%s) echo "$TEST_NOW";; '+%F %T') echo '2026-10-30 12:00:00';; *) exit 90;; esac
    ;;
  *) exit 90 ;;
esac
STUB
chmod +x "$WORK/bin/stub"
for cmd in ip ping iw wpa_cli dhclient pkill conntrack flock date test-notify; do
  ln -s stub "$WORK/bin/$cmd"
  [ "$(command -v "$cmd")" = "$WORK/bin/$cmd" ] || { echo "Missing fixture for $cmd" >&2; exit 1; }
done
"$WORK/bin/date" +%s >/dev/null || { echo 'TMPDIR must allow executing fixtures' >&2; exit 1; }

reset_case() {
  rm -rf "$HOTSPOT_STATE_DIR" "$HOTSPOT_DHCP_DIR" "$HOTSPOT_SCHEDULE_FILE"
  rm -f "$WORK/selected" "$WORK/cleanup"
  unset TEST_HOUR TEST_MIN TEST_ROUTE_FAIL TEST_POST_ROUTE TEST_FINAL_ROUTE HOTSPOT_FORCE_SSID
  : > "$HOTSPOT_ARM_FILE"
  printf 'Example-Mobile\n' > "$HOTSPOT_SSID_FILE"
  export HOTSPOT_NOTIFY="$WORK/bin/test-notify" HOTSPOT_NAT_NET=198.51.100.0/28
  export TARGETS='192.0.2.90 192.0.2.91'
  unset TEST_ROUTER TEST_ADDR_RC
  mkdir "$HOTSPOT_STATE_DIR" "$HOTSPOT_DHCP_DIR"
  : > "$HOTSPOT_CONF"
  printf '2\n' > "$HOTSPOT_STATE_DIR/fails"
  printf '2\n' > "$HOTSPOT_STATE_DIR/oks"
  printf '2\n' > "$HOTSPOT_STATE_DIR/hfails"
  printf '123\n' > "$HOTSPOT_STATE_DIR/since"
  printf '192.0.2.2\n' > "$HOTSPOT_STATE_DIR/address"
  printf '192.0.2.1\n' > "$HOTSPOT_STATE_DIR/gw"
  printf 'Example-A\n' > "$HOTSPOT_STATE_DIR/ssid"
  : > "$WORK/calls"
  : > "$WORK/mutations"
  : > "$HOTSPOT_LOG"
  export TEST_ROUTE=vmbr0 TEST_WIRED=1 TEST_WIFI=0 TEST_FALLBACK=0
  export TEST_ADDR=yes TEST_LINK=yes
  unset FORCE_WIRED_FAIL HOTSPOT_ALLOW_FORCE TEST_TARGET_OK TEST_SSID
}
run_watchdog() { bash "$ROOT/host/hotspot-failover.sh" "$@" > "$WORK/output" 2>&1; }
fail() { echo "FAIL: $*" >&2; cat "$WORK/output" "$WORK/calls" "$HOTSPOT_LOG" >&2; exit 1; }
contains() { grep -Fq -- "$2" "$1" || fail "missing '$2' in $1"; }
absent() { if grep -Fq -- "$2" "$1"; then fail "unexpected '$2' in $1"; fi; }
render_history() {
  python3 -B - "$ROOT/console/hotspot-console.py" > "$WORK/history.html" <<'PY'
import runpy, sys
print(runpy.run_path(sys.argv[1])["history_html"]())
PY
}
switch_events() {
  local events
  events=$(awk '$3 == "SWITCH" {print $4, $5}' "$HOTSPOT_LOG")
  [ "$events" = "$(printf 'ATTEMPT %s\n%s %s' "$1" "$2" "$1")" ] || fail "unexpected switch events for $1"
  [ "$(grep -c '^ip route get ' "$WORK/calls")" -ge 2 ] || fail 'missing route recheck'
}
failed_switch() {
  switch_events "$1" FAILED
  absent "$WORK/calls" 'test-notify'
  absent "$WORK/calls" 'conntrack '
  [ "$(cat "$HOTSPOT_STATE_DIR/since")" = 123 ] || fail 'failed switch changed since'
}
confirmed_switch() {
  switch_events "$1" CONFIRMED
  contains "$WORK/mutations" 'conntrack -D -s '
  [ "$(grep -c '^test-notify ' "$WORK/calls")" = 1 ] || fail 'expected one notification'
  awk '/^ip route (replace|del) default/ {verified=0}
       /^ip route get / {verified=1}
       /^(test-notify|conntrack) / && !verified {exit 1}' "$WORK/calls" || fail 'side effect before route verification'
}
PASSED=0
pass() { echo "PASS: $*"; PASSED=$((PASSED + 1)); }
snapshot() {
  # Include contents, names, modes, sizes and modification/change timestamps.
  # Access times can change during legitimate read-only inspection.
  find "$HOTSPOT_STATE_DIR" "$HOTSPOT_DHCP_DIR" "$HOTSPOT_LOG" -printf '%p %m %s %T@ %C@\n' | sort
  find "$HOTSPOT_STATE_DIR" "$HOTSPOT_DHCP_DIR" -type f -exec sha256sum {} + | sort
  sha256sum "$HOTSPOT_LOG"
}
dry_unchanged() {
  snapshot > "$WORK/before"
  run_watchdog --dry-run
  snapshot > "$WORK/after"
  cmp -s "$WORK/before" "$WORK/after" || fail 'dry-run changed state/DHCP/log files'
  [ ! -s "$WORK/mutations" ] || fail 'dry-run called a mutating command'
  absent "$WORK/output" 'SWITCH CONFIRMED'
  if grep -v '^DRY:' "$WORK/output"; then fail 'dry-run output lacks DRY prefix'; fi
}

refused() {
  snapshot > "$WORK/before"
  if run_watchdog "$@"; then fail 'invalid configuration was accepted'; fi
  snapshot > "$WORK/after"
  cmp -s "$WORK/before" "$WORK/after" || fail 'invalid configuration changed files'
  [[ ! -s $WORK/mutations ]] || fail 'invalid configuration ran a mutating command'
}

reset_case
HOTSPOT_ENABLE=0 refused
rm "$HOTSPOT_ARM_FILE"
refused
HOTSPOT_ENABLE=0 dry_unchanged
pass 'both activation controls are mandatory for live mode and optional for dry runs'

reset_case
HOTSPOT_WIFI= refused
HOTSPOT_WIRED= refused
HOTSPOT_GATEWAY= refused
HOTSPOT_WIFI=vmbr0 refused
HOTSPOT_WIRED=lo refused
HOTSPOT_WIFI=invalid0 refused
HOTSPOT_GATEWAY=198.51.100.999 refused
HOTSPOT_NAT_NET=0.0.0.0/0 refused
HOTSPOT_NAT_NET=192.0.2.0 refused
HOTSPOT_NOTIFY=test-notify refused
HOTSPOT_ROTATE_COOLDOWN=invalid refused
TARGETS='-V' refused
refused --dryrun
refused --dry-run extra
pass 'missing, ambiguous and malformed settings and unknown arguments fail before changes'

reset_case
unset HOTSPOT_NOTIFY HOTSPOT_NAT_NET
run_watchdog
contains "$HOTSPOT_LOG" 'SWITCH CONFIRMED mobile'
absent "$WORK/calls" 'test-notify'
absent "$WORK/calls" 'conntrack'
pass 'neither notifications nor connection cleanup run by default'

reset_case
rm "$HOTSPOT_SSID_FILE"
printf '%s\n' "$((TEST_NOW + 600))" > "$HOTSPOT_STATE_DIR/force"
TEST_WIRED=0
run_watchdog
absent "$WORK/mutations" 'select_network'
absent "$WORK/mutations" 'ip route '
pass 'an empty selection never pins an implicit hotspot'

reset_case
printf '%s\n' "$((TEST_NOW + 600))" > "$HOTSPOT_STATE_DIR/force"
HOTSPOT_FORCE_SSID=Example-B run_watchdog
contains "$WORK/mutations" 'select_network 1'
pass 'the explicit SSID takes precedence over the console file'

reset_case
rm "$HOTSPOT_STATE_DIR/gw"
export TEST_ROUTER=192.0.2.400
run_watchdog
absent "$WORK/mutations" 'ip -4 addr'
absent "$WORK/mutations" 'ip route'
[[ ! -e $HOTSPOT_STATE_DIR/gw ]] || fail 'invalid DHCP gateway saved'
pass 'malformed leases never change the address or default route'

reset_case
rm "$HOTSPOT_STATE_DIR/gw"
export TEST_ADDR_RC=1
run_watchdog
absent "$WORK/mutations" 'ip route'
[[ ! -e $HOTSPOT_STATE_DIR/gw ]] || fail 'failed address change saved a gateway'
pass 'address failure leaves the previous route intact'

reset_case
printf '192.0.2.3\n' > "$HOTSPOT_STATE_DIR/address"
rm "$HOTSPOT_STATE_DIR/gw"
run_watchdog
contains "$WORK/mutations" 'ip -4 addr del 192.0.2.3/32 dev wlan0'
absent "$WORK/mutations" 'ip -4 addr flush'
pass 'renewal retires only the previous managed address'

reset_case
rm "$HOTSPOT_STATE_DIR/gw"
dry_unchanged
contains "$WORK/output" 'fresh lease required'
pass 'dry-run with failing wired and missing lease makes no changes'

reset_case
TEST_NOW=$((TEST_NOW + 2000))
dry_unchanged
contains "$WORK/output" 'would acquire a dedicated DHCP lease'
TEST_NOW=$((TEST_NOW - 2000))
pass 'dry-run does not renew an expired lease'

reset_case
TEST_ADDR=no
dry_unchanged
contains "$WORK/output" 'fresh lease required'
pass 'dry-run does not apply a missing Wi-Fi address'

reset_case
TEST_WIFI=1
dry_unchanged
contains "$WORK/output" 'DRY: ip route add 192.0.2.90/32'
contains "$WORK/output" 'DRY: ip route del 192.0.2.90/32'
absent "$WORK/output" 'SWITCH CONFIRMED mobile'
pass 'dry-run leaves temporary probe routes untouched'

reset_case
dry_unchanged
contains "$WORK/output" 'DRY: ip route replace default via 192.0.2.1 dev wlan0 onlink metric 100'
contains "$WORK/output" 'DRY: would notify:'
pass 'dry-run previews failover and notification without mutations'

reset_case
rm -rf "$HOTSPOT_STATE_DIR"
run_watchdog --dry-run
[ ! -e "$HOTSPOT_STATE_DIR" ] || fail 'dry-run created missing state directory'
[ ! -s "$WORK/mutations" ] || fail 'dry-run called a mutating command'
pass 'dry-run creates no state directory or lock'

reset_case
rm "$HOTSPOT_STATE_DIR/gw"
TEST_WIFI=1
run_watchdog
for command in 'dhclient -4 -1' 'ip -4 addr replace' 'ip route add 192.0.2.90/32' 'ip route del 192.0.2.90/32' 'ip route replace default via 192.0.2.1 dev wlan0 onlink metric 100' 'ip route replace default via 198.51.100.1 dev vmbr0 onlink metric 900' 'test-notify'; do
  contains "$WORK/mutations" "$command"
done
[ "$(cat "$HOTSPOT_STATE_DIR/gw")" = 192.0.2.1 ] || fail 'gateway not saved'
[ "$(cat "$HOTSPOT_STATE_DIR/since")" = "$TEST_NOW" ] || fail 'switch time not saved'
[ "$(cat "$HOTSPOT_STATE_DIR/fails")" = 0 ] || fail 'fails not reset'
[ "$(cat "$HOTSPOT_STATE_DIR/oks")" = 0 ] || fail 'oks not reset'
absent "$WORK/calls" 'pkill '
absent "$WORK/calls" 'addr flush'
contains "$WORK/mutations" 'dhclient -4 -x -sf /bin/true'
contains "$WORK/mutations" 'dhclient -4 -1 -sf /bin/true'
confirmed_switch mobile
contains "$HOTSPOT_LOG" 'SWITCH CONFIRMED mobile reason=failover probe=ok observed=wlan0'
pass 'normal failover renews DHCP, applies addresses/routes and records state'
if [[ ${1:-} != --watchdog-only ]]; then
  render_history
  contains "$WORK/history.html" 'Moved to mobile data'
  absent "$WORK/history.html" 'Switch to mobile data failed'
  pass 'portal displays the confirmed switch from the watchdog log'
fi

for command in 'route add 192.0.2.90/32 via 192.0.2.1 dev wlan0 onlink' \
               'route del 192.0.2.90/32 via 192.0.2.1 dev wlan0'; do
  reset_case
  TEST_WIFI=1
  export TEST_ROUTE_FAIL="$command"
  run_watchdog
  contains "$HOTSPOT_LOG" 'temporary Wi-Fi probe route'
  absent "$WORK/mutations" 'route replace default'
  absent "$HOTSPOT_LOG" 'SWITCH CONFIRMED'
  absent "$WORK/mutations" 'test-notify'
  if [[ "$command" == 'route add '* ]]; then absent "$WORK/mutations" 'ip route del'; fi
done
pass 'failed probe route setup or cleanup cannot produce a spurious switch'

reset_case
TEST_WIFI=1 TEST_FALLBACK=1
run_watchdog
contains "$WORK/mutations" 'ip route del 192.0.2.90/32'
absent "$WORK/mutations" 'dev wlan0 onlink metric 100'
contains "$HOTSPOT_LOG" "no internet through Wi-Fi 'Example-A'"
contains "$HOTSPOT_LOG" "trying Wi-Fi network 'Example-B' next"
contains "$WORK/mutations" 'wpa_cli -p'
contains "$WORK/mutations" 'select_network 1'
[ "$(cat "$HOTSPOT_STATE_DIR/rot")" = 1 ] || fail 'rotation not counted'
[ -z "$(cat "$HOTSPOT_STATE_DIR/ssid")" ] || fail 'ssid marker not cleared for the new network'
pass 'a Wi-Fi network without internet makes the watchdog try the next one'

reset_case
export TEST_SSID=Example-Mobile
TEST_WIFI=1 TEST_FALLBACK=1
run_watchdog
contains "$WORK/mutations" 'select_network 0'
pass 'rotation wraps from the last network back to the first'

reset_case
TEST_WIFI=1 TEST_FALLBACK=1
printf '2\n' > "$HOTSPOT_STATE_DIR/rot"
run_watchdog
contains "$HOTSPOT_LOG" 'every Wi-Fi network was tried without internet; pausing rotation'
contains "$WORK/mutations" 'enable_network all'
absent "$WORK/mutations" 'select_network'
absent "$WORK/mutations" 'dev wlan0 onlink metric 100'
[ "$(cat "$HOTSPOT_STATE_DIR/rot")" = 0 ] || fail 'rotation counter not reset after a full cycle'
[ "$(cat "$HOTSPOT_STATE_DIR/rot_wait")" -gt "$TEST_NOW" ] || fail 'cool-down not recorded'
pass 'after every network failed the watchdog stays on wired and backs off'

reset_case
TEST_WIFI=1 TEST_FALLBACK=1
printf '2\n' > "$HOTSPOT_STATE_DIR/rot"
printf '%s\n' "$((TEST_NOW + 300))" > "$HOTSPOT_STATE_DIR/rot_wait"
run_watchdog
absent "$WORK/mutations" 'select_network'
absent "$WORK/mutations" 'enable_network'
pass 'cool-down suppresses further network switching'

reset_case
printf 'Example-B\n' > "$HOTSPOT_STATE_DIR/ssid"
run_watchdog
contains "$WORK/mutations" 'dhclient -4 -1'
contains "$WORK/mutations" 'ip -4 addr replace 192.0.2.2/32 dev wlan0'
[ "$(cat "$HOTSPOT_STATE_DIR/ssid")" = Example-A ] || fail 'ssid marker not updated after the new lease'
pass 'joining a different network renews the lease and uses a /32 address'

reset_case
run_watchdog
contains "$WORK/mutations" 'ip route replace default via 192.0.2.1 dev wlan0 onlink metric 100'
[ "$(cat "$HOTSPOT_STATE_DIR/rot")" = 0 ] || fail 'rotation counter not cleared on failover'
pass 'successful failover clears the rotation state'

reset_case
export TARGETS='198.51.100.90 198.51.100.91' TEST_TARGET_OK=198.51.100.91
TEST_WIRED=0
run_watchdog
contains "$WORK/calls" 'ping -I vmbr0 -c1 -W2 198.51.100.90'
contains "$WORK/calls" 'ping -I vmbr0 -c1 -W2 198.51.100.91'
absent "$WORK/calls" 'ping -I vmbr0 -c1 -W2 192.0.2.90'
[ "$(cat "$HOTSPOT_STATE_DIR/fails")" = 0 ] || fail 'override success not honored'
pass 'TARGETS environment override supplies probe destinations'

reset_case
export FORCE_WIRED_FAIL=1
TEST_WIRED=0
run_watchdog
contains "$HOTSPOT_LOG" 'REFUSED: ignoring FORCE_WIRED_FAIL=1 without HOTSPOT_ALLOW_FORCE=1'
contains "$WORK/calls" 'ping -I vmbr0'
absent "$WORK/mutations" 'dev wlan0 onlink metric 100'
[ "$(cat "$HOTSPOT_STATE_DIR/fails")" = 0 ] || fail 'unguarded force changed probe result'
pass 'forced failure is refused without explicit opt-in'

reset_case
export FORCE_WIRED_FAIL=1 HOTSPOT_ALLOW_FORCE=1
TEST_WIRED=0
run_watchdog
absent "$WORK/calls" 'ping -I vmbr0'
contains "$HOTSPOT_LOG" 'SWITCH CONFIRMED mobile'
contains "$WORK/mutations" 'ip route del default via 198.51.100.1 dev vmbr0'
pass 'forced failure with opt-in retains live switching behavior'

reset_case
run_watchdog
contains "$WORK/calls" 'ip route get 192.0.2.91'
absent "$WORK/calls" 'ip route show default'
contains "$HOTSPOT_LOG" 'SWITCH CONFIRMED mobile'
pass 'selected wired route enters wired branch despite standby Wi-Fi default'

reset_case
TEST_ROUTE=wlan0 TEST_WIRED=0
run_watchdog
contains "$HOTSPOT_LOG" 'SWITCH CONFIRMED lan reason=recovery probe=ok'
contains "$WORK/mutations" 'ip route replace default via 198.51.100.1 dev vmbr0 onlink'
contains "$WORK/mutations" 'ip route del default via 192.0.2.1 dev wlan0 metric 100'
contains "$WORK/mutations" 'ip route del default via 198.51.100.1 dev vmbr0 metric 900'
contains "$WORK/mutations" 'enable_network all'
[ ! -e "$HOTSPOT_STATE_DIR/since" ] || fail 'recovery did not remove since'
confirmed_switch lan
pass 'selected Wi-Fi route enters recovery branch and restores wired routes'

reset_case
TEST_ROUTE=wlan0 TEST_WIRED=0
dry_unchanged
contains "$WORK/output" 'DRY: rm -f'
contains "$WORK/output" 'DRY: ip route del default via 192.0.2.1 dev wlan0'
pass 'dry-run recovery preserves counters and since marker'

reset_case
TEST_ROUTE=wlan0 TEST_WIFI=1
printf '2\n' > "$HOTSPOT_STATE_DIR/rot"
dry_unchanged
contains "$WORK/output" 'SWITCH ATTEMPT lan reason=failsafe'
contains "$WORK/output" 'DRY: ip route del default via 192.0.2.1 dev wlan0'
pass 'dry-run failsafe preserves state and routes'

reset_case
TEST_ROUTE=wlan0 TEST_WIFI=1
printf '2\n' > "$HOTSPOT_STATE_DIR/rot"
run_watchdog
contains "$HOTSPOT_LOG" 'SWITCH ATTEMPT lan reason=failsafe'
contains "$WORK/mutations" 'ip route replace default via 198.51.100.1 dev vmbr0 onlink'
contains "$WORK/mutations" 'ip route del default via 192.0.2.1 dev wlan0'
contains "$WORK/mutations" 'enable_network all'
[ "$(cat "$HOTSPOT_STATE_DIR/hfails")" = 0 ] || fail 'failsafe counter not reset'
confirmed_switch lan
contains "$HOTSPOT_LOG" 'SWITCH CONFIRMED lan reason=failsafe probe=failed observed=vmbr0'
absent "$WORK/mutations" 'wired internet is back'
pass 'failsafe restores the wired route once every network has failed'

reset_case
TEST_ROUTE=wlan0 TEST_WIFI=1
run_watchdog
contains "$HOTSPOT_LOG" 'SWITCH CONFIRMED lan reason=failsafe probe=failed'
contains "$WORK/mutations" 'select_network 1'
contains "$WORK/mutations" 'ip route del default via 192.0.2.1 dev wlan0 metric 100'
contains "$WORK/mutations" 'ip route replace default via 198.51.100.1 dev vmbr0 onlink'
[ "$(cat "$HOTSPOT_STATE_DIR/hfails")" = 0 ] || fail 'failsafe counter not reset after rotating'
pass 'a Wi-Fi network that loses internet after failover hands over to the next one'

reset_case
TEST_ROUTE=wlan0-extra
run_watchdog
contains "$HOTSPOT_LOG" 'cannot determine active route'
absent "$WORK/calls" 'ping '
absent "$WORK/mutations" 'ip route '
pass 'route device matching uses the complete device name'

reset_case
TEST_ROUTE=error
run_watchdog
contains "$HOTSPOT_LOG" 'cannot determine active route'
absent "$WORK/calls" 'ping '
absent "$WORK/mutations" 'ip route '
[ "$(cat "$HOTSPOT_STATE_DIR/fails")" = 2 ] || fail 'lookup error changed counters'
pass 'route lookup failure skips switching and counters'

reset_case
TEST_ROUTE=error
dry_unchanged
contains "$WORK/output" 'cannot determine active route'
pass 'dry-run handles route lookup failure without changes'

reset_case
printf '%s\n' "$((TEST_NOW + 600))" > "$HOTSPOT_STATE_DIR/force"
TEST_WIRED=0
run_watchdog
contains "$WORK/mutations" 'select_network 2'
absent "$WORK/mutations" 'dev wlan0 onlink metric 100'
pass 'manual request first joins the phone hotspot'

reset_case
export TEST_SSID=Example-Mobile
printf '%s\n' "$((TEST_NOW + 600))" > "$HOTSPOT_STATE_DIR/force"
printf '0\n' > "$HOTSPOT_STATE_DIR/fails"
TEST_WIRED=0
run_watchdog
contains "$WORK/mutations" 'ip route replace default via 192.0.2.1 dev wlan0 onlink metric 100'
pass 'manual request switches at once even though wired works'

reset_case
export TEST_SSID=Example-Mobile
printf '%s\n' "$((TEST_NOW + 600))" > "$HOTSPOT_STATE_DIR/force"
TEST_WIRED=0 TEST_WIFI=1 TEST_FALLBACK=1
run_watchdog
absent "$WORK/mutations" 'select_network'
absent "$WORK/mutations" 'dev wlan0 onlink metric 100'
pass 'manual request never leaves wired for a hotspot without internet'

reset_case
printf '%s\n' "$((TEST_NOW - 1))" > "$HOTSPOT_STATE_DIR/force"
TEST_ROUTE=wlan0 TEST_WIRED=0
run_watchdog
[ ! -e "$HOTSPOT_STATE_DIR/force" ] || fail 'expired request not removed'
contains "$WORK/mutations" 'enable_network all'
contains "$HOTSPOT_LOG" 'SWITCH CONFIRMED lan reason=recovery probe=ok'
pass 'an expired manual request returns to wired'

reset_case
printf '%s\n' "$((TEST_NOW + 600))" > "$HOTSPOT_STATE_DIR/force"
TEST_ROUTE=wlan0
run_watchdog
absent "$WORK/mutations" 'select_network'
absent "$WORK/mutations" 'ip route del default'
[ ! -e "$HOTSPOT_STATE_DIR/force" ] || fail 'request kept while Wi-Fi carries traffic'
pass 'manual request never disturbs the Wi-Fi link that is carrying traffic'

reset_case
printf '%s\n' "$((TEST_NOW + 600))" > "$HOTSPOT_STATE_DIR/force"
printf '5\n' > "$HOTSPOT_STATE_DIR/ffails"
TEST_WIRED=0
run_watchdog
[ ! -e "$HOTSPOT_STATE_DIR/force" ] || fail 'failing request not cancelled'
absent "$WORK/mutations" 'select_network'
contains "$WORK/mutations" 'enable_network all'
pass 'manual request gives up after repeated failures'

for hour in 22 23 00 07; do
  reset_case
  echo '22 8' > "$HOTSPOT_SCHEDULE_FILE"
  export TEST_HOUR=$hour TEST_WIRED=0
  run_watchdog
  contains "$WORK/mutations" 'select_network 2'
done
pass 'nightly window joins the hotspot, including across midnight and hours like 08'

for hour in 08 12 21; do
  reset_case
  echo '22 8' > "$HOTSPOT_SCHEDULE_FILE"
  export TEST_HOUR=$hour TEST_WIRED=0
  run_watchdog
  absent "$WORK/mutations" 'select_network'
  [ ! -e "$HOTSPOT_STATE_DIR/force" ] || fail 'request made outside the window'
done
pass 'nothing happens outside the nightly window'

reset_case
echo '22 8' > "$HOTSPOT_SCHEDULE_FILE"
printf '%s\n' "$((TEST_NOW + 600))" > "$HOTSPOT_STATE_DIR/sched_wait"
export TEST_HOUR=23 TEST_WIRED=0
run_watchdog
absent "$WORK/mutations" 'select_network'
pass 'a paused window makes no request'

reset_case
echo '22 8' > "$HOTSPOT_SCHEDULE_FILE"
printf '5\n' > "$HOTSPOT_STATE_DIR/ffails"
export TEST_HOUR=23 TEST_WIRED=0
run_watchdog
[ "$(cat "$HOTSPOT_STATE_DIR/sched_wait")" -gt "$TEST_NOW" ] || fail 'no pause after giving up'
pass 'the window backs off when the hotspot has no internet'

reset_case
export TEST_ROUTE_FAIL='route replace default via 192.0.2.1 dev wlan0 onlink metric 100'
run_watchdog
absent "$WORK/mutations" 'ip route del default'
failed_switch mobile
contains "$HOTSPOT_LOG" 'observed=vmbr0 error=install-mobile'
pass 'a failed hotspot route never removes the wired route'
if [[ ${1:-} != --watchdog-only ]]; then
  render_history
  contains "$WORK/history.html" 'Switch to mobile data failed'
  absent "$WORK/history.html" 'Moved to mobile data'
  pass 'portal never reports a failed route installation as a successful switch'
fi

for command in 'route replace default via 198.51.100.1 dev vmbr0 onlink metric 900' \
               'route del default via 198.51.100.1 dev vmbr0 metric 0'; do
  reset_case
  export TEST_ROUTE_FAIL="$command"
  run_watchdog
  failed_switch mobile
  contains "$HOTSPOT_LOG" 'observed=vmbr0'
  if [[ "$command" == *'metric 900' ]]; then absent "$WORK/mutations" 'ip route del default'; fi
  [ "$(cat "$HOTSPOT_STATE_DIR/fails")" = 3 ] || fail 'failed demotion reset fails'
done
pass 'failed wired backup or demotion preserves the preferred route without declaring success'

for device in vmbr0 tun0 missing error; do
  reset_case
  export TEST_POST_ROUTE="$device"
  run_watchdog
  failed_switch mobile
  contains "$HOTSPOT_LOG" 'error=route-mismatch'
  contains "$HOTSPOT_LOG" 'wired rollback requested'
  grep -Fxq 'ip route replace default via 198.51.100.1 dev vmbr0 onlink' "$WORK/mutations" || fail 'missing wired rollback'
done
pass 'unchanged, unexpected and missing mobile observations trigger wired rollback'

reset_case
export TEST_POST_ROUTE=error TEST_ROUTE_FAIL='route replace default via 198.51.100.1 dev vmbr0 onlink'
run_watchdog
failed_switch mobile
contains "$HOTSPOT_LOG" 'observed=unknown error=route-mismatch'
contains "$HOTSPOT_LOG" 'wired rollback failed'
absent "$WORK/mutations" 'ip route del default via 192.0.2.1'
pass 'a failed rollback is logged and leaves the fallback routes intact'

for reason in recovery failsafe; do
  for failure in install backup cleanup wifi tun0 missing error final; do
    reset_case
    TEST_ROUTE=wlan0
    if [ "$reason" = recovery ]; then TEST_WIRED=0; else TEST_WIFI=1; fi
    case "$failure" in
      install) export TEST_ROUTE_FAIL='route replace default via 198.51.100.1 dev vmbr0 onlink' ;;
      backup) export TEST_ROUTE_FAIL='route del default via 198.51.100.1 dev vmbr0 metric 900' ;;
      cleanup) export TEST_ROUTE_FAIL='route del default via 192.0.2.1 dev wlan0 metric 100' ;;
      wifi) export TEST_POST_ROUTE=wlan0 ;;
      final) export TEST_FINAL_ROUTE=error ;;
      *) export TEST_POST_ROUTE="$failure" ;;
    esac
    run_watchdog
    failed_switch lan
    contains "$HOTSPOT_LOG" "SWITCH FAILED lan reason=$reason"
    absent "$WORK/mutations" 'select_network'
    case "$failure" in
      cleanup|final) contains "$WORK/mutations" 'ip route del default via 192.0.2.1 dev wlan0' ;;
      backup) absent "$WORK/mutations" 'ip route del default via 192.0.2.1' ;;
      *) absent "$WORK/mutations" 'ip route del default' ;;
    esac
  done
  pass "$reason requires a verified LAN before removing Wi-Fi and rechecks after cleanup"
done

reset_case
rm "$HOTSPOT_STATE_DIR/gw"
TEST_ROUTE=wlan0 TEST_WIFI=1 TEST_LINK=no
printf '2\n' > "$HOTSPOT_STATE_DIR/rot"
run_watchdog
confirmed_switch lan
contains "$WORK/mutations" 'ip route del default dev wlan0 metric 100'
pass 'without a lease the failsafe can remove only the mobile metric-100 default'

reset_case
export TEST_SSID=Example-Mobile
printf '%s\n' "$((TEST_NOW + 600))" > "$HOTSPOT_STATE_DIR/force"
TEST_ROUTE=wlan0 TEST_WIRED=0 TEST_WIFI=1
run_watchdog
contains "$HOTSPOT_LOG" 'hotspot stopped working'
contains "$HOTSPOT_LOG" 'SWITCH CONFIRMED lan reason=failsafe probe=skipped'
[ ! -e "$HOTSPOT_STATE_DIR/force" ] || fail 'request survived the failsafe'
[ "$(cat "$HOTSPOT_STATE_DIR/sched_wait")" -gt "$TEST_NOW" ] || fail 'no pause after failsafe'
pass 'the failsafe cancels a manual request so it cannot flap'

reset_case
printf '%s\n' "$((TEST_NOW + 600))" > "$HOTSPOT_STATE_DIR/force"
printf '2\n' > "$HOTSPOT_STATE_DIR/ffails"
run_watchdog
[ ! -e "$HOTSPOT_STATE_DIR/force" ] || fail 'request kept during a real wired outage'
pass 'a real wired outage frees the Wi-Fi quickly'

reset_case
echo '22 8' > "$HOTSPOT_SCHEDULE_FILE"
export TEST_HOUR=07 TEST_MIN=59 TEST_WIRED=0
run_watchdog
[ "$(cat "$HOTSPOT_STATE_DIR/force")" = "$((TEST_NOW + 60))" ] || fail 'request runs past 08:00'
pass 'the nightly request stops at the end hour'

reset_case
echo '22 8' > "$HOTSPOT_SCHEDULE_FILE"
printf '%s\n' "$((TEST_NOW + 600))" > "${HOTSPOT_SCHEDULE_FILE%/*}/schedule-skip"
export TEST_HOUR=23 TEST_WIRED=0
run_watchdog
absent "$WORK/mutations" 'select_network'
rm "${HOTSPOT_SCHEDULE_FILE%/*}/schedule-skip"
pass 'a cancelled night stays cancelled even without run-time state'

reset_case
echo '0 0' > "$HOTSPOT_SCHEDULE_FILE"
export TEST_HOUR=14 TEST_WIRED=0
run_watchdog
contains "$WORK/mutations" 'select_network 2'
pass 'equal hours mean mobile data is requested at any time'

reset_case
echo '0 0' > "$HOTSPOT_SCHEDULE_FILE"
printf '5\n' > "$HOTSPOT_STATE_DIR/ffails"
export TEST_HOUR=14 TEST_WIRED=0
run_watchdog
[ "$(cat "$HOTSPOT_STATE_DIR/sched_wait")" = "$((TEST_NOW + 300))" ] || fail 'always mode should retry in five minutes'
pass 'always mode retries the phone after five minutes'

reset_case
echo '0 0' > "$HOTSPOT_SCHEDULE_FILE"
export TEST_SSID=Example-Mobile
printf '%s\n' "$((TEST_NOW + 600))" > "$HOTSPOT_STATE_DIR/force"
TEST_WIRED=0 TEST_WIFI=0
run_watchdog
run_watchdog
absent "$HOTSPOT_LOG" 'SWITCH CONFIRMED mobile'
run_watchdog
contains "$HOTSPOT_LOG" 'SWITCH CONFIRMED mobile'
pass 'mobile-first waits for three good hotspot runs before leaving a healthy LAN'

reset_case
echo '0 0' > "$HOTSPOT_SCHEDULE_FILE"
export TEST_SSID=Example-Mobile
printf '%s\n' "$((TEST_NOW + 600))" > "$HOTSPOT_STATE_DIR/force"
TEST_WIRED=1 TEST_WIFI=0
run_watchdog
contains "$HOTSPOT_LOG" 'SWITCH CONFIRMED mobile'
pass 'mobile-first switches at once when the LAN itself is down'

reset_case
echo '0 0' > "$HOTSPOT_SCHEDULE_FILE"
rm "$HOTSPOT_STATE_DIR/hfails"
printf '%s\n' "$((TEST_NOW + 600))" > "$HOTSPOT_STATE_DIR/force"
export TEST_ROUTE=wlan0 TEST_LINK=no TEST_WIRED=0 TEST_WIFI=1
run_watchdog
[ -e "$HOTSPOT_STATE_DIR/force" ] || fail 'one dropped run ended the request'
absent "$HOTSPOT_LOG" 'SWITCH ATTEMPT lan reason=recovery'
absent "$HOTSPOT_LOG" 'SWITCH ATTEMPT lan reason=failsafe'
run_watchdog
run_watchdog
contains "$HOTSPOT_LOG" 'SWITCH ATTEMPT lan reason=failsafe'
pass 'a lost phone returns to the LAN after three runs, not on a single drop'

echo "All $PASSED failover tests passed."
