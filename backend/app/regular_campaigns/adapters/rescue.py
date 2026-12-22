from copy import deepcopy
from uuid import UUID, uuid5

from app.rescue_tuner.clinic import evaluate_near_miss
from app.rescue_tuner.execution import reserve_attempt_record
from app.rescue_tuner.settings_tuner import TUNABLE_SETTINGS, preview_settings


def suggest(candidate, train, profile):
    plan = evaluate_near_miss(
        {**train["metrics"], "expression": candidate["expression"], "settings": candidate["settings"],
         "gates": train.get("gates", []), "gates_complete": train.get("gates_complete", False),
         "verified": True, "status": train.get("status"), "submitted": False, "skipped": False},
        known_fields=set(profile["fields"]), domains=profile.get("domains", {}),
    )
    if plan["eligibility"] != "NEAR_MISS":
        return None, plan["reasons"]
    for suggestion in plan.get("suggestions", []):
        if suggestion["parameter"] != "decay" or suggestion["change"] is None:
            continue
        value = suggestion["change"]["value"]
        if type(value) is not int:
            continue
        base = candidate["settings"]
        levels = {key: [base[key]] for key in TUNABLE_SETTINGS}
        levels["decay"] = [value]
        periods = profile["periods"]
        tuned = preview_settings(
            candidate["expression"], base, scope={"region": profile["region"]},
            study_window=(periods["train"][0], periods["train"][-1]),
            holdout_window=(periods["validation"][0], periods["validation"][-1]),
            field_metadata=profile.get("field_metadata", {}),
            context_domains={(profile["region"], base["delay"], base["universe"]):
                             profile.get("settings_levels", {})},
            mode="BRUTE_FORCE", levels=levels, objective="FITNESS", send_cap=1,
        )
        variants = [row for row in tuned["tuples"] if row["status"] in {"REUSE", "ELIGIBLE"}]
        if tuned.get("can_confirm") and variants:
            return {**candidate, "settings": {**base, "decay": value}}, []
    return None, ["NO_VERIFIED_SINGLE_VARIANT"]


def charge(work, job_id, trials, plan_seal, now):
    if work.stage not in {"rescue", "robustness"}:
        return
    entries = deepcopy(work.source_attempts)
    for trial in trials:
        entry = entries.setdefault(trial, dict(attempts=[], preflight_refs=[], state="PENDING"))
        reserve_attempt_record(entry, str(uuid5(UUID(job_id), trial)), job_id, now, preflight_ref=plan_seal)
    work.source_attempts = entries


def update_charge(work, trial=None, *, state, proof=None, now=None):
    if not work.source_attempts:
        return
    entries = deepcopy(work.source_attempts)
    for key, entry in entries.items():
        if trial is not None and key != trial:
            continue
        attempt = entry["attempts"][-1]
        if attempt["state"] in {"SENT", "RESERVED"}:
            entry["state"] = attempt["state"] = state
            if state == "SENT":
                attempt["sent_at"] = now.isoformat()
            elif state == "CANCELLED_UNSENT":
                attempt["charged"] = False
            if proof:
                attempt["disposition"] = proof
    work.source_attempts = entries
