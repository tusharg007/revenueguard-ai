"""FastAPI application for RevenueGuard AI."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import update, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.events import ConnectionManager, publish_event, relay_redis_events
from backend.config import get_settings
from backend.db import database
from backend.db.database import Base, get_db
from backend.db.orm_models import (
    AuditLog, OptOut,
    Experiment,
    GatewayHealthRecord, ChannelBanditState,
    RecoveryActionRecord,
    RecoveryApproval,
    RecoveryCase,
)
from backend.experiments.analyzer import ExperimentAnalyzer
from backend.gateway_health.aggregator import GatewayHealthAggregator, bank_name
from backend.gateway_health.circuit_breaker import GatewayCircuitBreaker
from backend.gateway_health.downtime_monitor import DowntimeMonitor
from backend.integrations.normalizer import _classify_failure
from backend.models.enums import EventStatus
from backend.redis_client import create_redis_client, enqueue_recovery_case
from backend.webhooks.checkout_api import router as checkout_router
from backend.webhooks.razorpay_handler import router as razorpay_router
from data.generator import SyntheticDataGenerator


from backend.api.access import require_operator, operator, limit

connections = ConnectionManager()


class BatchSimulationRequest(BaseModel):
    count: int = Field(default=50, ge=1, le=50)


class OutageSimulationRequest(BaseModel):
    bank: str = Field(default="SBI", min_length=1, max_length=50)
    rail: str = Field(default="UPI", min_length=1, max_length=50)


async def supervise_worker():
    from backend.worker import worker_loop
    while True:
        try:
            await worker_loop()
        except Exception:
            await asyncio.sleep(10)


@asynccontextmanager
async def lifespan(app: FastAPI):
    database.init_engine()
    if database.engine is None or database.async_session_maker is None:
        raise RuntimeError("Database engine initialization failed")

    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    async with database.async_session_maker() as session:
        await _create_default_experiment(session)
        await session.commit()

    app.state.redis = None
    app.state.event_listener = None
    candidate = create_redis_client(
        get_settings().REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=2.0,
        socket_timeout=5.0,
    )
    app.state.redis = candidate
    app.state.event_listener = asyncio.create_task(relay_redis_events(candidate, connections))

    worker = asyncio.create_task(supervise_worker()) if get_settings().RUN_WORKER else None
    try:
        yield
    finally:
        if worker:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
        listener = app.state.event_listener
        if listener is not None:
            listener.cancel()
            with suppress(asyncio.CancelledError):
                await listener
        if app.state.redis is not None:
            await app.state.redis.aclose()
        if database.engine is not None:
            await database.engine.dispose()


app = FastAPI(title="RevenueGuard AI", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://revenueguard-ai-five.vercel.app", "http://localhost:3000", "http://127.0.0.1:3000"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(razorpay_router)
app.include_router(checkout_router)


@app.get("/api/health")
async def health() -> dict:
    heartbeat = None
    with suppress(Exception):
        heartbeat = await app.state.redis.get("worker:heartbeat")
    return {"status": "ok", "worker_heartbeat": heartbeat, "environment": get_settings().APP_ENV}


@app.get("/api/cases")
async def list_cases(
    status: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    experiment_arm: str | None = None,
    db: AsyncSession = Depends(get_db),
) -> dict:
    filters = []
    if status:
        filters.append(RecoveryCase.status == status)
    if experiment_arm:
        filters.append(RecoveryCase.experiment_arm == experiment_arm)

    total_query = select(func.count()).select_from(RecoveryCase).where(*filters)
    total = int((await db.scalar(total_query)) or 0)
    query = (
        select(RecoveryCase)
        .where(*filters)
        .order_by(RecoveryCase.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    cases = (await db.execute(query)).scalars().all()
    return {
        "items": [_case_summary(case) for case in cases],
        "page": page,
        "page_size": page_size,
        "total": total,
    }


@app.get("/api/cases/{case_id}")
async def get_case(case_id: str, privileged: bool = Depends(operator), db: AsyncSession = Depends(get_db)) -> dict:
    case = await _get_case_or_404(case_id, db)
    actions = (
        await db.execute(
            select(RecoveryActionRecord)
            .where(RecoveryActionRecord.case_id == case_id)
            .order_by(RecoveryActionRecord.created_at.asc())
        )
    ).scalars().all()
    audits = (
        await db.execute(
            select(AuditLog).where(AuditLog.case_id == case_id).order_by(AuditLog.created_at.asc())
        )
    ).scalars().all()
    approvals = (
        await db.execute(
            select(RecoveryApproval)
            .where(RecoveryApproval.case_id == case_id)
            .order_by(RecoveryApproval.requested_at.desc())
        )
    ).scalars().all()
    health = await _case_gateway_health(case_id, db)
    timeline = _timeline(case, actions, audits)
    detail = _case_detail(case)
    if not privileged:
        detail.update(customer=dict(name="Masked", email="***", phone="***"),
                      customer_id="***", merchant_id="***", external_payment_id="***",
                      external_order_id=None)
    return {
        "case": detail,
        "triage": {
            "recovery_probability": case.recovery_probability,
            "shap_reason_codes": case.shap_reason_codes or [],
        },
        "gateway_health": health,
        "actions": [_action_dict(action) if privileged else dict(_action_dict(action), input_state={}, output_result={}) for action in actions],
        "audit_trail": [_audit_dict(audit) if privileged else dict(_audit_dict(audit), input_summary="", output_summary="", reasoning="", guardrails_applied=[]) for audit in audits],
        "approvals": [dict(_approval_dict(approval), approved_by=None) for approval in approvals],
        "timeline": timeline,
    }


@app.get("/api/metrics")
async def metrics(db: AsyncSession = Depends(get_db)) -> dict:
    total_events = int((await db.scalar(select(func.count()).select_from(RecoveryCase))) or 0)
    real_count = await db.scalar(select(func.count()).select_from(RecoveryCase).filter_by(simulated=False))
    simulated_amount = await db.scalar(select(func.sum(RecoveryCase.recovered_amount_paise))
                                       .filter_by(simulated=True))
    outcomes = await db.scalar(select(func.count()).select_from(RecoveryCase)
                               .filter_by(simulated=False).where(RecoveryCase.status.in_(["timed_out", "recovered"])))
    revenue_at_risk_query = select(func.coalesce(func.sum(RecoveryCase.amount_paise), 0))
    revenue_at_risk = int((await db.scalar(revenue_at_risk_query)) or 0)
    revenue_recovered = int(
        (
            await db.scalar(
                select(func.coalesce(func.sum(RecoveryCase.recovered_amount_paise), 0)).filter_by(simulated=False)
            )
        )
        or 0
    )
    recovered_cases = int(
        (
            await db.scalar(
                select(func.count()).select_from(RecoveryCase).where(
                    RecoveryCase.status == EventStatus.RECOVERED.value, RecoveryCase.simulated.is_(False)
                )
            )
        )
        or 0
    )
    grouped = await db.execute(
        select(
            RecoveryCase.experiment_arm,
            func.count(),
            func.coalesce(
                func.sum(case((RecoveryCase.status == EventStatus.RECOVERED.value, 1), else_=0)),
                0,
            ),
        ).group_by(RecoveryCase.experiment_arm)
    )
    by_arm = {
        arm or "unassigned": {
            "total": int(total or 0),
            "recovered": int(recovered or 0),
            "recovery_rate": (int(recovered or 0) / int(total)) if total else 0.0,
        }
        for arm, total, recovered in grouped.all()
    }
    return {
        "channel_feedback": bool(await db.scalar(select(ChannelBanditState.id).limit(1))),
        "outcome_count": outcomes,
        "total_events": total_events,
        "revenue_at_risk_paise": revenue_at_risk,
        "revenue_recovered_paise": revenue_recovered,
        "simulated_recovered_paise": simulated_amount or 0,
        "recovery_rate": recovered_cases / real_count if real_count else 0.0,
        "by_experiment_arm": by_arm,
    }


@app.get("/api/gateway-health")
async def gateway_health() -> dict:
    redis_client = app.state.redis
    if redis_client is None:
        return {"items": [], "available": False}
    snapshots = []
    try:
        for simulated in (False, True):
            aggregator = GatewayHealthAggregator(redis_client, simulated=simulated)
            monitor = DowntimeMonitor(aggregator, GatewayCircuitBreaker(redis_client, simulated=simulated))
            for item in await aggregator.get_all_banks_health():
                snapshot = await monitor.get_unified_health(item["bank"], item["rail"], external=not simulated)
                snapshots.append(dict(snapshot.model_dump(mode="json"), simulated=simulated))
    except Exception:
        return {"items": [], "available": False}
    return {"items": snapshots, "available": True}


@app.get("/api/experiments/{experiment_id}/results")
async def experiment_results(experiment_id: str, db: AsyncSession = Depends(get_db)) -> dict:
    experiment = await db.scalar(
        select(Experiment).where(Experiment.experiment_id == experiment_id)
    )
    if experiment is None:
        raise HTTPException(status_code=404, detail="Experiment not found")

    counts = await db.execute(
        select(
            RecoveryCase.experiment_arm,
            func.count(),
            func.coalesce(
                func.sum(case((RecoveryCase.status == EventStatus.RECOVERED.value, 1), else_=0)),
                0,
            ),
        )
        .where(RecoveryCase.experiment_arm.in_(["control", "treatment"]))
        .group_by(RecoveryCase.experiment_arm)
    )
    grouped = {arm: (int(total or 0), int(recovered or 0)) for arm, total, recovered in counts}
    control_total, control_recovered = grouped.get("control", (0, 0))
    variant_total, variant_recovered = grouped.get("treatment", (0, 0))
    return ExperimentAnalyzer().analyze(
        experiment_id,
        control_recovered,
        control_total,
        variant_recovered,
        variant_total,
        get_settings().EXPERIMENT_VARIANT_PCT,
    )


@app.put("/api/opt-outs/{customer_id}", dependencies=[Depends(require_operator)])
async def opt_out(customer_id: str, db: AsyncSession = Depends(get_db)):
    await db.merge(OptOut(customer_id=customer_id))
    return {"opted_out": True}


@app.post("/api/approvals/{approval_id}/approve", dependencies=[Depends(require_operator)])
async def approve(
    approval_id: str, db: AsyncSession = Depends(get_db)
) -> dict:
    return await decide(approval_id, "APPROVED", db)


@app.post("/api/approvals/{approval_id}/reject", dependencies=[Depends(require_operator)])
async def reject(approval_id: str, db: AsyncSession = Depends(get_db)):
    return await decide(approval_id, "REJECTED", db)


async def decide(approval_id, status, db):
    now = datetime.now(timezone.utc)
    result = await db.execute(update(RecoveryApproval).where(
        RecoveryApproval.approval_id == approval_id, RecoveryApproval.status == "PENDING",
        RecoveryApproval.expires_at > now,
    ).values(status=status, approved_at=now, approved_by="operator", decision_channel="api")
        .returning(RecoveryApproval.case_id))
    cid = result.scalar_one_or_none()
    if cid is None:
        raise HTTPException(409, "No active request")
    changed = await db.execute(update(RecoveryCase).filter_by(case_id=cid, status="escalated")
                               .values(status="detected" if status == "APPROVED" else "stopped"))
    if not changed.rowcount:
        raise HTTPException(409, "Case no longer pending")
    db.add(AuditLog(case_id=cid, agent_name="operator", step="approval",
                    input_summary=approval_id, output_summary=status))
    await db.commit()
    queued = status == "APPROVED" and await enqueue_recovery_case(app.state.redis, cid)
    return {"approval_id": approval_id, "status": status, "queued": queued}


@app.post("/api/simulate/{case_id}/recovered", dependencies=[Depends(require_operator), Depends(limit)])
async def simulated_outcome(case_id: str, db: AsyncSession = Depends(get_db)):
    from backend.ml.channel_bandit import feedback
    row = await db.scalar(select(RecoveryCase).filter_by(case_id=case_id, simulated=True).with_for_update())
    if not row or row.status in {"escalated", "stopped", "recovered"}:
        raise HTTPException(409, "Requires an eligible simulated case")
    await feedback(db, row, True)
    row.recovered_amount_paise = row.amount_paise
    row.recovered_at = datetime.now(timezone.utc)
    row.status = "recovered"
    row.due_at = None
    db.add(AuditLog(case_id=case_id, agent_name="operator", step="simulated_recovery"))
    return {"simulated": True, "status": row.status}


@app.post("/api/simulate/batch", dependencies=[Depends(limit)])
async def simulate_batch(
    body: BatchSimulationRequest, db: AsyncSession = Depends(get_db)
) -> dict:
    events = SyntheticDataGenerator(seed=uuid4().int, num_events=body.count).generate_batch()
    case_ids = []
    for event in events:
        case_id = f"REC-SIM-{uuid4().hex[:12].upper()}"
        customer_data = dict(event["customer"])
        customer_data["_revenueguard_context"] = {
            "metadata": event.get("metadata", {}),
            "error_description": event.get("error_description", ""),
        }
        category = _classify_failure(event["error_source"], event["error_reason"])
        db.add(
            RecoveryCase(
                case_id=case_id,
                simulated=True,
                event_type=str(getattr(event["event_type"], "value", event["event_type"])),
                status=EventStatus.DETECTED.value,
                external_payment_id=event["razorpay_payment_id"],
                external_order_id=event.get("razorpay_order_id"),
                amount_paise=int(event["amount_paise"]),
                currency=event.get("currency", "INR"),
                failure_category=category.value,
                failure_source=event["error_source"],
                failure_reason=event["error_reason"],
                error_code=event["error_code"],
                customer_id=event["customer"]["customer_id"],
                customer_data=customer_data,
                merchant_id=event["merchant_id"],
            )
        )
        case_ids.append(case_id)
    await db.commit()

    queued = 0
    for case_id in case_ids:
        if await enqueue_recovery_case(app.state.redis, case_id):
            queued += 1
        await _emit({"type": "case_created", "case_id": case_id})
    return {"created": len(case_ids), "queued": queued, "case_ids": case_ids}


@app.post("/api/simulate/outage", dependencies=[Depends(require_operator)])
async def simulate_outage(body: OutageSimulationRequest) -> dict:
    redis_client = app.state.redis
    if redis_client is None:
        raise HTTPException(status_code=503, detail="Redis is required to simulate an outage")
    bank = bank_name(body.bank)
    rail = body.rail.strip().lower()
    aggregator = GatewayHealthAggregator(redis_client, simulated=True)
    for _ in range(60):
        await aggregator.record_outcome(bank, rail, "technical_decline")
    monitor = DowntimeMonitor(aggregator, GatewayCircuitBreaker(redis_client, simulated=True))
    snapshot = await monitor.get_unified_health(bank, rail, external=False)
    event = {"type": "gateway_outage", "gateway_health": dict(snapshot.model_dump(mode="json"), simulated=True)}
    await _emit(event)
    return event


@app.websocket("/ws/events")
async def websocket_events(websocket: WebSocket) -> None:
    await connections.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        connections.disconnect(websocket)


async def _create_default_experiment(db: AsyncSession) -> None:
    existing = await db.scalar(
        select(Experiment).where(Experiment.experiment_id == "recovery_agent_v1")
    )
    if existing is None:
        db.add(
            Experiment(
                experiment_id="recovery_agent_v1",
                name="Recovery Agent v1",
                variant_split_pct=get_settings().EXPERIMENT_VARIANT_PCT,
            )
        )


async def _get_case_or_404(case_id: str, db: AsyncSession) -> RecoveryCase:
    case = await db.scalar(select(RecoveryCase).where(RecoveryCase.case_id == case_id))
    if case is None:
        raise HTTPException(status_code=404, detail="Recovery case not found")
    return case


async def _get_approval_or_404(approval_id: str, db: AsyncSession) -> RecoveryApproval:
    approval = await db.scalar(
        select(RecoveryApproval).where(RecoveryApproval.approval_id == approval_id)
    )
    if approval is None:
        raise HTTPException(status_code=404, detail="Approval not found")
    return approval


async def _emit(event: dict) -> None:
    if not await publish_event(app.state.redis, event):
        await connections.broadcast(event)


async def _case_gateway_health(case_id: str, db: AsyncSession) -> dict | None:
    return await db.scalar(select(GatewayHealthRecord.snapshot_data)
                           .filter_by(case_id=case_id)
                           .order_by(GatewayHealthRecord.created_at.desc()).limit(1))


def _case_summary(case: RecoveryCase) -> dict:
    return {
        "case_id": case.case_id,
        "simulated": case.simulated or case.case_id.startswith("REC-SIM-"),
        "status": case.status,
        "event_type": case.event_type,
        "amount_paise": case.amount_paise,
        "currency": case.currency,
        "failure_category": case.failure_category,
        "recovery_probability": case.recovery_probability,
        "experiment_arm": case.experiment_arm,
        "created_at": _iso(case.created_at),
    }


def _case_detail(case: RecoveryCase) -> dict:
    detail = _case_summary(case)
    detail.update(
        {
            "external_payment_id": case.external_payment_id,
            "external_order_id": case.external_order_id,
            "failure_source": case.failure_source,
            "failure_reason": case.failure_reason,
            "error_code": case.error_code,
            "customer_id": case.customer_id,
            "customer": _public_customer(case.customer_data),
            "merchant_id": case.merchant_id,
            "shap_reason_codes": case.shap_reason_codes or [],
            "gateway_health_state": case.gateway_health_state,
            "retry_count": case.retry_count,
            "last_retry_at": _iso(case.last_retry_at),
            "recovered_at": _iso(case.recovered_at),
            "recovered_amount_paise": case.recovered_amount_paise,
            "updated_at": _iso(case.updated_at),
        }
    )
    return detail


def _action_dict(action: RecoveryActionRecord) -> dict:
    return {
        "id": action.id,
        "action_type": action.action_type,
        "channel": action.channel,
        "status": action.status,
        "input_state": action.input_state,
        "output_result": action.output_result,
        "cost_paise": action.cost_paise,
        "created_at": _iso(action.created_at),
    }


def _audit_dict(audit: AuditLog) -> dict:
    return {
        "id": audit.id,
        "action_id": audit.action_id,
        "agent_name": audit.agent_name,
        "step": audit.step,
        "input_summary": audit.input_summary,
        "output_summary": audit.output_summary,
        "reasoning": audit.reasoning,
        "guardrails_applied": audit.guardrails_applied,
        "duration_ms": audit.duration_ms,
        "created_at": _iso(audit.created_at),
    }


def _approval_dict(approval: RecoveryApproval) -> dict:
    return {
        "requested_action": approval.requested_action,
        "approval_id": approval.approval_id,
        "status": approval.status,
        "approved_by": approval.approved_by,
        "requested_at": _iso(approval.requested_at),
        "expires_at": _iso(approval.expires_at),
        "approved_at": _iso(approval.approved_at),
    }


def _timeline(case: RecoveryCase, actions: list, audits: list) -> list[dict]:
    timeline = [{"type": "case_created", "at": _iso(case.created_at)}]
    timeline.extend(
        {"type": "action", "action_type": action.action_type, "at": _iso(action.created_at)}
        for action in actions
    )
    timeline.extend(
        {"type": "audit", "step": audit.step, "at": _iso(audit.created_at)} for audit in audits
    )
    return sorted(timeline, key=lambda item: item["at"] or "")


def _public_customer(customer: dict) -> dict:
    return {key: value for key, value in customer.items() if key != "_revenueguard_context"}


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _is_expired(value: datetime) -> bool:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value < datetime.now(timezone.utc)


static_dir = Path("static")
if static_dir.exists():
    app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")
