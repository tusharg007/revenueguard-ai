"""Keeps the model's training rows separate from the committed evaluation batch.

The generator is seeded, so two batches built from the same seed share their first
events whatever size is requested. Training therefore uses its own seed.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from data.generator import SyntheticDataGenerator

TRAIN_SEED = 7  # must differ from the evaluation batch seed (42)
TRAIN_EVENTS = 2000
EVAL_BATCH_PATH = Path(__file__).with_name("test_batch.json")


def fingerprint(event: dict[str, Any]) -> tuple:
    """Identify an event by its content; ids and timestamps are ignored."""
    customer = event["customer"]
    metadata = event["metadata"]
    return (
        event["amount_paise"],
        event["error_source"],
        event["error_reason"],
        metadata["payment_method"],
        metadata["bank_name"],
        customer["total_transactions"],
        customer["failed_transactions"],
        customer["lifetime_value_paise"],
    )


def training_split(seed: int = TRAIN_SEED) -> tuple[list[dict], list[dict]]:
    """Return the (fit, model-selection) events the trainer uses."""
    return SyntheticDataGenerator(seed=seed, num_events=TRAIN_EVENTS).generate_for_training()


def load_eval_batch(path: Path = EVAL_BATCH_PATH) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))


def count_overlap(training_events: list[dict], eval_events: list[dict]) -> int:
    """Number of evaluation events that also appear in the training events."""
    seen = {fingerprint(event) for event in training_events}
    return sum(fingerprint(event) in seen for event in eval_events)
