"""Snapshot, policy, and sealed preview services for the Osmosis allocator."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from email.utils import parsedate_to_datetime
import hashlib
import json
from math import isfinite
from typing import Protocol
from urllib.parse import quote
from uuid import uuid4

import requests
from sqlalchemy import select, text, update
from sqlalchemy.dialects.sqlite import insert

from app.db.models import OsmosisApplyJob, OsmosisPlan, OsmosisPolicyList, OsmosisSnapshot

from . import analytics, eligibility, optimizers
from .execution import _OsmosisExecution
from .history import _OsmosisHistory
from .planner import ORDER_VERSION, order_changes


_ERROR_STATUS = {
    "INVALID_REQUEST": 400,
    "INVALID_INPUT": 400, "AUTH_REQUIRED": 401, "FORBIDDEN": 403, "CAPTCHA_REQUIRED": 403,
    "NOT_FOUND": 404, "SNAPSHOT_CHANGED": 409, "SCOPE_LOCKED": 409, "HASH_MISMATCH": 409,
    "POLICY_CONFLICT": 409, "AMBIGUOUS_WRITE": 409, "INFEASIBLE_POOL": 422,
    "OPTIMIZER_FAILED": 422, "MISSING_BASELINE_PNL": 422, "ROLLBACK_UNSUPPORTED": 422,
    "PLAN_BLOCKED": 422, "RATE_LIMITED": 503, "BRAIN_UNAVAILABLE": 503,
}


class OsmosisServiceError(Exception):
    def __init__(
        self, error_code: str, detail: str, diagnostics: list[dict] | dict | None = None,
        *, status_code: int | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code: int = _ERROR_STATUS[error_code] if status_code is None else status_code
        self.error_code: str = error_code
        self.detail: str = detail
        self.diagnostics: list[dict] | dict | None = diagnostics


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _timestamp(value: str | datetime) -> datetime:
    if isinstance(value, str) and "T" in value:
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime):
        raise ValueError("Expected an ISO 8601 timestamp")
    return _utc(value)


def _iso(value: datetime) -> str:
    return _utc(value).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _nonfinite(_: str) -> None:
    raise ValueError("Nonfinite JSON number")


def _decimal(value: float | Decimal) -> str:
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError("Nonfinite JSON number")
    if not number:
        return "0"
    fixed = format(number, "f")
    return fixed.rstrip("0").rstrip(".") if "." in fixed else fixed


_SET_FIELDS = {
    "alpha_ids", "blacklist_ids", "protect_ids", "protected_ids", "candidate_alpha_ids",
    "cohort_ids", "eligible_ids", "baseline_ids", "fixed_ids", "support", "tags",
    "dataset_tags", "dataset", "hidden_sources", "reasons", "eligibility_reasons",
    "reason_codes", "missing", "fields",
}
_DATE_SETS = {
    "dates", "missing_dates", "observed_dates", "dropped_dates", "common_dates", "train_dates", "test_dates",
}
_SECRET_FIELDS = {
    "authorization", "proxyauthorization", "cookie", "cookies", "setcookie", "token", "accesstoken",
    "refreshtoken", "session", "sessionid", "sessiontoken", "sessioncookie", "password", "headers",
    "rawheaders", "apikey", "credentials",
}


def _dump(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _record_date(item, column: int):
    if isinstance(item, dict):
        return item.get("date")
    return item[column] if isinstance(item, list) and len(item) > column else None


def _canonical(value, field: str | None = None, date_column: int = 0):
    if isinstance(value, str):
        value.encode("utf-8", errors="strict")
        if field in {"as_of", "source_as_of", "created_at", "updated_at", "sealed_at"} and "T" in value:
            return _iso(_timestamp(value))
        return value
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, (float, Decimal)):
        return _decimal(value)
    if isinstance(value, datetime):
        return _iso(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        result = {}
        schema = value.get("schema")
        properties = schema.get("properties", ()) if isinstance(schema, dict) else ()
        column = next(
            (i for i, prop in enumerate(properties)
             if isinstance(prop, dict) and str(prop.get("name", "")).lower() == "date"), 0,
        )
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("JSON keys must be strings")
            key.encode("utf-8", errors="strict")
            field_name = "ordered_changes" if key == "changes" and value.get("order_version") == ORDER_VERSION else key
            result[key] = _canonical(item, field_name, column)
        if "dates" in result and isinstance(result.get("values"), list):
            # Parallel date and value arrays form a series and must move together.
            dates = [_canonical(day) for day in value["dates"]]
            if len(dates) == len(result["values"]):
                pairs = sorted(zip(dates, result["values"]), key=lambda pair: pair[0])
                result["dates"] = [day for day, _ in pairs]
                result["values"] = [number for _, number in pairs]
        return result
    if isinstance(value, (list, tuple)):
        items = [_canonical(item) for item in value]
        if field in _SET_FIELDS | _DATE_SETS and all(isinstance(item, (str, bool)) for item in items):
            return sorted(set(items), key=lambda item: (isinstance(item, str), item))
        if field in {"group_caps", "observed", "rule_overrides", "entries", "policy_conflicts", "changes", "scans"}:
            unique = {_dump(item): item for item in items}
            return [unique[key] for key in sorted(unique)]
        if field in {"daily", "cumulative", "records"}:
            dates = [_record_date(item, date_column) for item in items]
            if all(isinstance(day, str) for day in dates):
                return [item for _, item in sorted(zip(dates, items), key=lambda pair: pair[0])]
        return items
    raise ValueError(f"Unsupported JSON value: {type(value).__name__}")


def canonicalize_for_hash(obj):
    """Normalize a value or serialized JSON container under the D7 schema."""
    if isinstance(obj, str) and obj.lstrip().startswith(("{", "[", '"')):
        obj = json.loads(obj, object_pairs_hook=_unique_object, parse_float=Decimal, parse_constant=_nonfinite)
    return _canonical(obj)


def canonical_json_bytes(obj) -> bytes:
    return _dump(canonicalize_for_hash(obj)).encode("utf-8")


def sha256_canonical(obj) -> str:
    return hashlib.sha256(canonical_json_bytes(obj)).hexdigest()


def compute_snapshot_hash(
    account_id, scope_key, as_of, status, scope_state, eligibility, rules, coverage, pnl,
    correlation, official_metrics,
) -> str:
    return sha256_canonical({
        "kind": "osmosis_snapshot", "v": 1, "account_id": account_id, "scope_key": scope_key,
        "as_of": _timestamp(as_of), "status": status, "scope_state": scope_state,
        "eligibility": eligibility, "rules": rules, "coverage": coverage, "pnl": pnl,
        "correlation": correlation, "official_metrics": official_metrics,
    })


def compute_config_hash(account_id, scope_key, config_json) -> str:
    return sha256_canonical({
        "kind": "osmosis_config", "v": 1, "account_id": account_id, "scope_key": scope_key,
        "config": config_json,
    })


def compute_plan_hash(
    account_id, scope_key, action, snapshot_hash, config_hash, feasibility, allocation_json,
    target_state_json, rollback_plan_json,
) -> str:
    return sha256_canonical({
        "kind": "osmosis_plan", "v": 1, "account_id": account_id, "scope_key": scope_key,
        "action": action, "snapshot_hash": snapshot_hash, "config_hash": config_hash,
        "feasibility": feasibility, "allocation": allocation_json, "target_state": target_state_json,
        "rollback_plan": rollback_plan_json,
    })


def plan_snapshot_hash(snapshot: dict, config: dict) -> str:
    """Bind new Apply seals to Train PnL through config and keep the full snapshot seal separate."""
    if config.get("action") != "APPLY" or "train_pnl_hash" not in config:
        return snapshot["snapshot_hash"]
    return compute_snapshot_hash(
        snapshot["account_id"], snapshot["scope_key"], snapshot["as_of"], snapshot["status"],
        *(snapshot[key] if key != "pnl_json" else {} for key in _SNAPSHOT_OBJECTS),
    )


def parse_retry_after(value: str | int | float | None, now: datetime | None = None) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        seconds = Decimal(str(value))
    except InvalidOperation:
        try:
            deadline = _utc(parsedate_to_datetime(str(value)))
            seconds = Decimal(str((deadline - _utc(now or datetime.now(timezone.utc))).total_seconds()))
        except (TypeError, ValueError, OverflowError):
            return None
    return max(0, int(seconds.to_integral_value(rounding=ROUND_CEILING))) if seconds.is_finite() else None


class OsmosisBrainGateway(Protocol):
    def verify_account(self) -> str: ...
    def list_submitted(self, scope_key: str, *, hidden: bool) -> dict: ...
    def read_rules(self, scope_key: str) -> dict: ...
    def read_eligibility(self, alpha_id: str) -> dict: ...
    def read_pnl(
        self, alpha_id: str, *, window_start: str | None = None, window_end: str | None = None,
    ) -> dict: ...
    def read_correlation(self, scope_key: str, alpha_ids: list[str]) -> dict: ...
    def read_official_metrics(self, scope_key: str) -> dict: ...
    def read_scope_state(self, scope_key: str) -> dict: ...
    def patch_points(self, alpha_id: str, points: int | None) -> dict: ...


def _evidence(value, *, strip_secrets: bool = False):
    """Validate JSON evidence while retaining native numbers for the allocator."""
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("Evidence keys must be strings")
            name = "".join(char for char in key.lower() if char.isalnum())
            if name in _SECRET_FIELDS:
                if strip_secrets:
                    continue
                raise ValueError("Session material is disallowed in evidence")
            key.encode("utf-8", errors="strict")
            result[key] = _evidence(item, strip_secrets=strip_secrets)
        return result
    if isinstance(value, (list, tuple)):
        return [_evidence(item, strip_secrets=strip_secrets) for item in value]
    if isinstance(value, float) and not isfinite(value):
        raise ValueError("Nonfinite JSON number")
    if isinstance(value, str):
        value.encode("utf-8", errors="strict")
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, (date, Decimal)):
        return _canonical(value)
    raise ValueError("Invalid JSON evidence")


def _http_outcome(response) -> tuple[str, str | None]:
    status = response.status_code
    auth = response.headers.get("WWW-Authenticate", "").lower()
    if "captcha" in auth or status in (401, 403) and (
        "captcha" in response.text.lower() or "persona" in response.headers.get("Location", "").lower()
    ):
        return "CAPTCHA", "CAPTCHA_REQUIRED"
    if 200 <= status < 300:
        return "2XX", None
    if status == 401:
        return "AUTH", "AUTH_REQUIRED"
    if status == 429:
        return "RATE_LIMITED", "RATE_LIMITED"
    if status in (408, 425) or status >= 500 or 300 <= status < 400:
        return "AMBIGUOUS", "AMBIGUOUS_WRITE"
    return "REJECTED", "FORBIDDEN" if status == 403 else "INVALID_INPUT"


class AceOsmosisBrainGateway:
    """Borrow the verified Katyusha session and use a single-attempt transport."""

    _API = "https://api.worldquantbrain.com"

    def __init__(self, session_provider=None):
        if session_provider is None:
            from app.memetic.identity import verified_session

            session_provider = verified_session
        self._session_provider = session_provider
        self._scope = self._session = None
        self._summary_cache = {}

    def verify_account(self) -> str:
        try:
            scope, session = self._session_provider()
        except PermissionError:
            raise OsmosisServiceError("AUTH_REQUIRED", "A verified BRAIN session is required.") from None
        if self._scope is not None and (
            scope.account != self._scope.account or scope.session_epoch != self._scope.session_epoch
        ):
            raise OsmosisServiceError("AUTH_REQUIRED", "The verified BRAIN session changed.")
        self._scope, self._session = scope, session
        self._summary_cache.clear()
        return scope.account

    def _request(self, method: str, path: str, **kwargs):
        if self._session is None:
            self.verify_account()
        url = self._API + path
        prepared = self._session.prepare_request(requests.Request(method, url, **kwargs))
        options = self._session.merge_environment_settings(url, {}, False, None, None)
        # The borrowed session prepares authentication; its retry policies are bypassed.
        with requests.Session() as transport:
            return transport.send(prepared, timeout=20, allow_redirects=False, **options)

    def _get(self, path: str, **params) -> dict:
        try:
            response = self._request("GET", path, params=params)
            outcome, code = _http_outcome(response)
            if outcome != "2XX":
                return {"error_code": code if outcome != "AMBIGUOUS" else "BRAIN_UNAVAILABLE",
                        "retry_after_seconds": parse_retry_after(response.headers.get("Retry-After"))}
            payload = _evidence(response.json(), strip_secrets=True)
            if not isinstance(payload, dict):
                raise ValueError("Expected a JSON object")
            return payload
        except OsmosisServiceError as exc:
            return {"error_code": exc.error_code}
        except (requests.RequestException, ValueError):
            return {"error_code": "BRAIN_UNAVAILABLE"}

    def list_submitted(self, scope_key: str, *, hidden: bool) -> dict:
        items, pages, offset, expected = [], 0, 0, None
        while True:
            body = self._get(
                "/users/self/alphas", stage="OS", hidden="true" if hidden else "false",
                limit=50, offset=offset,
            )
            error = body.get("error_code")
            if error:
                return dict(items=items, complete=False, pages=pages, error_code=error,
                            reason="SCAN_REQUEST_FAILED", retry_after_seconds=body.get("retry_after_seconds"))
            page = body.get("results")
            count = body.get("count")
            pages += 1
            if (
                not isinstance(page, list) or any(not isinstance(item, dict) for item in page)
                or type(count) is not int or count < 0 or expected not in (None, count)
                or offset + len(page) > count or not page and offset < count
            ):
                return dict(items=items, complete=False, pages=pages, error_code="BRAIN_UNAVAILABLE",
                            reason="INVALID_PAGINATION")
            account = self._scope.account
            items.extend({**row, "account_id": row.get("account_id", account)} for row in page)
            offset += len(page)
            expected = count
            if offset == count:
                return dict(items=items, complete=True, pages=pages, error_code=None, reason=None)

    def _summary(self, scope_key: str) -> dict:
        if scope_key not in self._summary_cache:
            body = self._get("/users/self/osmosis/summary")
            scopes = body.get("scopes", {})
            scoped = scopes.get(scope_key) if isinstance(scopes, dict) else None
            if isinstance(scopes, list):
                scoped = next(
                    (row for row in scopes if isinstance(row, dict) and row.get("scope_key") == scope_key), None,
                )
            declared_scope = body.get("scope_key")
            if declared_scope is not None and declared_scope != scope_key:
                body = {}
            self._summary_cache[scope_key] = scoped if isinstance(scoped, dict) else body
        return self._summary_cache[scope_key]

    def read_rules(self, scope_key: str) -> dict:
        summary = self._summary(scope_key)
        if summary.get("error_code"):
            return summary
        rules = summary.get("rules", summary.get("limits", {}))
        if not isinstance(rules, dict):
            return {"error_code": "BRAIN_UNAVAILABLE"}
        return {**rules, "source": "BRAIN"}

    def read_eligibility(self, alpha_id: str) -> dict:
        data = self._get(f"/alphas/{quote(alpha_id, safe='')}")
        if not data.get("error_code"):
            data.setdefault("writable", data.get("status") in {"ACTIVE", "SUBMITTED"})
        return data

    def read_pnl(
        self, alpha_id: str, *, window_start: str | None = None, window_end: str | None = None,
    ) -> dict:
        params = {key: value for key, value in (("startDate", window_start), ("endDate", window_end))
                  if value is not None}
        data = self._get(f"/alphas/{quote(alpha_id, safe='')}/recordsets/pnl", **params)
        return data if data.get("error_code") else {"recordset": data, "source": "BRAIN"}

    def read_correlation(self, scope_key: str, alpha_ids: list[str]) -> dict:
        pairs, missing = {}, {}
        wanted = set(alpha_ids)
        for alpha_id in sorted(wanted):
            data = self._get(f"/alphas/{quote(alpha_id, safe='')}/correlations/self")
            rows = data.get("results", data.get("correlations", []))
            found = False
            for row in rows if isinstance(rows, list) else ():
                if not isinstance(row, dict):
                    continue
                peer = row.get("alpha_id", row.get("alphaId"))
                value = row.get("value", row.get("correlation"))
                if isinstance(peer, str) and peer in wanted and peer != alpha_id and type(value) in (int, float):
                    key = "|".join(sorted((alpha_id, peer)))
                    pairs.setdefault(key, {**row, "source": "platform"})
                    found = True
            if not found:
                missing[alpha_id] = data.get("error_code") or "NO_NATIVE_PAIR_EVIDENCE"
        return {"pairs": pairs, "missing_by_id": missing}

    def read_official_metrics(self, scope_key: str) -> dict:
        summary = self._summary(scope_key)
        if summary.get("error_code"):
            return summary
        metrics = summary.get("official_metrics", summary.get("metrics", summary))
        if not isinstance(metrics, dict):
            return {}
        result = {}
        for key, aliases in {
            "genius": ("genius", "geniusScore"), "daily_osmosis_rank": ("daily_osmosis_rank", "dailyOsmosisRank"),
            "cop": ("cop", "COP"),
        }.items():
            for alias in aliases:
                if alias in metrics:
                    metric = metrics[alias]
                    result[key] = {**(metric if isinstance(metric, dict) else {"value": metric}), "source": "BRAIN"}
                    break
        return result

    def read_scope_state(self, scope_key: str) -> dict:
        account_id = self.verify_account()
        return _read_scope_state(self, account_id, _scope_key(scope_key))

    def patch_points(self, alpha_id: str, points: int | None) -> dict:
        _identifier(alpha_id, "alpha_id")
        if points is not None and not _is_points(points):
            raise OsmosisServiceError("INVALID_INPUT", "Invalid native points.")
        status = retry_after = None
        try:
            self.verify_account()
        except OsmosisServiceError as exc:
            outcome, code = "AUTH", exc.error_code
        else:
            try:
                response = self._request("PATCH", f"/alphas/{quote(alpha_id, safe='')}", json={"osmosisPoints": points})
                status = response.status_code
                outcome, code = _http_outcome(response)
                retry_after = parse_retry_after(response.headers.get("Retry-After"))
            except requests.RequestException:
                outcome, code = "AMBIGUOUS", "AMBIGUOUS_WRITE"
        return dict(http_status=status, outcome=outcome, error_code=code,
                    retry_after_seconds=retry_after, raw_status=status,
                    definitively_rejected=outcome == "AUTH" and status is None)


def _identifier(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise OsmosisServiceError("INVALID_INPUT", f"{field} must be a nonempty string.")
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeError:
        raise OsmosisServiceError("INVALID_INPUT", f"{field} contains invalid Unicode.") from None
    return value


def _scope_key(value, *, allow_global: bool = False) -> str:
    if allow_global and value == "*":
        return value
    try:
        return eligibility.normalize_scope_key(value)
    except ValueError:
        raise OsmosisServiceError("INVALID_INPUT", "scope_key must use REGION/D<delay>.") from None


def _is_points(value) -> bool:
    return type(value) is int and 0 <= value < 2**63


def _diagnostic(code: str, stage: str, message: str, **fields) -> dict:
    return {"code": code, "stage": stage, "message": message, **fields}


def _read_scope_state(gateway: OsmosisBrainGateway, account_id: str, scope_key: str) -> dict:
    scans, rows, detail_by_id = [], [], {}
    groups_by_id = {}
    for hidden in (False, True):
        result = gateway.list_submitted(scope_key, hidden=hidden)
        scans.append({key: result.get(key) for key in ("complete", "pages", "error_code", "reason")})
        scans[-1]["hidden"] = hidden
        rows.append([])
        for item in result.get("items", ()):
            item = _evidence(item, strip_secrets=True)
            alpha_id = item.get("alpha_id", item.get("id"))
            if item.get("account_id") == account_id and isinstance(alpha_id, str) and alpha_id:
                settings = item.get("settings") or {}
                observed_scope = item.get("scope_key", f"{settings.get('region')}/D{settings.get('delay')}")
                try:
                    in_scope = eligibility.normalize_scope_key(observed_scope) == scope_key
                except ValueError:
                    in_scope = False
                if in_scope:
                    if alpha_id not in detail_by_id:
                        detail_by_id[alpha_id] = _evidence(gateway.read_eligibility(alpha_id), strip_secrets=True)
                    detail = detail_by_id[alpha_id]
                    if detail.get("error_code"):
                        item["eligibility_verified"] = False
                    else:
                        # Preserve each scan's own observations for conflict detection.
                        supplements = {key: value for key, value in detail.items() if key not in {
                            "id", "alpha_id", "account_id", "scope_key", "osmosisPoints",
                        }}
                        item = {**supplements, **item}
                    settings = item.get("settings") or {}
                    groups = {key: item.get(key, settings.get(key)) for key in _DIMENSIONS}
                    groups_by_id.setdefault(alpha_id, set()).add(canonical_json_bytes(groups))
            if item.get("osmosisPoints") is not None and not _is_points(item["osmosisPoints"]):
                item.pop("osmosisPoints")
            rows[-1].append(item)

    state = eligibility.merge_hidden_visible_scans(account_id, scope_key, *rows)
    scope_state = state["scope_state_json"]
    missing = sorted(alpha_id for alpha_id, row in scope_state.items() if row["points_present"] is not True)
    for alpha_id in missing:
        scope_state[alpha_id].pop("osmosis_points", None)
    coverage = {
        **state["coverage_json"], "scans": scans, "missing_points_ids": missing,
        "group_conflict_ids": sorted(alpha_id for alpha_id, groups in groups_by_id.items() if len(groups) > 1),
        "eligibility_errors": {
            alpha_id: detail["error_code"] for alpha_id, detail in detail_by_id.items() if detail.get("error_code")
        },
    }
    complete = (
        all(scan["complete"] is True and not scan["error_code"] and not scan["reason"] for scan in scans)
        and not state["has_conflicts"] and not coverage["group_conflict_ids"]
        and not missing and not coverage["missing_alpha_id_skipped"]
    )
    return {
        "scope_state_json": scope_state, "eligibility_json": state["eligibility_json"],
        "coverage_json": coverage, "rules_json": _evidence(gateway.read_rules(scope_key), strip_secrets=True),
        "complete": complete, "status": "COMPLETE" if complete else "PARTIAL",
        "points_by_id": _before_points(scope_state),
    }


def _before_points(scope_state: dict) -> dict:
    return {alpha_id: row["osmosis_points"] for alpha_id, row in sorted(scope_state.items())
            if row["points_present"] is True}


_SNAPSHOT_OBJECTS = (
    "scope_state_json", "eligibility_json", "rules_json", "coverage_json",
    "pnl_json", "correlation_json", "official_metrics_json",
)
_PLAN_METHODS = {
    "equal_weight", "shrinkage_max_sharpe", "min_variance", "risk_parity",
    "mixed_quality", "mdc", "inverse_vol", "greedy_sharpe",
}
_RULE_DEFAULTS = {
    "super_point_share": 0.22, "super_max_alpha_count": 6, "regular_min_point_share": 0.65,
}
_RULE_KEYS = {
    "total_points", "min_alphas", "max_alphas", "alpha_bounds", "type_bounds", "group_caps", *_RULE_DEFAULTS,
}
_CONFIG_DEFAULTS = {
    "step": 0.25, "shrinkage": 0.25, "mean_median_blend": 0.25, "reserve_share": 0.20,
    "fill_to_min_alpha_count": False, "bootstrap_seed": 23, "bootstrap_block_size": 5,
    "bootstrap_resamples": 1000, "min_obs_per_alpha": 100, "min_coverage": 0.85,
    "min_common_dates": 120, "cluster_corr_threshold": 0.60, "quality_temperature": 0.25,
    "quality_rank_decay": 0.5, "mdc_lambda": 1.0, "method_max_point_share": None,
    "window_years": 2,
}
_CONFIG_ALIASES = {
    "mean_shrinkage": "mean_median_blend", "seed": "bootstrap_seed",
    "min_observations": "min_obs_per_alpha", "min_common_days": "min_common_dates",
}
_DIMENSIONS = {"dataset", "dataset_tags", "neutralization", "family", "primary_field"}


def _share(value) -> bool:
    return type(value) in (int, float) and 0 <= value <= 1


def _flatten_rule(key: str, value) -> dict[tuple, int | float]:
    """Represent each constraint separately so a partial override keeps other bounds."""
    bounds = {}

    def collect(node, path, allowed):
        if not isinstance(node, dict) or node.keys() - allowed:
            raise ValueError("Invalid rule bounds")
        for bound, number in node.items():
            bounds[(*path, bound)] = number

    if key == "alpha_bounds":
        for alpha_id, limits in value.items():
            collect(limits, (alpha_id,), {"min", "max", "min_share", "max_share"})
    elif key == "type_bounds":
        for kind, limits in value.items():
            if kind not in {"REGULAR", "SUPER"} or limits.keys() - {"points", "alpha_count", "alpha_points"}:
                raise ValueError("Invalid type bounds")
            for name, bound in limits.items():
                allowed = {"min", "max"} if name == "alpha_count" else {"min", "max", "min_share", "max_share"}
                collect(bound, (kind, name), allowed)
    elif key == "group_caps":
        if not isinstance(value, list):
            raise ValueError("Group caps must be a list")
        seen = set()
        for cap in value:
            dimension, group = cap["dimension"], cap["group"]
            fields = cap.keys() - {"dimension", "group"}
            if dimension not in _DIMENSIONS or not isinstance(group, str) or not group or (
                fields not in ({"max_points"}, {"max_share"})
            ) or (dimension, group) in seen:
                raise ValueError("Invalid or duplicate group cap")
            seen.add((dimension, group))
            collect({field: cap[field] for field in fields}, (dimension, group), fields)
    else:
        bounds[(key,)] = value

    for path, number in bounds.items():
        bound = path[-1]
        is_share = bound.endswith("_share")
        if not (_share(number) if is_share else _is_points(number)) or bound == "total_points" and not number:
            raise ValueError("Invalid rule value")
    return bounds


def _merge_rule_override(key: str, observed, override, total_points: int | None):
    current = _flatten_rule(key, observed) if observed is not None else {}
    incoming = _flatten_rule(key, override)
    for path, value in incoming.items():
        if path not in current:
            continue
        bound = path[-1]
        if bound == "total_points":
            relaxes = value != current[path]  # Native total is an equality constraint.
        elif bound.startswith("min") or bound.startswith("regular_min"):
            relaxes = value < current[path]
        else:
            relaxes = value > current[path]
        if relaxes:
            raise ValueError(f"Override changes the verified constraint on {'.'.join(path)}")

    combined = {**current, **incoming}
    if key in {"alpha_bounds", "type_bounds"}:
        merged = {}
        for path, value in combined.items():
            branch = merged
            for part in path[:-1]:
                branch = branch.setdefault(part, {})
            branch[path[-1]] = value
        return merged
    if key == "group_caps":
        # Group caps may switch units only when the new bound is at least as tight.
        caps = {}
        for (dimension, group, bound), value in combined.items():
            caps.setdefault((dimension, group), {})[bound] = value
        result = []
        for (dimension, group), limits in sorted(caps.items()):
            if len(limits) == 2:
                if total_points is None:
                    raise ValueError("A group cap unit change requires total_points")
                old_bound = next(path[-1] for path in current if path[:2] == (dimension, group))
                new_bound = next(path[-1] for path in incoming if path[:2] == (dimension, group))
                share_points = int(Decimal(str(limits["max_share"])) * total_points)
                points = limits["max_points"]
                if (new_bound == "max_share" and share_points > points
                    or new_bound == "max_points" and points > share_points):
                    raise ValueError("Group cap override relaxes a verified limit")
                limits.pop(old_bound)
            result.append({"dimension": dimension, "group": group, **limits})
        return result
    return override


def _rule_inputs(raw: dict) -> list[dict]:
    if "observed" in raw:
        if not isinstance(raw["observed"], list):
            raise ValueError("Observed rules must be a list")
        return raw["observed"]
    normalized = raw.get("normalized", raw.get("effective_rules", raw.get("bounds", raw)))
    if not isinstance(normalized, dict):
        raise ValueError("Normalized rules must be an object")
    sources = raw.get("provenance") or {}
    default_source = {"source": raw.get("source", "SNAPSHOT"), "version": raw.get("version"),
                      "as_of": raw.get("as_of")}
    return [{"key": key, "value": value, "raw_value": value, "provenance": sources.get(key, default_source)}
            for key, value in normalized.items() if key in _RULE_KEYS]


def _resolve_rules(raw: dict, override_inputs) -> tuple[dict, list[dict], list[dict], list[dict]]:
    rules, provenance, diagnostics, overrides = {}, [], [], []
    try:
        for evidence in _rule_inputs(raw):
            key = evidence["key"]
            if key not in _RULE_KEYS or evidence.get("value") is None or evidence.get("verified") is False:
                continue
            if key in rules:
                raise ValueError(f"Conflicting source evidence for {key}")
            _flatten_rule(key, evidence["value"])
            rules[key] = evidence["value"]
            provenance.append(evidence)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        diagnostics.append(_diagnostic("INVALID_RULES", "rules", str(exc)))

    if isinstance(override_inputs, dict):
        override_inputs = [{"key": key, **value} if isinstance(value, dict) else {"key": key}
                           for key, value in override_inputs.items()]
    if not isinstance(override_inputs, list):
        diagnostics.append(_diagnostic("INVALID_RULE_OVERRIDE", "rules", "Rule overrides must be a list."))
        override_inputs = []
    seen = set()
    ordered = sorted(override_inputs, key=lambda entry: not isinstance(entry, dict) or entry.get("key") != "total_points")
    for entry in ordered:
        key = entry.get("key") if isinstance(entry, dict) else None
        try:
            if key not in _RULE_KEYS or key in seen or entry.get("confirmed") is not True or (
                not isinstance(entry.get("source"), str) or not entry["source"].strip()
            ):
                raise ValueError("Each override must identify one rule, include a source, and be confirmed")
            seen.add(key)
            rules[key] = _merge_rule_override(key, rules.get(key), entry["value"], rules.get("total_points"))
            overrides.append(entry)
            provenance.append({
                "key": key, "value": rules[key], "raw_value": entry["value"],
                "provenance": {"source": entry["source"], "confirmed": True},
            })
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            diagnostics.append(_diagnostic("INVALID_RULE_OVERRIDE", "rules", str(exc), rule=key))

    for key, value in _RULE_DEFAULTS.items():
        if key not in rules:
            rules[key] = value
            provenance.append({"key": key, "value": value, "raw_value": None, "provenance": {"source": "DEFAULT"}})
    for key in ("total_points", "min_alphas"):
        if key not in rules:
            diagnostics.append(_diagnostic("MISSING_REQUIRED_RULE", "rules", f"Missing {key}.", rule=key))
    return rules, provenance, overrides, diagnostics


def _config_parameters(request: dict) -> dict:
    params = dict(_CONFIG_DEFAULTS)
    supplied = {}
    for key, value in request.items():
        name = _CONFIG_ALIASES.get(key, key)
        if name in _CONFIG_DEFAULTS:
            if name in supplied and supplied[name] != value:
                raise ValueError(f"Conflicting values for {name}")
            supplied[name] = value
        elif name not in {"method", "rule_overrides", "window", "window_start", "window_end"}:
            raise ValueError(f"Unknown preview option: {key}")
    for name, value in supplied.items():
        default = params[name]
        if type(default) is bool:
            valid = type(value) is bool
        elif type(default) is int:
            valid = _is_points(value) and (name == "bootstrap_seed" or value > 0)
        elif name in {"quality_temperature", "mdc_lambda"}:
            valid = type(value) in (int, float) and isfinite(value) and value >= 0
        else:
            valid = _share(value) or (name == "method_max_point_share" and value is None)
        if not valid:
            raise ValueError(f"Invalid preview option: {name}")
        params[name] = value
    if params["method_max_point_share"] is None:
        del params["method_max_point_share"]
    params["mean_shrinkage"] = params["mean_median_blend"]
    params["seed"] = params["bootstrap_seed"]
    return params


def resolve_effective_rules_and_config(snapshot_row, policy_resolved, request_config, action) -> tuple[dict, dict, list[dict]]:
    """Resolve and pin the sourced rules, active policy, and every fit parameter."""
    try:
        request = _evidence({} if request_config is None else request_config)
        if not isinstance(request, dict):
            raise ValueError("Preview config must be an object")
        params = _config_parameters(request)
        window = request.get("window", {})
        if not isinstance(window, dict) or window.keys() - {"start", "end"}:
            raise ValueError("Invalid PnL window")
        for name in ("start", "end"):
            value = request.get(f"window_{name}", window.get(name))
            if value is not None:
                params[f"window_{name}"] = date.fromisoformat(value).isoformat()
    except (TypeError, ValueError, OverflowError) as exc:
        raise OsmosisServiceError("INVALID_INPUT", str(exc)) from None

    raw = snapshot_row["rules_json"] if isinstance(snapshot_row, Mapping) else snapshot_row.rules_json
    if isinstance(raw, str):
        raw = json.loads(raw)
    rules, provenance, overrides, diagnostics = _resolve_rules(raw, request.get("rule_overrides", []))
    policy = {**policy_resolved, "entries": [entry for entry in policy_resolved.get("entries", []) if entry["active"]]}
    policy["version"] = sha256_canonical(policy)
    config = {
        **params, "action": action, "method": request.get("method"), "algorithm_version": "023.1",
        "effective_rules": rules, "rule_provenance": provenance, "rule_overrides": overrides,
        "policy": policy, "parameters": params, "manifest": None, "window": None,
        "pace": {"min_interval_seconds": 0}, "parent_context": None,
    }
    return rules, config, diagnostics


def _serialize(row) -> dict:
    result = {}
    for column in row.__table__.columns:
        key = column.name
        value = getattr(row, key)
        if value is not None and key.endswith("_json"):
            value = json.loads(value)
        elif isinstance(value, datetime):
            value = _iso(value)
        result[key] = value
    return result


def _validate_snapshot_objects(payload: dict, account_id: str, scope_key: str) -> dict:
    objects = {}
    for key in _SNAPSHOT_OBJECTS:
        if not isinstance(payload.get(key), dict):
            raise ValueError(f"{key} must be a JSON object")
        objects[key] = _evidence(payload[key])

    complete = payload["status"] == "COMPLETE"
    scope_state = objects["scope_state_json"]
    for alpha_id, row in scope_state.items():
        if not alpha_id.strip() or not isinstance(row, dict) or type(row.get("points_present")) is not bool:
            raise ValueError("Each alpha needs an ID and points_present flag")
        if row.get("account_id", account_id) != account_id or row.get("scope_key", scope_key) != scope_key:
            raise ValueError("Snapshot alpha identity or scope does not match")
        known = row["points_present"]
        if known != ("osmosis_points" in row) or complete and not known:
            raise ValueError("Snapshot points are inconsistent with points_present or completeness")
        points = row.get("osmosis_points")
        if points is not None and not _is_points(points):
            raise ValueError("Native points must be a nonnegative integer or null")
        if "type" in row and row["type"] not in ("REGULAR", "SUPER"):
            raise ValueError("Invalid snapshot alpha type")
        if "hidden_sources" in row and (not isinstance(row["hidden_sources"], list) or
                                       any(type(hidden) is not bool for hidden in row["hidden_sources"])):
            raise ValueError("Invalid snapshot hidden sources")

    entries = objects["eligibility_json"]
    for alpha_id, row in entries.items():
        if alpha_id not in scope_state or not isinstance(row, dict) or (
            "writable" in row and type(row["writable"]) is not bool
        ):
            raise ValueError("Invalid snapshot eligibility entry")
    coverage = objects["coverage_json"]
    if complete and (coverage.get("conflicts") or coverage.get("has_conflicts")):
        raise ValueError("A complete snapshot cannot contain scan conflicts")
    if "scans" in coverage:
        scans = coverage["scans"]
        if not isinstance(scans, list) or any(
            not isinstance(scan, dict) or type(scan.get("hidden")) is not bool
            or type(scan.get("complete")) is not bool for scan in scans
        ):
            raise ValueError("Invalid snapshot scan coverage")
        if complete and (
            len(scans) != 2 or {scan["hidden"] for scan in scans} != {False, True}
            or any(not scan["complete"] or scan.get("error_code") or scan.get("reason") for scan in scans)
        ):
            raise ValueError("A complete snapshot requires both scans to succeed")
    return objects


class OsmosisService(_OsmosisExecution, _OsmosisHistory):
    """Capture snapshots, seal allocation plans, and execute confirmed jobs."""

    def __init__(self, session_factory, gateway: OsmosisBrainGateway | None = None, clock=None):
        self._session_factory = session_factory
        self._gateway = gateway
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _now(self) -> datetime:
        return _utc(self._clock()).replace(tzinfo=None)

    def _save_snapshot(self, account_id, scope_key, as_of, status, source, objects, expected_hash=None) -> dict:
        snapshot_hash = compute_snapshot_hash(
            account_id, scope_key, as_of, status, *(objects[key] for key in _SNAPSHOT_OBJECTS),
        )
        if expected_hash is not None and expected_hash != snapshot_hash:
            raise OsmosisServiceError("HASH_MISMATCH", "The imported snapshot hash does not match.", status_code=422)
        row = OsmosisSnapshot
        with self._session_factory() as db, db.begin():
            db.execute(insert(row).values(
                id=str(uuid4()), account_id=account_id, scope_key=scope_key,
                as_of=_utc(as_of).replace(tzinfo=None), status=status, source=source, created_at=self._now(),
                snapshot_hash=snapshot_hash, **{key: _dump(value) for key, value in objects.items()},
            ).on_conflict_do_nothing(index_elements=[row.account_id, row.scope_key, row.snapshot_hash]))
            return _serialize(db.scalars(select(row).where(
                row.account_id == account_id, row.scope_key == scope_key, row.snapshot_hash == snapshot_hash,
            )).one())

    def capture_snapshot(
        self, account_id: str, scope_key: str, *, include_pnl: bool = True, include_correlations: bool = True,
    ) -> dict:
        _identifier(account_id, "account_id")
        scope_key = _scope_key(scope_key)
        gateway = self._gateway if self._gateway is not None else AceOsmosisBrainGateway()
        if gateway.verify_account() != account_id:
            raise OsmosisServiceError("AUTH_REQUIRED", "The verified BRAIN account changed.")
        as_of = self._now()
        state = _read_scope_state(gateway, account_id, scope_key)
        alpha_ids = sorted(state["scope_state_json"])
        state["pnl_json"] = (
            {alpha_id: gateway.read_pnl(alpha_id) for alpha_id in alpha_ids} if include_pnl else {}
        )
        state["correlation_json"] = (
            gateway.read_correlation(scope_key, alpha_ids) if include_correlations else {}
        )
        state["official_metrics_json"] = gateway.read_official_metrics(scope_key)
        objects = {key: _evidence(state[key], strip_secrets=True) for key in _SNAPSHOT_OBJECTS}
        return self._save_snapshot(account_id, scope_key, as_of, state["status"], "LIVE", objects)

    def import_snapshot(self, account_id: str, payload: dict) -> dict:
        _identifier(account_id, "account_id")
        try:
            allowed = {"id", "created_at", "source", "status", "account_id", "scope_key",
                       "as_of", "snapshot_hash", *_SNAPSHOT_OBJECTS}
            if not isinstance(payload, dict) or payload.keys() - allowed:
                raise ValueError("Invalid snapshot fields")
            if payload.get("account_id") != account_id:
                raise OsmosisServiceError("FORBIDDEN", "The snapshot belongs to a different account.")
            scope_key = _scope_key(payload.get("scope_key"))
            if payload["scope_key"] != scope_key:
                raise ValueError("Snapshot scope_key must be canonical")
            as_of = _timestamp(payload.get("as_of"))
            status = payload.get("status")
            if status not in ("COMPLETE", "PARTIAL") or payload.get("source", "IMPORT") not in ("LIVE", "IMPORT"):
                raise ValueError("Invalid snapshot status or source")
            objects = _validate_snapshot_objects(payload, account_id, scope_key)
            expected = payload.get("snapshot_hash")
            if "snapshot_hash" in payload and not isinstance(expected, str):
                raise OsmosisServiceError("HASH_MISMATCH", "Invalid imported snapshot hash.", status_code=422)
            return self._save_snapshot(account_id, scope_key, as_of, status, "IMPORT", objects, expected)
        except (TypeError, ValueError, OverflowError) as exc:
            raise OsmosisServiceError("INVALID_INPUT", str(exc)) from None

    def list_snapshots(
        self, account_id: str, scope_key: str | None = None, status: str | None = None, limit: int = 50,
    ) -> list[dict]:
        _identifier(account_id, "account_id")
        if status not in (None, "COMPLETE", "PARTIAL") or type(limit) is not int or limit < 1:
            raise OsmosisServiceError("INVALID_INPUT", "Invalid snapshot filter or limit.")
        row = OsmosisSnapshot
        columns = (row.id, row.account_id, row.scope_key, row.status, row.source,
                   row.as_of, row.created_at, row.snapshot_hash)
        query = select(*columns).where(row.account_id == account_id)
        if scope_key is not None:
            query = query.where(row.scope_key == _scope_key(scope_key))
        if status is not None:
            query = query.where(row.status == status)
        query = query.order_by(row.as_of.desc(), row.created_at.desc(), row.id).limit(limit)
        with self._session_factory() as db:
            return [
                {key: _iso(value) if isinstance(value, datetime) else value for key, value in item.items()}
                for item in db.execute(query).mappings()
            ]

    def _get_owned(self, model, account_id: str, entity_id: str) -> dict:
        with self._session_factory() as db:
            row = db.scalars(select(model).where(model.id == entity_id, model.account_id == account_id)).one_or_none()
            if row is None:
                raise OsmosisServiceError("NOT_FOUND", "Osmosis record was not found.")
            return _serialize(row)

    def get_snapshot(self, account_id: str, snapshot_id: str) -> dict:
        return self._get_owned(OsmosisSnapshot, account_id, snapshot_id)

    def get_plan(self, account_id: str, plan_id: str) -> dict:
        plan = self._get_owned(OsmosisPlan, account_id, plan_id)
        allocation = plan["allocation_json"]
        if plan["status"] == "SEALED" and "order_version" not in allocation:
            try:
                allocation["execution_order"] = order_changes(
                    allocation["before"], plan["target_state_json"],
                    native_cap=plan["config_json"]["effective_rules"].get("total_points"),
                )
            except (KeyError, ValueError):
                pass  # Keep historic seals readable even when their totals fail the current cap.
        return plan

    @staticmethod
    def _policies(db, account_id: str, scope_key: str, include_inactive: bool) -> dict:
        row = OsmosisPolicyList
        query = select(row).where(row.account_id == account_id, row.scope_key.in_(("*", scope_key)))
        if not include_inactive:
            query = query.where(row.active.is_(True))
        entries = [_serialize(item) for item in db.scalars(query.order_by(row.scope_key, row.policy_kind, row.alpha_id))]
        if scope_key == "*":
            # Global rows are the only rows in this result and apply to any concrete scope.
            resolved = eligibility.resolve_policy_sets(entries, "GLOBAL/D0")
        else:
            resolved = eligibility.resolve_policy_sets(entries, scope_key)
        return {"account_id": account_id, "scope_key": scope_key, "entries": entries,
                **resolved, "conflicts": resolved["policy_conflicts"]}

    def get_policies(
        self, account_id: str, scope_key: str | None = None, include_inactive: bool = False,
    ) -> dict:
        _identifier(account_id, "account_id")
        scope_key = "*" if scope_key is None else _scope_key(scope_key, allow_global=True)
        with self._session_factory() as db:
            return self._policies(db, account_id, scope_key, include_inactive)

    def upsert_policies(self, account_id: str, scope_key: str, entries: list[dict]) -> dict:
        _identifier(account_id, "account_id")
        scope_key = _scope_key(scope_key, allow_global=True)
        changes = {}
        if not isinstance(entries, list):
            raise OsmosisServiceError("INVALID_INPUT", "Policy entries must be a list.")
        for entry in entries:
            if not isinstance(entry, dict) or entry.keys() - {"scope_key", "policy_kind", "alpha_id", "reason", "active"}:
                raise OsmosisServiceError("INVALID_INPUT", "Invalid policy entry fields.")
            if _scope_key(entry.get("scope_key", scope_key), allow_global=True) != scope_key:
                raise OsmosisServiceError("INVALID_INPUT", "Policy entry scope does not match the request.")
            kind = entry.get("policy_kind")
            alpha_id = _identifier(entry.get("alpha_id"), "alpha_id")
            reason, active = entry.get("reason"), entry.get("active", True)
            if kind not in ("BLACKLIST", "PROTECT") or type(active) is not bool or (
                reason is not None and not isinstance(reason, str)
            ):
                raise OsmosisServiceError("INVALID_INPUT", "Invalid policy entry.")
            try:
                reason = _evidence(reason)
            except ValueError:
                raise OsmosisServiceError("INVALID_INPUT", "Policy reason contains invalid Unicode.") from None
            key = (kind, alpha_id)
            if key in changes:
                raise OsmosisServiceError("INVALID_INPUT", "Duplicate policy entry.")
            changes[key] = (reason, active)

        with self._session_factory() as db, db.begin():
            db.execute(text("BEGIN IMMEDIATE"))
            job = OsmosisApplyJob
            active_dispatch = select(job.id).where(
                job.account_id == account_id, job.status.in_(("RUNNING", "VERIFYING")),
            )
            if scope_key != "*":
                active_dispatch = active_dispatch.where(job.scope_key == scope_key)
            holding_job_id = db.scalar(active_dispatch.limit(1)) if changes else None
            if holding_job_id is not None:
                raise OsmosisServiceError("SCOPE_LOCKED", "A dispatch is active in the affected scope.",
                                         {"holding_job_id": holding_job_id})
            row = OsmosisPolicyList
            now = self._now()
            for (kind, alpha_id), (reason, active) in changes.items():
                statement = insert(row).values(
                    id=str(uuid4()), account_id=account_id, scope_key=scope_key, policy_kind=kind,
                    alpha_id=alpha_id, reason=reason, active=active, created_at=now, updated_at=now,
                )
                db.execute(statement.on_conflict_do_update(
                    index_elements=[row.account_id, row.scope_key, row.policy_kind, row.alpha_id],
                    set_={"reason": reason, "active": active, "updated_at": now},
                    where=row.reason.is_distinct_from(reason) | row.active.is_distinct_from(active),
                ))
            return self._policies(db, account_id, scope_key, include_inactive=True)

    def _save_plan(self, snapshot: dict, config: dict, allocation: dict, feasibility: str, target=None) -> str:
        account_id, scope_key = snapshot["account_id"], snapshot["scope_key"]
        plan_id, now = str(uuid4()), self._now()
        sealed = feasibility == "FEASIBLE"
        rollback = None
        if sealed:
            rollback = {
                "origin_job_id": None, "restore_state": allocation["before"],
                "candidate_alpha_ids": sorted(change["alpha_id"] for change in allocation["changes"]),
                "assumptions": ["RECONCILED_READBACK_REQUIRED", "NATIVE_RESTORE_MUST_BE_SUPPORTED"],
            }
        config_hash = compute_config_hash(account_id, scope_key, config)
        plan_hash = compute_plan_hash(
            account_id, scope_key, config["action"], plan_snapshot_hash(snapshot, config), config_hash,
            feasibility, allocation, target, rollback,
        )
        with self._session_factory() as db, db.begin():
            db.add(OsmosisPlan(
                id=plan_id, account_id=account_id, scope_key=scope_key, snapshot_id=snapshot["id"],
                action=config["action"], method=config["method"], snapshot_hash=snapshot["snapshot_hash"],
                status="SEALED" if sealed else "BLOCKED", feasibility=feasibility,
                config_hash=config_hash, plan_hash=plan_hash, config_json=_dump(config),
                allocation_json=_dump(allocation), target_state_json=_dump(target) if sealed else None,
                rollback_plan_json=_dump(rollback) if sealed else None, comparison_report_json=None,
                created_at=now, sealed_at=now if sealed else None,
            ))
        return plan_id

    def _attach_comparison(self, account_id: str, plan_id: str, report: dict) -> None:
        with self._session_factory() as db, db.begin():
            db.execute(update(OsmosisPlan).where(
                OsmosisPlan.id == plan_id, OsmosisPlan.account_id == account_id,
                OsmosisPlan.comparison_report_json.is_(None),
            ).values(comparison_report_json=_dump(report)))

    def _preview_inputs(self, account_id, snapshot_id, action, method, request):
        snapshot = self.get_snapshot(account_id, snapshot_id)
        policy = self.get_policies(account_id, snapshot["scope_key"])
        if request is not None and not isinstance(request, dict):
            raise OsmosisServiceError("INVALID_INPUT", "Preview config must be an object.")
        rules, config, blockers = resolve_effective_rules_and_config(
            snapshot, policy, {**(request or {}), "method": method}, action,
        )
        if snapshot["status"] != "COMPLETE":
            blockers.insert(0, _diagnostic("SNAPSHOT_PARTIAL", "snapshot", "A complete snapshot is required."))
        if snapshot["rules_json"].get("error_code") or snapshot["coverage_json"].get("eligibility_errors"):
            blockers.append(_diagnostic("SNAPSHOT_PARTIAL", "snapshot", "Rules and write eligibility must be verified."))
        before = _before_points(snapshot["scope_state_json"])
        allocation = {
            "shortlist": [], "before": before, "changes": [], "post_checks": [],
            "diagnostics": [*blockers, *policy["policy_conflicts"]],
        }
        return snapshot, policy, rules, config, blockers, allocation

    def preview_apply_plan(
        self, account_id: str, snapshot_id: str, method: str, config: dict | None = None,
    ) -> dict:
        if not isinstance(method, str) or method not in _PLAN_METHODS:
            raise OsmosisServiceError("INVALID_INPUT", "Unknown Osmosis allocation method.")
        snapshot, policy, rules, config, blockers, allocation = self._preview_inputs(
            account_id, snapshot_id, "APPLY", method, config,
        )
        scope_state, eligible = snapshot["scope_state_json"], snapshot["eligibility_json"]
        pnl = manifest = None
        evidence, theoretical, cells, exploratory = {}, {}, [], []
        target = equal_target = None
        feasibility = "BLOCKED"
        if not blockers:
            try:
                pnl = analytics.build_pnl_manifest(scope_state, eligible, snapshot["pnl_json"], snapshot["as_of"], config)
            except (ArithmeticError, KeyError, TypeError, ValueError) as exc:
                raise OsmosisServiceError("INVALID_INPUT", f"Invalid PnL manifest inputs: {exc}") from None
            manifest = pnl["manifest"]
            config.update(
                manifest=manifest, train_end_date=manifest["train_end_date"],
                train_pnl_hash=sha256_canonical(pnl["train_pnl_by_id"]),
                window={"start": manifest["window_start"], "end": manifest["window_end"]},
                window_start=manifest["window_start"], window_end=manifest["window_end"],
            )
            blockers.extend(manifest["blockers"])
            allocation["diagnostics"].extend(manifest["blockers"])

        if not blockers:
            cohort = manifest["cohort_ids"]
            evidence = eligibility.compute_pairwise_correlations(
                cohort, pnl["train_pnl_by_id"], snapshot["correlation_json"], eligible, manifest["train_end_date"],
            )
            selection = eligibility.select_candidates(
                cohort, scope_state, eligible, manifest["train_dates"], pnl["train_pnl_by_id"],
                evidence, policy, {**config, **rules},
            )
            selected = selection["selected_ids"]
            exploratory = selection["exploratory_reasons"]
            fit_args = (
                cohort, selected, selection["fixed_ids"], scope_state, eligible, pnl["train_pnl_matrix"],
                selection["quality_by_id"], evidence["pairs"], selection["clusters"], policy, rules, config,
            )
            result = optimizers.compute_allocation_plan(method, *fit_args)
            feasibility, target = result["feasibility"], result["target_state_json"]
            allocation.update(result["allocation_json"])
            allocation["shortlist"] = selected
            allocation["diagnostics"] = [*result["diagnostics"], *policy["policy_conflicts"]]
            theoretical = {alpha_id: 1 / len(selected) for alpha_id in selected}
            equal = result if method == "equal_weight" else optimizers.compute_allocation_plan("equal_weight", *fit_args)
            equal_target = equal["target_state_json"]
            cells = analytics.fit_sensitivity_grid(method, *fit_args)
            allocation["train_evidence"] = {
                "selection": selection, "correlation": evidence, "theoretical_equal_weights": theoretical,
                "feasible_equal_target": equal_target, "feasible_equal_diagnostics": equal["diagnostics"],
                "sensitivity": cells,
            }

        plan_id = self._save_plan(snapshot, config, allocation, feasibility, target)
        # The analytics helper returns both partitions; only the committed plan may use Test values.
        report = {
            "report_kind": "historical_pnl_estimate", "blockers": allocation["diagnostics"],
            "official_metrics": {"provenance": "BRAIN", "metrics": snapshot["official_metrics_json"]},
        }
        if manifest is not None:
            try:
                report = analytics.evaluate_comparison_report(
                    allocation, target, theoretical, equal_target, allocation["before"], cells, manifest,
                    pnl["train_pnl_matrix"] if not blockers else None,
                    pnl["test_pnl_matrix"] if not blockers else None,
                    scope_state, eligible, evidence, snapshot["official_metrics_json"], config, exploratory,
                )
            except (ArithmeticError, KeyError, TypeError, ValueError):
                report["missing_reasons"] = ["COMPARISON_UNAVAILABLE"]
        report["provenance"] = {"manifest": manifest, "correlation_by_pair": evidence.get("pairs", {})}
        self._attach_comparison(account_id, plan_id, report)
        return self.get_plan(account_id, plan_id)

    def preview_clear_plan(self, account_id: str, snapshot_id: str, config: dict | None = None) -> dict:
        snapshot, policy, rules, config, blockers, allocation = self._preview_inputs(
            account_id, snapshot_id, "CLEAR", None, config,
        )
        target = None
        if not blockers:
            target = dict(allocation["before"])
            protected = set(policy["protect_ids"])
            frozen = protected.intersection(target) | {
                alpha_id for alpha_id in target
                if snapshot["eligibility_json"].get(alpha_id, {}).get("writable") is not True
            }
            for alpha_id in target.keys() - frozen:
                target[alpha_id] = None
            try:
                order = order_changes(allocation["before"], target, native_cap=rules["total_points"], frozen=frozen)
            except ValueError as exc:
                issue = _diagnostic("PLAN_BLOCKED", "ordering", "The scope cannot be safely cleared.", reason=str(exc))
                blockers.append(issue)
                allocation["diagnostics"].append(issue)
            else:
                allocation.update(
                    **order, remaining_points_total=order["total_target"],
                    protected_points_total=sum(target.get(alpha_id) or 0 for alpha_id in protected),
                    protected_ids=sorted(protected), no_op=not order["changes"],
                )
        plan_id = self._save_plan(snapshot, config, allocation, "BLOCKED" if blockers else "FEASIBLE", target)
        return self.get_plan(account_id, plan_id)
