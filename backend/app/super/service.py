"""SuperAlpha engine — kept as its OWN capability, separate from regular generation and
simulation. A SuperAlpha combines the user's EXISTING alphas: a selection expression
picks which alphas take part (filtered on alpha attributes, not datafields) and a combo
expression weights them.

Reuses the studio validator's SELECTION/COMBO support, its verified selection-attribute
vocabulary, and ace_lib (construct_selection_expression, run_selection, generate_alpha
alpha_type=SUPER, simulate_single_alpha). SuperAlphas cannot be multi-simulated and BRAIN
caps concurrency at 3.
"""

from __future__ import annotations

import json
import math
import re
import time
from functools import partial
from itertools import product
from multiprocessing.pool import ThreadPool

import requests
from . import adaptive as store
from app.experiment_core import repository as er
from app.experiment_core.algorithms import TPEOptimizer, MapElites
from app.brain import engine
import ace_lib as ace          # noqa: E402
import validator as V          # noqa: E402
import llm_providers as L      # noqa: E402
import keys as keymgr          # noqa: E402
import wqb_llm                 # noqa: E402

from app.simulation.service import gate_thresholds, _num, _norm_turnover, _corr_from_submission

SUPER_MAX_CONCURRENCY = 3
SUPER_MIN_COMPONENTS = 10
_HAS_OWN = re.compile(r'(?<![\w."\'])own(?![\w."\'])')
_VAR_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

# The stats members that generate_stats(alpha) actually exposes (attribute access). Kept in
# ONE place so the combo prompt and the combo guard never drift apart.
STAT_MEMBERS = ["returns", "trade_pnl", "trade_shares", "trade_value", "hold_pnl", "hold_value",
                "hold_shares", "turnover", "drawdown", "long_count", "long_value", "short_count", "short_value"]

# The exact alpha-selection attribute vocabulary (from the BRAIN selection-features table), so the
# LLM references real properties with correct types/enums instead of guessing.
SELECTION_ATTR_REFERENCE = (
    "=== ALPHA SELECTION ATTRIBUTES (use these EXACT names, types and forms) ===\n"
    "category  — enum: NONE|PRICE_REVERSION|PRICE_MOMENTUM|VOLUME|FUNDAMENTAL|ANALYST|PRICE_VOLUME|RELATION|SENTIMENT  (category == \"FUNDAMENTAL\")\n"
    "color  — enum: NONE|RED|YELLOW|GREEN|BLUE|PURPLE  (color == \"GREEN\")\n"
    "dataset  — string, membership: in(datasets, \"fundamental6\")\n"
    "datafields  — string, membership: in(datafields, \"returns\")\n"
    "datacategories  — enum in: analyst|broker|earnings|fundamental|imbalance|insiders|institutions|macro|model|news|option|other|pv|risk|sentiment|shortinterest|socialmedia  (in(datacategories, \"news\") / not(in(datacategories, \"fundamental\")))\n"
    "decay  — numeric (decay <= 2)   truncation — numeric (truncation <= 0.06)   turnover — numeric IS turnover (turnover < 0.30)\n"
    "operator_count — numeric (operator_count < 10)   dataset_count — numeric   datafield_count — numeric   datacategory_count — numeric\n"
    "long_count / short_count — numeric IS avg instrument counts (long_count > 600)\n"
    "neutralization — enum: NONE|MARKET|SECTOR|INDUSTRY|SUBINDUSTRY   universe — enum: TOP200|TOP500|TOP1000|TOP2000|TOP3000\n"
    "universe_size(universe) — numeric operator over the universe string (universe_size(universe) >= 2000)\n"
    "favorite — 1/0 (not(favorite))   name — exact string   tags — string membership: in(tags, \"my_tag\")\n"
    "self_correlation / prod_correlation — numeric (self_correlation <= 0.6)   os_start_date — YYYY-MM-DD string (os_start_date > \"2020-01-01\")\n"
    "classifications — in(classifications, \"POWER_POOL\"|\"ATOM\")   competitions — in(competitions, \"HCAC2025\")\n"
    "SuperAlpha author features (numeric): author_yield_rate, author_quarter_yield_rate, author_tenure, author_activity, "
    "author_distinct_count_regions, author_distinct_count_datasetcategory, author_distinct_count_dataset, "
    "author_distinct_count_datafield, author_distinct_count_operator, author_distinct_quarter_count_datasetcategory, "
    "author_distinct_quarter_count_dataset, author_distinct_quarter_count_datafield, author_distinct_quarter_count_operator, "
    "author_prod_correlation, author_self_correlation, author_sharpe, author_turnover, author_fitness, author_returns_to_drawdown.\n"
)


def _registry(kind: str) -> V.OperatorRegistry:
    ops = engine.operators_df()
    df = ops[ops["scope"] == kind] if ("scope" in ops.columns and (ops["scope"] == kind).any()) else ops
    return V.OperatorRegistry.from_dataframe(df)


def _validator(kind: str) -> V.Validator:
    return V.build_super_validator(_registry(kind.upper()), kind=kind.upper())


