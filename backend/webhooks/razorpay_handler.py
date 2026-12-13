from backend.ml.channel_bandit import feedback
from backend.gateway_health.aggregator import GatewayHealthAggregator, bank_name
from backend.gateway_health.circuit_breaker import GatewayCircuitBreaker
from backend.history import refresh_history
import json
import logging
import hashlib
from datetime import datetime, timezone
from backend.db.orm_models import RecoveryCredit
from sqlalchemy.exc import IntegrityError

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import get_settings
from backend.db.database import get_db
from backend.db.orm_models import RecoveryCase, WebhookEvent
from backend.models.enums import EventStatus
from backend.redis_client import create_redis_client, enqueue_recovery_case
from backend.integrations.normalizer import normalize_razorpay_event
from backend.integrations.razorpay_client import verify_webhook_signature

logger = logging.getLogger(__name__)
router = APIRouter()


@router.post("/webhooks/razorpay")
async def handle_razorpay_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Receive Razorpay webhooks. MUST respond within 5 seconds.
    
    Flow:
    1. Read raw body (before JSON parsing to preserve signature)
    2. Verify HMAC-SHA256 signature
    3. Deduplicate via x-razorpay-event-id
    4. Persist event
    5. Enqueue for background processing
    6. Return 200
    """
    settings = get_settings()

    # 1. Read raw body BEFORE any JSON parsing
    raw_body = await request.body()
    if not settings.RAZORPAY_WEBHOOK_SECRET:
        return JSONResponse(status_code=503, content={"ok": False})
    try:
        raw_body_str = raw_body.decode("utf-8")
    except UnicodeDecodeError:
        return JSONResponse(status_code=400, content={"ok": False})

    # 2. Verify signature when webhook verification is configured.
    signature = request.headers.get("X-Razorpay-Signature", "")
    if settings.RAZORPAY_WEBHOOK_SECRET and signature:
        try:
            verify_webhook_signature(raw_body_str, signature)
        except Exception:
            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": "Invalid signature"},
            )
    elif settings.RAZORPAY_WEBHOOK_SECRET:
        return JSONResponse(
            status_code=400,
            content={"ok": False, "error": "Missing signature"},
        )

    # 3. Parse event
    try:
        event = json.loads(raw_body_str)
    except json.JSONDecodeError:
        return JSONResponse(status_code=400, content={"ok": False, "error": "Invalid JSON"})

    # 4. Idempotency check via event ID
    if not isinstance(event, dict):
        return JSONResponse(status_code=400, content={"ok": False})
    razorpay_event_id = request.headers.get("x-razorpay-event-id") or hashlib.sha256(raw_body).hexdigest()

    # 5. Persist webhook event
    event_type = event.get("event", "unknown")
    try:
        payment_entity = event["payload"]["payment"]["entity"]
        if not isinstance(payment_entity, dict):
            payment_entity = {}
    except (KeyError, TypeError):
        payment_entity = {}

    payload = event.get("payload") or {}
    order = ((payload.get("order") or {}).get("entity") or {}) if isinstance(payload, dict) else {}
    link = ((payload.get("payment_link") or {}).get("entity") or {}) if isinstance(payload, dict) else {}
    order_id = payment_entity.get("order_id") or order.get("id")
    webhook_record = WebhookEvent(
        razorpay_event_id=razorpay_event_id,
        event_type=event_type,
        payment_id=str(payment_entity.get("id") or "")[:255] or None,
        order_id=str(order_id or "")[:255] or None,
        raw_payload=event,
        signature_valid=True,
    )
    db.add(webhook_record)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        previous = await db.scalar(select(WebhookEvent).filter_by(razorpay_event_id=razorpay_event_id))
        if previous is None:
            raise
        previous.duplicate_count = WebhookEvent.duplicate_count + 1
        return {"ok": True, "status": "duplicate"}

    if event_type in {"payment.captured", "order.paid", "payment_link.paid"}:
        notes = link.get("notes") or payment_entity.get("notes") or order.get("notes")
        cid = notes.get("case_id") if isinstance(notes, dict) else None
        entity = link or order or payment_entity
        amount = entity.get("amount_paid") or entity.get("amount")
        if order_id or cid:
            match = RecoveryCase.case_id == cid if cid else RecoveryCase.external_order_id == order_id
            case = await db.scalar(select(RecoveryCase).where(
                match, RecoveryCase.simulated.is_(False), RecoveryCase.amount_paise == amount,
                RecoveryCase.currency == entity.get("currency", "INR")
            ).order_by(RecoveryCase.created_at.desc()).limit(1).with_for_update())
            if case and case.status != "recovered":
                ref = case.external_order_id or payment_entity.get("id") or case.case_id
                try:
                    async with db.begin_nested():
                        db.add(RecoveryCredit(reference=ref, case_id=case.case_id))
                        await db.flush()
                        if case.status == "executing":
                            await feedback(db, case, True)
                        case.status = "recovered"
                        case.recovered_amount_paise = amount
                        case.recovered_at = datetime.now(timezone.utc)
                        case.due_at = None
                        webhook_record.case_id = case.case_id
                except IntegrityError:
                    if not await db.get(RecoveryCredit, ref):
                        raise

    # 6. If payment.failed, create recovery case and enqueue
    if event_type == "payment.failed":
        try:
            normalized = normalize_razorpay_event(event)
            if not 0 < normalized.amount_paise <= 2_147_483_647 or any(
                len(field or "") > limit for field, limit in [
                    (normalized.customer.customer_id, 100), (normalized.error_code, 100),
                    (normalized.reason, 255), (normalized.currency, 10), (normalized.merchant_id, 100),
                    (normalized.external_order_id, 255), (normalized.external_payment_id, 255),
                    (normalized.metadata["payment_method"], 50), (normalized.metadata["bank_name"], 50)]
            ):
                raise ValueError("Payment outside storage bounds")
        except (AttributeError, TypeError, ValueError, KeyError):
            webhook_record.event_type = "payment.failed.review"
            await db.commit()
            return {"ok": True, "status": "review"}

        customer_data = normalized.customer.model_dump(mode="json")
        customer_data["_revenueguard_context"] = {
            "metadata": normalized.metadata,
            "error_description": normalized.error_description,
        }
        case = RecoveryCase(
            case_id=normalized.case_id,
            event_type=normalized.event_type.value,
            status=EventStatus.DETECTED.value,
            external_payment_id=normalized.external_payment_id,
            external_order_id=normalized.external_order_id,
            amount_paise=normalized.amount_paise,
            currency=normalized.currency,
            failure_category=normalized.category.value,
            failure_source=normalized.source.value,
            failure_reason=normalized.reason,
            error_code=normalized.error_code,
            customer_id=normalized.customer.customer_id,
            customer_data=customer_data,
            merchant_id=normalized.merchant_id,
        )
        await refresh_history(db, case)
        webhook_record.case_id = case.case_id
        db.add(case)
        await db.commit()
        await telemetry(request, payment_entity, event_type)

        # Enqueue to Redis for background processing
        redis_client = None
        try:
            redis_client = create_redis_client(
                settings.REDIS_URL,
                socket_connect_timeout=2.0,
                socket_timeout=5.0,
            )
            if not await enqueue_recovery_case(redis_client, normalized.case_id):
                logger.warning("Redis enqueue failed after retries for %s", normalized.case_id)
        except Exception:
            logger.warning("Queue unavailable")
        finally:
            if redis_client is not None:
                await redis_client.aclose()

    else:
        await db.commit()
        await telemetry(request, payment_entity, event_type)
    return {"ok": True}


@router.get("/api/orders/{order_id}/trace")
async def trace(order_id: str, db: AsyncSession = Depends(get_db)):
    # A later order.paid may have no case link if payment.captured already
    # credited the recovery. Keep the trace scoped to the whole order.
    events = WebhookEvent.order_id == order_id
    received, verified, duplicates = (await db.execute(select(
        func.count(), func.count().filter(WebhookEvent.signature_valid.is_(True)),
        func.sum(WebhookEvent.duplicate_count),
    ).select_from(WebhookEvent).where(events))).one()
    case = await db.scalar(select(RecoveryCase).join(
        WebhookEvent, WebhookEvent.case_id == RecoveryCase.case_id
    ).where(events, WebhookEvent.signature_valid.is_(True))
     .order_by(WebhookEvent.received_at.desc(), WebhookEvent.id.desc()).limit(1))
    return dict(received=bool(received), verified=bool(verified),
                duplicates=duplicates or 0,
                caseId=case.case_id if case else None,
                recoveryStarted=bool(case and case.status != "detected"))


async def telemetry(request, payment, event_type):
    redis = getattr(request.app.state, "redis", None)
    if redis is None or not payment.get("method") or event_type not in {
        "payment.failed", "payment.captured", "order.paid", "payment_link.paid"
    }:
        return
    bank = bank_name(payment.get("bank"))
    rail = payment["method"].lower()
    success = event_type != "payment.failed"
    reason = payment.get("error_reason") or ""
    outcome = "success"
    if not success:
        from backend.integrations.normalizer import _classify_failure
        category = _classify_failure(payment.get("error_source"), reason)
        outcome = "technical_decline" if category.value == "systemic" else "business_decline"
        if "timeout" in reason:
            outcome = "timeout"
    try:
        if success and not await redis.set("gw:paid:" + payment["id"], "1", nx=True, ex=86400):
            return
        agg = GatewayHealthAggregator(redis)
        await agg.record_outcome(bank, rail, outcome)
        breaker = GatewayCircuitBreaker(redis)
        await breaker.record_probe_result(bank, rail, success)
        await breaker.evaluate(bank, rail, await agg.get_stats(bank, rail))
    except Exception:
        logger.warning("Gateway telemetry unavailable")
