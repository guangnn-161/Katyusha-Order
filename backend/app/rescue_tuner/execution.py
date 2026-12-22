"""Scoped settings studies and robustness audits with durable simulation steps."""

from datetime import date, datetime, timedelta
from threading import RLock
from uuid import uuid4

from app.db import models as M
from app.ops_center.jobs import JobCenterError, resolve_dispatch, response_receipt
from app.submission_hub.service import _iso, _timestamp, begin_immediate

from . import history, robustness, service as core, settings_tuner as tuner


_TERMINAL = {"SEALED", "CANCELLED"}
_UNRESOLVED = {"RESERVED", "SENT", "NEEDS_RECONCILE"}
_RETRYABLE = {"FAILED", "CANCELLED"}
_AVAILABLE = {"PENDING", "BLOCKED"}
_CLEARED = dict.fromkeys(("confirmation_id", "confirmation_hash", "confirmation_json",
                         "confirmed_at", "confirm_expires_at"))
_WORKFLOWS = {
    "settings": (M.RescueSettingsStudy, "study_id", "SETTINGS", "trials_json", "tuples", "tuple_id", 1),
    "robustness": (M.RescueRobustnessAudit, "audit_id", "ROBUSTNESS", "variants_json", "variants", "variant_id", 8),
}
# Serialize the final local capability check and handoff within this app process.
_HANDOFF = RLock()


def _conflict(code, message):
    return core.RescueTunerError(code, message, {"refresh_required": True} if code == "BASIS_CHANGED" else None)


def _period(value):
    try:
        if not isinstance(value, dict) or value.keys() != {"from", "to", "calendar_ref"}:
            raise ValueError
        start, end = (datetime.fromisoformat(value[key]) for key in ("from", "to"))
        ref = value["calendar_ref"]
        if isinstance(ref, dict):
            ref = core._reference(ref, {"CALENDAR"})
        elif not isinstance(ref, str) or not ref.strip():
            raise ValueError
        if start.utcoffset() != timedelta(0) or end.utcoffset() != timedelta(0) or start >= end:
            raise ValueError
        return {"from": _iso(start), "to": _iso(end), "calendar_ref": ref}
    except (TypeError, ValueError, OverflowError, KeyError):
        raise core._invalid("Expected ordered UTC bounds and a local calendar reference.") from None


def _earliest(*sources):
    deadlines = (_timestamp(source["expires_at"]) for source in sources if source and source.get("expires_at"))
    return min(deadlines, default=None)


def _live_source(source, now):
    try:
        expiry = _earliest(source)
        return bool(source) and (expiry is None or now < expiry)
    except (TypeError, ValueError, OverflowError):
        return False


def _receipt_evidence(value):
    # Only measurement inputs are persisted or supplied to the offline judges.
    allowed = {"alpha_id", "reference", "fitness", "annual_net_returns", "drawdown", "pnl",
               "prod_corr", "prod_corr_verified", "expires_at"}
    return core._safe_evidence({key: item for key, item in value.items() if key in allowed})


def _guard_basis(basis):
    if not basis:
        return None
    steps = {step["step"]: step.get("detail") or {} for step in basis.get("steps", ())}
    policy = steps.get("EXPRESSION_GUARD", {}).get("policy", {})
    field = steps.get("FIELD_BLACKLIST", {})
    dedup = steps.get("AST_DEDUP", {})
    return [basis["decision_hash"], basis["eligible"], basis["blocking_checks_complete"],
            policy.get("strict_self_ratio"), policy.get("dedup_similarity_threshold"),
            field.get("active_overrides", []),
            [match for match in dedup.get("exact_matches", ()) if match.get("context_match") != "DIFFERENT"],
            bool(dedup.get("coverage", {}).get("unparsed"))]


def _guard_expiry(basis):
    if not basis:
        return None
    bounds = [basis.get("expires_at")]
    for step in basis.get("steps", ()):
        for override in (step.get("detail") or {}).get("active_overrides", ()):
            bounds.append(override.get("expires_at") or override.get("until"))
    return min((_timestamp(bound) for bound in bounds if bound), default=None)


def _correlated_reply(result, args):
    return (isinstance(result, dict) and result.get("verified") is True
            and all(result.get(field) == args[field] for field in ("scope", "attempt_id", "fingerprint")))


def reserve_attempt_record(entry, attempt_id, operation, now, *, preflight_ref):
    """Prepare the charged record in the caller's existing write transaction."""
    attempts = entry["attempts"]
    previous = next((row for row in attempts if row["id"] == attempt_id), None)
    if previous is not None:
        if previous["operation_id"] != operation or previous["preflight_run_id"] != preflight_ref:
            raise _conflict("BASIS_CHANGED", "This source attempt belongs to another plan.")
        return previous
    attempt = dict(id=attempt_id, ordinal=len(attempts) + 1, state="RESERVED", charged=True,
                   reserved_at=_iso(now), sent_at=None, operation_id=operation, preflight_run_id=preflight_ref,
                   prior_state=entry["state"])
    attempts.append(attempt)
    entry.update(state="RESERVED", preflight_refs=[*entry["preflight_refs"], preflight_ref], reason=None)
    return attempt