def vocab() -> dict:
    sel = V.SELECTION_VARIABLES
    sel_vars = list(sel.keys()) if isinstance(sel, dict) else list(sel)
    out = {"selection_variables": sel_vars,
           "selection_variable_help": sel if isinstance(sel, dict) else {},
           "selection_non_variables": list(V.SELECTION_NON_VARIABLES),
           "combo_variables": list(V.COMBO_VARIABLES),
           "min_components": SUPER_MIN_COMPONENTS, "max_concurrency": SUPER_MAX_CONCURRENCY,
           "selection_ops": [], "combo_ops": [], "source": "default"}
    try:
        out["selection_ops"] = sorted(_registry("SELECTION")._sigs.keys())
        out["combo_ops"] = sorted(_registry("COMBO")._sigs.keys())
        out["source"] = "account"
    except Exception:
        pass
    return out


# ── selection template expansion (category × zipped bands) ───────────────────────────

def expand(templates: list, variables: dict, paired: list, cap: int = 500) -> dict:
    tmpls = [t.strip() for t in templates if t.strip()]
    if not tmpls:
        return {"error": "Add at least one selection template first."}
    paired_groups = [[v for v in g if v in variables] for g in (paired or [])]
    paired_groups = [g for g in paired_groups if len(g) > 1]
    grouped = {v for g in paired_groups for v in g}
    exprs, seen, truncated = [], set(), False
    for t in tmpls:
        used = set(_VAR_RE.findall(t))
        if not used:
            if t not in seen:
                seen.add(t); exprs.append(t)
            continue
        missing = sorted(u for u in used if u not in variables)
        if missing:
            return {"error": f"Template uses {{{missing[0]}}} but no values were given for it."}
        axes, axis_vars = [], []
        for g in paired_groups:
            g = [v for v in g if v in used]
            if len(g) < 2:
                continue
            m = min(len(variables[v]) for v in g)
            axes.append([tuple(variables[v][i] for v in g) for i in range(m)]); axis_vars.append(g)
        for v in sorted(used - grouped):
            axes.append([(x,) for x in variables[v]]); axis_vars.append([v])
        for combo in product(*axes) if axes else [()]:
            mapping = {}
            for names, vals in zip(axis_vars, combo, strict=True):
                mapping.update(dict(zip(names, vals, strict=True)))
            e = _VAR_RE.sub(lambda mm, mapping=mapping: str(mapping.get(mm.group(1), mm.group(0))), t)
            if e not in seen:
                seen.add(e); exprs.append(e)
            if len(exprs) >= cap:
                truncated = True; break
        if truncated:
            break
    val = _validator("SELECTION")
    results = [{"expr": e, "ok": (r := val.validate(e)).ok, "issues": [i.code for i in r.issues]} for e in exprs]
    return {"expressions": exprs, "results": results, "truncated": truncated}


def validate(selections: list, combos: list) -> dict:
    def check(exprs, kind):
        val = _validator(kind)
        return [{"expr": e, "ok": (r := val.validate(e)).ok,
                 "issues": [{"code": i.code, "message": i.message} for i in r.issues]} for e in exprs]
    return {"selection": check(selections, "SELECTION"), "combo": check(combos, "COMBO")}


# ── selection preflight (count component alphas) ─────────────────────────────────────

def selection_preview(selections, region, delay, instrument, selection_limit, selection_handling,
                      min_count, progress, should_cancel) -> dict:
    s = engine.require_session()
    val = _validator("SELECTION")
    good, rejected = val.partition([e.strip() for e in selections if e.strip()])
    progress(total=len(good), message=f"checking {len(good)} selection(s)"
             + (f" · {len(rejected)} rejected" if rejected else ""))
    rows = []
    for i, sel in enumerate(good):
        if should_cancel():
            break
        data = ace.construct_selection_expression(sel, instrument_type=instrument, region=region,
                                                  delay=delay, selection_limit=selection_limit,
                                                  selection_handling=selection_handling)
        try:
            res = ace.run_selection(s, data)
            count, msg = res.get("selected_alphas_count"), res.get("message") or ""
        except Exception as e:  # noqa: BLE001
            count, msg = None, f"error: {str(e).splitlines()[0][:120]}"
        usable = isinstance(count, int) and count >= min_count
        rows.append({"selection": sel, "count": count, "message": msg, "usable": usable})
        progress(done=i + 1, message=f"{i + 1}/{len(good)} · {sum(1 for r in rows if r['usable'])} usable")
    rows.sort(key=lambda r: -(r["count"] or 0))
    return {"checked": len(rows), "usable": sum(1 for r in rows if r["usable"]), "min_count": min_count,
            "rejected": [{"expr": e, "issues": [i.code for i in iss]} for e, iss in rejected], "results": rows}


# ── LLM suggestion ───────────────────────────────────────────────────────────────────

def _scoped_ops(scope):
    ops = engine.operators_df()
    return ops[ops["scope"] == scope] if ("scope" in ops.columns and (ops["scope"] == scope).any()) else ops


def _op_examples(scope: str) -> str:
    """Operator Lab usage examples for a scope (SELECTION/COMBO), best-effort."""
    try:
        from app.operators import service as opsvc
        blk = opsvc.reference_block(scope)
        return (blk + "\n") if blk else ""
    except Exception:
        return ""


