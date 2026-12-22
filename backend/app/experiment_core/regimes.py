from __future__ import annotations

import hashlib
import json
import math
import time
import uuid
from statistics import fmean, pstdev
from typing import Any

import pandas as pd
from sqlalchemy import desc, select

from app.db.base import SessionLocal
from app.db import models as M
from .identity import stable_json

REGIME_METHOD_VERSION = "independent-benchmark-v2"
DEFAULT_METHOD = {
    "trend_window": 63,
    "vol_window": 21,
    "history_window": 252,
    "min_history": 60,
    "bull_threshold": 0.03,
    "bear_threshold": -0.03,
    "low_vol_quantile": 0.33,
    "high_vol_quantile": 0.67,
    "crisis_drawdown": -0.15,
    "liquidity_stress_quantile": 0.80,
    "macro_stress_quantile": 0.80,
    "macro_z_window": 126,
    "macro_min_history": 40,
}


def _loads(text: str, default):
    try:
        return json.loads(text or "")
    except Exception:
        return default


def _finite(value):
    try:
        x = float(value)
        return x if math.isfinite(x) else None
    except Exception:
        return None


def _norm_date(value) -> str:
    dt = pd.to_datetime(value, errors="coerce")
    if pd.isna(dt):
        return ""
    return str(dt.date())


def _pick(row: dict, names: tuple[str, ...]):
    lower = {str(k).strip().lower(): v for k, v in (row or {}).items()}
    for name in names:
        if name in lower and lower[name] not in (None, ""):
            return lower[name]
    return None


def _normalize_input_rows(rows: list[dict]) -> pd.DataFrame:
    normalized = []
    for raw in rows or []:
        if not isinstance(raw, dict):
            continue
        date = _norm_date(_pick(raw, ("date", "day", "timestamp", "time")))
        if not date:
            continue
        level = _finite(_pick(raw, ("close", "price", "level", "benchmark", "index", "value")))
        ret = _finite(_pick(raw, ("return", "returns", "ret", "daily_return")))
        liquidity = _finite(_pick(raw, ("liquidity_stress", "liquidity", "stress", "liquidity_index")))
        volatility_proxy = _finite(_pick(raw, ("volatility_proxy", "vix", "vol_proxy")))
        credit_spread = _finite(_pick(raw, ("credit_spread", "spread", "credit")))
        macro_stress = _finite(_pick(raw, ("macro_stress", "macro_stress_score", "macro")))
        rates = _finite(_pick(raw, ("rates", "rate", "policy_rate")))
        normalized.append({"date": date, "level": level, "return": ret, "liquidity": liquidity,
                           "volatility_proxy": volatility_proxy, "credit_spread": credit_spread,
                           "macro_stress_input": macro_stress, "rates": rates, "raw": raw})
    if not normalized:
        raise ValueError("No valid dated benchmark rows were supplied.")
    frame = pd.DataFrame(normalized).sort_values("date").drop_duplicates("date", keep="last")
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    frame = frame.dropna(subset=["date"]).set_index("date").sort_index()
    if frame["return"].notna().sum() < 2:
        if frame["level"].notna().sum() < 3:
            raise ValueError("Benchmark rows need either a numeric return column or at least three price/level observations.")
        frame["return"] = frame["level"].pct_change()
    else:
        # Fill missing returns only where adjacent levels permit it; never fabricate zeros.
        derived = frame["level"].pct_change() if frame["level"].notna().sum() >= 3 else pd.Series(index=frame.index, dtype=float)
        frame["return"] = frame["return"].where(frame["return"].notna(), derived)
    frame["return"] = pd.to_numeric(frame["return"], errors="coerce")
    frame = frame[frame["return"].notna()].copy()
    if len(frame) < 3:
        raise ValueError("At least three finite benchmark return observations are required.")
    return frame