class RescueExecution:
    """Implementation behind the service's settings and robustness commands.

    The optional executor implements simulate(scope, attempt_id, fingerprint,
    expression, settings, period, item_id) and poll_receipt(scope, attempt_id,
    fingerprint, provider_receipt), using keyword arguments. Responses echo the
    scope, attempt ID and fingerprint. Verified terminal responses have state
    COMPLETED, FAILED or CANCELLED; a known pending response carries a receipt.
    A verified guaranteed_unsent response may release a simulation reservation.
    The generation adapter may supply a string or a mapping with generation,
    expires_at and allowed_operations. These inputs are local capabilities.
    """

    def __init__(self, service):
        self.service = service

    @staticmethod
    def _config(kind, config):
        config = dict(config)
        config["candidate_ref"] = core._reference(config.get("candidate_ref"), core._CANDIDATES)
        config["holdout_period"] = _period(config.get("holdout_period"))
        seed, allow_none, cap = config.get("seed", 0), config.get("allow_none", False), config.get("send_cap")
        limit = 24 if kind == "settings" else 48
        if (type(seed) is not int or not 0 <= seed < 2**53 or type(allow_none) is not bool
                or (cap is not None and (type(cap) is not int or not 0 <= cap <= limit))):
            raise core._invalid("Invalid seed, send cap or NONE opt-in.")
        config.update(seed=seed, allow_none=allow_none, send_cap=limit if cap is None else cap)
        if kind == "settings":
            study, holdout = _period(config.get("study_period")), config["holdout_period"]
            if not (study["to"] <= holdout["from"] or holdout["to"] <= study["from"]):
                raise core._invalid("Study and holdout periods must be disjoint.")
            mode = core._choice(config.get("mode"), tuner._MODES, "study mode")
            objective = core._choice(config.get("objective", "NET_CALMAR"), tuner._OBJECTIVES, "study objective")
            levels = config.get("levels")
            if mode == "TURNOVER_RESCUE_PRESET":
                if levels is not None:
                    raise core._invalid("The preset uses fixed levels.")
            else:
                try:
                    if (not isinstance(levels, dict) or set(levels) != set(tuner.TUNABLE_SETTINGS)
                            or any(not isinstance(items, (list, tuple)) or not items for items in levels.values())):
                        raise ValueError
                    levels = {key: sorted({tuner._setting_value(key, item) for item in items})
                              for key, items in levels.items()}
                except (TypeError, ValueError, ArithmeticError):
                    raise core._invalid("Expected verified level selections for all six tunable settings.") from None
            config.update(study_period=study, mode=mode, objective=objective, levels=levels)
        return config

    def _sources(self, db, account, region, now, config, kind):
        service = self.service
        scope = dict(account_id=account, region=region)
        policy = service._policy_view(service._policy(db, account, region), region)
        candidate = service._resolve_candidate(db, account, region, config["candidate_ref"], now)
        library = service._snapshot(service._library_provider, db, account, region, now)
        catalog = service._snapshot(service._catalog_provider, db, account, region, now)
        library = library if _live_source(library, now) else {}
        catalog = catalog if _live_source(catalog, now) else {}
        calendar, dates = service._calendar(catalog, region)
        calendar = calendar if _live_source(calendar, now) else {}
        dates = dates if calendar else []
        blockers = []
        for period_name in ("study_period", "holdout_period"):
            if period_name not in config:
                continue
            period = config[period_name]
            ref = period["calendar_ref"]
            ref_id = ref["id"] if isinstance(ref, dict) else ref
            if ref_id != calendar.get("id") or not robustness._period_endpoints(period, dates):
                blockers.append(period_name.upper() + "_CALENDAR_UNVERIFIED")
        if config["candidate_ref"]["kind"] == "ALPHA" and not library:
            blockers.append("CANDIDATE_SOURCE_EXPIRED")
        metadata = catalog.get("field_metadata", {})
        domains = {}
        for context in catalog.get("context_domains", ()):
            if isinstance(context, dict) and isinstance(context.get("triple"), list):
                triple = tuple(context["triple"])
                if len(triple) == 3:
                    domain = dict(context)
                    for key in ("allowed_tuples", "excluded_tuples"):
                        if key in domain:
                            domain[key] = [tuple(tuner._setting_value(axis, value) for axis, value in
                                                 zip(tuner.TUNABLE_SETTINGS, values)) for values in domain[key]]
                    domains[triple] = domain
        expression, settings = candidate["expression"], candidate["settings"]
        actual_context = (region, settings["delay"], settings["universe"])
        parameters = catalog.get("robustness_domains", {})
        if kind == "robustness":
            setting_domain = domains.get(actual_context, {})
            for key in ("decay", "truncation", "neutralization", "maxTrade"):
                levels = setting_domain.get("levels", {}).get(key)
                if key not in parameters:
                    parameters[key] = dict(verified=setting_domain.get("verified") is True
                                           and not setting_domain.get("conflicting") and bool(levels), levels=levels or [])
            fields = []
            relevant_domains = parameters
        else:
            fields = tuner.metadata_intersection(expression, metadata, region=region)["field_metadata"]
            triples = {tuple(triple) for field in fields for triple in field["triples"]}
            relevant_domains = [domains[key] for key in sorted(triples & domains.keys())]
        expiry = _earliest(library, catalog, calendar)
        source_hash = core._hash("execution-source", [scope, candidate["fingerprint"], config["candidate_ref"],
                                 policy["revision"], calendar.get("id"), dates, calendar.get("complete_years"),
                                 fields, relevant_domains, expiry, blockers])
        return dict(scope=scope, policy=policy, candidate=candidate, library=library, calendar=calendar,
                    dates=dates, metadata=metadata, domains=domains, parameters=parameters, blockers=blockers,
                    expires_at=_iso(expiry) if expiry else None, source_hash=source_hash)

    @staticmethod
    def _saved_evidence(db, kind, sources, config, subject_id, now):
        model, _, _, column, _, _, _ = _WORKFLOWS[kind]
        scope = sources["scope"]
        period = config["study_period"] if kind == "settings" else config["holdout_period"]
        key = "settings_evidence" if kind == "settings" else "robustness_evidence"
        rows = sources["library"].get(key, ())
        rows = list(rows.values() if isinstance(rows, dict) else rows)
        candidate = sources["candidate"]
        for saved in db.scalars(core._scope_query(model, scope["account_id"], scope["region"]).order_by(model.id)):
            if saved.id == subject_id or (kind == "robustness" and saved.fingerprint != candidate["fingerprint"]):
                continue
            records = core._decode(getattr(saved, column))
            rows.extend({**item["outcome"], "reference": item["outcome"].get("reference") or item["key"]}
                        for item in records.values() if item["state"] == "COMPLETED" and item.get("outcome"))
        return [row for row in rows if isinstance(row, dict) and row.get("scope") == scope
                and row.get("period") == period and _live_source(row, now)]

    def _manifest(self, db, kind, account, region, actor, now, config, *, row=None, rationales=None):
        sources = self._sources(db, account, region, now, config, kind)
        candidate, policy, scope = (sources[key] for key in ("candidate", "policy", "scope"))
        expression, settings, fingerprint = (candidate[key] for key in ("expression", "settings", "fingerprint"))
        is_study = kind == "settings"
        _, _, _, column, items_key, id_key, _ = _WORKFLOWS[kind]
        entries = core._decode(getattr(row, column)) if row else {}
        cap = min(config["send_cap"], policy[f"{kind}_send_cap"])
        used = row.sends_used if row else 0
        saved = self._saved_evidence(db, kind, sources, config, row.id if row else None, now)
        reused = {}
        if is_study:
            # The pure enumerator takes date pairs. The lifecycle separately validates and
            # binds the original half-open UTC periods, including adjacent boundaries.
            study = tuple(config["study_period"][key][:10] for key in ("from", "to"))
            holdout = (date(1, 1, 1).isoformat(), date(1, 1, 2).isoformat())
            if study[0] <= holdout[1]:
                holdout = ("9999-12-30", "9999-12-31")
            if study[0] >= study[1]:
                raise core._invalid("Study period must span distinct UTC dates.")
            plan = tuner.preview_settings(expression, settings, scope=scope, study_window=study,
                                           holdout_window=holdout, field_metadata=sources["metadata"],
                                           context_domains=sources["domains"], **{key: config[key] for key in
                                           ("mode", "levels", "allow_none", "objective", "seed")})
            plan["holdout_window"] = [config["holdout_period"][key][:10] for key in ("from", "to")]
            reuse = tuner._reusable([{**item, "study_window": study} for item in saved], scope, study)
            for item in plan["tuples"]:
                original = item["tuple_id"]
                item["tuple_id"] = core._hash("settings-tuple", [original, config["study_period"]])
                item["expression"] = expression
                if original in reuse:
                    reused[item["tuple_id"]] = reuse[original]
            plan["study_period"] = config["study_period"]
        else:
            plan = robustness.generate_variants(expression, settings, scope=scope, domains=sources["parameters"],
                                               allow_none=config["allow_none"], rationales=rationales,
                                               baseline_required=True, holdout_period=config["holdout_period"])
            for item in plan["variants"]:
                key = item["variant_id"]
                matches = [value for value in saved if value.get("reference") and
                           robustness._verified_result(value, fingerprint, key, config["holdout_period"])]
                if key and matches and len({core._hash("robustness-reuse", {
                    field: value.get(field) for field in ("pnl", "prod_corr", "prod_corr_verified")
                }) for value in matches}) == 1:
                    reused[key] = min(matches, key=lambda value: core._hash("reuse-reference", value["reference"]))
        frozen = core._decode(row.manifest_json) if row else None
        domain = [dict(key=item[id_key], expression=item["expression"], settings=item["settings"],
                       obligations=item.get("obligation_ids")) for item in plan[items_key]]
        if row and (fingerprint != row.fingerprint or core._encode(domain) != core._encode(frozen["domain"])):
            raise _conflict("BASIS_CHANGED", "The frozen domain or candidate changed. Create a new lifecycle.")

        blockers = list(sources["blockers"])
        if is_study:
            blockers.extend(plan["reasons"])
        warnings, evidence, deadlines = {}, {}, [sources["expires_at"]]
        pending, reuse_count = 0, 0
        for item in plan[items_key]:
            key = item[id_key]
            if key is None:
                continue
            previous = entries.get(key, {})
            basis = self._preflight(db, account, region, actor, key, item, candidate)
            item["preflight"] = basis
            reuse = reused.get(key) if previous.get("state", "PENDING") in _AVAILABLE else None
            if reuse:
                evidence[key] = _receipt_evidence(reuse)
                item["reuse_ref"] = evidence[key]["reference"]
                deadlines.append(reuse.get("expires_at"))
                reuse_count += 1
            eligible = bool(basis and basis["eligible"])
            state = previous.get("state", "PENDING")
            if state in _AVAILABLE:
                state = "REUSE" if reuse else "PENDING" if eligible else "BLOCKED"
                pending += state == "PENDING"
                if not eligible and not reuse:
                    item["reasons"].append("PREFLIGHT_INELIGIBLE_OR_MISSING")
                    if is_study:
                        blockers.append("SETTINGS_PREFLIGHT_BLOCKED")
            if eligible and state in {"PENDING", *_RETRYABLE}:
                warnings.update((warning["id"], warning) for warning in basis["warnings"])
                expiry = _guard_expiry(basis)
                deadlines.append(_iso(expiry) if expiry else None)
            item["status" if is_study else "state"] = (
                "ELIGIBLE" if is_study and state == "PENDING" else "REUSED" if state == "REUSE" and not is_study else state)
        if not is_study:
            states = {item[id_key]: item["state"] for item in plan[items_key] if item[id_key]}
            for obligation in plan["obligations"]:
                if states.get(obligation["variant_id"]) == "BLOCKED":
                    obligation.update(state="BLOCKED", reason="PREFLIGHT_INELIGIBLE_OR_MISSING")
        remaining = max(0, cap - used)
        if is_study and plan["mode"] != "TPE" and pending > remaining:
            blockers.append("FIXED_SWEEP_EXCEEDS_SEND_CAP")
        if is_study and not plan["tuples"]:
            blockers.append("NO_ELIGIBLE_SETTINGS_TUPLES")
        if is_study and plan["mode"] == "TPE" and pending and not remaining and not reuse_count:
            blockers.append("SEND_CAP_EXHAUSTED")
        if cap < used:
            blockers.append("SEND_CAP_BELOW_SPENT")
        if not is_study and not plan["rationale_validation"]["valid"]:
            blockers.append(plan["rationale_validation"]["reason"])
        allowed = ["SIMULATE", "POLL_RECEIPT"]
        if blockers and row and self._unresolved(entries):
            allowed = ["POLL_RECEIPT"]
        elif blockers:
            allowed = []
        plan.update(fingerprint=fingerprint, holdout_period=config["holdout_period"], seed=config["seed"],
                    blockers=sorted(set(blockers)), warnings=[warnings[key] for key in sorted(warnings)],
                    policy_revision=policy["revision"], allowed_operations=allowed, can_confirm=bool(allowed),
                    required_new_sends=None if is_study and plan["mode"] == "TPE" else pending,
                    max_new_sends=min(remaining, pending), reuse_count=reuse_count, send_cap=cap, remaining=remaining)
        if is_study:
            plan["planned_order"] = (None if plan["mode"] == "TPE" else
                                     [item[id_key] for item in plan[items_key] if item["status"] != "BLOCKED"])
            if plan["mode"] == "TPE" and row:
                plan["chosen_prefix"] = core._decode(row.checkpoint_json).get("chosen_prefix", [])
        return dict(plan=plan, config=config, domain=domain, reuse=evidence,
                    source_hash=sources["source_hash"], valid_until=min(filter(None, deadlines), default=None),
                    calendar_dates=sources["dates"], complete_years=sources["calendar"].get("complete_years"),
                    production_neighbours=policy["production_neighbours"])

    def _preflight(self, db, account, region, actor, key, item, candidate):
        payload = dict(id=key, expression=item["expression"], settings=item["settings"])
        if item["expression"] == candidate["expression"] and item["settings"] == candidate["settings"]:
            payload["candidate_ref"] = candidate.get("candidate_ref")
        return self.service._preflights(db, account, region, actor, [payload]).get(key)

    @staticmethod
    def _public_plan(plan):
        return {key: value for key, value in plan.items() if key not in {"scope", "study_window", "holdout_window"}}

    def _event(self, row, actor, now, event_type, status, reason, **kwargs):
        subject = "study_id" if isinstance(row, M.RescueSettingsStudy) else "audit_id"
        return self.service._audit(row.account_id, row.region, actor, now, event_type, status,
                                   reason, **{subject: row.id}, **kwargs)

    @staticmethod
    def _ensure_open(row, checkpoint, now):
        if row.status in _TERMINAL:
            raise _conflict("STATE_CONFLICT", "The lifecycle is closed.")
        step = checkpoint.get("step") or {}
        if step.get("status") in {"ADMITTED", "RUNNING"} and now < _timestamp(step["lease_until"]):
            raise _conflict("STATE_CONFLICT", "An execution step is still active.")

    @staticmethod
    def _unresolved(entries):
        return any(entry["state"] in _UNRESOLVED for entry in entries.values())

    def _save(self, db, row, now, checkpoint, entries, **changes):
        column = "trials_json" if isinstance(row, M.RescueSettingsStudy) else "variants_json"
        self.service._cas(db, row, row.revision, checkpoint_json=core._encode(checkpoint),
                          updated_at=max(row.updated_at, now), **{column: core._encode(entries)}, **changes)

    def preview(self, kind, account, region, *, request_id, expected_revision, subject_id=None,
                actor_id=None, include_replay=False, rationales=None, **config):
        model, subject, prefix, column, _, _, _ = _WORKFLOWS[kind]
        region = history._region(region)
        if subject_id is not None:
            subject_id = history._uuid(subject_id)
            if config or rationales is not None:
                raise core._invalid("Refresh uses the saved configuration.")
        else:
            config = self._config(kind, config)
        if rationales is not None and not isinstance(rationales, dict):
            raise core._invalid("Expected occurrence rationales.")

        def mutate(db, actor, now, expected):
            refs, row, options, reasons = {}, None, config, rationales
            if subject_id:
                row = core._by_id(db, model, account, region, subject_id)
                core._check_revision(row.revision, expected)
                checkpoint, entries = core._decode(row.checkpoint_json), core._decode(getattr(row, column))
                self._ensure_open(row, checkpoint, now)
                options = core._decode(row.manifest_json)["config"]
                reasons = core._decode(row.rationales_json) if kind == "robustness" else None
                refs[subject] = subject_id
            else:
                core._check_revision(0, expected)
            manifest = self._manifest(db, kind, account, region, actor, now, options, row=row, rationales=reasons)
            digest = core._hash("preview", [manifest, subject_id, expected + 1 if row else None])
            plan = manifest["plan"]
            self.service._policy(db, account, region, now)
            event = self.service._audit(account, region, actor, now, f"{prefix}_PREVIEW",
                                       "INCOMPLETE" if plan["blockers"] else "COMPLETE", "Execution preview saved.", **refs)
            event.evidence_json = core._encode(dict(preview_hash=digest, manifest=manifest))
            response = dict(self._public_plan(plan), region=region, preview_id=event.id,
                            preview_event_id=event.id, preview_hash=digest)
            if row:
                checkpoint.update(preview_id=event.id, preview_hash=digest, preview_revision=expected + 1, step=None)
                self._apply_plan(kind, manifest, entries, checkpoint)
                self._save(db, row, now, checkpoint, entries, status="NEEDS_RECONCILE" if self._unresolved(entries)
                           else "DRAFT", **_CLEARED)
                response["subject_revision"] = expected + 1
            return response, event, 201

        return self.service._command(account, region, actor_id, request_id, expected_revision, f"{prefix}_PREVIEW",
                                     subject_id, dict(config=config, rationales=rationales), mutate,
                                     include_replay=include_replay)

    @staticmethod
    def _load_preview(db, kind, account, region, preview_id, preview_hash, subject_id=None):
        _, subject, prefix, _, _, _, _ = _WORKFLOWS[kind]
        event = core._by_id(db, M.RescueTunerAuditEvent, account, region, preview_id)
        if event.event_type != f"{prefix}_PREVIEW" or getattr(event, subject) != subject_id:
            raise core._missing()
        saved = core._decode(event.evidence_json)
        if saved["preview_hash"] != preview_hash:
            raise _conflict("HASH_MISMATCH", "The preview hash does not match the verified preview.")
        return saved["manifest"]

    @staticmethod
    def _apply_plan(kind, manifest, entries, checkpoint):
        _, _, _, _, items_key, id_key, _ = _WORKFLOWS[kind]
        for item in manifest["plan"][items_key]:
            key = item[id_key]
            if key is None:
                continue
            if key not in entries:
                entries[key] = dict(key=key, trial_id=str(uuid4()) if kind == "settings" else key,
                                    ordinal=None, expression=item["expression"], settings=item["settings"],
                                    state="PENDING", attempts=[], outcome=None, source=None, score=None, reason=None)
            entry = entries[key]
            if entry["state"] in _AVAILABLE:
                blocked = item.get("status", item.get("state")) == "BLOCKED"
                entry.update(state="BLOCKED" if blocked else "PENDING",
                             reason=item["reasons"][0] if blocked else None)
            basis = item["preflight"]
            entry["preflight_refs"] = [basis["run_id"]] if basis else []
            if kind == "robustness" and key in manifest["reuse"] and entry["state"] in _AVAILABLE:
                RescueExecution._materialize(kind, manifest, entries, checkpoint, entry, manifest["reuse"][key], True)

    @staticmethod
    def _ordinal(entries, entry):
        if entry["ordinal"] is None:
            entry["ordinal"] = max((item["ordinal"] for item in entries.values() if item["ordinal"] is not None),
                                   default=-1) + 1

    @staticmethod
    def _materialize(kind, manifest, entries, checkpoint, entry, evidence, reused=False):
        plan = manifest["plan"]
        RescueExecution._ordinal(entries, entry)
        identity = {"tuple_id": entry["key"], "study_window": plan["study_window"], "full_settings": entry["settings"],
                    "expression": entry["expression"], "kind": "STUDY"} if kind == "settings" else {
                        "variant_id": entry["key"], "fingerprint": plan["fingerprint"], "kind": "HOLDOUT"}
        period = plan["study_period"] if kind == "settings" else plan["holdout_period"]
        outcome = dict(evidence, **identity, scope=plan["scope"], verified=True, state="COMPLETED", period=period)
        score = tuner.score_trial(outcome, objective=plan["objective"], scope=plan["scope"],
                                  study_window=plan["study_window"]) if kind == "settings" else {}
        entry.update(outcome=outcome, state="COMPLETED", reused=reused,
                     source=evidence.get("reference") or ("LOCAL_REUSE" if reused else "SIMULATION"),
                     score=score.get("score"), reason=score.get("reason"))
        checkpoint.setdefault("completion_order", []).append(entry["key"])

    def create(self, kind, account, region, *, request_id, expected_revision, preview_id, preview_hash,
               rationales=None, actor_id=None, include_replay=False):
        model, _, prefix, column, _, _, _ = _WORKFLOWS[kind]
        region, preview_id = history._region(region), history._uuid(preview_id)

        def mutate(db, actor, now, expected):
            core._check_revision(0, expected)
            manifest = self._load_preview(db, kind, account, region, preview_id, preview_hash)
            plan, config = manifest["plan"], manifest["config"]
            holdout = plan["holdout_period"]
            if kind == "settings":
                study = plan["study_period"]
                extra = dict(mode=plan["mode"], objective=plan["objective"], study_from=_timestamp(study["from"]),
                             study_to=_timestamp(study["to"]))
            else:
                if not isinstance(rationales, dict) or any(not isinstance(value, str) for value in rationales.values()):
                    raise core._invalid("Expected occurrence rationales.")
                validation = robustness.validate_rationales(plan["parameters"], rationales,
                                                           fingerprint=plan["fingerprint"],
                                                           rationale_fingerprint=plan["fingerprint"])
                if validation["unknown_param_ids"]:
                    raise core._invalid("A rationale refers to an unknown parameter occurrence.")
                if not validation["valid"]:
                    raise core.RescueTunerError("RATIONALE_REQUIRED", "Occurrence rationales need 15 non-whitespace characters.",
                                               {"parameter_ids": sorted(validation["missing_param_ids"] + validation["short_param_ids"])})
                extra = dict(rationales_json=core._encode(rationales))
            checkpoint = dict(preview_id=preview_id, preview_hash=preview_hash, preview_revision=1)
            entries = {}
            self._apply_plan(kind, manifest, entries, checkpoint)
            self.service._policy(db, account, region, now)
            row = model(id=str(uuid4()), account_id=account, region=region, created_at=now, updated_at=now,
                        status="DRAFT", revision=1, preview_event_id=preview_id, preview_hash=preview_hash,
                        fingerprint=plan["fingerprint"], expression=plan["expression"], base_settings_json=core._encode(plan["base_settings"]),
                        manifest_json=core._encode(manifest), policy_revision=plan["policy_revision"], send_cap=plan["send_cap"],
                        sends_used=0, seed=config["seed"], holdout_from=_timestamp(holdout["from"]), holdout_to=_timestamp(holdout["to"]),
                        checkpoint_json=core._encode(checkpoint), **{column: core._encode(entries)}, **extra)
            db.add(row)
            db.flush()
            event = self._event(row, actor, now, f"{prefix}_CREATED", "DRAFT", "Execution draft created.",
                                evidence=dict(preview_id=preview_id, preview_hash=preview_hash))
            return self._view(db, kind, row, now), event, 201

        return self.service._command(account, region, actor_id, request_id, expected_revision, f"{prefix}_CREATED",
                                     preview_id, dict(preview_hash=preview_hash, rationales=rationales), mutate,
                                     include_replay=include_replay)

    def _latest(self, db, kind, row, checkpoint):
        preview_id = checkpoint.get("preview_id", row.preview_event_id)
        return self._load_preview(db, kind, row.account_id, row.region, preview_id,
                                  checkpoint.get("preview_hash", row.preview_hash),
                                  row.id if preview_id != row.preview_event_id else None)

    def _session(self):
        value = self.service._session_capability()
        session = value if isinstance(value, dict) else {"generation": value}
        executor = self.service._executor
        supported = {operation for operation, method in (("SIMULATE", "simulate"), ("POLL_RECEIPT", "poll_receipt"))
                     if callable(getattr(executor, method, None))}
        return session, supported & set(session.get("allowed_operations", supported))

    @staticmethod
    def _acknowledgments(warnings):
        if not isinstance(warnings, (tuple, list)) or any(not isinstance(item, str) for item in warnings):
            raise core._invalid("Expected warning IDs.")
        if len(warnings) != len(set(warnings)):
            raise core._invalid("Warning IDs must be distinct.")
        return sorted(warnings)

    def confirm(self, kind, account, region, subject_id, *, request_id, expected_revision,
                preview_id, preview_hash, approved_send_cap, acknowledged_warning_ids,
                actor_id=None, include_replay=False):
        model, _, _, column, items_key, id_key, _ = _WORKFLOWS[kind]
        region, subject_id, preview_id = history._region(region), history._uuid(subject_id), history._uuid(preview_id)
        warnings = self._acknowledgments(acknowledged_warning_ids)
        if type(approved_send_cap) is not int or approved_send_cap < 0:
            raise core._invalid("Expected a nonnegative approved send cap.")

        def mutate(db, actor, now, expected):
            row = core._by_id(db, model, account, region, subject_id)
            core._check_revision(row.revision, expected)
            checkpoint, entries = core._decode(row.checkpoint_json), core._decode(getattr(row, column))
            self._ensure_open(row, checkpoint, now)
            if preview_id != checkpoint["preview_id"] or preview_hash != checkpoint["preview_hash"]:
                raise _conflict("BASIS_CHANGED", "Confirm the latest saved preview.")
            frozen = self._latest(db, kind, row, checkpoint)
            reasons = core._decode(row.rationales_json) if kind == "robustness" else None
            current = self._manifest(db, kind, account, region, actor, now, frozen["config"], row=row, rationales=reasons)
            plan, original = current["plan"], frozen["plan"]
            if approved_send_cap < row.sends_used or approved_send_cap > min(plan["send_cap"], original["send_cap"]):
                raise _conflict("BUDGET_EXHAUSTED", "The approved cap must cover spent sends and fit the preview cap.")
            allowed = plan["allowed_operations"]
            if not allowed:
                code = "BUDGET_EXHAUSTED" if any("CAP" in item for item in plan["blockers"]) else "PREFLIGHT_BLOCKED"
                raise _conflict(code, "Resolve the preview blockers before confirming.")
            if (plan["blockers"] and "SIMULATE" in allowed) or frozen["source_hash"] != current["source_hash"]:
                raise _conflict("BASIS_CHANGED", "The local decision basis changed. Refresh the preview.")
            approved_basis = {}
            old_items = {item[id_key]: item for item in original[items_key] if item[id_key]}
            if "SIMULATE" in allowed:
                for item in plan[items_key]:
                    key = item[id_key]
                    if key is None or entries[key]["state"] in {"COMPLETED", *_UNRESOLVED}:
                        continue
                    old = old_items[key]
                    basis = item["preflight"]
                    if (core._encode(_guard_basis(old["preflight"])) != core._encode(_guard_basis(basis))
                            or core._encode(frozen["reuse"].get(key)) != core._encode(current["reuse"].get(key))):
                        raise _conflict("BASIS_CHANGED", "Preflight or reuse evidence changed. Refresh the preview.")
                    if basis and basis["eligible"] and key not in current["reuse"]:
                        approved_basis[key] = _guard_basis(basis)
                if kind == "settings" and row.mode != "TPE" and plan["required_new_sends"] > approved_send_cap - row.sends_used:
                    raise _conflict("BUDGET_EXHAUSTED", "The fixed sweep exceeds the remaining approved cap.")
            required_warnings = sorted(item["id"] for item in plan["warnings"]) if "SIMULATE" in allowed else []
            if warnings != required_warnings:
                raise core.RescueTunerError("PREFLIGHT_BLOCKED", "Acknowledge the exact preview warning IDs.",
                                           {"required_warning_ids": required_warnings})
            session, supported = self._session()
            needs_send = bool(approved_basis) and approved_send_cap > row.sends_used
            needs_poll = self._unresolved(entries)
            required = {operation for operation, needed in (("SIMULATE", needs_send), ("POLL_RECEIPT", needs_poll)) if needed}
            generation = session.get("generation")
            if required and (not isinstance(generation, str) or not generation or not required <= supported):
                raise _conflict("CONFIRMATION_REQUIRED", "The verified session lacks the required executor capability.")
            expires = min(filter(None, (now + timedelta(minutes=15), _earliest(session) if required else None,
                                        _timestamp(frozen["valid_until"]) if frozen["valid_until"] else None,
                                        _timestamp(current["valid_until"]) if current["valid_until"] else None)))
            if expires <= now:
                raise _conflict("BASIS_CHANGED", "The preview evidence or session has expired.")
            seal = dict(scope=plan["scope"], subject_id=row.id, revision=expected, preview_id=preview_id,
                        preview_hash=preview_hash, fingerprint=row.fingerprint, source_hash=current["source_hash"],
                        session_generation=generation, acknowledged_warning_ids=warnings, allowed_operations=allowed,
                        approved_send_cap=approved_send_cap, sends_used=row.sends_used, expires_at=_iso(expires),
                        preflights=approved_basis)
            checkpoint["confirmation_revision"] = expected + 1
            if (checkpoint.get("step") or {}).get("status") in {"RUNNING", "ADMITTED"}:
                checkpoint["step"].update(status="NEEDS_RECONCILE" if needs_poll else "PAUSED", reason="STEP_LEASE_EXPIRED")
            status = "NEEDS_RECONCILE" if needs_poll else "CONFIRMED"
            self._save(db, row, now, checkpoint, entries, status=status, send_cap=approved_send_cap,
                       confirmation_id=str(uuid4()), confirmation_hash=core._hash("confirmation", seal),
                       confirmation_json=core._encode(seal), confirmed_at=now, confirm_expires_at=expires)
            event = self._event(row, actor, now, "CONFIRMED", "CONFIRMED", "Execution confirmation saved.",
                                evidence=dict(preview_id=preview_id, preview_hash=preview_hash, warnings=warnings,
                                              send_cap=approved_send_cap, expires_at=_iso(expires)))
            return self._view(db, kind, row, now), event, 200

        intent = dict(preview_id=preview_id, preview_hash=preview_hash, approved_send_cap=approved_send_cap,
                      acknowledged_warning_ids=warnings)
        return self.service._command(account, region, actor_id, request_id, expected_revision, "CONFIRMED",
                                     subject_id, intent, mutate, include_replay=include_replay)

    def _seal(self, row, checkpoint, confirmation_id, now, operation=None, *, live=False):
        if row.confirmation_id is None or row.confirmation_id != confirmation_id or now >= row.confirm_expires_at:
            raise _conflict("CONFIRMATION_REQUIRED", "A current execution confirmation is required.")
        seal = core._decode(row.confirmation_json)
        if (row.confirmation_hash != core._hash("confirmation", seal)
                or seal["preview_id"] != checkpoint["preview_id"] or seal["preview_hash"] != checkpoint["preview_hash"]
                or checkpoint.get("confirmation_revision") != seal["revision"] + 1
                or seal["scope"] != dict(account_id=row.account_id, region=row.region)
                or seal["subject_id"] != row.id or seal["fingerprint"] != row.fingerprint
                or seal["approved_send_cap"] != row.send_cap):
            raise _conflict("BASIS_CHANGED", "The confirmation no longer matches the lifecycle.")
        if operation and operation not in seal["allowed_operations"]:
            raise _conflict("CONFIRMATION_REQUIRED", "This operation is outside the confirmed activity.")
        if live:
            session, supported = self._session()
            expiry = _earliest(session)
            if operation not in supported or (expiry is not None and now >= expiry):
                raise _conflict("CONFIRMATION_REQUIRED", "The executor capability is no longer available.")
            if not session.get("generation") or session["generation"] != seal["session_generation"]:
                raise _conflict("BASIS_CHANGED", "The verified session generation changed.")
        return seal

    @staticmethod
    def _select(kind, manifest, entries, checkpoint, remaining, retry, mode):
        if mode == "RECONCILE":
            outstanding = [entry for entry in entries.values() if entry["state"] in _UNRESOLVED]
            outstanding.sort(key=lambda entry: (not entry["attempts"][-1].get("provider_receipt"), entry["ordinal"]))
            return [entry["key"] for entry in outstanding[:_WORKFLOWS[kind][-1]]]
        if RescueExecution._unresolved(entries):
            raise _conflict("STATE_CONFLICT", "Reconcile outstanding attempts before admitting sends.")
        if mode == "RETRY":
            indexed = {entry["trial_id"]: entry for entry in entries.values()}
            selected = [indexed.get(identifier) for identifier in retry]
            if any(not entry or entry["state"] not in _RETRYABLE or not entry["attempts"][-1].get("verified")
                   for entry in selected):
                raise _conflict("STATE_CONFLICT", "Retry requires verified failed or cancelled attempts.")
            if len(selected) > remaining:
                raise _conflict("BUDGET_EXHAUSTED", "The retries exceed the remaining approved cap.")
            return [entry["key"] for entry in selected]
        _, _, _, _, items_key, id_key, limit = _WORKFLOWS[kind]
        plan = manifest["plan"]
        if kind == "settings" and plan["mode"] == "TPE":
            prefix = checkpoint.get("chosen_prefix", [])
            # An admitted tuple left unsent by a pause keeps its original selection.
            for item in prefix:
                key = item[id_key]
                if entries[key]["state"] == "PENDING" and (remaining or key in manifest["reuse"]):
                    return [key]
            observations = [entries[key]["outcome"] for key in checkpoint.get("completion_order", [])]
            observations.extend({"tuple_id": key, "state": entry["state"]} for key, entry in entries.items()
                                if entry["state"] not in {"COMPLETED", "PENDING"})
            selectable = dict(plan, blockers=[], tuples=[dict(item, status=(
                "BLOCKED" if entries[item[id_key]]["state"] != "PENDING" else
                "REUSE" if item[id_key] in manifest["reuse"] else "ELIGIBLE")) for item in plan["tuples"]])
            result = tuner.tpe_next(selectable, observations, chosen_prefix=prefix, remaining=remaining)
            if result["selection"]:
                checkpoint["chosen_prefix"] = result["chosen_prefix"]
                return [result["selection"][id_key]]
            return []
        pending = [item[id_key] for item in plan[items_key] if item[id_key] and entries[item[id_key]]["state"] == "PENDING"]
        if kind == "settings":
            return [key for key in pending if remaining or key in manifest["reuse"]][:1]
        return pending[:min(limit, remaining)]

    def run_step(self, kind, account, region, subject_id, *, request_id, expected_revision, confirmation_id,
                 mode="NEXT", retry_ids=None, actor_id=None, include_replay=False, dispatch_resolver=None):
        model, _, _, column, _, _, limit = _WORKFLOWS[kind]
        region, subject_id = history._region(region), history._uuid(subject_id)
        confirmation_id = history._uuid(confirmation_id)
        core._choice(mode, {"NEXT", "RECONCILE", "RETRY"}, "step mode")
        if mode == "RETRY":
            if not isinstance(retry_ids, (tuple, list)) or not 1 <= len(retry_ids) <= limit:
                raise core._invalid("Invalid number of retry items.")
            retry_ids = [history._uuid(key) if kind == "settings" else key for key in retry_ids]
            if (any(not isinstance(key, str) for key in retry_ids) or len(set(retry_ids)) != len(retry_ids)):
                raise core._invalid("Retry items must be distinct.")
        elif retry_ids is not None:
            raise core._invalid("Retry IDs require retry mode.")

        def mutate(db, actor, now, expected):
            row = core._by_id(db, model, account, region, subject_id)
            core._check_revision(row.revision, expected)
            checkpoint, entries = core._decode(row.checkpoint_json), core._decode(getattr(row, column))
            self._ensure_open(row, checkpoint, now)
            action = "POLL_RECEIPT" if mode == "RECONCILE" else "SIMULATE"
            self._seal(row, checkpoint, confirmation_id, now, action)
            manifest = self._latest(db, kind, row, checkpoint)
            remaining = row.send_cap - row.sends_used
            planned = self._select(kind, manifest, entries, checkpoint, remaining, retry_ids, mode)
            if not planned:
                if mode == "NEXT" and not remaining and any(entry["state"] == "PENDING" for entry in entries.values()):
                    raise _conflict("BUDGET_EXHAUSTED", "No authorized sends remain.")
                raise _conflict("STATE_CONFLICT", "There is no eligible work for this step.")
            for key in planned:
                self._ordinal(entries, entries[key])
            event_type = {"NEXT": "STEP_STARTED", "RECONCILE": "RESUMED", "RETRY": "RETRY_ADMITTED"}[mode]
            event = self._event(row, actor, now, event_type, "RUNNING", "Execution step admitted.",
                                evidence=dict(mode=mode, planned_item_ids=planned))
            checkpoint["step"] = dict(operation_id=event.id, mode=mode, planned_item_ids=planned, status="ADMITTED",
                                      reason=None, lease_until=_iso(row.confirm_expires_at), actor_id=actor,
                                      confirmation_id=confirmation_id)
            self._save(db, row, now, checkpoint, entries, status="RUNNING")
            return dict(operation_id=event.id, subject_id=row.id, region=region, admitted_revision=expected + 1,
                        mode=mode, planned_item_ids=planned, status="ADMITTED", brain_calls=0), event, 202

        response, replayed = self.service._command(account, region, actor_id, request_id, expected_revision, "RUN_STEP",
                                                   subject_id, dict(confirmation_id=confirmation_id, mode=mode,
                                                                    retry_ids=retry_ids), mutate, include_replay=True)
        if not replayed:
            if dispatch_resolver is None:
                self._work(kind, account, region, response)
            else:
                self._work(kind, account, region, response, dispatch_resolver=dispatch_resolver)
        return (response, replayed) if include_replay else response

    @staticmethod
    def _step_matches(checkpoint, operation):
        step = checkpoint.get("step") or {}
        return step.get("operation_id") == operation and step["status"] in {"ADMITTED", "RUNNING"}

    def _prepare(self, kind, account, region, subject_id, operation, key):
        model, _, _, column, _, _, _ = _WORKFLOWS[kind]
        service = self.service
        with service._write(account, region, None) as db:
            row = core._by_id(db, model, account, region, subject_id)
            checkpoint, entries = core._decode(row.checkpoint_json), core._decode(getattr(row, column))
            if not self._step_matches(checkpoint, operation):
                return None
            step, entry, now = checkpoint["step"], entries[key], service._now()
            actor = step["actor_id"]
            service._authorize(db, account, region, actor)
            polling = step["mode"] == "RECONCILE"
            manifest = self._latest(db, kind, row, checkpoint)
            live = polling or key not in manifest["reuse"] or step["mode"] == "RETRY"
            seal = self._seal(row, checkpoint, step["confirmation_id"], now,
                              "POLL_RECEIPT" if polling else "SIMULATE", live=live)
            args = dict(scope=seal["scope"], fingerprint=row.fingerprint)
            if polling:
                attempt = entry["attempts"][-1]
                if not attempt.get("provider_receipt"):
                    return None
                return actor, "POLL_RECEIPT", dict(args, attempt_id=attempt["id"], provider_receipt=attempt["provider_receipt"])
            sources = self._sources(db, account, region, now, manifest["config"], kind)
            if seal["source_hash"] != sources["source_hash"] or sources["blockers"]:
                raise _conflict("BASIS_CHANGED", "The current candidate, calendar or policy changed.")
            if not live:
                self._materialize(kind, manifest, entries, checkpoint, entry, manifest["reuse"][key], True)
                self._save(db, row, now, checkpoint, entries)
                return None
            if row.sends_used >= min(row.send_cap, sources["policy"][f"{kind}_send_cap"]):
                raise _conflict("BUDGET_EXHAUSTED", "The send cap has been reached.")
            if entry["state"] not in (_RETRYABLE if step["mode"] == "RETRY" else {"PENDING"}):
                raise _conflict("STATE_CONFLICT", "This item is no longer eligible for dispatch.")
            basis = self._preflight(db, account, region, actor, key, entry, sources["candidate"])
            if (not basis or not basis["eligible"] or not basis["blocking_checks_complete"]
                    or basis["status"] not in {"PASS", "WARN"}
                    or (basis["status"] == "WARN" and not basis["warnings"])
                    or not {warning["id"] for warning in basis["warnings"]} <= set(seal["acknowledged_warning_ids"])
                    or core._encode(_guard_basis(basis)) != core._encode(seal["preflights"].get(key))):
                raise _conflict("BASIS_CHANGED", "The current Preflight decision requires a refreshed approval.")
            attempt_id = str(uuid4())
            reserve_attempt_record(entry, attempt_id, operation, now, preflight_ref=basis["run_id"])
            step["status"] = "RUNNING"
            self._save(db, row, now, checkpoint, entries, sends_used=row.sends_used + 1)
            db.add(self._event(row, actor, now, "ATTEMPT_RESERVED", "RESERVED", "A charged simulation was reserved.",
                               operation_id=operation, attempt_id=attempt_id, source="SERVICE",
                               evidence=dict(item_id=key, preflight_run_id=basis["run_id"])))
            plan = manifest["plan"]
            period = plan["study_period"] if kind == "settings" else plan["holdout_period"]
            return actor, "SIMULATE", dict(args, attempt_id=attempt_id, expression=entry["expression"],
                                           settings=entry["settings"], period=period, item_id=key)

    def _boundary(self, kind, account, region, subject_id, operation, actor, action):
        # This read transaction also ends before invoking the executor.
        with self.service._read(account, region) as db:
            self.service._authorize(db, account, region, actor)
            row = core._by_id(db, _WORKFLOWS[kind][0], account, region, subject_id)
            checkpoint = core._decode(row.checkpoint_json)
            if not self._step_matches(checkpoint, operation):
                raise _conflict("STATE_CONFLICT", "The admitted step is no longer active.")
            self._seal(row, checkpoint, checkpoint["step"]["confirmation_id"], self.service._now(), action, live=True)

    def _attach(self, kind, account, region, subject_id, operation, key, actor, args, result, *,
                polling=False, unsent=False):
        model, _, _, column, _, _, _ = _WORKFLOWS[kind]
        service = self.service
        with service._sessions() as db, begin_immediate(db):
            row = core._by_id(db, model, account, region, subject_id)
            checkpoint, entries = core._decode(row.checkpoint_json), core._decode(getattr(row, column))
            entry = entries[key]
            if row.status in _TERMINAL or entry["state"] not in _UNRESOLVED:
                return
            attempt = entry["attempts"][-1]
            if attempt["id"] != args["attempt_id"] or row.fingerprint != args["fingerprint"]:
                return
            now = service._now()
            correlated = _correlated_reply(result, args)
            released = not polling and (unsent or (correlated and result.get("guaranteed_unsent") is True))
            state = result.get("state") if correlated else None
            if not isinstance(state, str):
                state = None
            receipt = result.get("receipt") if correlated else None
            if receipt is not None:
                try:
                    core._encode(receipt)
                except (ValueError, TypeError, ArithmeticError):
                    receipt = None
            prior_receipt = attempt.get("provider_receipt")
            if polling and receipt is not None and core._encode(receipt) != core._encode(prior_receipt):
                correlated, state, receipt = False, None, None
            if receipt and not prior_receipt:
                attempt["provider_receipt"] = receipt
            ref = dict(operation_id=operation, attempt_id=attempt["id"], source="EXECUTOR")
            used = row.sends_used
            manifest = self._latest(db, kind, row, checkpoint)
            if released:
                used -= 1
                attempt.update(state="CANCELLED", charged=False, verified=True, disposition="GUARANTEED_UNSENT")
                entry.update(state=attempt["prior_state"] if unsent else "CANCELLED", reason="GUARANTEED_UNSENT")
                final_state = "CANCELLED"
            else:
                if attempt["sent_at"] is None:
                    sent_state = "SENT" if correlated else "NEEDS_RECONCILE"
                    if correlated:
                        attempt["sent_at"] = _iso(now)
                    db.add(self._event(row, actor, now, "ATTEMPT_SENT", sent_state, "Simulation handoff recorded.",
                                       evidence=dict(item_id=key), **ref))
                plan = manifest["plan"]
                period = plan["study_period"] if kind == "settings" else plan["holdout_period"]
                value = result.get("outcome", {}) if correlated else {}
                evidence = None
                if state == "COMPLETED" and isinstance(value, dict) and result.get("period", value.get("period")) == period:
                    try:
                        evidence = _receipt_evidence(value)
                        core._encode(evidence)
                    except (TypeError, ValueError, ArithmeticError):
                        evidence = None
                if evidence is not None:
                    self._materialize(kind, manifest, entries, checkpoint, entry, evidence)
                elif state in _RETRYABLE:
                    entry.update(state=state, reason="VERIFIED_" + state)
                else:
                    entry.update(state="SENT" if attempt.get("provider_receipt") else "NEEDS_RECONCILE",
                                 reason="RECEIPT_PENDING" if attempt.get("provider_receipt") else "RECEIPT_UNRESOLVED")
                attempt.update(state=entry["state"], verified=correlated, disposition=entry["reason"] or entry["state"])
                final_state = "NEEDS_RECONCILE" if entry["state"] in _UNRESOLVED else entry["state"]
            attempt["updated_at"] = _iso(now)
            db.add(self._event(row, actor, now, "ATTEMPT_RESULT", final_state, "Simulation attempt disposition recorded.",
                               evidence=dict(item_id=key, charged=attempt["charged"], disposition=attempt["disposition"]), **ref))
            self._save(db, row, now, checkpoint, entries, sends_used=used)

    def _work(self, kind, account, region, admitted, *, dispatch_resolver=None):
        subject_id, operation = admitted["subject_id"], admitted["operation_id"]
        reason = None
        for key in admitted["planned_item_ids"]:
            with _HANDOFF:
                try:
                    prepared = self._prepare(kind, account, region, subject_id, operation, key)
                except core.RescueTunerError as exc:
                    reason = exc.code
                    break
                if prepared is None:
                    continue
                actor, action, args = prepared
                polling = action == "POLL_RECEIPT"
                try:
                    self._boundary(kind, account, region, subject_id, operation, actor, action)
                except core.RescueTunerError as exc:
                    if not polling:
                        self._attach(kind, account, region, subject_id, operation, key, actor, args, None, unsent=True)
                    reason = exc.code
                    break
                executor = self.service._executor
                try:
                    if dispatch_resolver is None:
                        result = executor.poll_receipt(**args) if polling else executor.simulate(**args)
                    else:
                        dispatch = resolve_dispatch(dispatch_resolver, args)
                        if (account, region) != (dispatch.scope.account_id, dispatch.scope.region):
                            raise JobCenterError("AUTH_REQUIRED", "The attempt belongs to another account or region.")
                        if polling:
                            receipt = response_receipt({"receipt": args["provider_receipt"]})
                            if receipt is None:
                                raise JobCenterError("RECONCILE_REQUIRED", "The source receipt cannot be verified.")
                            result = dispatch.read(
                                "RESCUE_TUNER",
                                lambda _ref, timeout: executor.poll_receipt(**args, timeout=timeout),
                                receipt=receipt,
                            )
                        else:
                            # The guarded executor returns the first response without polling.
                            def receipt_from(raw):
                                if _correlated_reply(raw, args) and raw.get("guaranteed_unsent") is not True:
                                    return response_receipt(raw)
                                return None

                            result = dispatch.send(
                                "RESCUE_TUNER", args, lambda: executor.simulate(**args), receipt_from=receipt_from,
                            )
                except Exception as exc:
                    if dispatch_resolver is not None and isinstance(exc, JobCenterError):
                        if not polling:
                            self._attach(kind, account, region, subject_id, operation, key, actor, args, None)
                        reason = exc.code
                        break
                    # An executor failure after handoff cannot prove the request was unsent.
                    result = None
                self._attach(kind, account, region, subject_id, operation, key, actor, args, result, polling=polling)
        self._finish_step(kind, account, region, subject_id, operation, reason)

    def _finish_step(self, kind, account, region, subject_id, operation, reason):
        model, _, _, column, _, _, _ = _WORKFLOWS[kind]
        with self.service._sessions() as db, begin_immediate(db):
            row = core._by_id(db, model, account, region, subject_id)
            checkpoint, entries = core._decode(row.checkpoint_json), core._decode(getattr(row, column))
            if not self._step_matches(checkpoint, operation):
                return
            step, now = checkpoint["step"], self.service._now()
            unresolved = self._unresolved(entries)
            status = "NEEDS_RECONCILE" if unresolved else "PAUSED" if reason else "CONFIRMED"
            step.update(status=status if unresolved or reason else "DONE", reason=reason or ("RECEIPTS_UNSETTLED" if unresolved else None))
            if kind == "robustness":
                checkpoint["rules"] = self._judge(db, row, checkpoint, entries)["rules"]
            if step["reason"]:
                db.add(self._event(row, step["actor_id"], now, "INTERRUPTED", status, "Execution step paused.",
                                   operation_id=operation, source="SERVICE", evidence=dict(reason=step["reason"])))
            clear = _CLEARED if reason in {"BASIS_CHANGED", "AUTH_REQUIRED", "CONFIRMATION_REQUIRED"} else {}
            self._save(db, row, now, checkpoint, entries, status=status, **clear)

    def _judge(self, db, row, checkpoint, entries):
        manifest = self._latest(db, "robustness", row, checkpoint)
        evidence = {key: entry["outcome"] or {"state": entry["state"]} for key, entry in entries.items()}
        return robustness.judge(manifest["plan"], None, evidence, calendar_dates=manifest["calendar_dates"],
                                complete_years=manifest["complete_years"], seed=row.seed,
                                production_neighbours=manifest["production_neighbours"])

    @staticmethod
    def _rank(plan, entries):
        completed = [entry["outcome"] for entry in entries.values() if entry["state"] == "COMPLETED"]
        ranking = tuner.rank_trials(plan, completed)["ranking"]
        return [dict(tuple_id=item["tuple_id"], trial_id=entries[item["tuple_id"]]["trial_id"],
                     score=item["score"], rank=index) for index, item in enumerate(ranking, 1)]

    def close(self, kind, account, region, subject_id, *, request_id, expected_revision, reason,
              action="SEAL", actor_id=None, include_replay=False):
        model, _, _, column, _, _, _ = _WORKFLOWS[kind]
        region, subject_id = history._region(region), history._uuid(subject_id)
        core._choice(action, {"SEAL", "CANCEL"} if kind == "settings" else {"SEAL"}, "close action")
        if not isinstance(reason, str) or not reason.strip():
            raise core._invalid("Closing an execution requires a reason.")

        def mutate(db, actor, now, expected):
            row = core._by_id(db, model, account, region, subject_id)
            core._check_revision(row.revision, expected)
            checkpoint, entries = core._decode(row.checkpoint_json), core._decode(getattr(row, column))
            self._ensure_open(row, checkpoint, now)
            if self._unresolved(entries):
                raise _conflict("STATE_CONFLICT", "Outstanding simulation receipts must settle before closing.")
            status = "CANCELLED" if action == "CANCEL" else "SEALED"
            sealed_at = max(now, row.created_at) if status == "SEALED" else None
            changes = dict(status=status, sealed_at=sealed_at)
            if kind == "settings" and action == "SEAL":
                manifest = self._latest(db, kind, row, checkpoint)
                # Free verified observations can still be ranked on close.
                for item in manifest["plan"]["tuples"]:
                    key = item["tuple_id"]
                    if key in manifest["reuse"] and entries[key]["state"] in _AVAILABLE:
                        self._materialize(kind, manifest, entries, checkpoint, entries[key], manifest["reuse"][key], True)
                pending = any(item["state"] in _AVAILABLE for item in entries.values())
                if pending and (row.mode != "TPE" or row.sends_used < row.send_cap):
                    raise _conflict("STATE_CONFLICT", "Finish the settings study or close it with CANCEL.")
                checkpoint["ranking"] = self._rank(manifest["plan"], entries)
            if kind == "robustness":
                judgment = self._judge(db, row, checkpoint, entries)
                verdict = judgment["verdict"]
                changes.update(verdict=verdict, rules_json=core._encode(judgment["rules"]),
                               expires_at=None if verdict == "INCOMPLETE" else sealed_at + timedelta(days=30))
            checkpoint["close_reason"] = core.guards._safe_text(reason)
            self._save(db, row, now, checkpoint, entries, **changes)
            event = self._event(row, actor, now, "CLOSED", status, reason, evidence=dict(verdict=changes.get("verdict")))
            return self._view(db, kind, row, now), event, 200

        return self.service._command(account, region, actor_id, request_id, expected_revision, "CLOSED",
                                     subject_id, dict(action=action, reason=reason), mutate,
                                     include_replay=include_replay)

    @staticmethod
    def _attempt_view(attempt):
        return {key: attempt[key] for key in ("id", "ordinal", "state", "charged", "reserved_at", "sent_at", "disposition")
                if key in attempt}

    def _view(self, db, kind, row, now, *, detail=True):
        _, _, _, column, items_key, id_key, _ = _WORKFLOWS[kind]
        checkpoint = core._decode(row.checkpoint_json)
        entries = core._decode(getattr(row, column))
        manifest = self._latest(db, kind, row, checkpoint)
        plan = manifest["plan"]
        confirmation = None
        if row.confirmation_id:
            seal = core._decode(row.confirmation_json)
            confirmation = dict(confirmation_id=row.confirmation_id, confirmation_hash=row.confirmation_hash,
                                confirmed_at=_iso(row.confirmed_at), expires_at=_iso(row.confirm_expires_at),
                                approved_send_cap=row.send_cap, allowed_operations=seal["allowed_operations"])
        step = checkpoint.get("step")
        view = dict(id=row.id, region=row.region, revision=row.revision, created_at=_iso(row.created_at),
                    updated_at=_iso(row.updated_at), status=row.status, fingerprint=row.fingerprint,
                    expression=row.expression, base_settings=plan["base_settings"], preview_id=checkpoint["preview_id"],
                    preview_hash=checkpoint["preview_hash"], confirmation=confirmation,
                    budget=dict(cap=row.send_cap, used=row.sends_used, remaining=row.send_cap - row.sends_used),
                    step={key: step[key] for key in ("operation_id", "mode", "planned_item_ids", "status", "reason")} if step else None,
                    progress={state: sum(entry["state"] == state for entry in entries.values())
                              for state in ("PENDING", "BLOCKED", "COMPLETED", "FAILED", "CANCELLED", *_UNRESOLVED)},
                    reasons=plan["blockers"] + ([step["reason"]] if step and step["reason"] else [])
                    + ([checkpoint["close_reason"]] if "close_reason" in checkpoint else []),
                    links=history.project_links(db, row.account_id, row.region, {}),
                    sealed_at=_iso(row.sealed_at) if row.sealed_at else None, seed=row.seed, holdout_period=plan["holdout_period"])
        if kind == "settings":
            view.update(mode=row.mode, objective=row.objective, study_period=plan["study_period"])
        else:
            view.update(verdict=row.verdict, expires_at=_iso(row.expires_at) if row.expires_at else None,
                        valid_for_handoff=row.verdict == "PASS" and row.sealed_at <= now < row.expires_at)
        if not detail:
            return view
        if kind == "settings":
            trials = []
            for entry in sorted((value for value in entries.values() if value["ordinal"] is not None),
                                key=lambda value: value["ordinal"]):
                trials.append(dict(trial_id=entry["trial_id"], tuple_id=entry["key"], selection_ordinal=entry["ordinal"],
                                   state=entry["state"], reused=entry.get("reused", False), source=entry["source"],
                                   score=entry["score"], reason=entry["reason"],
                                   attempts=[self._attempt_view(attempt) for attempt in entry["attempts"]]))
            view.update(tuples=plan[items_key], trials=trials, chosen_prefix=checkpoint.get("chosen_prefix", []),
                        ranking=checkpoint["ranking"] if "ranking" in checkpoint else self._rank(plan, entries))
        else:
            variants = []
            for item in plan[items_key]:
                entry = entries.get(item[id_key])
                if entry:
                    item = dict(item, state=entry["state"], reason=entry["reason"],
                                attempts=[self._attempt_view(attempt) for attempt in entry["attempts"]])
                variants.append(item)
            rules = core._decode(row.rules_json) if row.rules_json else checkpoint.get("rules", [])
            view.update(rationales=core._decode(row.rationales_json), variants=variants, obligations=plan["obligations"],
                        rules=rules if row.verdict else [dict(rule, provisional=True) for rule in rules])
        return view

    def detail(self, kind, account, region, subject_id):
        region, subject_id = history._region(region), history._uuid(subject_id)
        with self.service._read(account, region) as db:
            row = core._by_id(db, _WORKFLOWS[kind][0], account, region, subject_id)
            return self._view(db, kind, row, self.service._now())

    def list(self, kind, account, region, *, status=None, limit=50, offset=0, fingerprint=None, verdict=None):
        region = history._region(region)
        if status is not None:
            core._choice(status, {"DRAFT", "CONFIRMED", "RUNNING", "PAUSED", "NEEDS_RECONCILE", *_TERMINAL}, "status")
        filters = dict(status=status)
        if kind == "robustness":
            if verdict is not None:
                core._choice(verdict, {"PASS", "FAIL", "INCOMPLETE"}, "verdict")
            if fingerprint is not None and (not isinstance(fingerprint, str) or len(fingerprint) != 64
                                            or any(char not in "0123456789abcdef" for char in fingerprint)):
                raise core._invalid("Invalid fingerprint.")
            filters.update(fingerprint=fingerprint, verdict=verdict)
        with self.service._read(account, region) as db:
            rows, next_offset = self.service._list(db, _WORKFLOWS[kind][0], account, region, limit, offset, **filters)
            now = self.service._now()
            return dict(items=[self._view(db, kind, row, now, detail=False) for row in rows], next_offset=next_offset)
