"""Generation engine (v2).

Two grounded modes, both LLM-driven and both validated/repaired before anything is shown:

  single  — DEEP signal extraction from ONE field per expression, covering every structural
            mechanism (arithmetic, time-series, cross-sectional, group-relative, logical),
            not just a couple of operators.
  multi   — combine fields, but STRICTLY from at most TWO data categories. Enforced in the
            prompt AND by a hard post-validation reject, so a 3+-category expression never
            slips through either path.

A diversity engine reads the local usage table to steer each user's generation toward
under-used operators and fields (and records what this batch used), so two users — and the
same user over time — diverge rather than converging on a few favourites.

Reuses the studio engine (validator, llm_providers, wqb_llm, keys) via the brain adapter.
"""

from __future__ import annotations

import hashlib
import json
import re
import time

from app.brain import engine  # loads the vendored engine + gives cached operators

import validator as V      # noqa: E402
import llm_providers as L  # noqa: E402
import wqb_llm             # noqa: E402
import keys as keymgr      # noqa: E402

from app.db.base import SessionLocal
from app.db import models as M
from sqlalchemy import desc, select, func


# ── registry / validator ─────────────────────────────────────────────────────────────

def _registry(scope: str = "REGULAR") -> V.OperatorRegistry:
    # Operator Atlas is the durable account-specific registry and includes user corrections. Use
    # it first so syntax validation never depends on network availability; use BRAIN only before
    # the Atlas has been seeded.
    import pandas as pd
    try:
        with SessionLocal() as db:
            rows=db.scalars(select(M.OperatorRef).where(M.OperatorRef.scope==scope)).all()
            ops=pd.DataFrame([{"name":x.name,"scope":x.scope,"definition":x.signature} for x in rows])
    except Exception:
        # Clean installs/tests and partially migrated databases must still validate safely from the
        # bundled syntax seed rather than failing before AutoPilot can reject a bad candidate.
        ops=pd.DataFrame()
    if ops.empty:
        try:
            ops = engine.operators_df()
        except Exception:
            # Clean installs/tests must remain usable without an authenticated BRAIN session.
            # The live Operator Atlas supersedes this conservative bundled syntax seed once synced.
            from app.operators.offline_seed import dataframe as offline_operator_dataframe
            ops = offline_operator_dataframe(scope)
    df = ops[ops["scope"] == scope] if ("scope" in ops.columns and (ops["scope"] == scope).any()) else ops
    return V.OperatorRegistry.from_dataframe(df)


def _clamp_ops(n) -> int:
    try:
        return max(1, min(20, int(n)))
    except (TypeError, ValueError):
        return 3


def _validator(fields: list, max_operators: int, multi_field: bool) -> V.Validator:
    ftypes = {f["id"]: str(f.get("type", "MATRIX")).upper() for f in fields}
    # ALWAYS restrict to the provided fields — in both single AND multi mode — so an LLM can
    # never introduce a datafield it wasn't given (UNKNOWN_FIELD then rejects it). Multi mode
    # only relaxes the single-field rule, never the which-fields-are-allowed rule.
    known = {f["id"] for f in fields}
    return V.Validator(
        _registry("REGULAR"), known_fields=known, field_types=ftypes,
        check_unknown_kwargs=True, require_single_field=not multi_field,
        max_operators=_clamp_ops(max_operators),
        op_count_ignore_prefixes=("vec_",))


# ── AST helpers (extract the raw fields an expression uses) ───────────────────────────

def _fields_in(expr: str, field_ids: set) -> list:
    try:
        ast = V.parse(expr)
    except Exception:
        return []
    out, stack = [], [ast]
    while stack:
        n = stack.pop()
        if isinstance(n, V.Ident):
            if n.name in field_ids:
                out.append(n.name)
        elif isinstance(n, V.Call):
            stack.extend(n.args)
        elif isinstance(n, V.KwArg):
            stack.append(n.value)
        elif isinstance(n, V.Unary):
            stack.append(n.operand)
        elif isinstance(n, V.BinOp):
            stack.extend([n.left, n.right])
        elif isinstance(n, V.Seq):
            stack.extend(n.statements)
    return list(dict.fromkeys(out))


def _leaf_idents(expr: str) -> list:
    """Every identifier LEAF in the expression (datafields + group fields), regardless of a known
    field set — operators are Call.name so they're excluded, and kwarg keywords aren't values.
    Used by the cross-region pre-flight to know which datafields must exist in a region."""
    try:
        ast = V.parse(expr)
    except Exception:
        return []
    out, stack = [], [ast]
    while stack:
        n = stack.pop()
        if isinstance(n, V.Ident):
            out.append(n.name)
        elif isinstance(n, V.Call):
            stack.extend(n.args)
        elif isinstance(n, V.KwArg):
            stack.append(n.value)
        elif isinstance(n, V.Unary):
            stack.append(n.operand)
        elif isinstance(n, V.BinOp):
            stack.extend([n.left, n.right])
        elif isinstance(n, V.Seq):
            stack.extend(n.statements)
    return list(dict.fromkeys(out))


def _operators_in(expr: str) -> list:
    try:
        ast = V.parse(expr)
    except Exception:
        return []
    out, stack = [], [ast]
    while stack:
        n = stack.pop()
        if isinstance(n, V.Call):
            out.append(n.name)
            stack.extend(n.args)
        elif isinstance(n, V.KwArg):
            stack.append(n.value)
        elif isinstance(n, V.Unary):
            stack.append(n.operand)
        elif isinstance(n, V.BinOp):
            stack.extend([n.left, n.right])
        elif isinstance(n, V.Seq):
            stack.extend(n.statements)
    return list(dict.fromkeys(out))


# ── operator keyword / semantic enforcement (driven by the Operator Lab metadata) ────

_GROUP_IDENTS = {"industry", "subindustry", "sector", "market", "exchange", "country", "currency", "sedol"}


def _same_ast(a, b) -> bool:
    # Dataclass AST nodes have value-based repr, so equal structure => equal repr. Safe: only
    # ever flags when the two subtrees are genuinely identical.
    return repr(a) == repr(b)


def operator_issues(expr: str, specs: dict, arity_specs: dict | None = None) -> list:
    """Metadata-driven checks the vendored validator doesn't do: keyword params must be passed
    by keyword (not positionally), plus the semantic rules for bucket/densify/ts_regression.
    Returns a list of (code, message)."""
    try:
        ast = V.parse(expr)
    except Exception:
        return []
    if arity_specs is None:
        arity_specs = _strict_arity_specs()
    issues, stack = [], [(ast, None)]
    while stack:
        node, parent = stack.pop()
        if isinstance(node, V.Call):
            nm = node.name
            pos_args = [a for a in node.args if not isinstance(a, V.KwArg)]
            kw_args = [a for a in node.args if isinstance(a, V.KwArg)]
            # Independent strict arity check.  This deliberately does not trust only the same
            # local registry used by the parser/validator: stale Operator Atlas rows must not let
            # required-input operators through with zero/missing arguments.
            arity = (arity_specs or {}).get(nm)
            if arity:
                supplied_kw = {str(getattr(kw, "name", "")) for kw in kw_args}
                required_pos = list(arity.get("required_positional") or [])
                missing = []
                for idx, pname in enumerate(required_pos):
                    if idx < len(pos_args) or pname in supplied_kw:
                        continue
                    missing.append(pname)
                required_kw = set(arity.get("required_keywords") or set())
                missing_kw = sorted(required_kw - supplied_kw)
                if missing or missing_kw:
                    names = missing + missing_kw
                    issues.append(("MISSING_REQUIRED_ARGS",
                                   f"{nm}: missing required argument(s): {', '.join(names)}"))
                max_pos = len(arity.get("positional_names") or [])
                if not arity.get("variadic") and len(pos_args) > max_pos:
                    issues.append(("TOO_MANY_POSITIONAL_ARGS",
                                   f"{nm}: expected at most {max_pos} positional argument(s), got {len(pos_args)}"))

            spec = specs.get(nm)
            if spec:
                if len(pos_args) > spec["positional"]:
                    issues.append(("KEYWORD_REQUIRED",
                                   f"{nm}: pass its keyword parameter(s) by name (e.g. {sorted(spec['keywords'])[0]}=…), "
                                   "not positionally"))
                # A kwarg is only "unknown" if its name matches NO declared parameter — positional
                # or keyword. BRAIN lets you pass a positionally-declared param by name (e.g.
                # kth_element(x, d, k=5)), so accept any real parameter name here.
                valid_names = spec.get("names") or spec["keywords"]
                for kw in kw_args:
                    if getattr(kw, "name", None) and kw.name not in valid_names:
                        issues.append(("UNKNOWN_KWARG", f"{nm}: '{kw.name}=' is not a parameter of this operator"))
            low = nm.lower()
            if low == "clamp":
                supplied = {str(getattr(kw, "name", "")).lower() for kw in kw_args}
                if not ({"lower", "upper"} & supplied):
                    issues.append(("CLAMP_BOUND_REQUIRED", "clamp(): supply at least one bound as lower=… or upper=…"))
            if low == "densify" and pos_args:
                a = pos_args[0]
                ok = (isinstance(a, V.Call) and a.name.lower() == "bucket") or \
                     (isinstance(a, V.Ident) and a.name.lower() in _GROUP_IDENTS)
                if not ok:
                    issues.append(("DENSIFY_NEEDS_GROUP", "densify() must wrap a group (a bucket(...) or a group identifier)"))
            if low == "bucket":
                pl = parent.name.lower() if isinstance(parent, V.Call) else ""
                if not (pl.startswith("group_") or pl == "densify"):
                    issues.append(("BUCKET_NOT_GROUP", "bucket() builds a group — use it only as the group argument of a group_* operator (or inside densify)"))
            if low == "ts_regression" and len(pos_args) >= 2 and _same_ast(pos_args[0], pos_args[1]):
                issues.append(("TS_REGRESSION_XY_SAME", "ts_regression: x must be a transform of / different from y, not identical"))
            for a in node.args:
                stack.append((a, node))
        elif isinstance(node, V.KwArg):
            stack.append((node.value, parent))
        elif isinstance(node, V.Unary):
            stack.append((node.operand, parent))
        elif isinstance(node, V.BinOp):
            stack.append((node.left, parent)); stack.append((node.right, parent))
        elif isinstance(node, V.Seq):
            for s in node.statements:
                stack.append((s, parent))
    # de-dup preserving order
    seen, out = set(), []
    for code, msg in issues:
        if (code, msg) not in seen:
            seen.add((code, msg)); out.append((code, msg))
    return out


def _param_specs() -> dict:
    try:
        from app.operators import service as opsvc
        return opsvc.param_spec_map()
    except Exception:
        return {}


def _strict_arity_specs() -> dict:
    """Independent required-argument contracts for final candidate validation.

    The Operator Atlas is normally authoritative, but a stale/partially seeded local row can carry
    an empty signature.  AutoPilot must never turn that metadata defect into an expression such as
    ``greater_equal()``.  We therefore merge the live/local contract with the bundled conservative
    REGULAR signatures and use the bundled signature as a *minimum arity floor* when it knows that
    an operator requires inputs.  Unknown/platform-varying operators remain unconstrained.
    """
    try:
        from app.operators import service as opsvc
        from app.operators.offline_seed import dataframe as offline_operator_dataframe
    except Exception:
        return {}

    fallback = {}
    try:
        for _, row in offline_operator_dataframe("REGULAR").iterrows():
            name = str(row.get("name") or "").strip()
            sig = str(row.get("definition") or "").strip()
            if name:
                fallback[name] = sig
    except Exception:
        fallback = {}

    rows = []
    try:
        rows = _regular_operator_catalog()
    except Exception:
        rows = []
    by_name = {str(x.get("name") or ""): x for x in rows if x.get("name")}
    names = set(by_name) | set(fallback)
    out = {}
    for name in names:
        row = by_name.get(name) or {}
        params = [dict(x) for x in (row.get("params") or [])]
        # Reparse the declared signature when params_json was not populated.
        if not params and row.get("signature"):
            try:
                params = opsvc._parse_definition(str(row.get("signature") or ""))
            except Exception:
                params = []
        fallback_params = []
        if fallback.get(name):
            try:
                fallback_params = opsvc._parse_definition(fallback[name])
            except Exception:
                fallback_params = []

        def meaningful(ps):
            return [p for p in ps if str(p.get("name") or "").strip() not in {"..", "..."}]
        def required_count(ps):
            return sum(1 for p in meaningful(ps)
                       if str(p.get("kind") or "positional") == "positional" and bool(p.get("required", True)))

        # If local metadata claims zero required arguments but the conservative canonical seed says
        # the operator requires inputs, use the canonical params. This specifically protects logical
        # comparators, arithmetic operators, ts/group operators, etc. from stale empty Atlas rows.
        if required_count(params) < required_count(fallback_params):
            params = fallback_params
        params = meaningful(params)
        if not params:
            continue
        keyword_only = set(getattr(opsvc, "KEYWORD_ONLY_PARAMS", {}).get(name, set()))
        positional = [str(p.get("name") or "") for p in params
                      if str(p.get("kind") or "positional") == "positional"
                      and str(p.get("name") or "") not in keyword_only]
        required_pos = [str(p.get("name") or "") for p in params
                        if str(p.get("kind") or "positional") == "positional"
                        and bool(p.get("required", True))
                        and str(p.get("name") or "") not in keyword_only]
        required_kw = {str(p.get("name") or "") for p in params
                       if str(p.get("name") or "") in keyword_only and bool(p.get("required", True))}
        # Ellipsis is stripped above; detect it from either source before stripping.
        variadic = any(str(p.get("name") or "").strip() in {"..", "..."} for p in (row.get("params") or []))
        if fallback_params and any(str(p.get("name") or "").strip() in {"..", "..."} for p in fallback_params):
            variadic = True
        out[name] = {
            "positional_names": positional,
            "required_positional": required_pos,
            "required_keywords": required_kw,
            "variadic": variadic,
        }
    return out


# ── diversity engine ─────────────────────────────────────────────────────────────────

def usage_snapshot(region: str) -> dict:
    with SessionLocal() as db:
        rows = db.scalars(select(M.Usage).where(M.Usage.region == region)).all()
        ops = {r.key: r.count for r in rows if r.kind == "operator"}
        fields = {r.key: r.count for r in rows if r.kind == "field"}
    return {"operators": ops, "fields": fields}


def _diversity_hint(region: str, available_ops: list) -> str:
    snap = usage_snapshot(region)
    used = snap["operators"]
    if not used:
        return ""
    over = sorted(used, key=lambda k: -used[k])[:8]
    under = [o for o in available_ops if o not in used][:14]
    parts = []
    if over:
        parts.append("You have leaned on these operators a lot already — use them SPARINGLY now: "
                     + ", ".join(over) + ".")
    if under:
        parts.append("PREFER these operators you have barely used, to widen your coverage: "
                     + ", ".join(under) + ".")
    return ("\n=== DIVERSITY (personal to you) ===\n" + " ".join(parts) + "\n") if parts else ""


def winners_hint(region: str, field_ids: set | None = None, limit: int = 50) -> str:
    """A light 'what has WORKED for you' signal: the operators (and any currently-selected fields)
    that show up most in your strong, gate-passing alphas — so generation can favour them while the
    diversity hint keeps it from repeating itself. Empty until you have simulation history."""
    try:
        from app.db.base import SessionLocal
        from app.db import models as M
        with SessionLocal() as db:
            rows = db.scalars(
                select(M.SimResult)
                .where(M.SimResult.region == region, M.SimResult.passed_gate == True,  # noqa: E712
                       M.SimResult.fitness.isnot(None))
                .order_by(M.SimResult.fitness.desc())
                .limit(limit)).all()
    except Exception:
        return ""
    ops: dict = {}
    flds: dict = {}
    for r in rows:
        e = r.expression or ""
        for o in set(_operators_in(e)):
            ops[o] = ops.get(o, 0) + 1
        if field_ids:
            for f in set(_fields_in(e, field_ids)):
                flds[f] = flds.get(f, 0) + 1
    top_ops = [o for o, _ in sorted(ops.items(), key=lambda x: -x[1])[:8]]
    top_flds = [f for f, _ in sorted(flds.items(), key=lambda x: -x[1])[:6]]
    if not top_ops and not top_flds:
        return ""
    parts = []
    if top_ops:
        parts.append("operators that have produced strong alphas for you: " + ", ".join(top_ops))
    if top_flds:
        parts.append("selected fields that have worked: " + ", ".join(top_flds))
    return "\n=== WHAT HAS WORKED FOR YOU (favour these, but stay diverse) ===\n" + "; ".join(parts) + ".\n"


def _idea_hash(key: str) -> str:
    return hashlib.sha1(key.encode()).hexdigest()[:20]


def previous_ideas(region: str) -> set[str]:
    """Idea fingerprints generated in earlier runs (see operator_plan.idea_key), hashed."""
    with SessionLocal() as db:
        return {r.key for r in db.scalars(select(M.Usage).where(M.Usage.region == region, M.Usage.kind == "idea")).all()}


def record_ideas(region: str, expressions: list[str], field_ids: set[str]) -> None:
    """Remember generated ideas so later runs explore new ones before revisiting old ones."""
    from app.generation import operator_plan as P
    keys = {_idea_hash(P.idea_key(e, field_ids)) for e in expressions}
    if keys:
        record_usage(region, [], [], ideas=list(keys))


def record_usage(region: str, operators: list, fields: list, ideas: list | None = None) -> None:
    """Credit this batch so the diversity engine keeps pushing the user outward. Called at
    generation time as a proxy for 'explored'; simulation results will later refine it."""
    now = time.time()
    with SessionLocal() as db:
        for kind, keys in (("operator", operators), ("field", fields), ("idea", ideas or [])):
            for k in keys:
                row = db.scalar(select(M.Usage).where(
                    M.Usage.kind == kind, M.Usage.key == k, M.Usage.region == region))
                if row:
                    row.count += 1
                    row.last_at = now
                else:
                    db.add(M.Usage(kind=kind, key=k, region=region, count=1, last_at=now))
        db.commit()


