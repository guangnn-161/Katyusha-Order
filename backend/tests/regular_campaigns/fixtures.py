import json
from pathlib import Path
from datetime import datetime, timezone


DEMO = json.loads((Path(__file__).parent / "fixtures" / "twn.json").read_text(encoding="utf-8"))
NOW = datetime(2026, 12, 18, 8, 0, tzinfo=timezone.utc)
UTC_NOW = lambda: NOW


def test_identity(account="fixture-account", generation="fixture-generation"):
    from app.regular_campaigns.scope import Identity
    return lambda: Identity(account, generation, frozenset(DEMO["account_regions"][account]))