def _classify(frame: pd.DataFrame, method: dict) -> pd.DataFrame:
    cfg = {**DEFAULT_METHOD, **(method or {})}
    trend_window = max(5, int(cfg["trend_window"]))
    vol_window = max(5, int(cfg["vol_window"]))
    history_window = max(vol_window + 5, int(cfg["history_window"]))
    min_history = max(20, int(cfg["min_history"]))
    r = frame["return"].astype(float)
    # Compounded trailing benchmark return, independent of alpha PnL.
    logret = (1.0 + r.clip(lower=-0.999999)).map(math.log)
    frame["trend_return"] = logret.rolling(trend_window, min_periods=trend_window).sum().map(math.exp) - 1.0
    frame["realized_volatility"] = r.rolling(vol_window, min_periods=vol_window).std(ddof=0) * math.sqrt(252.0)
    wealth = (1.0 + r.fillna(0.0)).cumprod()
    frame["synthetic_level"] = wealth
    frame["drawdown"] = wealth / wealth.cummax() - 1.0
    # Causal rolling thresholds: today's state only uses prior volatility/liquidity history.
    prior_vol = frame["realized_volatility"].shift(1)
    frame["vol_q_low"] = prior_vol.rolling(history_window, min_periods=min_history).quantile(float(cfg["low_vol_quantile"]))
    frame["vol_q_high"] = prior_vol.rolling(history_window, min_periods=min_history).quantile(float(cfg["high_vol_quantile"]))
    if frame["liquidity"].notna().any():
        prior_liq = pd.to_numeric(frame["liquidity"], errors="coerce").shift(1)
        frame["liq_q_stress"] = prior_liq.rolling(history_window, min_periods=min_history).quantile(float(cfg["liquidity_stress_quantile"]))
    else:
        frame["liq_q_stress"] = math.nan

    # Independent macro/credit/volatility context. Every z-score uses only prior rolling
    # history for its normalization. Current observations may affect today's state, but no
    # future observation or alpha PnL enters this classifier.
    macro_window = max(20, int(cfg.get("macro_z_window", 126)))
    macro_min = max(20, min(macro_window, int(cfg.get("macro_min_history", 40))))
    z_parts = []
    for col in ("volatility_proxy", "credit_spread", "macro_stress_input"):
        series = pd.to_numeric(frame[col], errors="coerce")
        if not series.notna().any():
            continue
        prior = series.shift(1)
        mean = prior.rolling(macro_window, min_periods=macro_min).mean()
        std = prior.rolling(macro_window, min_periods=macro_min).std(ddof=0).replace(0, math.nan)
        z_parts.append((series - mean) / std)
    if z_parts:
        frame["macro_stress_score"] = pd.concat(z_parts, axis=1).mean(axis=1, skipna=True)
        prior_macro = frame["macro_stress_score"].shift(1)
        frame["macro_q_stress"] = prior_macro.rolling(history_window, min_periods=min_history).quantile(float(cfg["macro_stress_quantile"]))
    else:
        frame["macro_stress_score"] = math.nan
        frame["macro_q_stress"] = math.nan

    trend_state = []
    vol_state = []
    liq_state = []
    macro_state = []
    labels = []
    for _idx, row in frame.iterrows():
        tr = _finite(row.get("trend_return"))
        if tr is None:
            ts = "unclassified"
        elif tr >= float(cfg["bull_threshold"]):
            ts = "bull"
        elif tr <= float(cfg["bear_threshold"]):
            ts = "bear"
        else:
            ts = "sideways"
        rv, ql, qh = _finite(row.get("realized_volatility")), _finite(row.get("vol_q_low")), _finite(row.get("vol_q_high"))
        if rv is None or ql is None or qh is None:
            vs = "unclassified"
        elif rv >= qh:
            vs = "high_vol"
        elif rv <= ql:
            vs = "low_vol"
        else:
            vs = "normal_vol"
        liq, lq = _finite(row.get("liquidity")), _finite(row.get("liq_q_stress"))
        ls = "liquidity_stress" if liq is not None and lq is not None and liq >= lq else ("normal_liquidity" if liq is not None and lq is not None else "unclassified")
        ms, mq = _finite(row.get("macro_stress_score")), _finite(row.get("macro_q_stress"))
        mstate = "macro_stress" if ms is not None and mq is not None and ms >= mq else ("normal_macro" if ms is not None and mq is not None else "unclassified")
        dd = _finite(row.get("drawdown"))
        if dd is not None and dd <= float(cfg["crisis_drawdown"]) and vs == "high_vol":
            label = "crisis"
        elif ts == "unclassified" or vs == "unclassified":
            label = "unclassified"
        else:
            label = f"{ts}_{vs}"
            if ls == "liquidity_stress":
                label += "_liquidity_stress"
            if mstate == "macro_stress":
                label += "_macro_stress"
        trend_state.append(ts); vol_state.append(vs); liq_state.append(ls); macro_state.append(mstate); labels.append(label)
    frame["trend_state"] = trend_state
    frame["vol_state"] = vol_state
    frame["liquidity_state"] = liq_state
    frame["macro_state"] = macro_state
    frame["regime_label"] = labels
    return frame


