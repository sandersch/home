#!/usr/bin/env bash
# Attended workstation enrollment. All credential material stays beside kubeconfig.
# shellcheck source=runbooks/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/../lib.sh"
require_not_root
require_tools kubectl jq openssl realpath
umask 077
mode="${1:-}"
[[ $# == 0 || ( $# == 1 && $mode == --renew ) ]] || die "Usage: $0 [--renew]"
config="${KUBECONFIG:-$HOME/.kube/config}"
[[ $config != *:* && -f $config && ! -L $config ]] || die "Use a single regular kubeconfig file"
config=$(realpath "$config")
repo=$(realpath "$REPO_ROOT")
[[ $config != "$repo/"* ]] || die "Keep kubeconfig outside the repository"
parent=$(dirname "$config")
name=homelab-debug
view=$(kubectl --kubeconfig="$config" config view -o json)
cluster=$(jq -er '.contexts[] | select(.name=="homelab-readonly") | .context.cluster' <<<"$view")
jq -e --arg cluster "$cluster" '
  any(.contexts[]; .name=="homelab-admin" and .context.cluster==$cluster)
' <<<"$view" >/dev/null || die "Admin and read-only contexts must share a cluster"
if [[ $mode == --renew ]]; then
  jq -e --arg n "$name" --arg c "$cluster" '
    any(.users[]; .name==$n) and
    any(.contexts[]; .name==$n and .context.cluster==$c and .context.user==$n) and
    all(.contexts[]; .context.user!=$n or .name==$n)
  ' <<<"$view" >/dev/null || die "Expected a dedicated existing debug identity"
else
  jq -e --arg n "$name" '
    all(.contexts[]; .name!=$n and .context.user!=$n) and all(.users[]; .name!=$n)
  ' <<<"$view" >/dev/null || die "Debug identity exists. Use --renew for rotation."
fi

work=$(mktemp -d "$parent/.debug.XXXXXXXX")
stage=$(mktemp "$parent/.config.XXXXXXXX")
trap 'rm -rf "$work"; rm -f "$stage"' EXIT
trap 'exit 130' HUP INT TERM
cat "$config" >"$work/original"
cat "$work/original" >"$stage"
admin() { kubectl --kubeconfig="$stage" --context=homelab-admin "$@"; }
step "Issue a client certificate on $cluster ($(admin config view --minify -o jsonpath='{.clusters[0].cluster.server}'))"
confirm "Submit a new $name CSR?" || die "Cancelled"
openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
  -subj "/CN=$name" -keyout "$work/key" -out "$work/request"
request=$(openssl base64 -A -in "$work/request")
csr=$(jq -n --arg request "$request" '{
  apiVersion:"certificates.k8s.io/v1",kind:"CertificateSigningRequest",
  metadata:{generateName:"homelab-debug-"},
  spec:{request:$request, signerName:"kubernetes.io/kube-apiserver-client",
        expirationSeconds:31536000, usages:["client auth"]}
}' | admin create -f - -o jsonpath='{.metadata.name}')
submitted=$(admin get csr "$csr" -o json)
jq -e --arg req "$request" '.spec | .request==$req and
  .signerName=="kubernetes.io/kube-apiserver-client" and
  .usages==["client auth"] and .expirationSeconds==31536000' <<<"$submitted" >/dev/null \
  || die "Unexpected CSR contents"
jq '.metadata.name, (.spec | del(.request))' <<<"$submitted"
openssl req -in "$work/request" -verify -noout -subject
confirm "Approve only $csr for CN=$name?" || die "Left $csr unapproved"
admin certificate approve "$csr"
for _ in {1..30}; do
  cert=$(admin get csr "$csr" -o jsonpath='{.status.certificate}')
  [[ -z $cert ]] || break
  sleep 1
done
[[ -n $cert ]] || die "No certificate issued for $csr"
openssl base64 -d -A <<<"$cert" >"$work/cert"
openssl x509 -in "$work/cert" -noout -dates -checkend 0
[[ $(openssl x509 -in "$work/cert" -noout -subject -nameopt RFC2253) == "subject=CN=$name" ]] \
  || die "Unexpected certificate subject"
if [[ $mode == --renew ]]; then
  kubectl --kubeconfig="$stage" config delete-user "$name"
fi
kubectl --kubeconfig="$stage" config set-credentials "$name" --embed-certs=true \
  --client-key="$work/key" --client-certificate="$work/cert"
kubectl --kubeconfig="$stage" config set-context "$name" --user="$name" --cluster="$cluster"
kubectl --kubeconfig="$stage" --context="$name" auth whoami -o json |
  jq -e --arg n "$name" '.status.userInfo | .username==$n and .groups==["system:authenticated"]' \
  >/dev/null || die "Unexpected debug identity"
cmp -s "$config" "$work/original" || die "Kubeconfig changed during enrollment"
backup=$(mktemp "$parent/config.before-debug.XXXXXXXX")
cat "$work/original" >"$backup"
mv "$stage" "$config"
ok "Installed $name. Protected backup at $backup"
