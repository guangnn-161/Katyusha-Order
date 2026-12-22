
"""Drive two frozen playbooks through shared durable simulation and read boundaries."""
from itertools import zip_longest

from sqlalchemy import select

from app.db.models import OpsDurableJob
from app.heuristics.is_protocol import compute_slice_metrics
from app.ops_center import jobs
from . import arms, dossier, events, handoffs, ledger, locks, reports
from .adapters import guards, rescue, verification
from .dispatch import DurablePipeline, WaitingForEvidence, plan_group
from .evidence import quality_pass
from .identity import digest
from .models import Claim, ComparisonArm, ComparisonRound, Dispatch, GroupWork, Member
from .sources import provenance


class PairedPipeline(DurablePipeline):
    def emit(self, db, campaign, arm, step, status, *, row=None, reason="", phase="TRAIN", job=""):
        candidate = dossier.proposal_id(campaign.id, arm, row["candidate_id"]) if row else ""
        events.record(db, campaign.id, digest([arm, step, status, candidate, reason, phase, job]), self.clock(),
                      arm=arm, step=step, status=status, candidate=candidate, reason=reason, phase=phase, job=job)

    def execute(self, db, campaign, profile, pool):
        snapshots = {arm: db.get(ComparisonArm, (campaign.id, arm)).snapshot for arm in arms.ARMS}
        pilot = self._round(db, campaign, "pilot", lambda: self._pilot(db, campaign, profile, snapshots, pool))
        roots = self._collect(db, campaign, pilot)
        repair = self._round(db, campaign, "rescue", lambda: self._repairs(db, campaign, profile, snapshots, roots))
        children = self._collect(db, campaign, repair)
        selected, plans, variants = self._shortlists(db, campaign, profile, snapshots, roots, children)
        lock = locks.close(db, campaign, {arm: [row[0]["candidate_id"] for row in selected[arm]] for arm in arms.ARMS},
                           self._lock_details(selected, plans, variants), self.clock(),
                           exploratory=any(item["warnings"] for item in snapshots.values()))
        for arm in arms.ARMS:
            self.emit(db, campaign, arm, "shortlist", "LOCKED", reason=lock.digest, phase="LOCKED")
        audit = self._round(db, campaign, "robustness", lambda: variants)
        robustness = self._collect(db, campaign, audit)
        outcomes = self._finish(db, campaign, profile, selected, plans, robustness, lock)
        comparison = reports.publish(db, campaign, self.clock(), outcomes)
        return {"source": "SYNTHETIC_FIXTURE", "locked": lock.digest, "shortlist": [], "guard": [],
                "budget": ledger.totals(db, campaign.id), "comparison": comparison}

    def _guard(self, db, campaign, arm, profile, snapshot, rows, *, role, phase):
        verified = {}
        for row in rows:
            subject = dossier.ensure(db, campaign, row, self.clock(), role=role, source=arm + "_frozen", arm=arm)
            verified[row["candidate_id"]] = subject
        safety = snapshot["safety"]
        current = self.transport.safety(profile)
        old = guards.preflight(rows, profile, {"corpus": snapshot["corpus"]}, safety) if rows else {}
        # Current safety is a veto. It never creates a new positive signal for either branch.
        new = guards.preflight(rows, profile, {"corpus": snapshot["corpus"]}, current) if rows and current != safety else old
        allowed = []
        for row in rows:
            ref = row["candidate_id"]
            verdict = old[ref]
            now_verdict = new[ref]
            warning_ids = set()
            for check in (verdict, now_verdict):
                warning_ids.update(item["code"] for item in check.get("warnings", ()))
            status = verdict["status"] if now_verdict["status"] in {"PASS", "WARN"} else now_verdict["status"]
            reason = ", ".join(reason["code"] for reason in now_verdict.get("reasons", ()))
            self.emit(db, campaign, arm, "guard", status, row=row, reason=reason, phase=phase)
            if status != verdict["status"]:
                self.emit(db, campaign, arm, "safety", "DESIGN_CHANGED", row=row,
                          reason="CURRENT_GUARD_VETO", phase=phase)
            if status in {"PASS", "WARN"}:
                allowed.append({**row, "trial": verified[ref].trial, "warnings": sorted(warning_ids)})
        return allowed

    def _pilot(self, db, campaign, profile, snapshots, pool):
        proposals = {}
        for arm in arms.ARMS:
            snapshot = snapshots[arm]
            rows = [{"candidate_id": "root-" + str(i + 1), "expression": expr, "settings": profile["settings"],
                     "proposal_origins": provenance(pool, expr)}
                    for i, expr in enumerate(snapshot["expressions"])]
            by_expression = {row["expression"]: row for row in rows}
            for row in rows:
                self.emit(db, campaign, arm, "proposed", "PROPOSED", row=row)
            ordered = [by_expression[expr] for expr in snapshot["order"]]
            accepted = self._guard(db, campaign, arm, profile, snapshot, ordered, role="PRIMARY", phase="TRAIN")
            planned = []
            for row in accepted:
                saved = self.transport.reuse_saved(row, profile)
                if saved and (reference := saved.get("reference")):
                    allowed = {phase: arms.phase_evidence(saved, phase, profile["periods"][phase],
                                                          sources=self.transport.sources)
                               for phase in ("train", "validation")}
                    if any(allowed.values()):
                        if (saved.get("verified") is True and saved.get("trial") == row["trial"]
                                and saved.get("account") == campaign.owner
                                and isinstance(saved.get("alpha_id"), str) and saved["alpha_id"].startswith("FIXTURE-")):
                            allowed["alpha_id"] = saved["alpha_id"]
                        planned.append({**row, "reuse": reference, "saved": allowed})
                        continue
                planned.append(row)
            proposals[arm] = planned
        return proposals

    def _repairs(self, db, campaign, profile, snapshots, roots):
        result = {}
        for arm in arms.ARMS:
            rows = []
            for row, raw in roots[arm]:
                train = self._measure(db, campaign, arm, row, raw, profile, "train")
                if train is None:
                    self.emit(db, campaign, arm, "fitness", "MISSING", row=row, reason="NO_VERIFIED_TRAIN")
                    continue
                passed = quality_pass(train["metrics"], profile["thresholds"])
                self.emit(db, campaign, arm, "fitness",
                          "PASS" if train["metrics"].get("fitness", -1) is not None
                          and train["metrics"].get("fitness", -1) >= profile["thresholds"]["fitness"] else "FAIL", row=row)
                if passed or not campaign.preview["limits"]["rescue"]:
                    continue
                child, reasons = rescue.suggest(row, train, profile)
                parent = dossier.find(db, campaign, row["candidate_id"], arm=arm)
                version = digest([parent.trial, train, "COMPARISON_REPAIR"])
                allowed = bool(child and self.transport.approves("rescue", child, campaign.preview["digest"]))
                transfer = handoffs.resolve(db, parent, sender="LADDER", receiver="SETTINGS_TUNER", purpose="REPAIR",
                    version=version, state="ACCEPTED" if allowed else "REJECTED",
                    reason="VERIFIED_TURNOVER" if allowed else (reasons[0] if reasons else "NEEDS_EXACT_APPROVAL"),
                    now=self.clock(), context={"rule": "029_RESCUE_ONE_VARIANT"})
                if allowed:
                    rows.append({"candidate_id": row["candidate_id"] + "-repair", "parent": row["candidate_id"],
                                 "expression": child["expression"], "settings": child["settings"], "handoff_id": transfer.id})
            for row in rows:
                self.emit(db, campaign, arm, "proposed", "PROPOSED", row=row)
            result[arm] = self._guard(db, campaign, arm, profile, snapshots[arm], rows, role="REPAIR", phase="TRAIN")
        return result

    def _shortlists(self, db, campaign, profile, snapshots, roots, children):
        selected, plans, variants = {}, {}, {}
        days = profile["periods"]["final"]
        for arm in arms.ARMS:
            rows = {}
            for row, evidence in [*roots[arm], *children[arm]]:
                train = self._measure(db, campaign, arm, row, evidence, profile, "train")
                if row.get("handoff_id") and train:
                    from .models import Handoff

                    subject = dossier.find(db, campaign, row["candidate_id"], arm=arm)
                    handoffs.complete(db, db.get(Handoff, row["handoff_id"]), subject.id, self.clock())
                if train is None or not quality_pass(train["metrics"], profile["thresholds"]):
                    continue
                validation = self._measure(db, campaign, arm, row, evidence, profile, "validation")
                passed = bool(validation and quality_pass(validation["metrics"], profile["thresholds"]))
                self.emit(db, campaign, arm, "validation", "SELECTABLE" if passed else "NOT_SELECTED",
                          row=row, phase="VALIDATION")
                if passed:
                    rows[row["candidate_id"]] = (row, evidence, {"train": train["metrics"], "validation": validation["metrics"]})
            ranked = locks.choose([dict(row, **metrics) for row, _, metrics in rows.values()], arms.SHORTLIST)
            selected[arm] = [rows[entry["candidate_id"]] for entry in ranked]
            plans[arm], variants[arm] = {}, []
            reserve = campaign.preview["limits"]["robustness"]
            for row, _, _ in selected[arm]:
                plan = verification.plan(row, profile, days, budget=reserve)
                if not plan["can_confirm"] or plan["required_new_sends"] > reserve:
                    continue
                plans[arm][row["candidate_id"]] = plan
                locked_variants = [{"candidate_id": variant["variant_id"], "expression": variant["expression"],
                                    "settings": self.transport.wire_settings(variant["settings"]),
                                    "parent": row["candidate_id"], "plan": plan, "variant": variant}
                                   for variant in plan["variants"] if variant.get("variant_id")]
                variants[arm] = self._guard(db, campaign, arm, profile, snapshots[arm], locked_variants,
                                            role="ROBUSTNESS", phase="LOCKED")
                break
        return selected, plans, variants

    def _lock_details(self, selected, plans, variants):
        return {arm: {
            "ordered": [{"candidate_id": row["candidate_id"], "trial": row["trial"], "expression": row["expression"],
                         "settings": row["settings"], "checks": ["NATIVE_REGULAR",
                             *[v["variant"]["variant_id"] for v in variants[arm] if v["parent"] == row["candidate_id"]]]}
                        for row, _, _ in selected[arm]],
            "audit": [{"candidate_id": row["candidate_id"], "trial": row["trial"],
                       "expression": row["expression"], "settings": row["settings"]} for row in variants[arm]],
            "plan_hashes": {key: plan["fingerprint"] for key, plan in plans[arm].items()},
        } for arm in arms.ARMS}

    def _round(self, db, campaign, step, make):
        existing = db.get(ComparisonRound, (campaign.id, step))
        if existing:
            return existing
        proposed = make()
        requests = {arm: [] for arm in arms.ARMS}
        outgoing = {arm: [] for arm in arms.ARMS}
        owner = {}
        limits = campaign.preview["limits"]
        for arm in arms.ARMS:
            for row in proposed[arm]:
                trial = row["trial"]
                if row.get("reuse"):
                    ledger.reused(db, campaign.id, arm, trial, step, row["reuse"])
                    requests[arm].append(row)
                    self.emit(db, campaign, arm, step, "REUSED", row=row)
                    continue
                if db.get(Claim, (campaign.id, arm, trial)):
                    continue
                member = ledger.physical_member(db, campaign.id, campaign.owner, trial)
                if member:
                    accepted = ledger.join_verified(db, campaign_id=campaign.id, owner=campaign.owner, arm=arm,
                                                    trial=trial, step=step, total_cap=arms.BUDGET, step_cap=limits[step])
                else:
                    accepted = ledger.hold(db, campaign.id, campaign.owner, arm, trial, step,
                                           total_cap=arms.BUDGET, step_cap=limits[step])
                if not accepted:
                    self.emit(db, campaign, arm, step, "BUDGET_OR_PRIOR_ATTEMPT", row=row)
                    continue
                wire = {key: row[key] for key in ("candidate_id", "expression", "settings", "trial")}
                if row.get("parent"):
                    wire["parent"] = row["parent"]
                if row.get("handoff_id"):
                    wire["handoff_id"] = row["handoff_id"]
                if step == "robustness":
                    wire["plan"] = {key: row["plan"][key] for key in ("fingerprint", "holdout_period")}
                    wire["variant"] = {key: row["variant"][key] for key in ("variant_id", "kind")}
                requests[arm].append(wire)
                if member:
                    continue
                if trial not in owner:
                    owner[trial] = arm
                    outgoing[arm].append({"trial": trial, "candidate": wire, "arms": [arm], "warnings": row["warnings"]})
                else:
                    item = next(item for item in outgoing[owner[trial]] if item["trial"] == trial)
                    item["arms"].append(arm)
                    item["warnings"] = sorted(set(item["warnings"] + row["warnings"]))
        size = 8 if step == "robustness" else 10
        batches = {arm: [(arm, items[i:i+size]) for i in range(0, len(items), size)] for arm, items in outgoing.items()}
        groups = []
        for pair in zip_longest(*(batches[arm] for arm in arms.ARMS)):
            for batch in (item for item in pair if item):
                arm, items = batch
                warnings = {value for item in items for value in item.pop("warnings")}
                work = plan_group(db, campaign, step, items, self.clock(), arm=arm, order=len(groups),
                                  basis=digest([step, arm, [item["trial"] for item in items]]), warnings=warnings)
                groups.append(work.dispatch_id)
        frozen = ComparisonRound(campaign_id=campaign.id, stage=step, plans=requests,
                                 groups=groups, sealed_at=self.clock().isoformat())
        db.add(frozen)
        db.flush()
        return frozen

    def _collect(self, db, campaign, round_):
        stage = round_.stage
        groups = [db.get(Dispatch, key) for key in round_.groups]
        if any(db.get(OpsDurableJob, row.job_id).status not in jobs.TERMINAL for row in groups):
            raise WaitingForEvidence
        result = {arm: [] for arm in arms.ARMS}
        for arm in arms.ARMS:
            for row in round_.plans[arm]:
                if row.get("reuse"):
                    result[arm].append((row, row["saved"]))
                    continue
                claim = db.get(Claim, (campaign.id, arm, row["trial"]))
                if claim and claim.state == "HELD":
                    raise WaitingForEvidence
                member = ledger.physical_member(db, campaign.id, campaign.owner, row["trial"])
                if member is None or member.state != "RECEIVED":
                    continue
                work = db.get(GroupWork, member.dispatch_id)
                accepted = work.outcomes.get(row["trial"])
                if not accepted or not accepted["received"]:
                    continue
                job = db.get(Dispatch, member.dispatch_id).job_id
                phase = "LOCKED" if stage == "robustness" else "TRAIN"
                candidate = dossier.find(db, campaign, row["candidate_id"], arm=arm)
                dossier.observe(db, candidate, "RECEIPT_ACCEPTED", now=self.clock(), phase=phase,
                                source="synthetic_fixture", job=job, receipt_ref=digest(accepted["receipt_id"]))
                self.emit(db, campaign, arm, stage, "RECEIVED", row=row, phase=phase, job=job)
                result[arm].append((row, accepted["evidence"] or {}))
        return result

    def _measure(self, db, campaign, arm, row, evidence, profile, phase):
        raw = arms.phase_evidence(evidence, phase, profile["periods"][phase], sources=self.transport.sources)
        if raw:
            candidate = dossier.find(db, campaign, row["candidate_id"], arm=arm)
            dossier.observe_measurement(db, campaign, candidate, raw, phase=phase.upper(),
                                        sources=self.transport.sources, now=self.clock())
        return raw

    def _finish(self, db, campaign, profile, selected, plans, audited, lock):
        wait, results = False, {arm: [] for arm in arms.ARMS}
        for arm in arms.ARMS:
            for row, evidence, _ in selected[arm]:
                cid = row["candidate_id"]
                audit = {"verdict": "INCOMPLETE"}
                if plan := plans[arm].get(cid):
                    values = {variant["candidate_id"]: raw for variant, raw in audited[arm] if variant["parent"] == cid}
                    audit = verification.evaluate(plan, self.transport.baseline(row, plan), values,
                        calendar=profile["periods"]["final"], years=self.transport.calendar(profile)[1], seed=42)
                try:
                    native = self.native_result(db, campaign, row, evidence, lock.digest)
                except WaitingForEvidence:
                    wait = True
                    continue
                candidate = dossier.find(db, campaign, cid, arm=arm)
                identifier = native.get("alpha_id")
                if (profile.get("synthetic") is True and isinstance(identifier, str) and identifier.startswith("FIXTURE-")
                        and identifier == evidence.get("alpha_id")):
                    dossier.bind(db, campaign, candidate, {"account": campaign.owner, "trial": candidate.trial,
                        "alpha_id": identifier, "verified": True, "synthetic": True}, self.clock())
                else:
                    identifier = None
                    native = {**native, "alpha_id": None, "verdict": "UNKNOWN"}
                dossier.observe(db, candidate, "NATIVE_CHECK", phase="FINAL", now=self.clock(),
                                source="synthetic_fixture", checks=native["checks"])
                final = None
                if locks.visible(db, campaign.id, arm):
                    final = self._measure(db, campaign, arm, row, evidence, profile, "final")
                admission = verification.staging(campaign.owner, campaign.region, native, audit, [])
                self.emit(db, campaign, arm, "robustness", audit["verdict"], row=row, phase="FINAL")
                self.emit(db, campaign, arm, "brain_check", native["verdict"], row=row, phase="FINAL")
                self.emit(db, campaign, arm, "staging", admission["status"], row=row, phase="FINAL")
                from app.heuristics.dossier import normalize_checks

                checks = {c["name"]: c for c in normalize_checks(native["checks"])}
                corr = [checks[name] for name in ("SELF_CORRELATION", "PROD_CORRELATION")]
                corr_status = ("FAIL" if any(c["status"] == "FAIL" for c in corr) else "PASS" if all(
                    c["status"] in {"PASS", "WARNING"} and c["value"] is not None for c in corr) else "UNKNOWN")
                self.emit(db, campaign, arm, "corr_gate", corr_status, row=row, phase="FINAL")
                results[arm].append(dict(candidate_id=cid, dossier_id=candidate.id, trial=candidate.trial,
                    expression=candidate.expression, alpha_id=identifier, native=native["verdict"],
                    robustness=audit["verdict"], staging=admission["status"], final_points=final["pnl_points"] if final else []))
        if wait:
            raise WaitingForEvidence
        # Synthetic identifiers never become BRAIN links. Also exclude fixture ID collisions across trials.
        by_id = {}
        for rows in results.values():
            for row in rows:
                if row["alpha_id"]:
                    by_id.setdefault(row["alpha_id"], set()).add(row["trial"])
        for rows in results.values():
            for row in rows:
                if row["alpha_id"] and len(by_id[row["alpha_id"]]) != 1:
                    row.update(alpha_id=None, native="UNKNOWN", staging="BLOCKED")
        return results
