"""Versioned strategy policy and canonical configuration provenance."""
from __future__ import annotations

from hashlib import sha256
import json
import math
from pathlib import Path

STRATEGY_IDS = ("TR", "BR", "OR", "DV")
DEFAULT_POLICY = Path(__file__).resolve().parents[2] / "config" / "strategies.yaml"


def parameter_hash(policy: dict) -> str:
    raw = json.dumps(policy, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(raw.encode()).hexdigest()


def load_config(path: str | Path | None = None) -> dict:
    # The policy uses the JSON subset of YAML 1.2 to keep offline installs dependency-free.
    source = Path(path) if path is not None else DEFAULT_POLICY
    policy = json.loads(source.read_text(encoding="utf-8"))
    validate_config(policy)
    return policy


def validate_config(policy: dict) -> None:
    if set(policy["strategies"]) != set(STRATEGY_IDS):
        raise ValueError("exactly TR, BR, OR and DV must be configured")
    for strategy_id, strategy in policy["strategies"].items():
        weights = strategy["weights"].values()
        if not weights or any(weight <= 0 for weight in weights) or not math.isclose(sum(weights), 1):
            raise ValueError(f"{strategy_id} score weights must be positive and sum to one")
        if not strategy["version"]:
            raise ValueError(f"{strategy_id} requires a strategy version")
    for key, maximum in (("max_candidates", 5), ("max_per_strategy", 5), ("max_per_industry", 2)):
        if not 0 <= policy[key] <= maximum:
            raise ValueError(f"{key} must be between zero and {maximum}")
    if policy["minimum_calibration_samples"] < 1 or policy["minimum_oos_samples"] < 1:
        raise ValueError("historical minimum sample sizes must be positive")
