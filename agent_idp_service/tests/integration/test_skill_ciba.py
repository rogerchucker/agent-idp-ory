from __future__ import annotations

import time

import pytest

from app.config import SETTINGS


@pytest.fixture
def allowlist():
    """Set the skill client allow-list on the (frozen) settings singleton and restore."""
    original = SETTINGS.skill_client_allowlist

    def _set(value: str) -> None:
        object.__setattr__(SETTINGS, "skill_client_allowlist", value)

    _set("*")  # default: allow any requester unless a test narrows it
    yield _set
    object.__setattr__(SETTINGS, "skill_client_allowlist", original)


REQUESTER = "system:serviceaccount:agent-requester:requester"


def _register_skill(client, skill_id="pci-k8s-runbooks", tier="guarded", version="1.0.0"):
    resp = client.post(
        "/skills",
        json={"skill_id": skill_id, "tier": tier, "current_version": version,
              "description": "PCI runbooks", "origin_ref": "configmap://skills"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _bc_authorize(client, scope="skill:pci-k8s-runbooks:read", login_hint=REQUESTER, **kw):
    body = {"scope": scope, "login_hint": login_hint, "binding_message": "runbook lookup for #1234",
            "reason": "answer CDE segmentation question"}
    body.update(kw)
    return client.post("/bc-authorize", json=body)


def _token(client, auth_req_id):
    return client.post(
        "/token",
        json={"grant_type": "urn:openid:params:grant-type:ciba", "auth_req_id": auth_req_id},
    )


# --------------------------------------------------------------------------- registry
def test_register_and_list_skill(client, allowlist):
    _register_skill(client, tier="read-only")
    listing = client.get("/skills").json()["skills"]
    assert any(s["skill_id"] == "pci-k8s-runbooks" and s["tier"] == "read-only" for s in listing)


def test_delete_skill(client, allowlist):
    _register_skill(client, skill_id="throwaway", tier="public")
    assert any(s["skill_id"] == "throwaway" for s in client.get("/skills").json()["skills"])

    resp = client.delete("/skills/throwaway")
    assert resp.status_code == 200 and resp.json()["status"] == "deleted"
    assert not any(s["skill_id"] == "throwaway" for s in client.get("/skills").json()["skills"])

    # Deleting again is a 404, and authorizing the deleted skill now fails closed.
    assert client.delete("/skills/throwaway").status_code == 404
    assert _bc_authorize(client, scope="skill:throwaway:read").status_code == 404


def test_invalid_scope_rejected(client, allowlist):
    _register_skill(client)
    assert _bc_authorize(client, scope="not-a-skill-scope").status_code == 400
    assert _bc_authorize(client, scope="skill:pci-k8s-runbooks:delete").status_code == 400


def test_unregistered_skill_fails_closed(client, allowlist):
    # No skill registered → cannot authorize.
    assert _bc_authorize(client).status_code == 404


# --------------------------------------------------------------------------- auto-grant
def test_read_only_auto_grants_token(client, allowlist):
    _register_skill(client, tier="read-only")
    auth = _bc_authorize(client)
    assert auth.status_code == 200
    auth_req_id = auth.json()["auth_req_id"]

    tok = _token(client, auth_req_id)
    assert tok.status_code == 200, tok.text
    body = tok.json()
    assert body["token_type"] == "Bearer"
    assert body["scope"] == "skill:pci-k8s-runbooks:read"
    assert body["grant_id"].startswith("skill-grant-")

    # Token is audience-bound to the gateway, carries the scope + sub + grant_id.
    claims = client.app.state.tokens.decode(body["access_token"], audience=SETTINGS.skill_token_audience)
    assert claims["aud"] == "skill-gateway"
    assert claims["sub"] == REQUESTER
    assert claims["scope"] == "skill:pci-k8s-runbooks:read"
    assert claims["token_type"] == "skill_access"
    assert claims["grant_id"] == body["grant_id"]


def test_public_skill_auto_grants_without_allowlist(client, allowlist):
    allowlist("")  # empty allow-list
    _register_skill(client, tier="public")
    auth = _bc_authorize(client)
    assert _token(client, auth.json()["auth_req_id"]).status_code == 200


def test_dpop_thumbprint_bound_into_token(client, allowlist):
    _register_skill(client, tier="read-only")
    auth = _bc_authorize(client, dpop_jkt="abc123thumb")
    body = _token(client, auth.json()["auth_req_id"]).json()
    claims = client.app.state.tokens.decode(body["access_token"], audience=SETTINGS.skill_token_audience)
    assert claims["cnf"]["jkt"] == "abc123thumb"


# --------------------------------------------------------------------------- guarded approval
def test_guarded_requires_approval_then_mints(client, allowlist):
    _register_skill(client, tier="guarded")
    auth = _bc_authorize(client)
    auth_req_id = auth.json()["auth_req_id"]

    # Undecided → authorization_pending.
    pending = _token(client, auth_req_id)
    assert pending.status_code == 400 and pending.json()["error"] == "authorization_pending"

    # Visible to the approver.
    listed = client.get("/admin/pending-approvals").json()["pending"]
    assert any(r["auth_req_id"] == auth_req_id for r in listed)

    # Approve, then poll succeeds.
    decision = client.post(
        f"/admin/approvals/{auth_req_id}/approve",
        json={"decided_by": "user:approver@company.com", "reason": "looks legit"},
    )
    assert decision.status_code == 200 and decision.json()["status"] == "approved"
    assert _token(client, auth_req_id).status_code == 200


def test_guarded_denied_by_approver(client, allowlist):
    _register_skill(client, tier="guarded")
    auth_req_id = _bc_authorize(client).json()["auth_req_id"]
    client.post(f"/admin/approvals/{auth_req_id}/deny", json={"decided_by": "user:approver", "reason": "no"})
    denied = _token(client, auth_req_id)
    assert denied.status_code == 400 and denied.json()["error"] == "access_denied"


def test_client_not_allowlisted_is_denied(client, allowlist):
    allowlist("system:serviceaccount:other:sa")  # requester not in list
    _register_skill(client, tier="guarded")
    auth_req_id = _bc_authorize(client).json()["auth_req_id"]
    res = _token(client, auth_req_id)
    assert res.status_code == 400 and res.json()["error"] == "access_denied"


def test_restricted_flagged_for_human(client, allowlist):
    _register_skill(client, tier="restricted")
    auth_req_id = _bc_authorize(client).json()["auth_req_id"]
    pending = client.get("/admin/pending-approvals").json()["pending"]
    match = next(r for r in pending if r["auth_req_id"] == auth_req_id)
    assert match["requires_human"] is True


# --------------------------------------------------------------------------- poll semantics
def test_slow_down_on_rapid_poll(client, allowlist):
    _register_skill(client, tier="guarded")
    auth_req_id = _bc_authorize(client).json()["auth_req_id"]
    first = _token(client, auth_req_id)
    assert first.json()["error"] == "authorization_pending"
    second = _token(client, auth_req_id)  # immediate re-poll
    assert second.json()["error"] == "slow_down"


def test_one_time_use(client, allowlist):
    _register_skill(client, tier="read-only")
    auth_req_id = _bc_authorize(client).json()["auth_req_id"]
    assert _token(client, auth_req_id).status_code == 200
    replay = _token(client, auth_req_id)
    assert replay.status_code == 400 and replay.json()["error"] == "invalid_grant"


def test_unknown_auth_req_id(client, allowlist):
    res = _token(client, "ciba-does-not-exist")
    assert res.status_code == 400 and res.json()["error"] == "invalid_grant"


def test_expired_request(client, allowlist):
    _register_skill(client, tier="guarded")
    auth_req_id = _bc_authorize(client).json()["auth_req_id"]
    # Force the deadline into the past via the store, then poll.
    client.app.state.store.update_ciba_request(auth_req_id, {"expires_at": int(time.time()) - 1})
    res = _token(client, auth_req_id)
    assert res.status_code == 400 and res.json()["error"] == "expired_token"


def test_cannot_decide_already_consumed(client, allowlist):
    _register_skill(client, tier="read-only")
    auth_req_id = _bc_authorize(client).json()["auth_req_id"]
    _token(client, auth_req_id)  # consumes it (auto-approved)
    res = client.post(f"/admin/approvals/{auth_req_id}/approve", json={"decided_by": "x"})
    assert res.status_code == 409


# --------------------------------------------------------------------------- introspection + revocation
def test_introspection_and_revocation(client, allowlist):
    _register_skill(client, tier="read-only")
    auth_req_id = _bc_authorize(client).json()["auth_req_id"]
    tok = _token(client, auth_req_id).json()
    access_token, grant_id = tok["access_token"], tok["grant_id"]

    intro = client.post("/introspect", json={"token": access_token}).json()
    assert intro["active"] is True
    assert intro["scope"] == "skill:pci-k8s-runbooks:read"
    assert intro["skill_id"] == "pci-k8s-runbooks"

    assert client.post(f"/skill-grants/{grant_id}/revoke", json={}).status_code == 200

    intro2 = client.post("/introspect", json={"token": access_token}).json()
    assert intro2["active"] is False


def test_introspection_rejects_capability_token(client, allowlist):
    # A non-skill token must not introspect as an active skill grant.
    assert client.post("/introspect", json={"token": "garbage.token.value"}).json()["active"] is False