# ── prompts ──────────────────────────────────────────────────────────────────────────

def _field_nature(f: dict) -> str:
    """A coarse DATA-NATURE label inferred from the field's type + description so the model can pick
    operators that fit what the field actually measures (continuous / ratio / count / event / group /
    vector). Heuristic — cheap, deterministic, and the FULL description is shown alongside so the LLM
    can refine the judgement itself."""
    if str(f.get("type", "MATRIX")).upper() == "VECTOR":
        return "vector"
    d = (str(f.get("description", "")) + " " + str(f.get("id", ""))).lower()

    def has(*ws):
        return any(w in d for w in ws)

    if has("flag", "indicator", "dummy", "binary", "1 if", "0 or 1", "event", "announc", "rating",
           "recommendation", "upgrade", "downgrade", "buy/sell", "action", "surprise", "beat", "miss"):
        return "event"
    if has("number of", "count", "# of", "days since", "days to", "days from", "quarters", "how many"):
        return "count"
    if has("ratio", "percent", "%", "yield", "margin", "growth", " rate", "per share", "return", "score"):
        return "ratio"
    if has("sector", "industry", "country", "currency", "exchange", "classification", "grouping"):
        return "group"
    return "continuous"


def _field_summary(fields: list, categories: dict, max_fields: int | None = None) -> str:
    lines = []
    for f in fields if max_fields is None else fields[:max_fields]:
        t = str(f.get("type", "MATRIX")).upper()
        nature = _field_nature(f)
        # FULL description (whitespace-normalised) — the model must read what each field means.
        desc = " ".join(str(f.get("description", "")).split()) or "(no description)"
        cat = categories.get(f["id"], "")
        ds = f.get("dataset_id", "")
        tag = f"[{'VECTOR' if t == 'VECTOR' else 'MATRIX'}|{nature}{('|' + cat) if cat else ''}{('|ds:' + ds) if ds else ''}]"
        lines.append(f"  {tag} {f['id']}: {desc}")
    return "\n".join(lines) or "(no fields)"


def _coverage_rule(fields: list, n: int) -> str:
    """Force the batch to span EVERY selected FIELD (and every dataset), never fixating on the
    first one. Per-field coverage is what stops the common failure of pairing one field with all
    the others instead of actually using every selected field."""
    ids = [f.get("id") for f in fields if f.get("id")]
    dsets = list(dict.fromkeys(f.get("dataset_id") for f in fields if f.get("dataset_id")))
    out = ""
    if len(ids) > 1:
        shown = ", ".join(ids[:24]) + (" …" if len(ids) > 24 else "")
        out += ("- USE EVERY SELECTED FIELD: " + str(len(ids)) + " fields were selected (" + shown + "). When the batch is large enough, each should "
                "appear as the PRIMARY field before reuse. When it is smaller, maximize balanced coverage. Do "
                "NOT fixate on the first field in the list and reuse it in every expression — if you selected, say, "
                "several fields from one dataset, actually use those several fields.\n")
    if len(dsets) > 1:
        out += ("- COVER ALL DATASETS EQUALLY: the selected fields span " + str(len(dsets)) + " datasets — "
                + ", ".join(dsets) + ". Distribute the " + str(n) + " expressions as evenly as the batch budget permits; do NOT draw them mostly from one dataset. SINGLE-field mode: rotate the one field through "
                "EVERY dataset across the batch. MULTI-field mode: pair fields so every dataset appears, and when a "
                "dataset contributes several fields, combine those SEVERAL fields — never collapse a dataset to just "
                "its first field. If there are more datasets than expressions, cover as many as possible without weakening economic meaning.\n")
    return out


def _breadth_rule(op_count: int, field_count: int, n: int, max_operators: int) -> str:
    """Force the batch to EXPLOIT the whole toolbox. The common failure is a batch that reuses ~20
    operators and a fraction of the fields even when 130+ operators and 100+ fields were provided;
    breadth targets scale with the batch size so a bigger batch reaches further into the catalogue."""
    if not op_count and not field_count:
        return ""
    # Each expression uses `max_operators` ops, so up to n*max_operators distinct ops are reachable.
    reachable = max(n, n * max(1, _clamp_ops(max_operators)))
    op_target = min(op_count, max(n, int(reachable * 0.6))) if op_count else 0
    field_target = min(field_count, n) if field_count else 0
    out = ""
    if op_target > 1:
        out += (f"- EXPLOIT THE WHOLE OPERATOR TOOLBOX. {op_count} operators are available; across these {n} "
                f"expressions use at LEAST {op_target} DISTINCT operators — do NOT lean on the usual handful "
                "(rank, ts_rank, zscore, ts_mean, ts_delta). Deliberately reach into EVERY family: time-series "
                "(ts_rank, ts_zscore, ts_delta, ts_std_dev, ts_corr, ts_regression, ts_decay_linear, ts_backfill, "
                "hump, kth_element, days_from_last_change…), cross-sectional (rank, zscore, scale, quantile, "
                "winsorize, normalize, sigmoid), group (group_rank, group_zscore, group_neutralize, group_mean…), "
                "arithmetic/logical (add, subtract, divide, power, log, sign, abs, if_else, trade_when, clamp), and "
                "vector (vec_*) wherever VECTOR fields appear. Reusing the same few operators across the batch is a "
                "FAILURE — vary the CORE operator every time.\n")
    if field_target > 1:
        out += (f"- USE THE FIELDS BROADLY. {field_count} datafields were provided; across the batch use at LEAST "
                f"{field_target} DISTINCT datafields (ideally ALL of them). Never confine the batch to a small subset "
                "of the fields.\n")
    return out


_SINGLE_RULES = (
    "- EXACTLY ONE raw datafield per expression (mandatory). Operators needing 2+ inputs must\n"
    "  reuse the SAME field with a DIFFERENT transformation, never two different fields.\n"
    "- Extract signal from that one field in as MANY structural ways as possible across the\n"
    "  batch: arithmetic (differences, ratios, spreads of its own transforms), time-series\n"
    "  (momentum, reversal, decay, volatility, seasonality), cross-sectional (rank, zscore,\n"
    "  scale, winsorize, normalize), group-relative (industry/sector neutralise & compare),\n"
    "  and logical/conditional (regime gates, if_else, sign, clamp). Do NOT repeat one shape.\n"
)
_MULTI_ANTIFIXATE = (
    "- VARY BOTH OPERANDS across the batch: do NOT fix one field (e.g. the first in the list) and pair\n"
    "  it with every other field. Rotate the PRIMARY field through ALL the selected fields; every\n"
    "  selected field must be a primary operand somewhere in the batch.\n"
)


def _multi_rules(fields: list, categories: dict) -> str:
    """STRICT multi-field rules, chosen from the actual selection:
      • ≥2 categories selected → EVERY expression MUST combine exactly two different categories.
      • one dataset/category   → EVERY expression MUST combine 2+ different fields from it.
    (Single-field mode is unchanged.)"""
    cats = list(dict.fromkeys(c for c in (categories or {}).values() if c))
    if len(cats) >= 2:
        return (
            "- MULTI-FIELD, TWO CATEGORIES (STRICT): two data categories are selected (" + ", ".join(cats[:2])
            + "). EVERY expression MUST combine datafields from TWO DIFFERENT categories (each field's\n"
            "  category is in its [TYPE|category] tag) — never a single category, and NEVER three or more\n"
            "  (that overfits and is rejected). Combine them meaningfully: ts_corr(a, b, 60),\n"
            "  subtract(rank(a), rank(b)), ratios, spreads, conditioning.\n"
            + _MULTI_ANTIFIXATE)
    return (
        "- MULTI-FIELD, ONE DATASET (STRICT): a single dataset is selected. EVERY expression MUST combine\n"
        "  TWO OR MORE DIFFERENT datafields from THIS dataset — never just one field, and never a field\n"
        "  from any other dataset. Combine them meaningfully: ratio, spread, ts_corr(a, b, 60), conditioning.\n"
        + _MULTI_ANTIFIXATE)
_COMMON_RULES = (
    "- Use each operator STRICTLY per its signature; windows/lookbacks and groups are POSITIONAL\n"
    "  bare values: ts_rank(x, 20), group_zscore(x, industry). A group is one of industry,\n"
    "  subindustry, sector, market, country, exchange, currency — NEVER a number.\n"
    "- Use ONLY the datafields listed below — NEVER invent, rename, or assume any other field.\n"
    "- READ EACH FIELD'S DESCRIPTION and match operators to its DATA NATURE (shown in the tag as\n"
    "  [TYPE|nature|…]); do NOT apply operators at random:\n"
    "    • continuous / ratio (prices, valuations, margins, yields, returns): cross-sectional rank/\n"
    "      zscore/scale, time-series momentum/reversal/regression, group-relative neutralisation.\n"
    "    • count (\"number of…\", \"days since…\"): decay/ts_sum/ts_mean/ts_delta and ranks; avoid tiny windows.\n"
    "    • event / flag / sparse (announcements, ratings, surprises, 0/1 indicators): EVENT operators —\n"
    "      ts_count, hump, days_from_last_change, kth_element, ts_decay_linear, or use them to GATE another\n"
    "      signal (if_else/trade_when). NEVER push a sparse 0/1 field straight into ts_zscore/ts_rank as if\n"
    "      it were continuous — that has no economic meaning.\n"
    "    • group (sector/industry/country/…): use ONLY as the group argument of a group_* operator.\n"
    "  Every expression must express a COHERENT economic idea for what its fields MEASURE.\n"
    "- FIELD TYPE MATTERS. A field tagged [VECTOR] holds many values per instrument and MUST be\n"
    "  reduced to a scalar by wrapping it in a vec_* operator (vec_avg, vec_sum, vec_max, vec_min,\n"
    "  vec_stddev, vec_norm, …) BEFORE any other operator touches it — e.g. ts_rank(vec_avg(f), 60),\n"
    "  never ts_rank(f, 60) for a VECTOR f. A field tagged [MATRIX] is used directly and must NOT\n"
    "  be wrapped in vec_*. bucket() is valid only when its output supplies the group argument "
    "of a group_* operator (optionally through densify).\n"
    "- DIVERSIFY: every expression must use a DIFFERENT core operator/structure and express a\n"
    "  DIFFERENT economic idea. Spread across ALL the datafields provided — use as many\n"
    "  different fields as there are expressions; if several datasets are present, each must\n"
    "  contribute.\n"
    "- If the instruction includes example expressions, treat them ONLY as ILLUSTRATIONS of the\n"
    "  idea/mechanism — NOT as a restriction on which fields to use. Pick the best datafields for\n"
    "  each hypothesis from the list below; your job is to TEST the hypotheses, not copy examples.\n"
    "- OPERATOR COUNT IS EXACT: every expression must use EXACTLY the operator count stated above —\n"
    "  no more, no fewer. Treat the hypotheses as a DIRECTION, not a whitelist of operators: choose\n"
    "  the operators WISELY to build a sound alpha for that idea. You are NOT limited to operators\n"
    "  that appear in any example, and you must NOT copy the example's structure.\n"
    "- ARGUMENTS: pass any NAMED parameter as a KEYWORD (name=value), never positionally — e.g.\n"
    "  keep(x, f, period=5), ts_regression(y, x, 120, lag=0, rettype=0). Only a plain window/lookback or\n"
    "  a group that the signature lists as positional stays positional. Do not drop a required keyword.\n"
    "- SUPPLY EVERY REQUIRED PARAMETER an operator's signature lists — never call an operator with\n"
    "  fewer arguments than it needs. In particular, operators that require a `sensitivity=` or\n"
    "  `maxpercent=` (or similar) attribute MUST be given it, or BRAIN rejects the whole expression.\n"
    "- GROUP OPERATORS (group_mean, group_neutralize, group_zscore, group_rank, …): the GROUP argument\n"
    "  must be a valid group identifier (industry/subindustry/sector/market/country/exchange/currency) in the\n"
    "  correct position — never a plain field, a number, or another group where a value is expected.\n"
    "- ts_regression(y, x, d, …): x MUST be a DIFFERENT signal from y — a TRANSFORM of the field (or\n"
    "  another field). Never make x identical to y (that regression is degenerate). Options like lag/\n"
    "  rettype are keywords.\n"
    "- densify() applies ONLY to a GROUP (e.g. a bucket()/group identifier), never to a raw datafield.\n"
    "- bucket() BUILDS a group; it is NEVER a standalone alpha expression. Use its output only as the\n"
    "  GROUP argument of a group_* operator, e.g. group_zscore(x, bucket(rank(y), range=\"0,1,0.1\")).\n"
)


def build_prompt(*, mode, prompt, region, delay, instrument, universe, dataset_names,
                 fields, categories, max_operators, n, region_note, allowed_operators=None) -> str:
    ops = engine.operators_df()
    ops = ops[ops["scope"] == "REGULAR"] if ("scope" in ops.columns and (ops["scope"] == "REGULAR").any()) else ops
    # Restrict to an allowed operator set (Strategy Lab constrains generation to the operators it
    # suggested). Only narrow when the filter actually matches something, so a bad list can't empty it.
    allow = {str(o).strip().lower() for o in (allowed_operators or []) if str(o).strip()}
    if allow and "name" in ops.columns:
        f = ops[ops["name"].astype(str).str.lower().isin(allow)]
        if len(f):
            ops = f
    op_summary = wqb_llm._build_operator_summary(ops)
    op_names = [str(x) for x in (ops["name"].tolist() if "name" in ops.columns else [])]
    head = (f"Generate EXACTLY {n} distinct WorldQuant FastExpr alpha expressions.\n"
            f"Market: region {region}, universe {universe}, delay {delay}, {instrument}. "
            f"Datasets: {', '.join(dataset_names) or 'unspecified'}.\n")
    if str(delay) == "0":
        head += ("This is DELAY 0 — favour ideas with a strong risk-adjusted return (Sharpe), "
                 "since delay-0 alphas are judged primarily on Sharpe.\n")
    if region_note:
        head += region_note + "\n"
    task = (prompt + "\n\n") if prompt else ""
    rules = ("=== RULES (invalid expressions are discarded) ===\n"
             + f"- Output EXACTLY {n} expressions.\n"
             + f"- Use EXACTLY {_clamp_ops(max_operators)} operators in each expression (vec_* reducers on VECTOR fields do not count). Every operator must change the signal - no filler or identity wrappers.\n"
             + (_SINGLE_RULES if mode == "single" else _multi_rules(fields, categories))
             + _COMMON_RULES
             + _coverage_rule(fields, n)
             + _breadth_rule(len(op_names), len([f for f in fields if f.get("id")]), n, max_operators)
             + (("- USE ONLY these operators (no others): " + ", ".join(op_names) + ".\n") if allow else "")
             + "Return ONLY a JSON array of expression strings.")
    div = _diversity_hint(region, op_names)
    win = winners_hint(region, {f["id"] for f in fields if f.get("id")})
    guide = ""
    if mode == "multi":
        from app.knowledge import categories as cats
        guide = cats.combination_guidance("multi_two_categories", list((categories or {}).values())) + "\n"
    try:
        from app.operators import service as opsvc
        op_examples = opsvc.reference_block("REGULAR")
    except Exception:
        op_examples = ""
    return (f"{head}{task}=== AVAILABLE OPERATORS ===\n{op_summary}\n\n{op_examples}"
            f"=== DATAFIELDS (type|category tagged) ===\n{_field_summary(fields, categories)}\n\n{guide}{rules}{div}{win}")


def rewrite_master_prompt(*, raw, region, delay, instrument, universe, dataset_names, fields,
                          categories, max_operators, n) -> str:
    """AI-driven auto-rewrite: an LLM turns the raw notes into a clean, self-contained instruction
    that PRESERVES every hypothesis and STRICTLY enforces equal exploration across ALL datasets —
    for single-field AND multi-field alphas, even when there are more fields than expressions. Falls
    back to a deterministic template when no LLM is configured. The operator/datafield catalogues are
    still injected separately at generation time, so this never dumps them."""
    static = _static_master_prompt(raw=raw, region=region, delay=delay, instrument=instrument, n=n)
    if not (raw or "").strip():
        return static
    chain = L.default_chain(keymgr.get_preferred())
    if not chain:
        return static

    ds = list(dict.fromkeys(f.get("dataset_id") for f in fields if f.get("dataset_id")))
    cats = sorted({str(v) for v in (categories or {}).values() if v})
    ds_line = ("The provided datafields span these DATASETS: " + ", ".join(ds) + ". ") if len(ds) > 1 else ""
    cat_line = ("Data categories present: " + ", ".join(cats) + ". ") if cats else ""
    d0 = (" This is DELAY 0 — favour ideas with a strong risk-adjusted return (Sharpe)." if str(delay) == "0" else "")
    meta = (
        "You refine alpha-research instructions for WorldQuant BRAIN. Rewrite the researcher's RAW NOTES below into "
        "ONE clean, self-contained instruction that a generation LLM will follow to write FastExpr alpha expressions.\n"
        "HARD REQUIREMENTS:\n"
        "1. PRESERVE every hypothesis / idea in the notes — do not drop, merge away, or invent ideas. Mechanism-first.\n"
        "2. Structure it as: ## Role, ## Objective, ## Hypotheses (each individually testable), ## Directives.\n"
        f"3. DATASET COVERAGE. {ds_line}{cat_line}Balance expressions across compatible datasets and fields as "
        "far as the requested count permits. Never force an economically weak combination to meet a quota. State "
        "this requirement explicitly in the Directives.\n"
        f"4. OPERATOR COUNT: instruct that every expression uses EXACTLY {_clamp_ops(max_operators)} operators, "
        "each of which changes the signal (no filler). The hypotheses are a DIRECTION only: the generator must CHOOSE operators "
        "WISELY to fit each idea, is NOT restricted to any operators named in the notes/examples, and must not copy "
        "example expressions.\n"
        "5. Do NOT list the datafields or the operator catalogue (they are injected separately). Do NOT add concrete "
        "example expressions that would restrict which fields are used. Keep it concise but complete.\n"
        "6. OPERATOR BREADTH: instruct the generator to EXPLOIT THE WHOLE operator toolbox — spread across many "
        "compatible operators from different families when they fit the mechanism; never add an operator merely to meet "
        "a diversity quota — and to USE THE PROVIDED DATAFIELDS BROADLY (ideally all of them), scaled to the number "
        "of expressions. State this in the Directives." + d0 + "\n\n"
        "=== RAW NOTES ===\n" + (raw or "").strip() + "\n\n"
        "Return ONLY a JSON array containing EXACTLY ONE string: the full rewritten instruction (with its \\n line breaks)."
    )
    try:
        from app.core import llm_cache
        res = llm_cache.cached_generate_list(chain, meta, n=1)
        out = (res.expressions[0] if getattr(res, "expressions", None) else "").strip()
        return out or static
    except Exception:
        return static


