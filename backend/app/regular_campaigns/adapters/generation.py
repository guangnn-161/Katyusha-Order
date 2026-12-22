"""Proposal-only paths. External records are read from the trusted local source provider."""
from datetime import datetime
from decimal import Decimal, InvalidOperation

from app.generation.service import campaign_saved_expressions
from app.strategy.service import campaign_hypothesis
from ..identity import digest


def stored_output(records, owner, profile, part, now):
    record = records.get(part.get("saved_ref"))
    if not record or (record.get("owner"), record.get("region"), record.get("catalog_version")) != (
        owner, profile["region"], profile["version"],
    ) or record.get("origin") != part["kind"]:
        return [], "EXTERNAL_APPROVAL_REQUIRED", None
    grant = record.get("grant") or {}
    if not all(grant.get(key) for key in ("provider", "allowed_fields", "unit", "approved_until", "confirmation_id")):
        return [], "EXTERNAL_APPROVAL_REQUIRED", None
    try:
        expired_at = datetime.fromisoformat(grant["approved_until"])
        started_at = datetime.fromisoformat(record["started_at"])
        cap, charge = Decimal(str(grant["cap"])), Decimal(str(record["charged"]))
        if (expired_at.tzinfo is None or started_at.tzinfo is None or not started_at <= min(now, expired_at)
                or not cap.is_finite() or not charge.is_finite() or not 0 <= charge <= cap):
            return [], "EXTERNAL_APPROVAL_REQUIRED", None
    except (InvalidOperation, KeyError, ValueError, TypeError):
        return [], "EXTERNAL_APPROVAL_REQUIRED", None
    metadata = {"record_ref": part["saved_ref"], "provider": grant["provider"], "cap": str(cap),
                "charged": str(charge), "unit": grant["unit"], "allowed_fields": list(grant["allowed_fields"]),
                "approved_until": grant["approved_until"], "approval_digest": digest(grant)}
    if record.get("status") != "COMPLETED":
        return [], "EXTERNAL_RESULT_UNCERTAIN", metadata
    return campaign_saved_expressions(record.get("expressions", [])), None, metadata


def hypothesis_rows(part, eligible, *, can_rank, can_reduce):
    for item in part.get("hypotheses", []):
        source = campaign_hypothesis(item)
        for field in source["fields"]:
            if field not in eligible or not can_rank:
                yield None, field, source
                continue
            column = field if eligible[field] == "MATRIX" else f"vec_avg({field})" if can_reduce else None
            expression = f"rank({column})" if column else None
            if expression and source["sign"] == "-":
                expression = "-" + expression
            yield expression, field, source
