#!/usr/bin/env bash
# Check access without exercising any forbidden operations.
# shellcheck source=runbooks/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib.sh"
# shellcheck source=runbooks/access/monitoring.sh
source "$RUNBOOKS_DIR/access/monitoring.sh"
require_not_root
require_tools kubectl jq sed curl
[[ $# == 0 || ( $# == 1 && $1 == --rbac-only ) ]] || die "Usage: $0 [--rbac-only]"
# Explicit reviews preserve resource names and distinguish denied from API errors.
check() {
  local expected=$1 verb=$2 resource=$3 name=${4:-} ns=${5-monitoring} group=${6:-}
  local result
  result=$(jq -n --arg v "$verb" --arg r "$resource" --arg n "$name" --arg ns "$ns" --arg g "$group" '
    ($r|split("/")) as $parts |
    {apiVersion:"authorization.k8s.io/v1",kind:"SelfSubjectAccessReview",
     spec:{resourceAttributes:{verb:$v,group:$g,namespace:$ns,resource:$parts[0],
                               subresource:($parts[1] // ""),name:$n}}}
  ' | kubectl --context "$ctx" create -f - -o json |
    jq -er '.status | if (.evaluationError // "")!="" or (.allowed|type)!="boolean"
      then error("Inconclusive access review") else .allowed|tostring end')
  [[ $result == "$expected" ]] || die "$ctx $verb $resource $ns/$name allowed=$result, expected $expected"
}
prom=prometheus-kube-prometheus-stack-prometheus-0
am=alertmanager-kube-prometheus-stack-alertmanager-0
target_pod() {
  kubectl --context homelab-readonly -n "$1" get pods -l "$2" -o json |
    jq -er '.items[0].metadata.name'
}
restic=$(target_pod monitoring app=restic-m5c)
ha=$(target_pod home-assistant app.kubernetes.io/name=home-assistant)
for ctx in homelab-readonly homelab-debug; do
  step "Checking $ctx"
  kubectl --context "$ctx" auth whoami -o json |
    jq -e --arg ctx "$ctx" '.status.userInfo.username==$ctx' >/dev/null || die "Wrong identity"
  check true list pods "" ""
  check true get pods/log "$prom"
  check true get services kube-prometheus-stack-prometheus
  check true list nodes "" ""
  check true list persistentvolumes "" ""
  check true list kustomizations "" flux-system kustomize.toolkit.fluxcd.io
  allowed=false
  if [[ $ctx == homelab-debug ]]; then allowed=true; fi
  for verb in get create; do
    for pod in "$prom" "$am"; do
      check "$allowed" "$verb" pods/portforward "$pod"
    done
    for pod in "" kube-prometheus-stack-grafana-0 "$restic" other; do
      check false "$verb" pods/portforward "$pod"
    done
    check false "$verb" pods/portforward "$prom" media
    check false "$verb" pods/portforward "$ha" home-assistant
    for sub in exec attach proxy; do check false "$verb" "pods/$sub" "$prom"; done
    check false "$verb" services/proxy kube-prometheus-stack-prometheus
    check false "$verb" nodes/proxy minis ""
  done
  check false get secrets pushover
  check false list secrets
  check false create pods
  check false delete pods "$prom"
  check false patch deployments example monitoring apps
  check false update rolebindings homelab-debug-portforward monitoring rbac.authorization.k8s.io
  check false impersonate users homelab-admin ""
  ok "$ctx permission checks passed"
done
if [[ ${1:-} == --rbac-only ]]; then exit 0; fi
tmp=$(mktemp -d)
trap 'close_debug_forwards; rm -rf "$tmp"' EXIT
trap 'exit 130' HUP INT TERM
open_debug_forward prometheus 9090 "$tmp/prom.log"
for endpoint in alerts rules 'query?query=up' targets; do
  debug_get "/api/v1/$endpoint" | jq -e '.status=="success" and (.data|type=="object")' >/dev/null
done
open_debug_forward alertmanager 9093 "$tmp/am.log"
debug_get /api/v2/status | jq -e '.versionInfo.version' >/dev/null
for endpoint in alerts silences; do
  debug_get "/api/v2/$endpoint" | jq -e 'type=="array"' >/dev/null
done
ok "Monitoring APIs reachable through homelab-debug"