def import_series(*, region: str, benchmark_id: str, rows: list[dict], instrument: str = "EQUITY",
                  source_name: str = "", source_type: str = "user_import", methodology: dict | None = None,
                  metadata: dict | None = None, activate: bool = True) -> dict:
    region = str(region or "").upper().strip()
    instrument = str(instrument or "EQUITY").upper().strip()
    benchmark_id = str(benchmark_id or "").strip()
    if not region or not benchmark_id:
        raise ValueError("region and benchmark_id are required")
    method = {**DEFAULT_METHOD, **(methodology or {})}
    frame = _classify(_normalize_input_rows(rows), method)
    serial = []
    for idx, row in frame.iterrows():
        serial.append({
            "date": str(idx.date()), "benchmark_return": _finite(row.get("return")), "benchmark_level": _finite(row.get("level")),
            "realized_volatility": _finite(row.get("realized_volatility")), "trend_return": _finite(row.get("trend_return")),
            "drawdown": _finite(row.get("drawdown")), "liquidity_stress": _finite(row.get("liquidity")),
            "macro_stress_score": _finite(row.get("macro_stress_score")),
            "trend_state": str(row.get("trend_state") or "unclassified"), "vol_state": str(row.get("vol_state") or "unclassified"),
            "liquidity_state": str(row.get("liquidity_state") or "unclassified"), "macro_state": str(row.get("macro_state") or "unclassified"),
            "regime_label": str(row.get("regime_label") or "unclassified"),
            "raw": {**(row.get("raw") if isinstance(row.get("raw"), dict) else {}),
                    "macro_stress_score": _finite(row.get("macro_stress_score")),
                    "macro_state": str(row.get("macro_state") or "unclassified")},
        })
    fingerprint = hashlib.sha256(stable_json({"region": region, "instrument": instrument, "benchmark_id": benchmark_id,
                                             "method_version": REGIME_METHOD_VERSION, "method": method, "points": serial}).encode()).hexdigest()
    public_id = f"regime_{uuid.uuid4().hex[:16]}"; now = time.time()
    counts: dict[str, int] = {}
    for x in serial: counts[x["regime_label"]] = counts.get(x["regime_label"], 0) + 1
    with SessionLocal() as db:
        existing = db.query(M.MarketRegimeSeries).filter_by(fingerprint=fingerprint).one_or_none()
        if existing:
            if activate:
                db.query(M.MarketRegimeSeries).filter_by(instrument=instrument, region=region).update({"active": False})
                existing.active = True; existing.updated_at = now; db.commit()
            return series_detail(existing.public_id)
        if activate:
            db.query(M.MarketRegimeSeries).filter_by(instrument=instrument, region=region).update({"active": False})
        s = M.MarketRegimeSeries(public_id=public_id, instrument=instrument, region=region, benchmark_id=benchmark_id,
            source_name=str(source_name or benchmark_id), source_type=str(source_type or "user_import"), status="ready",
            methodology_version=REGIME_METHOD_VERSION, methodology_json=stable_json(method), metadata_json=stable_json(metadata or {}),
            fingerprint=fingerprint, active=bool(activate), point_count=len(serial), start_date=serial[0]["date"], end_date=serial[-1]["date"],
            regime_counts_json=stable_json(counts), created_at=now, updated_at=now)
        db.add(s); db.flush()
        for x in serial:
            db.add(M.MarketRegimePoint(series_id=s.id, date=x["date"], benchmark_return=x["benchmark_return"], benchmark_level=x["benchmark_level"],
                realized_volatility=x["realized_volatility"], trend_return=x["trend_return"], drawdown=x["drawdown"], liquidity_stress=x["liquidity_stress"],
                trend_state=x["trend_state"], vol_state=x["vol_state"], liquidity_state=x["liquidity_state"], regime_label=x["regime_label"], raw_json=stable_json(x["raw"])))
        db.commit()
    return series_detail(public_id)


