# Agent IdP — DOKS deployment (Tailscale-only access)

Deploys `agent_idp_service` to a DigitalOcean Kubernetes (DOKS) cluster, reachable
**only** from your Tailscale tailnet. There is no public IP and no public LoadBalancer.

## Architecture

```
 your laptop (tailnet) ──HTTPS──▶ Tailscale operator proxy ──▶ Service/agent-idp (ClusterIP) ──▶ 2x agent-idp pods
                                                                                                      │
                                                                                          Postgres (in-cluster, PVC)
```

- **Image:** `registry.digitalocean.com/raj-agent-idp/agent-idp:0.2.0` (DOCR, private)
- **App:** 2 replicas, `APP_ENV=production`, health on `/healthz`, readiness on `/readyz`
- **DB:** in-cluster Postgres 16 on a 5Gi `do-block-storage` PVC
- **Secrets:** `agent-idp-secrets` (Ed25519 signing key, admin/internal API keys, DB URL) — created out-of-band, never committed
- **Exposure:** Tailscale Ingress (`ingressClassName: tailscale`) → MagicDNS name on your tailnet only

## Prerequisites already done by the deploy

1. DOCR registry `raj-agent-idp` created; image built (`linux/amd64`) and pushed.
2. Namespace `agent-idp` + registry pull secret `registry-raj-agent-idp`.
3. `agent-idp-secrets` Secret generated and applied.
4. `kubectl apply -f k8s/postgres.yaml -f k8s/deployment.yaml` — app + DB running.

## Final step: Tailscale-only exposure

The [Tailscale Kubernetes Operator](https://tailscale.com/kb/1236/kubernetes-operator)
needs an **OAuth client** from your tailnet.

### 1. In the Tailscale admin console

- Add these tags to your tailnet policy (ACLs → `tagOwners`):
  ```jsonc
  "tagOwners": {
    "tag:k8s-operator": [],
    "tag:k8s":          ["tag:k8s-operator"]
  }
  ```
- Create an OAuth client (Settings → OAuth clients) with **Devices: write** scope,
  tagged `tag:k8s-operator`. Copy the client ID and secret.

### 2. Install the operator

```bash
helm repo add tailscale https://pkgs.tailscale.com/helmcharts
helm repo update
helm upgrade --install tailscale-operator tailscale/tailscale-operator \
  --namespace tailscale --create-namespace \
  --set-string oauth.clientId="<TS_CLIENT_ID>" \
  --set-string oauth.clientSecret="<TS_CLIENT_SECRET>" \
  --wait
```

### 3. Expose the service onto the tailnet

```bash
kubectl apply -f k8s/tailscale-ingress.yaml
kubectl -n agent-idp get ingress agent-idp -w   # wait for the tailnet hostname
```

The service becomes reachable at `https://agent-idp.<your-tailnet>.ts.net` from any
device on your tailnet, and nowhere else.

## Client usage

Admin routes need header `x-admin-api-key: <ADMIN_API_KEY>`;
internal runtime routes need `x-internal-api-key: <INTERNAL_API_KEY>`.
Both values are in `agent_idp_service/.deploy-secrets.local.env` (gitignored).

```bash
curl https://agent-idp.<tailnet>.ts.net/healthz
curl -H "x-admin-api-key: $ADMIN_API_KEY" https://agent-idp.<tailnet>.ts.net/audit/events
```

## Operational notes

- Rotate secrets: edit `agent-idp-secrets` and `kubectl -n agent-idp rollout restart deploy/agent-idp`.
- Scale: `kubectl -n agent-idp scale deploy/agent-idp --replicas=N`.
- New image: rebuild/push a new tag, then `kubectl -n agent-idp set image deploy/agent-idp agent-idp=...:<tag>`.
- Postgres is single-instance with a PVC. For production durability consider a
  DigitalOcean Managed Database and point `DATABASE_URL` at it.
