from app.simulation.staged import campaign_screen

from ..sources import provenance


def plan(profile, pool):
    return [{**row, "proposal_origins": provenance(pool, row["expression"])}
            for row in campaign_screen(pool["expressions"], profile["settings"])]
