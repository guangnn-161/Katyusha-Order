
"""One immutable barrier for the two ordered shortlists and their audit plans."""
from app.heuristics.is_protocol import build_shortlist, can_read_final
from .errors import CampaignError
from .identity import digest
from .models import ComparisonLock


def choose(rows, cap):
    return build_shortlist(rows, cap, selection_rule="validation_fitness")[0]


def close(db, campaign, shortlists, audits, now, *, exploratory=False):
    if set(shortlists) != {"A", "B"} or set(audits) != {"A", "B"}:
        raise CampaignError("JOINT_LOCK_REQUIRED", "Both arms must lock their shortlists and checks.")
    bundle = {"shortlists": shortlists, "audits": audits, "exploratory": exploratory}
    key = digest(bundle)
    current = db.get(ComparisonLock, campaign.id)
    if current:
        if current.digest != key:
            raise CampaignError("LOCK_CONFLICT", "A frozen comparison shortlist cannot change.")
        return current
    current = ComparisonLock(campaign_id=campaign.id, bundle=bundle, digest=key, created_at=now.isoformat())
    db.add(current)
    db.flush()
    return current


def visible(db, campaign_id, arm):
    row = db.get(ComparisonLock, campaign_id)
    if (row is None or row.bundle.get("exploratory") or arm not in ("A", "B")
            or set(row.bundle.get("shortlists", {})) != {"A", "B"} or digest(row.bundle) != row.digest):
        return False
    return can_read_final("SHORTLIST_LOCKED", row.created_at,
                          arm_shortlist_hash=digest(row.bundle["shortlists"][arm]))
