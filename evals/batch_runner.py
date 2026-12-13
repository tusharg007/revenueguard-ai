"""Paired offline scenario, with cached model replies and common random draws."""
from typing import Any
import asyncio
import hashlib
import json
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from unittest.mock import patch

from backend.agents.graph import build_recovery_graph
from backend.integrations.normalizer import _classify_failure
from backend.ml.channel_bandit import ChannelBandit
from data.split_check import load_eval_batch
from evals.compare import comparison


# Illustrative equal odds for each actionable intervention. No reason or arm lookup.
CHANCE = dict.fromkeys(["smart_retry", "payment_link", "nudge_email", "nudge_sms", "nudge_whatsapp"], 0.5)


class OfflineModel:
    @staticmethod
    @lru_cache(maxsize=2048)
    def reply(prompt):
        if "diagnostic agent" in prompt:
            return json.dumps(dict(root_cause="offline", is_transient=True,
                                   failure_category="unknown", reasoning="stub"))
        return json.dumps(dict(action_type="nudge_email", reasoning="fixed stub"))

    async def ainvoke(self, prompt):
        return self.reply(prompt)


class FixedClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 1, 1, 7, tzinfo=timezone.utc).astimezone(tz)


class Fixture:
    @staticmethod
    def _simulate_gateway_health(event: dict[str, Any]) -> dict[str, Any]:
        reason = str(event.get("error_reason", "")).lower()
        source = str(event.get("error_source", "")).lower()
        bank = str((event.get("metadata") or {}).get("bank_name") or "unknown")
        rail = str((event.get("metadata") or {}).get("payment_method") or "unknown")

        if reason in {"gateway_error", "server_error", "timeout"} or source in {
            "gateway",
            "network",
        }:
            success_rate = 0.68
            state = "open" if reason == "gateway_error" else "half_open"
        elif source == "business":
            success_rate = 0.96
            state = "closed"
        else:
            success_rate = 0.91
            state = "closed"

        return {
            "bank": bank,
            "rail": rail,
            "state": state,
            "success_rate": success_rate,
            "gateway_health_score": success_rate,
            "technical_failure_rate": max(0.0, 1.0 - success_rate),
            "sample_size": 75,
            "recommended_action": "DEFER" if state == "open" else "RETRY_NOW",
        }



async def paired(events):
    rows = []
    model = OfflineModel()
    arm = "control"

    async def assign(state):
        return {"experiment_arm": arm}

    async def health(state):
        return {"gateway_health": Fixture._simulate_gateway_health(state["case_data"])}

    with (patch("backend.agents.graph.assign_experiment", assign),
          patch("backend.agents.graph.enrich_with_health", health),
          patch("backend.agents.diagnosis_node.get_llm", return_value=model),
          patch("backend.agents.strategy_node.get_llm", return_value=model),
          patch("backend.guardrails.policy_engine.datetime", FixedClock),
          patch("backend.guardrails.hitl_gate.get_settings") as config):
        config.return_value.N8N_APPROVAL_WEBHOOK_URL = None
        graph = build_recovery_graph()
        for i, event in enumerate(events):
            row = {"index": i}
            case = {k:v for k,v in event.items() if k != "ground_truth"}
            case["category"] = _classify_failure(case["error_source"], case["error_reason"]).value
            draw = int.from_bytes(hashlib.sha256(f"paired:{i}".encode()).digest()[:8], "big") / 2**64
            for arm in ("control", "treatment"):
                state = await graph.ainvoke(dict(case_id=str(i), case_data=dict(case, _bandit=ChannelBandit())))
                action = state["final_decision"]
                row["score"] = state["triage"]["recovery_probability"]
                row[arm] = dict(action=action, steps=[a["step"] for a in state["audit_trail"]],
                                recovered=bool(event["ground_truth"]["is_recoverable"] and
                                               draw < CHANCE.get(action, 0)))
            rows.append(row)
    return rows


async def main():
    events = load_eval_batch()
    rows = await paired(events)
    counts = {arm: sum(r[arm]["recovered"] for r in rows) for arm in ("control","treatment")}
    report = dict(total_events=len(rows), paired_simulated_counts=counts,
                  assumption="Fixed LLM stub, 50% per eligible intervention, single decision",
                  triage=comparison(events, [r["score"] for r in rows]))
    for name, data in [("rows", rows), ("summary", report)]:
        Path(f"evals/results/{name}.json").write_text(json.dumps(data, indent=2)+"\n", encoding="utf8")
    print(json.dumps(report))


if __name__ == "__main__":
    asyncio.run(main())
