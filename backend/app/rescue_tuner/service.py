"""Offline Spec 026 commands and scoped immutable projections."""

from collections import defaultdict
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from itertools import product
from secrets import token_bytes
from uuid import uuid4

from sqlalchemy import inspect, select, text, update

from app.analytics import alpha_library
from app.db import models as M
from app.db.base import SessionLocal
from app.quality_guards import ast_dedup as ast
from app.quality_guards import service as guards
from app.submission_hub.service import (
    SubmissionHubService, _iso, _timestamp, _validate_os, begin_immediate, canonical_json_bytes,
    canonical_sha256, initialize_submission_hub_sqlite, parse_strict_json, sanitize_evidence,
)

from . import clinic, combo_planner as combo, history
from .robustness import fingerprint
from .settings_tuner import effective_settings


_CURSOR_KEY = token_bytes(32)
_CLINICS = {"near-miss": "NEAR_MISS", "negation": "NEGATION", "field-gap": "FIELD_GAP"}
_PLANS = {"COMPLEMENTARY", "CROSS_LINEAGE"}
_COMPLETION = {"COMPLETE", "INCOMPLETE"}
_CANDIDATES = {"ALPHA", "CLINIC_PROPOSAL", "COMBO_CHILD", "SETTINGS_RESULT"}
_SUBJECTS = {"clinic_scan_id", "combo_plan_id", "study_id", "audit_id"}
_ATTEMPTS = {"ATTEMPT_RESERVED", "ATTEMPT_SENT", "ATTEMPT_RESULT"}
_LIFECYCLE = {"study_id", "audit_id"}
_EVENTS = {
    "POLICY_CHANGED": ({"OK"}, set(), 0),
    "CORRECTION": ({"OK"}, set(), 0),
    "CLINIC_SCAN": (_COMPLETION, {"clinic_scan_id"}, 1),
    "COMBO_PLAN": (_COMPLETION, {"combo_plan_id"}, 1),
    "SETTINGS_PREVIEW": (_COMPLETION, {"study_id"}, 0),
    "ROBUSTNESS_PREVIEW": (_COMPLETION, {"audit_id"}, 0),
    "SETTINGS_CREATED": ({"DRAFT"}, {"study_id"}, 1),
    "ROBUSTNESS_CREATED": ({"DRAFT"}, {"audit_id"}, 1),
    "CONFIRMED": ({"CONFIRMED"}, _LIFECYCLE, 1),
    "STEP_STARTED": ({"RUNNING"}, _LIFECYCLE, 1),
    "INTERRUPTED": ({"PAUSED", "NEEDS_RECONCILE"}, _LIFECYCLE, 1),
    "RESUMED": ({"CONFIRMED", "RUNNING", "NEEDS_RECONCILE"}, _LIFECYCLE, 1),
    "RETRY_ADMITTED": ({"RUNNING"}, _LIFECYCLE, 1),
    "CLOSED": ({"SEALED", "CANCELLED"}, _LIFECYCLE, 1),
    "ATTEMPT_RESERVED": ({"RESERVED"}, _LIFECYCLE, 1),
    "ATTEMPT_SENT": ({"SENT", "NEEDS_RECONCILE"}, _LIFECYCLE, 1),
    "ATTEMPT_RESULT": ({"COMPLETED", "FAILED", "CANCELLED", "NEEDS_RECONCILE"}, _LIFECYCLE, 1),
    "HANDOFF_RECORDED": ({"ELIGIBLE", "NEEDS_SIMULATION"}, _SUBJECTS, 0),
}
_DEFAULTS = dict(near_miss_sharpe=1.25, near_miss_fitness=1.0, crowded_count=3,
                 dead_zone_min_pairs=3, dead_zone_sharpe=1.0, anti_monopoly_temperature=1.0,
                 max_field_samples=10, hump_min=None, max_parent_rho=0.30,
                 max_lineages_per_companion=3, settings_send_cap=24, robustness_send_cap=48,
                 production_neighbours=False)
_INTEGER_BOUNDS = {"crowded_count": (1, 2**63 - 1), "dead_zone_min_pairs": (1, 2**63 - 1),
                   "max_field_samples": (0, 2**63 - 1), "max_lineages_per_companion": (1, 2**63 - 1),
                   "settings_send_cap": (0, 24), "robustness_send_cap": (0, 48)}
_PREFLIGHT_STEPS = {"EXPRESSION_GUARD", "FIELD_BLACKLIST", "DEAD_CORE", "AST_DEDUP"}


class RescueTunerError(Exception):
    def __init__(self, code, message, details=None, *, status_code=None):
        super().__init__(message)
        self.code, self.message = code, message
        self.details = details or {}
        self.status_code = status_code or {
            "INVALID_INPUT": 400, "AUTH_REQUIRED": 401, "NOT_FOUND": 404,
            "HASH_MISMATCH": 409, "REVISION_CONFLICT": 409, "STATE_CONFLICT": 409,
            "BASIS_CHANGED": 409, "PREFLIGHT_BLOCKED": 409, "BUDGET_EXHAUSTED": 409,
            "CONFIRMATION_REQUIRED": 409, "RATIONALE_REQUIRED": 400,
        }.get(code, 500)


def _invalid(message):
    return RescueTunerError("INVALID_INPUT", message)


def _missing():
    return RescueTunerError("NOT_FOUND", "The requested record was not found in this scope.")


def _check_revision(actual, expected):
    if actual != expected:
        raise RescueTunerError("REVISION_CONFLICT", "The scoped revision has changed.",
                               {"current_revision": actual})


def _encode(value):
    return canonical_json_bytes(value).decode("utf-8")


def _decode(value):
    # Use the 024 projection codec, retaining precision where a float would lose it.
    return parse_strict_json(value)


def _hash(domain, value):
    return canonical_sha256(("rescue-tuner", 1, domain, value))


def _clean(value):
    if isinstance(value, dict):
        return {key: _clean(item) for key, item in value.items()
                if "".join(c for c in key.casefold() if c.isalnum()) not in {
                    "sessiongeneration", "generationref", "confirmationhash", "requesthash",
                    "responsejson", "rawrequest", "providerreceipt",
                }}
    if isinstance(value, list):
        return [_clean(item) for item in value]
    return value


def _safe_evidence(value):
    return _clean(guards._public_evidence(value))


def _scope_query(model, account, region):
    return select(model).where(model.account_id == account, model.region == region)


def _by_id(db, model, account, region, identifier):
    row = db.scalar(_scope_query(model, account, region).where(model.id == identifier))
    if row is None:
        raise _missing()
    return row


def _choice(value, choices, label):
    if not isinstance(value, str) or value not in choices:
        raise _invalid(f"Invalid {label}.")
    return value


def _clinic_kind(kind):
    _choice(kind, {*_CLINICS, *_CLINICS.values()}, "clinic kind")
    return _CLINICS.get(kind, kind)


def _reference(value, kinds):
    if not isinstance(value, dict) or not {"kind", "id"} <= value.keys():
        raise _invalid("Expected a local reference with kind and ID.")
    kind = _choice(value["kind"], kinds, "reference kind")
    nested = kind in _CANDIDATES - {"ALPHA"}
    if value.keys() != ({"kind", "id", "candidate_id"} if nested else {"kind", "id"}):
        raise _invalid("Invalid local reference fields.")
    identifier = value["id"]
    if nested:
        identifier = history._uuid(identifier)
    elif not isinstance(identifier, str) or not alpha_library.ID.fullmatch(identifier):
        raise _invalid("Invalid source ID.")
    result = dict(kind=kind, id=identifier)
    if nested:
        child = value["candidate_id"]
        if not isinstance(child, str) or not alpha_library.ID.fullmatch(child):
            raise _invalid("Invalid candidate ID.")
        result["candidate_id"] = child
    return result


def _policy_changes(changes):
    if not isinstance(changes, dict) or not changes or changes.keys() - _DEFAULTS.keys():
        raise _invalid("Expected at least one allowlisted policy value.")
    normalized = {}
    for key, value in changes.items():
        if key in _INTEGER_BOUNDS:
            low, high = _INTEGER_BOUNDS[key]
            valid = type(value) is int and low <= value <= high
        elif key == "production_neighbours":
            valid = type(value) is bool
        elif key == "hump_min" and value is None:
            valid = True
        else:
            value = clinic.finite_number(value) if type(value) in (float, int, Decimal) else None
            valid = (value is not None and (key != "max_parent_rho" or -1 <= value <= 1)
                     and (key not in {"hump_min", "anti_monopoly_temperature"} or value > 0))
        if not valid:
            raise _invalid(f"Invalid policy value for {key}.")
        normalized[key] = value
    return normalized