def _static_master_prompt(*, raw, region, delay, instrument, n) -> str:
    """Deterministic fallback used when no LLM is configured (or the AI rewrite fails)."""
    d0 = (" For delay 0, favour ideas with a strong risk-adjusted return (Sharpe)." if str(delay) == "0" else "")
    return (
        "## Role\n"
        "You are a senior quantitative researcher and WorldQuant BRAIN alpha engineer with a risk-aware "
        "portfolio manager's judgement. Think mechanism-first: what real economic force each idea captures and "
        "why it should persist.\n\n"
        "## Objective\n"
        f"Generate distinct, high-quality FastExpr alpha expressions that TEST every hypothesis/idea below and add "
        f"genuine, low-correlation value in {region} ({instrument}, delay {delay})." + d0 + " Spread the batch "
        "across ALL the available datasets and across DIFFERENT mechanisms — do not fixate on one.\n\n"
        "## Hypotheses / Strategy (test each one; any example expression is an ILLUSTRATION of the mechanism, "
        "NOT a restriction on which datafields to use)\n"
        + (raw or "").strip() + "\n\n"
        "## Directives\n"
        "- Use ONLY the datafields you are given; never invent one. Wrap any VECTOR field in a vec_* operator "
        "before use; use MATRIX fields directly.\n"
        "- Every expression must express a DIFFERENT mechanism/operator family. Prefer real transformations over "
        "filler — no identity arithmetic (no * 1, + 0, / 1).\n"
        "- EXPLOIT THE WHOLE TOOLBOX: spread across many distinct operators from EVERY family (time-series, "
        "cross-sectional, group, arithmetic/logical, vector) and use the provided datafields BROADLY — do not lean "
        "on a handful of operators or a fraction of the fields.\n"
        "- Pass named operator parameters as keywords; groups are identifiers, never numbers.\n"
        "The exact operator list (with correct signatures/examples) and the available datafields are provided "
        "separately at generation time — follow them precisely."
    )


# ── economic-sense critic ────────────────────────────────────────────────────────────

def _economic_review(expressions, fields, region, delay, instrument, chain, min_score=3, progress=None):
    """LLM 'does this make economic sense?' gate. Judges each candidate against what its datafields
    MEASURE (not just syntax) and drops the ones with no coherent, testable rationale — so simulation
    quota isn't spent on nonsense. One call for the whole batch. FAILS OPEN (keeps everything) on any
    error or if it would drop the entire batch, so a critic hiccup never throws away a good generation.
    Works identically for single- and multi-field output. Returns (kept, [(expr, reason), …])."""
    exprs = [e for e in expressions if e]
    if not exprs or not chain:
        return list(exprs), []
    field_ids = {f["id"] for f in fields}
    fmap = {f["id"]: f for f in fields}
    used = set()
    for e in exprs:
        used |= set(_fields_in(e, field_ids))
    desc_lines = []
    for fid in sorted(used):
        f = fmap.get(fid)
        if f:
            d = " ".join(str(f.get("description", "")).split()) or "(no description)"
            desc_lines.append(f"  {fid} ({_field_nature(f)}): {d}")
    numbered = "\n".join(f"{i + 1}. {e}" for i, e in enumerate(exprs))
    meta = (
        "You are a STRICT WorldQuant BRAIN alpha reviewer. For EACH candidate expression below, judge "
        "whether it expresses a COHERENT, TESTABLE economic idea GIVEN WHAT ITS DATAFIELDS MEASURE — not "
        "merely whether it is syntactically valid.\n"
        "DROP when: an operator does not fit the field's data nature (e.g. ts_zscore/ts_rank on a sparse "
        "0/1 event field), fields are combined with no plausible thesis, the maths is degenerate/identity, "
        "or the idea is incoherent. KEEP genuinely sensible, testable ideas.\n"
        f"Region {region}, delay {delay}, {instrument}.\n"
        "=== DATAFIELDS (id (nature): description) ===\n" + ("\n".join(desc_lines) or "(none)") + "\n"
        "=== CANDIDATES (review each, IN ORDER) ===\n" + numbered + "\n"
        f"Return ONLY a JSON array of EXACTLY {len(exprs)} strings, one per candidate IN THE SAME ORDER, "
        'each EXACTLY: "KEEP|<score 1-5>|<one concise reason>" or "DROP|<score 1-5>|<reason>".'
    )
    if progress:
        try:
            progress(message=f"reviewing economic sense of {len(exprs)}…")
        except Exception:
            pass
    try:
        res = L.MultiLLM(chain).generate_list(meta, n=len(exprs))
        verdicts = [str(x) for x in (res.expressions or [])]
    except Exception:
        return list(exprs), []
    if len(verdicts) != len(exprs):
        return list(exprs), []
    kept, dropped = [], []
    for e, v in zip(exprs, verdicts):
        parts = [p.strip() for p in v.split("|", 2)]
        decision = (parts[0].upper() if parts else "KEEP")
        try:
            m = re.search(r"\d", parts[1]) if len(parts) > 1 else None
            score = int(m.group()) if m else 5
        except Exception:
            score = 5
        reason = parts[2] if len(parts) > 2 else ""
        if decision.startswith("DROP") or score < min_score:
            dropped.append((e, reason or "weak economic rationale"))
        else:
            kept.append(e)
    if not kept:
        return list(exprs), []               # never wipe the whole batch on the critic's say-so
    return kept, dropped


# ── run ──────────────────────────────────────────────────────────────────────────────

LLM_BATCH = 20          # expressions per LLM call
LLM_WORKERS = 4         # concurrent LLM calls per wave
ECONOMIC_BATCH = 40     # candidates per economic-review call
LLM_MAX_PER_RUN = 600   # ensemble LLM share for very large runs (30 calls); local planned arms fill the rest


def _safe_generate(multi, val, text, repair_rounds) -> dict:
    try:
        return L.generate_valid(multi, val, text, repair_rounds=repair_rounds)
    except Exception as exc:  # one failed batch must not discard the rest of the run
        return {"error": str(exc) or exc.__class__.__name__}


def run_generation(*, mode, prompt, region, delay, instrument, universe, dataset_names,
                   fields, categories, max_operators, n, repair_rounds, region_note, progress,
                   raw_prompt=False, economic_review=True, economic_min=3, allowed_operators=None,
                   seed=None) -> dict:
    chain = L.default_chain(keymgr.get_preferred())
    if not chain:
        raise RuntimeError("No LLM providers set up. Add an API key in Settings.")
    progress(message=f"generating with {', '.join(p.name for p in chain)}…")
    val = _validator(fields, max_operators, multi_field=(mode == "multi"))
    import random
    from concurrent.futures import ThreadPoolExecutor
    from app.generation import operator_plan as P
    seed = random.SystemRandom().getrandbits(32) if seed is None else int(seed)
    field_ids = {f["id"] for f in fields}

    # A large request in one call makes the model fall back on a few familiar operators and
    # truncate. Batches of LLM_BATCH each carry their own slice of a data-aware operator plan
    # (every family, no operator repeated before the compatible catalog is used) plus the ideas
    # already produced, so the whole run explores the toolbox without repeating itself.
    names = [str(x.get("name")) for x in _regular_operator_catalog() if x.get("name")]
    allow = {str(o).strip().lower() for o in (allowed_operators or []) if str(o).strip()}
    plan_ops = ([x for x in names if x.lower() in allow] or names) if allow else names
    try:
        from app.insights.learning import boosted_operators
        boost = boosted_operators(region, delay)
    except Exception:
        boost = set()
    slots = P.build_schedule(plan_ops, fields, n, seed=seed, mode=mode, boost=boost)
    sizes = [min(LLM_BATCH, n - i) for i in range(0, n, LLM_BATCH)]

    def batch_prompt(index: int, start: int, size: int, taken: list[str]) -> str:
        if raw_prompt and prompt.strip():
            # A user-authored / auto-rewritten master prompt is sent as-is apart from the plan and
            # the output contract. Validation against the provided fields still applies.
            body = prompt.strip()
            if "json array" not in body.lower():
                body += f"\n\nReturn ONLY a JSON array of exactly {size} expression strings."
        else:
            body = build_prompt(mode=mode, prompt=prompt, region=region, delay=delay, instrument=instrument,
                                universe=universe, dataset_names=dataset_names, fields=fields,
                                categories=categories, max_operators=max_operators, n=size, region_note=region_note,
                                allowed_operators=allowed_operators)
        body += P.plan_block(slots[start:start + size], _clamp_ops(max_operators))
        if taken:
            body += ("\n=== IDEAS ALREADY GENERATED IN THIS RUN (do not repeat or restate) ===\n"
                     + "\n".join("  - " + e for e in taken[-40:]) + "\n")
        return body

    multi = L.MultiLLM(chain)
    valid, rejected, provider, model = [], [], None, None
    origins = {}
    starts = [sum(sizes[:i]) for i in range(len(sizes))]
    for wave in range(0, len(sizes), LLM_WORKERS):
        idx = list(range(wave, min(len(sizes), wave + LLM_WORKERS)))
        progress(message=f"generating batch {idx[-1] + 1}/{len(sizes)} · {len(valid)} valid so far")
        prompts = [batch_prompt(i, starts[i], sizes[i], valid) for i in idx]
        with ThreadPoolExecutor(max_workers=len(prompts)) as pool:
            results = list(pool.map(lambda text: _safe_generate(multi, val, text, repair_rounds), prompts))
        for out in results:
            if out.get("error"):
                rejected.append(("", [type("I", (), {"code": f"LLM batch failed: {out['error']}"[:160]})()]))
                continue
            provider = provider or out.get("provider"); model = model or out.get("model")
            for expr in out.get("valid", []):
                origins.setdefault(expr, (out.get("origins") or {}).get(expr) or
                                   {"provider": out.get("provider"), "model": out.get("model")})
            valid.extend(out.get("valid", [])); rejected.extend(out.get("rejected", []))
    if not valid and rejected and all(not e for e, _ in rejected):
        raise RuntimeError(getattr(rejected[0][1][0], "code", "LLM generation failed"))
    # Same idea (same structure and fields, different numbers) counts once.
    unique, keys = [], set()
    for e in valid:
        k = P.idea_key(e, field_ids)
        if k in keys:
            rejected.append((e, [type("I", (), {"code": "REPEATED_IDEA"})()]))
        else:
            keys.add(k); unique.append(e)
    valid = unique
    out = {"provider": provider, "model": model}

    # Operator keyword / semantic enforcement (keyword-required args, bucket-as-group,
    # densify-on-group, ts_regression x!=y) — reject anything the LLM got wrong.
    specs = _param_specs()
    arity_specs = _strict_arity_specs()
    kept2 = []
    for e in valid:
        extra = operator_issues(e, specs, arity_specs)
        if extra:
            rejected.append((e, [type("I", (), {"code": c})() for c, _ in extra]))
        else:
            kept2.append(e)
    valid = kept2

    # STRICT multi-field guard (belt-and-braces beyond the prompt):
    #   • ≥2 categories selected → every expression MUST combine EXACTLY two different categories.
    #   • one dataset/category   → every expression MUST combine 2+ distinct datafields.
    # (Single-field mode is untouched.)
    if mode == "multi":
        distinct_cats = len({c for c in (categories or {}).values() if c})
        kept = []
        for e in valid:
            used_fields = set(_fields_in(e, field_ids))
            used_cats = {categories.get(fid) for fid in used_fields if categories.get(fid)}
            if distinct_cats >= 2:
                if len(used_cats) != 2:
                    code = "NEEDS_TWO_CATEGORIES" if len(used_cats) < 2 else "TOO_MANY_CATEGORIES"
                    rejected.append((e, [type("I", (), {"code": code})()]))
                    continue
            elif len(used_fields) < 2:
                rejected.append((e, [type("I", (), {"code": "NEEDS_MULTIPLE_FIELDS"})()]))
                continue
            kept.append(e)
        valid = kept

    # Economic-sense gate (SINGLE and MULTI alike): drop candidates that don't make economic sense
    # given what their fields measure, so simulation quota is never spent on nonsense. The reason is
    # surfaced in 'rejected' so the user sees WHY (and can turn the gate off).
    if economic_review and valid:
        kept, dropped = [], []
        for start in range(0, len(valid), ECONOMIC_BATCH):
            k, d = _economic_review(valid[start:start + ECONOMIC_BATCH], fields, region, delay, instrument, chain,
                                    min_score=economic_min, progress=progress)
            kept += k; dropped += d
        for e, reason in dropped:
            rejected.append((e, [type("I", (), {"code": f"no economic sense: {reason}"[:140]})()]))
        valid = kept

    # Diversity credit + report.
    all_ops, all_fields = [], []
    for e in valid:
        all_ops += _operators_in(e)
        all_fields += _fields_in(e, field_ids)
    if valid:
        try:
            record_usage(region, list(set(all_ops)), list(set(all_fields)))
        except Exception:
            pass

    progress(message=f"{len(valid)} valid via {out.get('provider')} · {len(set(all_ops))} distinct operators")
    return {
        "valid": valid,
        "rejected": [{"expr": e, "issues": [getattr(i, "code", str(i)) for i in iss]} for e, iss in rejected],
        "provider": out.get("provider"), "model": out.get("model"),
        "origins": {expr: origins.get(expr, {}) for expr in valid},
        "report": {"total": len(valid) + len(rejected), "valid": len(valid), "rejected": len(rejected)},
        "operators_used": sorted(set(all_ops)),
        "fields_used": sorted(set(all_fields)),
    }


def validate_expressions(exprs: list, fields: list, max_operators: int, multi_field: bool) -> dict:
    val = _validator(fields, max_operators, multi_field)
    specs = _param_specs()
    arity_specs = _strict_arity_specs()
    results = []
    for e in exprs:
        r = val.validate(e)
        # Run strict arity checks even when the registry validator reports OK.  AutoPilot's final
        # candidate gate must be independent of possibly stale local operator signatures.
        extra = operator_issues(e, specs, arity_specs) if r.ok else []
        ok = r.ok and not extra
        issues = [{"code": i.code, "message": i.message} for i in r.issues] + \
                 [{"code": c, "message": m} for c, m in extra]
        results.append({"expr": e, "ok": ok, "issues": issues})
    valid = sum(1 for x in results if x["ok"])
    return {"results": results, "report": {"total": len(exprs), "valid": valid, "rejected": len(exprs) - valid}}


_SLOT_RE = __import__("re").compile(r"\{(field\d*)(?::([A-Za-z]+))?\}")


