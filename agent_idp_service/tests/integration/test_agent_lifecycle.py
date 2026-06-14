from __future__ import annotations

# Tests for agent clone + delete lifecycle and the corresponding IdP cascades.


def _attest(client, agent_id, sa, env="prod", sess="s", trace="t"):
    return client.post(
        "/attest/exchange",
        json={
            "kind": "k8s", "cluster": "cluster-1", "namespace": "sre",
            "service_account": sa, "agent_id": agent_id, "env": env,
            "session_id": sess, "trace_id": trace,
        },
    )


def _grant(client, agent_id="operator-prod", ttl=600):
    return client.post(
        "/grants",
        json={
            "grant_type": "human_approval", "granted_by": "user:raj@example.com",
            "agent_id": agent_id, "env": "prod", "action": "github.actions.rollback",
            "resource": "github:repo:org/app", "purpose": "incident_response",
            "reason": "5xx after deploy", "ticket": "INC-1", "mfa": True, "ttl_seconds": ttl,
        },
    )


def _mint(client, access_token, grant_id):
    return client.post(
        "/capabilities/mint",
        json={
            "agent_access_token": access_token, "grant_id": grant_id,
            "session_id": "s", "trace_id": "t", "purpose": "incident_response",
            "reason": "5xx", "ticket": "INC-1", "cap_action": "github.actions.rollback",
            "cap_resource": "github:repo:org/app", "constraints": {"branch": "main"},
            "risk_level": "high", "limits": {"rate": "3/5m", "cost_budget": 100},
        },
    )


# --------------------------------------------------------------------- CLONE

def test_clone_is_independent_by_default(client, seeded_agent):
    resp = client.post("/agents/operator-prod/clone", json={"new_agent_id": "operator-prod-clone"})
    assert resp.status_code == 201
    clone = resp.json()
    assert clone["agent_id"] == "operator-prod-clone"
    assert clone["status"] == "active"
    assert clone["trust_level"] == "high"             # copied
    assert clone["allowed_envs"] == ["prod", "stage"]  # copied
    assert clone["owner_principal"] == seeded_agent["owner_principal"]
    assert clone["runtime_bindings"] == []             # NOT copied (independent)

    # readable, and — having no binding — it cannot attest yet
    assert client.get("/agents/operator-prod-clone").status_code == 200
    att = _attest(client, "operator-prod-clone", "operator")
    assert att.status_code == 403
    assert att.json()["detail"] == "attestation_invalid"


def test_clone_replica_copies_bindings_and_can_attest(client, seeded_agent):
    resp = client.post(
        "/agents/operator-prod/clone",
        json={"new_agent_id": "operator-prod-replica", "clone_bindings": True},
    )
    assert resp.status_code == 201
    bindings = resp.json()["runtime_bindings"]
    assert len(bindings) == 1
    assert bindings[0]["service_account"] == "operator"
    att = _attest(client, "operator-prod-replica", "operator")
    assert att.status_code == 200


def test_clone_owner_override(client, seeded_agent):
    resp = client.post(
        "/agents/operator-prod/clone",
        json={"new_agent_id": "operator-prod-c2", "owner_principal": "user:other@example.com"},
    )
    assert resp.status_code == 201
    assert resp.json()["owner_principal"] == "user:other@example.com"


def test_clone_collision_and_missing_source(client, seeded_agent):
    # collision: new id already exists
    dup = client.post("/agents/operator-prod/clone", json={"new_agent_id": "operator-prod"})
    assert dup.status_code == 409
    # missing source
    missing = client.post("/agents/does-not-exist/clone", json={"new_agent_id": "x"})
    assert missing.status_code == 404


# --------------------------------------------------------------------- DELETE

def test_delete_soft_disables_and_revokes_inflight_token(client, seeded_agent):
    access = _attest(client, "operator-prod", "operator").json()["access_token"]
    grant_id = _grant(client).json()["grant_id"]
    cap_token = _mint(client, access, grant_id).json()["capability_token"]

    resp = client.request("DELETE", "/agents/operator-prod")
    assert resp.status_code == 200
    body = resp.json()
    assert body["revoked_grants"] >= 1
    assert body["denied_jti"] >= 1  # access + capability token jti deny-listed

    # agent soft-deleted: disabled + bindings cleared
    agent = client.get("/agents/operator-prod").json()
    assert agent["status"] == "disabled"
    assert agent["runtime_bindings"] == []

    # cannot attest anymore
    assert _attest(client, "operator-prod", "operator").json()["detail"] == "agent_disabled"

    # the capability token minted BEFORE delete is now rejected at the gateway
    ex = client.post(
        "/gateway/execute",
        json={
            "capability_token": cap_token, "tool": "github",
            "action": "github.actions.rollback", "resource": "github:repo:org/app",
            "presenter": "agent-runtime:k8s:cluster-1:ns/sre:sa/operator",
        },
    )
    assert ex.status_code == 403
    assert ex.json()["detail"] == "token_revoked"


def test_deleted_agent_cannot_mint_with_stale_token(client, seeded_agent):
    access = _attest(client, "operator-prod", "operator").json()["access_token"]
    grant_id = _grant(client).json()["grant_id"]
    client.request("DELETE", "/agents/operator-prod")
    # holding a pre-delete access token + grant, mint must fail
    minted = _mint(client, access, grant_id)
    assert minted.status_code == 403


def test_delete_revokes_skill_grant_for_agent_sa(client, seeded_agent):
    # public skill → auto-approved CIBA → skill grant for the agent's runtime SA
    client.post("/skills", json={"skill_id": "demo-skill", "tier": "public"})
    sa_subject = "system:serviceaccount:sre:operator"
    bc = client.post(
        "/bc-authorize",
        json={"scope": "skill:demo-skill:read", "login_hint": sa_subject, "reason": "demo"},
    )
    assert bc.status_code == 200
    auth_req_id = bc.json()["auth_req_id"]
    tok = client.post("/token", json={"auth_req_id": auth_req_id})
    assert tok.status_code == 200
    skill_token = tok.json()["access_token"]
    assert client.post("/introspect", json={"token": skill_token}).json()["active"] is True

    resp = client.request("DELETE", "/agents/operator-prod")
    assert resp.json()["revoked_skill_grants"] >= 1
    # skill token now introspects inactive
    assert client.post("/introspect", json={"token": skill_token}).json()["active"] is False


def test_hard_delete_removes_record(client, seeded_agent):
    resp = client.request("DELETE", "/agents/operator-prod?hard=true")
    assert resp.status_code == 200
    assert resp.json()["hard"] is True
    assert client.get("/agents/operator-prod").status_code == 404


# ---------------------------------------------------------------------- LIST

def test_list_agents_and_status_filter(client, seeded_agent):
    client.post("/agents/operator-prod/clone", json={"new_agent_id": "operator-prod-clone"})
    all_agents = client.get("/agents").json()["agents"]
    ids = {a["agent_id"] for a in all_agents}
    assert {"operator-prod", "operator-prod-clone"} <= ids

    client.request("DELETE", "/agents/operator-prod")
    active = client.get("/agents?status=active").json()["agents"]
    active_ids = {a["agent_id"] for a in active}
    assert "operator-prod-clone" in active_ids
    assert "operator-prod" not in active_ids  # now disabled
