"""Redis queue worker for RevenueGuard recovery cases."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy import select, update

from backend.agents.health_node import close_health_client, enrich_with_health
from backend.agents.execution_node import execute_action, log_audit, _execute, ActionType
from backend.guardrails.policy_engine import policy_check_node
from backend.agents.graph import build_recovery_graph
from backend.api.events import publish_event
from backend.config import get_settings
from backend.db import database
from backend.db.orm_models import (
    AuditLog,
    ExperimentAssignmentRecord,
    GatewayHealthRecord,
    RecoveryActionRecord,
    RecoveryApproval,
    RecoveryCase,
)
from backend.ml.channel_bandit import ChannelBandit, feedback, load_bandit
from backend.history import refresh_history
from backend.models.enums import EventStatus
from backend.redis_client import create_redis_client


logger = logging.getLogger(__name__)
_graph = None


async def process_case(case_id: str, redis_client: Any | None = None) -> bool | None:
    """Run one case through the graph and persist every resulting record."""
    if database.async_session_maker is None:
        database.init_engine()
    if database.async_session_maker is None:
        raise RuntimeError("Database session factory is unavailable")

    async with database.async_session_maker() as db:
        case = await db.scalar(select(RecoveryCase).where(RecoveryCase.case_id == case_id).with_for_update())
        if case is None:
            logger.warning("Skipping missing recovery case %s", case_id)
            return

        if case.status != "detected":
            return True
        try:
            case.status = EventStatus.TRIAGING.value
            if db.get_bind().dialect.name == "postgresql":
                from sqlalchemy import text
                for identity in sorted({case.customer_id, case.external_order_id or case.customer_id}):
                    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:identity))"),
                                     {"identity": identity})
            await refresh_history(db, case)
            approval = await _active_approval(case_id, db)
            state = _build_state(case, approval)
            segment = ("sim:" if state["case_data"]["simulated"] else "real:") + ChannelBandit.segment_customer(case.customer_data)
            state["case_data"]["_bandit"] = (await load_bandit(db, segment))[0]
            if approval:
                if case.amount_paise != approval.amount_paise or not approval.proposal:
                    raise ValueError("Approval missing matching proposal")
                state.update(strategy=approval.proposal, experiment_arm=case.experiment_arm,
                             triage={"recovery_probability": case.recovery_probability,
                                     "shap_reason_codes": case.shap_reason_codes})
                if state["strategy"]["action_type"] != approval.requested_action:
                    raise ValueError("Proposal changed")
                state.update(await enrich_with_health(state))
                state.update(await policy_check_node(state))
                if state.get("needs_approval"):
                    raise ValueError("Expired approval")
                if state["strategy"]["action_type"] != "stop":
                    state.update(await execute_action(state))
                approval.status = "CONSUMED"
                state.update(await log_audit(state))
                result = state
            else:
                result = await _get_graph().ainvoke(state)
            await _persist_result(case, result, db)
            await db.commit()
            for action in result.get("actions", []):
                if action["status"] == "pending":
                    record = await db.get(RecoveryActionRecord, action["action_id"])
                    if record is None:
                        continue
                    # Never resend a link with an ambiguous provider response.
                    try:
                        output, status = await _execute(ActionType.PAYMENT_LINK,
                            state["case_data"], result["strategy"], None)
                    except Exception:
                        output, status = {}, "review"
                    record.output_result, record.status = output, status
                    if status != "created":
                        await db.execute(update(RecoveryCase).filter_by(case_id=case_id, status="executing")
                                         .values(status="review", due_at=None))
                    await db.commit()
        except Exception as exc:
            await db.rollback()
            await _record_failure(case_id, exc, db)
            await db.commit()
            logger.warning("Processing failed: %s", type(exc).__name__)
            await publish_event(
                redis_client,
                {"type": "case_failed", "case_id": case_id, "error": type(exc).__name__},
            )
            return False

    await publish_event(
        redis_client,
        {
            "type": "case_processed",
            "case_id": case_id,
            "status": result.get("final_decision"),
            "experiment_arm": result.get("experiment_arm"),
        },
    )
    return True


async def sweep(redis_client):
    now = datetime.now(timezone.utc)
    async with database.async_session_maker() as db:
        expired = await db.scalars(update(RecoveryApproval).where(
            RecoveryApproval.status == "PENDING", RecoveryApproval.expires_at <= now)
            .values(status="EXPIRED").returning(RecoveryApproval.case_id))
        for cid in expired:
            await db.execute(update(RecoveryCase).filter_by(case_id=cid, status="escalated")
                             .values(status="stopped"))
            db.add(AuditLog(case_id=cid, agent_name="worker", step="approval", output_summary="EXPIRED"))
        due = (await db.scalars(select(RecoveryCase).where(RecoveryCase.due_at <= now)
                                 .limit(100).with_for_update(skip_locked=True))).all()
        for row in due:
            row.due_at = None
            if row.status == "deferred":
                row.status = "detected"
            elif row.status == "executing":
                action = await db.scalar(select(RecoveryActionRecord).filter_by(case_id=row.case_id)
                                         .order_by(RecoveryActionRecord.created_at.desc()).limit(1))
                if action and action.status == "scheduled":
                    action.status = "simulated"
                    action.output_result = dict(action.output_result, simulated_attempt_at=now.isoformat())
                    row.due_at = now + timedelta(hours=24)
                    continue
                row.status = "review" if action and action.status == "pending" else "timed_out"
                if row.status == "timed_out":
                    await feedback(db, row, False)
        await db.commit()
        for row in due:
            if row.status == "detected":
                await redis_client.lpush("recovery_queue", row.case_id)


async def worker_loop() -> None:
    """Move each job to a processing list until durable acknowledgement."""
    if database.async_session_maker is None:
        database.init_engine()
    client = create_redis_client(
        get_settings().REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=1.0,
        socket_timeout=10.0,
    )
    try:
        await client.ping()
        print("RevenueGuard worker listening on recovery_queue")
        next_sweep = 0
        while True:
            await client.set('worker:heartbeat', datetime.now(timezone.utc).isoformat(), ex=180)
            if asyncio.get_running_loop().time() >= next_sweep:
                await sweep(client)
                await rescue(client)
                next_sweep = asyncio.get_running_loop().time() + 30
            try:
                cid = await client.blmove("recovery_queue", "processing", 5, "RIGHT", "LEFT")
            except RedisTimeoutError:
                continue
            if cid:
                await deliver(client, cid)
    finally:
        await client.aclose()
        await close_health_client()


async def deliver(client, cid):
    lease = client.lock("lease:" + cid, timeout=180, blocking=False)
    if not await lease.acquire():
        return
    try:
        attempts = await client.incr("tries:" + cid)
        await client.expire("tries:" + cid, 86400)
        async with database.async_session_maker() as db:
            if attempts > 1:
                await db.execute(update(RecoveryCase).filter_by(case_id=cid, status="failed")
                                 .values(status="detected"))
                await db.commit()
        success = await process_case(cid, client)
        async with client.pipeline(transaction=True) as pipe:
            if not success:
                pipe.lpush("dead" if attempts >= 3 else "recovery_queue", cid)
            else:
                pipe.delete("tries:" + cid)
            pipe.lrem("processing", 1, cid)
            await pipe.execute()
    finally:
        await lease.release()


async def rescue(client):
    for cid in await client.lrange("processing", 0, 99):
        if not await client.exists("lease:" + cid):
            await deliver(client, cid)
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=2)
    async with database.async_session_maker() as db:
        stale = await db.scalars(select(RecoveryCase.case_id).where(
            RecoveryCase.status == "detected", RecoveryCase.created_at < cutoff).limit(100))
        for cid in stale:
            if not await client.exists("lease:" + cid) and await client.lpos("recovery_queue", cid) is None:
                await client.lpush("recovery_queue", cid)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(worker_loop())


def _get_graph():
    global _graph
    if _graph is None:
        _graph = build_recovery_graph()
    return _graph


def _build_state(case: RecoveryCase, approval: RecoveryApproval | None) -> dict:
    stored_customer = dict(case.customer_data or {})
    context = stored_customer.pop("_revenueguard_context", {})
    return {
        "case_id": case.case_id,
        "case_data": {
            "case_id": case.case_id,
            "simulated": case.simulated or case.case_id.startswith("REC-SIM-"),
            "event_type": case.event_type,
            "external_payment_id": case.external_payment_id,
            "external_order_id": case.external_order_id,
            "amount_paise": case.amount_paise,
            "currency": case.currency,
            "category": case.failure_category,
            "source": case.failure_source,
            "reason": case.failure_reason,
            "error_code": case.error_code,
            "error_description": context.get("error_description", ""),
            "customer": dict(stored_customer, customer_id=case.customer_id),
            "merchant_id": case.merchant_id,
            "metadata": context.get("metadata", {}),
            "timestamp": case.created_at,
            "retry_count": case.retry_count,
            "last_retry_at": case.last_retry_at,
        },
        "actions": [],
        "audit_trail": [],
        "needs_approval": False,
        "approval_status": approval.status if approval else None,
        "approval_record": _approval_state(approval),
    }


async def _active_approval(case_id: str, db) -> RecoveryApproval | None:
    return await db.scalar(
        select(RecoveryApproval)
        .where(RecoveryApproval.case_id == case_id)
        .where(RecoveryApproval.status == "APPROVED")
        .order_by(RecoveryApproval.approved_at.desc())
        .limit(1)
    )


async def _persist_result(case: RecoveryCase, result: dict, db) -> None:
    triage = result.get("triage") or {}
    health = result.get("gateway_health") or {}
    strategy = result.get("strategy") or {}
    case.recovery_probability = triage.get("recovery_probability")
    case.shap_reason_codes = triage.get("shap_reason_codes") or []
    case.experiment_arm = result.get("experiment_arm")
    case.gateway_health_state = health.get("state")
    case.status = _case_status(result, strategy)
    case.updated_at = datetime.now(timezone.utc)
    if result.get("actions") and case.status == "executing":
        last = result["actions"][-1]
        output = last["output_result"]
        if last["action_type"] == "defer":
            case.status = "deferred"
            case.due_at = max(_parse_datetime(output["deferred_until"]), case.updated_at + timedelta(seconds=1))
        elif last["action_type"] == "smart_retry":
            case.due_at = _parse_datetime(output["scheduled_for"])
        elif last["status"] == "blocked":
            case.status = "stopped"
        else:
            case.due_at = case.updated_at + timedelta(hours=24)

    if any(a["status"] != "blocked" and a["action_type"] in {"smart_retry", "nudge_email", "nudge_sms", "nudge_whatsapp", "payment_link"} for a in result.get("actions", [])):
        case.retry_count += 1
        case.last_retry_at = datetime.now(timezone.utc)

    if health:
        db.add(
            GatewayHealthRecord(
                case_id=case.case_id,
                bank=str(health.get("bank", "unknown")),
                rail=str(health.get("rail", "unknown")),
                state=str(health.get("state", "closed")),
                success_rate=float(health.get("success_rate", 0.0) or 0.0),
                technical_failure_rate=float(health.get("technical_failure_rate", 0.0) or 0.0),
                sample_size=int(health.get("sample_size", 0) or 0),
                snapshot_data={"case_id": case.case_id, **health},
            )
        )

    if case.experiment_arm:
        existing_assignment = await db.scalar(
            select(ExperimentAssignmentRecord).where(
                ExperimentAssignmentRecord.case_id == case.case_id,
                ExperimentAssignmentRecord.experiment_id == "recovery_agent_v1",
            )
        )
        if existing_assignment is None:
            db.add(
                ExperimentAssignmentRecord(
                    experiment_id="recovery_agent_v1",
                    case_id=case.case_id,
                    arm=case.experiment_arm,
                )
            )

    for action in result.get("actions", []):
        existing = await db.scalar(
            select(RecoveryActionRecord).where(
                RecoveryActionRecord.idempotency_key == action["idempotency_key"]
            )
        )
        if existing:
            for entry in result.get("audit_trail", []):
                if entry.get("action_id") == action["action_id"]:
                    entry["action_id"] = existing.id
        if existing is None:
            db.add(
                RecoveryActionRecord(
                    id=action["action_id"],
                    case_id=case.case_id,
                    action_type=action["action_type"],
                    channel=action.get("channel"),
                    status=action.get("status", "pending"),
                    input_state=action.get("input_state", {}),
                    output_result=action.get("output_result", {}),
                    cost_paise=int(action.get("cost_paise", 0) or 0),
                    idempotency_key=action["idempotency_key"],
                )
            )

    # Audit entries can reference newly created actions through a foreign key.
    await db.flush()

    for audit in result.get("audit_trail", []):
        db.add(
            AuditLog(
                id=audit.get("id", str(uuid4())),
                case_id=case.case_id,
                action_id=audit.get("action_id"),
                agent_name=audit.get("agent_name", "recovery_graph"),
                step=audit.get("step", "unknown"),
                input_summary=audit.get("input_summary", ""),
                output_summary=audit.get("output_summary", ""),
                reasoning=audit.get("reasoning", ""),
                guardrails_applied=audit.get("guardrails_applied", []),
                duration_ms=int(audit.get("duration_ms", 0) or 0),
            )
        )

    approval_data = result.get("approval_record")
    if approval_data and result.get("approval_status") == "PENDING":
        existing_approval = await db.scalar(
            select(RecoveryApproval).where(
                RecoveryApproval.approval_id == approval_data["approval_id"]
            )
        )
        if existing_approval is None:
            db.add(
                RecoveryApproval(
                    approval_id=approval_data["approval_id"],
                    case_id=case.case_id,
                    payment_id=approval_data["payment_id"],
                    amount_paise=int(approval_data["amount_paise"]),
                    proposal=strategy,
                    requested_action=approval_data["requested_action"],
                    agent_recommendation=approval_data.get("agent_recommendation", ""),
                    status="PENDING",
                    requested_at=_parse_datetime(approval_data["requested_at"]),
                    expires_at=_parse_datetime(approval_data["expires_at"]),
                )
            )


async def _record_failure(case_id: str, exc: Exception, db) -> None:
    case = await db.scalar(select(RecoveryCase).where(RecoveryCase.case_id == case_id))
    if case is not None:
        if case.status == "detected":
            case.status = EventStatus.FAILED.value
        case.updated_at = datetime.now(timezone.utc)
    db.add(
        AuditLog(
            id=str(uuid4()),
            case_id=case_id,
            agent_name="worker",
            step="process_case",
            input_summary="Recovery graph invocation",
            output_summary="failed",
            reasoning=type(exc).__name__,
            guardrails_applied=[],
            duration_ms=0,
        )
    )


def _case_status(result: dict, strategy: dict) -> str:
    if result.get("approval_status") == "PENDING":
        return EventStatus.ESCALATED.value
    action = str(strategy.get("action_type", "")).lower()
    if action == "stop":
        return EventStatus.STOPPED.value
    if action == "escalate_human":
        return EventStatus.ESCALATED.value
    return EventStatus.EXECUTING.value


def _approval_state(approval: RecoveryApproval | None) -> dict | None:
    if approval is None:
        return None
    return {"approval_id": approval.approval_id, "expires_at": approval.expires_at.isoformat()}


def _parse_datetime(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


if __name__ == "__main__":
    main()
