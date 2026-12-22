from datetime import datetime, timedelta

from . import approvals, arms, controls, correlation, dispatch, dossier, events, observer, protocol, reports, sources
from .models import CampaignRun
from .adapters import probes
from .errors import CampaignError
from .pipeline import Pipeline
from .pool import SavedSources
from .repository import Repository
from .scope import checked, recheck, require_identity


class CampaignService:
    def __init__(self, repository=None, sources=None, *, offline_transport=None, durable_transport=None):
        self.repo = repository or Repository()
        self.sources = sources or SavedSources()
        self.transport = offline_transport
        self.durable_transport = durable_transport

    def bootstrap(self, region):
        who = checked(self.repo.identity, region)
        choices = self.sources.choices(who, region)
        recheck(self.repo.identity, who, region)
        return dict(region=region, offline_available=self.transport is not None,
                    durable_available=self.durable_transport is not None, live_available=False,
                    admission_enabled=controls.admission_enabled(), **choices)

    def local_scope(self, region=None):
        who = require_identity(self.repo.identity)
        regions = sorted(where for where in who.regions if who.allows(where))
        if not regions:
            raise CampaignError("AUTH_REQUIRED", "Verified local identity required.", status=401)
        region = region or ("TWN" if "TWN" in regions else regions[0])
        verified = checked(self.repo.identity, region)
        recheck(self.repo.identity, who, region)
        return dict(account=verified.account, region=region, regions=regions,
                    scope_key=observer.scope_key(verified, region), live_available=False)

    def observe(self, region, campaign_id, *, after=None, filters=None, limit=100):
        return observer.read(self.repo, region, campaign_id, after=after, filters=filters, limit=limit)

    def allocation_rounds(self, region, campaign_id, *, number=None):
        from . import allocation

        who = checked(self.repo.identity, region)
        with self.repo.sessions() as db:
            db.connection().exec_driver_sql("BEGIN")
            self.repo.verify_schema(db)
            campaign = self.repo.find(db, who, region, campaign_id)
            policy = (campaign.draft.get("direction_plan") or {}).get("allocation")
            items = allocation.snapshots(db, campaign) if policy else []
            if number is not None:
                items = [row for row in items if row["round"] == number]
            result = {"campaign_id": campaign.id, "region": region, "policy": policy, "items": items,
                      "settlements": allocation.settlements(db, campaign, number) if policy else []}
        recheck(self.repo.identity, who, region)
        return result

    def audit(self, region, campaign_id, **options):
        from .export import page

        return page(self.repo, region, campaign_id, **options)

    def export_audit(self, region, campaign_id, **options):
        from .export import download

        return download(self.repo, region, campaign_id, **options)

    def archive_audit(self, region, request_id, revision, campaign_id):
        from . import audit
        from .models import AuditSnapshot

        def save(db, who, campaign):
            previous = audit._version(db, campaign)
            number = previous.version + 1 if previous else 1
            now = self.repo.clock()
            db.add(AuditSnapshot(campaign_id=campaign.id, version=number, created_at=now.isoformat(),
                                 payload=audit.build(db, campaign, now)))
            return {"version": number, "previous_version": previous.version if previous else None,
                    "created_at": now.isoformat()}

        return self.repo.command(region, request_id, revision, campaign_id, "archive_audit", {}, save)

    def rechecks(self, region, request_id, revision, campaign_id, body):
        def update(db, _who, campaign):
            controls.require_admission()
            return correlation.request(db, campaign, body["candidate_id"], body["kinds"], self.repo.clock())

        return self.repo.command(region, request_id, revision, campaign_id, "rechecks", body, update)

    def report(self, region, campaign_id, *, version=None):
        from sqlalchemy import select
        from .models import ComparisonReport

        who = checked(self.repo.identity, region)
        with self.repo.sessions() as db:
            db.connection().exec_driver_sql("BEGIN")
            self.repo.verify_schema(db)
            campaign = self.repo.find(db, who, region, campaign_id)
            if campaign.draft["mode"] != "AB" or campaign.state in {"DRAFT", "PREVIEWED"}:
                raise CampaignError("NOT_FOUND", "Comparison report unavailable.", status=404)
            if version is None:
                stored = reports.latest(db, campaign.id)
            else:
                stored = db.scalar(select(ComparisonReport).filter_by(campaign_id=campaign.id, version=version))
                if stored is None:
                    raise CampaignError("NOT_FOUND", "Comparison version unavailable.", status=404)
            result = stored.payload if stored else {**reports.build(db, campaign, self.repo.clock()), "version": 0}
        recheck(self.repo.identity, who, region)
        return result

    def draft(self, region, request_id, revision, campaign_id, body):
        def update(db, who, row):
            if row is None:
                controls.require_admission()
            if row is not None:
                self._editable(row)
            profile, base = self.sources.get(who, region, body["profile_ref"], body["pool_ref"])
            draft = {key: value for key, value in body.items() if key not in {"proposal_plan", "direction_plan"}}
            self._save_direction_plan(draft, body.get("direction_plan"), row)
            plan = body.get("proposal_plan")
            if plan is not None and not plan["clear"]:
                draft["proposal_pool"] = sources.build(profile, base, plan,
                    records=self.sources.generation_records, now=self.repo.clock())
            elif plan is None and row and all(row.draft[key] == draft[key] for key in ("profile_ref", "pool_ref")):
                if snapshot := row.draft.get("proposal_pool"):
                    draft["proposal_pool"] = snapshot
            if row is None:
                return self.repo.create(db, who, region, draft)
            row.draft = draft
            row.preview, row.state = None, "DRAFT"
            row.revision += 1
            return self.repo.view(row)
        return self.repo.command(region, request_id, revision, campaign_id, "draft", body, update)

    @staticmethod
    def _save_direction_plan(draft, plan, row):
        if plan is None:
            plan = row.draft.get("direction_plan") if row and all(
                draft[key] == row.draft[key] for key in ("profile_ref", "pool_ref")) else None
        if not plan or not plan["directions"]:
            draft.pop("direction_plan", None)
            return
        if draft["mode"] != "SINGLE":
            raise CampaignError("DIRECTIONS_REQUIRE_SINGLE_DURABLE", "Development needs a single durable campaign.", status=422)
        if draft["pilot"] + draft["rescue"] + draft["robustness"] + plan["sim_cap"] > draft["budget"]:
            raise CampaignError("INVALID_BUDGET", "Development must fit the remaining campaign simulation budget.", status=422)
        from .search import ORIGINS
        key = [(item["kind"], item["origin"]) for item in plan["directions"]]
        if len(key) != len(set(key)) or any(origin not in ORIGINS.get(kind, ()) for kind, origin in key):
            raise CampaignError("INVALID_DIRECTIONS", "Select each direction and seed path at most once.", status=422)
        if any((bool(item.get("source_campaign")) != bool(item.get("gen1_draft"))) or (
                item.get("gen1_draft") and item["origin"] != "GEN1") for item in plan["directions"]):
            raise CampaignError("INVALID_GEN1_REFERENCE", "A saved Gen1 reference requires its scoped campaign.", status=422)
        draft["direction_plan"] = plan

    def directions(self, region, request_id, revision, campaign_id, plan):
        def update(db, who, row):
            self._editable(row)
            draft = dict(row.draft)
            self._save_direction_plan(draft, plan, row)
            row.draft, row.preview, row.state = draft, None, "DRAFT"
            row.revision += 1
            return self.repo.view(row)
        return self.repo.command(region, request_id, revision, campaign_id, "directions", plan, update)

    def proposals(self, region, request_id, revision, campaign_id, plan):
        def update(db, who, row):
            self._editable(row)
            profile, base = self.sources.get(who, region, row.draft["profile_ref"], row.draft["pool_ref"])
            draft = {key: value for key, value in row.draft.items() if key != "proposal_pool"}
            if not plan["clear"]:
                draft["proposal_pool"] = sources.build(
                    profile, base, plan, records=self.sources.generation_records, now=self.repo.clock())
            row.draft, row.preview, row.state = draft, None, "DRAFT"
            row.revision += 1
            return self.repo.view(row)
        return self.repo.command(region, request_id, revision, campaign_id, "proposals", plan, update)

    def resolve_sources(self, who, region, row, db):
        profile, pool = self.sources.get(who, region, row.draft["profile_ref"], row.draft["pool_ref"])
        if snapshot := row.draft.get("proposal_pool"):
            pool = sources.materialize(profile, pool, snapshot)
        if plan := row.draft.get("direction_plan"):
            from .search import bind_gen1_drafts
            pool = bind_gen1_drafts(db, who.account, profile, pool, plan)
        if version := row.draft.get("playbook_version"):
            from .adapters.knowledge import bind_playbook

            pool = bind_playbook(db, profile, pool, version, self.repo.clock())
            if row.draft["mode"] == "SINGLE" and pool["playbook"]["matches"]:
                priorities = pool["playbook_priorities"]
                pool["expressions"] = sorted(pool["expressions"], key=lambda expr: -priorities.get(expr, {}).get("score", 0))
        return profile, pool

    def preview(self, region, request_id, revision, campaign_id):
        def update(db, who, row):
            self._editable(row)
            profile, pool = self.resolve_sources(who, region, row, db)
            row.preview = protocol.preview(profile, pool, row.draft, offline_available=self.transport is not None,
                                           paired_available=self.durable_transport is not None)
            expiry = self.repo.clock() + timedelta(minutes=30)
            row.preview = {**row.preview, "generation": who.generation, "expires_at": expiry.isoformat()}
            row.revision += 1
            row.state = "PREVIEWED"
            return self.repo.view(row)
        return self.repo.command(region, request_id, revision, campaign_id, "preview", {}, update)

    def start(self, region, request_id, revision, campaign_id, *, seal, mode):
        if (mode not in {"OFFLINE", "DURABLE_OFFLINE"} or self.transport is None
                or mode == "DURABLE_OFFLINE" and self.durable_transport is None):
            raise CampaignError("EXECUTION_UNAVAILABLE", "Only the configured offline fixture is available.", status=403)

        def update(db, who, row):
            controls.require_admission()
            if row.state != "PREVIEWED" or row.preview["digest"] != seal or row.preview["generation"] != who.generation:
                raise CampaignError("PREVIEW_CHANGED", "A current preview is required.")
            if self.repo.clock() >= datetime.fromisoformat(row.preview["expires_at"]):
                raise CampaignError("PREVIEW_EXPIRED", "The preview has expired.")
            profile, pool = self.resolve_sources(who, region, row, db)
            manifest = protocol.preview(profile, pool, row.draft, offline_available=True,
                                        paired_available=self.durable_transport is not None)
            paired = row.draft["mode"] == "AB"
            if row.draft.get("direction_plan") and mode != "DURABLE_OFFLINE":
                raise CampaignError("DIRECTIONS_REQUIRE_SINGLE_DURABLE", "Development needs a durable offline worker.", status=403)
            if paired and mode != "DURABLE_OFFLINE":
                raise CampaignError("AB_DURABLE_FIXTURE_REQUIRED", "A/B requires durable offline execution.", status=403)
            if manifest["digest"] != seal or manifest["blocked"]:
                raise CampaignError("BLOCKED_PREVIEW", "The preview cannot be started.",
                                    details={"blocked": manifest["blocked"]})
            row.state, row.revision = "RUNNING", row.revision + 1
            events.record(db, row.id, "start", self.repo.clock(), step="campaign", status="RUNNING", phase="TRAIN")
            if mode == "DURABLE_OFFLINE":
                db.add(CampaignRun(campaign_id=row.id, profile=profile, pool=pool))
                if paired:
                    arms.initialize(db, row, profile, pool, self.transport.safety(profile), self.repo.clock())
                return self.repo.view(row)
            stats = Pipeline(self.transport, self.repo.clock).execute(db, row, profile, pool)
            row.result = stats
            row.state = "COMPLETED" if stats["budget"]["held"] == 0 else "RUNNING"
            events.record(db, row.id, "end", self.repo.clock(), step="campaign", status=row.state, phase="FINAL")
            return self.repo.view(row)
        return self.repo.command(region, request_id, revision, campaign_id, "start", {"digest": seal, "mode": mode}, update)

    def execution(self, region, campaign_id, job_id=None):
        who = checked(self.repo.identity, region)
        with self.repo.sessions() as db:
            self.repo.verify_schema(db)
            row = self.repo.find(db, who, region, campaign_id)
            if job_id:
                result = dispatch.view(db, row, *controls.owned(db, row, job_id))
            else:
                result = {"campaign": self.repo.view(row), "durable": db.get(CampaignRun, row.id) is not None,
                          "stop_mode": row.stop_mode, "admission_enabled": controls.admission_enabled(),
                          "jobs": dispatch.list_views(db, row)}
        recheck(self.repo.identity, who, region)
        return result

    def command_execution(self, region, request_id, revision, campaign_id, action, body):
        def update(db, who, row):
            if db.get(CampaignRun, row.id) is None:
                raise CampaignError("STATE_CONFLICT", "This campaign has no durable worker.")
            if action == "control":
                if body["command"] == "RESUME":
                    controls.require_admission()
                controls.set_control(db, row, body["command"], self.repo.clock())
            elif action == "approve":
                if body["operation"] == "DISPATCH":
                    controls.require_admission()
                _, work, job = controls.owned(db, row, body["job_id"])
                approvals.confirm(db, row, job, who, self.repo.clock(), body["operation"],
                                  body["manifest_digest"], body["job_revision"], body["minutes"])
                work.blocking = None
                row.revision += 1
            elif action == "reconcile":
                _, work, job = controls.owned(db, row, body["job_id"])
                if job.status != "RECONCILE_REQUIRED" or job.revision != body["job_revision"]:
                    raise CampaignError("STATE_CONFLICT", "This job is not waiting for reconciliation.")
                if not approvals.permitted(job, who, self.repo.clock(), "RECONCILE_READ"):
                    raise CampaignError("CONFIRMATION_REQUIRED", "Approve the read before requesting reconciliation.")
                work.reconcile_requested = True
                row.revision += 1
            else:
                raise ValueError("Unknown campaign action.")
            return self.repo.view(row)

        return self.repo.command(region, request_id, revision, campaign_id, action, body, update)

    def dossier(self, region, campaign_id, candidate_id, *, compare_to=None):
        who = checked(self.repo.identity, region)
        with self.repo.sessions() as db:
            self.repo.verify_schema(db)
            row = self.repo.find(db, who, region, campaign_id)
            candidate = dossier.by_reference(db, who.account, candidate_id, campaign_id=row.id)[1]
            baseline = dossier.find(db, row, compare_to, arm=candidate.arm) if compare_to else None
            result = dossier.view(db, row, candidate, compare_to=baseline)
            result["rechecks"] = correlation.eligibility(db, row, candidate, result["checks"])
            result["revision"] = row.revision
        recheck(self.repo.identity, who, region)
        return result

    def probe_draft(self, region, campaign_id, draft_id, target):
        who = checked(self.repo.identity, region)
        with self.repo.sessions() as db:
            self.repo.verify_schema(db)
            self.repo.find(db, who, region, campaign_id)
            result = probes.load(db, who.account, draft_id, target, campaign_id=campaign_id, region=region)
            result["terms"] = [{key: term[key] for key in ("term_id", "expression", "dataset", "field", "field_type",
                                "profile", "provenance", "coverage", "warnings")} for term in result["terms"]]
        recheck(self.repo.identity, who, region)
        return result

    @staticmethod
    def _editable(row):
        if row.state not in {"DRAFT", "PREVIEWED"}:
            raise CampaignError("STATE_CONFLICT", "Only a draft campaign can be edited.")
