
"""Execute finite campaign work against an explicitly configured transport."""
from contextlib import contextmanager
from datetime import datetime

from sqlalchemy import func, select

from app.db.models import OpsDurableJob
from app.ops_center import jobs
from app.ops_center.service import JobTransaction
from . import approvals, events, groups, permits, protocol, recovery
from .adapters import rescue
from .controls import admission_enabled, cancel_unsent_job, owned, require_admission
from .dispatch import DurablePipeline, WaitingForEvidence, settle
from .errors import CampaignError
from .models import Campaign, CampaignRun, Dispatch, GroupWork, Member
from .paired import PairedPipeline
from .scope import checked, recheck
from .transport import GroupRead, PostReply

LEASE_SECONDS = 120
NETWORK_SECONDS = 20


class BoundaryCenter(jobs.JobCenter):
    def __init__(self, repository, on_response):
        super().__init__(repository.sessions, clock=repository.clock)
        self.repo, self.on_response = repository, on_response

    @contextmanager
    def _write(self):
        with self.repo.write() as db:
            yield db, jobs._utc(self.clock())

    def start_post(self, scope, job_id, owner_token, confirmation_id, payload, verify, *, source_branch):
        with self.repo.write() as db:
            now = self.clock()
            revision = JobTransaction(db, now).start_post(scope, job_id, owner_token, confirmation_id,
                                                          payload, verify, source_branch=source_branch)
            dispatch = db.scalar(select(Dispatch).filter_by(job_id=job_id))
            rescue.update_charge(db.get(GroupWork, dispatch.id), state="SENT", now=now)
            return revision

    def record_response(self, *args, **kwargs):
        return self.on_response(*args, **kwargs)


