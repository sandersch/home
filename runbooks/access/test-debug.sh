#!/usr/bin/env bash
# Offline checks. No network, workstation credentials, CSR submission or real forwarding.
set -euo pipefail
cd "$(dirname "$0")/../.."
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export PATH="$tmp:$PATH" TEST_DIR="$tmp" KUBECONFIG="$tmp/config"
kustomize build infrastructure/configs >"$tmp/infra"
kustomize build infrastructure/monitoring/configs >"$tmp/monitoring"
python3 - "$tmp" <<'PY'
import sys, yaml
from pathlib import Path
root = Path(sys.argv[1])
def objects(name):
    return {doc['metadata']['name']: doc for doc in yaml.load_all((root/name).read_text(), Loader=yaml.BaseLoader)
            if doc['kind'] in ('ClusterRoleBinding','RoleBinding','Role')
            and doc['metadata']['name'].startswith('homelab-debug')}
bindings = objects('infra')
assert set(bindings) == {'homelab-debug-view','homelab-debug-cluster-observer'}
subject = [dict(kind='User',name='homelab-debug',apiGroup='rbac.authorization.k8s.io')]
for key, ref in [('homelab-debug-view','view'),('homelab-debug-cluster-observer','homelab-cluster-observer')]:
    assert bindings[key]['subjects'] == subject
    assert bindings[key]['roleRef']['name'] == ref
role, binding = sorted((d for d in yaml.load_all((root/'monitoring').read_text(), Loader=yaml.BaseLoader)
    if d['metadata']['name'].startswith('homelab-debug')), key=lambda d:d['kind'])
assert role['kind']=='Role' and binding['kind']=='RoleBinding'
assert role['metadata']['namespace']==binding['metadata']['namespace']=='monitoring'
assert binding['subjects']==subject and binding['roleRef']['kind']=='Role'
assert binding['roleRef']['name']==role['metadata']['name']
assert role['rules']==[dict(apiGroups=[''],resources=['pods/portforward'],verbs=['get','create'],
    resourceNames=['prometheus-kube-prometheus-stack-prometheus-0','alertmanager-kube-prometheus-stack-alertmanager-0'])]
PY
cat >"$tmp/kubectl" <<'SH'
#!/usr/bin/env bash
set -eu
case $3 in
  -n)
    if [[ $5 == get ]]; then echo '{"items":[{"metadata":{"name":"test-pod"}}]}'; exit; fi ;;
  auth) jq -n --arg n "$2" '{status:{userInfo:{username:$n}}}'; exit ;;
  create)
    jq --arg ctx "$2" '.spec.resourceAttributes |
      {status:{allowed:(
        (.resource=="pods" and .subresource=="portforward" and $ctx=="homelab-debug"
          and .namespace=="monitoring" and
          (.name=="prometheus-kube-prometheus-stack-prometheus-0" or
           .name=="alertmanager-kube-prometheus-stack-alertmanager-0")) or
        (.verb=="list" and (.resource=="pods" or .resource=="nodes" or
          .resource=="persistentvolumes" or .resource=="kustomizations")) or
        (.verb=="get" and (.subresource=="log" or (.resource=="services" and .subresource=="")))
      )}}'
    exit ;;
esac
[[ "$*" == "--context homelab-debug -n monitoring port-forward --address=127.0.0.1 service/kube-prometheus-stack-"* ]]
[[ ${FAIL:-} != forward ]] || exit 1
echo $$ >>"$TEST_DIR/pids"
port=${8%:*}
echo "Forwarding from 127.0.0.1:${port:-32123} -> ${8#*:}"
exec sleep 120
SH
cat >"$tmp/curl" <<'SH'
#!/usr/bin/env bash
set -eu
case "${!#}" in
  */-/ready) exit 0 ;;
  */api/v1/alerts)
    case ${FAIL:-} in
      invalid) echo '{"status":"error"}' ;;
      empty) echo '{"status":"success","data":{"alerts":[]}}' ;;
      *) echo '{"status":"success","data":{"alerts":[{"state":"firing","labels":{"alertname":"Watchdog"}},{"state":"firing","labels":{"alertname":"Disk","severity":"critical"}},{"state":"pending","labels":{"alertname":"Job"}}]}}' ;;
    esac ;;
  */api/v2/status) echo '{"versionInfo":{"version":"test"},"cluster":{"status":"disabled"}}' ;;
  */api/v2/alerts) echo '[{"status":{"state":"active","silencedBy":["s1"]},"labels":{"alertname":"Disk","instance":"minis"}},{"status":{"state":"active"},"labels":{"alertname":"PodAlert","pod":"app-0"}}]' ;;
  */api/v2/silences) echo '[{"status":{"state":"active"}},{"status":{"state":"expired"}}]' ;;
  */api/v1/rules|*/api/v1/targets|*/api/v1/query?query=up) echo '{"status":"success","data":{}}' ;;
  */api/v1/query) echo '{"status":"success","data":{"result":[{"metric":{"namespace":"media","container":"plex"},"value":[1,"1"]}]}}' ;;
  *) exit 1 ;;
esac
SH
chmod +x "$tmp/kubectl" "$tmp/curl"
runbooks/access/validate-debug-context.sh
alerts=runbooks/phase5/17-check-alerts.sh
"$alerts" --json | jq -e '.alerts|map(.labels.alertname)==["Disk"]' >/dev/null
"$alerts" --include-pending --alertmanager --json |
  jq -e '(.alerts|length)==2 and .heartbeat[0].state=="firing" and (.alertmanager.alerts|length)==2 and (.alertmanager.silences|length)==1' >/dev/null
am_out=$("$alerts" --alertmanager)
grep -q 'Watchdog: firing' <<<"$am_out"
grep -q $'active\tDisk\tminis\ts1' <<<"$am_out"
grep -q $'active\tPodAlert\tapp-0\t' <<<"$am_out"
FAIL=empty "$alerts" | grep 'Firing: 0'
for fail in invalid forward; do
  if FAIL=$fail "$alerts" 2>/dev/null; then exit 1; fi
done
runbooks/phase5/14-audit-resources.sh | grep __TOTAL__
while read -r pid; do
  if kill -0 "$pid" 2>/dev/null; then echo "Leaked forward $pid"; exit 1; fi
done <"$tmp/pids"
echo "Offline debug checks passed"
