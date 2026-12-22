"""AutoPilot handoff that never enters the AutoPilot simulation runner."""
from app.forge.service import campaign_proposals


def proposals(fields, catalog, seed=None):
    return campaign_proposals(
        fields, use_rank="rank" in catalog.registry, use_mean="ts_mean" in catalog.registry,
        reduce_vectors="vec_avg" in catalog.registry, seed=seed,
    )