def expand_templates(templates: list, field_ids: list, fields: list, vec_ops: list,
                     max_operators: int, multi_field: bool, max_combos: int = 60,
                     field2_ids: list | None = None, combination_strategy: str = "diverse_random",
                     random_seed: int = 731, max_fields: int = 0, sample: int = 0,
                     only_valid: bool = False) -> dict:
    """Expand typed template slots over a deliberately diversified field binding schedule.

    `max_combos` counts FIELD BINDINGS, not vec_* reducer fan-out.  This matters because a pair of
    VECTOR fields can yield many reducer expressions; counting those as combinations used to spend
    a small cap on the first one or two field pairs and made Template Studio look as if it never
    randomized {field}/{field2}.

    Strategies:
      * diverse_random   - randomized round-robin waves; neither side repeats inside a wave.
      * balanced_rotation- deterministic round-robin waves with the same no-repeat property.
      * cross_dataset    - randomized waves, prioritizing pairs from different datasets.
      * exhaustive_random- all unique valid pairs shuffled (pair-unique, but fields may repeat).
      * cartesian        - legacy deterministic Cartesian order.
    """
    import hashlib
    import random
    from itertools import product

    def unique(items):
        return list(dict.fromkeys(str(x) for x in items if str(x).strip()))

    types = {f["id"]: str(f.get("type", "MATRIX")).upper() for f in fields if f.get("id")}
    datasets = {f["id"]: str(f.get("dataset_id") or "") for f in fields if f.get("id")}
    raw1 = unique(field_ids)
    raw2 = unique(field2_ids or field_ids)
    strategy = str(combination_strategy or "diverse_random").strip().lower()
    if strategy not in {"diverse_random", "balanced_rotation", "cross_dataset", "exhaustive_random", "cartesian"}:
        strategy = "diverse_random"

    seed = int(random_seed or 0)
    pool_rng = random.Random(seed)
    same_source_pool = raw1 == raw2
    # "Fields to use" must not always mean the first N fields. Randomized strategies sample the
    # pool reproducibly; balanced/cartesian intentionally retain visible selection order.
    if int(max_fields or 0) > 0 and len(raw1) > int(max_fields):
        if strategy in {"diverse_random", "cross_dataset", "exhaustive_random"}:
            tmp = list(raw1); pool_rng.shuffle(tmp); pool1 = tmp[:int(max_fields)]
        else:
            pool1 = raw1[:int(max_fields)]
    else:
        pool1 = list(raw1)
    # When field2 really is the same source pool, keep both slots on the same limited sample.
    pool2 = list(pool1) if same_source_pool and int(max_fields or 0) > 0 else list(raw2)

    def variants(fid):
        if types.get(fid, "MATRIX") == "VECTOR":
            return [f"{op}({fid})" for op in (vec_ops or ["vec_avg"])]
        return [fid]

    def pool_for(name: str) -> list:
        return pool2 if name == "field2" else pool1

    def round_robin_waves(left: list[str], right: list[str], rng: random.Random, randomize: bool) -> list[list[tuple[str, str]]]:
        """Every wave uses each left/right field at most once; rotations cover every pair."""
        a, b = list(left), list(right)
        if randomize:
            rng.shuffle(a); rng.shuffle(b)
        waves: list[list[tuple[str, str]]] = []
        if not a or not b:
            return waves
        rotations = list(range(max(len(a), len(b))))
        if randomize:
            rng.shuffle(rotations)
        for r in rotations:
            if len(a) <= len(b):
                wave = [(a[i], b[(i + r) % len(b)]) for i in range(len(a))]
            else:
                wave = [(a[(j + r) % len(a)], b[j]) for j in range(len(b))]
            # Never bind the same concrete field to two slots in one expression.
            wave = [pair for pair in wave if pair[0] != pair[1]]
            if wave:
                waves.append(wave)
        return waves

    def schedule_two(left: list[str], right: list[str], template_text: str) -> list[tuple[str, str]]:
        digest = int(hashlib.sha256(template_text.encode("utf-8")).hexdigest()[:12], 16)
        rng = random.Random(seed ^ digest)
        if strategy in {"exhaustive_random", "cartesian"}:
            pairs = [(a, b) for a in left for b in right if a != b]
            if strategy == "exhaustive_random":
                rng.shuffle(pairs)
            return pairs
        waves = round_robin_waves(left, right, rng, randomize=strategy in {"diverse_random", "cross_dataset"})
        if strategy == "diverse_random":
            # round_robin_waves is already randomized; stable length sorting simply makes the first
            # wave use as many distinct fields as possible when same-id collisions were skipped.
            waves = sorted(waves, key=len, reverse=True)
        if strategy == "cross_dataset":
            # Preserve no-repeat waves, but put the waves with the most cross-dataset bindings first.
            # This is meaningful whenever field metadata includes dataset_id; unknown/custom fields
            # simply receive neither a bonus nor a penalty.
            decorated = []
            for i, wave in enumerate(waves):
                cross = sum(1 for a, b in wave if datasets.get(a) and datasets.get(b) and datasets[a] != datasets[b])
                decorated.append((-cross, -len(wave), i, wave))
            waves = [x[-1] for x in sorted(decorated)]
        # A round-robin wave is the anti-repetition unit: field1 and field2 are each unique until
        # the smaller pool is exhausted. Across waves every concrete pair remains unique.
        out, seen_pairs = [], set()
        for wave in waves:
            for pair in wave:
                if pair not in seen_pairs:
                    seen_pairs.add(pair); out.append(pair)
        return out

    exprs, seen = [], set()
    # Validation depends on the template and each slot's field TYPE/reducer, not on which field of
    # that type fills it; one representative per shape is validated and its verdict reused.
    known = set(types)
    shape_of: dict[str, tuple] = {}

    def shape(template: str, bound: tuple) -> tuple:
        return (template,) + tuple(v.replace(fid, ("V" if types.get(fid) == "VECTOR" else "M") + ("" if fid in known else "?"))
                                   for fid, v in bound)
    binding_count = 0
    used_slot1, used_slot2 = set(), set()
    cross_dataset_bindings = 0
    # max_combos <= 0 means all field bindings, bounded by a safety ceiling. Expression fan-out has
    # its own higher ceiling and no longer steals the combination budget.
    COMBO_CEIL = 20000
    EXPR_CEIL = 100000
    mc = int(max_combos or 0)
    combo_cap = COMBO_CEIL if mc <= 0 else max(1, min(mc, COMBO_CEIL))
    truncated = False

    for t in [x for x in templates if x.strip()]:
        names = sorted({n for n, _ in _SLOT_RE.findall(t)})
        if not names:
            if t not in seen:
                seen.add(t); exprs.append(t); shape_of[t] = (t,)
            continue
        # The combination cap is PER TEMPLATE/TRANSFORMATION VARIANT, preserving the original
        # Template Studio semantics while changing what is counted from expressions to field bindings.
        template_bindings = 0
        template_seen: set[tuple[str, ...]] = set()
        if len(names) == 1:
            one_pool = list(pool_for(names[0]))
            if strategy in {"diverse_random", "cross_dataset", "exhaustive_random"}:
                digest = int(hashlib.sha256(t.encode("utf-8")).hexdigest()[:12], 16)
                random.Random(seed ^ digest).shuffle(one_pool)
            for fid in one_pool:
                if template_bindings >= combo_cap:
                    truncated = truncated or (mc > 0 and len(one_pool) > template_bindings)
                    break
                binding = (fid,)
                if binding in template_seen:
                    continue
                template_seen.add(binding); template_bindings += 1; binding_count += 1; used_slot1.add(fid)
                for v in variants(fid):
                    e = _SLOT_RE.sub(lambda m: v, t)
                    if e not in seen:
                        seen.add(e); exprs.append(e); shape_of[e] = shape(t, ((fid, v),))
                    if len(exprs) >= EXPR_CEIL:
                        truncated = True; break
                if len(exprs) >= EXPR_CEIL:
                    break
        else:
            pools = [list(pool_for(nm)) for nm in names]
            if len(names) == 2:
                combos = schedule_two(pools[0], pools[1], t)
            else:
                combos = [c for c in product(*pools) if len(set(c)) == len(c)]
                if strategy in {"diverse_random", "cross_dataset", "exhaustive_random"}:
                    digest = int(hashlib.sha256(t.encode("utf-8")).hexdigest()[:12], 16)
                    random.Random(seed ^ digest).shuffle(combos)
            for combo in combos:
                if template_bindings >= combo_cap:
                    truncated = truncated or (mc > 0 and len(combos) > template_bindings)
                    break
                binding = tuple(combo)
                if binding in template_seen:
                    continue
                template_seen.add(binding); template_bindings += 1; binding_count += 1
                if combo: used_slot1.add(combo[0])
                if len(combo) > 1: used_slot2.add(combo[1])
                if len(combo) > 1 and datasets.get(combo[0]) and datasets.get(combo[1]) and datasets[combo[0]] != datasets[combo[1]]:
                    cross_dataset_bindings += 1
                # Reducer fan-out happens AFTER a diversified field binding is chosen, so a single
                # VECTOR pair cannot consume the entire max-combinations budget.
                for reduced in product(*(variants(fid) for fid in combo)):
                    mapping = {names[i]: reduced[i] for i in range(len(names))}
                    e = _SLOT_RE.sub(lambda m: mapping[m.group(1)], t)
                    if e not in seen:
                        seen.add(e); exprs.append(e)
                        shape_of[e] = shape(t, tuple((combo[i], reduced[i]) for i in range(len(names))))
                    if len(exprs) >= EXPR_CEIL:
                        truncated = True; break
                if len(exprs) >= EXPR_CEIL:
                    break
        if len(exprs) >= EXPR_CEIL:
            break

    # Validate against ALL fields that can appear (field1 + field2 pools + any custom).
    val = _validator(fields, max_operators, multi_field)
    specs = _param_specs()
    arity_specs = _strict_arity_specs()
    verdicts: dict[tuple, tuple[bool, list]] = {}
    results = []
    for e in exprs:
        key = shape_of.get(e, (e,))
        if key not in verdicts:
            r = val.validate(e)
            extra = operator_issues(e, specs, arity_specs) if r.ok else []
            verdicts[key] = (r.ok and not extra, [i.code for i in r.issues] + [c for c, _ in extra])
        ok, issues = verdicts[key]
        results.append({"expr": e, "ok": ok, "issues": list(issues)})
    valid = sum(1 for x in results if x["ok"])
    # Rejections grouped by shape: one line per template/field-type combination instead of
    # thousands of identical rows.
    shape_counts: dict[tuple, int] = {}
    for e in exprs:
        key = shape_of.get(e, (e,)); shape_counts[key] = shape_counts.get(key, 0) + 1
    rejections = sorted(({"template": key[0], "slots": list(key[1:]), "count": shape_counts[key], "issues": verdicts[key][1]}
                         for key in verdicts if not verdicts[key][0]), key=lambda x: -x["count"])
    report_extra = {"rejection_groups": rejections[:50]}
    if only_valid:
        return {"valid": [x["expr"] for x in results if x["ok"]],
                "report": {"total": len(exprs), "valid": valid, "rejected": len(exprs) - valid, "truncated": truncated}}
    if sample and len(results) > sample:
        # Preview: totals cover every expansion; only a sample of rows travels to the browser.
        report_extra.update(sampled=True, returned=int(sample))
        exprs, results = exprs[:int(sample)], results[:int(sample)]
    return {"expressions": exprs, "results": results, **report_extra,
            "report": {"total": sum(shape_counts.values()), "valid": valid, "rejected": sum(shape_counts.values()) - valid,
                       "binding_combinations": binding_count, "combination_strategy": strategy,
                       "field_pool": len(pool1), "field2_pool": len(pool2),
                       "unique_field": len(used_slot1), "unique_field2": len(used_slot2),
                       "cross_dataset_bindings": cross_dataset_bindings, "random_seed": seed,
                       "truncated": truncated, "validated_shapes": len(verdicts)}}


def check_templates(templates: list, max_operators: int, multi_field: bool, vec_ops: list | None = None) -> dict:
    """Structure check for template lines before any field binding (Template Studio, as you type).

    Each line is validated with stand-in MATRIX fields; when vec_* reducers are configured it is also
    checked with a reduced VECTOR stand-in, because the reducer counts toward the operator limit.
    """
    stand_ins = [{"id": "slot_one", "type": "MATRIX"}, {"id": "slot_two", "type": "MATRIX"},
                 {"id": "slot_vec", "type": "VECTOR"}]
    val = _validator(stand_ins, max_operators, multi_field)
    specs = _param_specs(); arity_specs = _strict_arity_specs()
    reducer = (vec_ops or ["vec_avg"])[0]

    def verdict(expr: str) -> dict:
        r = val.validate(expr)
        extra = operator_issues(expr, specs, arity_specs) if r.ok else []
        try: count = _depth(_operators_in(expr))
        except Exception: count = None
        return {"ok": r.ok and not extra, "operators": count,
                "issues": [{"code": i.code, "message": i.message} for i in r.issues] + [{"code": c, "message": m} for c, m in extra]}

    lines = []
    for i, t in enumerate([x for x in templates if x.strip()]):
        names = {n for n, _ in _SLOT_RE.findall(t)}
        problems = []
        if not names:
            problems.append({"code": "NO_PLACEHOLDER", "message": "Add {field} where a datafield goes."})
        if multi_field and names and "field2" not in names:
            problems.append({"code": "NEEDS_FIELD2", "message": "Two-field mode needs both {field} and {field2}."})
        bound = _SLOT_RE.sub(lambda m: "slot_two" if m.group(1) == "field2" else "slot_one", t)
        matrix = verdict(bound)
        vector = verdict(_SLOT_RE.sub(lambda m: "slot_two" if m.group(1) == "field2" else f"{reducer}(slot_vec)", t)) if names else None
        # Stand-ins cannot know literal field ids written into a template (e.g. subtract({field}, close)),
        # so field-membership findings are advisory; structural problems block the preview.
        def advisory(issue):
            return issue["code"] in {"UNKNOWN_FIELD", "NO_PLACEHOLDER"} or (issue["code"] == "MULTI_FIELD" and "field2" not in names)
        issues = problems + matrix["issues"]
        blocking = [x for x in issues if not advisory(x)]
        lines.append({"line": i + 1, "template": t, "ok": not blocking, "operators": matrix["operators"],
                      "issues": blocking, "advisory": [x for x in issues if advisory(x)],
                      "vector_ok": None if vector is None else not [x for x in vector["issues"] if not advisory(x)],
                      "vector_issues": [] if vector is None else [x for x in vector["issues"] if not advisory(x)]})
    return {"lines": lines, "max_operators": _clamp_ops(max_operators),
            "ok": all(x["ok"] for x in lines), "bad": sum(1 for x in lines if not x["ok"])}


def explain_expression(*, expression, fields, region, delay, instrument) -> dict:
    """Plain-English economic rationale for ONE expression, grounded in its fields' meanings."""
    chain = L.default_chain(keymgr.get_preferred())
    if not chain:
        raise RuntimeError("No LLM providers set up. Add an API key in Settings.")
    field_ids = {f["id"] for f in fields if f.get("id")}
    fmap = {f["id"]: f for f in fields}
    desc = []
    for fid in sorted(set(_fields_in(expression, field_ids))):
        f = fmap.get(fid)
        if f:
            d = " ".join(str(f.get("description", "")).split()) or "(no description)"
            desc.append(f"  {fid} ({_field_nature(f)}): {d}")
    meta = (
        f"Explain this WorldQuant BRAIN FastExpr alpha to a researcher in plain English (region {region}, "
        f"delay {delay}, {instrument}): what economic signal it captures, why it might predict returns, how "
        "the operators transform the data, and its main risk/weakness. Be concrete, 4-6 sentences.\n"
        "=== DATAFIELDS USED ===\n" + ("\n".join(desc) or "(none named)") + "\n"
        "=== EXPRESSION ===\n" + str(expression) + "\n"
        "Return ONLY a JSON array containing EXACTLY ONE string: the explanation."
    )
    try:
        res = L.MultiLLM(chain).generate_list(meta, n=1)
        text = (res.expressions[0] if res.expressions else "").strip()
    except Exception as e:  # noqa: BLE001
        return {"error": f"Could not explain: {str(e).splitlines()[0][:160]}"}
    return {"explanation": text or "(no explanation returned)", "provider": res.provider, "model": res.model}


def suggest_field_picks(*, region, delay, instrument, universe, dataset_names, fields, categories,
                        max_operators, n, multi_field, progress) -> dict:
    """The LLM reads the fields' FULL descriptions + data nature and proposes N concrete,
    economically-motivated field+template picks for the user to SELECT — so the search starts from
    sensible combos, not a blind sweep. Each pick names the exact field id(s), a ready template, and
    a one-line reason. Only picks whose fields actually exist are returned."""
    chain = L.default_chain(keymgr.get_preferred())
    if not chain:
        raise RuntimeError("No LLM providers set up. Add an API key in Settings.")
    n_ops = _clamp_ops(max_operators)
    field_ids = {str(f.get("id")) for f in fields if f.get("id")}
    op_summary = operator_summary()
    try:
        from app.operators import service as opsvc
        op_examples = opsvc.reference_block("REGULAR")
    except Exception:
        op_examples = ""
    slot = ("Each pick uses TWO fields — {field} and {field2} — that interact meaningfully (ratio, spread, "
            "correlation, conditioning)." if multi_field
            else "Each pick uses ONE field — {field} — extracted deeply.")
    meta = (
        "You are choosing WHICH datafields are worth testing and HOW, for a WorldQuant BRAIN researcher.\n"
        f"Region {region}, delay {delay}, {instrument}. Datasets: {', '.join(dataset_names) or 'unspecified'}.\n"
        f"From the datafields below, propose {n} DISTINCT, economically-motivated ideas. {slot} Use AT MOST "
        f"{n_ops} operators (fewer when the idea is cleaner), MATCHED to each field's DATA NATURE (continuous/ratio -> rank/zscore/regression; "
        "count -> decay/sums; event/flag -> ts_count/hump/days_from_last_change or as a gate; group -> group_* "
        "only). Choose fields whose DESCRIPTION supports a real economic thesis; skip the rest.\n"
        "USE ONLY operators from the ATLAS below, with their EXACT signatures/arity — NEVER invent an operator "
        "or guess a signature. Pass named parameters as keywords; windows/groups are positional; groups are "
        "identifiers (industry/sector/…), never numbers. bucket() may build a group only inside a "
        "group_* group argument. Do not add vec_* here because VECTOR reduction is applied later.\n"
        f"=== OPERATORS (use ONLY these) ===\n{op_summary}\n{op_examples}"
        "=== DATAFIELDS (id (nature): description) ===\n" + _field_summary(fields, categories) + "\n"
        f"Return ONLY a JSON array of EXACTLY {n} strings, each EXACTLY of the form:\n"
        + ('"<field id>|<field2 id> | <template using {field} and {field2}> | <one-line rationale>".'
           if multi_field else
           '"<field id> | <template using {field}> | <one-line rationale>".')
    )
    progress(message=f"choosing {n} field ideas…")
    res = L.MultiLLM(chain).generate_list(meta, n=n)

    import re
    lo = {fid.lower(): fid for fid in field_ids}   # case-insensitive lookup -> canonical id

    def _canon(x):
        x = str(x).strip().strip("`\"' ").strip()
        return lo.get(x.lower())

    def _placeholderize(tmpl, f1, f2=None):
        # If the model wrote the CONCRETE expression (real field ids) instead of {field}/{field2},
        # turn it back into a template so it's usable.
        if f1 and "{field}" not in tmpl:
            tmpl = re.sub(r"(?<![\w.])" + re.escape(f1) + r"(?![\w.])", "{field}", tmpl, flags=re.IGNORECASE)
        if f2 and "{field2}" not in tmpl:
            tmpl = re.sub(r"(?<![\w.])" + re.escape(f2) + r"(?![\w.])", "{field2}", tmpl, flags=re.IGNORECASE)
        return tmpl

    picks = []
    for v in (res.expressions or []):
        parts = [p.strip() for p in str(v).split("|")]
        if multi_field:
            if len(parts) < 3:
                continue
            f1, f2, tmpl = _canon(parts[0]), _canon(parts[1]), parts[2]
            reason = parts[3] if len(parts) > 3 else ""
            if not f1 or not f2:
                continue
            tmpl = _placeholderize(tmpl, f1, f2)
            if "{field}" not in tmpl or "{field2}" not in tmpl:
                continue
            chosen = [f1, f2]
        else:
            if len(parts) < 2:
                continue
            f1, tmpl = _canon(parts[0]), parts[1]
            reason = parts[2] if len(parts) > 2 else ""
            if not f1:
                continue
            tmpl = _placeholderize(tmpl, f1)
            if "{field}" not in tmpl:
                continue
            chosen = [f1]
        picks.append({"fields": chosen, "template": tmpl, "reason": reason})
    return {"picks": picks, "provider": res.provider, "model": res.model,
            "raw": [] if picks else [str(x)[:160] for x in (res.expressions or [])[:4]]}


