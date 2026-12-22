"""Data-aware operator planning shared by Alpha Lab and AutoPilot.

Large batches used to collapse onto a handful of operators: the local proposal arms were built
from a fixed list (rank/zscore/ts_delta/ts_mean/ts_rank) and the LLM was asked for hundreds of
expressions in one call.  This module plans *which* operator each candidate exercises so that

* every operator family is visited in each run and no operator repeats before every operator
  compatible with that field has been used (a fresh random order each run);
* operators fit what the field measures (continuous values, counts, sparse events, vectors);
* the data category (analyst, fundamental, price-volume, news/sentiment, options, model/risk)
  steers preferred operators and lookback windows, so exploration is random but informed.

The plan is advisory for the LLM and binding for the local proposal arms; ACE's validator
remains the final authority on signatures and types.
"""
from __future__ import annotations

import random
import re
from collections import Counter

FAMILIES = ("time_series", "cross_sectional", "group", "arithmetic", "conditional", "vector")
FAMILY_LABELS = {"time_series": "time-series", "cross_sectional": "cross-sectional", "group": "group-relative",
                 "arithmetic": "arithmetic/transform", "conditional": "logical/conditional", "vector": "vector"}

# Components that build groups or report platform state; never the core of an alpha idea.
_NOT_CORE = {"bucket", "densify", "group_cartesian_product", "inst_pnl", "inst_tvr", "group_extra",
             "filter"}  # filter's catalog signature cannot be composed reliably
_CROSS_SECTIONAL = {"rank", "zscore", "scale", "scale_down", "quantile", "normalize", "winsorize", "truncate",
                    "regression_neut", "regression_proj", "multi_regression", "left_tail", "right_tail", "tail",
                    "purify", "vector_neut", "vector_proj"}
_CONDITIONAL = {"and", "or", "not", "equal", "not_equal", "greater", "greater_equal", "less", "less_equal",
                "if_else", "trade_when", "is_nan", "is_not_finite", "nan_mask", "to_nan", "keep", "filter"}
_TIME_SERIES_EXTRA = {"hump", "jump_decay", "days_from_last_change", "last_diff_value", "kth_element"}


def family(name: str) -> str:
    n = str(name or "").lower()
    if n.startswith("vec_"):
        return "vector"
    if n.startswith("group_"):
        return "group"
    if n.startswith("ts_") or n in _TIME_SERIES_EXTRA:
        return "time_series"
    if n in _CROSS_SECTIONAL:
        return "cross_sectional"
    if n in _CONDITIONAL:
        return "conditional"
    return "arithmetic"


# ── field understanding ───────────────────────────────────────────────────────────────

def nature(field: dict) -> str:
    """continuous | ratio | count | event | group | vector (same heuristic Alpha Lab shows users)."""
    from app.generation.service import _field_nature
    return _field_nature(field)


_CATEGORY_RULES = (
    ("analyst", ("analyst", "estimate", "consensus", "eps", "revision", "recommend", "target price",
                 "forecast", "guidance", "ibes", "broker")),
    ("news_sentiment", ("news", "sentiment", "social", "tweet", "media", "buzz", "headline", "story", "article")),
    ("options", ("option", "implied vol", "implied_vol", "iv_", "put", "call", "skew", "open interest")),
    ("price_volume", ("price", "volume", "close", "open", "high", "low", "vwap", "return", "adv", "turnover",
                      "shares outstanding", "market cap", "cap", "pv1", "pv13")),
    ("fundamental", ("fundamental", "balance", "income", "cash flow", "cashflow", "asset", "liabilit", "equity",
                     "revenue", "sales", "earnings", "ebit", "debt", "margin", "book", "dividend", "capex",
                     "inventory", "receivable", "quarter", "annual", "fiscal")),
    ("model_risk", ("model", "risk", "beta", "factor", "score", "rating", "quality", "momentum factor")),
)


def data_category(field: dict) -> str:
    """Coarse data family from the dataset id/category/description: steers operators and windows."""
    text = " ".join(str(field.get(k) or "") for k in ("category", "dataset_id", "dataset", "id", "description")).lower()
    for name, words in _CATEGORY_RULES:
        if any(w in text for w in words):
            return name
    return "other"


# Lookbacks that fit how often each data family updates (quarterly fundamentals need long windows).
WINDOWS = {
    "fundamental": (63, 126, 252), "analyst": (20, 60, 120, 252), "price_volume": (5, 10, 20, 60),
    "news_sentiment": (3, 5, 10, 20), "options": (10, 20, 60, 120), "model_risk": (20, 60, 120), "other": (10, 20, 60, 120),
}