def _atlas_ops(scope: str, limit: int = 120) -> list[dict]:
    """The scope's operators straight from the Operator Atlas (name/signature/example), so the
    combo/selection prompt suggests using ANY real operator the account actually has — not a
    hand-picked few. Best-effort; empty if the atlas isn't seeded yet."""
    try:
        from app.operators import service as opsvc
        return opsvc.list_ops(scope)[:limit]
    except Exception:
        return []


def _atlas_block(scope: str) -> str:
    """A compact `name(signature)  # example` listing of the atlas operators for a scope."""
    ops = _atlas_ops(scope)
    if not ops:
        return ""
    lines = []
    for o in ops:
        sig = (o.get("signature") or o.get("name") or "").strip()
        ex = (o.get("example") or "").strip()
        line = f"  {sig or o.get('name')}"
        if ex and ex != sig:
            line += f"   # e.g. {ex}"
        lines.append(line)
    return "\n".join(lines) + "\n"


def suggest(kind, region, delay, instrument, universe, n, own, progress) -> dict:
    chain = L.default_chain(keymgr.get_preferred())
    if not chain:
        raise RuntimeError("No LLM providers set up. Add an API key in Settings.")
    if kind == "selection":
        cats = []
        try:
            df = engine.get_datasets(region=region, universe=universe, delay=delay, instrument_type=instrument)
            cats = sorted({str(r.get("category_id")) for r in df if r.get("category_id")})
        except Exception:
            pass
        op_summary = wqb_llm._build_operator_summary(_scoped_ops("SELECTION"))
        if own:
            # SIMPLE mode — only the user's own alphas, kept broad so enough components are picked.
            own_rule = ("EVERY selection MUST begin with the bare token `own &&` so ONLY the user's own alphas "
                        "are selected.\n")
            complexity_rule = (
                "CRITICAL — KEEP SELECTIONS SIMPLE AND BROAD: after `own`, each selection has AT MOST TWO "
                "real conditions joined by `&&`. A SuperAlpha needs at least "
                f"{SUPER_MIN_COMPONENTS} of the user's alphas selected, so a long stack of ANDed filters is "
                "WRONG — it selects too few (often ZERO). Use LOOSE, inclusive thresholds "
                "(e.g. `turnover < 0.7`, `long_count > 100`). Get diversity by varying WHICH single "
                "attribute each selection uses, not by stacking many on one.\n")
        else:
            # RICH mode — no `own` restriction; craft more elaborate, multi-attribute filters.
            own_rule = ""
            complexity_rule = (
                "MAKE THESE RICH, NOT TRIVIAL: each selection should combine 2–4 real conditions and MIX the "
                "kinds of attribute — an enum equality (category/neutralization/universe), a membership "
                "(`in(datacategories, \"news\")`, `not(in(datacategories, \"fundamental\"))`), a numeric "
                "operator (`universe_size(universe) >= 2000`, `operator_count < 10`), and optionally an OR-group "
                "with `||` for breadth (e.g. `(category == \"FUNDAMENTAL\" || category == \"ANALYST\")`). Vary the "
                "attributes across the batch for real diversity.\n"
                "BUT thresholds MUST stay LOOSE/inclusive so at least "
                f"{SUPER_MIN_COMPONENTS} alphas are still selected — never tight filters that select ZERO. Rich in "
                "STRUCTURE, generous in THRESHOLDS.\n")
        meta = ("You are writing SELECTION expressions for a WorldQuant BRAIN SuperAlpha — a boolean filter over "
                "ALPHA ATTRIBUTES (not datafields) choosing which of the user's alphas combine.\n"
                f"Region {region}, delay {delay}, {instrument}. Categories: {', '.join(cats) or 'unknown'}.\n"
                + SELECTION_ATTR_REFERENCE +
                f"These do NOT exist and are rejected: {', '.join(V.SELECTION_NON_VARIABLES)} — there is NO way "
                "to filter on live performance (sharpe/fitness/returns) except the author_* aggregates above.\n"
                f"Propose {n} DIVERSE selections. " + own_rule + complexity_rule +
                'String values in double quotes (in(datacategories, "news")), numbers bare (turnover < 0.5).\n'
                f"=== SELECTION OPERATORS ===\n{op_summary}\n{_op_examples('SELECTION')}Return ONLY a JSON array of selection strings.")
    else:
        op_summary = wqb_llm._build_operator_summary(_scoped_ops("COMBO"))
        atlas = _atlas_block("COMBO")
        meta = ("You are writing COMBO expressions for a WorldQuant BRAIN SuperAlpha — they weight the selected "
                "component alphas. Combos operate on the component `alpha` and its STATISTICS, never on datafields.\n"
                "HARD RULES — follow EXACTLY, anything else is rejected:\n"
                "1. The ONLY way to get statistics is `s = generate_stats(alpha)`. generate_stats takes EXACTLY "
                "ONE argument, the bare token `alpha` — never a number, field, or anything else.\n"
                "2. The stats object `s` exposes ONLY these members (attribute access): "
                + ", ".join("s." + m for m in STAT_MEMBERS) +
                ". NEVER invent any other stat (no s.fitness, s.sharpe, s.ir, …) — that is a hallucination.\n"
                "3. Build the weight from those stats using the COMBO operators from the ATLAS below — you may use "
                "ANY of them. NEVER any group_* operator (groups don't exist for combos).\n"
                "4. Shapes: `1` (equal weight); the predefined `combo_a`; or a multi-statement combo whose LAST "
                "statement is the weight, e.g. `s = generate_stats(alpha); ts_arg_max(s.returns, 120)`.\n"
                "5. GO COMPLEX — this is the point: prefer COMPOUND weights that COMBINE 2–3 atlas operators and/or "
                "stats members with arithmetic and NESTING. Examples of the RICHNESS wanted:\n"
                "   `s = generate_stats(alpha); ts_ir(s.returns, 250) * ts_rank(s.turnover, 120)`\n"
                "   `s = generate_stats(alpha); rank(ts_mean(s.returns, 500)) - rank(ts_std_dev(s.drawdown, 250))`\n"
                "   `s = generate_stats(alpha); ts_zscore(divide(s.hold_pnl, s.trade_value), 240)`\n"
                "   Nest atlas operators freely, do arithmetic (+ - * / or divide/subtract) between members — as long "
                "as every leaf is a valid `s.<member>` and every operator is from the atlas.\n"
                "6. BALANCE: at most ONE of the batch may be the trivial `1`. Every other combo must be a REAL "
                "compound stats weight as in rule 5 — not a single bare operator call, and never all `1`.\n"
                f"Propose {n} DIVERSE, VALID, COMPLEX combos.\n"
                f"=== COMBO OPERATORS (ATLAS — use any, non-group only) ===\n{atlas or op_summary}\n"
                f"{_op_examples('COMBO')}Return ONLY a JSON array of combo strings.")
    progress(message=f"writing {kind} expressions…")
    res = L.MultiLLM(chain).generate_list(meta, n=n)
    exprs = [e.strip() for e in res.expressions if e.strip()]
    if kind == "selection" and own:
        exprs = [e if _HAS_OWN.search(e) else f"own && {e}" for e in exprs]
    if kind == "selection":
        # Cap ANDed complexity so a selection still picks enough components (long AND-stacks select
        # too few — often zero). In OWN/simple mode we keep it tight (own + 2). In rich mode we allow
        # more structure (up to 4 conditions). Trimming whole `&&` clauses is always valid since each
        # clause is an independent boolean condition.
        def _trim(e: str) -> str:
            parts = [p.strip() for p in e.split("&&") if p.strip()]
            has_own = bool(parts) and parts[0].lower() == "own"
            if own:
                keep = 3 if has_own else 2          # simple: own + 2, or 2 conditions
            else:
                keep = 5 if has_own else 4          # rich: up to 4 real conditions
            return " && ".join(parts[:keep])
        exprs = list(dict.fromkeys(_trim(e) for e in exprs if e.strip()))
    if kind == "combo":
        import re as _re
        def _combo_ok(e: str) -> bool:
            if _re.search(r"\bgroup_\w+\s*\(", e, _re.I):         # no group operators in combos
                return False
            for arg in _re.findall(r"generate_stats\s*\(([^)]*)\)", e, _re.I):
                if arg.strip() != "alpha":                       # generate_stats takes ONLY alpha
                    return False
            for member in _re.findall(r"\bstats?\s*\.\s*(\w+)", e) + _re.findall(r"\bs\s*\.\s*(\w+)", e):
                if member.lower() not in STAT_MEMBERS:                   # no hallucinated stats
                    return False
            return True
        exprs = [e for e in exprs if _combo_ok(e)] or ["1"]      # never return nothing
    val = _validator(kind.upper())
    valid, rejected = val.partition(exprs)
    return {"kind": kind, "expressions": valid, "provider": res.provider, "model": res.model,
            "rejected": [{"expr": e, "issues": [i.code for i in iss]} for e, iss in rejected]}