def suggest_templates(*, region, delay, instrument, universe, dataset_names, fields, categories,
                      max_operators, n, multi_field, progress, required_operators=None, seed=None) -> dict:
    chain = L.default_chain(keymgr.get_preferred())
    if not chain:
        raise RuntimeError("No LLM providers set up. Add an API key in Settings.")
    n_ops = _clamp_ops(max_operators)
    # The vec_* reducer added for VECTOR fields at expansion does not count toward the limit.
    limit = n_ops
    slot = ("Every template MUST contain BOTH {field} and {field2} (a two-field idea) — this is the "
            "MULTI-FIELD mode, so make the two placeholders interact meaningfully (ratio, spread, "
            "correlation, conditioning). Produce MANY structurally different two-field combinations."
            if multi_field
            else "Each template MUST contain {field} EXACTLY once and MUST NOT contain {field2}.")
    op_summary = operator_summary()
    try:
        from app.operators import service as opsvc
        op_examples = opsvc.reference_block("REGULAR")
    except Exception:
        op_examples = ""
    import random as _random
    plan = _template_plan(n, seed=_random.SystemRandom().getrandbits(32) if seed is None else int(seed),
                          required=[str(x) for x in (required_operators or []) if str(x).strip()] or None,
                          region=region, delay=delay)
    # Rotating roles: complex operators first (least used in earlier suggestions), arithmetic and
    # logical mechanisms alternate, and scaling/normalisation finishes - so suggestions stop
    # repeating the same handful of operators.
    plan_text = ("=== OPERATOR PLAN (one line per template, in order) ===\n"
                 + ("Every template MUST use at least one of these operators: " + ", ".join(required_operators) + ".\n" if required_operators else "")
                 + "\n".join(f"  {i + 1}. core {x['core']} - mechanism via {x['kind']} operator {x['mechanism']} - finish with {x['finish']} "
                              "(scaling/normalisation) when the operator limit allows" for i, x in enumerate(plan))
                 + "\nBuild template i around its core operator; use the mechanism operator to express a real spread, ratio, "
                 "interaction, regime gate or condition; you may swap the finish for another scaler. Prefer the complex core "
                 "over simpler substitutes.\n")
    meta = (
        "Design reusable WorldQuant FastExpr alpha TEMPLATES.\n"
        f"Region {region}, universe {universe}, delay {delay}, {instrument}. Datasets: {', '.join(dataset_names) or 'unspecified'}.\n"
        f"Propose {n} templates. {slot} Use AT MOST {limit} operators per template (count every function call)"
        + ". Use fewer whenever the idea is cleaner, and vary depth across the set: include short 1-2 operator "
        "templates as well as deeper ones. Never add an operator just to reach the limit.\n"
        "CRITICAL: a template is an abstract pattern, so use ONLY the literal placeholders {field}"
        + (" and {field2}" if multi_field else "") + " where a datafield goes. NEVER write an actual "
        "field id, dataset name, or any concrete data value in a template — placeholders only.\n"
        "NO FILLER ARITHMETIC: never pad a template with identity operations — no '* 1', '+ 0', '/ 1', "
        "'- 0', '0 *', '1 /'. Every arithmetic operator must CHANGE the signal (a real ratio, spread, or "
        "sum of two DIFFERENT transformed terms), otherwise use none.\n"
        "PASS NAMED PARAMETERS AS KEYWORDS (e.g. keep(x, f, period=5), ts_decay_linear(x, 20, dense=false)); "
        "windows/groups are positional; groups are identifiers (industry/sector/…), never numbers.\n"
        "DIVERSIFY: every template a DIFFERENT economic idea AND operator family. bucket() is allowed only "
        "as a group_* group argument. Do not use vec_* here (the placeholder is substituted with an already-reduced field, so VECTOR handling is "
        "applied at expansion time).\n"
        f"=== OPERATORS ===\n{op_summary}\n{op_examples}"
        f"=== DATAFIELDS (for context only — do NOT put these ids in a template) ===\n{_field_summary(fields, categories)}\n"
        + plan_text +
        "Return ONLY a JSON array of template strings using placeholders only.")
    progress(message="suggesting templates…")
    res = L.MultiLLM(chain).generate_list(meta, n=n)
    import re as _re
    banned = _re.compile(r"\bbucket\s*\(|\bvec_[A-Za-z0-9_]*\s*\(", _re.IGNORECASE)
    # identity arithmetic: `* 1`, `+ 0`, `/ 1`, `- 0`, `0 *`, `1 /` and similar padding
    filler = _re.compile(r"([*/+\-]\s*[01](?![.\d])|(?<![.\d])[01]\s*[*/])")
    field_ids = {str(f.get("id")) for f in fields if f.get("id")}

    def literal_free(t: str) -> bool:
        toks = set(_re.findall(r"[A-Za-z_][A-Za-z0-9_]*", t))
        return not (toks & field_ids)

    def operator_count(t: str) -> int:
        try:
            return _depth(_operators_in(t.replace("{field2}", "slot_two").replace("{field}", "slot_one")))
        except Exception:
            return 0

    need2 = "{field2}" if multi_field else None
    tmpls = [t.strip() for t in res.expressions
             if "{field}" in t and (need2 is None or need2 in t)
             and not banned.search(t) and not filler.search(t) and literal_free(t)
             and operator_count(t) <= limit]
    kept = tmpls[:max(1, n * 2)]
    try:   # remember which operators were suggested so the next request rotates to others
        used = {o for t in kept for o in _operators_in(t.replace("{field2}", "slot_two").replace("{field}", "slot_one"))}
        record_usage("templates", sorted(used), [])
    except Exception:
        pass
    return {"templates": kept, "provider": res.provider, "model": res.model, "plan": plan}


_SCALERS = ("rank", "zscore", "scale", "normalize", "winsorize", "sigmoid", "tanh", "quantile", "truncate", "scale_down",
            "group_rank", "group_zscore", "group_neutralize", "group_scale", "group_normalize")
_ARITHMETIC = ("add", "subtract", "multiply", "divide", "power", "signed_power", "log", "s_log_1p", "sqrt", "abs", "sign",
               "inverse", "reverse", "max", "min")
_LOGICAL = ("if_else", "trade_when", "greater", "less", "greater_equal", "less_equal", "equal", "not_equal", "and", "or", "not", "keep")
_COMPLEX_HINTS = ("regression", "corr", "covariance", "proj", "neut", "skew", "kurt", "entropy", "triple", "multi_", "hump",
                  "kth", "decay", "quantile", "arg_", "av_diff", "backfill", "ir", "min_max", "product", "last_diff", "days_from")


def _operator_complexity(op: dict) -> float:
    """Heuristic richness of an operator: more inputs/settings and model-like behaviour score higher."""
    name = str(op.get("name") or "")
    params = [p for p in (op.get("params") or []) if str(p.get("name") or "") not in {"..", "..."}]
    inputs = sum(1 for p in params if str(p.get("semantic_role") or "") in {"", "input"} and str(p.get("kind") or "positional") != "keyword")
    score = len(params) + 1.5 * inputs + 2.5 * sum(1 for h in _COMPLEX_HINTS if h in name)
    if name in _SCALERS or name in _ARITHMETIC or name in _LOGICAL:
        score -= 4
    return score


