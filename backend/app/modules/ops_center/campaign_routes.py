"""Loopback API for the offline TWN vertical slice."""
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Query, Request, Response
from sqlalchemy.exc import SQLAlchemyError

from app.ops_center import OpsCenterError
from app.regular_campaigns.errors import CampaignError
from app.regular_campaigns.service import CampaignService
from . import campaign_contracts as c


def get_campaign_service(request: Request):
    return getattr(request.app.state, "campaign_service", None) or CampaignService()


def call(func, *args, **kwargs):
    try:
        return func(*args, **kwargs)
    except SQLAlchemyError as exc:
        raise OpsCenterError("AUDIT_UNAVAILABLE", "The campaign data is unavailable.", status_code=503) from exc
    except CampaignError as exc:
        category = {
            400: "INVALID_INPUT", 401: "AUTH_REQUIRED", 403: "POLICY_DENIED",
            404: "NOT_FOUND", 409: "STATE_CONFLICT", 422: "INVALID_INPUT", 503: "AUDIT_UNAVAILABLE",
        }[exc.status]
        raise OpsCenterError(category, str(exc), status_code=exc.status,
                             details={**exc.details, "reason": exc.code}) from exc


def attach(router):
    Service = Annotated[CampaignService, Depends(get_campaign_service)]

    @router.get("/campaigns/scope", response_model=c.CampaignLocalScope)
    def local_scope(query: Annotated[c.LocalScopeQuery, Query()], service: Service):
        return call(service.local_scope, query.region)

    @router.get("/campaigns/bootstrap", response_model=c.Bootstrap)
    def bootstrap(query: Annotated[c.ScopeQuery, Query()], service: Service):
        return call(service.bootstrap, query.region)

    @router.get("/campaigns", response_model=c.CampaignPage)
    def campaigns(query: Annotated[c.ListQuery, Query()], service: Service):
        after = str(query.cursor) if query.cursor else None
        if after:
            call(service.repo.get, query.region, after)
        rows = call(service.repo.list, query.region, limit=query.limit + 1, after=after, state=query.status)
        rows, more = rows[:query.limit], len(rows) > query.limit
        return {"items": rows, "cursor": rows[-1]["id"] if more else None}

    @router.get("/campaigns/{campaign_id}", response_model=c.CampaignView)
    def detail(campaign_id: UUID, query: Annotated[c.ScopeQuery, Query()], service: Service):
        return call(service.repo.get, query.region, str(campaign_id))

    def draft(service, body, campaign_id=None):
        return call(service.draft, body.region, str(body.request_id), body.expected_revision,
                    campaign_id, body.model_dump(mode="json", exclude={"region", "request_id", "expected_revision"}))

    @router.post("/campaigns/drafts", response_model=c.CampaignView, status_code=201)
    def create(body: c.Draft, service: Service):
        return draft(service, body)

    @router.post("/campaigns/{campaign_id}/draft", response_model=c.CampaignView)
    def edit(campaign_id: UUID, body: c.Draft, service: Service):
        return draft(service, body, str(campaign_id))

    @router.post("/campaigns/{campaign_id}/proposals", response_model=c.CampaignView)
    def proposals(campaign_id: UUID, body: c.CampaignProposals, service: Service):
        plan = body.model_dump(mode="json", exclude={"region", "request_id", "expected_revision"})
        return call(service.proposals, body.region, str(body.request_id), body.expected_revision, str(campaign_id), plan)

    @router.post("/campaigns/{campaign_id}/directions", response_model=c.CampaignView)
    def directions(campaign_id: UUID, body: c.CampaignDirections, service: Service):
        plan = body.model_dump(mode="json", exclude={"region", "request_id", "expected_revision"})
        return call(service.directions, body.region, str(body.request_id), body.expected_revision, str(campaign_id), plan)

    @router.post("/campaigns/{campaign_id}/preview", response_model=c.CampaignView)
    def preview(campaign_id: UUID, body: c.Command, service: Service):
        return call(service.preview, body.region, str(body.request_id), body.expected_revision, str(campaign_id))

    @router.post("/campaigns/{campaign_id}/start", response_model=c.CampaignView, status_code=202)
    def start(campaign_id: UUID, body: c.Start, service: Service):
        return call(service.start, body.region, str(body.request_id), body.expected_revision,
                    str(campaign_id), seal=body.digest, mode=body.mode)


    @router.get("/campaigns/{campaign_id}/jobs", response_model=c.CampaignExecution)
    def job_list(campaign_id: UUID, query: Annotated[c.ScopeQuery, Query()], service: Service):
        return call(service.execution, query.region, str(campaign_id))

    @router.get("/campaigns/{campaign_id}/jobs/{job_id}", response_model=c.CampaignJob)
    def job(campaign_id: UUID, job_id: UUID, query: Annotated[c.ScopeQuery, Query()], service: Service):
        return call(service.execution, query.region, str(campaign_id), str(job_id))

    def command(service, campaign_id, action, body):
        data = body.model_dump(mode="json", exclude={"region", "request_id", "expected_revision"})
        return call(service.command_execution, body.region, str(body.request_id), body.expected_revision,
                    str(campaign_id), action, data)

    @router.post("/campaigns/{campaign_id}/approvals", response_model=c.CampaignView)
    def approve(campaign_id: UUID, body: c.CampaignApproval, service: Service):
        return command(service, campaign_id, "approve", body)

    @router.post("/campaigns/{campaign_id}/control", response_model=c.CampaignView)
    def control(campaign_id: UUID, body: c.CampaignControl, service: Service):
        return command(service, campaign_id, "control", body)

    @router.post("/campaigns/{campaign_id}/reconcile", response_model=c.CampaignView)
    def reconcile(campaign_id: UUID, body: c.CampaignJobCommand, service: Service):
        return command(service, campaign_id, "reconcile", body)

    def audit_filters(query):
        values = query.model_dump(exclude={"region"}, exclude_none=True)
        filters = {key: values.pop(key) for key in ("arm", "lab", "round", "family", "status", "node") if key in values}
        return {**values, "filters": filters}

    @router.get("/campaigns/{campaign_id}/audit", response_model=c.CampaignAuditPage)
    def audit(campaign_id: UUID, query: Annotated[c.CampaignAuditQuery, Query()], service: Service):
        return call(service.audit, query.region, str(campaign_id), **audit_filters(query))

    @router.post("/campaigns/{campaign_id}/audit/snapshots", response_model=c.CampaignAuditVersion, status_code=201)
    def archive(campaign_id: UUID, body: c.Command, service: Service):
        return call(service.archive_audit, body.region, str(body.request_id), body.expected_revision, str(campaign_id))

    @router.get("/campaigns/{campaign_id}/export/{format}", response_class=Response,
                responses={200: {"content": {"text/csv": {}, "application/json": {}}}})
    def export(campaign_id: UUID, format: Literal["csv", "json"],
               query: Annotated[c.CampaignExportQuery, Query()], service: Service):
        attachment = call(service.export_audit, query.region, str(campaign_id), format=format, **audit_filters(query))
        return Response(attachment["content"], media_type=attachment["media_type"],
                        headers={"Content-Disposition": 'attachment; filename="' + attachment["filename"] + '"',
                                 "Cache-Control": "no-store"})

    @router.get("/campaigns/{campaign_id}/reports", response_model=c.CampaignComparisonReport)
    def report(campaign_id: UUID, query: Annotated[c.CampaignReportQuery, Query()], service: Service):
        return call(service.report, query.region, str(campaign_id), version=query.version)

    @router.get("/campaigns/{campaign_id}/allocations", response_model=c.CampaignAllocations)
    def allocations(campaign_id: UUID, query: Annotated[c.CampaignAllocationQuery, Query()], service: Service):
        return call(service.allocation_rounds, query.region, str(campaign_id), number=query.round)

    @router.get("/campaigns/{campaign_id}/observer", response_model=c.CampaignObserver)
    def observe(campaign_id: UUID, query: Annotated[c.ObserverQuery, Query()], service: Service):
        filters = query.model_dump(exclude={"region", "after", "limit"}, exclude_none=True)
        return call(service.observe, query.region, str(campaign_id), after=query.after, limit=query.limit, filters=filters)

    @router.post("/campaigns/{campaign_id}/rechecks", response_model=c.CampaignRecheckResult)
    def rechecks(campaign_id: UUID, body: c.CampaignRechecks, service: Service):
        data = body.model_dump(mode="json", exclude={"region", "request_id", "expected_revision"})
        return call(service.rechecks, body.region, str(body.request_id), body.expected_revision, str(campaign_id), data)

    @router.get("/campaigns/{campaign_id}/candidates/{candidate_id}", response_model=c.CampaignDossier)
    def alpha_dossier(campaign_id: UUID, candidate_id: UUID,
                      query: Annotated[c.DossierQuery, Query()], service: Service):
        return call(service.dossier, query.region, str(campaign_id), str(candidate_id),
                    compare_to=str(query.compare_to) if query.compare_to else None)

    @router.get("/campaigns/{campaign_id}/probe-drafts/{draft_id}", response_model=c.Gen1Draft)
    def probe_draft(campaign_id: UUID, draft_id: UUID, query: Annotated[c.DraftQuery, Query()], service: Service):
        return call(service.probe_draft, query.region, str(campaign_id), str(draft_id), query.target)