# Operators that make no economic sense applied directly to a field of this nature.
_AVOID = {
    "event": {"ts_zscore", "ts_rank", "ts_std_dev", "ts_corr", "ts_covariance", "ts_skewness", "ts_kurtosis",
              "ts_co_skewness", "ts_triple_corr", "ts_ir", "ts_entropy", "ts_regression", "ts_scale", "ts_quantile",
              "ts_rank_gmean_amean_diff", "ts_product", "zscore", "normalize", "sigmoid", "tanh", "power",
              "signed_power", "log", "sqrt", "ts_returns"},
    "count": {"ts_skewness", "ts_kurtosis", "ts_co_skewness", "ts_triple_corr", "power", "signed_power", "ts_product",
              "ts_returns"},
    "ratio": {"ts_returns", "ts_product"},
}

# Operators that express typical ideas for each data nature / data family.
_PREFER_NATURE = {
    "event": ("days_from_last_change", "ts_decay_linear", "ts_decay_exp_window", "hump", "jump_decay", "ts_sum",
              "ts_backfill", "last_diff_value", "kth_element", "ts_count_nans", "trade_when", "if_else", "ts_mean",
              "ts_av_diff", "group_mean"),
    "count": ("ts_mean", "ts_sum", "ts_delta", "ts_decay_linear", "log", "s_log_1p", "rank", "ts_av_diff",
              "group_rank"),
    "ratio": ("rank", "zscore", "group_rank", "group_zscore", "winsorize", "ts_delta", "ts_zscore", "ts_regression"),
    "continuous": ("ts_rank", "ts_zscore", "ts_delta", "ts_regression", "rank", "group_neutralize", "ts_std_dev"),
    "vector": ("vec_avg", "vec_max", "vec_min", "vec_stddev", "vec_sum", "vec_range", "vec_norm", "vec_count"),
}
_PREFER_CATEGORY = {
    "analyst": ("ts_delta", "ts_av_diff", "ts_backfill", "group_rank", "group_zscore", "days_from_last_change", "hump",
                "ts_rank", "divide", "ts_decay_linear", "last_diff_value"),
    "fundamental": ("ts_backfill", "group_rank", "group_neutralize", "group_zscore", "winsorize", "ts_delta", "divide",
                    "ts_rank", "rank", "zscore", "ts_regression", "group_scale", "ts_mean"),
    "price_volume": ("ts_corr", "ts_std_dev", "ts_delta", "ts_decay_linear", "ts_regression", "ts_rank", "ts_skewness",
                     "ts_arg_max", "ts_arg_min", "ts_covariance", "ts_returns", "ts_min_max_diff"),
    "news_sentiment": ("ts_decay_linear", "ts_sum", "ts_mean", "hump", "trade_when", "ts_backfill",
                       "days_from_last_change", "ts_decay_exp_window", "jump_decay", "if_else"),
    "options": ("ts_zscore", "ts_delta", "group_rank", "subtract", "ts_rank", "ts_mean", "divide", "ts_std_dev"),
    "model_risk": ("rank", "zscore", "group_neutralize", "ts_mean", "group_rank", "winsorize", "regression_neut"),
    "other": (),
}


def profile(field: dict) -> dict:
    nat = nature(field)
    cat = data_category(field)
    return {"id": str(field.get("id") or ""), "nature": nat, "category": cat, "windows": WINDOWS.get(cat, WINDOWS["other"]),
            "is_vector": str(field.get("type") or "MATRIX").upper() == "VECTOR"}


def compatible(op_name: str, prof: dict) -> bool:
    """Whether *op_name* can sensibly be the core operator for this field."""
    name = str(op_name or "").lower()
    if name in _NOT_CORE:
        return False
    if prof["nature"] == "group":
        return False                      # group fields are only valid as a group_* argument
    if name.startswith("vec_"):
        return prof["is_vector"]
    # A vector field is reduced by vec_* first, then behaves like a continuous value.
    nat = "continuous" if prof["is_vector"] else prof["nature"]
    return name not in _AVOID.get(nat, set())


def preferred(op_name: str, prof: dict) -> bool:
    nat = "vector" if prof["is_vector"] and str(op_name).startswith("vec_") else prof["nature"]
    return op_name in _PREFER_NATURE.get(nat, ()) or op_name in _PREFER_CATEGORY.get(prof["category"], ())


# ── schedule ──────────────────────────────────────────────────────────────────────────