def _series_row(public_id: str):
    with SessionLocal() as db:
        return db.query(M.MarketRegimeSeries).filter_by(public_id=public_id).one_or_none()


def series_detail(public_id: str, include_points: bool = False) -> dict:
    with SessionLocal() as db:
        s = db.query(M.MarketRegimeSeries).filter_by(public_id=public_id).one_or_none()
        if not s:
            raise ValueError("unknown market regime series")
        out = {"id": s.public_id, "instrument": s.instrument, "region": s.region, "benchmark_id": s.benchmark_id,
               "source_name": s.source_name, "source_type": s.source_type, "status": s.status, "active": bool(s.active),
               "methodology_version": s.methodology_version, "methodology": _loads(s.methodology_json, {}), "metadata": _loads(s.metadata_json, {}),
               "fingerprint": s.fingerprint, "point_count": s.point_count, "start_date": s.start_date, "end_date": s.end_date,
               "regime_counts": _loads(s.regime_counts_json, {}), "created_at": s.created_at, "updated_at": s.updated_at}
        if include_points:
            pts = db.query(M.MarketRegimePoint).filter_by(series_id=s.id).order_by(M.MarketRegimePoint.date).all()
            out["points"] = [{"date": p.date, "benchmark_return": p.benchmark_return, "benchmark_level": p.benchmark_level,
                              "realized_volatility": p.realized_volatility, "trend_return": p.trend_return, "drawdown": p.drawdown,
                              "liquidity_stress": p.liquidity_stress, "trend_state": p.trend_state, "vol_state": p.vol_state,
                              "liquidity_state": p.liquidity_state,
                              "macro_state": _loads(p.raw_json, {}).get("macro_state", "unclassified"),
                              "macro_stress_score": _loads(p.raw_json, {}).get("macro_stress_score"),
                              "regime_label": p.regime_label} for p in pts]
        return out


def list_series(*, region: str = "", instrument: str = "EQUITY", limit: int = 100) -> list[dict]:
    with SessionLocal() as db:
        q = db.query(M.MarketRegimeSeries)
        if region: q = q.filter(M.MarketRegimeSeries.region == str(region).upper())
        if instrument: q = q.filter(M.MarketRegimeSeries.instrument == str(instrument).upper())
        rows = q.order_by(desc(M.MarketRegimeSeries.active), desc(M.MarketRegimeSeries.updated_at)).limit(max(1, min(500, int(limit)))).all()
        return [{"id": s.public_id, "instrument": s.instrument, "region": s.region, "benchmark_id": s.benchmark_id, "source_name": s.source_name,
                 "source_type": s.source_type, "active": bool(s.active), "methodology_version": s.methodology_version, "point_count": s.point_count,
                 "start_date": s.start_date, "end_date": s.end_date, "regime_counts": _loads(s.regime_counts_json, {}), "metadata": _loads(s.metadata_json, {}),
                 "fingerprint": s.fingerprint, "updated_at": s.updated_at} for s in rows]