def _template_plan(n: int, *, seed: int, required: list[str] | None = None, region: str = "", delay=None) -> list[dict]:
    """Per-template operator roles: a complex core (least used in earlier suggestions first), an
    arithmetic or logical mechanism (alternating) and a scaling/normalisation finish."""
    import random
    from app.generation import operator_plan as P
    rng = random.Random(seed)
    catalog = {str(x.get("name")): x for x in _regular_operator_catalog() if x.get("name")}
    used = usage_snapshot("templates").get("operators", {})
    if required:
        cores = [o for o in required if o in catalog] or list(required)
    else:
        cores = [o for o in catalog if not o.startswith("vec_") and o not in P._NOT_CORE
                 and o not in _SCALERS and o not in _ARITHMETIC and o not in _LOGICAL]
        try:
            from app.insights.learning import operator_priors
            lift = {o: x["lift"] for o, x in operator_priors(region, delay).items() if x["n"] >= 5}
        except Exception:
            lift = {}
        cores.sort(key=lambda o: (used.get(o, 0), -round(lift.get(o, 1.0), 1), -_operator_complexity(catalog[o]), rng.random()))
    arithmetic = [o for o in _ARITHMETIC if o in catalog] or ["subtract"]
    logical = [o for o in ("if_else", "trade_when", "greater", "less") if o in catalog] or ["if_else"]
    scalers = [o for o in _SCALERS if o in catalog] or ["rank"]
    for pool in (arithmetic, logical, scalers):
        pool.sort(key=lambda o: (used.get(o, 0), rng.random()))
    plan = []
    for i in range(max(1, n)):
        mechanism = (arithmetic if i % 2 == 0 else logical)[(i // 2) % len(arithmetic if i % 2 == 0 else logical)]
        plan.append({"core": cores[i % len(cores)], "mechanism": mechanism,
                     "kind": "arithmetic" if i % 2 == 0 else "logical", "finish": scalers[i % len(scalers)]})
    return plan


def templates_from_operators(operators: list[str], max_operators: int, multi_field: bool, n: int = 24,
                             seed: int | None = None) -> dict:
    """Compose templates from operators the user picked (Template Studio operator panel).

    Each picked operator is applied to {field}; picked operators are then nested in every order,
    combined through arithmetic (spread, ratio, product) and logical (gated, conditional) mechanisms,
    and finished with scaling/normalisation when the operator limit allows. Every template passes the
    live structure check before it is returned.
    """
    import itertools, random
    rng = random.Random(random.SystemRandom().getrandbits(32) if seed is None else seed)
    catalog = {str(x.get("name")): x for x in _regular_operator_catalog() if x.get("name")}
    picked = [o for o in dict.fromkeys(str(x).strip() for x in operators) if o in catalog]
    if not picked:
        return {"templates": [], "error": "Pick at least one known operator."}
    available = set(catalog); reducers = [x for x in sorted(available) if x.startswith("vec_")]
    max_ops = _clamp_ops(max_operators)

    def apply(op: str, inner: str, other: str | None = None) -> str | None:
        return _atlas_direct_expression(catalog[op], {"id": inner, "type": "MATRIX"},
                                        {"id": other or inner, "type": "MATRIX"}, available, reducers, rng)

    singles = {op: apply(op, "{field}", "{field2}" if multi_field else None) for op in picked}
    singles2 = {op: apply(op, "{field2}") for op in picked} if multi_field else singles
    candidates: list[str] = [x for x in singles.values() if x]
    for size in range(2, min(len(picked), max_ops) + 1):           # nest picked operators in every order
        for order in itertools.permutations(picked, size):
            expr = "{field}"
            for op in order:
                expr = apply(op, expr, "{field2}" if multi_field and op == order[0] else None) or expr
            candidates.append(expr)
    pairs = list(itertools.product(picked, picked))
    rng.shuffle(pairs)
    for a, b in pairs[:12]:                                         # arithmetic and logical mechanisms
        left, right = singles.get(a), singles2.get(b)
        if not left or not right or (left == right and not multi_field):
            continue
        for template in (f"subtract({left}, {right})", f"divide({left}, add(abs({right}), 1))", f"multiply({left}, sign({right}))",
                         f"if_else(greater({left}, 0), {right}, -({right}))", f"trade_when(greater({left}, 0), {right}, -1)"):
            if template.split("(")[0] in available:
                candidates.append(template)
    finished = []
    for expr in candidates:                                          # scaling / normalisation finish
        for scaler in ("rank", "zscore", "group_neutralize"):
            if scaler in available and not expr.startswith(scaler + "("):
                finished.append(f"group_neutralize({expr}, subindustry)" if scaler == "group_neutralize" else f"{scaler}({expr})")
    pool = list(dict.fromkeys(candidates + finished))
    check = check_templates(pool, max_operators, multi_field, ["vec_avg"])
    ok = [line for line in check["lines"] if line["ok"] and (not multi_field or "{field2}" in line["template"])]

    def richness(line):
        ops = _operators_in(line["template"].replace("{field2}", "slot_two").replace("{field}", "slot_one"))
        return (-sum(1 for o in set(ops) if o in picked), -(line["operators"] or 0), -sum(_operator_complexity(catalog[o]) for o in set(ops) if o in catalog))
    ok.sort(key=richness)
    chosen, seen_shapes = [], set()
    for line in ok:
        shape = re.sub(r"\d+", "N", line["template"])
        if shape in seen_shapes:
            continue
        seen_shapes.add(shape); chosen.append({"template": line["template"], "operators": line["operators"]})
        if len(chosen) >= n:
            break
    return {"templates": chosen, "picked": picked, "considered": len(pool)}


def operator_summary() -> str:
    """Compact REGULAR-operator reference (name + signature) other LLM screens can inject so
    the model only uses operators that actually exist with correct arity."""
    ops = engine.operators_df()
    scoped = ops[ops["scope"] == "REGULAR"] if ("scope" in ops.columns and (ops["scope"] == "REGULAR").any()) else ops
    return wqb_llm._build_operator_summary(scoped)


def operators_list() -> list:
    reg = _registry("REGULAR")
    return [{"name": n, "min": s.min_args, "max": s.max_args, "params": s.param_names}
            for n, s in sorted(reg._sigs.items())]


def sandbox_validate(expr: str) -> dict:
    """Operator-sandbox check: validates syntax, operator existence/arity, keyword args and the
    semantic rules — but NOT field membership (any field name is allowed), so a user can test an
    operator's usage without first selecting matching datafields."""
    val = V.Validator(_registry("REGULAR"), known_fields=None, field_types={},
                      check_unknown_kwargs=True, require_single_field=False,
                      op_count_ignore_prefixes=("vec_",))
    r = val.validate(expr)
    extra = operator_issues(expr, _param_specs())
    ok = r.ok and not extra
    return {"ok": ok, "issues": [{"code": i.code, "message": i.message} for i in r.issues]
            + [{"code": c, "message": m} for c, m in extra]}


_TEMPLATIZE_SKIP = _GROUP_IDENTS | {"true", "false", "nan", "inf", "none"}


def _strip_vec_wrappers(s: str) -> str:
    """Unwrap any vec_*( … ) → its inner expression. A template must NOT carry vec_* operators —
    VECTOR fields get re-wrapped with the user's chosen vec op at EXPANSION time, so leaving one in
    the template double-wraps. Balanced-paren unwrap, repeated until none remain."""
    import re as _re
    pat = _re.compile(r"vec_[A-Za-z0-9_]+\s*\(", _re.IGNORECASE)
    while True:
        m = pat.search(s)
        if not m:
            return s
        start, open_i = m.start(), m.end() - 1
        depth, close = 0, -1
        for i in range(open_i, len(s)):
            if s[i] == "(":
                depth += 1
            elif s[i] == ")":
                depth -= 1
                if depth == 0:
                    close = i
                    break
        if close == -1:
            return s
        s = s[:start] + s[open_i + 1:close] + s[close + 1:]


def templatize(expr: str) -> dict:
    """Turn a concrete expression back into a TEMPLATE: replace each datafield with {field}/
    {field2}/… placeholders, and map each field to its dataset (from the knowledge DB) so the user
    knows which dataset to retry with. Operators, group identifiers and numbers are left alone.
    vec_* wrappers are stripped (re-applied at expansion time)."""
    import re as _re
    expr = _strip_vec_wrappers(str(expr))
    try:
        ast = V.parse(expr)
    except Exception:
        return {"template": expr, "fields": [], "datasets": [], "multi": False, "error": "could not parse"}
    # Operators are Call.name strings (not Ident nodes), so any Ident here is a datafield, a group
    # identifier or a literal — no operator list / network needed.
    names, stack = [], [ast]
    while stack:
        n = stack.pop()
        if isinstance(n, V.Ident):
            nm = n.name
            if nm.lower() not in _TEMPLATIZE_SKIP:
                names.append(nm)
        elif isinstance(n, V.Call):
            stack.extend(n.args)
        elif isinstance(n, V.KwArg):
            stack.append(n.value)
        elif isinstance(n, V.Unary):
            stack.append(n.operand)
        elif isinstance(n, V.BinOp):
            stack.extend([n.left, n.right])
        elif isinstance(n, V.Seq):
            stack.extend(n.statements)
    distinct = list(dict.fromkeys(names))
    mapping = {f: ("{field}" if i == 0 else "{field2}" if i == 1 else "{field%d}" % (i + 1))
               for i, f in enumerate(distinct)}
    template = expr
    for f, ph in mapping.items():
        template = _re.sub(r"(?<![\w.])" + _re.escape(f) + r"(?![\w])", ph, template)

    from app.db.base import SessionLocal
    from app.db import models as M
    from sqlalchemy import select
    fields_out = []
    with SessionLocal() as db:
        for f in distinct:
            row = db.scalar(select(M.Field).where(M.Field.field_id == f))
            fields_out.append({"id": f, "dataset_id": (row.dataset_id if row else ""), "type": (row.type if row else "MATRIX")})
    return {"template": template, "fields": fields_out, "multi": len(distinct) > 1,
            "datasets": list(dict.fromkeys(x["dataset_id"] for x in fields_out if x["dataset_id"]))}


# ── prompt library ───────────────────────────────────────────────────────────────────

def save_template_asset(payload: dict) -> dict:
    name = str(payload.get("name") or "Untitled template").strip()[:200]
    text = str(payload.get("template_text") or "").strip()
    if not text: raise ValueError("Template text is required.")
    with SessionLocal() as db:
        row = db.scalar(select(M.TemplateAsset).where(M.TemplateAsset.name == name))
        if not row:
            row = M.TemplateAsset(name=name); db.add(row); db.flush()
        revision = int(db.scalar(select(func.max(M.TemplateRevision.revision)).where(M.TemplateRevision.asset_id == row.id)) or 0) + 1
        row.template_text=text; row.nugget=str(payload.get("nugget") or "")
        row.context_json=json.dumps(payload.get("context") or {}); row.updated_at=time.time()
        db.add(M.TemplateRevision(asset_id=row.id,revision=revision,template_text=text,nugget=row.nugget,context_json=row.context_json))
        db.commit(); db.refresh(row)
        return {"id": row.id, "name": row.name, "revision": revision}


def list_template_assets(limit: int = 100) -> list[dict]:
    with SessionLocal() as db:
        rows = db.scalars(select(M.TemplateAsset).order_by(desc(M.TemplateAsset.updated_at)).limit(limit)).all()
        versions={x.id:int(db.scalar(select(func.max(M.TemplateRevision.revision)).where(M.TemplateRevision.asset_id==x.id)) or 1) for x in rows}
    return [{"id": x.id, "name": x.name, "template_text": x.template_text, "nugget": x.nugget,
             "context": json.loads(x.context_json or "{}"), "updated_at": x.updated_at,"revision":versions[x.id]} for x in rows]


def template_revisions(asset_id:int)->list[dict]:
    with SessionLocal() as db:
        rows=db.scalars(select(M.TemplateRevision).where(M.TemplateRevision.asset_id==asset_id).order_by(desc(M.TemplateRevision.revision))).all()
    return [{"id":x.id,"revision":x.revision,"created_at":x.created_at,"template_text":x.template_text,
             "nugget":x.nugget,"context":json.loads(x.context_json or "{}")} for x in rows]



def template_slot_ir(template_text: str) -> dict:
    """Compile a template into a small typed slot IR.

    Placeholders are replaced with synthetic identifiers, parsed by the same FastExpr parser,
    then each occurrence is annotated with its structural role.  This deliberately stays
    conservative: a slot under vec_* requires VECTOR input; every other data slot accepts
    MATRIX/SCALAR and VECTOR only through an explicit vec_* reducer at expansion time.
    """
    import re
    placeholders=list(dict.fromkeys(re.findall(r"\{(field\d*)(?::([A-Za-z_][A-Za-z0-9_]*))?\}", template_text or "")))
    names=[x[0] for x in placeholders]
    if not names:
        return {"version":"typed-template-v1","valid":False,"error":"no field slots","slots":[],"operators":[]}
    synthetic={name:f"__ace_slot_{name}" for name in names}
    rendered=str(template_text)
    for name in names:
        rendered=re.sub(r"\{"+re.escape(name)+r"(?::[A-Za-z_][A-Za-z0-9_]*)?\}", synthetic[name], rendered)
    try:
        root=V.parse(rendered)
    except Exception as exc:
        return {"version":"typed-template-v1","valid":False,"error":str(exc),"slots":[],"operators":[]}
    slots={name:{"name":name,"placeholder":"{"+name+"}","occurrences":0,"required_types":set(),"roles":set(),"operator_paths":[]} for name in names}
    operators=[]
    group_arg_names={"group","group1","group2","by"}
    def walk(node, ancestors=(), parent=None, arg_index=None):
        if isinstance(node,V.Call):
            operators.append(node.name)
            for i,a in enumerate(node.args): walk(a,ancestors+(node.name,),node,i)
        elif isinstance(node,V.KwArg):
            walk(node.value,ancestors,parent,node.name)
        elif isinstance(node,V.Unary): walk(node.operand,ancestors,parent,arg_index)
        elif isinstance(node,V.BinOp): walk(node.left,ancestors,parent,"left"); walk(node.right,ancestors,parent,"right")
        elif isinstance(node,V.Seq):
            for i,x in enumerate(node.statements): walk(x,ancestors,parent,i)
        elif isinstance(node,V.Ident):
            for name,syn in synthetic.items():
                if node.name!=syn: continue
                d=slots[name]; d["occurrences"]+=1; d["operator_paths"].append(list(ancestors))
                pname=(parent.name.lower() if isinstance(parent,V.Call) else "")
                if pname.startswith("vec_"):
                    d["required_types"].add("VECTOR"); d["roles"].add("vector-input")
                elif isinstance(arg_index,str) and arg_index.lower() in group_arg_names:
                    d["required_types"].add("GROUP"); d["roles"].add("group")
                else:
                    d["required_types"].add("MATRIX_OR_SCALAR"); d["roles"].add("signal-input")
    walk(root)
    out=[]
    for name in names:
        d=slots[name]
        out.append({**d,"required_types":sorted(d["required_types"]),"roles":sorted(d["roles"])})
    return {"version":"typed-template-v1","valid":True,"slots":out,"operators":list(dict.fromkeys(operators)),
            "multi_field":len(names)>1,"rendered_for_parser":rendered}


def _beta_summary(successes: float, failures: float, prior_a: float=1.0, prior_b: float=1.0) -> dict:
    a=prior_a+max(0.0,float(successes)); b=prior_b+max(0.0,float(failures)); n=a+b
    mean=a/n
    var=(a*b)/((n*n)*(n+1)) if n>1 else 0.0
    sd=var**0.5
    return {"mean":mean,"sd":sd,"approx_90":[max(0.0,mean-1.645*sd),min(1.0,mean+1.645*sd)],"alpha":a,"beta":b}


def template_intelligence(asset_id: int) -> dict:
    """Typed IR + exact-revision downstream attribution for a saved template.

    Attribution is descriptive: proposals record the template asset/revision in payload_json;
    trials are joined by canonical candidate fingerprint.  Old proposals without this metadata
    are deliberately not guessed into a template bucket.
    """
    with SessionLocal() as db:
        asset=db.get(M.TemplateAsset,int(asset_id))
        if not asset: raise ValueError("No such template")
        revisions=db.scalars(select(M.TemplateRevision).where(M.TemplateRevision.asset_id==asset.id)
                             .order_by(M.TemplateRevision.revision)).all()
        events=db.scalars(select(M.ProposalEvent).where(M.ProposalEvent.strategy=="template")).all()
        trials={x.candidate_fingerprint:x for x in db.scalars(select(M.Trial).where(M.Trial.status=="done")).all()}
        ev_by_candidate={}
        for ev in db.scalars(select(M.Evidence)).all():
            ev_by_candidate.setdefault(ev.subject_fingerprint,[]).append(ev)
    rows=[]
    for rev in revisions:
        proposed=accepted=trialed=passed=robust=0; fitness=[]
        for e in events:
            try: payload=json.loads(e.payload_json or "{}")
            except Exception: payload={}
            if int(payload.get("template_asset_id") or 0)!=asset.id or int(payload.get("template_revision") or 0)!=rev.revision: continue
            proposed+=1; accepted+=int(bool(e.accepted))
            tr=trials.get(e.candidate_fingerprint)
            if tr:
                trialed+=1
                try:r=json.loads(tr.result_json or "{}")
                except Exception:r={}
                passed+=int(bool(r.get("passed") or r.get("passed_gate")))
                if r.get("fitness") is not None:
                    try:fitness.append(float(r["fitness"]))
                    except Exception:pass
                available={x.kind for x in ev_by_candidate.get(e.candidate_fingerprint,[]) if x.status=="available"}
                if {"baseline","settings_sensitivity","temporal_holdout"}.issubset(available): robust+=1
        posterior=_beta_summary(passed,max(0,trialed-passed))
        rows.append({"revision":rev.revision,"revision_id":rev.id,"created_at":rev.created_at,
                     "typed_ir":template_slot_ir(rev.template_text),"proposals":proposed,"accepted":accepted,
                     "trialed":trialed,"passed":passed,"robust_survivors":robust,
                     "mean_fitness":sum(fitness)/len(fitness) if fitness else None,"pass_posterior":posterior})
    return {"asset_id":asset.id,"name":asset.name,"current_revision":rows[-1]["revision"] if rows else 0,
            "current_ir":template_slot_ir(asset.template_text),"revisions":rows,
            "warning":"Revision yield is observational; templates are not randomly assigned to research contexts."}


def optimize_template_bindings(asset_id:int, fields:list[dict], *, region:str="", delay:int|None=None,
                               universe:str="", n:int=12, seed:int=0) -> dict:
    """Rank typed slot bindings using empirical field/co-field evidence + discrete TPE exploration."""
    from app.catalog import service as catalog
    from app.experiment_core.algorithms import TPEOptimizer
    with SessionLocal() as db:
        asset=db.get(M.TemplateAsset,int(asset_id))
        if not asset: raise ValueError("No such template")
        revision=int(db.scalar(select(func.max(M.TemplateRevision.revision)).where(M.TemplateRevision.asset_id==asset.id)) or 1)
    ir=template_slot_ir(asset.template_text)
    if not ir.get("valid"): return {"asset_id":asset_id,"typed_ir":ir,"bindings":[]}
    by_id={str(f.get("id")):f for f in fields if f.get("id")}
    if not by_id: return {"asset_id":asset_id,"typed_ir":ir,"bindings":[]}
    outcomes=catalog.field_outcomes(region=region,delay=delay,universe=universe,limit=1000)
    prior={x["field_id"]:x for x in outcomes.get("fields",[])}
    coprior={tuple(sorted(x["fields"])):x for x in outcomes.get("cofields",[])}
    spaces={}
    for slot in ir["slots"]:
        req=set(slot.get("required_types") or [])
        vals=[]
        for fid,f in by_id.items():
            typ=str(f.get("type") or "MATRIX").upper()
            if "GROUP" in req: continue
            if "VECTOR" in req and typ!="VECTOR": continue
            vals.append(fid)
        spaces[slot["name"]]=vals or list(by_id)
    if any(not v for v in spaces.values()): return {"asset_id":asset_id,"typed_ir":ir,"bindings":[]}
    tpe=TPEOptimizer(spaces,seed=seed)
    def score(params):
        fids=list(params.values()); scores=[]
        for f in fids:
            x=prior.get(f); scores.append(float(x.get("shrunk_pass_rate")) if x else float(outcomes.get("prior_pass_rate") or .1))
        base=sum(scores)/max(1,len(scores))
        if len(set(fids))>=2:
            pair=coprior.get(tuple(sorted(fids[:2])))
            if pair: base=.65*base+.35*float(pair.get("shrunk_pass_rate") or base)
        # discourage duplicate binding in a multi-field template unless no alternative exists
        if len(fids)>1 and len(set(fids))<len(fids): base*=.75
        return base
    # Warm TPE with individual high-evidence fields, then sample the discrete search space.
    import random
    rng=random.Random(seed); seen={}; budget=max(40,min(400,n*25))
    for _ in range(budget):
        params=tpe.suggest() if len(tpe.history)>=8 else {k:rng.choice(v) for k,v in spaces.items()}
        key=tuple(sorted(params.items()))
        if key in seen: continue
        sc=score(params); seen[key]=sc; tpe.observe(params,sc)
    ranked=sorted(seen.items(),key=lambda kv:kv[1],reverse=True)[:max(1,min(int(n),100))]
    bindings=[]
    for key,sc in ranked:
        params=dict(key); expr=asset.template_text
        # longest placeholder names first avoids {field} accidentally matching {field2}
        for slot,fid in sorted(params.items(),key=lambda kv:len(kv[0]),reverse=True):
            import re
            expr=re.sub(r"\{"+re.escape(slot)+r"(?::[A-Za-z_][A-Za-z0-9_]*)?\}",fid,expr)
        bindings.append({"slots":params,"score":round(sc,6),"expression":expr})
    return {"asset_id":asset.id,"revision":revision,"typed_ir":ir,"bindings":bindings,
            "context":{"region":region,"delay":delay,"universe":universe},
            "method":"typed discrete TPE over shrinkage-adjusted field/co-field outcome priors",
            "warning":"Binding scores are descriptive priors, not expected future returns."}


def prompt_intelligence(prompt_id:int) -> dict:
    """Exact prompt revision -> proposal -> normalized trial -> robust evidence attribution."""
    with SessionLocal() as db:
        prompt=db.get(M.Prompt,int(prompt_id))
        if not prompt: raise ValueError("No such prompt")
        revisions=db.scalars(select(M.PromptRevision).where(M.PromptRevision.prompt_id==prompt.id)
                             .order_by(M.PromptRevision.revision)).all()
        events=db.scalars(select(M.ProposalEvent).where(M.ProposalEvent.prompt_revision_id.in_([x.id for x in revisions] or [-1]))).all()
        trials={x.candidate_fingerprint:x for x in db.scalars(select(M.Trial).where(M.Trial.status=="done")).all()}
        evidence={}
        for x in db.scalars(select(M.Evidence)).all(): evidence.setdefault(x.subject_fingerprint,[]).append(x)
    by_rev={x.id:[] for x in revisions}
    for e in events: by_rev.setdefault(e.prompt_revision_id,[]).append(e)
    out=[]
    for rev in revisions:
        evs=by_rev.get(rev.id,[]); trialed=passed=robust=0; fits=[]; providers={}; strategies={}
        for e in evs:
            providers[f"{e.provider or 'unknown'}:{e.model or 'unknown'}"]=providers.get(f"{e.provider or 'unknown'}:{e.model or 'unknown'}",0)+1
            strategies[e.strategy or "unknown"]=strategies.get(e.strategy or "unknown",0)+1
            tr=trials.get(e.candidate_fingerprint)
            if not tr: continue
            trialed+=1
            try:r=json.loads(tr.result_json or "{}")
            except Exception:r={}
            passed+=int(bool(r.get("passed") or r.get("passed_gate")))
            if r.get("fitness") is not None:
                try:fits.append(float(r["fitness"]))
                except Exception:pass
            kinds={x.kind for x in evidence.get(e.candidate_fingerprint,[]) if x.status=="available"}
            if {"baseline","settings_sensitivity","temporal_holdout"}.issubset(kinds): robust+=1
        accepted=sum(int(bool(e.accepted)) for e in evs)
        out.append({"revision":rev.revision,"revision_id":rev.id,"created_at":rev.created_at,
                    "proposals":len(evs),"accepted":accepted,"trialed":trialed,"passed":passed,"robust_survivors":robust,
                    "acceptance_posterior":_beta_summary(accepted,len(evs)-accepted),
                    "trial_pass_posterior":_beta_summary(passed,max(0,trialed-passed)),
                    "mean_fitness":sum(fits)/len(fits) if fits else None,"providers":providers,"strategies":strategies})
    return {"prompt_id":prompt.id,"name":prompt.name,"scope":prompt.scope,"revisions":out,
            "warning":"Revision comparisons are observational because model/provider/context assignment is not randomized."}

def delete_template_asset(asset_id: int) -> bool:
    with SessionLocal() as db:
        row = db.get(M.TemplateAsset, asset_id)
        if not row: return False
        db.delete(row); db.commit(); return True

def list_prompts(scope: str = "") -> list:
    with SessionLocal() as db:
        q = select(M.Prompt).order_by(M.Prompt.created_at.desc())
        if scope:
            q = q.where(M.Prompt.scope == scope)
        rows = db.scalars(q.limit(100)).all()
        import json
        return [{"id": r.id, "name": r.name, "scope": r.scope, "category": r.category,
                 "region": r.region, "body": r.body, "created_at": r.created_at,
                 "datasets": json.loads(r.datasets_json or "[]")} for r in rows]


def delete_prompt(pid: int) -> None:
    with SessionLocal() as db:
        row = db.get(M.Prompt, pid)
        if row:
            db.delete(row)
            db.commit()


def clear_prompts() -> dict:
    """Delete ALL saved prompts."""
    with SessionLocal() as db:
        n = db.query(M.Prompt).delete()
        db.commit()
    return {"deleted": int(n or 0)}

# ── Operator-Atlas autonomous proposals ─────────────────────────────────────────────

_ATLAS_WINDOWS = (5, 10, 20, 60, 120, 252)
_ATLAS_GROUPS = ("subindustry", "industry", "sector", "market")


def _regular_operator_catalog() -> list[dict]:
    """Return the complete locally-known REGULAR operator catalog, including signatures.

    Operator Atlas is authoritative when it has been synchronized from BRAIN. Clean installs and
    tests fall back to the bundled REGULAR syntax seed, so AutoPilot never collapses to a tiny
    hard-coded operator list just because the database/network is unavailable.
    """
    from app.operators import service as opsvc
    try:
        rows = opsvc.list_ops("REGULAR")
        if rows:
            # Repair stale/partial Atlas parameter metadata from the bundled conservative signatures.
            # This does not replace healthy live signatures; it only supplies a minimum required-
            # argument contract when a local row incorrectly claims an input operator takes none.
            try:
                from app.operators.offline_seed import dataframe as offline_operator_dataframe
                fallback = {str(r.get("name") or "").strip(): str(r.get("definition") or "").strip()
                            for _, r in offline_operator_dataframe("REGULAR").iterrows()}
                repaired = []
                for raw in rows:
                    row = dict(raw)
                    name = str(row.get("name") or "").strip()
                    params = [dict(x) for x in (row.get("params") or [])]
                    live_required = sum(1 for p in params
                                        if str(p.get("name") or "").strip() not in {"..", "..."}
                                        and str(p.get("kind") or "positional") == "positional"
                                        and bool(p.get("required", True)))
                    fb_sig = fallback.get(name, "")
                    fb_params = opsvc._parse_definition(fb_sig) if fb_sig else []
                    fb_required = sum(1 for p in fb_params
                                      if str(p.get("name") or "").strip() not in {"..", "..."}
                                      and str(p.get("kind") or "positional") == "positional"
                                      and bool(p.get("required", True)))
                    if fb_required > live_required:
                        semantic = []
                        for p in fb_params:
                            nm = str(p.get("name") or "").lower()
                            role = (
                                "window" if nm in opsvc._WINDOW_PARAM_NAMES else
                                "group" if nm in opsvc._GROUP_PARAM_NAMES or "group" in nm else
                                "lag" if nm == "lag" else
                                "threshold" if nm in {"threshold", "limit", "lower", "upper"} else
                                "regression setting" if nm in {"rettype", "lambda"} else
                                "input"
                            )
                            p["semantic_role"] = role
                            semantic.append(role)
                        contract = opsvc._type_contract(name, fb_params)
                        row["params"] = contract["params"]
                        row["return_type"] = contract["return_type"]
                        row["semantic_roles"] = sorted(set(semantic))
                        row["contract_repaired_from_fallback"] = True
                    repaired.append(row)
                return repaired
            except Exception:
                return rows
    except Exception:
        pass
    try:
        from app.operators.offline_seed import dataframe as offline_operator_dataframe
        out = []
        for _, row in offline_operator_dataframe("REGULAR").iterrows():
            name = str(row.get("name") or "").strip()
            signature = str(row.get("definition") or "").strip()
            params = opsvc._parse_definition(signature)  # same canonical parser used by Operator Atlas
            semantic = []
            for raw in params:
                nm = str(raw.get("name") or "").lower()
                role = (
                    "window" if nm in opsvc._WINDOW_PARAM_NAMES else
                    "group" if nm in opsvc._GROUP_PARAM_NAMES or "group" in nm else
                    "lag" if nm == "lag" else
                    "threshold" if nm in {"threshold", "limit", "lower", "upper"} else
                    "regression setting" if nm in {"rettype", "lambda"} else
                    "input"
                )
                raw["semantic_role"] = role
                semantic.append(role)
            contract = opsvc._type_contract(name, params)
            out.append({
                "name": name,
                "scope": "REGULAR",
                "signature": signature,
                "params": contract["params"],
                "return_type": contract["return_type"],
                "semantic_roles": sorted(set(semantic)),
            })
        return out
    except Exception:
        return []


def _atlas_default_literal(param: dict, rng) -> str:
    name = str(param.get("name") or "").lower()
    role = str(param.get("semantic_role") or "").lower()
    default = str(param.get("default") or "").strip().translate(
        str.maketrans({"“": '"', "”": '"', "‘": "'", "’": "'"}))
    if role == "window" or name in {"d", "days", "window", "lookback", "period", "periods", "l", "length"}:
        return str(rng.choice(_ATLAS_WINDOWS))
    if role == "group" or name in {"group", "g", "by"}:
        return rng.choice(_ATLAS_GROUPS)
    if name == "k":
        return "5"
    if name in {"lag", "rettype", "constant"}:
        return "0"
    if name in {"lower"}:
        return "-1"
    if name in {"upper", "scale", "rate"}:
        return "1"
    if name in {"std"}:
        return "4"
    if name in {"threshold", "limit"}:
        return "0"
    if name in {"dense", "usestd"}:
        return "false"
    if default:
        return default
    return "1"


def _atlas_scalar_field(field: dict, reducers: list[str], rng) -> str | None:
    fid = str(field.get("id") or "").strip()
    if not fid:
        return None
    if str(field.get("type") or "MATRIX").upper() == "VECTOR":
        if not reducers:
            return None
        return f"{rng.choice(reducers)}({fid})"
    return fid


def _atlas_direct_expression(op: dict, primary: dict, secondary: dict, available: set[str], reducers: list[str], rng) -> str | None:
    """Construct one signature-aware expression that deliberately exercises *op*.

    It is intentionally conservative: the normal validator remains the final authority.  The goal
    is breadth over the complete REGULAR operator catalog without guessing positional/keyword
    shapes or feeding VECTOR fields into scalar operators.
    """
    name = str(op.get("name") or "").strip()
    if not name or name.startswith("group_cartesian_product"):
        return None
    params = [dict(x) for x in (op.get("params") or []) if str(x.get("name") or "") not in {"..", "..."}]
    base = _atlas_scalar_field(primary, reducers, rng)
    other = _atlas_scalar_field(secondary, reducers, rng)
    raw_primary = str(primary.get("id") or "")
    primary_is_vector = str(primary.get("type") or "MATRIX").upper() == "VECTOR"
    if not base:
        return None

    # Group-producing operators are useful as components, never as the final alpha.
    if name == "bucket":
        if "group_neutralize" not in available:
            return None
        return f'group_neutralize({base}, bucket(rank({base}), range="0,1,0.1"))'
    if name == "densify":
        if "group_neutralize" not in available:
            return None
        return f"group_neutralize({base}, densify(subindustry))"

    # Vector reducers must receive the raw vector field, not a scalarized expression.
    if name.startswith("vec_"):
        if not primary_is_vector:
            return None
        return f"{name}({raw_primary})"

    condition = f"greater({base}, 0)" if "greater" in available else f"not_equal({base}, 0)"

    def input_value(p: dict, input_index: int) -> str:
        nm = str(p.get("name") or "").lower()
        accepted = set(p.get("accepted_types") or ["ANY"])
        if "BOOL" in accepted:
            return condition
        if "NUMBER" in accepted:
            return _atlas_default_literal(p, rng)
        if "GROUP" in accepted:
            return rng.choice(_ATLAS_GROUPS)
        if "VECTOR" in accepted and primary_is_vector:
            return raw_primary
        if nm in {"condition", "cond", "trigger"}:
            return condition
        if nm in {"true_value", "alpha"}:
            return base
        if nm in {"false_value", "exit"}:
            return f"-({base})" if nm == "false_value" else "-1"
        if nm in {"weight", "w"}:
            return "1"
        if nm in {"x", "x1", "a", "y", "y1"} and input_index > 0:
            # Single-field mode can still construct a non-degenerate two-input operator by using a
            # transformed version of the same source field. Multi-field mode receives `other`.
            if other and other != base:
                return other
            # A varied same-field transform; always using ts_delay(x, 5) made it the most repeated
            # operator in large batches.
            lags = [t for t in ("ts_delay", "ts_mean", "ts_median", "ts_decay_linear", "ts_min", "ts_max", "ts_backfill")
                    if t in available]
            if lags:
                t = rng.choice(lags); w = rng.choice(_ATLAS_WINDOWS)
                return f"ts_decay_linear({base}, {w}, dense=false)" if t == "ts_decay_linear" else f"{t}({base}, {w})"
        return base

    args: list[str] = []
    input_index = 0
    for p in params:
        role = str(p.get("semantic_role") or "").lower()
        kind = str(p.get("kind") or "positional")
        nm = str(p.get("name") or "").strip()
        if not nm:
            continue
        accepted = set(p.get("accepted_types") or ["ANY"])
        if role == "group" or "GROUP" in accepted:
            value = rng.choice(_ATLAS_GROUPS)
        elif role in {"window", "lag", "threshold", "regression setting"} or "NUMBER" in accepted:
            value = _atlas_default_literal(p, rng)
        else:
            value = input_value(p, input_index)
            input_index += 1
        if kind == "keyword":
            # Keyword parameters in the live Operator Atlas are configuration arguments (rate,
            # dense, lag, rettype, k, bounds, etc.), not alpha inputs. Preserve the declared default
            # where available and otherwise use a role-aware literal; never feed a datafield merely
            # because the raw signature did not annotate the keyword's semantic role.
            args.append(f"{nm}={_atlas_default_literal(p, rng)}")
        else:
            args.append(value)

    # A few catalog operators intentionally have no field input. Tie them back to the candidate's
    # field so field diversity is still meaningful.
    call = f"{name}({', '.join(args)})"
    if not params:
        call = f"{name}()"
    if name == "ts_step" and "multiply" in available:
        call = f"multiply({base}, {call})"

    # Boolean results are components, not alpha outputs. Convert them into a scalar branch.
    if str(op.get("return_type") or "").upper() == "BOOL" or name in {"and", "or", "not", "equal", "not_equal", "greater", "greater_equal", "less", "less_equal"}:
        if "if_else" not in available:
            return None
        call = f"if_else({call}, {base}, -({base}))"
    return call


class _WindowRng:
    """Random source whose window draws come from the field's data-category lookbacks."""

    def __init__(self, rng, windows):
        self._rng, self._windows = rng, tuple(windows) or _ATLAS_WINDOWS

    def choice(self, seq):
        return self._rng.choice(self._windows if tuple(seq) == _ATLAS_WINDOWS else seq)

    def __getattr__(self, name):
        return getattr(self._rng, name)


# One-input wrappers that add a second, *different* operator family to a core idea.
_PLAN_WRAPPERS = {
    "rank": "rank({x})", "zscore": "zscore({x})", "winsorize": "winsorize({x}, std=4)",
    "group_rank": "group_rank({x}, {g})", "group_zscore": "group_zscore({x}, {g})",
    "group_neutralize": "group_neutralize({x}, {g})", "ts_decay_linear": "ts_decay_linear({x}, {w}, dense=false)",
    "ts_backfill": "ts_backfill({x}, {w})", "ts_mean": "ts_mean({x}, {w})", "ts_rank": "ts_rank({x}, {w})",
    "ts_zscore": "ts_zscore({x}, {w})", "ts_delta": "ts_delta({x}, {w})", "ts_sum": "ts_sum({x}, {w})",
    "sigmoid": "sigmoid({x})", "tanh": "tanh({x})", "s_log_1p": "s_log_1p({x})", "sign": "sign({x})",
}


def _depth(ops: list[str]) -> int:
    """Operator count as the validator applies max_operators: vec_* reducers are not counted."""
    return sum(1 for o in ops if not str(o).startswith("vec_"))


def _unary_helpers(catalog: list[dict]) -> list[str]:
    """Catalog operators that transform one signal (plus windows/groups/settings): safe wrappers."""
    from app.generation import operator_plan as P
    out = []
    for op in catalog:
        name = str(op.get("name") or "")
        if not name or name.startswith("vec_") or name in P._NOT_CORE or P.family(name) == "conditional":
            continue
        if str(op.get("return_type") or "").upper() == "BOOL":
            continue
        inputs = 0
        for p in op.get("params") or []:
            nm = str(p.get("name") or "")
            if nm in {"..", "..."}:
                inputs = 99; break
            role = str(p.get("semantic_role") or "").lower()
            accepted = set(p.get("accepted_types") or ["ANY"])
            if str(p.get("kind") or "positional") == "keyword":
                continue
            if role in {"window", "lag", "group", "threshold", "regression setting"} or accepted <= {"NUMBER", "GROUP"}:
                continue
            inputs += 1
        if inputs == 1:
            out.append(name)
    return sorted(out)


def _plan_expressions(fields: list[dict], mode: str, max_operators: int, n: int, seed: int,
                      fill: bool = False, boost: set[str] | None = None) -> list[str]:
    """Data-aware composition: each slot's core operator, field and windows come from the plan.

    Supporting operators come from every one-input transform in the catalog, least-used first, so
    helpers do not repeat across the batch. ``fill`` builds every expression with exactly
    ``max_operators`` operators (Alpha Lab); otherwise depth varies from 1 to the maximum.
    """
    import random
    from collections import Counter
    from app.generation import operator_plan as P
    catalog = [x for x in _regular_operator_catalog() if str(x.get("scope") or "REGULAR").upper() == "REGULAR"]
    if not catalog or not fields:
        return []
    by_name = {str(x.get("name") or ""): x for x in catalog}
    available = set(by_name)
    reducers = [x for x in sorted(available) if x.startswith("vec_")]
    helpers = _unary_helpers(catalog)
    field_by = {str(f.get("id")): f for f in fields if f.get("id")}
    rng = random.Random(int(seed) & 0xFFFFFFFF)
    max_ops = _clamp_ops(max_operators)
    usage: Counter = Counter()
    out: list[str] = []
    seen: set[str] = set()
    for slot in P.build_schedule(available, fields, max(1, int(n)), seed=seed, mode=mode, boost=boost):
        primary = field_by.get(slot["field"])
        secondary = field_by.get(slot["partner"] or "") or primary
        wrng = _WindowRng(rng, slot["windows"])
        expr = _atlas_direct_expression(by_name[slot["operator"]], primary, secondary, available, reducers, wrng)
        if not expr:
            continue
        ops = _operators_in(expr)
        usage.update(ops)
        target = max_ops if fill else rng.randint(1, max_ops)
        prof = P.profile(primary)
        liked = set(slot["companions"])
        for _ in range(12):
            if _depth(ops) >= target:
                break
            pool = [h for h in helpers if h not in ops and (_depth(ops) > 1 or P.compatible(h, prof))]
            if not pool:
                break
            low = min(usage[h] for h in pool)
            fresh = [h for h in pool if usage[h] == low]
            choice = rng.choice([h for h in fresh if h in liked] or fresh)
            usage[choice] += 1               # count attempts too, so a failing helper is not retried first
            wrapped = _atlas_direct_expression(by_name[choice], {"id": expr, "type": "MATRIX"},
                                               {"id": expr, "type": "MATRIX"}, available, reducers, wrng)
            if not wrapped:
                continue
            new_ops = _operators_in(wrapped)
            if _depth(new_ops) > target:
                continue
            expr, ops = wrapped, new_ops
        if expr not in seen and _depth(ops) <= max_ops:
            seen.add(expr); out.append(expr)
    return out


def _operator_atlas_proposals(fields: list[dict], mode: str, max_operators: int, n: int, seed: int = 731,
                              boost: set[str] | None = None) -> list[str]:
    """Generate candidates across the *complete* available REGULAR Operator Atlas.

    The operator plan pairs each field with operators that fit its data nature (values, counts,
    sparse events, vectors) and data family (analyst, fundamental, price-volume, news, options,
    model). Every operator family is visited and no compatible operator repeats before the rest
    have been used. `max_operators` is a ceiling: candidates have one to N operators.
    """
    import random
    rng = random.Random(int(seed or 0) ^ 0xA710)
    catalog = [x for x in _regular_operator_catalog() if str(x.get("scope") or "REGULAR").upper() == "REGULAR"]
    if not catalog or not fields:
        return []
    target = max(int(n or 0), len(catalog), len(fields))
    out = _plan_expressions(fields, mode, max_operators, target * 2, seed=rng.getrandbits(32), boost=boost)
    # Deeper variants of the same ideas keep 1..N operator structures in the pool.
    max_ops = _clamp_ops(max_operators)
    from app.generation import operator_plan as P
    deeper = []
    for expr in out[:target]:
        if len(_operators_in(expr)) >= max_ops:
            continue
        wraps = [w for w in ("rank", "group_neutralize", "ts_decay_linear", "winsorize") if w not in _operators_in(expr)]
        if wraps:
            w = rng.choice(wraps)
            deeper.append(_PLAN_WRAPPERS[w].format(x=expr, g=rng.choice(_ATLAS_GROUPS), w=rng.choice((5, 10, 20))))
    return list(dict.fromkeys(out + deeper))[:max(target * 4, target)]

# ── Adaptive proposal ensemble ──────────────────────────────────────────────────────

def _grammar_proposals(fields: list[dict], mode: str, n: int, windows=(5,10,20,60,120), seed: int | None = None,
                       max_operators: int = 3, fill: bool = False, boost: set[str] | None = None) -> list[str]:
    """Typed, data-aware baseline drawn from the operator plan.

    It used to repeat five fixed operators for every field, which made large runs look like a few
    operators over and over. Now each candidate's core operator fits the field's data nature and
    family and rotates through every operator family; a fresh seed gives a fresh order each run.
    """
    import random
    seed = random.SystemRandom().getrandbits(32) if seed is None else seed
    return _plan_expressions(fields, mode, max_operators, max(n * 4, n), seed=seed, fill=fill, boost=boost)


def _enumeration_proposals(fields: list[dict], mode: str, n: int) -> list[str]:
    """Enumerate every data-compatible core operator for every field (one category window each).

    Deterministic and exhaustive over the compatible catalog rather than a five-operator
    neighbourhood; validation remains the final authority on account-specific signatures.
    """
    import random
    from app.generation import operator_plan as P
    catalog = [x for x in _regular_operator_catalog() if str(x.get("scope") or "REGULAR").upper() == "REGULAR"]
    if not catalog or not fields:
        return []
    by_name = {str(x.get("name") or ""): x for x in catalog}
    available = set(by_name)
    reducers = [x for x in sorted(available) if x.startswith("vec_")]
    ordered = sorted((f for f in fields if f.get("id")), key=lambda x: str(x.get("id")))
    per_field = []
    for i, f in enumerate(ordered):
        prof = P.profile(f)
        partner = ordered[(i + 1) % len(ordered)] if mode == "multi" and len(ordered) > 1 else f
        rng = random.Random(i); rows = []
        for name in sorted(available):
            if not P.compatible(name, prof):
                continue
            expr = _atlas_direct_expression(by_name[name], f, partner, available, reducers, _WindowRng(rng, prof["windows"]))
            if expr:
                rows.append(expr)
        per_field.append(rows)
    # Interleave fields so a truncated list still covers every field.
    out = [rows[k] for k in range(max(map(len, per_field), default=0)) for rows in per_field if k < len(rows)]
    return list(dict.fromkeys(out))[:max(n * 6, n)]


def _template_proposal_records(fields:list[dict], mode:str, max_operators:int, n:int)->list[dict]:
    """Expand saved templates while retaining exact asset/revision provenance."""
    try:
        assets=list_template_assets(100)
        ids=[str(f.get("id")) for f in fields if f.get("id")]
        if not assets or not ids:return []
        out=[];seen=set()
        per=max(8,int(max(1,n)*3/max(1,len(assets))))
        for asset in assets:
            text=asset.get("template_text") or ""
            if not text:continue
            expanded=expand_templates([text],ids,fields,["vec_avg","vec_max","vec_min","vec_norm"],max_operators,
                                      mode=="multi",max_combos=per,field2_ids=ids)
            rows=expanded.get("valid",expanded.get("expressions",[])) if isinstance(expanded,dict) else expanded
            for x in rows:
                expr=x.get("expr",x) if isinstance(x,dict) else x
                if not expr or expr in seen:continue
                seen.add(expr);out.append({"expr":expr,"template_asset_id":asset.get("id"),
                                           "template_revision":asset.get("revision"),"template_name":asset.get("name")})
                if len(out)>=max(n*4,n):return out
        return out
    except Exception:return []


def _template_proposals(fields:list[dict], mode:str, max_operators:int, n:int)->list[str]:
    return [x["expr"] for x in _template_proposal_records(fields,mode,max_operators,n)]


def _historical_neighbor_proposals(fields:list[dict], n:int)->list[str]:
    from app.db.base import SessionLocal
    from app.db import models as M
    from sqlalchemy import desc
    ids={str(f.get("id")):str(f.get("type") or "MATRIX").upper() for f in fields if f.get("id")}
    if not ids:return []
    out=[]
    with SessionLocal() as db:
        rows=db.query(M.SimResult).filter(M.SimResult.expression!="").order_by(desc(M.SimResult.fitness),desc(M.SimResult.created_at)).limit(80).all()
    for row in rows:
        expr=row.expression
        used=_fields_in(expr,set(ids))
        if not used:continue
        for old in used:
            # only substitute into the selected research domain; field type compatibility is validated later.
            for new in ids:
                if new==old:continue
                import re as _re
                candidate=_re.sub(r"(?<![\w.])"+_re.escape(old)+r"(?![\w])",new,expr,count=1)
                if candidate!=expr:out.append(candidate)
                if len(out)>=n*5:return list(dict.fromkeys(out))
    return list(dict.fromkeys(out))


def _proposal_prior(arms:list[str], region:str)->dict:
    """Outcome-aware Beta priors. Validation earns a small reward; an actual passed trial earns
    a much larger one. This lets source allocation learn from downstream research outcomes."""
    from app.db.base import SessionLocal
    from app.db import models as M
    state={a:{"success":1.0,"failure":1.0,"pulls":0} for a in arms}
    with SessionLocal() as db:
        events=db.query(M.ProposalEvent).filter(M.ProposalEvent.strategy.in_(arms)).all()
        trial_by_candidate={t.candidate_fingerprint:t for t in db.query(M.Trial).filter_by(status="done").all()}
    for e in events:
        st=state[e.strategy];st["pulls"]+=1
        if e.accepted:st["success"]+=.25
        else:st["failure"]+=.35
        tr=trial_by_candidate.get(e.candidate_fingerprint)
        if tr:
            try:r=json.loads(tr.result_json or "{}")
            except Exception:r={}
            if r.get("passed"):st["success"]+=1.5
            else:st["failure"]+=.75
            fit=r.get("fitness")
            if fit is not None and float(fit)>0:st["success"]+=min(1.0,float(fit)/2)
    return state


def _surrogate_order(candidates:list[str], limit:int)->list[str]:
    if not candidates:return []
    try:
        from app.db.base import SessionLocal
        from app.db import models as M
        from app.experiment_core.repository import structural_features
        from app.experiment_core.algorithms import EnsembleSurrogate, surrogate_calibration
        with SessionLocal() as db: hist=db.query(M.SimResult).filter(M.SimResult.fitness.is_not(None),M.SimResult.expression!="").order_by(M.SimResult.created_at.desc()).limit(1500).all()
        if len(hist)<12:return candidates[:limit]
        X=[];y=[];groups=[]
        from app.experiment_core.identity import structural_family_fingerprint
        from app.experiment_core import repository as xrepo
        for r in hist:
            try:_,v=structural_features(r.expression);X.append(v);y.append(float(r.fitness));groups.append(structural_family_fingerprint(r.expression))
            except Exception:continue
        if len(X)<12:return candidates[:limit]
        calibration=surrogate_calibration(X,y,groups=groups,seed=731)
        train_fp=__import__("hashlib").sha256(json.dumps({"groups":groups,"y":y},sort_keys=True).encode()).hexdigest()
        xrepo.record_model_run("generation-surrogate",version="structural-knn-v2",training_fingerprint=train_fp,
                               calibration=calibration,state={"observations":len(X),"feature_version":"structural-v1"})
        model=EnsembleSurrogate(seed=731).fit(X,y)
        scored=[]
        for c in candidates:
            _,v=structural_features(c);mean,unc=model.predict(v);scored.append((mean+1.4*unc,c,mean,unc))
        scored.sort(reverse=True)
        return [c for _,c,_,_ in scored[:limit]]
    except Exception:return candidates[:limit]


def _novelty_order(candidates:list[str], limit:int)->list[str]:
    try:
        from app.db.base import SessionLocal
        from app.db import models as M
        from app.experiment_core.repository import structural_features
        with SessionLocal() as db:
            vecs=[]
            for r in db.query(M.CandidateFeature).order_by(M.CandidateFeature.created_at.desc()).limit(1000).all():
                try:vecs.append(json.loads(r.vector_json or "[]"))
                except Exception:pass
        def novelty(expr):
            _,v=structural_features(expr)
            if not vecs:return 1.0
            return min(sum((a-b)**2 for a,b in zip(v,o))**.5 for o in vecs if o) if vecs else 1.0
        return sorted(candidates,key=novelty,reverse=True)[:limit]
    except Exception:return candidates[:limit]


ARMS = ("llm","typed_grammar","enumeration","template","historical_neighbor","quality_diversity","surrogate")


def generation_plan(n, region, ensemble=True, seed=None):
    import random
    from app.experiment_core.algorithms import ThompsonBandit
    if n < 1:
        raise ValueError("Count must be positive")
    run_seed = random.SystemRandom().getrandbits(32) if seed is None else seed
    if not ensemble:
        return dict(seed=run_seed, allocations={"llm": n})
    bandit = ThompsonBandit(list(ARMS), _proposal_prior(list(ARMS), region), seed=run_seed & 0x7fffffff)
    allocations = dict.fromkeys(ARMS, 0)
    allocations["typed_grammar"] = 1
    if n > 1:
        allocations["enumeration"] = 1
    for _ in range(max(0,n-2)):
        allocations[bandit.choose()] += 1
    return dict(seed=run_seed, allocations=allocations)


def proposal_origin(expression, source, provider, model, experiment, hypotheses, event_id=None):
    import hashlib
    fingerprint = hashlib.sha256(expression.encode()).hexdigest()
    return dict(id=f"proposal-{event_id}" if event_id else f"{experiment or 'expression'}-{fingerprint[:16]}",
                event_id=event_id, experiment_id=experiment, source=source,
                provider=provider if source == "llm" else "local",
                model=model if source == "llm" else source, hypothesis_ids=hypotheses or [])


def run_generation_ensemble(*, mode, prompt, region, delay, instrument, universe, dataset_names,
                            fields, categories, max_operators, n, repair_rounds, region_note, progress,
                            raw_prompt=False, economic_review=True, economic_min=3, allowed_operators=None,
                            experiment_id="", prompt_revision_id=0, diversity_policy="balanced", novelty_pressure=.35,
                            memory_policy="adaptive", plan=None, hypothesis_ids=None) -> dict:
    """Generate with an adaptive portfolio instead of making the LLM the only search policy."""
    from app.experiment_core import repository as xrepo
    arms=list(ARMS)
    if not experiment_id:
        try:experiment_id=xrepo.create_experiment("generation","Alpha Lab proposal ensemble",prompt,"balanced",{"proposals":n},{"region":region,"delay":delay,"universe":universe})
        except Exception:experiment_id=""
    plan = plan or generation_plan(n, region)
    run_seed, allocations = plan["seed"], plan["allocations"]
    lineage, llm_origins = {}, {}
    progress(message="proposal ensemble: "+" · ".join(f"{k} {v}" for k,v in allocations.items() if v))

    pools:dict[str,list[str]]={a:[] for a in arms}; rejected=[]; provider="ensemble"; model="adaptive-portfolio"
    if allocations["llm"]:
        try:
            llm=run_generation(mode=mode,prompt=prompt,region=region,delay=delay,instrument=instrument,universe=universe,
                dataset_names=dataset_names,fields=fields,categories=categories,max_operators=max_operators,
                n=min(LLM_MAX_PER_RUN,max(2,int(allocations["llm"]*1.25))),repair_rounds=repair_rounds,region_note=region_note,progress=progress,
                raw_prompt=raw_prompt,economic_review=economic_review,economic_min=economic_min,allowed_operators=allowed_operators,
                seed=run_seed)
            llm_origins = llm.get("origins", {})
            pools["llm"]=list(llm.get("valid",[]));rejected.extend({**x,"source":"llm"} for x in llm.get("rejected",[]));provider=llm.get("provider") or provider;model=llm.get("model") or model
        except Exception as exc:
            rejected.append({"expr":"","issues":[f"LLM unavailable: {exc}"],"source":"llm"})
    # Alpha Lab builds candidates at the requested operator count; enumeration keeps short controls.
    try:
        from app.insights.learning import boosted_operators
        evidence_ops=boosted_operators(region,delay)
    except Exception:
        evidence_ops=set()
    grammar=_grammar_proposals(fields,mode,max(n,allocations["typed_grammar"]*4),seed=run_seed^0x5EED,max_operators=max_operators,fill=True,boost=evidence_ops)
    pools["typed_grammar"]=grammar
    pools["enumeration"]=_enumeration_proposals(fields,mode,max(n,allocations["enumeration"]*6)) if allocations["enumeration"] else []
    template_records=_template_proposal_records(fields,mode,max_operators,max(1,allocations["template"]*3)) if allocations["template"] else []
    pools["template"]=[x["expr"] for x in template_records]
    template_meta={x["expr"]:{k:v for k,v in x.items() if k!="expr"} for x in template_records}
    pools["historical_neighbor"]=_historical_neighbor_proposals(fields,max(1,allocations["historical_neighbor"]*3)) if allocations["historical_neighbor"] else []
    combined_seed=list(dict.fromkeys(grammar+pools["enumeration"]+pools["template"]+pools["historical_neighbor"]+pools["llm"]))
    pools["quality_diversity"]=_novelty_order(combined_seed,max(1,allocations["quality_diversity"]*3)) if allocations["quality_diversity"] else []
    pools["surrogate"]=_surrogate_order(combined_seed,max(1,allocations["surrogate"]*3)) if allocations["surrogate"] else []

    selected=[]; seen=set(); source_of={}
    # First satisfy the adaptive source quotas, then build a larger local candidate pool so the
    # shared Alpha-DNA selector has real alternatives. This does not increase requested LLM output;
    # it only validates additional proposals the portfolio already generated locally.
    for arm in arms:
        quota=max(0,allocations[arm])
        for expr in pools[arm]:
            if quota<=0:break
            if expr not in seen:seen.add(expr);selected.append(expr);source_of[expr]=arm;quota-=1
    pool_target=max(n*2,min(240,max(n*3,n+12)))
    positions={arm:0 for arm in arms}
    while len(selected)<pool_target:
        added=False
        for arm in arms:
            pool=pools[arm];i=positions[arm]
            while i<len(pool) and pool[i] in seen:i+=1
            positions[arm]=i+1
            if i<len(pool):
                expr=pool[i];seen.add(expr);selected.append(expr);source_of[expr]=arm;added=True
                if len(selected)>=pool_target:break
        if not added:break
    checked=validate_expressions(selected,fields,max_operators,multi_field=(mode=="multi"))
    valid=[]
    for row in checked["results"]:
        arm=source_of.get(row["expr"],"unknown")
        if row["ok"]:
            expr = row["expr"]
            valid.append(expr)
            # Surrogate and diversity can re-rank a formula produced by another arm.
            origin_arm = next((a for a in arms[:5] if expr in pools[a]), arm) if arm in arms[5:] else arm
            raw = llm_origins.get(expr, {})
            info = proposal_origin(expr, origin_arm, raw.get("provider") or provider, raw.get("model") or model,
                                   experiment_id, hypothesis_ids)
            info["selector"] = arm
            info["repaired"] = bool(raw.get("repaired")) if origin_arm == "llm" else False
            saved = xrepo.proposal(expr, experiment_id=experiment_id, strategy=arm, accepted=True,
                                   prompt_revision_id=prompt_revision_id, provider=info["provider"], model=info["model"],
                                   payload={**template_meta.get(expr, {}), "origin":info}, include_id=True)
            if isinstance(saved,tuple):
                info.update(event_id=saved[1], id=f"proposal-{saved[1]}")
            lineage[expr] = info
        else:
            issues=[x.get("code","") for x in row.get("issues",[])];rejected.append({"expr":row["expr"],"issues":issues,"source":arm});xrepo.proposal(row["expr"],experiment_id=experiment_id,strategy=arm,accepted=False,reason=",".join(issues),prompt_revision_id=prompt_revision_id,payload=(template_meta.get(row["expr"],{}) if arm=="template" else {}))
    for item in rejected:
        if item.get("expr"):
            try:xrepo.proposal(item["expr"],experiment_id=experiment_id,strategy=item.get("source","llm"),accepted=False,reason=",".join(map(str,item.get("issues",[]))),prompt_revision_id=prompt_revision_id,provider=provider,model=model)
            except Exception:pass
    valid=list(dict.fromkeys(valid))
    memory_mode=str(memory_policy or "adaptive").lower()
    if memory_mode not in {"observe","adaptive","avoid_failed"}: memory_mode="adaptive"
    memory_meta={"policy":memory_mode,"considered":len(valid),"selected":len(valid),"known":0,"flagged":0,"avoided":0}
    if memory_mode!="observe" and valid:
        try:
            from app.experiment_core import memory as research_memory
            failure_idx=research_memory.failure_index(region=region,delay=delay,min_evidence=3,fail_threshold=.80)
            pool=[{"expression":expr} for expr in valid]
            chosen_pool,memory_meta=research_memory.select_with_failure_memory(pool,min(len(pool),max(n*2,n)),index=failure_idx,policy=memory_mode)
            valid=[x["expression"] for x in chosen_pool]
        except Exception:
            pass
    policy=str(diversity_policy or "balanced").lower()
    if policy not in {"quality","balanced","novelty"}:policy="balanced"
    weight=0.0 if policy=="quality" else max(.65,float(novelty_pressure)) if policy=="novelty" else max(0.0,min(.75,float(novelty_pressure)))
    from app.generation import operator_plan as P
    field_ids={str(f.get("id")) for f in fields if f.get("id")}
    coverage_meta={}
    if policy!="quality" and valid:
        # Coverage first: every core operator and family gets a turn before any repeats, exact idea
        # repeats are dropped and ideas from earlier runs wait until new ones are exhausted.
        try:old={k for k in previous_ideas(region)}
        except Exception:old=set()
        hashed={e:_idea_hash(P.idea_key(e,field_ids)) for e in valid}
        valid,coverage_meta=P.coverage_select(valid,min(len(valid),max(n,int(n*1.5))),fields,seed=run_seed,target_ops=_clamp_ops(max_operators),
                                               previous_ideas={P.idea_key(e,field_ids) for e,h in hashed.items() if h in old})
    try:
        from app.experiment_core.dna import build_alpha_dna
        from app.experiment_core.diversity import select_hybrid, diversity_report
        prepared=[]
        for expr in valid:
            dna,vec=build_alpha_dna(expr)
            source=source_of.get(expr,"unknown")
            # No backtest evidence exists at generation time. Quality is therefore a conservative
            # proposal prior (parsimony + evidence-aware surrogate source bonus), never fake fitness.
            quality=1.0/(1.0+float(dna.get("call_count",0))/6.0)+(0.08 if source=="surrogate" else 0.0)
            prepared.append({"expression":expr,"vector":vec,"quality":quality})
        if policy=="quality":
            chosen=select_hybrid(prepared,min(n,len(prepared)),score_key="quality",vector_key="vector",diversity_weight=weight)
            valid=[x["expression"] for x in chosen]
        else:
            valid=valid[:n]
        diversity_meta=diversity_report(valid)
    except Exception:
        valid=valid[:n];diversity_meta={"count":len(valid)}
    try:record_ideas(region,valid,field_ids)
    except Exception:pass
    progress(message=f"{len(valid)} validated proposals · {len({o for e in valid for o in _operators_in(e)})} distinct operators from {sum(1 for a in arms if pools[a])} search strategies")
    return {"valid":valid,"rejected":rejected,"provider":"ensemble","model":"adaptive-portfolio","experiment_id":experiment_id,
            "origins":{expr:lineage[expr] for expr in valid if expr in lineage},
            "allocations":allocations,"sources":{a:sum(1 for e in valid if source_of.get(e)==a) for a in arms},
            "diversity_policy":policy,"novelty_pressure":weight,"diversity":diversity_meta,"operator_coverage":coverage_meta,
            "memory_policy":memory_mode,"memory_selection":memory_meta,
            "report":{"total":len(valid)+len(rejected),"valid":len(valid),"rejected":len(rejected)},
            "operators_used":sorted(set(op for e in valid for op in _operators_in(e))),
            "fields_used":sorted(set(fid for e in valid for fid in _fields_in(e,{f.get('id') for f in fields}))) }


def campaign_saved_expressions(expressions: list[str]) -> list[str]:
    """Project saved output in its original order without running the provider again."""
    return list(dict.fromkeys(expression.strip() for expression in expressions if expression.strip()))
