#!/usr/bin/env bash
# Finishes tailnet-only exposure for the agent-idp service.
# Run AFTER creating an OAuth client (Devices:write, tag:k8s-operator) and
# the tag owners in your Tailscale ACLs (see README-deploy.md).
#
# Usage:
#   TS_CLIENT_ID=tskey-client-xxx TS_CLIENT_SECRET=tskey-yyy ./finish-tailscale.sh
set -euo pipefail

: "${TS_CLIENT_ID:?set TS_CLIENT_ID}"
: "${TS_CLIENT_SECRET:?set TS_CLIENT_SECRET}"

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "==> Installing Tailscale Kubernetes Operator"
helm repo add tailscale https://pkgs.tailscale.com/helmcharts >/dev/null 2>&1 || true
helm repo update tailscale >/dev/null
helm upgrade --install tailscale-operator tailscale/tailscale-operator \
  --namespace tailscale --create-namespace \
  --set-string oauth.clientId="${TS_CLIENT_ID}" \
  --set-string oauth.clientSecret="${TS_CLIENT_SECRET}" \
  --wait

echo "==> Exposing agent-idp onto the tailnet"
kubectl apply -f "${HERE}/tailscale-ingress.yaml"

echo "==> Waiting for tailnet hostname (Ctrl-C to stop watching)"
kubectl -n agent-idp get ingress agent-idp -w