def activate_series(public_id: str) -> dict:
    with SessionLocal() as db:
        s = db.query(M.MarketRegimeSeries).filter_by(public_id=public_id).one_or_none()
        if not s: raise ValueError("unknown market regime series")
        db.query(M.MarketRegimeSeries).filter_by(instrument=s.instrument, region=s.region).update({"active": False})
        s.active = True; s.updated_at = time.time(); db.commit()
    return series_detail(public_id)


def active_series(*, region: str, instrument: str = "EQUITY") -> dict | None:
    with SessionLocal() as db:
        s = db.query(M.MarketRegimeSeries).filter_by(region=str(region).upper(), instrument=str(instrument).upper(), active=True, status="ready").order_by(desc(M.MarketRegimeSeries.updated_at)).first()
        if not s: return None
        return {"id": s.public_id, "benchmark_id": s.benchmark_id, "source_name": s.source_name, "source_type": s.source_type,
                "region": s.region, "instrument": s.instrument, "methodology_version": s.methodology_version,
                "methodology": _loads(s.methodology_json, {}), "metadata": _loads(s.metadata_json, {}),
                "fingerprint": s.fingerprint, "point_count": s.point_count,
                "start_date": s.start_date, "end_date": s.end_date, "regime_counts": _loads(s.regime_counts_json, {})}


def _series_points(public_id: str) -> pd.DataFrame:
    with SessionLocal() as db:
        s = db.query(M.MarketRegimeSeries).filter_by(public_id=public_id).one_or_none()
        if not s: raise ValueError("unknown market regime series")
        pts = db.query(M.MarketRegimePoint).filter_by(series_id=s.id).order_by(M.MarketRegimePoint.date).all()
    rows = [{"date": p.date, "regime_label": p.regime_label, "trend_state": p.trend_state, "vol_state": p.vol_state,
             "liquidity_state": p.liquidity_state, "macro_state": _loads(p.raw_json, {}).get("macro_state", "unclassified"),
             "macro_stress_score": _loads(p.raw_json, {}).get("macro_stress_score"),
             "benchmark_return": p.benchmark_return, "realized_volatility": p.realized_volatility,
             "drawdown": p.drawdown} for p in pts]
    if not rows: return pd.DataFrame()
    frame = pd.DataFrame(rows); frame["date"] = pd.to_datetime(frame["date"], errors="coerce"); return frame.dropna(subset=["date"]).set_index("date").sort_index()


