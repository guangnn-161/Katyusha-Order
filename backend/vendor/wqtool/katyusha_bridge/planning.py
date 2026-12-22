"""Read-only Regular plans. Use the same policy functions as the notebook."""
from contextlib import closing
from dataclasses import asdict
import json
import re
import sqlite3

from ..notebook_app import Settings, dataset_choices, preview_simulations, pyramid_multiplier, search_worker_count
from ..run_service import fingerprint
from ..simulation_queue import account_path

PARAMS = set(Settings.__dataclass_fields__) - {"window", "research_only", "extra_control", "rng_seed", "seeds"}


def seal(payload):
    return fingerprint(json.dumps(payload, sort_keys=True, allow_nan=False))


def _listed(row):
    return (isinstance(row.get("id"), str) and re.fullmatch(r"[a-zA-Z0-9_]+", row["id"])
            and (row.get("coverage") is None or float(row["coverage"]) > 0))


def catalog(client, region=None, delay=None, universe=None, datasets=()):
    markets = []
    for row in client.settings_catalog():
        if row.get("InstrumentType", "EQUITY") != "EQUITY":
            continue
        neutral = [s for s in row["Neutralization"] if s != "REGION_AGNOSTIC"]
        if row["Universe"] and neutral and row["Region"] != "ALL":
            markets.append(dict(region=row["Region"], delay=int(row["Delay"]),
                                universes=list(row["Universe"]), neutralizations=neutral))
    if not markets:
        raise ValueError("No Regular market")
    region = region or next((m["region"] for m in markets if m["region"] == "USA"), markets[0]["region"])
    options = [m for m in markets if m["region"] == region and (delay is None or delay == m["delay"])]
    if not options:
        raise ValueError("Market unavailable")
    selected = next((m for m in options if m["delay"] == 1), options[0])
    delay = selected["delay"]
    choices = selected["universes"]
    universe = universe or ("TOP3000" if "TOP3000" in choices else choices[0])
    if universe not in choices:
        raise ValueError("Universe unavailable")
    context = (region, universe, delay)
    rows = client.datasets(*context)
    sources = [dict(id=r["id"], pyramid=pyramid_multiplier(r.get("pyramidMultiplier"))) for r in rows if _listed(r)]
    exclusions = [str(r.get("id")) + " · coverage 0 hoặc nguồn không phù hợp" for r in rows if not _listed(r)]
    if not sources or set(datasets) - {s["id"] for s in sources}:
        raise ValueError("Dataset unavailable")
    fields = []
    for ds in dict.fromkeys(datasets):
        for f in client.fields(ds, *context):
            if _listed(f) and f.get("type") in ("MATRIX", "VECTOR"):
                fields.append(dict(dataset_id=ds, field_id=f["id"], type=f["type"]))
    result = dict(markets=markets, region=region, delay=delay, universe=universe, datasets=sources,
                  fields=fields, exclusions=exclusions, operators=sorted(client.regular_operators()))
    return dict(result, catalog_revision=seal(result))


class InsufficientQuota(ValueError):
    """No reservation may be issued under the current quota."""


def _quota(root, account):
    path = account_path(root, account)
    if path.exists():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT remaining,due FROM throttle WHERE singleton=1").fetchone()
            if row and str(row[0]).isdigit():
                return int(row[0])
    return None


def prepare(client, root, request, *, offline=False):
    data = dict(request)
    revision = data.pop("catalog_revision")
    mode = data.pop("mode", "finite")
    if (mode not in ("finite", "continuous") or not 1 <= data.get("rounds", 1) <= 15 or
            type(data.get("rounds", 1)) is not int or type(data.get("probes")) is not int
            or data.get("candidate_limit", 20) != 20 or set(data) - PARAMS - {"probes"}):
        raise ValueError("Invalid Regular cycle")
    for name in ("datasets", "windows"):
        values = data.get(name, [])
        if not isinstance(values, (list, tuple)) or len(set(values)) != len(values):
            raise ValueError("Invalid sequence")
        data[name] = tuple(values)
    data["seeds"] = data.pop("probes")
    config = Settings(**data, rng_seed=311 if offline else None)
    config.validate()
    listing = catalog(client, config.region, config.delay, config.universe, config.datasets)
    if revision != listing["catalog_revision"]:
        raise ValueError("Catalog changed")
    if not any(m["region"] == config.region and m["delay"] == config.delay and
               config.neutralization in m["neutralizations"] for m in listing["markets"]):
        raise ValueError("Neutralization unavailable")
    pairs = {(f["dataset_id"], f["field_id"]) for f in listing["fields"]}
    if set(config.field_scope) - pairs:
        raise ValueError("Field unavailable")
    available = dataset_choices([dict(id=r["id"], pyramidMultiplier=r["pyramid"])
                                 for r in listing["datasets"]], config)
    cost = preview_simulations(client, config)
    quota = _quota(root, client.account)
    if quota is not None and quota < cost["alpha_max"]:
        raise InsufficientQuota("Insufficient quota")
    # No trial is guaranteed reusable until the actual expressions have been generated.
    budget = {k: cost[k] for k in ("alpha_per_round", "alpha_max", "probe_max", "candidate_max",
                                    "mutation_max", "pruning_max")}
    budget.update(alpha_per_cycle=cost["alpha_max"], reuse_min=0, quota=quota,
                  workers=search_worker_count(config.effective_search_seeds, config.search_max_workers),
                  offline_evaluations=config.effective_search_seeds * config.effective_search_budget)
    warnings = ["Số lượt dùng lại được chốt khi hàng đợi đối chiếu từng công thức."]
    if quota is None:
        warnings.append("Chưa có số quota. Dự toán hiển thị mức tối đa.")
    if config.mixed_datasets and len(available) < 2:
        warnings.append("Chỉ có một nguồn phù hợp để ghép.")
    settings = asdict(config)
    manifest = dict(settings=settings, datasets=available)
    if mode == "continuous":
        manifest["mode"] = mode
        warnings.append("Chạy liên tục không giới hạn chu kỳ. Hạn mức BRAIN được tính lại mỗi chu kỳ.")
    return dict(manifest=manifest, effective_settings=settings, config_digest=seal(manifest),
                budget=budget, exclusions=listing["exclusions"], catalog_revision=revision, warnings=warnings)
