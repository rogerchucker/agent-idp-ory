from __future__ import annotations

import time

import pytest

from app.db_store import SqlStore
from app.policy import PolicyEngine


@pytest.fixture
def sql_store(tmp_path):
    store = SqlStore(f"sqlite:///{tmp_path/'skills.db'}")
    yield store
    store.close()


def test_sqlstore_skill_roundtrip(sql_store):
    sql_store.upsert_skill({"skill_id": "s1", "tier": "guarded", "current_version": "1.0.0", "created_at": 1})
    assert sql_store.get_skill("s1")["tier"] == "guarded"
    sql_store.upsert_skill({"skill_id": "s1", "tier": "read-only", "current_version": "1.1.0", "created_at": 1})
    assert sql_store.get_skill("s1")["tier"] == "read-only"  # upsert overwrites
    assert {s["skill_id"] for s in sql_store.list_skills()} == {"s1"}
    assert sql_store.delete_skill("s1") is True
    assert sql_store.get_skill("s1") is None
    assert sql_store.delete_skill("s1") is False  # already gone


def test_sqlstore_ciba_roundtrip_and_filter(sql_store):
    now = int(time.time())
    sql_store.create_ciba_request({"auth_req_id": "a1", "status": "pending", "expires_at": now + 300, "created_at": now})
    sql_store.create_ciba_request({"auth_req_id": "a2", "status": "approved", "expires_at": now + 300, "created_at": now})
    assert [r["auth_req_id"] for r in sql_store.list_ciba_requests(status="pending")] == ["a1"]
    sql_store.update_ciba_request("a1", {"status": "approved"})
    assert sql_store.list_ciba_requests(status="pending") == []
    assert {r["auth_req_id"] for r in sql_store.list_ciba_requests()} == {"a1", "a2"}


def test_sqlstore_cleanup_expires_pending_ciba(sql_store):
    now = int(time.time())
    sql_store.create_ciba_request({"auth_req_id": "old", "status": "pending", "expires_at": now - 10, "created_at": now})
    sql_store.cleanup(now)
    assert sql_store.get_ciba_request("old")["status"] == "expired"


def test_sqlstore_skill_grant_roundtrip(sql_store):
    sql_store.create_skill_grant({"grant_id": "g1", "skill_id": "s1", "revoked_at": None})
    assert sql_store.get_skill_grant("g1")["revoked_at"] is None
    sql_store.update_skill_grant("g1", {"revoked_at": 123})
    assert sql_store.get_skill_grant("g1")["revoked_at"] == 123


@pytest.mark.parametrize(
    "tier,allowed,expected",
    [
        ("public", False, "auto"),
        ("public", True, "auto"),
        ("read-only", True, "auto"),
        ("read-only", False, "deny"),
        ("guarded", True, "approve"),
        ("guarded", False, "deny"),
        ("restricted", True, "approve_human"),
        ("restricted", False, "deny"),
        ("bogus", True, "deny"),
    ],
)
def test_local_skill_policy_matrix(tier, allowed, expected):
    engine = PolicyEngine(opa_url="")
    decision, _reason = engine.decide_skill(
        {"agent": {"sub": "sa"}, "skill": {"id": "s", "tier": tier}, "action": "read", "allowed_client": allowed}
    )
    assert decision == expected
