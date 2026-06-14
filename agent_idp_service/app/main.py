from __future__ import annotations

import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, Protocol

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from .config import SETTINGS
from .db_store import SqlStore
from .models import (
    Agent,
    ApprovalDecisionRequest,
    AttestationInput,
    BackchannelAuthorizeRequest,
    BackchannelAuthorizeResponse,
    CapabilityMintRequest,
    CibaTokenRequest,
    CloneAgentRequest,
    ExecuteRequest,
    Grant,
    GrantCreate,
    IntrospectRequest,
    RevokeRequest,
    Skill,
    SkillRegister,
)
from .policy import PolicyEngine
from .security import TokenService
from .store import JsonStore

logger = logging.getLogger("agent_idp")
logging.basicConfig(level=getattr(logging, SETTINGS.log_level.upper(), logging.INFO))


class StoreProtocol(Protocol):
    def upsert_agent(self, agent: dict[str, Any]) -> dict[str, Any]: ...
    def get_agent(self, agent_id: str) -> dict[str, Any] | None: ...
    def list_agents(self) -> list[dict[str, Any]]: ...
    def delete_agent(self, agent_id: str) -> bool: ...
    def create_grant(self, grant: dict[str, Any]) -> dict[str, Any]: ...
    def get_grant(self, grant_id: str) -> dict[str, Any] | None: ...
    def list_grants(self) -> list[dict[str, Any]]: ...
    def update_grant(self, grant_id: str, updates: dict[str, Any]) -> dict[str, Any] | None: ...
    def revoke_jti(self, jti: str, expires_at: int) -> None: ...
    def is_revoked(self, jti: str) -> bool: ...
    def remember_jti(self, jti: str, expires_at: int) -> None: ...
    def is_replayed(self, jti: str) -> bool: ...
    def append_audit(self, event: dict[str, Any]) -> None: ...
    def list_audit(self, limit: int = 100) -> list[dict[str, Any]]: ...
    def cleanup(self, now_ts: int) -> None: ...
    # Skill access control (CIBA) — see app.models skill section.
    def upsert_skill(self, skill: dict[str, Any]) -> dict[str, Any]: ...
    def get_skill(self, skill_id: str) -> dict[str, Any] | None: ...
    def list_skills(self) -> list[dict[str, Any]]: ...
    def delete_skill(self, skill_id: str) -> bool: ...
    def create_ciba_request(self, request: dict[str, Any]) -> dict[str, Any]: ...
    def get_ciba_request(self, auth_req_id: str) -> dict[str, Any] | None: ...
    def update_ciba_request(self, auth_req_id: str, updates: dict[str, Any]) -> dict[str, Any] | None: ...
    def list_ciba_requests(self, status: str | None = None) -> list[dict[str, Any]]: ...
    def create_skill_grant(self, grant: dict[str, Any]) -> dict[str, Any]: ...
    def get_skill_grant(self, grant_id: str) -> dict[str, Any] | None: ...
    def list_skill_grants(self) -> list[dict[str, Any]]: ...
    def update_skill_grant(self, grant_id: str, updates: dict[str, Any]) -> dict[str, Any] | None: ...


def _default_store() -> StoreProtocol:
    if SETTINGS.database_url:
        return SqlStore(SETTINGS.database_url)
    return JsonStore()


_SKILL_SCOPE_RE = re.compile(r"^skill:(?P<skill_id>[a-z0-9][a-z0-9-]{0,63}):(?P<action>read|use)$")


def _parse_skill_scope(scope: str) -> tuple[str, str]:
    """Parse a single `skill:<id>:<action>` scope. Raises HTTPException on bad input."""
    match = _SKILL_SCOPE_RE.match((scope or "").strip())
    if not match:
        raise HTTPException(status_code=400, detail="invalid_scope")
    return match.group("skill_id"), match.group("action")


