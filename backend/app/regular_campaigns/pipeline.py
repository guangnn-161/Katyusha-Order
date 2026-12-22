"""Run the T032 vertical slice using a caller-injected synthetic transport."""
from . import dossier, events, groups, handoffs, ledger
from .adapters import guards, probes, rescue, staged, verification
from .evidence import measurement, quality_pass
from .identity import digest, trial_key
from .ops import finish_local


class Pipeline:
    def __init__(self, transport, clock):
        self.transport, self.clock = transport, clock

    def event(self, db, campaign, step, status, *, candidate="", reason="", job="", parent="", phase="TRAIN", source=""):
        source = digest([step, status, candidate, reason, job, parent, phase])
        events.record(db, campaign.id, source, self.clock(), step=step, status=status,
                      candidate=candidate, reason=reason, job=job, parent=parent, phase=phase, source=source)

    def simulate(self, db, campaign, candidates, step, *, phase="TRAIN"):
        eligible = []
        limits = campaign.preview["limits"]
        for row in candidates:
            settings = row["settings"]
            if step == "robustness":
                settings = {**settings, "verification_period": row["plan"]["holdout_period"]}
            trial = trial_key(campaign.owner, row["expression"], settings, exact=step == "rescue")
            proof = dossier.find(db, campaign, row["candidate_id"])
            if ledger.hold(db, campaign.id, campaign.owner, "SINGLE", trial, step,
                           total_cap=campaign.preview["budget"], step_cap=limits[step]):
                if trial != proof.trial:
                    raise ValueError("That proposal is bound to another trial.")
                eligible.append((trial, row))
            else:
                self.event(db, campaign, step, "BUDGET_SKIPPED", candidate=row["candidate_id"], phase=phase)
        collected = {}
        size = 8 if step == "robustness" else 10
        for offset in range(0, len(eligible), size):
            batch = eligible[offset:offset + size]
            dispatch = groups.register(db, campaign, step, [key for key, _ in batch], self.clock())
            acknowledged = 0
            for trial, row in batch:
                reply = self.transport.simulate(row, step=step, job=dispatch.job_id, trial=trial)
                if reply.get("trial") != trial or reply.get("job") != dispatch.job_id:
                    self.event(db, campaign, step, "RECONCILE_REQUIRED",
                               candidate=row["candidate_id"], job=dispatch.job_id, phase=phase)
                    continue
                if reply.get("receipt") and type(reply.get("received")) is bool:
                    groups.observe_child(db, dispatch, trial, reply["receipt"], received=reply["received"])
                    acknowledged += 1
                if reply.get("receipt") and reply.get("received") is True:
                    collected[row["candidate_id"]] = reply.get("evidence")
                    candidate = dossier.find(db, campaign, row["candidate_id"])
                    dossier.observe(db, candidate, "RECEIPT_ACCEPTED", now=self.clock(), phase=phase,
                                    source="synthetic_fixture", job=dispatch.job_id,
                                    receipt_ref=digest(reply["receipt"]))
                    self.event(db, campaign, step, "RECEIVED", candidate=row["candidate_id"],
                               job=dispatch.job_id, parent=row.get("parent", ""), phase=phase)
            if acknowledged == len(batch):
                finish_local(db, campaign, dispatch, acknowledged, self.clock())
        return collected

    def guarded(self, db, campaign, profile, pool, rows, *, phase="TRAIN"):
        report = guards.preflight(rows, profile, pool, self.transport.safety(profile))
        for row in rows:
            cid = row["candidate_id"]
            data = report.get(cid, {})
            codes = [reason["code"] for reason in data.get("reasons", []) + data.get("warnings", [])]
            self.event(db, campaign, "guard", data.get("status", "NO_VERDICT"),
                       candidate=cid, reason=", ".join(codes), parent=row.get("parent", ""), phase=phase)
        return report

    def native_result(self, db, campaign, row, evidence, lock):
        return self.transport.native_check(row, evidence, lock)

    def develop(self, db, campaign, profile, pool, development):
        return []

    def execute(self, db, campaign, profile, pool):
        rows = staged.plan(profile, pool)
        for row in rows:
            dossier.ensure(db, campaign, row, self.clock(), role="PRIMARY", source="frozen_pool")
        screening = self.guarded(db, campaign, profile, pool, rows)
        probe_rejections = probes.prepare(db, campaign, profile, pool, self.clock())
        kept, saved = [], {}
        for row in rows:
            cid = row["candidate_id"]
            status = screening[cid]["status"]
            if status not in {"PASS", "WARN"}:
                continue
            evidence = self.transport.reuse_saved(row, profile)
            if evidence:
                key = trial_key(campaign.owner, row["expression"], row["settings"])
                ledger.reused(db, campaign.id, "SINGLE", key, "pilot", evidence["reference"])
                saved[cid] = evidence
                dossier.ensure(db, campaign, row, self.clock(), role="PRIMARY", source="saved_result")
                self.event(db, campaign, "pilot", "REUSED", candidate=cid, source=evidence["reference"])
            else:
                kept.append(row)
        outcomes = self.simulate(db, campaign, kept, "pilot") | saved
        development = []
        children = []
        for row in rows:
            cid = row["candidate_id"]
            evidence = outcomes.get(cid)
            if not evidence:
                continue
            train, reason = measurement(evidence.get("train"), phase="TRAIN", days=profile["periods"]["train"],
                                        sources=self.transport.sources)
            if train is None:
                self.event(db, campaign, "ladder", "MISSING_TRAIN", candidate=cid, reason=reason)
                continue
            root_dossier = dossier.find(db, campaign, cid)
            dossier.observe_measurement(db, campaign, root_dossier, evidence["train"], phase="TRAIN",
                                        sources=self.transport.sources, now=self.clock())
            ladder = guards.ladder(train, profile)
            failed = ladder["summary"].get("first_failed_step")
            self.event(db, campaign, "ladder", "CHECKED", candidate=cid,
                       reason=str(failed) if failed is not None else "")
            if quality_pass(train, profile["thresholds"]):
                development.append((row, evidence))
                continue
            child, reasons = rescue.suggest(row, evidence["train"], profile)
            version = digest([root_dossier.trial, evidence["train"], "RESCUE"])
            context = {"rule": "029_RESCUE_ONE_VARIANT", "remaining": campaign.preview["limits"]["rescue"],
                       "alternatives": ["SETTINGS_TUNER", "KEEP_ORIGINAL"]}
            if not child:
                handoffs.resolve(db, root_dossier, sender="LADDER", receiver="RESCUE", purpose="REPAIR",
                                 version=version, state="REJECTED", reason=reasons[0] if reasons else "NO_VARIANT",
                                 now=self.clock(), context=context)
                self.event(db, campaign, "rescue", "INELIGIBLE", candidate=cid, reason=", ".join(reasons))
                continue
            child = {**child, "candidate_id": cid + "-repair", "parent": cid}
            allowed = self.transport.approves("rescue", child, campaign.preview["digest"])
            transfer = handoffs.resolve(db, root_dossier, sender="LADDER", receiver="SETTINGS_TUNER",
                                        purpose="REPAIR", version=version, state="ACCEPTED" if allowed else "WAITING",
                                        reason="VERIFIED_TURNOVER" if allowed else "NEEDS_EXACT_APPROVAL",
                                        now=self.clock(), context={**context, "next_evidence": "REPAIR_RECEIPT"})
            if allowed:
                child["handoff_id"] = transfer.id
                dossier.ensure(db, campaign, child, self.clock(), role="REPAIR", source="settings_tuner")
                children.append(child)
                self.event(db, campaign, "rescue", "APPROVED", candidate=child["candidate_id"], parent=cid)
            else:
                self.event(db, campaign, "rescue", "WAITING_APPROVAL", candidate=cid)
        child_guard = self.guarded(db, campaign, profile, pool, children)
        legal_children = [row for row in children if child_guard[row["candidate_id"]]["status"] in {"PASS", "WARN"}]
        repairs = self.simulate(db, campaign, legal_children, "rescue")
        for row in legal_children:
            evidence = repairs.get(row["candidate_id"])
            if evidence:
                from .models import Handoff
                child_row = dossier.find(db, campaign, row["candidate_id"])
                recorded = dossier.observe_measurement(db, campaign, child_row, evidence.get("train"),
                    phase="TRAIN", sources=self.transport.sources, now=self.clock())
                if recorded:
                    handoffs.complete(db, db.get(Handoff, row["handoff_id"]), child_row.id, self.clock())
                metrics, _ = measurement(evidence.get("train"), phase="TRAIN", days=profile["periods"]["train"],
                                         sources=self.transport.sources)
                if metrics is not None and quality_pass(metrics, profile["thresholds"]):
                    development.append((row, evidence))
        development.extend(self.develop(db, campaign, profile, pool, development))
        selected = []
        for row, evidence in development:
            metrics, reason = measurement(evidence.get("validation"), phase="VALIDATION",
                                          days=profile["periods"]["validation"], sources=self.transport.sources)
            if metrics is not None:
                dossier.observe_measurement(db, campaign, dossier.find(db, campaign, row["candidate_id"]),
                    evidence["validation"], phase="VALIDATION", sources=self.transport.sources, now=self.clock())
            if metrics is not None and quality_pass(metrics, profile["thresholds"]):
                selected.append((row, evidence, metrics))
            else:
                self.event(db, campaign, "validation", "NOT_SELECTED", candidate=row["candidate_id"],
                           reason=reason or "QUALITY_GATE", phase="VALIDATION")
        selected.sort(key=lambda item: (-item[2]["fitness"], item[0]["candidate_id"]))
        calendar, years = self.transport.calendar(profile)
        plans = {row["candidate_id"]: verification.plan(row, profile, calendar, budget=campaign.preview["limits"]["robustness"])
                 for row, _, _ in selected}
        lock = digest([[row["candidate_id"], row["expression"], row["settings"],
                        [v.get("variant_id") for v in plans[row["candidate_id"]]["variants"]]]
                       for row, _, _ in selected])
        self.event(db, campaign, "shortlist", "LOCKED", reason=lock, phase="LOCKED")
        remaining = campaign.preview["limits"]["robustness"]
        results, staging_items = [], []
        for row, evidence, val in selected:
            cid = row["candidate_id"]
            plan = plans[cid]
            check = {"verdict": "INCOMPLETE"}
            if plan["can_confirm"] and plan["required_new_sends"] <= remaining and self.transport.approves(
                "robustness", {"candidate": cid, "variants": plan["variants"]}, lock
            ):
                variants = []
                for variant in plan["variants"]:
                    if not variant.get("variant_id"):
                        continue
                    variants.append({"candidate_id": variant["variant_id"], "expression": variant["expression"],
                                     "settings": self.transport.wire_settings(variant["settings"]),
                                     "parent": cid, "plan": plan, "variant": variant})
                for item in variants:
                    dossier.ensure(db, campaign, item, self.clock(), role="ROBUSTNESS", source="robustness_plan")
                variant_guard = self.guarded(db, campaign, profile, pool, variants, phase="LOCKED")
                evidence_by_variant = self.simulate(db, campaign, [
                    v for v in variants if variant_guard[v["candidate_id"]]["status"] in {"PASS", "WARN"}
                ], "robustness", phase="LOCKED")
                remaining -= sum(value is not None for value in evidence_by_variant.values())
                check = verification.evaluate(
                    plan, self.transport.baseline(row, plan), evidence_by_variant,
                    calendar=calendar, years=years, seed=42,
                )
            else:
                self.event(db, campaign, "robustness", "WAITING_OR_INCOMPLETE", candidate=cid,
                           reason=", ".join(plan["blockers"]) or "BUDGET_OR_APPROVAL", phase="LOCKED")
            native = self.native_result(db, campaign, row, evidence, lock)
            subject = dossier.find(db, campaign, cid)
            if native.get("alpha_id"):
                dossier.bind(db, campaign, subject, {"account": campaign.owner, "trial": subject.trial,
                    "alpha_id": native["alpha_id"], "verified": True, "synthetic": True}, self.clock())
            dossier.observe(db, subject, "NATIVE_CHECK", phase="FINAL", now=self.clock(),
                            source="synthetic_fixture", checks=native["checks"])
            admission = verification.staging(campaign.owner, campaign.region, native, check, staging_items)
            if admission["status"] == "ELIGIBLE":
                staging_items.append({"alpha_id": native["alpha_id"], "account_id": campaign.owner,
                                      "region": campaign.region, "status": "STAGED"})
            for name, status in (("robustness", check["verdict"]), ("brain_check", native["verdict"]),
                                 ("staging", admission["status"])):
                self.event(db, campaign, name, status, candidate=cid, phase="FINAL")
            results.append({"candidate": cid, "dossier_id": subject.id, "expression": row["expression"], "parent": row.get("parent"),
                            "validation": val, "alpha_id": native.get("alpha_id"), "native": native["verdict"],
                            "robustness": check["verdict"], "staging": admission["status"],
                            "reasons": admission["reasons"]})
        directions = {}
        if campaign.draft.get("direction_plan"):
            from .search import runtime_state
            directions["directions"] = runtime_state(db, campaign)
        return {"source": "SYNTHETIC_FIXTURE", "locked": lock, "shortlist": results, **directions,
                "budget": ledger.totals(db, campaign.id), "probe_drafts": probes.list_for_campaign(db, campaign),
                "probe_rejections": probe_rejections, "guard": [
                    {"candidate": row["candidate_id"], "dossier_id": dossier.find(db, campaign, row["candidate_id"]).id,
                     "expression": row["expression"], "status": screening[row["candidate_id"]]["status"]}
                    for row in rows
                ]}
