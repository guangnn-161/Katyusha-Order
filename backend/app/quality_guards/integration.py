"""Adapters for trusted local schedulers using the shared quality guard service."""

from contextlib import nullcontext
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import inspect, select

from app.analytics.alpha_library import object_json
from app.db import models as M

from . import ast_dedup as ast
from .service import (
    QualityGuardsError, QualityGuardsService, _number, _settings,
    _SETTINGS_ALIASES, _SETTINGS_DEFAULTS, _SETTINGS_REQUIRED, _SETTINGS_VERSIONS,
)

BLOCKED = {"REJECT", "QUARANTINED"}
_TABLES = (M.QualityPreflightRun, M.QualityGuardAuditEvent, M.QualityGuardPolicy,
           M.QualityDeadCore, M.QualityFieldBlacklist)
_SETTINGS = _SETTINGS_REQUIRED | _SETTINGS_DEFAULTS.keys() | _SETTINGS_VERSIONS | _SETTINGS_ALIASES.keys()


def simulation_settings(raw):
    """Project a scheduler's settings onto the common simulation context."""
    return {key: value for key, value in raw.items() if key in _SETTINGS}


def candidate(candidate_id, expression, settings, *, slot_id=None, reference=None):
    row = {"candidate_id": str(candidate_id), "expression": expression,
           "settings": simulation_settings(settings), "planned_slot_id": slot_id or str(candidate_id)}
    if reference:
        row["candidate_ref"] = reference
    return row


def attempt_id(source, *parts):
    return str(uuid5(NAMESPACE_URL, repr(("katyusha-refinement", source, *parts))))


class BranchGuards:
    def __init__(self, source, *, account=None, sessions=None, db=None, identity_provider=None):
        self.source, self.db = source, db
        self.service = QualityGuardsService(sessions, identity_provider=identity_provider, initialize=False)
        self.identity = None
        try:
            identity = self.service.resolve_verified_account()
        except QualityGuardsError as error:
            if error.code != "AUTH_REQUIRED" or identity_provider is not None:
                raise
            return
        if account is not None and identity[0] != account:
            raise QualityGuardsError("AUTH_REQUIRED", "The scheduler account has changed.")
        with (nullcontext(db) if db is not None else self.service._sessions()) as session:
            schema = inspect(session.connection())
            if all(schema.has_table(model.__tablename__) for model in _TABLES):
                self.identity = identity

    def preflight(self, region, candidates):
        if not self.identity or not candidates:
            return {}
        account, actor = self.identity
        run = self.service.run_preflight(account, region, candidates=candidates, actor_id=actor,
                                         source=self.source, db=self.db)
        return {row["candidate_id"]: {**row, "preflight_run_id": run["id"]} for row in run["results"]}

    def complete(self, identifier, parent, child, *, metric_version):
        """Accept a measured local lineage pair in the same core and simulation context."""
        if not self.identity or not parent or not child:
            return
        account, actor = self.identity
        if any(item.get("account_id") != account or item.get("verified") is not True
               or not all(_number(item.get(key)) for key in ("sharpe", "fitness"))
               for item in (parent, child)):
            return
        if not (parent.get("expression") and child.get("expression")):
            return
        try:
            core = ast.core_hash(child["expression"])
            if ast.core_hash(parent["expression"]) != core:
                return
        except ast.FastExprSyntaxError:
            return
        before, after = (_settings(item["settings"]) for item in (parent, child))
        if not before["complete"] or before != after or parent.get("context") != child.get("context"):
            return
        settings = after["settings"]
        region = settings["region"]
        shared = {"account_id": account, "region": region, "core_hash": core, "verified": True,
                  "settings": settings, "context": child.get("context"), "metric_version": metric_version}

        def metrics(item):
            return {**shared, **{key: item[key] for key in ("sharpe", "fitness", "reference")}}

        return self.service.record_refinement_attempt(
            account, region, core_expression_or_hash=child["expression"], attempt_id=identifier,
            baseline_metrics=metrics(parent), observed_metrics=metrics(child), actor_id=actor,
            source=self.source, db=self.db,
        )

    def complete_simulation(self, identifier, parent_alpha, parent_expression, child_row, settings):
        """Resolve both metrics from the account-owned simulation ledger."""
        if (not self.identity or not parent_alpha or not child_row.get("alpha_id") or child_row.get("error")
                or child_row.get("coalesced") or parent_alpha == child_row["alpha_id"]):
            return
        account, _ = self.identity
        model = M.SimResult
        with self.service._sessions() as db:
            if not inspect(db.connection()).has_table(model.__tablename__):
                return
            query = select(model).filter_by(alpha_owner=account, region=settings["region"])
            observed = db.scalar(query.filter_by(alpha_id=child_row["alpha_id"], expression=child_row["expr"])
                                 .order_by(model.id).limit(1))
            if observed is None or _settings(object_json(observed.configuration_json)) != _settings(settings):
                return
            baseline = db.scalar(query.filter_by(alpha_id=parent_alpha, expression=parent_expression)
                                 .where(model.id < observed.id).order_by(model.id.desc()).limit(1))
            if baseline is None:
                return

            def evidence(row):
                return {"account_id": account, "verified": True, "expression": row.expression,
                        "settings": object_json(row.configuration_json), "reference": f"sim-result:{row.id}",
                        "sharpe": row.sharpe, "fitness": row.fitness}

            parent, child = evidence(baseline), evidence(observed)
        return self.complete(identifier, parent, child, metric_version="brain-is-v1")