# ── simulation (single, capped at 3) + gate ──────────────────────────────────────────

def _post_once(session, payload):
    """Borrow the authenticated request only. ACE SingleSession retries POST on 429/5xx."""
    url = ace.brain_api_url + "/simulations"
    if not isinstance(session, requests.Session):
        return session.post(url, json=payload, timeout=(15, 90), allow_redirects=False)
    request = session.prepare_request(requests.Request("POST", url, json=payload))
    options = session.merge_environment_settings(url, {}, False, None, None)
    with requests.Session() as transport:
        return transport.send(
            request, timeout=(15, 90), allow_redirects=False, **options
        )


def _sim_one(s, cfg):
    try:
        resp = _post_once(s, cfg)
    except Exception as e:  # noqa: BLE001
        return {"alpha_id": None, "simulate_data": cfg, "error": str(e).splitlines()[0][:200]}
    if resp.status_code // 100 != 2:
        detail = (resp.text or "").strip()[:200]
        if resp.status_code == 429 and "CONCURRENT_SIMULATION_LIMIT" in detail:
            detail = "BRAIN concurrent-simulation limit hit — lower concurrency or wait."
        return {"alpha_id": None, "simulate_data": cfg, "stage":"submit", "error": detail or f"HTTP {resp.status_code}"}
    try:
        url = resp.headers["Location"]
    except KeyError:
        return {"alpha_id": None, "simulate_data": cfg, "error": "no progress URL"}
    last = {}
    while True:
        pr = s.get(url)
        if pr.status_code // 100 != 2:
            return {"alpha_id": None, "simulate_data": cfg, "error": f"progress HTTP {pr.status_code}"}
        if not float(pr.headers.get("Retry-After", 0) or 0):
            last = pr.json(); break
        time.sleep(float(pr.headers["Retry-After"]))
    if last.get("status", "ERROR") == "ERROR" or not last.get("alpha"):
        msg = re.sub(r"<[^>]+>", "", str(last.get("message") or "simulation failed")).strip()
        where = (last.get("location") or {}).get("property")
        return {"alpha_id": None, "simulate_data": cfg, "error": f"{where}: {msg}" if where else msg}
    result = ace.get_simulation_result_json(s, last["alpha"])
    if not result:
        return {"alpha_id": None, "simulate_data": cfg, "error": "no result for alpha"}
    return {"alpha_id": result["id"], "simulate_data": cfg}


