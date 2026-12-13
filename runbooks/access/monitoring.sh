# shellcheck shell=bash
# Source from a runbook using runbooks/lib.sh. Caller owns the EXIT trap.
debug_forward_pids=()
close_debug_forwards() {
  local pid
  for pid in "${debug_forward_pids[@]}"; do
    kill "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
  done
  debug_forward_pids=()
}

# Empty local port lets kubectl bind a free port. Only trust its own bind message.
open_debug_forward() {
  local service=$1 remote=$2 log=$3 port=${4:-} pid bound
  : >"$log" # The background redirect may not have run before the first read.
  kubectl --context homelab-debug -n monitoring port-forward --address=127.0.0.1 \
    "service/kube-prometheus-stack-$service" "$port:$remote" >"$log" 2>&1 &
  pid=$!
  debug_forward_pids+=("$pid")
  for _ in {1..60}; do
    kill -0 "$pid" 2>/dev/null || break
    bound=$(sed -nE 's/^Forwarding from 127\.0\.0\.1:([0-9]+) -> .*/\1/p' "$log")
    if [[ $bound =~ ^[0-9]+$ ]]; then
      debug_url="http://127.0.0.1:$bound"
      if curl -q --noproxy '*' -fs --max-time 1 "$debug_url/-/ready" >/dev/null; then
        return
      fi
    fi
    sleep 0.5
  done
  cat "$log" >&2
  die "homelab-debug could not reach $service"
}

debug_get() {
  curl -q --noproxy '*' --fail --silent --show-error --max-time 15 "$debug_url$1"
}
