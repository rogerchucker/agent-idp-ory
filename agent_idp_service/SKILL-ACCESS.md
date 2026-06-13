# Skill Access Control (OIDC CIBA)

This is the `agent-idp` side of the
[`pci-k8s-runbooks-platform`](https://github.com/rogerchucker/pci-k8s-runbooks-platform)
`skill-access-control` subsystem. It implements **P0 (skill registry + tiers)**
and **P2 (CIBA flow + grant store + JWKS)** from that repo's `DESIGN.md`, plus the
introspection/revocation hooks the Skill Gateway needs.

`agent-idp` is the **Authorization Server (AS) + Policy Decision Point (PDP) +
approval orchestrator**. The already-deployed **Skill Gateway** is the Policy
Enforcement Point (PEP): it never approves anything — it validates a token issued
here and serves the signed skill bundle only if the token's scope matches.

```
requesting agent ──1 /bc-authorize──▶ agent-idp ──OPA/local policy──▶ tier decision
       │                                  │
       │           approver agent ──3 /admin/approvals/{id}/approve──▶│  (guarded/restricted)
       │                                  │
       └──2 poll /token──────────────────▶│ mint skill-access JWT + record grant
                                           │
       └──4 GET /skills/{id}/bundle (Bearer + DPoP)──▶ Skill Gateway ──verify via /.well-known/jwks.json──▶ agent-idp
```

## Token contract (what the gateway expects)

The gateway (`skill-access-control/gateway/app.py`) checks `iss`, `aud`, `exp`,
`nbf`, and that the space-delimited `scope` claim contains `skill:<id>:read`.
P1 used HS256 stub tokens; P2 switches it to verify these EdDSA tokens via JWKS.

| Claim | Value | Gateway env to match |
|---|---|---|
| `iss` | `AGENT_IDP_ISSUER` | `EXPECTED_ISSUER` |
| `aud` | `SKILL_TOKEN_AUDIENCE` (default `skill-gateway`) | `GATEWAY_AUDIENCE` |
| `scope` | `skill:<id>:<action>` | per-request `require_scope` |
| `cnf.jkt` | optional DPoP thumbprint | `REQUIRE_DPOP` (P4) |

Verification key is published at `GET /.well-known/jwks.json` (EdDSA / Ed25519).
Token shape is documented in [`../JWT.md`](../JWT.md).

## Endpoints

### Registry (admin — `x-admin-api-key`)
- `POST /skills` — register/update a skill: `{skill_id, tier, current_version, origin_ref?, description?}`.
  Tiers: `public`, `read-only`, `guarded`, `restricted` (default `guarded` = deny-by-default).
- `GET /skills` — list registered skills.
- `DELETE /skills/{skill_id}` — remove a skill from the registry (404 if absent).
  Existing grants are unaffected; new `/bc-authorize` for it fails closed.

### CIBA (internal runtime — `x-internal-api-key`)
- `POST /bc-authorize` — `{scope, login_hint, binding_message?, reason?, dpop_jkt?}`.
  Records a `ciba_request`, runs the tier policy, returns `{auth_req_id, expires_in, interval}`.
  - `read-only`/`public` → auto-approved immediately.
  - `guarded`/`restricted` → `pending` (restricted is flagged `requires_human`).
- `POST /token` — `{grant_type: "urn:openid:params:grant-type:ciba", auth_req_id}`.
  While pending returns HTTP 400 `{"error": "authorization_pending"|"slow_down"}`;
  once approved returns `{access_token, token_type, expires_in, scope, grant_id}`;
  otherwise `{"error": "access_denied"|"expired_token"|"invalid_grant"}`. One-time use.
- `POST /introspect` — `{token}` → `{active, scope, sub, skill_id, grant_id, exp}`.
  Returns `active: false` for expired, revoked, wrong-type, or unverifiable tokens
  (the gateway's revocation check on fetch, DESIGN §8).

### Approval + revocation (admin — `x-admin-api-key`)
- `GET /admin/pending-approvals` — queue for the approver agent.
- `POST /admin/approvals/{auth_req_id}/approve` — `{decided_by, reason?}`.
- `POST /admin/approvals/{auth_req_id}/deny` — `{decided_by, reason?}`.
  The approver can only **decide**; it cannot mint tokens.
- `POST /skill-grants/{grant_id}/revoke` — marks the grant revoked and blocks the
  token's `jti`; subsequent `/introspect` returns `active: false`.

## Policy (tiers)

Local fallback decision (used when `OPA_URL` is unset, and on OPA failure — fails
closed): `public` → auto; `read-only` → auto if the requester is allow-listed,
else deny; `guarded` → approve; `restricted` → approve + human. With `OPA_URL`
set, calls `POST {OPA_URL}/v1/data/skill/authz/decision` expecting
`{decision, reason}` (DESIGN §9 `package skill.authz`).

The allow-list is `SKILL_CLIENT_ALLOWLIST` (comma-separated agent subjects;
`*` = any). **Empty = deny all** (secure default).

## Configuration

| Env | Default | Meaning |
|---|---|---|
| `SKILL_TOKEN_AUDIENCE` | `skill-gateway` | `aud` of minted skill tokens |
| `SKILL_TOKEN_TTL_SECONDS` | `600` | skill-token lifetime (≤ 10–15 min) |
| `CIBA_REQUEST_TTL_SECONDS` | `300` | how long an `auth_req_id` is pollable |
| `CIBA_POLL_INTERVAL_SECONDS` | `5` | advertised poll `interval`; drives `slow_down` |
| `SKILL_DEFAULT_TIER` | `guarded` | tier for a skill registered without one |
| `SKILL_CLIENT_ALLOWLIST` | `""` | allow-listed agent subjects (`*` = any) |

## Example

```bash
ADMIN="-H x-admin-api-key:$ADMIN_API_KEY"
INT="-H x-internal-api-key:$INTERNAL_API_KEY"
SA="system:serviceaccount:agent-requester:requester"

# 1. operator registers the skill (guarded)
curl -s $ADMIN -X POST localhost:7001/skills \
  -d '{"skill_id":"pci-k8s-runbooks","tier":"guarded","current_version":"1.0.0"}'

# 2. requesting agent asks for read access
ARQ=$(curl -s $INT -X POST localhost:7001/bc-authorize \
  -d "{\"scope\":\"skill:pci-k8s-runbooks:read\",\"login_hint\":\"$SA\",\"reason\":\"incident #1234\"}" \
  | jq -r .auth_req_id)

# 3. approver agent approves
curl -s $ADMIN -X POST localhost:7001/admin/approvals/$ARQ/approve \
  -d '{"decided_by":"user:approver@company.com","reason":"runbook lookup ok"}'

# 4. requesting agent polls and gets the gateway token
curl -s $INT -X POST localhost:7001/token \
  -d "{\"grant_type\":\"urn:openid:params:grant-type:ciba\",\"auth_req_id\":\"$ARQ\"}"
```

## Deliberately deferred (platform P4/P5)

- **DPoP proof verification** — the IdP binds `cnf.jkt`; the gateway verifies the
  proof JWT (P4).
- **ServiceAccount-token client auth via Kubernetes TokenReview** — `/bc-authorize`
  currently trusts `login_hint` behind the internal API key; swap in TokenReview /
  cluster OIDC validation for true workload identity (DESIGN §4).
- **Asymmetric bundle signing with the IdP key** and **off-cluster SIEM audit** (P4).
