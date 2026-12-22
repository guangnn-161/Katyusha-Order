from copy import deepcopy

from .errors import CampaignError
from .identity import digest


class SavedSources:
    """Read the supplied account-scoped catalog and immutable pools locally."""
    def __init__(self, profiles=None, pools=None, *, generation_records=None):
        self.profiles = profiles or {}
        self.pools = pools or {}
        self.generation_records = generation_records or {}

    @staticmethod
    def _available(row, who, region):
        return row and (row.get("owner"), row.get("region")) == (who.account, region)

    def choices(self, who, region):
        return {
            "profiles": [{"ref": ref, "label": data["label"], **(
                {"catalog_version": data["version"], "universe": data["settings"]["universe"],
                 "delay": data["settings"]["delay"],
                 "instrument": data["settings"].get("instrument", data["settings"].get("instrumentType"))}
                if data.get("proposal_catalog") else {}
            )} for ref, data in self.profiles.items()
                         if self._available(data, who, region)],
            "pools": [{"ref": ref, "label": data["label"]} for ref, data in self.pools.items()
                      if self._available(data, who, region)],
        }

    def get(self, who, region, profile_ref, pool_ref):
        profile, pool = self.profiles.get(profile_ref), self.pools.get(pool_ref)
        if not (self._available(profile, who, region) and self._available(pool, who, region)):
            raise CampaignError("SOURCE_UNAVAILABLE", "Verified profile or pool unavailable.", status=404)
        if (profile["kind"] != "REGULAR" or profile["settings"].get("region") != region or
                pool.get("profile_ref") != profile_ref or pool.get("catalog_version") != profile.get("version")):
            raise CampaignError("SOURCE_CHANGED", "Saved pool and catalog do not match.")
        return deepcopy(profile), deepcopy(pool)


def version(profile, pool):
    # The source is read again at start. A changed return value invalidates the preview.
    return digest([profile, pool])
