from __future__ import annotations

import math
from collections import Counter
from typing import Iterable

from .dna import build_alpha_dna, euclidean_distance


def novelty_score(vector: list[float], reference_vectors: Iterable[list[float]], *, k: int = 5) -> float | None:
    distances = sorted(euclidean_distance(vector, other) for other in reference_vectors)
    if not distances:
        return None
    nearest = distances[: max(1, min(int(k), len(distances)))]
    return sum(nearest) / len(nearest)


def _entropy(values: list[str]) -> float:
    if not values:
        return 0.0
    counts = Counter(values)
    total = len(values)
    if len(counts) <= 1:
        return 0.0
    raw = -sum((n / total) * math.log(n / total) for n in counts.values())
    return raw / math.log(len(counts))


def diversity_report(expressions: list[str], reference_expressions: list[str] | None = None) -> dict:
    rows = []
    for expression in expressions:
        payload, vector = build_alpha_dna(expression)
        rows.append({"expression": expression, "dna": payload, "vector": vector})
    references = [build_alpha_dna(x)[1] for x in (reference_expressions or [])]
    family_ids = [r["dna"]["family_fingerprint"] for r in rows]
    fields = [f for r in rows for f in r["dna"]["fields"]]
    operators = [op for r in rows for op in r["dna"]["operators"]]
    exact = [r["dna"]["candidate_fingerprint"] for r in rows]
    novelty_values = []
    for i, row in enumerate(rows):
        peer_vectors = [r["vector"] for j, r in enumerate(rows) if i != j]
        refs = references or peer_vectors
        novelty_values.append(novelty_score(row["vector"], refs))
    for row, novelty in zip(rows, novelty_values):
        row["novelty"] = novelty
        row.pop("vector", None)
    return {
        "count": len(rows),
        "unique_candidates": len(set(exact)),
        "unique_families": len(set(family_ids)),
        "exact_duplicate_count": len(rows) - len(set(exact)),
        "family_duplicate_count": len(rows) - len(set(family_ids)),
        "family_entropy": _entropy(family_ids),
        "field_entropy": _entropy(fields),
        "operator_entropy": _entropy(operators),
        "family_concentration": (max(Counter(family_ids).values()) / len(rows)) if rows else 0.0,
        "rows": rows,
    }


def select_max_min(items: list[dict], n: int, *, vector_key: str = "vector", seed_index: int = 0) -> list[dict]:
    """Deterministic max-min selector used by future novelty-aware Generation/Evolution policies."""
    if n <= 0 or not items:
        return []
    if n >= len(items):
        return list(items)
    remaining = list(range(len(items)))
    first = max(0, min(int(seed_index), len(items) - 1))
    selected = [first]
    remaining.remove(first)
    while remaining and len(selected) < n:
        best = max(
            remaining,
            key=lambda idx: (
                min(euclidean_distance(items[idx][vector_key], items[s][vector_key]) for s in selected),
                -idx,
            ),
        )
        selected.append(best)
        remaining.remove(best)
    return [items[i] for i in selected]


def select_hybrid(items: list[dict], n: int, *, score_key: str = "score", vector_key: str = "vector",
                  diversity_weight: float = 0.35) -> list[dict]:
    """Deterministic quality/diversity selector.

    ``diversity_weight=0`` is pure score selection. Higher values preserve structurally distant
    Alpha-DNA points while still anchoring the first pick on measured quality. Distances are
    normalized inside the current pool so the selector never treats novelty as a fitness value.
    """
    if n <= 0 or not items:
        return []
    n = min(int(n), len(items))
    weight = max(0.0, min(1.0, float(diversity_weight)))
    indexed = list(enumerate(items))
    scores = [float(row.get(score_key, 0.0) or 0.0) for _, row in indexed]
    lo, hi = min(scores), max(scores)
    span = hi - lo
    score_norm = [(x - lo) / span if span > 1e-12 else 1.0 for x in scores]
    # Measured quality always seeds the set; structural novelty controls subsequent spacing.
    first = max(range(len(items)), key=lambda i: (score_norm[i], -i))
    chosen = [first]
    remaining = [i for i in range(len(items)) if i != first]
    while remaining and len(chosen) < n:
        raw_dist = {
            i: min(euclidean_distance(items[i][vector_key], items[j][vector_key]) for j in chosen)
            for i in remaining
        }
        max_dist = max(raw_dist.values()) if raw_dist else 0.0
        def utility(i: int):
            distance = raw_dist[i] / max_dist if max_dist > 1e-12 else 0.0
            return ((1.0 - weight) * score_norm[i] + weight * distance, score_norm[i], distance, -i)
        best = max(remaining, key=utility)
        chosen.append(best)
        remaining.remove(best)
    return [items[i] for i in chosen]


