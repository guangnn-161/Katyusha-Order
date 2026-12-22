from dataclasses import dataclass
import time

from .errors import CampaignError


@dataclass(frozen=True)
class Identity:
    account: str
    generation: str
    regions: frozenset[str]
    expires_at: float | None = None

    def allows(self, region):
        return bool(self.account and self.generation and region in self.regions and
                    (self.expires_at is None or self.expires_at > time.time()))


def local_identity(*, required=False):
    # Only the in-process cache of a verified session is admissible. Calling
    # ui_session_status() here would kick off a network validation thread.
    from app.brain import engine
    cache, reason = engine.campaign_scope_state()
    if not cache:
        if required:
            raise CampaignError(reason, "Campaign scope has not been verified for this session.", status=401)
        return None
    return Identity(cache["account"], cache["generation"], frozenset(cache["regions"]), cache["expires_at"])


def require_identity(provider):
    # Worker sweeps use the optional provider directly and remain idle without grants.
    result = local_identity(required=True) if provider is local_identity else provider()
    if result is None or (result.expires_at is not None and result.expires_at <= time.time()):
        raise CampaignError("AUTH_REQUIRED", "Verified local identity required.", status=401)
    return result


def checked(provider, region):
    result = require_identity(provider)
    if not result.allows(region):
        raise CampaignError("SCOPE_UNAVAILABLE", "Region is unavailable for this session.", status=403)
    return result


def recheck(provider, token, region):
    if checked(provider, region) != token:
        raise CampaignError("AUTH_CHANGED", "Identity changed during the operation.", status=401)
