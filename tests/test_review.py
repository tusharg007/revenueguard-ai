"""Isolated regressions for the December review."""
import asyncio
import hashlib
import hmac
import json
import random
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from backend.api import main
from backend.config import get_settings
from backend.db import database
from backend.db.orm_models import RecoveryCase, RecoveryApproval, WebhookEvent
from backend.worker import process_case


class Review(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(database.Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        patches = [
            patch.object(database, "async_session_maker", sessions),
            patch.object(main.app.state, "redis", AsyncMock(), create=True),
            patch("backend.webhooks.razorpay_handler.create_redis_client", return_value=AsyncMock()),
            patch.object(get_settings(), "RAZORPAY_WEBHOOK_SECRET", "fixture"),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.db = sessions()
        self.addAsyncCleanup(self.db.close)
        self.api = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")
        self.addAsyncCleanup(self.api.aclose)

    async def send(self, event="payment.failed", **values):
        payment = dict(id="pay_a", order_id="order_a", amount=7500000, currency="INR",
                       method="upi", bank="SBIN", customer_id="c1")
        payment.update(values)
        raw = json.dumps(dict(event=event, payload=dict(payment=dict(entity=payment)))).encode()
        signature = hmac.new(b"fixture", raw, hashlib.sha256).hexdigest()
        return await self.api.post("/webhooks/razorpay", content=raw,
                                   headers={"X-Razorpay-Signature": signature})

    async def case(self):
        return await self.db.scalar(select(RecoveryCase).execution_options(populate_existing=True))

    async def test_01_provider(self):
        # Reduced fixtures from https://razorpay.com/docs/webhooks/payments/
        for method, bank, source in [("netbanking", "HDFC", "bank"), ("card", None, None),
                                     ("wallet", None, "issuer"), ("upi", None, "issuer")]:
            response = await self.send(id=method, method=method, bank=bank, notes=[], email=None,
                                       contact=None, error_source=source, error_step=None,
                                       error_reason="payment_failed" if source else None)
            self.assertEqual(response.status_code, 200)
            row = await self.db.scalar(select(RecoveryCase).filter_by(external_payment_id=method))
            self.assertIsNone(row.customer_data["email"])
            if source:
                self.assertEqual(row.failure_source.lower(), "bank")
        self.assertEqual((await self.send(amount="bad")).json()["status"], "review")

    async def test_02_auth(self):
        for path in ["approvals/a/approve", "approvals/a/reject", "simulate/outage"]:
            self.assertEqual((await self.api.post("/api/"+path, json={"approved_by":"x"})).status_code, 401)
        await self.send(email="person@example.com")
        response = await self.api.get("/api/cases/"+(await self.case()).case_id)
        self.assertNotIn("person@", response.text)
        with patch("backend.webhooks.checkout_api.create_order") as create:
            await self.api.get("/api/razorpay/status")
            create.assert_not_called()

    async def test_03_isolation(self):
        from backend.agents.execution_node import _execute, ActionType
        with patch("backend.integrations.razorpay_client.create_payment_link") as create:
            await _execute(ActionType.PAYMENT_LINK, {"simulated": True}, {}, None)
            create.assert_not_called()

    async def test_04_history(self):
        await self.send()
        row = await self.case()
        row.retry_count = 3
        await self.db.commit()
        await self.send(id="pay_b")
        second = await self.db.scalar(select(RecoveryCase).filter_by(external_payment_id="pay_b"))
        self.assertEqual(second.retry_count, 3)
        with patch.object(get_settings(), "OPERATOR_TOKEN", "operator"):
            r = await self.api.put("/api/opt-outs/c1", headers={"X-Operator-Token":"operator"})
            self.assertEqual(r.status_code, 200)
        await self.send(id="pay_c")
        third = await self.db.scalar(select(RecoveryCase).filter_by(external_payment_id="pay_c"))
        self.assertTrue(third.customer_data["opted_out"])

    async def test_05_signature(self):
        with patch.object(get_settings(), "RAZORPAY_WEBHOOK_SECRET", ""):
            self.assertGreaterEqual((await self.api.post("/webhooks/razorpay", json={})).status_code, 400)
        await self.send()
        self.assertEqual((await self.send()).json()["status"], "duplicate")

    async def test_16_trace(self):
        await self.send()
        await self.send()
        for order, expected in [("order_a",True), ("order_b",False)]:
            trace = (await self.api.get("/api/orders/"+order+"/trace")).json()
            self.assertEqual(trace["verified"], expected)
            self.assertEqual(trace["duplicates"], int(expected))

    async def test_07_approval(self):
        await self.send(email="test@example.com", contact="FAKE")
        row = await self.case()
        now = datetime.now(timezone.utc)
        with patch.object(get_settings(), "OPERATOR_TOKEN", "operator", create=True):
            for i, decision in enumerate(["reject", "approve"]):
                await self.db.refresh(row)
                row.status = "escalated"
                self.db.add(RecoveryApproval(case_id=row.case_id, approval_id=str(i), payment_id="p",
                    amount_paise=row.amount_paise, requested_action="payment_link",
                    proposal={"action_type":"payment_link"}, agent_recommendation="", expires_at=now+timedelta(hours=2)))
                await self.db.commit()
                for verb, expected in [(decision, 200), ("approve", 409)]:
                    r = await self.api.post(f"/api/approvals/{i}/{verb}", json={"approved_by":"x"},
                        headers={"X-Operator-Token":"operator"})
                    self.assertEqual(r.status_code, expected)
        with (patch("backend.worker.enrich_with_health", AsyncMock(return_value={"gateway_health":{"state":"closed"}})),
              patch.object(get_settings(), "QUIET_HOURS_START", 0),
              patch.object(get_settings(), "QUIET_HOURS_END", 0),
              patch("backend.integrations.razorpay_client.create_payment_link", return_value={}) as link):
            await process_case(row.case_id)
            await process_case(row.case_id)
            link.assert_called_once()
            self.assertEqual(link.call_args.args[0], 7500000)

    async def test_06_recovery(self):
        await self.send()
        await self.send("payment.captured", id="pay_b")
        await self.send("order.paid", id="pay_b")
        self.assertEqual((await self.case()).status.lower(), "recovered")
        self.assertEqual((await self.api.get("/api/metrics")).json()["revenue_recovered_paise"], 7500000)

    async def test_order_trace_survives_followup_events(self):
        await self.send(notes=[])
        await self.send(notes=[])
        original = await self.case()
        await self.send("payment.captured", id="pay_b")
        await self.send("order.paid", id="pay_b")
        trace = (await self.api.get("/api/orders/order_a/trace")).json()
        self.assertEqual(trace["caseId"], original.case_id)
        self.assertEqual(trace["duplicates"], 1)
        self.assertTrue(trace["verified"])
        self.assertIsNone((await self.api.get("/api/orders/other/trace")).json()["caseId"])

    async def test_08_terminal(self):
        await self.send()
        row = await self.case()
        row.status = "recovered"
        await self.db.commit()
        with patch("backend.worker._get_graph") as graph:
            graph.return_value.ainvoke = AsyncMock(return_value={})
            await process_case(row.case_id)
            graph.assert_not_called()

    async def test_09_health(self):
        main.app.state.redis.get.return_value = None
        self.assertIn("worker_heartbeat", await main.health())

    async def test_10_rail(self):
        from backend.gateway_health.aggregator import GatewayHealthAggregator
        redis = AsyncMock()
        redis.smembers.return_value = {"SBI:upi"}
        redis.zcard.side_effect = [0,60,0,0]
        agg = GatewayHealthAggregator(redis)
        await agg.record_outcome("SBIN", "UPI", "technical_decline")
        redis.sadd.assert_awaited()
        self.assertEqual((await agg.get_all_banks_health())[0]["technical_failure_rate"], 1)

    async def test_11_consent(self):
        from backend.agents.channel_node import _eligible_channels
        self.assertEqual(_eligible_channels({"phone":"test"}), ["sms"])

    async def test_12_timeout(self):
        from backend.agents.diagnosis_node import agent_diagnose
        with patch("backend.agents.diagnosis_node.get_llm") as model:
            model.return_value.ainvoke = AsyncMock(side_effect=TimeoutError)
            result = await agent_diagnose({"case_data":{}})
            self.assertTrue(result["diagnosis"]["fallback"])
            self.assertEqual(model.return_value.ainvoke.await_count, 2)

    async def test_13_features(self):
        from backend.ml.feature_engineering import fit_label_encoders, extract_features
        fit_label_encoders([{}])
        features = extract_features({"timestamp":"2026-01-01T05:00:00Z"})
        self.assertNotEqual(features["failure_source"], 4)
        self.assertNotEqual(features["payment_method"], 3)
        self.assertEqual(features["hour_of_day"], 10)
        self.assertNotIn("gateway_health_score", features)

    async def test_14_graph(self):
        from evals.batch_runner import paired
        from data.split_check import load_eval_batch
        result = await paired(load_eval_batch()[:2])
        self.assertEqual(len(result), 2)
        for row in result:
            for arm in ("control", "treatment"):
                self.assertIn("policy_check", row[arm]["steps"])

    async def test_15_rng(self):
        from data.generator import SyntheticDataGenerator
        state = random.getstate()
        SyntheticDataGenerator(num_events=2).generate_batch()
        self.assertTrue(random.getstate() == state)
        from backend.experiments.analyzer import ExperimentAnalyzer
        self.assertEqual(ExperimentAnalyzer().analyze("a",1,10,2,10,50)["srm"]["p_value"], 1)

    async def test_17_empty(self):
        self.assertEqual((await main.metrics(self.db))["outcome_count"], 0)

    async def test_18_join(self):
        manager = main.ConnectionManager()
        async def join(event):
            manager.connections.add(AsyncMock())
        first = AsyncMock()
        first.send_json.side_effect = join
        manager.connections.add(first)
        await manager.broadcast({})

    async def test_cooldown(self):
        from backend.guardrails.policy_engine import policy_check_node
        result = await policy_check_node(dict(case_data=dict(amount_paise=12000,
            last_retry_at=datetime.now(timezone.utc)), strategy={"action_type":"smart_retry"}))
        self.assertEqual(result["strategy"]["action_type"], "defer")
        self.assertGreaterEqual(result["strategy"]["retry_delay_seconds"], 86399)

    async def test_simulated_batch(self):
        from backend.worker import sweep
        main.app.state.redis.incr.return_value = 1
        with (patch.object(get_settings(), "EXPERIMENT_VARIANT_PCT", 100),
              patch("backend.agents.health_node._get_monitor") as monitor,
              patch("backend.agents.diagnosis_node.get_llm") as model,
              patch("backend.integrations.razorpay_client.create_payment_link") as link):
            monitor.return_value.get_unified_health = AsyncMock(side_effect=TimeoutError)
            result = await self.api.post("/api/simulate/batch", json={"count": 5})
            self.assertEqual(result.status_code, 200)
            for cid in result.json()["case_ids"]:
                self.assertTrue(await process_case(cid))
            model.assert_not_called()
            link.assert_not_called()
            await sweep(main.app.state.redis)

    async def test_open_and_close(self):
        from backend.gateway_health.circuit_breaker import GatewayCircuitBreaker
        client = AsyncMock()
        saved = {}
        client.get.side_effect = saved.get
        client.set.side_effect = saved.__setitem__
        breaker = GatewayCircuitBreaker(client)
        args = ("SBI","upi",dict(sample_size=60,technical_failure_rate=1))
        with patch("backend.gateway_health.circuit_breaker.time") as clock:
            clock.time.return_value = 100
            self.assertEqual((await breaker.evaluate(*args)).value, "open")
            clock.time.return_value = 701
            self.assertEqual((await breaker.evaluate(*args)).value, "half_open")
            for _ in range(2):
                await breaker.record_probe_result("SBI","upi",True)
            self.assertEqual((await breaker.evaluate(*args)).value, "closed")

    async def test_link_outcome_and_reward(self):
        from backend.db.orm_models import RecoveryActionRecord
        from backend.ml.channel_bandit import load_bandit
        await self.send()
        case = await self.case()
        case.status = "executing"
        self.db.add(RecoveryActionRecord(case_id=case.case_id, action_type="nudge_email",
            channel="email", idempotency_key="one"))
        await self.db.commit()
        payload = {"event":"payment_link.paid", "payload":{"payment_link":{"entity":{
            "amount_paid":7500000, "currency":"INR", "notes":{"case_id":case.case_id}}}}}
        raw = json.dumps(payload).encode()
        signature = hmac.new(b"fixture", raw, hashlib.sha256).hexdigest()
        for _ in range(2):
            r = await self.api.post("/webhooks/razorpay", content=raw,
                                    headers={"X-Razorpay-Signature":signature})
            self.assertEqual(r.status_code, 200)
        self.assertEqual((await self.case()).status, "recovered")
        bandit, counts, _ = await load_bandit(self.db, "real:en_low_nowa")
        self.assertEqual(counts, {"email":[1,0]})
        self.assertEqual(bandit.select_channel("real:en_low_nowa", ["email"]), "email")

    async def test_quiet_hours(self):
        from backend.guardrails.policy_engine import policy_check_node
        class Night(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026,1,1,16,30,tzinfo=timezone.utc).astimezone(tz)
        with patch("backend.guardrails.policy_engine.datetime", Night):
            result = await policy_check_node(dict(case_data=dict(amount_paise=12000),
                                                  strategy={"action_type":"nudge_email"}))
        self.assertEqual(result["strategy"]["action_type"], "defer")
        self.assertAlmostEqual(result["strategy"]["retry_delay_seconds"], 11*3600, delta=1)

    async def test_19_ci(self):
        self.assertIn("pull_request:", Path(".github/workflows/retrain.yml").read_text())
        self.assertIn("USER ", Path("Dockerfile").read_text())

    async def test_schedule(self):
        from backend.worker import sweep
        from backend.db.orm_models import RecoveryActionRecord
        await self.send()
        case = await self.case()
        case.status = "executing"
        case.due_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        self.db.add(RecoveryActionRecord(case_id=case.case_id, action_type="smart_retry",
            status="scheduled", idempotency_key="schedule"))
        await self.db.commit()
        await sweep(main.app.state.redis)
        action = await self.db.scalar(select(RecoveryActionRecord))
        self.assertEqual(action.status, "simulated")
        self.assertIsNone((await self.case()).recovered_at)

    async def test_limit(self):
        main.app.state.redis.incr.return_value = 6
        self.assertEqual((await self.api.post("/api/simulate/batch", json={"count":5})).status_code, 429)
        main.app.state.redis.incr.return_value = 1
        self.assertEqual((await self.api.post("/api/simulate/batch", json={"count":51})).status_code, 422)

    async def test_explicit_simulation(self):
        main.app.state.redis.incr.return_value = 1
        result = await self.api.post("/api/simulate/batch", json={"count":1})
        cid = result.json()["case_ids"][0]
        with patch.object(get_settings(), "OPERATOR_TOKEN", "operator"):
            response = await self.api.post(f"/api/simulate/{cid}/recovered",
                                           headers={"X-Operator-Token":"operator"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["simulated"])
        metrics = await main.metrics(self.db)
        self.assertGreater(metrics["simulated_recovered_paise"], 0)
        self.assertEqual(metrics["revenue_recovered_paise"], 0)

    async def test_20_disclosure(self):
        self.assertIn("rule-simulation", Path("README.md").read_text(encoding="utf8"))