class Worker:
    def __init__(self, service, transport, *, checkpoint=lambda _name: None):
        self.service, self.repo, self.transport, self.checkpoint = service, service.repo, transport, checkpoint
        self.center = BoundaryCenter(self.repo, self._record_response)

    def _scope(self, who, region):
        return jobs.Scope(who.account, region, who.account, "WORKER")

    def advance(self, region, campaign_id):
        who = checked(self.repo.identity, region)
        if not admission_enabled():
            return
        self.checkpoint("before_hold")
        with self.repo.write() as db:
            recheck(self.repo.identity, who, region)
            campaign = self.repo.find(db, who, region, campaign_id)
            frozen = db.get(CampaignRun, campaign.id)
            if not admission_enabled() or frozen is None or campaign.state not in {"RUNNING", "DRAINING"}:
                return
            try:
                pipeline = PairedPipeline if campaign.draft["mode"] == "AB" else DurablePipeline
                stats = pipeline(self.service.transport, self.repo.clock).execute(db, campaign, frozen.profile, frozen.pool)
            except WaitingForEvidence:
                pass
            else:
                campaign.result = stats
                campaign.state = "STOPPED" if campaign.stop_mode == "AFTER_ROUND" else "COMPLETED"
                campaign.revision += 1
                events.record(db, campaign.id, "end", self.repo.clock(), step="campaign",
                              status=campaign.state, phase="FINAL")
            recheck(self.repo.identity, who, region)
        self.checkpoint("after_hold")

    def tick(self, region, campaign_id, job_id):
        try:
            who = checked(self.repo.identity, region)
            now = self.repo.clock()
            scope = self._scope(who, region)
            with self.repo.write() as db:
                recheck(self.repo.identity, who, region)
                campaign = self.repo.find(db, who, region, campaign_id)
                dispatch, work, job = owned(db, campaign, job_id)
                if work.stage == "search" and job.status in {"QUEUED", "RESERVED"}:
                    expiry = approvals.manifest_of(job).get("development_expires_at")
                    if expiry and now >= datetime.fromisoformat(expiry) and cancel_unsent_job(
                        db, campaign, dispatch, job, now, reason="DIRECTION_EXPIRED_UNSENT",
                    ):
                        return
                local = JobTransaction(db, now)
                local.recover_job(scope, job.id, job.revision)
                state = job.status
                if state == "EVIDENCE_PENDING" or (
                    state in {"RECEIPT_KNOWN", "POLLING"} and job.owner_token is None
                    and (job.action != "CAMPAIGN_NATIVE_CHECK" or work.outcomes)
                ):
                    settle(db, campaign, work, job, now)
                    if job.status in jobs.TERMINAL:
                        return
                if state in jobs.TERMINAL or state in {"POSTING", "RESERVED"} or recovery.throttled(db, campaign, now):
                    return
            if state == "QUEUED":
                self._send(who, scope, campaign_id, job_id)
            elif state in {"RECEIPT_KNOWN", "POLLING", "RECONCILE_REQUIRED"}:
                self._read(who, scope, campaign_id, job_id)
        except (CampaignError, jobs.JobCenterError) as exc:
            # A denied boundary is safe to show. Never expose raw provider data.
            self._block(region, campaign_id, job_id, exc.code)

    def _block(self, region, campaign_id, job_id, reason):
        try:
            who = checked(self.repo.identity, region)
            with self.repo.write() as db:
                recheck(self.repo.identity, who, region)
                campaign = self.repo.find(db, who, region, campaign_id)
                _, work, job = owned(db, campaign, job_id)
                if job.status not in jobs.TERMINAL:
                    work.blocking = reason
        except CampaignError:
            return

    def _send(self, who, scope, campaign_id, job_id):
        require_admission()
        # The adapter shares the account permit with other native producers.
        with self.transport.account_permit(who.account):
            snapshot = self.transport.capacity(who.account)
            now = self.repo.clock()
            with self.repo.write() as db:
                campaign = self.repo.find(db, who, scope.region, campaign_id)
                dispatch, work, job = owned(db, campaign, job_id)
                if job.status != "QUEUED" or campaign.state not in {"RUNNING", "DRAINING"}:
                    return
                if not approvals.permitted(job, who, now, "DISPATCH"):
                    work.blocking = "CONFIRMATION_REQUIRED"
                    return
                verify = self._verify(who, campaign_id, "DISPATCH", snapshot)
                local = JobTransaction(db, now)
                token = local.reserve_job(scope, job.id, job.revision, confirmation_id=job.confirmation_id,
                                          verify=verify, lease_seconds=LEASE_SECONDS)
                confirmation, branch = job.confirmation_id, job.source_branch
                manifest = approvals.manifest_of(job)
                payload, seal = manifest["payload"], approvals.digest(manifest)
                rescue.charge(work, job.id, manifest["trials"], seal, now)
            self.checkpoint("after_reserve")
            ctx = jobs.DispatchContext(self.center, scope, job_id, token, confirmation, verify)

            def once():
                self.checkpoint("after_post_intent")
                # Only the scoped adapter sees the exact, approved outbound data.
                raw = self.transport.post(job_id, seal, payload, NETWORK_SECONDS)
                self.checkpoint("after_post")
                if not isinstance(raw, PostReply):
                    return {}
                return {"http_status": raw.status, "retry_after": raw.retry_after,
                        "location": raw.receipt, "confirmed_rejection": raw.rejected}

            # The response callback needs the normalized rejection flag. It commits
            # the receipt and group state before the poll can be scheduled.
            try:
                self._send_once(ctx, branch, payload, once)
            except jobs.JobCenterError as exc:
                if exc.code != "RECONCILE_REQUIRED":
                    raise
            self.checkpoint("after_receipt")

    def _send_once(self, ctx, branch, payload, once):
        def receipt_from(raw):
            match = jobs.response_receipt(raw) if raw.get("http_status") in {200, 201, 202} else None
            return match if match and match.location and match.reference.startswith(
                ("/simulations/", "https://api.worldquantbrain.com/simulations/"),
            ) else None

        def proof_from(raw):
            if raw.get("confirmed_rejection") is True and raw.get("http_status") in {400, 422} and not raw.get("location"):
                return jobs.Settlement(ctx.job_id, "REJECTED", {"status": raw["http_status"]}, retry_safe=True)
            return None

        ctx.send(branch, payload, once, receipt_from=receipt_from, proof_from=proof_from)

    def _record_response(self, scope, job_id, token, revision, *, receipt=None, http_status=None,
                         retry_after=None, reason="RECEIPT_UNRESOLVED", proof=None):
        now = self.repo.clock()
        with self.repo.write() as db:
            dispatch = db.scalar(select(Dispatch).filter_by(job_id=job_id))
            campaign = db.get(Campaign, dispatch.campaign_id)
            work = db.get(GroupWork, dispatch.id)
            job = db.get(OpsDurableJob, job_id)
            local = JobTransaction(db, now)
            if http_status == 429:
                recovery.throttle(db, campaign, work, now, retry_after)
            try:
                result = local.record_response(scope, job_id, token, revision,
                    receipt=receipt, proof=proof, http_status=http_status, reason=reason, release_owner=True)
            except jobs.JobCenterError as exc:
                if receipt is None or exc.code not in {"INVALID_INPUT", "HASH_MISMATCH"}:
                    raise
                result = local.record_response(scope, job_id, token, revision, reason="RECEIPT_MISMATCH")
            if result["status"] == "RECEIPT_KNOWN":
                work.blocking = None
            if proof is not None:
                for row in db.scalars(select(Member).filter_by(dispatch_id=dispatch.id, state="HELD")):
                    groups.observe_child(db, dispatch, row.trial, f"rejected:{job.id}:{row.trial}", received=False)
                    rescue.update_charge(work, row.trial, state="REJECTED", proof="SOURCE_REJECTED")
            return result

    def _verify(self, who, campaign_id, operation, snapshot=None):
        def verify(db, job):
            recheck(self.repo.identity, who, job.region)
            campaign = self.repo.find(db, who, job.region, campaign_id)
            dispatch, _, _ = owned(db, campaign, job.id)
            if recovery.throttled(db, campaign, self.repo.clock()):
                raise CampaignError("RATE_LIMITED", "Account simulation backoff is active.")
            if operation == "DISPATCH":
                require_admission()
                if campaign.state not in {"RUNNING", "DRAINING"} or campaign.stop_mode == "NOW":
                    raise CampaignError("STATE_CONFLICT", "The campaign is not dispatching.")
                profile, pool = self.service.resolve_sources(who, job.region, campaign, db)
                current = protocol.preview(profile, pool, campaign.draft, offline_available=True,
                                           paired_available=self.service.durable_transport is not None)
                if current["blocked"] or current["digest"] != campaign.preview["digest"]:
                    raise CampaignError("BASIS_CHANGED", "The saved catalog or campaign inputs have changed.")
                manifest = approvals.manifest_of(job)
                if (expiry := manifest.get("development_expires_at")) and self.repo.clock() >= datetime.fromisoformat(expiry):
                    raise CampaignError("DIRECTION_EXPIRED", "The development deadline has passed.")
                trials = manifest["trials"]
                held = set(db.scalars(select(Member.trial).filter_by(dispatch_id=dispatch.id, state="HELD")))
                if held != set(trials):
                    raise CampaignError("BASIS_CHANGED", "The approved simulation slots have changed.")
                permits.check_account(db, campaign, dispatch.id, snapshot, self.repo.clock(), len(trials))
            return approvals.basis(campaign, job, who)
        return verify

    def _read(self, who, scope, campaign_id, job_id):
        with self.repo.write() as db:
            campaign = self.repo.find(db, who, scope.region, campaign_id)
            dispatch, work, job = owned(db, campaign, job_id)
            reconciling = job.status == "RECONCILE_REQUIRED"
            if job.action == "CAMPAIGN_NATIVE_CHECK" and campaign.state in {"STOPPED", "PAUSED"}:
                return
            if reconciling and not work.reconcile_requested:
                return
            operation = "RECONCILE_READ" if reconciling else "TRACK_RECEIPT"
            now = self.repo.clock()
            if not approvals.permitted(job, who, now, operation):
                work.blocking = "CONFIRMATION_REQUIRED"
                return
            verify = self._verify(who, campaign_id, operation)
            local = JobTransaction(db, now)
            token = local.start_tracking(scope, job.id, job.revision, job.confirmation_id, verify,
                                         operation=operation, lease_seconds=LEASE_SECONDS)
            seal = approvals.digest(approvals.manifest_of(job))
            ctx = jobs.DispatchContext(self.center, scope, job_id, token, job.confirmation_id, verify)
            branch, dispatch_id = job.source_branch, dispatch.id
            if job.action == "CAMPAIGN_NATIVE_CHECK":
                alpha_id = approvals.manifest_of(job)["alpha_id"]
            else:
                alpha_id = None
        if alpha_id:
            self._read_check(ctx, branch, operation, dispatch_id, alpha_id, seal, reconciling)
            return
        try:
            reply = ctx.read(branch, lambda receipt, timeout: self.transport.read(
                job_id, seal, receipt, operation, min(timeout, NETWORK_SECONDS),
            ), operation=operation)
        except (OSError, TimeoutError):
            reply = GroupRead(0)
        now = self.repo.clock()
        with self.repo.write() as db:
            job = db.get(OpsDurableJob, job_id)
            jobs._owner(job, token, jobs._utc(now))
            campaign = self.repo.find(db, who, scope.region, campaign_id)
            _, work, _ = owned(db, campaign, job_id)
            local = JobTransaction(db, now)
            if not recovery.valid_group(job, reply):
                if isinstance(reply, GroupRead) and reply.status == 429:
                    recovery.throttle(db, campaign, work, now, reply.retry_after)
                if isinstance(reply, GroupRead) and reply.status == 202 and not reconciling:
                    work.blocking = "PROVIDER_PENDING"
                    local.pause_tracking(scope, job.id, job.revision, reason="PROVIDER_PENDING")
                else:
                    work.reconcile_requested = False if not isinstance(reply, GroupRead) or reply.status != 429 else reconciling
                    recovery.reconcile_state(db, scope, job, now, "AUTH_REQUIRED" if getattr(reply, "status", None) == 401
                                             else "RECEIPT_UNRESOLVED")
                return
            if reconciling:
                work.reconcile_requested = False
                # Only trusted source evidence can bind this receipt to the exact attempt.
                receipt = recovery.receipt_for(job, reply.receipt)
                local.adopt_receipt(scope, job.id, job.revision, receipt,
                                    jobs.Settlement(job.id, "RECEIPT_RECOVERED", {"manifest": seal}),
                                    owner_token=token)
            work.blocking = None
            proofs = recovery.observe_children(reply, work, db.get(Dispatch, dispatch_id), db)
        for proof in proofs:
            with self.repo.write() as db:
                job = db.get(OpsDurableJob, job_id)
                jobs._owner(job, token, jobs._utc(self.repo.clock()))
                work = db.get(GroupWork, dispatch_id)
                if recovery.merge_child(db, work, db.get(Dispatch, dispatch_id), proof):
                    rescue.update_charge(work, proof.trial, state="RECEIVED" if proof.received else "REJECTED",
                                         proof=proof.receipt_id)
            self.checkpoint("after_child")
        self.checkpoint("before_settlement")
        with self.repo.write() as db:
            now = self.repo.clock()
            job = db.get(OpsDurableJob, job_id)
            jobs._owner(job, token, jobs._utc(now))
            campaign = self.repo.find(db, who, scope.region, campaign_id)
            work = db.get(GroupWork, dispatch_id)
            settle(db, campaign, work, job, now, owner_token=token)
            if job.status not in jobs.TERMINAL:
                recovery.reconcile_state(db, scope, job, now, "CHILDREN_UNRESOLVED")
            db.flush()
        self.checkpoint("after_settlement")

    def _read_check(self, ctx, branch, operation, dispatch_id, alpha_id, seal, reconciling):
        try:
            reply = ctx.read(branch, lambda reference, timeout: self.transport.read_check(
                ctx.job_id, alpha_id, seal, reference, min(timeout, NETWORK_SECONDS),
            ), operation=operation)
        except OSError:
            reply = None
        with self.repo.write() as db:
            now = self.repo.clock()
            job = db.get(OpsDurableJob, ctx.job_id)
            jobs._owner(job, ctx.owner_token, jobs._utc(now))
            local = JobTransaction(db, now)
            dispatch = db.get(Dispatch, dispatch_id)
            work = db.get(GroupWork, dispatch_id)
            work.reconcile_requested = False
            if not (isinstance(reply, dict) and reply.get("job_id") == job.id
                    and reply.get("manifest") == seal and reply.get("alpha_id") == alpha_id
                    and reply.get("verdict") in {"PASS", "FAIL", "UNKNOWN"} and isinstance(reply.get("checks"), list)):
                recovery.reconcile_state(db, ctx.scope, job, now, "CHECK_UNRESOLVED")
                return
            if reconciling:
                local.adopt_receipt(ctx.scope, job.id, job.revision, jobs.Receipt(f"/alphas/{alpha_id}/check"),
                                    jobs.Settlement(job.id, "RECEIPT_RECOVERED", {"manifest": seal}),
                                    owner_token=ctx.owner_token)
            work.outcomes = {alpha_id: reply}
            work.blocking = None
            settle(db, db.get(Campaign, dispatch.campaign_id), work, job, now, owner_token=ctx.owner_token)

    def sweep(self):
        who = self.repo.identity()
        if who is None:
            return
        with self.repo.sessions() as db:
            self.repo.verify_schema(db)
            series = db.execute(select(Campaign.region, Campaign.id).join(CampaignRun).where(
                Campaign.owner == who.account, Campaign.region.in_(who.regions),
                Campaign.state.in_(("RUNNING", "DRAINING", "PAUSED", "STOPPED")),
            )).all()
        for region, campaign_id in series:
            if not who.allows(region):
                continue
            with self.repo.sessions() as db:
                ids = list(db.scalars(select(Dispatch.job_id).join(GroupWork, GroupWork.dispatch_id == Dispatch.id).join(
                    OpsDurableJob, OpsDurableJob.id == Dispatch.job_id,
                ).where(Dispatch.campaign_id == campaign_id, OpsDurableJob.status.not_in(jobs.TERMINAL))
                    .order_by(func.coalesce(func.json_extract(OpsDurableJob.manifest_json, "$.dispatch_order"), 0),
                              OpsDurableJob.created_at, Dispatch.id)))
            for job_id in ids:
                self.tick(region, campaign_id, job_id)
            self.advance(region, campaign_id)