def create_app(
    *,
    store: StoreProtocol | None = None,
    token_service: TokenService | None = None,
    policy_engine: PolicyEngine | None = None,
) -> FastAPI:
    SETTINGS.validate()

    resolved_store = store or _default_store()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        close_fn = getattr(resolved_store, "close", None)
        if callable(close_fn):
            close_fn()

    app = FastAPI(
        title="Agent IdP Service",
        version="0.2.0",
        docs_url=None if SETTINGS.is_production else "/docs",
        redoc_url=None if SETTINGS.is_production else "/redoc",
        lifespan=lifespan,
    )
    app.state.store = resolved_store
    app.state.tokens = token_service or TokenService()
    app.state.policy = policy_engine or PolicyEngine(opa_url=SETTINGS.opa_url)

    def require_admin_api_key(x_admin_api_key: str | None = Header(default=None)) -> None:
        if SETTINGS.admin_api_key and x_admin_api_key != SETTINGS.admin_api_key:
            raise HTTPException(status_code=401, detail="unauthorized_admin")

    def require_internal_api_key(x_internal_api_key: str | None = Header(default=None)) -> None:
        if SETTINGS.internal_api_key and x_internal_api_key != SETTINGS.internal_api_key:
            raise HTTPException(status_code=401, detail="unauthorized_internal")

    def _runtime_to_azp(att: AttestationInput) -> str:
        if att.kind == "k8s":
            return f"agent-runtime:k8s:{att.cluster}:ns/{att.namespace}:sa/{att.service_account}"
        if att.kind == "spire":
            return f"agent-runtime:spire:{att.spiffe_id}"
        return f"agent-runtime:cloud:{att.cluster}"

    def _binding_subjects(agent: dict[str, Any]) -> set[str]:
        """Map an agent's runtime bindings to the skill-access subjects (CIBA
        login_hint identities) used by its workloads, so a delete can revoke the
        agent's skill grants."""
        subjects: set[str] = set()
        for binding in agent.get("runtime_bindings", []) or []:
            if binding.get("kind") == "k8s" and binding.get("namespace") and binding.get("service_account"):
                subjects.add(f"system:serviceaccount:{binding['namespace']}:{binding['service_account']}")
            elif binding.get("kind") == "spire" and binding.get("spiffe_id"):
                subjects.add(binding["spiffe_id"])
        return subjects

    def _audit(
        *,
        trace_id: str,
        session_id: str,
        agent_id: str,
        decision: str,
        action: str,
        resource: str,
        detail: dict[str, Any],
        grant_id: str | None = None,
        jti: str | None = None,
    ) -> None:
        event = {
            "event_id": f"evt-{int(time.time() * 1000)}",
            "timestamp": int(time.time()),
            "trace_id": trace_id,
            "session_id": session_id,
            "agent_id": agent_id,
            "grant_id": grant_id,
            "jti": jti,
            "decision": decision,
            "action": action,
            "resource": resource,
            "detail": detail,
        }
        app.state.store.append_audit(event)

    @app.middleware("http")
    async def request_context_middleware(request: Request, call_next):
        req_id = request.headers.get("x-request-id", str(uuid.uuid4()))
        start = time.time()
        response = await call_next(request)
        response.headers["x-request-id"] = req_id
        response.headers["x-content-type-options"] = "nosniff"
        response.headers["x-frame-options"] = "DENY"
        response.headers["referrer-policy"] = "no-referrer"
        if SETTINGS.is_production:
            response.headers["strict-transport-security"] = "max-age=31536000; includeSubDomains"
        duration_ms = int((time.time() - start) * 1000)
        logger.info("request_complete", extra={"path": request.url.path, "method": request.method, "status": response.status_code, "duration_ms": duration_ms, "request_id": req_id})
        return response

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(_request: Request, exc: Exception):
        logger.exception("unhandled_exception")
        return JSONResponse(status_code=500, content={"detail": "internal_server_error"})

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        app.state.store.cleanup(int(time.time()))
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz() -> dict[str, str]:
        try:
            app.state.store.list_audit(limit=1)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"not_ready:{exc}") from exc
        return {"status": "ready"}

    @app.get("/.well-known/jwks.json")
    def jwks() -> dict[str, Any]:
        return app.state.tokens.jwks()

    @app.post("/agents", response_model=Agent)
    def upsert_agent(agent: Agent, _: None = Depends(require_admin_api_key)) -> Agent:
        return Agent(**app.state.store.upsert_agent(agent.model_dump()))

    @app.get("/agents")
    def list_agents(
        tenant: str | None = Query(default=None),
        status: str | None = Query(default=None),
        _: None = Depends(require_admin_api_key),
    ) -> dict[str, Any]:
        agents = app.state.store.list_agents()
        if tenant:
            agents = [a for a in agents if a.get("tenant") == tenant]
        if status:
            agents = [a for a in agents if a.get("status") == status]
        return {"agents": agents}

    @app.get("/agents/{agent_id}", response_model=Agent)
    def get_agent(agent_id: str, _: None = Depends(require_admin_api_key)) -> Agent:
        item = app.state.store.get_agent(agent_id)
        if not item:
            raise HTTPException(status_code=404, detail="agent_not_found")
        return Agent(**item)

    @app.post("/agents/{agent_id}/clone", response_model=Agent, status_code=201)
    def clone_agent(agent_id: str, req: CloneAgentRequest, _: None = Depends(require_admin_api_key)) -> Agent:
        source = app.state.store.get_agent(agent_id)
        if not source:
            raise HTTPException(status_code=404, detail="agent_not_found")
        if app.state.store.get_agent(req.new_agent_id):
            # Never silently overwrite — a clone must be a fresh identity.
            raise HTTPException(status_code=409, detail="agent_already_exists")

        clone = {
            "agent_id": req.new_agent_id,
            "tenant": source["tenant"],
            "owner_principal": req.owner_principal or source["owner_principal"],
            "self_identified_owner": req.self_identified_owner or source.get("self_identified_owner"),
            "framework": source.get("framework"),
            "target_application": source.get("target_application"),
            "trust_level": source["trust_level"],
            "allowed_envs": list(source.get("allowed_envs", [])),
            # Independent by default: the clone gets NO runtime bindings and must be
            # bound to its own workload identity before it can attest. clone_bindings
            # makes it a replica that shares the source's runtime identity.
            "runtime_bindings": list(source.get("runtime_bindings", [])) if req.clone_bindings else [],
            "status": "active",
        }
        saved = app.state.store.upsert_agent(Agent(**clone).model_dump())
        now = int(time.time())
        _audit(
            trace_id=f"trace-clone-{now}",
            session_id=f"clone-{req.new_agent_id}",
            agent_id=req.new_agent_id,
            decision="allow",
            action="agent.clone",
            resource=f"agent:{req.new_agent_id}",
            detail={"kind": "agent_cloned", "source_agent_id": agent_id, "clone_bindings": req.clone_bindings},
        )
        return Agent(**saved)

    @app.delete("/agents/{agent_id}")
    def delete_agent(
        agent_id: str,
        hard: bool = Query(default=False),
        _: None = Depends(require_admin_api_key),
    ) -> dict[str, Any]:
        agent = app.state.store.get_agent(agent_id)
        if not agent:
            raise HTTPException(status_code=404, detail="agent_not_found")
        now = int(time.time())

        # 1. Revoke active grants → blocks new capability mints (policy denies a
        #    grant whose status != "approved").
        revoked_grants = 0
        for grant in app.state.store.list_grants():
            if grant.get("agent_id") == agent_id and grant.get("status") not in ("revoked", "expired"):
                app.state.store.update_grant(grant["grant_id"], {"status": "revoked"})
                revoked_grants += 1

        # 2. Deny-list tokens already minted for this agent so in-flight
        #    agent-access/capability tokens are rejected before their TTL elapses.
        horizon = now + max(SETTINGS.agent_token_ttl_seconds, SETTINGS.capability_token_ttl_seconds)
        denied_jti = 0
        seen_jti: set[str] = set()
        for event in app.state.store.list_audit(limit=1000):
            jti = event.get("jti")
            if event.get("agent_id") == agent_id and jti and jti not in seen_jti:
                app.state.store.revoke_jti(jti, horizon)
                seen_jti.add(jti)
                denied_jti += 1

        # 3. Revoke skill-grants tied to this agent's runtime service accounts.
        subjects = _binding_subjects(agent)
        revoked_skill = 0
        for sg in app.state.store.list_skill_grants():
            if sg.get("agent_sub") in subjects and sg.get("revoked_at") is None:
                app.state.store.update_skill_grant(sg["grant_id"], {"revoked_at": now})
                if sg.get("jti"):
                    app.state.store.revoke_jti(sg["jti"], int(sg.get("expires_at", horizon)))
                revoked_skill += 1

        # 4. Soft-delete (disable + clear bindings, default) or hard-delete the row.
        if hard:
            app.state.store.delete_agent(agent_id)
        else:
            app.state.store.upsert_agent({**agent, "status": "disabled", "runtime_bindings": []})

        _audit(
            trace_id=f"trace-delete-{now}",
            session_id=f"delete-{agent_id}",
            agent_id=agent_id,
            decision="allow",
            action="agent.delete",
            resource=f"agent:{agent_id}",
            detail={
                "kind": "agent_deleted",
                "hard": hard,
                "revoked_grants": revoked_grants,
                "denied_jti": denied_jti,
                "revoked_skill_grants": revoked_skill,
            },
        )
        return {
            "status": "deleted",
            "agent_id": agent_id,
            "hard": hard,
            "revoked_grants": revoked_grants,
            "denied_jti": denied_jti,
            "revoked_skill_grants": revoked_skill,
        }

    @app.post("/attest/exchange")
    def attest_exchange(att: AttestationInput, _: None = Depends(require_internal_api_key)) -> dict[str, Any]:
        agent = app.state.store.get_agent(att.agent_id)
        if not agent:
            raise HTTPException(status_code=404, detail="agent_not_found")
        if agent.get("status") != "active":
            raise HTTPException(status_code=403, detail="agent_disabled")
        if att.env not in agent["allowed_envs"]:
            raise HTTPException(status_code=403, detail="env_not_allowed")

        matched = False
        for binding in agent["runtime_bindings"]:
            if binding["kind"] != att.kind:
                continue
            if att.kind == "k8s":
                matched = (
                    binding.get("cluster") == att.cluster
                    and binding.get("namespace") == att.namespace
                    and binding.get("service_account") == att.service_account
                )
            elif att.kind == "spire":
                matched = binding.get("spiffe_id") == att.spiffe_id
            else:
                matched = binding.get("cluster") == att.cluster
            if matched:
                break

        if not matched:
            raise HTTPException(status_code=403, detail="attestation_invalid")

        azp = _runtime_to_azp(att)
        token, claims = app.state.tokens.mint_agent_access_token(
            agent_id=att.agent_id,
            env=att.env,
            tenant=agent["tenant"],
            azp=azp,
            trace_id=att.trace_id,
            session_id=att.session_id,
        )
        _audit(
            trace_id=att.trace_id,
            session_id=att.session_id,
            agent_id=att.agent_id,
            decision="allow",
            action="attestation.exchange",
            resource=f"agent:{att.agent_id}",
            detail={"azp": azp},
            jti=claims["jti"],
        )
        return {
            "access_token": token,
            "token_type": "bearer",
            "expires_in": claims["exp"] - claims["iat"],
        }

    @app.post("/grants", response_model=Grant)
    def create_grant(req: GrantCreate, _: None = Depends(require_admin_api_key)) -> Grant:
        agent = app.state.store.get_agent(req.agent_id)
        if not agent:
            raise HTTPException(status_code=404, detail="agent_not_found")
        if req.env not in agent["allowed_envs"]:
            raise HTTPException(status_code=403, detail="env_not_allowed")

        now = int(time.time())
        grant = {
            "grant_id": f"grant-{uuid.uuid4()}",
            "grant_type": req.grant_type,
            "granted_by": req.granted_by,
            "agent_id": req.agent_id,
            "env": req.env,
            "action": req.action,
            "resource": req.resource,
            "purpose": req.purpose,
            "reason": req.reason,
            "ticket": req.ticket,
            "mfa": req.mfa,
            "granted_at": now,
            "expires_at": now + req.ttl_seconds,
            "status": "approved",
        }
        app.state.store.create_grant(grant)
        _audit(
            trace_id=f"trace-grant-{now}",
            session_id=f"session-grant-{now}",
            agent_id=req.agent_id,
            grant_id=grant["grant_id"],
            decision="allow",
            action=req.action,
            resource=req.resource,
            detail={"kind": "grant_created", "granted_by": req.granted_by},
        )
        return Grant(**grant)

    @app.post("/grants/revoke")
    def revoke(req: RevokeRequest, _: None = Depends(require_admin_api_key)) -> dict[str, str]:
        if not req.grant_id and not req.jti:
            raise HTTPException(status_code=400, detail="grant_id_or_jti_required")

        if req.grant_id:
            grant = app.state.store.get_grant(req.grant_id)
            if not grant:
                raise HTTPException(status_code=404, detail="grant_not_found")
            app.state.store.update_grant(req.grant_id, {"status": "revoked"})

        if req.jti:
            app.state.store.revoke_jti(req.jti, int(time.time()) + 3600)

        return {"status": "revoked"}

    @app.post("/capabilities/mint")
    def mint_capability(req: CapabilityMintRequest, _: None = Depends(require_internal_api_key)) -> dict[str, Any]:
        try:
            access_claims = app.state.tokens.decode(req.agent_access_token, audience=SETTINGS.agent_token_audience)
        except Exception as exc:
            raise HTTPException(status_code=401, detail=f"invalid_agent_access_token: {exc}") from exc

        if access_claims.get("token_type") != "agent_access":
            raise HTTPException(status_code=401, detail="wrong_token_type")

        agent_id = access_claims["sub"].replace("agent:", "", 1)
        minting_agent = app.state.store.get_agent(agent_id)
        if not minting_agent or minting_agent.get("status") != "active":
            # A deleted/disabled agent cannot mint, even holding an in-flight access token.
            raise HTTPException(status_code=403, detail="agent_disabled")
        grant = app.state.store.get_grant(req.grant_id)
        if not grant:
            raise HTTPException(status_code=404, detail="grant_not_found")
        if grant["agent_id"] != agent_id:
            raise HTTPException(status_code=403, detail="grant_agent_mismatch")

        cap_doc = {
            "action": req.cap_action,
            "resource": req.cap_resource,
            "constraints": req.constraints,
        }
        allowed, reason = app.state.policy.evaluate(
            {
                "env": access_claims["env"],
                "grant": grant,
                "cap": cap_doc,
                "risk": {"level": req.risk_level, "step_up_required": False},
                "change_freeze": bool(req.constraints.get("change_freeze", False)),
            }
        )
        if not allowed:
            _audit(
                trace_id=req.trace_id,
                session_id=req.session_id,
                agent_id=agent_id,
                grant_id=grant["grant_id"],
                decision="deny",
                action=req.cap_action,
                resource=req.cap_resource,
                detail={"reason": reason},
            )
            raise HTTPException(status_code=403, detail=f"policy_denied:{reason}")

        session = {
            "session_id": req.session_id,
            "trace_id": req.trace_id,
            "purpose": req.purpose,
            "reason": req.reason,
            "ticket": req.ticket,
        }
        delegation = {
            "grant_id": grant["grant_id"],
            "grant_type": grant["grant_type"],
            "granted_by": grant["granted_by"],
            "granted_at": grant["granted_at"],
            "expires_at": grant["expires_at"],
            "mfa": grant["mfa"],
        }
        risk = {"level": req.risk_level, "step_up_required": False}
        token, claims = app.state.tokens.mint_capability_token(
            agent_id=agent_id,
            tenant=access_claims["tenant"],
            env=access_claims["env"],
            azp=access_claims["azp"],
            session=session,
            delegation=delegation,
            cap=cap_doc,
            risk=risk,
            limits=req.limits,
        )
        _audit(
            trace_id=req.trace_id,
            session_id=req.session_id,
            agent_id=agent_id,
            grant_id=grant["grant_id"],
            jti=claims["jti"],
            decision="allow",
            action=req.cap_action,
            resource=req.cap_resource,
            detail={"reason": reason},
        )
        return {
            "capability_token": token,
            "expires_in": claims["exp"] - claims["iat"],
            "jti": claims["jti"],
        }

    @app.post("/gateway/execute")
    def gateway_execute(req: ExecuteRequest, _: None = Depends(require_internal_api_key)) -> dict[str, Any]:
        try:
            claims = app.state.tokens.decode(req.capability_token, audience=SETTINGS.capability_token_audience)
        except Exception as exc:
            raise HTTPException(status_code=401, detail=f"invalid_capability_token: {exc}") from exc

        if claims.get("token_type") != "capability":
            raise HTTPException(status_code=401, detail="wrong_token_type")

        jti = claims["jti"]
        if app.state.store.is_revoked(jti):
            raise HTTPException(status_code=403, detail="token_revoked")
        if app.state.store.is_replayed(jti):
            raise HTTPException(status_code=409, detail="replay_detected")

        cap = claims["cap"]
        if cap["action"] != req.action or cap["resource"] != req.resource:
            raise HTTPException(status_code=403, detail="capability_scope_mismatch")

        if req.presenter and req.presenter != claims["azp"]:
            raise HTTPException(status_code=403, detail="presenter_mismatch")

        app.state.store.remember_jti(jti, int(claims["exp"]))

        agent_id = claims["sub"].replace("agent:", "", 1)
        _audit(
            trace_id=claims["session"]["trace_id"],
            session_id=claims["session"]["session_id"],
            agent_id=agent_id,
            grant_id=claims["delegation"]["grant_id"],
            jti=jti,
            decision="allow",
            action=req.action,
            resource=req.resource,
            detail={"tool": req.tool, "params": req.params},
        )

        return {
            "status": "executed",
            "tool": req.tool,
            "action": req.action,
            "resource": req.resource,
            "trace_id": claims["session"]["trace_id"],
        }

    @app.get("/audit/events")
    def list_events(limit: int = Query(default=100, ge=1, le=1000), _: None = Depends(require_admin_api_key)) -> dict[str, Any]:
        return {"events": app.state.store.list_audit(limit=limit)}

    # --------------------------------------------------------------------- #
    # Skill access control (OIDC CIBA) — Authorization Server + PDP for the
    # Skill Gateway PEP. See pci-k8s-runbooks-platform/skill-access-control
    # DESIGN.md §5–§10. agent-idp owns the skill registry, the back-channel
    # approval flow, the grant store, and skill-access token minting; the
    # gateway verifies those tokens against /.well-known/jwks.json.
    # --------------------------------------------------------------------- #

    @app.post("/skills", response_model=Skill)
    def register_skill(req: SkillRegister, _: None = Depends(require_admin_api_key)) -> Skill:
        existing = app.state.store.get_skill(req.skill_id)
        created_at = existing.get("created_at") if existing else int(time.time())
        skill = {**req.model_dump(), "created_at": created_at}
        app.state.store.upsert_skill(skill)
        return Skill(**skill)

    @app.get("/skills")
    def list_skills(_: None = Depends(require_admin_api_key)) -> dict[str, Any]:
        return {"skills": app.state.store.list_skills()}

    @app.delete("/skills/{skill_id}")
    def delete_skill(skill_id: str, _: None = Depends(require_admin_api_key)) -> dict[str, str]:
        # Removes the skill from the registry. Existing grants are unaffected
        # (introspection validates the grant, not the registry); new
        # /bc-authorize for this skill will fail closed with skill_not_registered.
        if not app.state.store.delete_skill(skill_id):
            raise HTTPException(status_code=404, detail="skill_not_registered")
        _audit(
            trace_id=f"trace-skill-delete-{int(time.time())}",
            session_id=f"skill-delete-{skill_id}",
            agent_id="admin",
            decision="allow",
            action="skill.delete",
            resource=f"skill:{skill_id}",
            detail={"kind": "skill_deleted"},
        )
        return {"status": "deleted"}

    @app.post("/bc-authorize", response_model=BackchannelAuthorizeResponse)
    def backchannel_authorize(
        req: BackchannelAuthorizeRequest, _: None = Depends(require_internal_api_key)
    ) -> BackchannelAuthorizeResponse:
        skill_id, action = _parse_skill_scope(req.scope)
        skill = app.state.store.get_skill(skill_id)
        if not skill:
            # Fail closed: cannot authorize access to an unregistered skill.
            raise HTTPException(status_code=404, detail="skill_not_registered")

        now = int(time.time())
        trace_id = req.trace_id or f"trace-ciba-{now}"
        allowed_client = SETTINGS.client_allowed(req.login_hint)
        decision, reason = app.state.policy.decide_skill(
            {
                "agent": {"sub": req.login_hint},
                "skill": {"id": skill_id, "tier": skill.get("tier", "guarded")},
                "action": action,
                "allowed_client": allowed_client,
                "ctx": {"binding_message": req.binding_message, "reason": req.reason},
            }
        )

        auth_req_id = f"ciba-{uuid.uuid4()}"
        if decision == "auto":
            status, decided_by, decided_at = "approved", "policy:auto", now
        elif decision in ("approve", "approve_human"):
            status, decided_by, decided_at = "pending", None, None
        else:
            status, decided_by, decided_at = "denied", "policy:deny", now

        ciba_request = {
            "auth_req_id": auth_req_id,
            "agent_sub": req.login_hint,
            "skill_id": skill_id,
            "action": action,
            "scope": req.scope,
            "binding_message": req.binding_message,
            "reason": req.reason,
            "dpop_jkt": req.dpop_jkt,
            "trace_id": trace_id,
            "tier": skill.get("tier", "guarded"),
            "requires_human": decision == "approve_human",
            "status": status,
            "decision": decision,
            "decision_reason": reason,
            "decided_by": decided_by,
            "decided_at": decided_at,
            "created_at": now,
            "expires_at": now + SETTINGS.ciba_request_ttl_seconds,
            "interval": SETTINGS.ciba_poll_interval_seconds,
            "last_polled_at": 0,
        }
        app.state.store.create_ciba_request(ciba_request)
        _audit(
            trace_id=trace_id,
            session_id=auth_req_id,
            agent_id=req.login_hint,
            decision="allow" if decision == "auto" else ("deny" if decision == "deny" else "pending"),
            action=f"skill.{action}",
            resource=f"skill:{skill_id}",
            detail={"kind": "ciba_request", "decision": decision, "reason": reason, "tier": skill.get("tier")},
        )
        return BackchannelAuthorizeResponse(
            auth_req_id=auth_req_id,
            expires_in=SETTINGS.ciba_request_ttl_seconds,
            interval=SETTINGS.ciba_poll_interval_seconds,
        )

    def _ciba_error(code: int, error: str) -> JSONResponse:
        # CIBA/OAuth-style error envelope so polling clients can branch on `error`.
        return JSONResponse(status_code=code, content={"error": error})

    @app.post("/token")
    def ciba_token(req: CibaTokenRequest, _: None = Depends(require_internal_api_key)):
        request = app.state.store.get_ciba_request(req.auth_req_id)
        if not request:
            return _ciba_error(400, "invalid_grant")

        now = int(time.time())
        status = request.get("status")

        # Expire a still-pending request whose deadline passed (fail closed).
        if status == "pending" and request.get("expires_at", 0) <= now:
            app.state.store.update_ciba_request(req.auth_req_id, {"status": "expired"})
            status = "expired"

        if status == "expired":
            return _ciba_error(400, "expired_token")
        if status == "denied":
            return _ciba_error(400, "access_denied")
        if status == "consumed":
            # One-time use: a minted CIBA request cannot be replayed for a new token.
            return _ciba_error(400, "invalid_grant")
        if status == "pending":
            interval = int(request.get("interval", SETTINGS.ciba_poll_interval_seconds))
            last = int(request.get("last_polled_at", 0))
            app.state.store.update_ciba_request(req.auth_req_id, {"last_polled_at": now})
            if last and (now - last) < interval:
                return _ciba_error(400, "slow_down")
            return _ciba_error(400, "authorization_pending")

        # status == "approved": mint the skill-access token + record the grant.
        grant_id = f"skill-grant-{uuid.uuid4()}"
        token, claims = app.state.tokens.mint_skill_access_token(
            subject=request["agent_sub"],
            scope=request["scope"],
            grant_id=grant_id,
            dpop_jkt=request.get("dpop_jkt"),
        )
        skill_grant = {
            "grant_id": grant_id,
            "agent_sub": request["agent_sub"],
            "skill_id": request["skill_id"],
            "action": request["action"],
            "scope": request["scope"],
            "ciba_request_id": req.auth_req_id,
            "jti": claims["jti"],
            "issued_at": claims["iat"],
            "expires_at": claims["exp"],
            "revoked_at": None,
        }
        app.state.store.create_skill_grant(skill_grant)
        app.state.store.update_ciba_request(
            req.auth_req_id, {"status": "consumed", "grant_id": grant_id, "consumed_at": now}
        )
        _audit(
            trace_id=request.get("trace_id", req.auth_req_id),
            session_id=req.auth_req_id,
            agent_id=request["agent_sub"],
            grant_id=grant_id,
            jti=claims["jti"],
            decision="allow",
            action=f"skill.{request['action']}",
            resource=f"skill:{request['skill_id']}",
            detail={"kind": "ciba_token_issued", "scope": request["scope"]},
        )
        return {
            "access_token": token,
            "token_type": "Bearer",
            "expires_in": claims["exp"] - claims["iat"],
            "scope": request["scope"],
            "grant_id": grant_id,
        }

    @app.get("/admin/pending-approvals")
    def pending_approvals(_: None = Depends(require_admin_api_key)) -> dict[str, Any]:
        items = app.state.store.list_ciba_requests(status="pending")
        return {"pending": sorted(items, key=lambda r: r.get("created_at", 0))}

    def _decide_ciba(auth_req_id: str, approve: bool, decided_by: str, reason: str | None):
        request = app.state.store.get_ciba_request(auth_req_id)
        if not request:
            raise HTTPException(status_code=404, detail="ciba_request_not_found")
        now = int(time.time())
        if request.get("status") == "pending" and request.get("expires_at", 0) <= now:
            app.state.store.update_ciba_request(auth_req_id, {"status": "expired"})
            raise HTTPException(status_code=409, detail="ciba_request_expired")
        if request.get("status") != "pending":
            # Only undecided requests can be decided (no override of auto/consumed).
            raise HTTPException(status_code=409, detail=f"ciba_request_not_pending:{request.get('status')}")

        new_status = "approved" if approve else "denied"
        updated = app.state.store.update_ciba_request(
            auth_req_id,
            {"status": new_status, "decided_by": decided_by, "decided_at": now, "decision_note": reason},
        )
        _audit(
            trace_id=request.get("trace_id", auth_req_id),
            session_id=auth_req_id,
            agent_id=request["agent_sub"],
            decision="allow" if approve else "deny",
            action=f"skill.{request['action']}",
            resource=f"skill:{request['skill_id']}",
            detail={"kind": "ciba_decision", "decided_by": decided_by, "reason": reason},
        )
        return {"auth_req_id": auth_req_id, "status": new_status, "decided_by": decided_by}

    @app.post("/admin/approvals/{auth_req_id}/approve")
    def approve_ciba(
        auth_req_id: str, req: ApprovalDecisionRequest, _: None = Depends(require_admin_api_key)
    ) -> dict[str, Any]:
        return _decide_ciba(auth_req_id, approve=True, decided_by=req.decided_by, reason=req.reason)

    @app.post("/admin/approvals/{auth_req_id}/deny")
    def deny_ciba(
        auth_req_id: str, req: ApprovalDecisionRequest, _: None = Depends(require_admin_api_key)
    ) -> dict[str, Any]:
        return _decide_ciba(auth_req_id, approve=False, decided_by=req.decided_by, reason=req.reason)

    @app.post("/skill-grants/{grant_id}/revoke")
    def revoke_skill_grant(grant_id: str, _: None = Depends(require_admin_api_key)) -> dict[str, str]:
        grant = app.state.store.get_skill_grant(grant_id)
        if not grant:
            raise HTTPException(status_code=404, detail="skill_grant_not_found")
        now = int(time.time())
        app.state.store.update_skill_grant(grant_id, {"revoked_at": now})
        # Also block the token's jti at the capability gateway revocation list.
        if grant.get("jti"):
            app.state.store.revoke_jti(grant["jti"], int(grant.get("expires_at", now + 3600)))
        _audit(
            trace_id=f"trace-revoke-{now}",
            session_id=grant_id,
            agent_id=grant.get("agent_sub", "unknown"),
            grant_id=grant_id,
            jti=grant.get("jti"),
            decision="deny",
            action=f"skill.{grant.get('action', 'read')}",
            resource=f"skill:{grant.get('skill_id', 'unknown')}",
            detail={"kind": "skill_grant_revoked"},
        )
        return {"status": "revoked"}

    @app.post("/introspect")
    def introspect(req: IntrospectRequest, _: None = Depends(require_internal_api_key)) -> dict[str, Any]:
        # RFC 7662-style introspection for the Skill Gateway's revocation check
        # on fetch (DESIGN.md §8). Returns {"active": false} on any failure.
        try:
            claims = app.state.tokens.decode(req.token, audience=SETTINGS.skill_token_audience)
        except Exception:
            return {"active": False}
        if claims.get("token_type") != "skill_access":
            return {"active": False}

        now = int(time.time())
        grant_id = claims.get("grant_id")
        grant = app.state.store.get_skill_grant(grant_id) if grant_id else None
        active = bool(grant) and grant.get("revoked_at") is None and claims["exp"] > now
        if app.state.store.is_revoked(claims.get("jti", "")):
            active = False
        return {
            "active": active,
            "scope": claims.get("scope"),
            "sub": claims.get("sub"),
            "aud": claims.get("aud"),
            "skill_id": grant.get("skill_id") if grant else None,
            "grant_id": grant_id,
            "exp": claims.get("exp"),
            "token_type": "skill_access",
        }

    return app


app = create_app()