def _metrics(r, check_submission):
    st = r.get("is_stats")
    sharpe = fitness = turnover = None
    if hasattr(st, "empty") and not st.empty:
        d = st.iloc[0].to_dict()
        sharpe, fitness, turnover = (
            _num(d.get("sharpe")),
            _num(d.get("fitness")),
            _num(d.get("turnover")),
        )
    tests = r.get("is_tests")
    tests_failed = (
        int((tests["result"] == "FAIL").sum())
        if (hasattr(tests, "empty") and not tests.empty and "result" in tests.columns)
        else 0
    )
    sub = tests if check_submission else None
    self_c = _corr_from_submission(sub, "self") if check_submission else None
    prod_c = _corr_from_submission(sub, "prod") if check_submission else None
    pool_c = (
        (_corr_from_submission(sub, "pool") or _corr_from_submission(sub, "power"))
        if check_submission
        else None
    )
    turn = _norm_turnover(turnover)
    return dict(
        sharpe=sharpe,
        fitness=fitness,
        turnover=turn,
        tests_failed=tests_failed,
        self_corr=self_c,
        prod_corr=prod_c,
        powerpool_corr=pool_c,
    )


def _gate(metrics, check_submission, min_sharpe, min_fitness, max_turnover, max_corr):
    sharpe, fitness, turn, tests_failed, self_c, prod_c, pool_c = (
        metrics[k]
        for k in (
            "sharpe",
            "fitness",
            "turnover",
            "tests_failed",
            "self_corr",
            "prod_corr",
            "powerpool_corr",
        )
    )
    reasons = []
    inversion_candidate = bool(
        sharpe is not None
        and fitness is not None
        and sharpe <= -min_sharpe
        and fitness <= -min_fitness
    )
    if sharpe is None or sharpe < min_sharpe:
        reasons.append(
            f"Sharpe {sharpe:.2f}<{min_sharpe}" if sharpe is not None else "no Sharpe"
        )
    if fitness is None or fitness < min_fitness:
        reasons.append(
            f"Fitness {fitness:.2f}<{min_fitness}"
            if fitness is not None
            else "no Fitness"
        )
    if inversion_candidate:
        reasons.append(
            "promising negative direction — rebuild and simulate an inverted combo"
        )
    if turn is not None and turn >= max_turnover:
        reasons.append(f"turnover {turn:.0%}≥{max_turnover:.0%}")
    if tests_failed:
        reasons.append(f"{tests_failed} IS test fail")
    if check_submission:
        for label, val in (("self", self_c), ("prod", prod_c), ("powerpool", pool_c)):
            if val is not None and abs(val) >= max_corr:
                reasons.append(f"{label}-corr {abs(val):.2f}≥{max_corr}")
    ok_gate = not reasons
    return ok_gate, reasons, inversion_candidate


