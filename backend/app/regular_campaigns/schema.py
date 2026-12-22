from .errors import CampaignError

SCHEMA_REVISION = "029_campaign_release"

_REQUIRED = {
    "regular_campaign_audit", "trg_regular_audit_update", "trg_regular_audit_delete",
    "regular_allocation_rounds", "trg_regular_allocation_rounds_update", "trg_regular_allocation_rounds_delete",
    "regular_search_rounds", "trg_regular_search_rounds_update", "trg_regular_search_rounds_delete",
    "regular_comparison_arms", "regular_comparison_rounds", "regular_comparison_locks",
    "regular_comparison_reports", "trg_regular_comparison_locks_update", "trg_regular_comparison_reports_delete",
    "regular_campaign_runs", "regular_campaign_group_work", "regular_simulation_backoff",
    "regular_campaigns", "regular_campaign_commands", "regular_campaign_events",
    "regular_campaign_claims", "regular_campaign_dispatch", "regular_campaign_members",
    "trg_campaign_events_no_update", "trg_campaign_events_no_delete",
    "uq_regular_active_trial", "uq_regular_event_source", "ops_durable_jobs",
    "regular_campaign_candidates", "regular_campaign_alpha_bindings", "regular_campaign_observations",
    "regular_campaign_handoffs", "trg_regular_observation_no_update", "trg_regular_observation_no_delete",
}


def schema_ready(connection, *, revision=SCHEMA_REVISION):
    rows = dict(connection.exec_driver_sql("SELECT name, sql FROM sqlite_master").all())
    if not _REQUIRED <= rows.keys() or "alembic_version" not in rows:
        return False
    revisions = connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all()
    return revisions == [revision] and "'STAGED_SIMULATION'" in (rows["ops_durable_jobs"] or "")


def require_schema(db):
    if not schema_ready(db.connection()):
        raise CampaignError("SCHEMA_NOT_READY", "Campaign database has not been upgraded.", status=503)
