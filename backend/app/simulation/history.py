"""Preserve already-returned history without a second BRAIN request."""
import math


def fetched_history(result):
    pnl = result.get("pnl")
    yearly = result.get("stats")
    if not hasattr(pnl, "empty") or pnl.empty or not hasattr(yearly, "empty") or yearly.empty:
        return None
    # ace_lib returns cumulative PnL with `date` as the index, not a column.
    if "date" in str(pnl.index.name or "").lower():
        pnl = pnl.reset_index()
    columns = list(pnl.columns)
    date = next((c for c in columns if "date" in str(c).lower()), None)
    value = next((c for c in columns if "pnl" in str(c).lower()), None)
    if date is None or value is None:
        return None
    points = []
    for _, row in pnl.iterrows():
        try:
            n = float(row[value])
            if math.isfinite(n):
                points.append({"date":str(row[date])[:10],"pnl":n})
        except (TypeError, ValueError):
            pass
    points.sort(key=lambda r:r["date"])
    peak = float("-inf"); drawdown = 0.
    for p in points:
        peak = max(peak,p["pnl"]);drawdown=min(drawdown,p["pnl"]-peak)
    return {"pnl":{"points":points,"max_drawdown":drawdown},"yearly":yearly.to_dict(orient="records")}