def run_simulation(*, selections, combos, region, delay, instrument, universes, neutralizations,
                   decay, truncation, test_period, pasteurization, unit_handling, nan_handling, max_trade,
                   selection_limit, selection_handling, concurrency, max_turnover, min_sharpe, min_fitness,
                   max_corr, tag, winner_tag, winner_color, tag_winners_above, check_submission,
                   progress, should_cancel) -> dict:
    import multiprocessing
    from app.db.base import SessionLocal
    from app.db import models as M
    from app.simulation.service import normalize_test_period
    s = engine.require_session()
    alpha_owner = engine.result_owner(s)
    test_period = normalize_test_period(test_period)
    sel_val, combo_val = _validator("SELECTION"), _validator("COMBO")
    good_sel, bad_sel = sel_val.partition([e.strip() for e in selections if e.strip()])
    good_combo, bad_combo = combo_val.partition([e.strip() for e in combos if e.strip()] or ["1"])
    if not good_sel:
        raise RuntimeError("No valid selection expression.")
    if not good_combo:
        raise RuntimeError("No valid combo expression ('1' always works).")
    universes = universes or ["ILLIQUID_MINVOL1M"]
    neutralizations = neutralizations or ["FAST"]
    alpha_list = [
        ace.generate_alpha(alpha_type="SUPER", selection=sel, combo=combo, region=region, universe=u,
                           delay=delay, decay=decay, neutralization=nn, truncation=truncation,
                           pasteurization=pasteurization, test_period=test_period, unit_handling=unit_handling,
                           nan_handling=nan_handling, max_trade=max_trade, selection_limit=selection_limit,
                           selection_handling=selection_handling)
        for sel in good_sel for combo in good_combo for u in universes for nn in neutralizations
    ]
    conc = max(1, min(SUPER_MAX_CONCURRENCY, concurrency))
    progress(total=len(alpha_list), message=f"{len(alpha_list)} SuperAlpha(s) · conc {conc} (no multi-sim)")
    flat, done, cancelled, errors = [], 0, False, []
    with ThreadPool(conc) as pool:
        it = pool.imap_unordered(partial(_sim_one, s), alpha_list)
        while True:
            if should_cancel():
                cancelled = True; pool.terminate(); break
            try:
                res = it.next(timeout=1)
            except StopIteration:
                break
            except multiprocessing.TimeoutError:
                continue
            except Exception as e:  # noqa: BLE001
                msg = str(e).splitlines()[0][:160]
                if msg not in errors:
                    errors.append(msg)
                continue
            flat.append(res); done += 1
            why = res.get("error")
            if why and why not in errors:
                errors.append(why)
            progress(done=done, log=f"{done}/{len(alpha_list)} · {'alpha ' + res['alpha_id'] if res.get('alpha_id') else 'FAILED — ' + (why or '?')}")

    ok = [x for x in flat if x.get("alpha_id")]
    submit_errors = sum(x.get("stage") == "submit" for x in flat)
    counts = {"submit_errors": submit_errors, "pending_or_other": len(alpha_list)-len(ok)-submit_errors}
    if not ok:
        return {**counts, "configs": len(alpha_list), "simulated": 0, "passed": 0, "cancelled": cancelled,
                "errors": errors[:20], "results": []}

    sim_cfg = {"check_submission": check_submission, "check_self_corr": check_submission, "check_prod_corr": check_submission}
    progress(message=f"fetching stats for {len(ok)}…")

    def fetch(x):
        try:
            return ace.get_specified_alpha_stats(s, x["alpha_id"], x["simulate_data"], **sim_cfg)
        except Exception:
            return {"alpha_id": x.get("alpha_id"), "simulate_data": x.get("simulate_data"), "is_stats": None, "is_tests": None}
    stats_list = []
    with ThreadPool(3) as pool:
        for r in pool.imap(fetch, ok):
            stats_list.append(r)
    result = ace._delete_duplicates_from_result(stats_list)

    rows, passed, tagged = [], 0, 0
    for r in result:
        aid = r.get("alpha_id"); cfg = r.get("simulate_data", {}) or {}
        settings = cfg.get("settings", {}) if isinstance(cfg.get("settings"), dict) else {}
        metrics = _metrics(r,check_submission)
        sharpe, fitness, turn, tests_failed, self_c, prod_c, pool_c = (metrics[k] for k in
            ("sharpe","fitness","turnover","tests_failed","self_corr","prod_corr","powerpool_corr"))
        ok_gate,reasons,inversion_candidate = _gate(metrics,check_submission,min_sharpe,min_fitness,max_turnover,max_corr)
        tag_used = ""
        if aid:
            try:
                if ok_gate and fitness is not None and fitness >= tag_winners_above and winner_tag:
                    ace.set_alpha_properties(s, aid, color=winner_color or "GREEN", tags=[winner_tag]); tag_used = winner_tag; tagged += 1
                elif tag:
                    ace.set_alpha_properties(s, aid, tags=[tag]); tag_used = tag
            except Exception:
                pass
        with SessionLocal() as db:
            db.add(M.SimResult(alpha_id=aid or "", expression=f"{cfg.get('selection','')} -> {cfg.get('combo','')}",
                               region=region, delay=delay, universe=settings.get("universe", ""),
                               neutralization=settings.get("neutralization", ""), sharpe=sharpe, fitness=fitness,
                               turnover=turn, self_corr=self_c, prod_corr=prod_c, powerpool_corr=pool_c,
                               tests_failed=tests_failed, passed_gate=ok_gate, gate_reasons=json.dumps(reasons),
                               tagged=tag_used, test_period=test_period,
                               alpha_owner=alpha_owner, alpha_source="super",
                               configuration_json=json.dumps({
                                   **settings, "selection": cfg.get("selection"), "combo": cfg.get("combo"),
                               }, default=str),
                               inversion_candidate=inversion_candidate))
            db.commit()
        if ok_gate:
            passed += 1
        rows.append({"alpha_id": aid, "selection": cfg.get("selection"), "combo": cfg.get("combo"),
                     "universe": settings.get("universe"), "neutralization": settings.get("neutralization"),
                     "sharpe": sharpe, "fitness": fitness, "turnover": turn, "tests_failed": tests_failed,
                     "passed": ok_gate, "reasons": reasons, "tag": tag_used,
                     "inversion_candidate": inversion_candidate})
    rows.sort(key=lambda x: (-(x["passed"]), -(x["fitness"] if x["fitness"] is not None else -999)))
    failed = [x for x in flat if not x.get("alpha_id")]
    return {**counts, "configs": len(alpha_list), "simulated": len(rows), "passed": passed, "tagged": tagged,
            "failed": len(failed), "cancelled": cancelled, "errors": errors[:20], "results": rows,
            "thresholds": {"sharpe": min_sharpe, "fitness": min_fitness}}