def build_schedule(operator_names, fields: list[dict], n: int, *, seed: int, mode: str = "single",
                   boost: set[str] | None = None) -> list[dict]:
    """Assign a field and a core operator to each of *n* candidate slots.

    * fields rotate so every selected field is used before any repeats;
    * operator families rotate (in a fresh random order each cycle) so every family appears;
    * within a family the least-used compatible operator is chosen, so no operator repeats while an
      unused compatible one remains; preferred (data-aware) operators win ties more often.
    """
    rng = random.Random(int(seed) & 0xFFFFFFFF)
    profs = [profile(f) for f in fields if f.get("id")]
    profs = [p for p in profs if p["nature"] != "group"] or profs
    names = sorted({str(x) for x in operator_names if str(x) and str(x) not in _NOT_CORE})
    if not profs or not names or n <= 0:
        return []
    by_family: dict[str, list[str]] = {f: [] for f in FAMILIES}
    for name in names:
        by_family[family(name)].append(name)
    # Compatibility depends only on (operator, field profile): compute it once per field.
    pools = [{fam: [o for o in by_family[fam] if compatible(o, p)] for fam in FAMILIES} for p in profs]
    # Operators with good evidence in the user's results ("boost") join the data-aware preferences:
    # they win ties more often but never bypass the no-repeat rotation, so exploration continues.
    boost = set(boost or ())
    liked_by = [{o for ops in pools[k].values() for o in ops if preferred(o, p) or o in boost} for k, p in enumerate(profs)]
    any_by = [[o for ops in pools[k].values() for o in ops] or names for k in range(len(profs))]
    field_order = list(range(len(profs))); rng.shuffle(field_order)
    used = Counter(); slots = []
    family_cycle: list[str] = []
    for i in range(n):
        k = field_order[i % len(field_order)]
        prof = profs[k]
        if i and i % len(field_order) == 0:
            rng.shuffle(field_order)
        partner = None
        if mode == "multi" and len(profs) > 1:
            partner = profs[field_order[(i + 1 + i // len(field_order)) % len(field_order)]]
            if partner is prof:
                partner = profs[field_order[(i + 1) % len(field_order)]]
        choice = None
        global_low = min(used[o] for o in any_by[k])
        for _ in range(len(FAMILIES) * 2):
            if not family_cycle:
                family_cycle = list(FAMILIES); rng.shuffle(family_cycle)
            fam = family_cycle.pop()
            pool = pools[k][fam]
            if not pool:
                continue
            low = min(used[o] for o in pool)
            if low > global_low:
                continue      # this family is used up for now; others still have unused operators
            fresh = [o for o in pool if used[o] == low]
            liked = [o for o in fresh if o in liked_by[k]]
            # Data-aware but still random: preferred operators win most, not all, draws.
            choice = rng.choice(liked if liked and rng.random() < .7 else fresh)
            break
        if choice is None:
            pool = any_by[k]
            low = min(used[o] for o in pool)
            choice = rng.choice([o for o in pool if used[o] == low])
        used[choice] += 1
        companions = sorted(o for o in liked_by[k] if o != choice and family(o) != family(choice))
        rng.shuffle(companions)
        slots.append({"field": prof["id"], "partner": partner["id"] if partner else None, "operator": choice,
                      "family": family(choice), "nature": prof["nature"], "category": prof["category"],
                      "windows": list(prof["windows"]), "companions": companions[:3]})
    return slots


def plan_block(slots: list[dict], max_operators: int) -> str:
    """Per-expression operator plan for an LLM batch."""
    if not slots:
        return ""
    lines = []
    for i, s in enumerate(slots, 1):
        pair = f" + {s['partner']}" if s.get("partner") else ""
        helpers = (", optional helpers: " + ", ".join(s["companions"])) if s.get("companions") else ""
        lines.append(f"  {i}. {s['field']}{pair} [{s['nature']}, {s['category'].replace('_', '-')} data] → core operator "
                     f"{s['operator']} ({FAMILY_LABELS[s['family']]}); windows {'/'.join(map(str, s['windows']))}{helpers}")
    return ("\n=== OPERATOR PLAN FOR THIS BATCH (mandatory) ===\n"
            "Write expression i around slot i: use that field and make the listed core operator central to the idea. "
            f"Build each expression with EXACTLY {max_operators} operators: the core plus supporting operators that serve "
            "the idea. Vary the supporting operators across the batch too - do not keep adding the same ones (e.g. rank, "
            "ts_delay, group_neutralize). The plan spans every "
            "operator family on purpose — do not swap in rank/ts_rank/zscore/ts_mean/ts_delta unless they are the "
            "assigned core. Each expression must state ONE clear, distinct economic idea; never restate an idea with "
            "different windows or a cosmetic wrapper.\n" + "\n".join(lines) + "\n")


# ── uniqueness and coverage-first selection ──────────────────────────────────────────

_NUM = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?![\w.])")


def skeleton(expr: str, field_ids: set[str]) -> str:
    """Idea fingerprint: operators and structure with fields/windows abstracted.

    Two expressions with the same skeleton on the same field are the same idea with different
    numbers; they count as repeats.
    """
    text = _NUM.sub("N", str(expr or ""))
    for fid in sorted(field_ids, key=len, reverse=True):
        text = re.sub(r"(?<![\w.])" + re.escape(fid) + r"(?![\w])", "F", text)
    return re.sub(r"\s+", "", text)


def idea_key(expr: str, field_ids: set[str]) -> str:
    from app.generation.service import _fields_in
    return skeleton(expr, field_ids) + "|" + ",".join(sorted(set(_fields_in(expr, field_ids))))


def coverage_select(expressions: list[str], n: int, fields: list[dict], *, seed: int,
                    previous_ideas: set[str] | None = None, target_ops: int | None = None) -> tuple[list[str], dict]:
    """Choose *n* expressions maximising distinct operators, families and fields.

    Exact idea repeats within the batch are removed; ideas generated in earlier runs are used only
    after new ones are exhausted.  Ties are broken randomly so each run explores afresh.
    """
    from app.generation.service import _fields_in, _operators_in
    rng = random.Random(int(seed) & 0xFFFFFFFF)
    field_ids = {str(f.get("id")) for f in fields if f.get("id")}
    previous = previous_ideas or set()
    rows, seen = [], set()
    for expr in dict.fromkeys(expressions):
        key = idea_key(expr, field_ids)
        if key in seen:
            continue
        seen.add(key)
        ops = list(dict.fromkeys(_operators_in(expr)))
        rows.append({"expr": expr, "ops": ops, "depth": sum(1 for o in _operators_in(expr) if not o.startswith("vec_")), "fams": {family(o) for o in ops}, "fields": set(_fields_in(expr, field_ids)),
                     "core": ops[0] if ops else "", "old": key in previous, "key": key, "tie": rng.random()})
    # Round-robin over core operators (families interleaved): every core operator gets a turn before
    # any gets a second, so a large batch cannot collapse onto a few operators. Within a core,
    # new ideas precede ideas from earlier runs and the least-used fields go first.
    groups: dict[str, list[dict]] = {}
    for r in sorted(rows, key=lambda r: (r["old"], r["tie"])):
        groups.setdefault(r["core"], []).append(r)
    by_fam: dict[str, list[str]] = {}
    for core in groups:
        by_fam.setdefault(family(core), []).append(core)
    for cores in by_fam.values():
        rng.shuffle(cores)
    fam_order = list(by_fam); rng.shuffle(fam_order)
    cores = []
    while any(by_fam.values()):
        for fam in fam_order:
            if by_fam[fam]:
                cores.append(by_fam[fam].pop())
    field_count = Counter(); op_count = Counter(); chosen = []
    # With a requested depth, full-depth candidates across every core operator come before any
    # shorter one; within each pass, ideas from earlier runs wait until new ones run out.
    passes = [(True, True), (True, False), (False, True), (False, False)] if target_ops else [(False, True), (False, False)]
    for depth_only, fresh_only in passes:
        while len(chosen) < n:
            progressed = False
            for core in cores:
                group = groups[core]
                if not group or len(chosen) >= n:
                    continue
                window = [r for r in group if not (fresh_only and r["old"])
                          and not (depth_only and r["depth"] != target_ops)][:48]
                if not window:
                    continue
                # Requested depth first, then the least-repeated operators overall, then field balance.
                pick = min(window, key=lambda r: (abs(r["depth"] - target_ops) if target_ops else 0,
                                                  sum(op_count[o] for o in r["ops"]),
                                                  sum(field_count[f] for f in r["fields"]), r["tie"]))
                group.remove(pick); chosen.append(pick["expr"]); field_count.update(pick["fields"]); op_count.update(pick["ops"])
                progressed = True
            if not progressed:
                break
    used = {o for e in chosen for o in _operators_in(e)}
    picked = set(chosen)
    return chosen, {"distinct_operators": len(used), "families": sorted({family(o) for o in used}),
                    "duplicates_removed": len(expressions) - len(rows), "previous_ideas_used": sum(1 for r in rows if r["old"] and r["expr"] in picked)}
