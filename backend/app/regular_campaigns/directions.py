"""Build family identities and score verified Train evidence for the Radar."""
from collections import defaultdict
from statistics import mean

from app.heuristics.is_protocol import compute_overlap_correlation
from app.quality_guards.ast_dedup import parse_fastexpr
from app.quality_guards.direction_radar import evaluate_direction_radar

from .arms import phase_evidence
from .evidence import quality_pass
from .identity import digest

TECHNICAL = {"ERROR", "TIMEOUT", "TIMED_OUT", "AUTH_REQUIRED", "RATE_LIMITED", "RETRY_LATER",
             "UNKNOWN", "PENDING", "RECONCILE", "RECONCILE_REQUIRED", "CANCELLED"}


def _number(node):
    if node.kind == "unary" and node.value in {"+", "-"}:
        return _number(node.children[0])
    return node.kind == "literal" and node.literal_type in {"integer", "real"}


def _shape(node, datasets):
    if _number(node):
        return ("number",)
    if node.kind == "unary" and node.value in {"+", "-"}:
        return _shape(node.children[0], datasets)
    if node.kind == "binary" and node.value in {"*", "/"}:
        left, right = node.children
        if _number(right):
            return _shape(left, datasets)
        if node.value == "*" and _number(left):
            return _shape(right, datasets)
    if node.kind == "identifier" and node.value in datasets:
        return ("dataset", datasets[node.value])
    return node.kind, str(node.value), tuple(_shape(child, datasets) for child in node.children)


def family_key(profile, hypothesis, expression):
    fields = profile.get("probe_fields", {})
    catalog = profile.get("proposal_catalog", {}).get("fields", {})
    datasets = {name: row["dataset"] for name, row in catalog.items()
                if row.get("permitted") is True and row.get("dataset")}
    datasets.update({name: row["dataset"] for name, row in fields.items()
                     if row.get("verified") is True and row.get("dataset")})
    shape = _shape(parse_fastexpr(expression, known_fields=set(fields) | set(catalog)).root, datasets)
    scope = [profile.get(key) for key in ("owner", "region", "version")]
    scope += [profile["settings"].get(key) for key in ("universe", "delay")]
    return "family-" + digest([scope, hypothesis, shape])[:24]


def _increments(points, days):
    levels = dict(points)
    return [(after, levels[after] - levels[before])
            for before, after in zip(days, days[1:]) if before in levels and after in levels]


def measure_sample(profile, allowed_sources, row, evidence, comparators, policy):
    missing = {"sharpe": None, "fitness": None, "quality": None, "diverse": None, "eligible": False,
               "reason": "TRAIN_UNVERIFIED", "corr": None, "overlap_days": None, "comparator": None}
    if not isinstance(evidence, dict):
        return missing
    train = evidence.get("train")
    if evidence.get("status") in TECHNICAL or isinstance(train, dict) and train.get("status") in TECHNICAL:
        return {**missing, "reason": "TECHNICAL"}
    days = profile["periods"]["train"]
    train = phase_evidence(evidence, "train", days, sources=allowed_sources)
    if train is None:
        return missing
    sharpe, fitness = (train["metrics"].get(key) for key in ("sharpe", "fitness"))
    result = {**missing, "sharpe": sharpe, "fitness": fitness}
    quality = None if sharpe is None or fitness is None else quality_pass(train["metrics"], profile["thresholds"])
    result["quality"] = quality
    settings = profile["settings"]
    market = ("instrumentType", "region", "universe", "delay")
    if any(row["settings"].get(key) != settings.get(key) for key in market):
        return {**missing, "reason": "SCOPE_MISMATCH"}
    increments = _increments(train["pnl_points"], days)
    compared, required = [], 0
    for other in comparators:
        if other["trial"] == row["trial"] or any(other["settings"].get(key) != settings.get(key) for key in market):
            continue
        required += 1
        corr, count, _ = compute_overlap_correlation(increments, _increments(other["train"]["pnl_points"], days))
        if corr is not None and count >= policy["min_overlap_days"]:
            compared.append((abs(corr), other["trial"], count, corr))
    if compared:
        magnitude, trial, count, corr = max(compared)
        result.update(corr=corr, overlap_days=count, comparator=trial)
        if magnitude > policy["corr_cap"]:
            return {**result, "eligible": quality is not None, "diverse": False, "reason": "TRAIN_CORR_VETO"}
    if not required or len(compared) != required:
        return {**result, "reason": "TRAIN_CORR_UNVERIFIED"}
    return {**result, "eligible": quality is not None, "diverse": True,
            "reason": "TRAIN_MEASURED" if quality is not None else "TRAIN_UNVERIFIED"}


def radar_families(samples, *, sharpe_threshold, seed):
    groups = defaultdict(list)
    for row in samples:
        groups[row["family"]].append(row)
    result = {}
    for family, rows in sorted(groups.items()):
        known = [row for row in rows if row["eligible"]]
        measured = [row for row in rows if row["sharpe"] is not None]
        rounds = defaultdict(list)
        for row in measured:
            rounds[row["round"]].append(row["sharpe"])
        report = evaluate_direction_radar(
            [row["sharpe"] for row in measured], sharpe_threshold=sharpe_threshold, seed=seed,
            pass_counts={"passed": sum(row["quality"] and row["diverse"] for row in known),
                         "total": len(known), "verified": bool(known)},
            rounds=[mean(rounds[index]) for index in sorted(rounds)],
            attempted_expressions=[row["expression"] for row in measured], expressions_complete=False,
        )
        result[family] = {"signal": report["signal"], "dsi": report["dsi"], "sample_count": len(measured),
                          "guards": report["guards"],
                          "corr_veto": any(row.get("reason") == "TRAIN_CORR_VETO" for row in rows)}
    return result
