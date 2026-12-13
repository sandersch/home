#!/usr/bin/env bash
# shellcheck source=runbooks/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib.sh"
# shellcheck source=runbooks/access/monitoring.sh
source "$RUNBOOKS_DIR/access/monitoring.sh"
require_not_root
require_tools curl jq kubectl sed
pending=false
am=false
json=false
for arg in "$@"; do
  case $arg in
    --include-pending) pending=true ;;
    --alertmanager) am=true ;;
    --json) json=true ;;
    --help|-h) echo "Usage: $0 [--include-pending] [--alertmanager] [--json]"; exit ;;
    *) die "Unknown argument $arg. See --help" ;;
  esac
done
tmp=$(mktemp -d)
trap 'close_debug_forwards; rm -rf "$tmp"' EXIT
trap 'exit 130' HUP INT TERM
open_debug_forward prometheus 9090 "$tmp/prom.log"
debug_get /api/v1/alerts >"$tmp/prom"
jq -e --argjson pending "$pending" '
  if .status=="success" and (.data.alerts|type=="array") and
    all(.data.alerts[]; (.labels.alertname|type=="string") and
        (.state=="firing" or .state=="pending"))
  then .data.alerts else error("Invalid Prometheus response") end
  | {alerts:map(select(.labels.alertname!="Watchdog" and (.state=="firing" or $pending))),
     heartbeat:map(select(.labels.alertname=="Watchdog"))}
' "$tmp/prom" >"$tmp/report"

if $am; then
  open_debug_forward alertmanager 9093 "$tmp/am.log"
  for endpoint in status alerts silences; do
    debug_get "/api/v2/$endpoint" >"$tmp/$endpoint"
  done
  jq -en --slurpfile status "$tmp/status" --slurpfile alerts "$tmp/alerts" \
    --slurpfile silences "$tmp/silences" '
    if ($status[0].versionInfo.version|type=="string") and
       ($alerts[0]|type=="array") and ($silences[0]|type=="array")
    then {alertmanager:{version:$status[0].versionInfo.version,
      cluster:$status[0].cluster.status, alerts:$alerts[0],
      silences:($silences[0]|map(select(.status.state!="expired")))}}
    else error("Invalid Alertmanager response") end
  ' >>"$tmp/report"
fi
if $json; then
  jq -s 'add' "$tmp/report"
else
  jq -sr '
    add |
    "Prometheus alerts (excluding Watchdog)",
    (if .alerts==[] then "None" else
      (["STATE","SEVERITY","ALERT","INSTANCE","ACTIVE SINCE","SUMMARY"],
       (.alerts[] | [.state,.labels.severity,.labels.alertname,
        (.labels.instance // .labels.pod),.activeAt,.annotations.summary])) | @tsv end),
    "Watchdog: \([.heartbeat[].state] | if length==0 then "missing" else join(", ") end)",
    "Firing: \([.alerts[]|select(.state=="firing")]|length)",
    (.alerts | group_by([.state,.labels.severity])[] |
       "  \(.[0].state) \(.[0].labels.severity // "unclassified"): \(length)"),
    (.alertmanager // empty |
      "Alertmanager \(.version) (cluster \(.cluster))",
      "Received alerts: \(.alerts|length)",
      (if .alerts==[] then empty else
        (["STATE","ALERT","INSTANCE","SILENCED BY"],
         (.alerts[] | [.status.state,.labels.alertname,
          (.labels.instance // .labels.pod),(.status.silencedBy // [] | join(","))])) | @tsv end),
      "Active or pending silences: \(.silences|length)",
      (if .silences==[] then empty else
        (["STATE","ID","ENDS AT","COMMENT"],
         (.silences[] | [.status.state,.id,.endsAt,.comment])) | @tsv end))
  ' "$tmp/report"
fi
