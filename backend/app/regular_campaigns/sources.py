"""Build a stable, replayable campaign proposal pool using saved evidence only."""
from collections import Counter
from copy import deepcopy

from app.generation.service import campaign_saved_expressions
from app.quality_guards.ast_dedup import core_hash
from .adapters import catalog, forge, generation
from .errors import CampaignError
from .identity import digest, trial_key


def build(profile, base, plan, *, records, now):
    view = catalog.Catalog(profile, datasets=plan.get("datasets", []), pyramid=plan.get("pyramid"))
    if plan["catalog_version"] != view.version:
        raise CampaignError("CATALOG_CHANGED", "The saved proposal catalog changed.")
    candidates, reserves, external_costs = {}, {}, {}
    rejected = []
    processed = set()
    field_counts, template_counts, family_counts = Counter(), Counter(), Counter()
    limits = {key: plan.get(key, default) for key, default in (
        ("limit", 150), ("per_field", 12), ("per_template", 40), ("per_family", 50),
    )}
    settings = profile["settings"]
    context = {key: settings[key] for key in ("universe", "delay")}
    context["instrument"] = settings.get("instrument", settings.get("instrumentType"))

    def reject(kind, value, code):
        rejected.append({"kind": kind, "input": value, "reason": code})

    def add(expression, origin):
        kind = origin["kind"]
        fields, reason = view.inspect(expression)
        if reason or (origin.get("external") and not set(fields) <= set(origin["external"]["allowed_fields"])):
            reject(kind, expression, reason or "EXTERNAL_FIELD_OUTSIDE_GRANT")
            return
        key = trial_key(profile["owner"], expression, settings)
        family = core_hash(expression)
        template = origin.get("template") or family
        origin = {**origin, "fields": [
            {"id": field, **{k: view.fields[field].get(k) for k in ("type", "dataset", "coverage", "period")}}
            for field in fields
        ], "template": template}
        row = candidates.get(key) or reserves.get(key)
        if row:
            if origin not in row["origins"]:
                row["origins"].append(origin)
            return
        reason = next((code for exceeded, code in (
            (len(candidates) >= limits["limit"], "POOL_CAP"),
            (any(field_counts[f] >= limits["per_field"] for f in fields), "FIELD_CAP"),
            (template_counts[template] >= limits["per_template"], "TEMPLATE_CAP"),
            (family_counts[family] >= limits["per_family"], "FAMILY_CAP"),
        ) if exceeded), None)
        if reason:
            reserves[key] = {"expression": expression, "origins": [origin], "reason": reason}
            return
        field_counts.update(fields)
        template_counts[template] += 1
        family_counts[family] += 1
        candidates[key] = {"expression": expression, "family": family, "origins": [origin]}

    for index, part in enumerate(plan["sources"]):
        kind = part["kind"]
        part_key = digest(part)
        if part_key in processed:
            reject(kind, kind, "SOURCE_REPLAY_DUPLICATE")
            continue
        processed.add(part_key)
        if any(part.get(key, value) != value for key, value in context.items()):
            reject(kind, kind, "SOURCE_PROFILE_MISMATCH")
            continue
        origin = {"kind": kind, "source_order": index, "source_revision": part_key, "method": part.get("method", "SAVED"),
                  "seed": part.get("seed"), "template": part.get("template")}
        method = origin["method"]
        if method == "RUNNER" or kind == "AUTOPILOT" and method == "SAVED" and not part.get("expressions"):
            reject(kind, kind, "SOURCE_DISPATCH_UNSEPARABLE")
            continue
        if method == "EXTERNAL":
            expressions, reason, external = generation.stored_output(records, profile["owner"], profile, part, now)
            if external:
                external_costs[external["record_ref"]] = external
            if reason:
                reject(kind, part.get("saved_ref") or kind, reason)
                if external:
                    rejected[-1]["external"] = external
                continue
            for expression in expressions:
                add(expression, {**origin, "external": external})
            continue

        eligible = {}
        if kind in {"DATA", "STRATEGY"} or kind == "AUTOPILOT" and method == "LOCAL":
            selected = part.get("fields", [])
            if kind == "STRATEGY":
                selected = [field for item in part.get("hypotheses", []) for field in item["fields"]]
            scoped_datasets = set(part.get("datasets", []))
            for field in view.selected(selected):
                if scoped_datasets and view.fields.get(field, {}).get("dataset") not in scoped_datasets:
                    continue
                if reason := view.field_issue(field):
                    reject(kind, field, reason)
                else:
                    eligible[field] = view.fields[field]["type"]
        if kind == "STRATEGY":
            for expression, field, hypothesis in generation.hypothesis_rows(
                    part, eligible, can_rank="rank" in view.registry, can_reduce="vec_avg" in view.registry):
                if expression:
                    add(expression, {**origin, "hypothesis": hypothesis})
                elif field in eligible:
                    reject(kind, field, "NO_VERIFIED_TRANSFORM")
        elif kind == "DATA" or kind == "AUTOPILOT" and method == "LOCAL":
            for item in forge.proposals(eligible, view, origin["seed"] if kind == "AUTOPILOT" else None):
                if kind != "DATA" or item["operator"] == "rank":
                    add(item["expression"], {**origin, "parameters": item["parameters"]})
            if eligible and "rank" not in view.registry and kind == "DATA":
                reject(kind, kind, "NO_VERIFIED_TRANSFORM")
        else:
            for expression in campaign_saved_expressions(part.get("expressions", [])):
                add(expression, origin)

    body = {
        "catalog_version": view.version, "catalog_digest": view.fingerprint, "base_digest": digest(base),
        "plan": deepcopy(plan), "context": context, "candidates": list(candidates.values()),
        "rejected": rejected, "reserves": list(reserves.values()), "external_costs": list(external_costs.values()),
    }
    return {**body, "digest": digest(body)}


def materialize(profile, base, snapshot):
    local = catalog.Catalog(profile)
    if (snapshot["catalog_version"], snapshot["catalog_digest"], snapshot["base_digest"]) != (
            local.version, local.fingerprint, digest(base)):
        raise CampaignError("CATALOG_CHANGED", "Saved pool no longer matches the verified profile or catalog.")
    if digest({k: v for k, v in snapshot.items() if k != "digest"}) != snapshot["digest"]:
        raise CampaignError("SOURCE_CHANGED", "Proposal snapshot no longer matches its saved digest.")
    expressions = [row["expression"] for row in snapshot["candidates"]]
    return {**base, "expressions": expressions, "proposal_pool": snapshot,
            "comparison": {"a_order": expressions, "train_priorities": {}}}


def provenance(pool, expression):
    return [origin for item in pool.get("proposal_pool", {}).get("candidates", [])
            if item["expression"] == expression for origin in item["origins"]]
