"""Allocate heuristic search attempts using Train/Validation feedback."""

from copy import deepcopy
from dataclasses import asdict, dataclass, field
from math import ceil, isfinite
from random import Random


@dataclass
class AllocationConfig:
    policy: str = "ADAPTIVE"
    directions: tuple[str, ...] = ("numeric_parameter", "compatible_transform", "term_replace")
    objective: str = "quality_and_diversity"
    min_observations: int = 2
    exploration_share: float = 0.20
    direction_caps: dict[str, int] = field(default_factory=dict)
    total_budget: int = 20
    batch_size: int = 4
    fixed_weights: dict[str, float] | None = None
    seed: int = 42

    def __post_init__(self) -> None:
        self.directions = tuple(self.directions)
        if len(set(self.directions)) != len(self.directions):
            raise ValueError("directions must be unique")
        if self.policy not in {"ADAPTIVE", "FIXED"}:
            raise ValueError("unknown allocation policy")
        if self.objective not in {"quality", "diversity", "quality_and_diversity"}:
            raise ValueError("unknown allocation objective")
        if not 0.0 <= self.exploration_share <= 1.0:
            raise ValueError("exploration_share must be between zero and one")

        counts = (self.total_budget, self.batch_size, self.min_observations)
        if any(type(value) is not int or value < 0 for value in counts):
            raise ValueError("budget, batch size and observation threshold must be nonnegative integers")
        if self.batch_size == 0:
            raise ValueError("batch_size must be positive")
        if self.direction_caps.keys() - set(self.directions):
            raise ValueError("direction_caps contains an unknown direction")
        base, extra = divmod(self.total_budget, max(1, len(self.directions)))
        self.direction_caps = {
            direction: self.direction_caps.get(direction, base + (index < extra))
            for index, direction in enumerate(self.directions)
        }
        if any(type(cap) is not int or cap < 0 for cap in self.direction_caps.values()):
            raise ValueError("direction caps must be nonnegative integers")
        if self.fixed_weights is not None:
            self.fixed_weights = dict(self.fixed_weights)
            if self.fixed_weights.keys() - set(self.directions):
                raise ValueError("fixed_weights contains an unknown direction")
            if any(not isfinite(weight) or weight < 0 for weight in self.fixed_weights.values()):
                raise ValueError("fixed weights must be finite and nonnegative")


def build_allocation_policy(config: AllocationConfig) -> dict:
    """Build the Policies.adaptive_allocation API payload."""
    return {
        "objective": config.objective,
        "min_observations": config.min_observations,
        "exploration_share": config.exploration_share,
        "direction_caps": dict(config.direction_caps),
        "fixed_fallback": "equal" if config.fixed_weights is None else "weighted",
    }


