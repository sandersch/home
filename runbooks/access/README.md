# Diagnostic access on minis

Keep `homelab-readonly` selected. Use `--context homelab-debug` for diagnostic
GET requests to Prometheus and Alertmanager. Admin is required for initial
issuance and renewal. The debug user can reach **any TCP listener** on the
two pods, including sidecars. Kubernetes cannot enforce HTTP methods here.
Do not use this access to reload or shut down Prometheus, post alerts or change
silences during investigation. Treat the kubeconfig and its backups as admin secrets.

## Deploy and enroll

1. Run `./runbooks/access/test-debug.sh` as a normal user on Linux with Bash,
   kubectl, Kustomize, Python 3 with PyYAML, jq, curl, sed and OpenSSL available.
   The test renders both trees and simulates the monitoring APIs locally.
2. Merge the RBAC changes through the ordinary Flux workflow. Check
   `flux get kustomizations` for the intended revision and Ready status on
   `infra-configs` and `monitoring-configs`. The first supplies cluster observer
   bindings. The second depends transitively on creation of the namespace.
3. On the workstation, inspect `kubectl config get-contexts`. Use one regular
   kubeconfig outside the checkout with `homelab-readonly` and `homelab-admin`
   pointing to the same cluster. Keep the read-only context selected.
4. Run `./runbooks/access/provision-debug-context.sh` interactively. Check the
   displayed server before submission. Before approving, verify the generated CSR
   name, requester, subject CN=homelab-debug with no organizations, signer
   kubernetes.io/kube-apiserver-client, client auth usage and requested 365 days.
   Declining approval leaves a pending CSR. Do not approve it later.
5. The script embeds a fresh key and certificate in a staged kubeconfig, checks
   the live username and groups, then saves a private backup and replaces the
   original. Record the printed expiry and backup location. Confirm
   `kubectl config current-context` still reports `homelab-readonly`.

## Acceptance

Run from the repository root. These checks never inject or silence alerts.

```bash
./runbooks/access/validate-debug-context.sh
./runbooks/phase5/17-check-alerts.sh --include-pending --alertmanager
./runbooks/phase5/17-check-alerts.sh --json | jq '.alerts | length'
./runbooks/phase5/14-audit-resources.sh > /tmp/resource-audit-$(date +%F).tsv
```

The validator uses SelfSubjectAccessReviews with explicit names for both users.
It looks up the Restic m5c and Home Assistant pods for negative checks.
Use `--rbac-only` to skip HTTP probes. A namespace-wide port-forward check
must return no even for debug. A full pass also requires both Services to
select the approved pods, readiness, rules, targets, an up query, alerts,
Alertmanager status and silences. Check the separate Watchdog line and the
audit totals. Record the date and Flux revision only after live acceptance.

For manual inspection, keep the tunnel in a separate terminal and close with Ctrl-C.

```bash
kubectl --context homelab-debug -n monitoring port-forward --address=127.0.0.1 \
  service/kube-prometheus-stack-prometheus 19090:9090
```

```bash
curl -q --noproxy '*' -fsS http://127.0.0.1:19090/api/v1/alerts | jq '.data.alerts'
```

After a StatefulSet rename or scale-out, inspect pod names and Service selectors
before changing the allowlist, validation targets and offline assertions together.
Do not drop resourceNames to resolve a failed forward.

## Renewal and removal

Before expiry run `./runbooks/access/provision-debug-context.sh --renew` and
repeat acceptance. Issuer policy may shorten the requested lifetime. Review
and securely retire superseded backups once the new credentials are verified.

For rollback close running forwards, revert both debug RBAC manifests and their
Kustomize entries in Git, and wait for Flux pruning. While the certificate is
still valid, verify both named forwards and pod listing now return **no**.

```bash
for pod in prometheus-kube-prometheus-stack-prometheus-0 alertmanager-kube-prometheus-stack-alertmanager-0; do
  for verb in get create; do
    kubectl --context homelab-debug auth can-i "$verb" "pods/$pod" --subresource=portforward -n monitoring
  done
done
kubectl --context homelab-debug auth can-i list pods -A
```

Then remove only the local debug entries with `kubectl config delete-context
homelab-debug` and `kubectl config delete-user homelab-debug`. Revert the audit
helper change too if restoring the pre-debug workflow.

Renewal, deleting the CSR or removing local credentials does not invalidate
an issued certificate. For suspected key loss remove the bindings immediately,
check for existing sessions and keep the old username unbound until expiry.
Use a new CN and matching bindings for earlier restoration. If an entire
kubeconfig or backup leaked, treat it as an admin credential incident.