def analyze_alpha(alpha_id: str, *, region: str, instrument: str = "EQUITY", series_id: str = "", years: int = 10, progress=None) -> dict:
    """Measure alpha PnL by independently classified benchmark regimes.

    Regime labels never depend on the alpha.  The only alpha-derived quantity is its aligned daily
    PnL increment used after the market state has already been classified.
    """
    from app.analytics import service as analytics
    source = series_detail(series_id) if series_id else active_series(region=region, instrument=instrument)
    if not source:
        return {"status": "unavailable", "reason": "No active independent market-regime benchmark is configured for this region."}
    sid = source.get("id") or series_id
    states = _series_points(sid)
    if states.empty:
        return {"status": "unavailable", "reason": "The active market-regime series contains no classified points.", "series": source}
    pivot, missing = analytics._load_pnl_pivot([alpha_id], years=max(1, int(years)), progress=progress)
    if alpha_id not in pivot.columns or alpha_id in missing:
        return {"status": "unavailable", "reason": "BRAIN daily PnL was unavailable for this alpha.", "series": source}
    daily = pivot[alpha_id].astype(float).diff().dropna().rename("alpha_pnl")
    joined = states.join(daily, how="inner").dropna(subset=["alpha_pnl"])
    joined = joined[joined["regime_label"] != "unclassified"]
    if len(joined) < 5:
        return {"status": "unavailable", "reason": "Insufficient overlap between alpha PnL and classified benchmark regimes.", "series": source, "overlap": int(len(joined))}

    def summarize(group: pd.DataFrame) -> dict:
        arr = [float(x) for x in group["alpha_pnl"].tolist() if math.isfinite(float(x))]
        if not arr: return {"observations": 0}
        m = fmean(arr); v = pstdev(arr) if len(arr) > 1 else 0.0
        return {"observations": len(arr), "pnl": sum(arr), "daily_mean_pnl": m, "daily_pnl_volatility": v,
                "pnl_implied_sharpe": (m / v * math.sqrt(252.0)) if v else None,
                "positive_day_rate": sum(1 for x in arr if x > 0) / len(arr)}

    by_regime = {str(label): summarize(g) for label, g in joined.groupby("regime_label")}
    by_trend = {str(label): summarize(g) for label, g in joined.groupby("trend_state") if str(label) != "unclassified"}
    by_vol = {str(label): summarize(g) for label, g in joined.groupby("vol_state") if str(label) != "unclassified"}
    by_liq = {str(label): summarize(g) for label, g in joined.groupby("liquidity_state") if str(label) != "unclassified"}
    by_macro = {str(label): summarize(g) for label, g in joined.groupby("macro_state") if str(label) != "unclassified"}
    return {"status": "available", "alpha_id": alpha_id, "series": source, "overlap_observations": int(len(joined)),
            "start": str(joined.index.min().date()), "end": str(joined.index.max().date()),
            "by_regime": by_regime, "by_trend": by_trend, "by_volatility": by_vol, "by_liquidity": by_liq, "by_macro": by_macro,
            "methodology": "Alpha daily PnL increments aligned only after an independent benchmark/context series was classified by causal rolling trend, volatility, liquidity, and optional macro/credit stress rules. Market labels never use alpha PnL.",
            "limitations": "Regime results are descriptive conditional performance. They depend on the benchmark/provider, classification parameters, source revisions, auxiliary-series staleness, and available overlapping history; they are not causal claims."}


def profile_vector(analysis: dict) -> dict[str, float]:
    out = {}
    for label, row in (analysis.get("by_regime") or {}).items():
        v = _finite((row or {}).get("pnl_implied_sharpe"))
        if v is None: v = _finite((row or {}).get("daily_mean_pnl"))
        if v is not None and int((row or {}).get("observations") or 0) >= 5: out[str(label)] = v
    return out


def regime_complementarity(profiles: dict[str, dict[str, float]]) -> dict:
    """Pairwise regime-profile dissimilarity from independently measured market states.

    Uses cosine dissimilarity on common regime performance vectors.  It is descriptive and is only
    returned when at least three common regimes exist for a pair.
    """
    pairs = []; values = []
    ids = sorted(profiles)
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            common = sorted(set(profiles[a]) & set(profiles[b]))
            if len(common) < 3: continue
            av = [float(profiles[a][k]) for k in common]; bv = [float(profiles[b][k]) for k in common]
            dot = sum(x*y for x,y in zip(av,bv)); na = math.sqrt(sum(x*x for x in av)); nb = math.sqrt(sum(y*y for y in bv))
            if not na or not nb: continue
            cosine = max(-1.0, min(1.0, dot/(na*nb))); dis = (1.0 - cosine)/2.0
            pairs.append({"a": a, "b": b, "common_regimes": common, "cosine_similarity": cosine, "regime_complementarity": dis})
            values.append(dis)
    return {"available": bool(values), "mean_regime_complementarity": (sum(values)/len(values)) if values else None,
            "pairs": pairs, "methodology": "cosine dissimilarity across at least three common independently benchmarked regime-performance cells; descriptive, not a synthetic portfolio-return metric"}