class AdaptiveAllocator:
    def __init__(self, config: AllocationConfig) -> None:
        self.config = deepcopy(config)
        self._rng = Random(config.seed)
        self.allocated_total = 0
        self.history: list[dict] = []
        self.stats = {
            direction: {
                "attempts": 0,
                "excluded": 0,
                "valid_observations": 0,
                "reward_sum": 0.0,
                "mean_reward": 0.0,
                "eligible": config.direction_caps[direction] > 0,
                "allocated_total": 0,
                "fixed_allocated": 0,
                "missing_feedback": False,
                "ineligible_reason": None,
            }
            for direction in config.directions
        }

    def observe(
        self,
        direction: str,
        *,
        quality_delta: float | None,
        diversity_delta: float | None = None,
        excluded: bool = False,
        missing_feedback: bool = False,
    ) -> None:
        """Record development feedback, averaging both deltas when supplied for the combined objective."""
        stats = self.stats[direction]
        stats["attempts"] += 1
        stats["excluded"] += int(excluded)
        if missing_feedback:
            stats["missing_feedback"] = True
        if excluded or missing_feedback:
            return

        objective = self.config.objective
        if objective == "diversity":
            deltas = (diversity_delta,)
        elif objective == "quality" or diversity_delta is None:
            deltas = (quality_delta,)
        else:
            deltas = (quality_delta, diversity_delta)
        if any(delta is None or not isfinite(delta) for delta in deltas):
            stats["missing_feedback"] = True
            return

        reward = sum(delta / len(deltas) for delta in deltas)
        reward_sum = stats["reward_sum"] + reward
        if not isfinite(reward_sum):
            stats["missing_feedback"] = True
            return
        stats["valid_observations"] += 1
        stats["reward_sum"] = reward_sum
        stats["mean_reward"] = reward_sum / stats["valid_observations"]
        stats["missing_feedback"] = False

    def mark_ineligible(self, direction: str, reason: str) -> None:
        """Stop allocating this direction after coverage or candidates run out."""
        self.stats[direction]["eligible"] = False
        self.stats[direction]["ineligible_reason"] = reason

    def allocate_round(self, remaining_budget: int | None = None) -> dict:
        """Return the round record and debit each allocated slot immediately."""
        config = self.config
        capacity = {
            direction: config.direction_caps[direction] - stats["allocated_total"]
            for direction, stats in self.stats.items()
            if stats["eligible"]
        }
        eligible = [direction for direction in config.directions if capacity.get(direction, 0) > 0]
        budget = min(
            config.batch_size,
            config.total_budget - self.allocated_total,
            sum(capacity[direction] for direction in eligible),
        )
        if remaining_budget is not None:
            if type(remaining_budget) is not int:
                raise ValueError("remaining_budget must be an integer")
            budget = min(budget, max(0, remaining_budget))

        mode, reason = self._round_mode(eligible)
        allocations = dict.fromkeys(config.directions, 0)
        rewards = {direction: self.stats[direction]["mean_reward"] for direction in config.directions}
        exploration_slots = 0
        if budget:
            order = eligible.copy()
            self._rng.shuffle(order)
            if mode == "adaptive":
                exploration_slots = ceil(budget * config.exploration_share)
                for _ in range(exploration_slots):
                    direction = min(
                        (d for d in order if allocations[d] < capacity[d]),
                        key=lambda d: self.stats[d]["attempts"] + allocations[d],
                    )
                    allocations[direction] += 1

            weights = self._fixed_weights(eligible)
            previous = {direction: self.stats[direction]["fixed_allocated"] for direction in eligible}
            if mode == "adaptive":
                # One zero-reward prior observation tempers small samples.
                smoothed = {
                    direction: max(
                        0.0,
                        self.stats[direction]["reward_sum"] /
                        (self.stats[direction]["valid_observations"] + 1),
                    )
                    for direction in eligible
                }
                if any(smoothed.values()):
                    weights = smoothed
                else:
                    reason = "adaptive_no_positive_reward"
                previous = dict.fromkeys(eligible, 0)
            self._distribute(budget - exploration_slots, order, capacity, allocations, weights, previous)

        failed = {d: s["ineligible_reason"] for d, s in self.stats.items()
                  if s["ineligible_reason"] is not None}
        reasons = [reason]
        if not budget:
            reasons.append("no_eligible_capacity" if not eligible else "no_remaining_budget")
        record = {
            "round": len(self.history) + 1,
            "mode_used": mode,
            "allocations": allocations,
            "rewards": rewards,
            "exploration_slots": exploration_slots,
            "reason": reason,
            "reasons": reasons,
            "eligible_directions": eligible,
            "failed_directions": list(failed),
            "ineligible_reasons": failed,
            "policy": build_allocation_policy(config),
            "observations": {
                direction: {key: stats[key] for key in ("attempts", "excluded", "valid_observations")}
                for direction, stats in self.stats.items()
            },
        }
        for direction in eligible:
            stats = self.stats[direction]
            stats["allocated_total"] += allocations[direction]
            if mode != "adaptive":
                stats["fixed_allocated"] += allocations[direction]
            stats["eligible"] = allocations[direction] < capacity[direction]
        self.allocated_total += budget
        if budget:
            self.history.append(deepcopy(record))
        return record

    def _round_mode(self, eligible: list[str]) -> tuple[str, str]:
        if self.config.policy == "FIXED":
            return "fixed", "fixed_policy"
        if any(self.stats[d]["missing_feedback"] for d in eligible):
            return "fixed_fallback_missing_feedback", "fallback_missing_feedback"
        if any(self.stats[d]["valid_observations"] < self.config.min_observations for d in eligible):
            return "fixed_warmup", "warmup_below_min_observations"
        return "adaptive", "adaptive_development_reward"

    def _fixed_weights(self, eligible: list[str]) -> dict[str, float]:
        weights = self.config.fixed_weights
        if weights is None:
            return dict.fromkeys(eligible, 1.0)
        return {direction: weights.get(direction, 0.0) for direction in eligible}

    @staticmethod
    def _distribute(
        slots: int,
        order: list[str],
        capacity: dict[str, int],
        allocations: dict[str, int],
        weights: dict[str, float],
        previous: dict[str, int],
    ) -> None:
        """Allocate by highest quotient, updating it after each awarded slot."""
        awarded = previous.copy()
        for _ in range(slots):
            direction = max(
                (d for d in order if allocations[d] < capacity[d]),
                key=lambda d: (weights[d] / (awarded[d] + 1), -awarded[d]),
            )
            allocations[direction] += 1
            awarded[direction] += 1

    def to_checkpoint(self) -> dict:
        """Return a detached, JSON-serializable snapshot."""
        return {
            "config": asdict(self.config),
            "rng_state": self._rng.getstate(),
            "stats": deepcopy(self.stats),
            "allocated_total": self.allocated_total,
            "history": deepcopy(self.history),
        }

    @classmethod
    def from_checkpoint(cls, data: dict) -> "AdaptiveAllocator":
        allocator = cls(AllocationConfig(**data["config"]))
        version, state, gaussian = data["rng_state"]
        allocator._rng.setstate((version, tuple(state), gaussian))
        allocator.stats = {
            direction: deepcopy(data["stats"][direction])
            for direction in allocator.config.directions
        }
        allocator.allocated_total = data["allocated_total"]
        allocator.history = deepcopy(data["history"])
        return allocator