# ── adaptive experimental search ───────────────────────────────────────────────────


def _evaluate(trial, session, should_cancel):
    """A single native POST. Commit Location before waiting or reading statistics."""
    data = json.loads(trial.data_json)
    settings = data["settings"]
    check = settings.pop("check_submission")
    payload = dict(
        type="SUPER",
        selection=data["selection"],
        combo=data["combo"],
        settings=settings,
    )
    if should_cancel():
        store.update(trial, "cancelled", error="cancelled")
        return
    try:
        response = _post_once(session, payload)
        if response.status_code in {400, 401, 403, 404, 422, 429}:
            store.update(trial, "rejected", error=f"HTTP {response.status_code}")
            return
        path = response.headers.get("Location", "").removeprefix(ace.brain_api_url)
        if response.status_code // 100 != 2 or not re.fullmatch(
            r"/simulations/[A-Za-z0-9_-]+/?", path
        ):
            raise ValueError("Missing receipt")
        url = ace.brain_api_url + path
        store.update(trial, "accepted", receipt=url)
        deadline = time.monotonic() + 1800
        while time.monotonic() < deadline:
            if should_cancel():
                break
            response = session.get(url, timeout=(15, 60), allow_redirects=False)
            if response.status_code not in (200, 202, 429):
                break
            delay = float(response.headers.get("Retry-After", 0) or 0)
            if response.status_code in (202, 429):
                delay = max(delay, 1.0)
            if delay > 0:
                end = min(time.monotonic() + delay, deadline)
                while time.monotonic() < end and not should_cancel():
                    time.sleep(max(0, min(0.25, end - time.monotonic())))
                continue
            last = response.json()
            if last.get("status") in (
                "PENDING",
                "WORKING",
                "QUEUED",
                "RUNNING",
                "PROCESSING",
            ):
                time.sleep(1)
                continue
            if last.get("status") == "ERROR":
                store.update(trial, "error", error="Simulation failed")
                return
            aid = last.get("alpha")
            if not isinstance(aid, str) or not re.fullmatch(r"[\w-]+", aid):
                break
            result = ace.get_specified_alpha_stats(
                session,
                aid,
                payload,
                check_submission=check,
                check_self_corr=check,
                check_prod_corr=check,
            )
            if (
                not result
                or result.get("alpha_id") != aid
                or result.get("simulate_data") != payload
            ):
                store.update(trial, "missing", alpha_id=aid, error="No matching result")
                return
            metrics = _metrics(result, check)
            valid = all(
                metrics[k] is not None for k in ("fitness", "sharpe", "turnover")
            )
            store.update(
                trial,
                "done" if valid else "missing",
                alpha_id=aid,
                error=None if valid else "Missing measurements",
                **metrics,
            )
            return
    except Exception:
        # An exception is not evidence that BRAIN rejected the simulation.
        pass
    store.update(trial, "unknown", error="Awaiting reconciliation")


def _trial_row(trial, p):
    data = json.loads(trial.data_json)
    valid = (
        trial.status == "done"
        and data.get("alpha_id")
        and not data.get("error")
        and all(
            _num(data.get(key)) is not None for key in ("fitness", "turnover", "sharpe")
        )
    )
    row = dict(
        data,
        ordinal=trial.ordinal,
        trial_id=trial.id,
        source=trial.source,
        status=trial.status,
        fingerprint=trial.fingerprint,
        accepted=bool(trial.receipt),
        rank=None,
        passed=False,
        search_score=None,
        fitness=data.get("fitness"),
        turnover=data.get("turnover"),
        sharpe=data.get("sharpe"),
    )
    if valid:
        limits = gate_thresholds(p["delay"])
        passed, reasons, _ = _gate(
            data,
            p["check_submission"],
            limits["sharpe"],
            limits["fitness"],
            p["max_turnover"],
            p["max_corr"],
        )
        score = data["fitness"] - max(0.0, data["turnover"] - p["max_turnover"])
        row.update(passed=passed, reasons=reasons, search_score=score)
    return row


def _suggest(tpe, rng, domain, seen, remaining):
    params = tpe.suggest()
    method = "explore" if tpe.exploring else "tpe"
    key = tuple(params[k] for k in domain)
    if key in seen:
        key = tuple(rng.choice(items) for items in domain.values())
        method = "random"
        if key in seen:
            key = next(item for item in remaining if item not in seen)
            method = "enumerate"
    seen.add(key)
    return dict(zip(domain, key, strict=True)), method