def candidate_profile(candidate_fingerprint: str, *, region: str, instrument: str = "EQUITY", source: dict | None = None) -> dict:
    """Read already-measured independent regime evidence for one candidate without any BRAIN call.

    Missing evidence is returned as unknown, never as poor regime performance.  Evidence is accepted
    only when it was produced against the currently active source fingerprint, so switching a
    benchmark or methodology cannot silently reuse stale conditional-performance labels.
    """
    source = source or active_series(region=region, instrument=instrument)
    if not source:
        return {"status": "unavailable", "reason": "No active independent market-regime benchmark is configured for this region."}
    source_fp = str(source.get("fingerprint") or "")
    with SessionLocal() as db:
        rows = (db.query(M.Evidence)
                .filter_by(subject_fingerprint=str(candidate_fingerprint), kind="market_regime_analysis", status="available")
                .order_by(desc(M.Evidence.updated_at)).all())
        for row in rows:
            value = _loads(row.value_json, {})
            assumptions = _loads(row.assumptions_json, {})
            evidence_fp = str(assumptions.get("series_fingerprint") or ((value.get("series") or {}).get("fingerprint")) or "")
            if source_fp and evidence_fp != source_fp:
                continue
            profile = profile_vector(value)
            if not profile:
                continue
            return {"status": "available", "candidate_fingerprint": str(candidate_fingerprint),
                    "source": source, "profile": profile, "regimes": sorted(profile),
                    "overlap_observations": int(value.get("overlap_observations") or 0),
                    "value": value, "updated_at": row.updated_at}
    return {"status": "unknown", "candidate_fingerprint": str(candidate_fingerprint),
            "source": source, "reason": "No measured regime evidence exists for this candidate under the active benchmark source."}


def evidence_coverage(*, region: str, instrument: str = "EQUITY", missing_candidate_analyses: int = 0, min_source_observations: int = 5) -> dict:
    """Summarize measured independent-regime evidence coverage for controller allocation.

    This is an evidence-coverage diagnostic, not a performance score.  The denominator uses only
    regime labels that actually occur often enough in the active independent benchmark source.
    """
    source = active_series(region=region, instrument=instrument)
    if not source:
        return {"status": "unavailable", "reason": "No active independent market-regime benchmark is configured for this region.",
                "measured_candidates": 0, "missing_candidate_analyses": int(max(0, missing_candidate_analyses)),
                "candidate_coverage_rate": None, "coverage_debt": None, "undermeasured_regimes": []}
    source_fp = str(source.get("fingerprint") or "")
    labels = sorted([str(k) for k,v in (source.get("regime_counts") or {}).items()
                     if str(k) != "unclassified" and int(v or 0) >= int(min_source_observations)])
    counts = {label: 0 for label in labels}
    candidates = set()
    with SessionLocal() as db:
        rows = (db.query(M.Evidence).filter_by(kind="market_regime_analysis", status="available")
                .order_by(desc(M.Evidence.updated_at)).all())
        for row in rows:
            value = _loads(row.value_json, {})
            assumptions = _loads(row.assumptions_json, {})
            evidence_fp = str(assumptions.get("series_fingerprint") or ((value.get("series") or {}).get("fingerprint")) or "")
            if source_fp and evidence_fp != source_fp:
                continue
            profile = profile_vector(value)
            if not profile:
                continue
            candidates.add(str(row.subject_fingerprint))
            for label in labels:
                if label in profile:
                    counts[label] += 1
    measured = len(candidates)
    missing = max(0, int(missing_candidate_analyses or 0))
    total_candidates = measured + missing
    candidate_rate = (measured / total_candidates) if total_candidates else None
    max_count = max(counts.values()) if counts else 0
    under = [{"regime": label, "measured_candidates": counts[label],
              "source_observations": int((source.get("regime_counts") or {}).get(label) or 0)}
             for label in labels]
    under.sort(key=lambda x: (x["measured_candidates"], -x["source_observations"], x["regime"]))
    cell_rate = (sum(counts.values()) / (measured * len(labels))) if measured and labels else None
    # Candidate-level debt drives scheduler priority; cell completeness provides a second diagnostic.
    debt = (1.0 - candidate_rate) if candidate_rate is not None else (1.0 if missing else 0.0)
    return {"status": "available", "source": source, "eligible_regimes": labels,
            "measured_candidates": measured, "missing_candidate_analyses": missing,
            "candidate_coverage_rate": candidate_rate, "regime_cell_coverage_rate": cell_rate,
            "coverage_debt": debt, "regime_measurements": counts, "undermeasured_regimes": under,
            "note": "Coverage debt measures missing independently benchmarked regime evidence. Missing evidence is unknown, not negative performance."}


