"""Opt-in, standalone smoke test against disposable loopback containers only."""
import asyncio
import hashlib
import hmac
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch
from uuid import uuid4

import asyncpg
import httpx
from sqlalchemy import select

from backend.config import get_settings


async def run(upgrade):
    import redis.asyncio as redis

    name = "rg_" + uuid4().hex
    pg = dict(host="127.0.0.1", port=55182, user="postgres", ssl=False)
    admin = await asyncpg.connect(**pg, database="rg_test")
    try:
        await admin.execute("CREATE DATABASE " + name)
    finally:
        await admin.close()
    if upgrade:
        conn = await asyncpg.connect(**pg, database=name)
        try:
            await conn.execute(Path("backend/db/schema.sql").read_text())
            old_id = await conn.fetchval("""
                INSERT INTO recovery_cases (created_at,case_id,event_type,status,external_payment_id,
                    amount_paise,failure_category,failure_source,customer_id,customer_data,merchant_id)
                VALUES ('2026-09-04 18:30:00+05:30','REC-SIM-old','payment.failed','stopped','old',100,'technical',
                        'bank','prior','{}','merchant') RETURNING id
            """)
            await conn.execute("""
                WITH prior AS (
                    INSERT INTO recovery_actions (case_id,action_type,idempotency_key)
                    VALUES ('REC-SIM-old','stop','prior') RETURNING id
                )
                INSERT INTO audit_logs (case_id,action_id,agent_name,step)
                SELECT 'REC-SIM-old',id,'test','prior' FROM prior
            """)
            for _ in range(2):
                await conn.execute(Path("docs/upgrade.sql").read_text())
            assert await conn.fetchval("""
                SELECT c.id FROM recovery_cases c JOIN recovery_actions a USING (case_id)
                JOIN audit_logs l ON l.action_id=a.id WHERE c.simulated
            """) == str(old_id)
            assert await conn.fetchval("SELECT created_at::text FROM recovery_cases") == "2026-09-04 13:00:00"
        finally:
            await conn.close()

    async with redis.Redis(host="127.0.0.1", port=16382) as client:
        for index in range(1, 16):
            await client.execute_command("SELECT", index)
            if not await client.dbsize():
                break
        else:
            raise RuntimeError("Start a fresh disposable Redis instance")
    settings = get_settings()
    settings.DATABASE_URL = f"postgresql://postgres@127.0.0.1:55182/{name}"
    settings.REDIS_URL = f"redis://127.0.0.1:16382/{index}"
    settings.HIGH_VALUE_THRESHOLD = 5_000_000
    settings.RUN_WORKER = False
    settings.EXPERIMENT_VARIANT_PCT = 0
    settings.QUIET_HOURS_START = settings.QUIET_HOURS_END = 0
    settings.RAZORPAY_KEY_ID = settings.RAZORPAY_KEY_SECRET = ""
    settings.GROQ_API_KEY = settings.OPENROUTER_API_KEY = ""
    settings.N8N_APPROVAL_WEBHOOK_URL = ""
    settings.RAZORPAY_WEBHOOK_SECRET = settings.OPERATOR_TOKEN = uuid4().hex
    os.environ["LANGCHAIN_TRACING_V2"] = os.environ["LANGSMITH_TRACING"] = "false"
    from backend.api import main
    from backend import worker
    from backend.db import database
    from backend.db.orm_models import RecoveryCase, RecoveryApproval, RecoveryActionRecord

    async def wait_for_status(expected):
        async with asyncio.timeout(25):
            while True:
                if task.done():
                    await task
                async with database.async_session_maker() as db:
                    row = (await db.scalars(select(RecoveryCase).filter_by(case_id=cid))).one()
                    if row.status == expected:
                        return row
                    assert row.status in {"detected", "triaging"}, row.status
                await asyncio.sleep(.1)

    async def send(event):
        payment = dict(id="pay_a" if event == "payment.failed" else "pay_b",
                       order_id="order_a", amount=7500000, currency="INR",
                       method="upi", bank="SBIN", customer_id="c1", notes=[])
        raw = json.dumps(dict(event=event, payload=dict(payment=dict(entity=payment)))).encode()
        sig = hmac.new(settings.RAZORPAY_WEBHOOK_SECRET.encode(), raw, hashlib.sha256).hexdigest()
        response = await api.post("/webhooks/razorpay", content=raw,
                                  headers={"X-Razorpay-Signature": sig})
        assert response.status_code == 200, response.status_code
        return response.json()

    async with main.lifespan(main.app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://test"
    ) as api:
        queue = main.app.state.redis
        await send("payment.failed")
        assert (await send("payment.failed"))["status"] == "duplicate"
        assert await queue.llen("recovery_queue") == 1
        # Simulate a worker killed after BLMOVE and before obtaining the lease.
        cid = await queue.blmove("recovery_queue", "processing", 1, "RIGHT", "LEFT")
        assert cid
        task = asyncio.create_task(worker.worker_loop())
        try:
            row = await wait_for_status("escalated")
            assert row.case_id == cid and row.gateway_health_state == "closed"
            assert (await api.get("/api/health")).json()["worker_heartbeat"]
            async with database.async_session_maker() as db:
                approval = (await db.scalars(select(RecoveryApproval))).one()
                assert approval.status == "PENDING" and approval.proposal
            headers = {"X-Operator-Token": settings.OPERATOR_TOKEN}
            url = f"/api/approvals/{approval.approval_id}/approve"
            decisions = await asyncio.gather(*(api.post(url, headers=headers) for _ in range(2)))
            assert sorted(r.status_code for r in decisions) == [200, 409]
            assert next(r for r in decisions if r.status_code == 200).json()["queued"]
            await wait_for_status("executing")
            async with database.async_session_maker() as db:
                assert (await db.scalars(select(RecoveryApproval))).one().status == "CONSUMED"
                actions = select(RecoveryActionRecord).filter_by(case_id=cid)
                assert (await db.scalars(actions)).one().status == "scheduled"
            await send("payment.captured")
            await send("order.paid")
            await wait_for_status("recovered")
            trace = (await api.get("/api/orders/order_a/trace")).json()
            assert trace["verified"] and trace["caseId"] == cid and trace["duplicates"] == 1
            assert (await api.get("/api/metrics")).json()["revenue_recovered_paise"] == 7500000
            outage = await api.post("/api/simulate/outage", headers=headers, json={})
            assert outage.json()["gateway_health"]["state"] == "open"
            from backend.agents.health_node import enrich_with_health
            for simulated, expected in ((False, "closed"), (True, "open")):
                result = await enrich_with_health({"case_data": {
                    "bank_name": "SBI", "payment_method": "upi", "simulated": simulated}})
                assert result["gateway_health"]["state"] == expected, (simulated, result)
            items = (await api.get("/api/gateway-health")).json()["items"]
            assert {(s["simulated"], s["state"]) for s in items} == {
                (True, "open"), (False, "closed")}
            for key in ("processing", "recovery_queue", "dead"):
                assert await queue.llen(key) == 0
            from backend.gateway_health.aggregator import GatewayHealthAggregator
            from backend.gateway_health.circuit_breaker import GatewayCircuitBreaker
            agg = GatewayHealthAggregator(queue)
            breaker = GatewayCircuitBreaker(queue, cooldown_seconds=1, min_samples=3)
            args = ("HDFC", "upi")
            for _ in range(5):
                await agg.record_outcome(*args, "timeout")
            stats = await agg.get_stats(*args)
            assert (await breaker.evaluate(*args, stats)).value == "open"
            await asyncio.sleep(1.1)
            assert (await breaker.evaluate(*args, stats)).value == "half_open"
            for _ in range(2):
                await breaker.record_probe_result(*args, True)
            for _ in range(2):
                assert (await breaker.evaluate(*args, stats)).value == "closed"
            for _ in range(5):
                await agg.record_outcome(*args, "timeout")
            assert (await breaker.evaluate(*args, await agg.get_stats(*args))).value == "open"
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        # Stage another delivery abandoned after the lease was acquired.
        batch = await api.post("/api/simulate/batch", json={"count": 1})
        cid = batch.json()["case_ids"][0]
        assert await queue.blmove("recovery_queue", "processing", 1, "RIGHT", "LEFT") == cid
        await queue.set("lease:" + cid, "former-worker", ex=60)
        await worker.rescue(queue)
        assert await queue.llen("processing") == 1
        await queue.pexpire("lease:" + cid, 1)
        await asyncio.sleep(.05)
        await queue.lpush("recovery_queue", "missing-case")
        previous = await queue.get("worker:heartbeat")

    settings.RUN_WORKER = True
    settings.EXPERIMENT_VARIANT_PCT = 100
    async with main.lifespan(main.app):
        queue = main.app.state.redis
        async with asyncio.timeout(25):
            while not await queue.llen("dead"):
                await asyncio.sleep(.1)
        assert await queue.get("worker:heartbeat") != previous
        assert await queue.lrange("dead", 0, -1) == ["missing-case"]
        assert await queue.get("tries:missing-case") == "3"
        assert not await queue.llen("processing") and not await queue.llen("recovery_queue")
        async with database.async_session_maker() as db:
            row = (await db.scalars(select(RecoveryCase).filter_by(case_id=cid))).one()
            assert row.simulated and row.experiment_arm == "treatment"
            assert row.recovery_probability is not None and row.shap_reason_codes
    print("PASS", "upgrade" if upgrade else "fresh")


if __name__ == "__main__":
    with patch("backend.integrations.razorpay_client.fetch_downtimes", return_value=[]), \
         patch("backend.integrations.razorpay_client.create_payment_link", side_effect=AssertionError) as link:
        asyncio.run(run("--upgrade" in sys.argv))
        link.assert_not_called()