def cluster_dna(items: list[dict], *, k: int = 0, vector_key: str = "vector") -> dict:
    """Deterministic structural clustering over Alpha-DNA vectors.

    Uses farthest-first k-center seeding followed by nearest-center assignment.  It intentionally
    avoids a heavyweight ML dependency and, unlike fitness clustering, uses structure only.
    ``k=0`` chooses a bounded sqrt(n) cluster count.  Input ordering is normalized through each
    item's stable key when available so the same population produces the same clusters.
    """
    if not items:
        return {"count": 0, "cluster_count": 0, "clusters": [], "method": "alpha-dna-kcenter-v1"}
    rows = [dict(x) for x in items]
    rows.sort(key=lambda x: str(x.get("candidate_fingerprint") or x.get("expression") or x.get("id") or ""))
    n = len(rows)
    if k <= 0:
        k = max(1, min(12, int(round(math.sqrt(n)))))
    k = max(1, min(int(k), n, 32))
    # Choose a stable first center, then repeatedly choose the point furthest from all centers.
    centers = [0]
    remaining = set(range(1, n))
    while remaining and len(centers) < k:
        nxt = max(
            remaining,
            key=lambda i: (
                min(euclidean_distance(rows[i][vector_key], rows[c][vector_key]) for c in centers),
                -i,
            ),
        )
        centers.append(nxt); remaining.remove(nxt)
    assignments: dict[int, list[int]] = {c: [] for c in centers}
    for i in range(n):
        center = min(centers, key=lambda c: (euclidean_distance(rows[i][vector_key], rows[c][vector_key]), c))
        assignments[center].append(i)
    clusters = []
    for ordinal, center in enumerate(centers, 1):
        member_idx = assignments[center]
        member_dist = [euclidean_distance(rows[i][vector_key], rows[center][vector_key]) for i in member_idx]
        members = [rows[i] for i in member_idx]
        clusters.append({
            "cluster": ordinal,
            "size": len(members),
            "representative": {k: v for k, v in rows[center].items() if k != vector_key},
            "mean_distance": (sum(member_dist) / len(member_dist)) if member_dist else 0.0,
            "max_distance": max(member_dist) if member_dist else 0.0,
            "members": [{k: v for k, v in row.items() if k != vector_key} for row in members],
        })
    clusters.sort(key=lambda x: (-x["size"], x["cluster"]))
    return {"count": n, "cluster_count": len(clusters), "clusters": clusters,
            "method": "alpha-dna-kcenter-v1", "requested_k": int(k)}


def cluster_expressions(expressions: list[str], *, k: int = 0) -> dict:
    items = []
    for expression in dict.fromkeys(x.strip() for x in expressions if x and x.strip()):
        dna, vector = build_alpha_dna(expression)
        items.append({"expression": expression, "candidate_fingerprint": dna["candidate_fingerprint"],
                      "family_fingerprint": dna["family_fingerprint"], "fields": dna.get("fields", []),
                      "operators": dna.get("operators", []), "vector": vector})
    return cluster_dna(items, k=k)