def _settings(value, region):
    if not isinstance(value, dict):
        return None
    try:
        normalized = effective_settings(value)
        required = guards._SETTINGS_REQUIRED
        if not required <= normalized.keys() or normalized["region"] != region:
            return None
        settings = guards._settings(normalized, region, strict=True)
        result = effective_settings(settings["settings"])
        if settings["complete"] and result["language"] == "FASTEXPR":
            return result
    except (TypeError, ValueError, ArithmeticError, guards.QualityGuardsError):
        pass
    return None


def _valid_expression(expression, fields=None):
    if not isinstance(expression, str):
        return False
    try:
        parsed = ast.parse_fastexpr(expression, **({} if fields is None else {"known_fields": fields}))
        return clinic.final_signal(parsed.root) is not None and not any(
            node.signature_error for node in ast.walk(parsed.root)
        )
    except ValueError:
        return False


def _coverage(sources, expected, verified, reasons, period=None):
    return dict(source_ids=sorted({item["id"] for item in sources if item.get("id")}),
                expected=expected, verified=verified, missing=max(0, expected - verified),
                period=period, reasons=sorted(set(reasons)))


class RescueTunerService:
    """Verified local scope and caller-owned SQLite transactions.

    The identity adapter supplies (account, actor, selected_region) or the 021
    (account, actor) identity when there is exactly one locally evidenced region.
    Source adapters receive (db, account, region) and return scoped snapshots.
    The library snapshot carries alphas, lineages and submitted coverage. The
    catalog carries fields, domains, templates and a verified calendar. The OS
    adapter uses the 024 snapshot shape. Adapters read offline evidence only.
    """

    def __init__(self, session_factory=None, clock=None, identity_provider=None,
                 session_generation_provider=None, library_provider=None, catalog_provider=None,
                 os_pool_provider=None, executor=None, quality_guards=None, cursor_key=None,
                 initialize=True):
        self._sessions = SessionLocal if session_factory is None else session_factory
        if initialize and session_factory is not None:
            with self._sessions() as db:
                initialize_submission_hub_sqlite(db.get_bind())
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._identity = identity_provider or guards._local_identity
        self._session_capability = session_generation_provider or guards._generation
        self._library_provider = library_provider or self._local_library
        self._catalog_provider = catalog_provider or self._local_catalog
        self._os_pool_provider = os_pool_provider or self._local_os_pool
        self._executor = executor
        self._quality_guards = quality_guards or guards.QualityGuardsService(
            self._sessions, clock=self._clock, identity_provider=self.resolve_verified_account,
            session_generation_provider=self._generation, initialize=False,
        )
        self._cursor_key = _CURSOR_KEY if cursor_key is None else cursor_key
        from .execution import RescueExecution

        self._execution = RescueExecution(self)

    def _generation(self):
        capability = self._session_capability()
        return capability.get("generation") if isinstance(capability, dict) else capability

    def _now(self):
        return _timestamp(self._clock())

    def _local_identity(self):
        identity = self._identity()
        if (not isinstance(identity, (tuple, list)) or len(identity) not in (2, 3)
                or not all(isinstance(value, str) and value.strip() for value in identity)):
            raise RescueTunerError("AUTH_REQUIRED", "A verified local account is required.")
        return tuple(identity)

    def resolve_verified_account(self):
        return self._local_identity()[:2]

    def _authorize(self, db, account, region, actor=None):
        verified_account, verified_actor, *selected = self._local_identity()
        if verified_account != account or (actor is not None and actor != verified_actor):
            raise RescueTunerError("AUTH_REQUIRED", "The verified local identity has changed.")
        if not selected:
            rows = self._library_provider(db, account, None)
            selected = rows.get("regions", []) if isinstance(rows, dict) and rows.get("account_id") == account else []
        if tuple(selected) != (region,):
            raise RescueTunerError("AUTH_REQUIRED", "A verified selection for this region is required.")
        return verified_actor

    @contextmanager
    def _read(self, account, region):
        with self._sessions() as db, db.begin():
            db.execute(text("BEGIN"))
            actor = self._authorize(db, account, region)
            yield db
            self._authorize(db, account, region, actor)

    @contextmanager
    def _write(self, account, region, actor):
        with self._sessions() as db, begin_immediate(db):
            actor = self._authorize(db, account, region, actor)
            generation = self._session_capability()
            yield db
            self._authorize(db, account, region, actor)
            if self._session_capability() != generation:
                raise RescueTunerError("BASIS_CHANGED", "The local session changed during the command.",
                                       {"refresh_required": True})

    def _command(self, account, region, actor, request_id, expected_revision, operation, target, intent,
                 mutation, *, include_replay=False):
        request_id = history._uuid(request_id)
        if type(expected_revision) is not int or expected_revision < 0:
            raise _invalid("Expected a nonnegative revision.")
        with self._write(account, region, actor) as db:
            actor = self.resolve_verified_account()[1] if actor is None else actor
            try:
                digest = _hash("command", [operation, target, [account, region], expected_revision, intent])
            except (ValueError, TypeError, ArithmeticError, RecursionError):
                raise _invalid("Invalid request intent.") from None
            event = M.RescueTunerAuditEvent
            receipt = db.scalar(_scope_query(event, account, region).where(event.request_id == request_id))
            if receipt is not None:
                if receipt.request_hash != digest:
                    raise RescueTunerError("HASH_MISMATCH", "The request ID already belongs to different intent.")
                response, replayed = _decode(receipt.response_json), True
            else:
                response, receipt, status = mutation(db, actor, self._now(), expected_revision)
                receipt.request_id, receipt.request_hash = request_id, digest
                receipt.response_status, receipt.response_json = status, _encode(response)
                db.add(receipt)
                response, replayed = _decode(receipt.response_json), False
        return (response, replayed) if include_replay else response

    @staticmethod
    def _audit(account, region, actor, now, event_type, status, reason, *, evidence=None, source="UI", **refs):
        statuses, allowed, minimum = _EVENTS[event_type]
        subjects = {key for key in _SUBJECTS if refs.get(key) is not None}
        if (status not in statuses or not subjects <= allowed or not minimum <= len(subjects) <= 1
                or (refs.get("corrected_event_id") is not None) != (event_type == "CORRECTION")
                or (refs.get("attempt_id") is not None) != (event_type in _ATTEMPTS)
                or (event_type in _ATTEMPTS and not refs.get("operation_id"))
                or (event_type == "CORRECTION" and (refs.get("operation_id") or refs.get("preflight_run_id")))):
            raise RescueTunerError("INTERNAL_ERROR", "Invalid audit event state.")
        return M.RescueTunerAuditEvent(id=str(uuid4()), account_id=account, region=region, actor_id=actor,
                                      occurred_at=now, event_type=event_type, status=status, source=source,
                                      reason=guards._safe_text(reason), evidence_json=_encode(_safe_evidence(evidence or {})),
                                      **refs)

    @staticmethod
    def _cas(db, row, expected, **changes):
        model = type(row)
        result = db.execute(update(model).where(model.id == row.id, model.account_id == row.account_id,
                                               model.region == row.region, model.revision == expected)
                            .values(revision=expected + 1, **changes))
        if result.rowcount != 1:
            actual = db.scalar(select(model.revision).where(model.id == row.id, model.account_id == row.account_id,
                                                           model.region == row.region))
            _check_revision(actual or 0, expected)
            raise RescueTunerError("STATE_CONFLICT", "The scoped update could not be applied.")

    @staticmethod
    def _policy(db, account, region, now=None):
        model = M.RescueTunerPolicy
        row = db.scalar(_scope_query(model, account, region))
        if row is None and now is not None:
            row = model(id=str(uuid4()), account_id=account, region=region, revision=0,
                        created_at=now, updated_at=now, **_DEFAULTS)
            db.add(row)
            db.flush()
        return row

    @staticmethod
    def _policy_view(row, region):
        values = _DEFAULTS if row is None else {key: getattr(row, key) for key in _DEFAULTS}
        return dict(region=region, revision=row.revision if row else 0,
                    updated_at=_iso(row.updated_at) if row and row.revision else None, **values)

    def get_policy(self, account_id, region):
        region = history._region(region)
        with self._read(account_id, region) as db:
            return self._policy_view(self._policy(db, account_id, region), region)

    def patch_policy(self, account_id, region, *, request_id, expected_revision, changes, reason,
                     actor_id=None, include_replay=False):
        region, changes = history._region(region), _policy_changes(changes)
        if not isinstance(reason, str) or not reason.strip():
            raise _invalid("A policy change requires a reason.")

        def mutate(db, actor, now, expected):
            row = self._policy(db, account_id, region)
            before = self._policy_view(row, region)
            _check_revision(before["revision"], expected)
            if all(before[key] == value for key, value in changes.items()):
                raise _invalid("At least one policy value must change.")
            row = row or self._policy(db, account_id, region, now)
            self._cas(db, row, expected, updated_at=max(now, row.updated_at), **changes)
            after = self._policy_view(row, region)
            event = self._audit(account_id, region, actor, now, "POLICY_CHANGED", "OK", reason,
                                evidence={"before": before, "after": after})
            return after, event, 200

        return self._command(account_id, region, actor_id, request_id, expected_revision, "POLICY_CHANGED",
                             None, {"changes": changes, "reason": reason}, mutate, include_replay=include_replay)

    update_policy = patch_policy

    @staticmethod
    def _local_library(db, account, region):
        from app.memetic.identity import grand_root
        from app.memetic.runtime import grand_order

        history_rows = ()
        root = grand_root()
        if root.is_dir():
            grand_order()
            from wqtool.result_reader import RegularResults

            history_rows = RegularResults(root, account).matches({})
        rows = alpha_library.library_rows(db, account, history_rows, **({"region": region} if region else {}))
        regions = sorted({row["region"] for row in rows if row["alpha_id"] and row["region"]})
        if region is None:
            return dict(account_id=account, regions=regions)

        # The library summary intentionally omits raw checks, measurement periods and PnL.
        # Only a matching account-owned saved observation can enrich it with those facts.
        sim = M.SimResult
        native = defaultdict(list)
        if inspect(db.connection()).has_table(sim.__tablename__):
            for result in db.scalars(select(sim).where(sim.alpha_owner == account, sim.region == region)
                                     .order_by(sim.created_at.desc(), sim.id.desc())):
                native[result.alpha_id].append(result)
        alphas = []
        for row in rows:
            if not row["alpha_id"] or row["alpha_type"] != "REGULAR" or row["region"] != region:
                continue
            settings = _settings(row["settings"], region)
            alpha = {**row, "verified": True, "settings_verified": settings is not None,
                     "settings": settings or row["settings"], "metrics_verified": True,
                     "submitted": True if row["status"] == "submitted" else None,
                     "skipped": True if row["status"] == "skipped" else None}
            for result in native[row["alpha_id"]]:
                if result.expression != row["expression"] or (result.sharpe, result.fitness, result.turnover) != (
                    row["sharpe"], row["fitness"], row["turnover"],
                ):
                    continue
                saved = alpha_library.object_json(result.evidence_json)
                alpha.update({key: saved[key] for key in (
                    "gates", "gates_complete", "measurement_window", "window_verified", "metrics",
                    "grade", "grade_verified", "root_id",
                ) if key in saved})
                alpha.update(returns=result.returns, pnl=saved.get("pnl_cache"),
                             candidate_ref={"kind": "ACTIVE", "id": str(result.id)})
                if saved.get("platform_status") in ("PASS", "FAIL") and saved.get("status_verified") is True:
                    alpha.update(status=saved["platform_status"], submitted=saved.get("submitted"),
                                 skipped=saved.get("skipped"))
                break
            alphas.append(alpha)
        return dict(id="021-library", account_id=account, region=region, verified=True, complete=True,
                    alphas=alphas, submitted_complete=False, lineages_complete=False)

    @staticmethod
    def _local_catalog(db, account, region):
        field, concept, dataset = M.FieldAvailability, M.FieldConcept, M.DatasetConcept
        rows = []
        tables = set(inspect(db.connection()).get_table_names())
        if {model.__tablename__ for model in (field, concept, dataset)} <= tables:
            rows = list(db.execute(select(field.field_id, dataset.category, field.last_verified).select_from(field)
                        .join(concept, field.field_id == concept.field_id)
                        .join(dataset, concept.dataset_id == dataset.dataset_id)
                        .where(field.region == region, field.available.is_(True), field.last_verified > 0)
                        .order_by(field.field_id, field.id)))
        return dict(id="cached-catalog", account_id=account, region=region, verified=True, complete=False,
                    fields={item.field_id: item.category for item in rows},
                    as_of=_iso(datetime.fromtimestamp(max(item.last_verified for item in rows), timezone.utc))
                    if rows else None)

    @staticmethod
    def _local_os_pool(db, account, region):
        model = M.SubmissionOsPoolSnapshot
        if not inspect(db.connection()).has_table(model.__tablename__):
            return None
        rows = _scope_query(model, account, region).order_by(*SubmissionHubService._os_ordering()).limit(1)
        row = db.scalar(rows.where(model.status == "COMPLETE")) or db.scalar(rows)
        if row:
            return dict(id=row.id, account_id=account, region=region, as_of=_iso(row.as_of), source=row.source,
                        ttl_hours=row.ttl_hours, status=row.status, snapshot_hash=row.snapshot_hash,
                        **{key: _decode(getattr(row, key)) for key in ("alphas_json", "pnl_json", "coverage_json")})
        return None

    @staticmethod
    def _snapshot(provider, db, account, region, now):
        snapshot = provider(db, account, region)
        if (not isinstance(snapshot, dict) or snapshot.get("account_id") != account
                or snapshot.get("region") != region or snapshot.get("verified") is not True):
            return {}
        if snapshot.get("as_of") is not None:
            try:
                if _timestamp(snapshot["as_of"]) > now:
                    return {}
            except ValueError:
                return {}
        return _decode(_encode(sanitize_evidence(snapshot)))

    def _os_snapshot(self, db, account, region, now):
        snapshot = self._os_pool_provider(db, account, region)
        if (not isinstance(snapshot, dict) or snapshot.get("account_id") != account
                or snapshot.get("region") != region):
            return None, {"status": "MISSING", "reason": "OS_POOL_MISSING"}
        try:
            _validate_os(snapshot)
            as_of = _timestamp(snapshot["as_of"])
            expiry = as_of + timedelta(hours=snapshot["ttl_hours"])
        except (KeyError, ValueError, TypeError, ArithmeticError):
            return None, {"status": "PARTIAL", "reason": "OS_POOL_EVIDENCE_INVALID"}
        status, _, reason = combo._os_comparators(snapshot, dict(account_id=account, region=region), now)
        return snapshot, dict(id=snapshot.get("id"), source=snapshot.get("source"), as_of=_iso(as_of),
                              expires_at=_iso(expiry), coverage=_safe_evidence(snapshot["coverage_json"]),
                              status=status, reason=reason)

    @staticmethod
    def _alphas(snapshot, account, region):
        scope = dict(account_id=account, region=region)
        result = []
        for row in snapshot.get("alphas", ()):
            alpha_id = row.get("alpha_id")
            if (row.get("verified") is not True or not isinstance(alpha_id, str)
                    or not alpha_library.ID.fullmatch(alpha_id) or row.get("account_id", account) != account
                    or row.get("region", region) != region or row.get("scope", scope) != scope):
                continue
            settings = _settings(row.get("settings"), region) if row.get("settings_verified") is True else None
            result.append({**row, "scope": scope, "settings_verified": settings is not None,
                           "settings": settings or row.get("settings") or {}})
        return sorted(result, key=lambda row: row["alpha_id"])

    def _preflights(self, db, account, region, actor, candidates):
        rows = []
        for row in candidates:
            settings = _settings(row.get("settings"), region)
            if settings is not None and _valid_expression(row.get("expression")):
                payload = dict(candidate_id=row["id"], expression=row["expression"], settings=settings)
                if row.get("candidate_ref"):
                    payload["candidate_ref"] = row["candidate_ref"]
                rows.append(payload)
        if not rows:
            return {}
        try:
            run = self._quality_guards.run_preflight(account, region, candidates=rows, actor_id=actor,
                                                    source="rescue-tuner", db=db)
        except guards.QualityGuardsError as exc:
            code = "BASIS_CHANGED" if exc.code == "STATE_CONFLICT" else exc.code
            raise RescueTunerError(code, exc.message, _safe_evidence(exc.details)) from exc
        return {row["candidate_id"]: self._preflight_basis(run, row) for row in run["results"]}

    @staticmethod
    def _preflight_basis(run, row):
        steps = {step["step"]: step for step in row.get("steps", ())}
        details = {key: step.get("detail") or {} for key, step in steps.items()}
        expression = details.get("EXPRESSION_GUARD", {})
        field = details.get("FIELD_BLACKLIST", {})
        dedup = details.get("AST_DEDUP", {})
        unknown = (not _PREFLIGHT_STEPS <= steps.keys()
                   or any(steps[key].get("status") != "EVALUATED" or not isinstance(steps[key].get("detail"), dict)
                          for key in _PREFLIGHT_STEPS)
                   or expression.get("not_evaluated") or expression.get("coverage_gaps")
                   or field.get("unresolved_fields") or row.get("settings_context", {}).get("complete") is not True
                   or any(match.get("context_match") == "UNKNOWN" for match in dedup.get("exact_matches", ())))
        reasons = _safe_evidence(list(row.get("reasons", ())))
        if unknown:
            reasons.append(dict(code="MANDATORY_PREFLIGHT_EVIDENCE_UNKNOWN",
                                message="One or more mandatory Preflight checks lack verified evidence."))
        warnings = []
        for warning in _safe_evidence(list(row.get("warnings", ()))):
            warnings.append({**warning, "id": _hash("preflight-warning", warning),
                             "text": warning.get("message") or warning.get("code")})
        complete = not unknown
        status = row["status"]
        # The pure planners consume the eligibility predicate after required checks.
        # Actual warning acknowledgment is stored by execution confirmation.
        return dict(run_id=run["id"], candidate_id=row["candidate_id"], status=status,
                    eligible=bool(complete and status in {"PASS", "WARN"}), blocking_checks_complete=complete,
                    reasons=reasons, warnings=warnings, input_hash=run["input_hash"],
                    decision_hash=_hash("preflight-decision", [status, complete, reasons, warnings,
                                                              row.get("settings_context"), row.get("core_hash")]),
                    mandatory_evaluated=complete, warnings_acknowledged=status == "PASS",
                    steps=_safe_evidence(list(steps.values())))

    @staticmethod
    def _preview_basis(basis):
        # Offline plans can retain eligible WARNs. This private copy is consumed
        # only by the calculator's eligibility predicate.
        return {**basis, "warnings_acknowledged": basis["eligible"]} if basis else None

    @staticmethod
    def _record_links(db, account, region, *, alpha_id=None, run_id=None):
        return history.record_link_eligibility(db, account, region, alpha_id=alpha_id, preflight_run_id=run_id)

    @staticmethod
    def _candidate_view(db, account, region, record):
        refs = record.get("link_eligibility") or {}
        result = {key: value for key, value in record.items() if key not in {
            "scope", "link_eligibility", "settings_verified", "rendering_verified", "candidate_ref", "kind",
        }}
        return {**result, "links": history.project_links(db, account, region, refs)}

    @staticmethod
    def _list(db, model, account, region, limit, offset, **filters):
        if type(limit) is not int or not 1 <= limit <= 200 or type(offset) is not int or not 0 <= offset < 2**63:
            raise _invalid("Invalid limit or offset.")
        query = _scope_query(model, account, region)
        query = query.where(*(getattr(model, key) == value for key, value in filters.items() if value is not None))
        rows = list(db.scalars(query.order_by(model.created_at.desc(), model.id.asc()).offset(offset).limit(limit + 1)))
        return rows[:limit], offset + limit if len(rows) > limit else None

    def _clinic_results(self, db, account, region, actor, now, kind, library, catalog, policy, include_low_usage):
        fields = catalog.get("fields", {})
        alphas = self._alphas(library, account, region)
        reasons = []
        sources = [library, catalog]
        if library.get("complete") is not True or len(alphas) != len(library.get("alphas", ())):
            reasons.append("LIBRARY_COVERAGE_INCOMPLETE")
        if catalog.get("complete") is not True:
            reasons.append("CATALOG_COVERAGE_INCOMPLETE")

        if kind == "NEAR_MISS":
            rows = []
            for alpha in alphas:
                domains = dict(catalog.get("domains", {}).get(alpha["alpha_id"], {}))
                if policy["hump_min"] is not None and "hump" in domains:
                    domain = domains["hump"]
                    minimum = clinic.decimal_number(policy["hump_min"])
                    domains["hump"] = {**domain, "levels": [level for level in domain.get("levels", ())
                                       if (number := clinic.decimal_number(level)) is not None and number >= minimum]}
                row = clinic.evaluate_near_miss(alpha, known_fields=fields, domains=domains,
                                                sharpe_cutoff=policy["near_miss_sharpe"],
                                                fitness_cutoff=policy["near_miss_fitness"])
                row["link_eligibility"] = self._record_links(db, account, region, alpha_id=alpha["alpha_id"])
                rows.append(row)
            unknown = sum(any(reason in row["reasons"] for reason in (
                "QUALITY_GATE_COVERAGE_INCOMPLETE", "FASTEXPR_COVERAGE_UNVERIFIED", "INVALID_FASTEXPR",
            )) for row in rows)
            if unknown:
                reasons.append("NEAR_MISS_EVIDENCE_INCOMPLETE")
            results = {"rows": rows}
            summary = dict(alpha_count=len(rows), near_miss_count=sum(row["eligibility"] == "NEAR_MISS" for row in rows))
            expected, verified = len(alphas), len(rows) - unknown
        else:
            pairs = clinic.negation_sweep(alphas, known_fields=fields, dead_zone_min_pairs=policy["dead_zone_min_pairs"],
                                          dead_zone_sharpe=policy["dead_zone_sharpe"])
            if kind == "NEGATION":
                by_id = {row["alpha_id"]: row for row in alphas}
                proposals = pairs["proposals"]
                for row in proposals:
                    alpha = by_id[row["alpha_refs"][1]]
                    row["candidate_ref"] = alpha.get("candidate_ref")
                    row["alpha_id"] = alpha["alpha_id"]
                bases = self._preflights(db, account, region, actor, proposals)
                for row in proposals:
                    row["preflight"] = bases.get(row["id"])
                    self._finish_proposal(db, account, region, row)
                results = pairs
                expected = sum(len(row["pairs"]) + len(row["unresolved"]) for row in pairs["fields"])
                expected += len(pairs["unresolved"])
                verified = sum(row["valid_pair_count"] for row in pairs["fields"])
                if expected != verified:
                    reasons.append("NEGATION_PAIR_EVIDENCE_INCOMPLETE")
                summary = dict(field_count=len(pairs["fields"]), proposal_count=len(proposals))
            else:
                snapshot, os_info = self._os_snapshot(db, account, region, now)
                sources.append(os_info)
                by_id = {row["alpha_id"]: row for row in alphas}
                os_rows = []
                for member in (snapshot or {}).get("alphas_json", ()):
                    alpha = by_id.get(member["alpha_id"], {})
                    os_rows.append({"alpha_id": member["alpha_id"], "verified": True,
                                    "expression": member.get("expression") or alpha.get("expression")})
                usage = clinic.field_usage(
                    fields, [row for row in alphas if row.get("submitted") is True], os_rows,
                    catalog_verified=catalog.get("complete") is True,
                    submitted_complete=library.get("submitted_complete") is True,
                    os_complete=os_info["status"] in {"COMPLETE", "VERIFIED_EMPTY"},
                    crowded_threshold=policy["crowded_count"], saturation_threshold=policy["crowded_count"],
                    dead_zones={row["id"]: row["dead_zone"] for row in pairs["fields"]},
                )
                active, _, _ = guards._active_guards(db, account, region, now, self._generation())
                blacklist = defaultdict(list)
                for field in active:
                    if field["effective_blocked"]:
                        blacklist[field["field_name"]].append(_safe_evidence(field))
                templates = {}
                for field, options in catalog.get("templates", {}).items():
                    templates[field] = []
                    for index, option in enumerate(options):
                        settings = _settings(option.get("settings"), region)
                        verified = (option.get("verified") is True and settings is not None
                                    and option.get("account_id", account) == account
                                    and option.get("region", region) == region and bool(option.get("template_ref")))
                        proposal = {key: option.get(key) for key in ("expression", "template_ref")}
                        proposal.update(verified=verified, settings=settings,
                                        id=_hash("field-proposal", [account, region, field, proposal, settings, index]))
                        templates[field].append(proposal)
                saved_bases = {}

                def evaluate(row):
                    bases = self._preflights(db, account, region, actor, [row])
                    saved_bases.update(bases)
                    return self._preview_basis(bases.get(row["id"]))

                results = clinic.sample_field_gaps(usage, templates, blacklist=blacklist, evaluate=evaluate,
                                                   temperature=policy["anti_monopoly_temperature"],
                                                   cap=policy["max_field_samples"], include_low_usage=include_low_usage)
                for field in results["fields"]:
                    if field["id"] in blacklist:
                        field["blacklist_evidence"] = blacklist[field["id"]]
                for row in results["proposals"]:
                    row.setdefault("id", _hash("field-proposal", [account, region, row["field_id"], None]))
                    row.setdefault("expression", None)
                    row.setdefault("settings", None)
                    row.setdefault("template_ref", None)
                    row["preflight"] = saved_bases.get(row["id"])
                    self._finish_proposal(db, account, region, row, preserve_status=True)
                reasons.extend(usage["reasons"])
                expected = len(fields)
                verified = sum(row["usage_status"] == "VERIFIED" for row in results["fields"])
                summary = dict(field_count=expected, proposal_count=results["proposal_count"])
        results.pop("brain_calls", None)
        for row in results.get("proposals", ()):
            basis = row.get("preflight")
            if basis is not None and not basis["blocking_checks_complete"]:
                reasons.append("PROPOSAL_PREFLIGHT_EVIDENCE_INCOMPLETE")
        return results, summary, _coverage(sources, expected, verified, reasons)

    def _finish_proposal(self, db, account, region, row, *, preserve_status=False):
        basis = row["preflight"]
        if not preserve_status:
            row["status"] = "ELIGIBLE" if basis and basis["eligible"] else "REFERENCE"
        row["reasons"] = sorted(set(row.get("reasons", ())) | {
            reason["code"] for reason in basis["reasons"]
        }) if basis else list(dict.fromkeys([*row.get("reasons", ()), "PREFLIGHT_INELIGIBLE_OR_MISSING"]))
        row["link_eligibility"] = self._record_links(db, account, region, alpha_id=row.get("alpha_id"),
                                                     run_id=basis["run_id"] if basis else None)

    def run_clinic_scan(self, account_id, region, kind, *, request_id, expected_revision, actor_id=None,
                        include_low_usage=None, include_replay=False):
        region, kind = history._region(region), _clinic_kind(kind)
        if include_low_usage is not None and (kind != "FIELD_GAP" or type(include_low_usage) is not bool):
            raise _invalid("Only field-gap scans accept a low-usage flag.")
        include_low_usage = bool(include_low_usage)

        def mutate(db, actor, now, expected):
            _check_revision(0, expected)
            library = self._snapshot(self._library_provider, db, account_id, region, now)
            catalog = self._snapshot(self._catalog_provider, db, account_id, region, now)
            policy = self._policy_view(self._policy(db, account_id, region, now), region)
            results, summary, coverage = self._clinic_results(db, account_id, region, actor, now, kind, library,
                                                               catalog, policy, include_low_usage)
            basis = dict(scope=[account_id, region], kind=kind, library=library, catalog=catalog, policy=policy,
                         include_low_usage=include_low_usage,
                         preflight=[row["preflight"]["decision_hash"] for row in results.get("proposals", ())
                                    if row.get("preflight")])
            if kind == "FIELD_GAP":
                basis["field_usage"] = results["fields"]
            row = M.RescueClinicScan(id=str(uuid4()), account_id=account_id, region=region, created_at=now,
                                     as_of=now, kind=kind, input_hash=_hash("clinic-input", basis),
                                     policy_revision=policy["revision"], input_json=_encode(basis),
                                     status="INCOMPLETE" if coverage["reasons"] else "COMPLETE",
                                     results_json=_encode(dict(results=results, summary=summary, coverage=coverage)))
            db.add(row)
            db.flush()
            event = self._audit(account_id, region, actor, now, "CLINIC_SCAN", row.status, "Clinic scan recorded.",
                                clinic_scan_id=row.id, evidence=dict(kind=kind, input_hash=row.input_hash,
                                policy_revision=row.policy_revision, coverage=coverage, summary=summary,
                                preflight=[proposal["preflight"] for proposal in results.get("proposals", ())
                                           if proposal.get("preflight")]))
            return self._clinic_view(db, row), event, 201

        return self._command(account_id, region, actor_id, request_id, expected_revision, "CLINIC_SCAN",
                             kind, {"include_low_usage": include_low_usage}, mutate, include_replay=include_replay)

    def _clinic_view(self, db, row, *, detail=True):
        saved = _decode(row.results_json)
        results = saved.pop("results")
        if detail:
            for key in ("rows", "proposals"):
                if key in results:
                    results[key] = [self._candidate_view(db, row.account_id, row.region, item) for item in results[key]]
            saved["results"] = results
        return dict(id=row.id, revision=1, kind=row.kind, region=row.region, as_of=_iso(row.as_of),
                    created_at=_iso(row.created_at), status=row.status, policy_revision=row.policy_revision,
                    input_hash=row.input_hash, brain_calls=0, **saved)

    def list_clinic_scans(self, account_id, region, kind, *, status=None, limit=50, offset=0):
        region, kind = history._region(region), _clinic_kind(kind)
        if status is not None:
            _choice(status, _COMPLETION, "status")
        with self._read(account_id, region) as db:
            rows, following = self._list(db, M.RescueClinicScan, account_id, region, limit, offset,
                                         kind=kind, status=status)
            return dict(items=[self._clinic_view(db, row, detail=False) for row in rows], next_offset=following)

    def get_clinic_scan(self, account_id, region, kind, scan_id):
        region, kind, scan_id = history._region(region), _clinic_kind(kind), history._uuid(scan_id)
        with self._read(account_id, region) as db:
            row = _by_id(db, M.RescueClinicScan, account_id, region, scan_id)
            if row.kind != kind:
                raise _missing()
            return self._clinic_view(db, row)

    @staticmethod
    def _lineages(library, alphas, account, region):
        by_id = {row["alpha_id"]: row for row in alphas}
        lineages = []
        for lineage in library.get("lineages", ()):
            root = lineage.get("root_id")
            if (not root or lineage.get("verified") is not True or lineage.get("account_id", account) != account
                    or lineage.get("region", region) != region):
                continue
            members = []
            for member in lineage.get("members", ()):
                identifier = member.get("alpha_id") if isinstance(member, dict) else member
                if identifier in by_id and (not isinstance(member, dict) or (
                    member.get("account_id", account) == account and member.get("region", region) == region
                )):
                    grade = {key: member[key] for key in ("grade", "grade_verified")
                             if isinstance(member, dict) and key in member}
                    members.append({**by_id[identifier], **grade, "root_id": root})
            lineages.append({**lineage, "members": members, "complete": lineage.get("complete") is True
                             and len(members) == len(lineage.get("members", ()))})
        counts = defaultdict(int)
        for row in lineages:
            counts[row["root_id"]] += 1
        return [row for row in lineages if counts[row["root_id"]] == 1]

    @staticmethod
    def _find_alpha(alphas, alpha_id):
        matches = [row for row in alphas if row["alpha_id"] == alpha_id]
        if len(matches) != 1:
            raise _missing()
        return matches[0]

    def _combo_pairs(self, kind, alphas, library, scope, parent_ref, companion_refs, lineage_refs):
        lineages = self._lineages(library, alphas, **dict(account=scope["account_id"], region=scope["region"]))
        if kind == "CROSS_LINEAGE":
            by_root = {row["root_id"]: row for row in lineages}
            if any(ref["id"] not in by_root for ref in lineage_refs):
                raise _missing()
            decision = combo.cross_lineage_pair([by_root[ref["id"]] for ref in lineage_refs])
            pair = decision["parents"]
            return [pair] if len(pair) == 2 else [], None, decision["reasons"]

        parent = self._find_alpha(alphas, parent_ref["id"])
        companions = ([self._find_alpha(alphas, ref["id"]) for ref in companion_refs] if companion_refs is not None
                      else [row for row in alphas if row["alpha_id"] != parent["alpha_id"]])
        memberships = defaultdict(list)
        for lineage in lineages:
            if lineage["complete"]:
                for member in lineage["members"]:
                    memberships[member["alpha_id"]].append(lineage["root_id"])

        def with_root(row):
            roots = memberships[row["alpha_id"]]
            return {**row, "root_id": roots[0] if len(roots) == 1 else None}

        ranked = combo.rank_lineage_peaks(lineages)
        peaks_known = (library.get("lineages_complete") is True and
                       all(not (set(item["reasons"]) - {"NO_QUALIFIED_PEAK"}) for item in ranked))
        peaks = [item["peak"] for item in ranked if item["peak"]] if peaks_known else None
        reasons = [] if peaks_known and with_root(parent)["root_id"] else ["OTHER_LINEAGE_COVERAGE_UNVERIFIED"]
        return [(with_root(parent), with_root(row)) for row in companions], peaks, reasons

    @staticmethod
    def _calendar(catalog, region):
        calendar = catalog.get("calendar") or {}
        if not calendar.get("id") or calendar.get("verified") is not True or calendar.get("region", region) != region:
            return {}, []
        dates = calendar.get("dates", ())
        try:
            if len(dates) < 2 or any(date.fromisoformat(day).isoformat() != day for day in dates):
                return {}, []
            if list(dates) != sorted(set(dates)):
                return {}, []
        except (TypeError, ValueError):
            return {}, []
        return calendar, dates

    @staticmethod
    def _pair_period(parent, companion, calendar):
        periods = [row.get("measurement_window") for row in (parent, companion) if row.get("window_verified") is True]
        if (len(periods) == 2 and periods[0] == periods[1]
                and isinstance(periods[0], (list, tuple)) and len(periods[0]) == 2
                and all(day in calendar for day in periods[0]) and periods[0][0] < periods[0][1]):
            return periods[0]
        return None

    @staticmethod
    def _render_combo(parent, companion, result, catalog, region):
        settings = _settings(parent.get("settings"), region)
        if (settings is None or parent.get("settings_verified") is not True
                or companion.get("settings_verified") is not True
                or settings != _settings(companion.get("settings"), region)):
            return None, None
        signals = []
        for alpha in (parent, companion):
            if not _valid_expression(alpha.get("expression"), catalog.get("fields")):
                return None, settings
            parsed = ast.parse_fastexpr(alpha["expression"])
            if parsed.root.kind == "program" and len(parsed.root.children) != 1:
                return None, settings
            signal = clinic.final_signal(parsed.root)
            signals.append(alpha["expression"][signal.span_start:signal.span_end])
        left, right = signals
        if result["mode"] == "STANDARDIZED":
            if result["coefficients"] is None:
                return None, settings
            # These coefficients are the positive, observed inverse sample SDs
            # from a verified common interval. Demeaning is only for forecasts.
            a, b = (_encode(value) for value in result["coefficients"])
            expression = f"{a} * ({left}) + {b} * ({right})"
        else:
            op = "+" if result["sign"] == 1 else "-"
            expression = f"({left}) {op} {_encode(result['weight'])} * ({right})"
        return (expression if _valid_expression(expression, catalog.get("fields")) else None), settings

    def _forecast_candidates(self, kind, pairs, scope, calendar_dates, catalog, weights, signs, independent):
        candidates = []
        for parent, companion in pairs:
            period = self._pair_period(parent, companion, calendar_dates)
            for mode, weight, sign in [("STANDARDIZED", 1, 1), *
                                      (("WEIGHTED", weight, sign) for weight, sign in product(weights, signs))]:
                result = combo.forecast_combo(parent, companion, scope=scope, period=period,
                                              calendar_dates=calendar_dates, mode=mode, weight=weight, sign=sign)
                expression, settings = self._render_combo(parent, companion, result, catalog, scope["region"])
                candidate_id = _hash("combo-child", [scope, kind, parent["alpha_id"], companion["alpha_id"],
                                                     period, mode, weight, sign, expression, settings])
                parents = [{**{key: row.get(key) for key in (
                    "alpha_id", "expression", "root_id", "grade", "grade_verified", "fitness", "sharpe",
                )}, "role": role} for row, role in ((parent, "LEADING"), (companion, "COMPANION"))]
                candidates.append({**result, "id": candidate_id, "kind": kind, "parents": parents,
                                   "lineages": [row["root_id"] for row in parents], "lineage_independent": independent,
                                   "expression": expression, "settings": settings, "settings_verified": settings is not None,
                                   "rendering_verified": expression is not None})
        return candidates

    @staticmethod
    def _cycle_limits(policy):
        return dict(max_lineages_per_companion=policy["max_lineages_per_companion"], max_parent_rho=policy["max_parent_rho"],
                    max_merges_per_cycle=combo.MAX_MERGES_PER_CYCLE, max_merge_terms=combo.MAX_MERGE_TERMS)

    @staticmethod
    def _cycle_children(db, cycle):
        model = M.RescueComboPlan
        plans = db.scalars(_scope_query(model, cycle.account_id, cycle.region).where(model.cycle_id == cycle.id)
                           .order_by(model.cycle_revision))
        children = {}
        revision = 0
        for plan in plans:
            revision += 1
            saved = _decode(plan.results_json)
            selected = {row["id"]: row for row in saved["candidates"] if row["status"] == "SELECTED"}
            ids = saved["selected_child_ids"]
            if (plan.cycle_revision != revision or len(ids) != plan.selected_count or len(selected) != len(ids)
                    or selected.keys() != set(ids) or children.keys() & selected.keys()):
                raise RescueTunerError("STATE_CONFLICT", "The cycle's immutable plan history is inconsistent.")
            children.update((identifier, selected[identifier]) for identifier in ids)
        if revision != cycle.revision or len(children) != cycle.selected_count:
            raise RescueTunerError("STATE_CONFLICT", "The cycle accumulator does not match its plans.")
        return list(children.values())

    def create_combo_plan(self, account_id, region, *, request_id, expected_revision, kind, cycle_id=None,
                          parent_ref=None, companion_refs=None, lineage_refs=None, weights=None, signs=None,
                          actor_id=None, include_replay=False):
        region = history._region(region)
        _choice(kind, _PLANS, "combo kind")
        cycle_id = history._uuid(cycle_id) if cycle_id is not None else None
        if kind == "COMPLEMENTARY":
            if lineage_refs is not None or (companion_refs is not None and not isinstance(companion_refs, (list, tuple))):
                raise _invalid("Complementary plans require a parent and optional Alpha companions.")
            parent_ref = _reference(parent_ref, {"ALPHA"})
            if companion_refs is not None:
                companion_refs = [_reference(ref, {"ALPHA"}) for ref in companion_refs]
                ids = {ref["id"] for ref in companion_refs}
                if len(ids) != len(companion_refs) or parent_ref["id"] in ids:
                    raise _invalid("Companion Alpha references must be distinct from each other and the parent.")
        else:
            if (parent_ref is not None or companion_refs is not None or not isinstance(lineage_refs, (list, tuple))
                    or len(lineage_refs) != 2):
                raise _invalid("Cross-lineage plans require two distinct lineage references.")
            lineage_refs = [_reference(ref, {"LINEAGE"}) for ref in lineage_refs]
            if lineage_refs[0] == lineage_refs[1]:
                raise _invalid("Cross-lineage plans require two distinct lineage references.")
        weights = combo.DEFAULT_WEIGHTS if weights is None else weights
        signs = combo.DEFAULT_SIGNS if signs is None else signs
        if not isinstance(weights, (list, tuple)) or not weights or any(
            type(value) not in (float, int, Decimal) or clinic.finite_number(value) is None or value <= 0
            for value in weights
        ):
            raise _invalid("Weights must be distinct positive finite numbers.")
        weights = [float(value) for value in weights]
        if len(set(weights)) != len(weights) or any(value <= 0 for value in weights):
            raise _invalid("Weights must be distinct positive finite numbers.")
        if (not isinstance(signs, (list, tuple)) or not signs
                or any(type(sign) is not int or sign not in (-1, 1) for sign in signs) or len(set(signs)) != len(signs)):
            raise _invalid("Signs must be a nonempty subset of -1 and +1.")
        intent = dict(kind=kind, parent_ref=parent_ref, companion_refs=companion_refs, lineage_refs=lineage_refs,
                      weights=weights, signs=list(signs))

        def mutate(db, actor, now, expected):
            return self._plan_combo(db, account_id, region, actor, now, expected, cycle_id, intent)

        return self._command(account_id, region, actor_id, request_id, expected_revision, "COMBO_PLAN",
                             cycle_id, intent, mutate, include_replay=include_replay)

    def _plan_combo(self, db, account, region, actor, now, expected, cycle_id, intent):
        cycle = _by_id(db, M.RescueComboCycle, account, region, cycle_id) if cycle_id else None
        _check_revision(cycle.revision if cycle else 0, expected)
        selected = self._cycle_children(db, cycle) if cycle else []
        library = self._snapshot(self._library_provider, db, account, region, now)
        catalog = self._snapshot(self._catalog_provider, db, account, region, now)
        policy = self._policy_view(self._policy(db, account, region, now), region)
        scope = dict(account_id=account, region=region)
        kind = intent["kind"]
        pairs, peaks, reasons = self._combo_pairs(kind, self._alphas(library, account, region), library, scope,
                                                  intent["parent_ref"], intent["companion_refs"], intent["lineage_refs"])
        calendar, dates = self._calendar(catalog, region)
        snapshot, os_info = self._os_snapshot(db, account, region, now)
        candidates = self._forecast_candidates(kind, pairs, scope, dates, catalog, intent["weights"],
                                               intent["signs"], kind == "CROSS_LINEAGE" and not reasons)
        preflights = self._preflights(db, account, region, actor, candidates)
        for row in candidates:
            row["preflight"] = self._preview_basis(preflights.get(row["id"]))
        current = self._cycle_limits(policy)
        frozen = _decode(cycle.limits_json) if cycle else current
        caps = {key: min(value, frozen[key]) for key, value in current.items()}
        decision = combo.select_cycle(candidates, scope=scope, calendar_dates=dates,
                                      os_snapshot=snapshot, now=now, selected=selected, other_lineage_peaks=peaks,
                                      max_lineages=caps["max_lineages_per_companion"],
                                      max_children=caps["max_merges_per_cycle"], max_parent_rho=caps["max_parent_rho"])
        selected_ids = [row["id"] for row in decision["candidates"] if row["status"] == "SELECTED"]
        total = len(selected) + len(selected_ids)
        if (decision["selected_count"] != total or decision["selected_child_ids"][len(selected):] != selected_ids
                or len(set(selected_ids)) != len(selected_ids)
                or total > max(len(selected), caps["max_merges_per_cycle"])):
            raise RescueTunerError("STATE_CONFLICT", "The cycle selection delta is inconsistent.")
        for row in decision["candidates"]:
            basis = preflights.get(row["id"])
            row["preflight"] = basis
            row["link_eligibility"] = self._record_links(db, account, region, run_id=basis["run_id"] if basis else None)
        if cycle:
            self._cas(db, cycle, expected, updated_at=max(now, cycle.updated_at), selected_count=total)
        else:
            cycle = M.RescueComboCycle(id=str(uuid4()), account_id=account, region=region, created_at=now,
                                       updated_at=now, revision=1, policy_revision=policy["revision"],
                                       limits_json=_encode(frozen), selected_count=total)
            db.add(cycle)
        db.flush()

        if not dates:
            reasons.append("TRADING_CALENDAR_MISSING")
        if library.get("complete") is not True:
            reasons.append("LIBRARY_COVERAGE_INCOMPLETE")
        if os_info.get("reason"):
            reasons.append(os_info["reason"])
        missing = {"FORECAST_EVIDENCE_INCOMPLETE", "MANDATORY_COMPARATOR_UNDEFINED",
                   "VERIFIED_SETTINGS_AND_RENDERING_REQUIRED", "CONCRETE_FASTEXPR_REQUIRED"}
        unknown = [row for row in decision["candidates"] if missing.intersection(row["reasons"]) or
                   (row["preflight"] and not row["preflight"]["blocking_checks_complete"])]
        if unknown:
            reasons.append("COMBO_CANDIDATE_EVIDENCE_INCOMPLETE")
        limits = dict(current=current, frozen=frozen, effective=caps, selected_before=len(selected),
                      selected_in_plan=len(selected_ids), selected_count=total)
        coverage = _coverage([library, catalog, os_info, calendar], len(candidates), len(candidates) - len(unknown),
                             reasons, period=[dates[0], dates[-1]] if dates else None)
        basis = dict(scope=scope, intent=intent, policy=policy, limits=limits, calendar=calendar,
                     os_snapshot=snapshot, parents=pairs, other_lineage_peaks=peaks,
                     selected_before=selected, considered=[row["id"] for row in decision["candidates"]],
                     preflight={key: value["decision_hash"] for key, value in preflights.items()})
        os_id = (snapshot or {}).get("id")
        if os_id and not db.scalar(_scope_query(M.SubmissionOsPoolSnapshot, account, region)
                                   .where(M.SubmissionOsPoolSnapshot.id == os_id).with_only_columns(M.SubmissionOsPoolSnapshot.id)):
            os_id = None
        row = M.RescueComboPlan(id=str(uuid4()), account_id=account, region=region, created_at=now, as_of=now,
                                cycle_id=cycle.id, cycle_revision=expected + 1, kind=kind, policy_revision=policy["revision"],
                                os_snapshot_id=os_id, input_hash=_hash("combo-input", basis), input_json=_encode(basis),
                                status="INCOMPLETE" if reasons else "COMPLETE", selected_count=len(selected_ids),
                                results_json=_encode(dict(os_snapshot=os_info, limits=limits, coverage=coverage,
                                                          candidates=decision["candidates"], selected_child_ids=selected_ids)))
        db.add(row)
        db.flush()
        event = self._audit(account, region, actor, now, "COMBO_PLAN", row.status, "Combo plan recorded.",
                            combo_plan_id=row.id, evidence=dict(cycle_id=cycle.id, cycle_revision=row.cycle_revision,
                            input_hash=row.input_hash, coverage=coverage, limits=limits, selected_child_ids=selected_ids,
                            preflight=list(preflights.values())))
        return self._combo_view(db, row), event, 201

    def _combo_view(self, db, row, *, detail=True):
        saved = _decode(row.results_json)
        candidates = saved.pop("candidates")
        if detail:
            saved["candidates"] = [self._candidate_view(db, row.account_id, row.region, item) for item in candidates]
        return dict(id=row.id, revision=1, region=row.region, cycle_id=row.cycle_id, cycle_revision=row.cycle_revision,
                    kind=row.kind, status=row.status, created_at=_iso(row.created_at), as_of=_iso(row.as_of),
                    input_hash=row.input_hash, policy_revision=row.policy_revision, brain_calls=0, **saved)

    def list_combo_plans(self, account_id, region, *, cycle_id=None, kind=None, status=None, limit=50, offset=0):
        region = history._region(region)
        cycle_id = history._uuid(cycle_id) if cycle_id is not None else None
        if kind is not None:
            _choice(kind, _PLANS, "combo kind")
        if status is not None:
            _choice(status, _COMPLETION, "status")
        with self._read(account_id, region) as db:
            rows, following = self._list(db, M.RescueComboPlan, account_id, region, limit, offset,
                                         cycle_id=cycle_id, kind=kind, status=status)
            return dict(items=[self._combo_view(db, row, detail=False) for row in rows], next_offset=following)

    def get_combo_plan(self, account_id, region, plan_id):
        region, plan_id = history._region(region), history._uuid(plan_id)
        with self._read(account_id, region) as db:
            return self._combo_view(db, _by_id(db, M.RescueComboPlan, account_id, region, plan_id))

    def list_combo_cycles(self, account_id, region, *, limit=50, offset=0):
        region = history._region(region)
        with self._read(account_id, region) as db:
            rows, following = self._list(db, M.RescueComboCycle, account_id, region, limit, offset)
            return dict(items=[dict(id=row.id, region=row.region, revision=row.revision, created_at=_iso(row.created_at),
                                    updated_at=_iso(row.updated_at), policy_revision=row.policy_revision,
                                    limits=_decode(row.limits_json), selected_count=row.selected_count) for row in rows],
                        next_offset=following)

    def preview_settings_study(self, account_id, region, *, study_id=None, **options):
        return self._execution.preview("settings", account_id, region, subject_id=study_id, **options)

    def create_settings_study(self, account_id, region, **options):
        return self._execution.create("settings", account_id, region, **options)

    def list_settings_studies(self, account_id, region, **filters):
        return self._execution.list("settings", account_id, region, **filters)

    def get_settings_study(self, account_id, region, study_id):
        return self._execution.detail("settings", account_id, region, study_id)

    def confirm_settings_study(self, account_id, region, study_id, **options):
        return self._execution.confirm("settings", account_id, region, study_id, **options)

    def run_settings_step(self, account_id, region, study_id, *, mode="NEXT", **options):
        _choice(mode, {"NEXT", "RECONCILE"}, "settings step mode")
        return self._execution.run_step("settings", account_id, region, study_id, mode=mode, **options)

    def reconcile_settings_study(self, account_id, region, study_id, **options):
        return self.run_settings_step(account_id, region, study_id, mode="RECONCILE", **options)

    def retry_settings_trial(self, account_id, region, study_id, *, trial_id, **options):
        return self._execution.run_step("settings", account_id, region, study_id, mode="RETRY",
                                        retry_ids=[trial_id], **options)

    def resume_settings_study(self, account_id, region, study_id, *, mode="NEXT", **options):
        return self.run_settings_step(account_id, region, study_id, mode=mode, **options)

    def close_settings_study(self, account_id, region, study_id, **options):
        return self._execution.close("settings", account_id, region, study_id, **options)

    def preview_robustness_params(self, account_id, region, *, audit_id=None, **options):
        return self._execution.preview("robustness", account_id, region, subject_id=audit_id, **options)

    def create_robustness_audit(self, account_id, region, **options):
        return self._execution.create("robustness", account_id, region, **options)

    def list_robustness_audits(self, account_id, region, **filters):
        return self._execution.list("robustness", account_id, region, **filters)

    def get_robustness_audit(self, account_id, region, audit_id):
        return self._execution.detail("robustness", account_id, region, audit_id)

    def confirm_robustness_audit(self, account_id, region, audit_id, **options):
        return self._execution.confirm("robustness", account_id, region, audit_id, **options)

    def run_robustness_step(self, account_id, region, audit_id, *, mode="NEXT", variant_ids=None, **options):
        return self._execution.run_step("robustness", account_id, region, audit_id, mode=mode,
                                        retry_ids=variant_ids, **options)

    def reconcile_robustness_audit(self, account_id, region, audit_id, **options):
        return self.run_robustness_step(account_id, region, audit_id, mode="RECONCILE", **options)

    def retry_robustness_variants(self, account_id, region, audit_id, *, variant_ids, **options):
        return self.run_robustness_step(account_id, region, audit_id, mode="RETRY", variant_ids=variant_ids, **options)

    def close_robustness_audit(self, account_id, region, audit_id, **options):
        return self._execution.close("robustness", account_id, region, audit_id, **options)

    def _resolve_candidate(self, db, account, region, reference, now):
        """Resolve a current executable candidate for handoff and execution previews."""
        kind, identifier = reference["kind"], reference["id"]
        library = self._snapshot(self._library_provider, db, account, region, now)
        alphas = self._alphas(library, account, region)
        revision, subject = 1, {}
        if kind == "ALPHA":
            candidate = self._find_alpha(alphas, identifier)
            if candidate["settings_verified"] is not True:
                raise _missing()
            selection = {"source": "021_LIBRARY", "alpha_id": identifier}
        elif kind == "SETTINGS_RESULT":
            study = _by_id(db, M.RescueSettingsStudy, account, region, identifier)
            candidate = self._settings_result(study, reference["candidate_id"])
            revision, subject = study.revision, {"study_id": study.id}
            selection = {"source": kind, "trial_id": reference["candidate_id"], "state": "COMPLETED"}
        else:
            combo_child = kind == "COMBO_CHILD"
            model = M.RescueComboPlan if combo_child else M.RescueClinicScan
            row = _by_id(db, model, account, region, identifier)
            result = _decode(row.results_json)
            choices = result["candidates"] if combo_child else result["results"].get("proposals", ())
            selected = set(result["selected_child_ids"]) if combo_child else {
                item["id"] for item in choices if item["status"] == "ELIGIBLE"
            }
            candidate = next((item for item in choices if item["id"] == reference["candidate_id"] and
                              item["id"] in selected and item["status"] == ("SELECTED" if combo_child else "ELIGIBLE")), None)
            if candidate is None:
                raise _missing()
            subject = {"combo_plan_id" if combo_child else "clinic_scan_id": row.id}
            selection = {"source": kind, "status": candidate["status"], "input_hash": row.input_hash,
                         "preflight": candidate.get("preflight")}
            if combo_child:
                selection["cycle_revision"] = row.cycle_revision
        settings = _settings(candidate.get("settings"), region)
        expression = candidate.get("expression")
        if settings is None or not _valid_expression(expression):
            raise _missing()
        alpha = next((item for item in alphas if item["alpha_id"] == candidate.get("alpha_id")
                      and item["expression"] == expression and item["settings_verified"] is True
                      and item["settings"] == settings), None)
        if kind == "ALPHA" and alpha is None:
            raise _missing()
        basis = fingerprint(expression, settings, scope=dict(account_id=account, region=region))
        return dict(id=_hash("handoff-candidate", [reference, basis]), expression=expression, settings=settings,
                    alpha_id=alpha["alpha_id"] if alpha else None, revision=revision, subject=subject,
                    selection=selection, fingerprint=basis, candidate_ref=alpha.get("candidate_ref") if alpha else None)

    @staticmethod
    def _settings_result(study, trial_id):
        """Resolve a completed logical entry from the execution checkpoint schema."""
        trials = _decode(study.trials_json)
        trial = trials.get(trial_id)
        if trial is None:
            trial = next((item for item in trials.values() if item.get("trial_id") == trial_id), None)
        if trial is None or trial.get("state") != "COMPLETED" or trial.get("expression", study.expression) != study.expression:
            raise _missing()
        outcome = trial.get("outcome") or {}
        return dict(expression=study.expression, settings=trial.get("settings"), alpha_id=outcome.get("alpha_id"))

    @staticmethod
    def _staging_target(db, account, region, alpha_id, delay):
        model = M.SubmissionStagingItem
        if not alpha_id or not inspect(db.connection()).has_table(model.__tablename__):
            return None
        return db.scalar(_scope_query(model, account, region).where(
            model.alpha_id == alpha_id, model.delay == delay, model.status == "STAGED",
        ).with_only_columns(model.id))

    def record_handoff(self, account_id, region, *, request_id, expected_revision, candidate_ref, purpose,
                       audit_id=None, actor_id=None, include_replay=False):
        region = history._region(region)
        reference = _reference(candidate_ref, _CANDIDATES)
        _choice(purpose, {"RESEARCH", "STAGING_REVIEW"}, "handoff purpose")
        audit_id = history._uuid(audit_id) if audit_id is not None else None

        def mutate(db, actor, now, expected):
            candidate = self._resolve_candidate(db, account_id, region, reference, now)
            _check_revision(candidate["revision"], expected)
            alpha_id, basis = candidate["alpha_id"], candidate["fingerprint"]
            audit = _by_id(db, M.RescueRobustnessAudit, account_id, region, audit_id) if audit_id else None
            if purpose == "STAGING_REVIEW" and (
                alpha_id is None or audit is None or audit.status != "SEALED" or audit.verdict != "PASS"
                or audit.fingerprint != basis or audit.sealed_at is None or audit.sealed_at > now
                or audit.expires_at is None or now >= audit.expires_at
            ):
                raise RescueTunerError("STATE_CONFLICT", "Staging review requires a verified Alpha and a current robustness PASS.")
            preflight = self._preflights(db, account_id, region, actor, [candidate]).get(candidate["id"])
            if not preflight or not preflight["eligible"]:
                raise RescueTunerError("PREFLIGHT_BLOCKED", "Current Preflight evidence blocks this handoff.",
                                       {"preflight": preflight})
            staging_id = (self._staging_target(db, account_id, region, alpha_id, candidate["settings"]["delay"])
                          if purpose == "STAGING_REVIEW" else None)
            links = history.record_link_eligibility(db, account_id, region, alpha_id=alpha_id,
                                                     staging_item_id=staging_id, preflight_run_id=preflight["run_id"])
            evidence = dict(candidate_ref=reference, fingerprint=basis, candidate_revision=candidate["revision"],
                            purpose=purpose, selection=candidate["selection"], preflight=preflight,
                            robustness_audit_id=audit_id, link_eligibility=links)
            status = "ELIGIBLE" if alpha_id else "NEEDS_SIMULATION"
            event = self._audit(account_id, region, actor, now, "HANDOFF_RECORDED", status, "Handoff recorded.",
                                evidence=evidence, alpha_id=alpha_id,
                                preflight_run_id=preflight["run_id"] if links["preflight_verified"] else None,
                                **candidate["subject"])
            return history.project_event(db, account_id, region, event), event, 201

        return self._command(account_id, region, actor_id, request_id, expected_revision, "HANDOFF_RECORDED",
                             reference, dict(purpose=purpose, audit_id=audit_id), mutate, include_replay=include_replay)

    def _resolve(self, db, account, region, evidence_ref, *, alpha_id=None):
        reference = _reference(evidence_ref, {
            "FIELD_CATALOG", "CATALOG_FIELD", "FIELD_AVAILABILITY", "SIM_RESULT", "SIMULATION_RESULT",
            "CHECK_BUNDLE", "ALPHA", "PREFLIGHT_RUN", "STAGING_ITEM", "CLINIC_SCAN", "COMBO_PLAN",
            "SETTINGS_STUDY", "ROBUSTNESS_AUDIT",
        })
        kind, identifier = reference["kind"], reference["id"]
        models = {"PREFLIGHT_RUN": M.QualityPreflightRun, "STAGING_ITEM": M.SubmissionStagingItem,
                  "CLINIC_SCAN": M.RescueClinicScan, "COMBO_PLAN": M.RescueComboPlan,
                  "SETTINGS_STUDY": M.RescueSettingsStudy, "ROBUSTNESS_AUDIT": M.RescueRobustnessAudit}
        if kind == "ALPHA":
            library = self._snapshot(self._library_provider, db, account, region, self._now())
            source = self._find_alpha(self._alphas(library, account, region), identifier)
            record = dict(verified=True, region=region, alpha_id=identifier, source=source.get("source"),
                          as_of=source.get("date"))
        elif kind in models:
            row = _by_id(db, models[kind], account, region, history._uuid(identifier))
            record = dict(verified=True, region=region, source=kind, as_of=_iso(row.created_at),
                          alpha_id=getattr(row, "alpha_id", None))
            if kind == "PREFLIGHT_RUN" and alpha_id is None:
                record["preflight_run_id"] = row.id
            if kind == "STAGING_ITEM" and row.status != "REMOVED":
                record["staging_item_id"] = row.id
        else:
            record = guards._local_evidence(db, account, reference)
        if (not record or record.get("verified") is not True or record.get("region") != region
                or (alpha_id is not None and record.get("alpha_id") != alpha_id)):
            raise _missing()
        return {**record, "reference": reference}

    @staticmethod
    def _history(call, *args, **kwargs):
        try:
            return call(*args, **kwargs)
        except history.HistoryError as exc:
            raise RescueTunerError(exc.code, exc.message, exc.details, status_code=exc.status_code) from exc

    def list_history(self, account_id, region, filters=None, limit=50, cursor=None, watermark=None):
        return self._history(history.list_history, self, account_id, region, filters, limit, cursor, watermark)

    def get_history_event(self, account_id, region, event_id):
        return self._history(history.get_history_event, self, account_id, region, event_id)

    def create_audit_correction(self, account_id, region, event_id, *, request_id, expected_revision, reason,
                                actor_id=None, evidence_ref=None, source="UI", include_replay=False):
        return self._history(history.create_audit_correction, self, account_id, region, event_id, request_id=request_id,
                             expected_revision=expected_revision, reason=reason, actor_id=actor_id,
                             evidence_ref=evidence_ref, source=source, include_replay=include_replay)

    def export_history(self, account_id, region, *, format, filters=None, watermark):
        return self._history(history.export_history, self, account_id, region, format=format, filters=filters,
                             watermark=watermark)
