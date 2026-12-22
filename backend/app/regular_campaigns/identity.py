import hashlib
import json

from app.experiment_core.identity import regular_identity


def digest(value):
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
    ).encode()).hexdigest()


def trial_key(account, expression, settings, *, exact=False):
    """Settings include the actual simulation period, not a PnL analysis window."""
    canonical = regular_identity(account, expression, "regular-v1", settings)
    return digest([canonical, expression]) if exact else canonical


def assert_lineage(candidate, parents, edges):
    pending, visited = list(parents), set()
    while pending:
        parent = pending.pop()
        if parent == candidate:
            raise ValueError("Candidate ancestry contains a cycle.")
        if parent not in visited:
            visited.add(parent)
            pending.extend(edges.get(parent, ()))