def research_priors(*, region: str, instrument: str = "EQUITY", min_cell_observations: int = 5) -> dict:
    """Descriptive regime-conditioned history by structural family, field and dataset.

    This is intentionally a weak research prior, not a gate and not a causal claim. Missing entities
    receive no penalty. Evidence is accepted only from the active independent regime source.
    """
    source = active_series(region=region, instrument=instrument)
    if not source:
        return {"status": "unavailable", "reason": "No active independent market-regime source.", "families": {}, "fields": {}, "datasets": {}}
    source_fp = str(source.get("fingerprint") or "")
    from .dna import DNA_VERSION
    with SessionLocal() as db:
        evidence_rows = (db.query(M.Evidence).filter_by(kind="market_regime_analysis", status="available")
                         .order_by(desc(M.Evidence.updated_at)).all())
        features = {r.candidate_fingerprint: _loads(r.payload_json, {})
                    for r in db.query(M.CandidateFeature).filter_by(version=DNA_VERSION).all()}
        field_dataset = {r.field_id: str(r.dataset_id or "") for r in db.query(M.FieldConcept).all()}
    buckets: dict[str, dict[str, dict[str, dict]]] = {"families": {}, "fields": {}, "datasets": {}}

    def add(kind: str, entity: str, regime: str, metric: float, observations: int):
        if not entity:
            return
        row = buckets[kind].setdefault(entity, {}).setdefault(regime, {"candidates": 0, "metric_sum": 0.0, "positive": 0, "observations": 0})
        row["candidates"] += 1
        row["metric_sum"] += float(metric)
        row["positive"] += int(metric > 0)
        row["observations"] += int(observations)

    seen_subjects = set()
    for ev in evidence_rows:
        value = _loads(ev.value_json, {})
        assumptions = _loads(ev.assumptions_json, {})
        evidence_fp = str(assumptions.get("series_fingerprint") or ((value.get("series") or {}).get("fingerprint")) or "")
        if source_fp and evidence_fp != source_fp:
            continue
        fp = str(ev.subject_fingerprint or "")
        if not fp or fp in seen_subjects:
            continue
        seen_subjects.add(fp)
        dna = features.get(fp, {})
        family = str(dna.get("family_fingerprint") or "")
        fields = list(dict.fromkeys(str(x) for x in (dna.get("fields") or []) if str(x)))
        datasets = list(dict.fromkeys(field_dataset.get(f, "") for f in fields if field_dataset.get(f, "")))
        for label, cell in (value.get("by_regime") or {}).items():
            obs = int((cell or {}).get("observations") or 0)
            if obs < int(min_cell_observations):
                continue
            metric = _finite((cell or {}).get("pnl_implied_sharpe"))
            if metric is None:
                metric = _finite((cell or {}).get("daily_mean_pnl"))
            if metric is None:
                continue
            add("families", family, str(label), metric, obs)
            for f in fields:
                add("fields", f, str(label), metric, obs)
            for d in datasets:
                add("datasets", d, str(label), metric, obs)

    def finalize(group: dict) -> dict:
        out = {}
        for entity, regimes_map in group.items():
            rows = {}
            for label, row in regimes_map.items():
                n = max(1, int(row["candidates"]))
                rows[label] = {"measured_candidates": int(row["candidates"]),
                               "mean_conditional_metric": float(row["metric_sum"]) / n,
                               "positive_share": float(row["positive"]) / n,
                               "overlap_observations": int(row["observations"])}
            out[entity] = rows
        return out

    return {"status": "available", "source": source, "measured_candidates": len(seen_subjects),
            "families": finalize(buckets["families"]), "fields": finalize(buckets["fields"]),
            "datasets": finalize(buckets["datasets"]),
            "note": "Historical conditional-performance priors are descriptive, benchmark-specific, and never substitute for fresh evidence. Unknown fields/datasets/families receive no negative score."}
