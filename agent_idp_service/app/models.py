from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class RuntimeBinding(BaseModel):
    kind: Literal["k8s", "spire", "cloud"] = "k8s"
    cluster: str
    namespace: str | None = None
    service_account: str | None = None
    spiffe_id: str | None = None


class Agent(BaseModel):
    agent_id: str
    tenant: str = "org:democorp"
    owner_principal: str
    self_identified_owner: str | None = None
    framework: str | None = None
    target_application: str | None = None
    trust_level: Literal["low", "medium", "high"] = "medium"
    allowed_envs: list[str] = Field(default_factory=lambda: ["stage"])
    runtime_bindings: list[RuntimeBinding] = Field(default_factory=list)
    status: Literal["active", "disabled"] = "active"


class CloneAgentRequest(BaseModel):
    # Fork an existing agent's configuration into a brand-new identity. The clone
    # never inherits credentials, grants, tokens, or audit history. By default it
    # is "independent" — runtime_bindings are NOT copied, so the clone must be
    # bound to its own workload identity before it can attest. Set clone_bindings
    # to make it a replica that shares the source's runtime identity.
    new_agent_id: str
    owner_principal: str | None = None
    self_identified_owner: str | None = None
    clone_bindings: bool = False


class AttestationInput(BaseModel):
    kind: Literal["k8s", "spire", "cloud"] = "k8s"
    cluster: str
    namespace: str | None = None
    service_account: str | None = None
    spiffe_id: str | None = None
    agent_id: str
    env: str
    session_id: str
    trace_id: str


class GrantCreate(BaseModel):
    grant_type: Literal["human_approval", "policy_auto"] = "human_approval"
    granted_by: str
    agent_id: str
    env: str
    action: str
    resource: str
    purpose: str
    reason: str
    ticket: str
    mfa: bool = False
    ttl_seconds: int = 1800


class Grant(BaseModel):
    grant_id: str
    grant_type: str
    granted_by: str
    agent_id: str
    env: str
    action: str
    resource: str
    purpose: str
    reason: str
    ticket: str
    mfa: bool
    granted_at: int
    expires_at: int
    status: Literal["pending", "approved", "revoked", "expired"] = "pending"


class CapabilityMintRequest(BaseModel):
    agent_access_token: str
    grant_id: str
    session_id: str
    trace_id: str
    purpose: str
    reason: str
    ticket: str
    cap_action: str
    cap_resource: str
    constraints: dict[str, Any] = Field(default_factory=dict)
    risk_level: Literal["low", "medium", "high"] = "medium"
    limits: dict[str, Any] = Field(default_factory=lambda: {"rate": "3/5m", "cost_budget": 100})


class ExecuteRequest(BaseModel):
    capability_token: str
    tool: Literal["github", "kubernetes", "grafana", "aws"]
    action: str
    resource: str
    params: dict[str, Any] = Field(default_factory=dict)
    presenter: str | None = None


class RevokeRequest(BaseModel):
    grant_id: str | None = None
    jti: str | None = None


# --------------------------------------------------------------------------- #
# Skill access control (OIDC CIBA) — Authorization Server for the Skill Gateway.
# Implements the agent-idp side of pci-k8s-runbooks-platform/skill-access-control
# (DESIGN.md §5–§10). A Skill is a protected resource addressed as
# `skill:<id>` with actions read|use; each skill carries an approval tier.
# --------------------------------------------------------------------------- #

SkillTier = Literal["public", "read-only", "guarded", "restricted"]


class SkillRegister(BaseModel):
    skill_id: str
    tier: SkillTier = "guarded"
    current_version: str = "0"
    origin_ref: str | None = None
    description: str | None = None


class Skill(SkillRegister):
    created_at: int


class BackchannelAuthorizeRequest(BaseModel):
    # CIBA back-channel authorization request (DESIGN.md §6 step 1).
    scope: str  # e.g. "skill:pci-k8s-runbooks:read"
    login_hint: str  # requesting agent subject, e.g. system:serviceaccount:agent-requester:requester
    binding_message: str | None = None
    reason: str | None = None
    # Optional DPoP key thumbprint (RFC 9449 `jkt`) → embedded as `cnf.jkt` for
    # sender-constraint. Full proof verification is a gateway concern (DESIGN P4).
    dpop_jkt: str | None = None
    trace_id: str | None = None


class BackchannelAuthorizeResponse(BaseModel):
    auth_req_id: str
    expires_in: int
    interval: int


class CibaTokenRequest(BaseModel):
    grant_type: Literal["urn:openid:params:grant-type:ciba"] = "urn:openid:params:grant-type:ciba"
    auth_req_id: str


class ApprovalDecisionRequest(BaseModel):
    decided_by: str
    reason: str | None = None


class IntrospectRequest(BaseModel):
    token: str


class AuditEvent(BaseModel):
    event_id: str
    timestamp: int
    trace_id: str
    session_id: str
    agent_id: str
    grant_id: str | None = None
    jti: str | None = None
    decision: str
    action: str
    resource: str
    detail: dict[str, Any] = Field(default_factory=dict)
