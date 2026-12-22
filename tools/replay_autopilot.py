"""Replay saved AutoPilot ranking offline: python tools/replay_autopilot.py bundle.json."""
import json
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/"backend"),str(ROOT/"backend"/"vendor")]
from app.forge.service import _aggregate, _frontier

bundle=json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
if bundle.get("format")!="ace-autopilot-v2":
    raise SystemExit("Unsupported experiment bundle")
ranked=_frontier(_aggregate(bundle["rows"]))
ranked.sort(key=lambda r:(-r["contexts"],-r["robust_score"],r["complexity"]))
expected={r["expression"]:r["robust_score"] for r in bundle.get("result",{}).get("results",[])}
if expected and any(abs(expected.get(r["expression"],float("inf"))-r["robust_score"])>1e-9 for r in ranked):
    raise SystemExit("Ranking differs; use the engine version that created this bundle")
print(json.dumps({"seed":bundle["request"]["seed"],"matched":bool(expected),"ranking":ranked},indent=2))
