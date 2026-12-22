from __future__ import annotations

import math
import os
from typing import Any

import pandas as pd
import requests

FRED_OBSERVATIONS_URL = "https://api.stlouisfed.org/fred/series/observations"

PROVIDERS = {
    "fred": {
        "id": "fred",
        "name": "FRED",
        "kind": "official_api",
        "requires_key": True,
        "key_name": "fred",
        "key_env": "FRED_API_KEY",
        "capabilities": ["benchmark", "macro", "liquidity", "volatility", "credit"],
        "notes": "Federal Reserve Economic Data. Historical observations may contain revisions; ACE records this as a descriptive-regime limitation.",
    },
}

ALLOWED_AUX_ROLES = {
    "liquidity_stress",
    "volatility_proxy",
    "credit_spread",
    "macro_stress",
    "rates",
}


def provider_catalog() -> list[dict]:
    out = []
    for p in PROVIDERS.values():
        row = dict(p)
        row["key_set"] = bool(os.environ.get(str(p.get("key_env") or "")))
        out.append(row)
    return out


def _finite(value: Any) -> float | None:
    try:
        x = float(value)
        return x if math.isfinite(x) else None
    except Exception:
        return None


def _fred_observations(series_id: str, *, api_key: str, start: str = "", end: str = "", timeout: float = 20.0, min_points: int = 3) -> pd.DataFrame:
    sid = str(series_id or "").strip().upper()
    if not sid:
        raise ValueError("FRED series_id is required")
    if not api_key:
        raise ValueError("FRED API key is not configured. Add it in Settings → API keys.")
    params = {"series_id": sid, "api_key": api_key, "file_type": "json", "sort_order": "asc", "limit": 100000}
    if start:
        params["observation_start"] = str(start)
    if end:
        params["observation_end"] = str(end)
    try:
        response = requests.get(FRED_OBSERVATIONS_URL, params=params, timeout=max(5.0, float(timeout)))
        response.raise_for_status()
        payload = response.json()
    except requests.RequestException as exc:
        raise ValueError(f"FRED request failed: {exc}") from exc
    except Exception as exc:
        raise ValueError(f"FRED returned an unreadable response: {exc}") from exc
    rows = []
    for obs in payload.get("observations") or []:
        value = _finite(obs.get("value"))
        date = pd.to_datetime(obs.get("date"), errors="coerce")
        if value is None or pd.isna(date):
            continue
        rows.append({"date": date, "value": value})
    if len(rows) < max(1, int(min_points)):
        raise ValueError(f"FRED series {sid} returned fewer than {max(1, int(min_points))} finite observations.")
    return pd.DataFrame(rows).drop_duplicates("date", keep="last").sort_values("date").set_index("date")


def fetch_fred(*, benchmark_series_id: str, auxiliary: dict[str, str] | None = None,
               start: str = "", end: str = "", api_key: str = "", max_staleness_days: int = 14,
               timeout: float = 20.0) -> dict:
    """Fetch one benchmark plus optional independent context series from FRED.

    Auxiliary roles are deliberately constrained and all alignment is backward/causal: a benchmark
    date may use only the most recent auxiliary observation at or before that date, never a future
    value.  Historical FRED data can contain revisions, so this remains descriptive regime context,
    not a claim about point-in-time macro data availability.
    """
    key = str(api_key or os.environ.get("FRED_API_KEY") or "").strip()
    bench_id = str(benchmark_series_id or "").strip().upper()
    bench = _fred_observations(bench_id, api_key=key, start=start, end=end, timeout=timeout).rename(columns={"value": "level"})
    base = bench.reset_index().sort_values("date")
    aux_meta = []
    for role, series_id in (auxiliary or {}).items():
        role = str(role or "").strip().lower()
        sid = str(series_id or "").strip().upper()
        if not sid:
            continue
        if role not in ALLOWED_AUX_ROLES:
            raise ValueError(f"Unsupported FRED auxiliary role {role!r}. Allowed: {', '.join(sorted(ALLOWED_AUX_ROLES))}")
        aux = _fred_observations(sid, api_key=key, start=start, end=end, timeout=timeout, min_points=1).rename(columns={"value": role}).reset_index().sort_values("date")
        base = pd.merge_asof(base.sort_values("date"), aux, on="date", direction="backward",
                             tolerance=pd.Timedelta(days=max(0, int(max_staleness_days))))
        aux_meta.append({"role": role, "series_id": sid, "observations": int(aux[role].notna().sum())})
    rows = []
    for _, r in base.iterrows():
        row = {"date": str(pd.Timestamp(r["date"]).date()), "level": _finite(r.get("level"))}
        for role in ALLOWED_AUX_ROLES:
            v = _finite(r.get(role))
            if v is not None:
                row[role] = v
        if row["level"] is not None:
            rows.append(row)
    if len(rows) < 3:
        raise ValueError("Provider fetch produced fewer than three usable benchmark rows.")
    return {
        "provider": "fred",
        "benchmark_id": bench_id,
        "rows": rows,
        "metadata": {
            "provider": "fred",
            "benchmark_series_id": bench_id,
            "auxiliary_series": aux_meta,
            "alignment": "backward_asof",
            "max_staleness_days": max(0, int(max_staleness_days)),
            "revision_risk": "FRED historical observations may be revised. ACE treats macro/regime conditioning as descriptive unless a point-in-time vintage source is supplied.",
        },
    }


def fetch_provider(provider: str, **kwargs) -> dict:
    name = str(provider or "").lower().strip()
    if name == "fred":
        return fetch_fred(**kwargs)
    raise ValueError(f"Unknown market-regime provider {provider!r}")
