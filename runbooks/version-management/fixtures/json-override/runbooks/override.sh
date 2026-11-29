#!/usr/bin/env bash
# renovate: datasource=docker depName=busybox
kubectl run test-pod --restart=Never --rm -i --image=busybox:1.38.0@sha256:a46257e06c82ad85242d0d38077d0a52d9896389ca60a1a59d3463db586e5fa4 \
  --overrides='{"spec":{"containers":[{"name":"test-pod","image":"busybox:1.36","command":["true"]}]}}'
