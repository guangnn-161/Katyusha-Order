"""One synchronized application service shared by HTTP, MCP and CLI."""
import json
import os
import threading
from pathlib import Path
from .brain import BrainClient, WQBError
from .catalog import Catalog
from .engine import Engine
from .models import AlphaPayload, CatalogQuery
from .store import Store


def default_state_dir() -> Path:
    return Path(os.environ.get("WQB_SUB_STATE_DIR", Path(__file__).resolve().parents[2] / "state")).resolve()


def summary(job: dict) -> dict:
    keys = ("id", "status", "type", "expression", "settings", "alpha_id", "simulation_url", "metrics", "settings_match", "error",
            "created_at", "updated_at", "next_poll_at", "deduplicated")
    return {k: job[k] for k in keys if k in job}


class Service:
    def __init__(self, state_dir=None, *, live_enabled=False, client=None):
        self.state_dir = Path(state_dir or default_state_dir())
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.store = Store(self.state_dir / "wqb.sqlite")
        self.client = client or BrainClient(self.state_dir)
        self.catalog = Catalog(self.store, self.client)
        self.engine = Engine(self.store, self.client)
        self.live_enabled = live_enabled
        self.lock = threading.RLock()

    def capabilities(self):
        return {"name": "WQB_Sub", "version": "0.1.0", "live_worker_enabled": self.live_enabled,
                "workflow": ["get_settings_options", "discover datasets", "discover fields", "discover operators",
                             "validate_alpha", "enqueue_alpha", "run_jobs", "get_job"],
                "settings_policy": "Original submitted settings are stored and sent without injecting defaults.",
                "catalog_policy": "One bounded cached page per call; follow next_offset.",
                "theme": "datasets: true=themed, false=unthemed, null=all; no named-theme endpoint established.",
                "data": "Catalog metadata, field identifiers, types and descriptions; not a bulk raw market-data download.",
                "simulation_types": ["REGULAR", "SUPER"], "submission_supported": False,
                "auth_recovery": "Human runs wqb-sub login / auth-complete locally, then resumes paused jobs.",
                "ambiguous_recovery": "Reconcile manually; attach known simulation receipt. Never auto-resubmit."}

    def validate(self, payload: dict):
        parsed = AlphaPayload.model_validate(payload)
        return {"valid": True, "validation_scope": "local payload shape only; BRAIN checks expression and account settings",
                "payload": parsed.wire()}

    def enqueue(self, payload: dict):
        parsed = AlphaPayload.model_validate(payload)
        with self.lock:
            return summary(self.store.enqueue(parsed.wire()))

    def discover(self, query: dict):
        parsed = CatalogQuery.model_validate(query)
        with self.lock: return self.catalog.page(parsed)

    def options(self, refresh=False):
        with self.lock: return self.catalog.options(refresh)

    def auth_status(self):
        with self.lock: return self.client.auth_status()

    def tick(self, max_jobs=10):
        if not self.live_enabled:
            raise WQBError("LIVE_DISABLED", "Start with --live-worker (HTTP) or --live (CLI/MCP) to execute queued simulations.")
        if type(max_jobs) is not int or not 1 <= max_jobs <= 100:
            raise ValueError("max_jobs must be between 1 and 100.")
        with self.lock:
            result = self.engine.tick(max_jobs=max_jobs)
            return {**result, "jobs": [summary(j) for j in result.get("jobs", [])]}

    def jobs(self, status=None, limit=50, offset=0):
        with self.lock:
            result = self.store.list_jobs(status=status, limit=limit, offset=offset)
            return {**result, "items": [summary(j) for j in result["items"]]}

    def job(self, job_id: str, full=False):
        with self.lock:
            job = self.store.get_job(job_id)
            return job if full else summary(job)

    def resume(self, job_id):
        with self.lock: return summary(self.store.resume_job(job_id))

    def cancel(self, job_id):
        with self.lock: return summary(self.store.cancel_job(job_id))

    def attach(self, job_id, simulation_url):
        # BrainClient validates same-origin when polling; validate now before persistence too.
        from urllib.parse import urlsplit, urljoin
        url = urljoin("https://api.worldquantbrain.com/", simulation_url)
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc != "api.worldquantbrain.com" or not parts.path.startswith("/simulations/") or parts.query or parts.fragment:
            raise ValueError("Receipt must be a same-origin /simulations/{id} URL without query or fragment.")
        with self.lock: return summary(self.store.attach_receipt(job_id, url))

    def alpha(self, alpha_id):
        with self.lock: return self.client.alpha(alpha_id)

    def recordset(self, alpha_id, name, offset=0, limit=200):
        if name not in ("pnl", "daily-pnl", "yearly-stats"):
            raise ValueError("Choose pnl, daily-pnl or yearly-stats.")
        with self.lock:
            key = f"recordset:{alpha_id}:{name}"
            entry = self.store.cache_get(key)
            cached = entry is not None
            if entry is None:
                raw = self.client.recordset(alpha_id, name)
                self.store.cache_put(key, raw, ttl=3600)
                entry = self.store.cache_get(key)
            raw = entry["value"]
            rows = raw.get("records", [])
            properties = raw.get("schema", {}).get("properties", [])
            columns = [x.get("name") for x in properties] if isinstance(properties, list) else list(properties)
            return {"alpha_id": alpha_id, "name": name, "schema": raw.get("schema"), "columns": columns,
                    "records": rows[offset:offset + limit], "count": len(rows), "offset": offset, "limit": limit,
                    "next_offset": offset + limit if offset + limit < len(rows) else None,
                    "cached": cached, "cached_at": entry["cached_at"]}