def run_adaptive_search(
    *, owner, optimizer_id, job_id, protocol, current_session, progress, should_cancel
):
    """Original TPE + MAP-Elites policy, with one ordered observation per complete trial."""
    import random

    p = protocol
    domain = store.space(p)
    rng = random.Random(p["random_seed"])
    tpe = TPEOptimizer(domain, seed=p["random_seed"])
    remaining = product(*domain.values())
    total = min(store.size(p), p["budget"])
    seen = set()
    reason = "budget" if total == p["budget"] else "exhausted"
    fresh = hits = 0
    try:
        for ordinal in range(1, total + 1):
            if should_cancel():
                reason = "cancelled"
                break
            params, method = _suggest(tpe, rng, domain, seen, remaining)
            session = current_session()
            trial, source = store.reserve(
                owner, optimizer_id, job_id, params, method, len(tpe.history), ordinal
            )
            if not trial:
                reason = source
                break
            if source == "brain":
                _evaluate(trial, session, should_cancel)
                fresh += int(bool(trial.receipt))
            else:
                hits += 1
            row = _trial_row(trial, p)
            if row["search_score"] is not None:
                tpe.observe(params, row["search_score"])
            progress(
                total=p["budget"],
                done=fresh + hits,
                message=f"Adaptive · {fresh} new · {hits} cached",
            )
            if trial.status in er.SUPER_PENDING:
                reason = "unknown"
                break
            if should_cancel():
                reason = "cancelled"
                break
            if trial.status == "rejected":
                reason = "rejected"
                break
    except PermissionError:
        reason = "session"
    except Exception:
        store.finish(owner, optimizer_id, job_id, "error")
        raise RuntimeError("Adaptive Search interrupted") from None
    return store.finish(owner, optimizer_id, job_id, reason)


def adaptive_map(rid, rows):
    """Replay the original /8 and /10 descriptors in proposal order, independent of ranking."""
    from app.evolution.maps import axis

    archive = MapElites((8, 8))
    changes = []
    for row in rows:
        score = row.get("search_score")
        if score is None or not math.isfinite(score):
            continue
        sel, combo = row["selection"], row["combo"]
        raw = [
            sel.count("&&") + sel.count("||") + 1,
            len(re.findall(r"\b[A-Za-z_]\w*\s*\(", combo)) + 1,
        ]
        desc = [min(0.999, raw[0] / 8), min(0.999, raw[1] / 10)]
        cell = archive._cell(desc)
        previous = archive.archive.get(cell)
        details = {
            k: row[k]
            for k in (
                "selection",
                "combo",
                "settings",
                "fitness",
                "turnover",
                "alpha_id",
                "method",
            )
        }
        details["expression"] = f"Selection · {sel}\nCombo · {combo}"
        entry = dict(
            raw_axes=raw,
            score=score,
            score_kind="search_score",
            source=row["source"],
            trial_id=row["trial_id"],
            details=details,
            at=row.get("updated_at", row["created_at"]),
        )
        if archive.add(entry, desc, score):
            current = archive.archive[cell]
            current["cell"] = list(cell)
            if previous:
                changes.append(dict(cell=list(cell), before=previous, after=current))
    return dict(
        run_id=rid,
        map_kind="super_adaptive",
        axes=[axis("Selection", 8, "count"), axis("Combo", 10, "count")],
        occupied=len(archive.archive),
        elites=sorted(archive.elites(), key=lambda e: e["cell"][::-1]),
        changes=changes,
    )


def adaptive_history(db, run, page, size, order):
    from app.db.models import SearchTrial

    p = json.loads(run.protocol_json)
    trials = (
        er.super_trials(db, run.owner)
        .filter(SearchTrial.run_id == run.run_id)
        .order_by(SearchTrial.ordinal)
    )
    rows = [_trial_row(trial, p) for trial in trials]
    # Preserve Katyusha's native pass-first, descending Fitness order. The penalty is for TPE and MAP only.
    ranking = sorted(
        (r for r in rows if r["search_score"] is not None),
        key=lambda r: (-r["passed"], -r["fitness"], r["ordinal"]),
    )
    for rank, row in enumerate(ranking, 1):
        row["rank"] = rank
    source = ranking if order == "rank" else rows
    fresh = sum(row["accepted"] for row in rows)
    hits = sum(row["source"] == "cache" for row in rows)
    return dict(
        optimizer_id=run.run_id,
        job_id=run.job_id,
        status=run.status,
        protocol=p,
        reason=json.loads(run.checkpoint_json).get("reason"),
        budget=run.budget,
        evaluated=fresh + hits,
        fresh_calls=fresh,
        cache_hits=hits,
        observations=len(ranking),
        pending=sum(row["status"] in er.SUPER_PENDING for row in rows),
        missing=sum(row["status"] == "missing" for row in rows),
        total=len(source),
        page=page,
        size=size,
        history=source[(page - 1) * size : page * size],
        map=adaptive_map(run.run_id, rows),
    )
