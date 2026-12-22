"""Durable, owner-scoped orchestration for the native Regular evolutionary search."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import math
import random
import secrets
import time

from sqlalchemy import text

from app.db import models as M
from app.db.base import SessionLocal
from app.experiment_core import repository
from app.experiment_core.identity import regular_identity, stable_json, sha256_text
from . import service as evo
from .maps import elite_map

VERSION = 1
ARMS = ["typed_gp", "beam", "hill", "anneal", "tabu", "mcts"]
OPEN = {"reserved", "pending", "unknown", "sending"}
METRICS = (
    "fitness",
    "sharpe",
    "turnover",
    "returns",
    "drawdown",
    "margin",
    "self_corr",
    "prod_corr",
)


@contextmanager
def write():
    with SessionLocal.begin() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        yield db


def require(db, owner, rid):
    run = db.get(M.SearchRun, rid)
    if not owner or not run or run.owner != owner or run.kind != "evolution":
        raise ValueError("Unknown study")
    return run


def trials(db, run):
    return (
        db.query(M.SearchTrial)
        .filter_by(owner=run.owner, run_id=run.run_id)
        .order_by(M.SearchTrial.ordinal)
        .all()
    )


def render(t):
    return dict(
        json.loads(t.data_json),
        ordinal=t.ordinal,
        phase=t.phase,
        source=t.source,
        status=t.status,
        receipt=t.receipt,
        group_id=t.group_id,
        generation=t.generation,
    )


def cost(rows):
    return dict(
        accepted=sum(bool(r["receipt"]) and r["source"] == "brain" for r in rows),
        unknown=sum(r["status"] in ("sending", "unknown") for r in rows),
        reserved=sum(r["status"] == "reserved" for r in rows),
        pending=sum(r["status"] == "pending" for r in rows),
        reused=sum(r["source"] == "cache" for r in rows),
        failed=sum(r["status"] == "error" for r in rows),
        passed=sum(r.get("passed") is True for r in rows),
    )


def prepare(owner, protocol):
    if not owner:
        raise ValueError("Missing owner")
    validated = evo.validate_seeds(protocol)
    if not validated["valid"] or validated["invalid"]:
        raise ValueError("Invalid field, grammar or operator in seed")
    p = dict(protocol, expressions=validated["valid"])
    encoded = json.dumps(p, ensure_ascii=False, allow_nan=False)
    digest = sha256_text(owner + "\n" + encoded)
    with write() as db:
        if p.get("parent_run_id"):
            require(db, owner, p["parent_run_id"])
        row = M.SearchRun(
            owner=owner,
            protocol_json=encoded,
            seed=p["random_seed"],
            budget=p["max_new"],
            preview_id=secrets.token_hex(16),
            digest=digest,
        )
        db.add(row)
        db.flush()
        return dict(
            run_id=row.run_id,
            preview_id=row.preview_id,
            digest=digest,
            parent_run_id=p.get("parent_run_id"),
            max_new=row.budget,
            pilot_budget=row.budget - p["robustness_budget"],
            robustness_budget=p["robustness_budget"],
            candidates=p["candidate_count"],
            random_seed=row.seed,
            cache_hits=None,
            domains={
                k: p[k]
                for k in ("universes", "neutralizations", "decays", "truncations")
            },
            settings={
                k: p[k]
                for k in (
                    "region",
                    "delay",
                    "instrument",
                    "nan_handling",
                    "speed_profile",
                    "concurrency",
                )
            },
            expressions=p["expressions"],
            expires_at=row.created_at + 900,
        )


def confirm(owner, rid, job):
    with write() as db:
        run = require(db, owner, rid)
        if run.status != "preview" or time.time() >= run.created_at + 900:
            raise ValueError("Expired or used preview")
        run.status, run.job_id = "running", job


def control(owner, rid, job, action, next_job=None):
    with write() as db:
        run = require(db, owner, rid)
        if (
            not job
            or run.job_id != job
            or run.status in ("done", "cancelled", "preview")
        ):
            raise ValueError("Wrong job or terminal study")
        records = trials(db, run)
        if action == "resume":
            if (
                not next_job
                or run.status not in ("paused", "reconcile", "interrupted")
                or any(t.status in ("sending", "unknown") for t in records)
            ):
                raise ValueError("Reconcile ambiguous attempts before resuming")
            run.status, run.job_id = "running", next_job
            if run.command != "cancel":
                run.command = ""
            cp = json.loads(run.checkpoint_json)
            cp.pop("reason", None)
            run.checkpoint_json = json.dumps(cp)
        elif action in ("pause", "cancel"):
            if run.command == "cancel":
                raise ValueError("Cancellation already requested")
            run.command = action
            if run.status != "running" and action == "cancel":
                for t in records:
                    if t.status == "reserved":
                        t.status = "cancelled"
                run.status = (
                    "reconcile"
                    if any(
                        t.status in ("pending", "sending", "unknown") for t in records
                    )
                    else "cancelled"
                )
        else:
            raise ValueError("Invalid action")
        run.updated_at = time.time()


def detail(owner, rid, page=1, size=100):
    with SessionLocal() as db:
        run = db.get(M.SearchRun, rid)
        if not owner or not run or run.owner != owner or run.kind != "evolution":
            return None
        p = json.loads(run.protocol_json)
        rows = [render(t) for t in trials(db, run)]
        cp = json.loads(run.checkpoint_json)
        grouped = defaultdict(list)
        for row in rows:
            grouped[(row["generation"], row["phase"])].append(row)
        return dict(
            run_id=rid,
            status=run.status,
            job_id=run.job_id,
            command=run.command,
            cost=cost(rows),
            budget=run.budget,
            robustness_budget=p["robustness_budget"],
            random_seed=run.seed,
            parent_run_id=p.get("parent_run_id"),
            source=p.get("source"),
            protocol={
                k: p[k]
                for k in (
                    "expressions",
                    "fields",
                    "instrument",
                    "region",
                    "delay",
                    "universes",
                    "neutralizations",
                    "decays",
                    "truncations",
                    "nan_handling",
                    "candidate_count",
                    "speed_profile",
                    "concurrency",
                )
            },
            generations=[
                dict(generation=g, phase=ph, total=len(group), **cost(group))
                for (g, ph), group in grouped.items()
            ],
            total=len(rows),
            page=page,
            trials=rows[(page - 1) * size : page * size],
            cursor={
                k: cp.get(k)
                for k in ("phase", "generation", "group", "reason", "version")
            },
            map=elite_map(rid, "regular_live", rows),
            survivors=cp.get("survivors", []),
            observations=sum(1 for _ in evo.observations(p, rows)),
        )


def _cost_left(p, rows, phase):
    pilot = phase == "pilot"
    limit = p["max_new"] - p["robustness_budget"] if pilot else p["robustness_budget"]
    return limit - sum(
        r["source"] == "brain" and r["status"] != "cancelled"
        for r in rows
        if r["phase"] == phase
    )


def _settings(p, genes):
    return {
        **{k: p[k] for k in ("instrument", "region", "delay", "nan_handling")},
        **genes,
        "test_period": "P0Y",
        "pasteurization": "ON",
        "unit_handling": "VERIFY",
        "visualization": False,
        "max_trade": "OFF",
        "simulation_version": "ace-sim-v2",
    }


def _rank(p, rows):
    archive = {}
    evidence = defaultdict(list)
    for row in rows:
        if row["status"] != "done" or row.get("fitness") is None:
            continue
        expr = row["expression"]
        evidence[expr].append(dict(row, expr=expr))
        item = evo._aggregate(
            evidence[expr], expr, row.get("parent", ""), row.get("mutation", "")
        )
        item.update(
            settings=row["settings"],
            strategy=row.get("strategy", "typed_gp"),
            birth_generation=row["generation"] - 1,
        )
        archive[expr] = item
    pop = list(archive.values())
    for item in pop:
        item["novelty"] = evo._novelty(item["expression"], pop)
    return archive, evo._pareto(pop)


def _next(p, cp, rows):
    """Restore both RNG streams. Proposed groups are immutable once checkpointed."""
    seed = p["random_seed"]
    rng = random.Random(seed)
    bandit = evo.ThompsonBandit(ARMS, state=cp.get("bandit"), seed=seed + 17)
    if cp.get("rng"):
        rng.setstate(evo._tuple_tree(cp["rng"]))
        bandit.rng.setstate(evo._tuple_tree(cp["bandit_rng"]))
    for r in rows[cp.get("learned", 0) :]:
        if r["phase"] == "pilot" and r["status"] == "done":
            bandit.update(
                r.get("strategy", "typed_gp"), max(0, min(1, r["fitness"] / 2))
            )
    archive, ranking = _rank(p, rows)
    cp.update(
        learned=len(rows),
        survivors=ranking[: p["elite_size"]],
        bandit=bandit.snapshot(),
    )
    evaluated = {r["expression"] for r in rows if r["phase"] == "pilot"}
    gen = cp["generation"]
    if len(evaluated) < p["candidate_count"] and cp["phase"] == "pilot":
        parents = cp.get("parents", p["expressions"])
        if ranking:
            chosen, _ = evo._select_research_parents(ranking, p["elite_size"], p)
            parents = [r["expression"] for r in chosen] or parents
        wanted = min(p["population_size"], p["candidate_count"] - len(evaluated))
        pool = evo._adaptive_candidates(
            parents,
            p["fields"],
            wanted,
            evaluated,
            p["max_operators"],
            p["categories"],
            p["direction"],
            archive,
            rng,
            bandit,
            gen,
            search_profile=p["speed_profile"],
        )
        pool = [c for c in pool if c["expression"] not in evaluated][:wanted]
        if pool:
            cp.update(
                generation=gen + 1,
                parents=parents,
                rng=rng.getstate(),
                bandit_rng=bandit.rng.getstate(),
                bandit=bandit.snapshot(),
            )
            batch = evo.proposals(p, rows, len(pool), seed + 1009 * gen)
            return [
                dict(
                    **{
                        k: c.get(k, "")
                        for k in ("expression", "parent", "strategy", "mutation")
                    },
                    **prop,
                )
                for c, prop in zip(pool, batch, strict=True)
            ]
    if cp["phase"] == "robustness" or not ranking or not p["robustness_budget"]:
        return []
    cp["phase"] = "robustness"
    # Promote the same ranked survivors, varying only the approved market pair.
    from app.experiment_core.algorithms import successive_halving

    keep = max(
        p["elite_size"], math.ceil(len(ranking) / (2 if p["preset"] == "robust" else 3))
    )
    while len(ranking) > keep:
        ranking = successive_halving(
            ranking,
            lambda r: -1000 * r["pareto_rank"] + r["selection_score"],
            min_keep=keep,
        )
    promoted = []
    pairs = [(u, n) for u in p["universes"] for n in p["neutralizations"]]
    observations = sum(1 for _ in evo.observations(p, rows))
    for step in range(1, min(len(pairs), p["robustness_budget"] + 1)):
        for item in ranking:
            st = item["settings"]
            pos = pairs.index((st["universe"], st["neutralization"]))
            u, n = pairs[(pos + step) % len(pairs)]
            promoted.append(
                dict(
                    expression=item["expression"],
                    parent=item["parent"],
                    mutation=item["mutation"],
                    mode="robustness",
                    observations=observations,
                    settings=dict(st, universe=u, neutralization=n),
                )
            )
            if len(promoted) >= p["robustness_budget"]:
                return promoted
    return promoted


def _guards(owner, transport, db):
    identity = None
    if isinstance(transport, evo.sim.EvolutionTransport):
        def identity():
            transport._check()
            return transport.scope.account, transport.scope.windows_user
    return evo.quality.BranchGuards("evolution", account=owner, db=db, identity_provider=identity)


def _plan(owner, rid, p, cp, rows, transport=None):
    proposals = _next(p, cp, rows)
    phase = cp["phase"]
    left = _cost_left(p, rows, phase)
    grammar = p["specification"]["mutation_grammar"]
    staged = []
    groups = defaultdict(list)
    with write() as db:
        run = require(db, owner, rid)
        if run.command or run.status != "running":
            return
        known = {t.fingerprint for t in trials(db, run)}
        prepared = []
        for proposal in proposals:
            expr = proposal["expression"]
            st = _settings(p, proposal["settings"])
            key = regular_identity(owner, expr, grammar, st)
            if key in known:
                continue
            known.add(key)
            cached = repository.regular_evidence(db, owner, grammar, expr, st)
            prepared.append((proposal, expr, st, key, cached))
        guards = _guards(owner, transport, db)
        verdicts = guards.preflight(p["region"], [
            evo.quality.candidate(key, expr, st) for _, expr, st, key, cached in prepared if not cached
        ]) if left > 0 else {}
        baselines = {row["expression"]: row["ordinal"] for row in rows
                     if row["phase"] == "pilot" and row["status"] == "done" and row.get("alpha_id")}
        for proposal, expr, st, key, cached in prepared:
            verdict = verdicts.get(key, {})
            blocked = verdict.get("status") in evo.quality.BLOCKED
            if not cached and not blocked:
                if left <= 0:
                    continue
                if not repository.regular_lease(db, owner, key, rid):
                    raise ValueError("Another study holds this evaluation")
                left -= 1
            data = dict(
                proposal,
                settings=st,
                grammar=grammar,
                complexity=evo._complexity(expr),
                fitness=None,
                reason="",
                alpha_id=None,
            )
            if cached:
                data.update(
                    {k: cached.get(k) for k in (*METRICS, "alpha_id", "passed")}
                )
            if verdict:
                data["preflight"] = verdict
            if blocked:
                data["reason"] = verdict["status"]
            parent = proposal.get("parent")
            if phase == "pilot" and parent != expr and parent in baselines:
                data["baseline_ordinal"] = baselines[parent]
            trial = M.SearchTrial(
                owner=owner,
                run_id=rid,
                ordinal=len(rows) + len(staged) + 1,
                generation=cp["generation"],
                phase=phase,
                fingerprint=key,
                group_id=0,
                source="cache" if cached else "quality_guards" if blocked else "brain",
                status="done" if cached else verdict["status"].lower() if blocked else "reserved",
                data_json=stable_json(data),
            )
            staged.append(trial)
            if not cached and not blocked:
                groups[stable_json(st)].append(trial)
        for group in groups.values():
            for i in range(0, len(group), 10):
                cp["group"] += 1
                for trial in group[i : i + 10]:
                    trial.group_id = cp["group"]
        db.add_all(staged)
        db.flush()
        snapshot = [render(t) for t in trials(db, run)]
        cp.update(
            cost=cost(snapshot),
            ordinal=len(snapshot),
            live_map=elite_map(rid, "regular_live", snapshot),
        )
        if not staged:
            cp["reason"] = (
                "budget" if left <= 0 else "complete" if not proposals else "exhausted"
            )
            run.status = "done"
        run.checkpoint_json = json.dumps(cp, allow_nan=False)
        run.updated_at = time.time()


def _attempt(owner, rid, gid, transport, cancel):
    with write() as db:
        run = require(db, owner, rid)
        group = (
            db.query(M.SearchTrial)
            .filter_by(owner=owner, run_id=rid, group_id=gid)
            .order_by(M.SearchTrial.ordinal)
            .all()
        )
        if (
            run.command
            or run.status != "running"
            or cancel()
            or not all(t.status == "reserved" for t in group)
        ):
            return False
        batch = [render(t) for t in group]
        p = json.loads(run.protocol_json)
        if (
            _cost_left(p, [render(t) for t in trials(db, run)], group[0].phase) < 0
            or transport.remaining is not None
            and transport.remaining < len(group)
        ):
            run.command = "pause"
            run.checkpoint_json = json.dumps(
                dict(json.loads(run.checkpoint_json), reason="quota")
            )
            return False
        for trial in group:
            trial.status = "sending"
    # From this boundary a crash must never be treated as a rejection.
    try:
        receipt = transport.submit(batch)
        if not receipt:
            raise ValueError("No receipt")
    except Exception:
        with write() as db:
            run = require(db, owner, rid)
            run.status = "reconcile"
            for t in db.query(M.SearchTrial).filter_by(
                owner=owner, run_id=rid, group_id=gid
            ):
                t.status = "unknown"
        return False
    with write() as db:
        for t in db.query(M.SearchTrial).filter_by(
            owner=owner, run_id=rid, group_id=gid
        ):
            t.status = "pending"
            t.receipt = receipt
    return True


def _poll(owner, rid, group, transport):
    receipt = group[0]["receipt"]
    try:
        result = transport.poll(receipt, group)
        by_expr = {evo.canonical(r["expr"]): r for r in result}
        if len(result) != len(group) or set(by_expr) != {
            evo.canonical(r["expression"]) for r in group
        }:
            return False
    except Exception:
        return False
    with write() as db:
        guards = _guards(owner, transport, db)
        for t in db.query(M.SearchTrial).filter_by(
            owner=owner, run_id=rid, group_id=group[0]["group_id"]
        ):
            data = json.loads(t.data_json)
            r = by_expr[evo.canonical(data["expression"])]
            if t.receipt != receipt or t.status != "pending":
                raise ValueError("Receipt mismatch")
            for k in METRICS:
                val = r.get(k)
                data[k] = (
                    val if type(val) in (float, int) and math.isfinite(val) else None
                )
            data.update(alpha_id=r.get("alpha_id"), passed=None)
            if r.get("error") or not data["alpha_id"] or data["fitness"] is None:
                t.status = "error"
                data["reason"] = "rejected" if r.get("error") else "missing_evidence"
            else:
                t.status = "done"
                if guards.identity and (ordinal := data.get("baseline_ordinal")):
                    baseline = db.query(M.SearchTrial).filter_by(owner=owner, run_id=rid, ordinal=ordinal,
                                                               status="done").one_or_none()
                    if baseline is not None:
                        scope = {"account_id": owner, "verified": True}
                        guards.complete(
                            evo.quality.attempt_id("evolution", rid, t.ordinal),
                            {**json.loads(baseline.data_json), **scope, "reference": f"evolution:{rid}:{ordinal}"},
                            {**data, **scope, "reference": f"evolution:{rid}:{t.ordinal}"},
                            metric_version="brain-is-v1",
                        )
            t.data_json = stable_json(data)
    if hasattr(transport, "settled"):
        transport.settled(group)
    return True


def drive(owner, rid, transport, progress, should_cancel):
    """Only the holder of the native account lock runs this loop."""
    try:
        while True:
            with SessionLocal() as db:
                run = require(db, owner, rid)
                if run.status != "running":
                    break
                p = json.loads(run.protocol_json)
                cp = json.loads(run.checkpoint_json) or dict(
                    version=VERSION, phase="pilot", generation=0, group=0
                )
                if (
                    cp["version"] != VERSION
                    or p["specification"]["mutation_grammar"]
                    != evo.MUTATION_GRAMMAR_VERSION
                ):
                    raise ValueError("Unsupported checkpoint")
                rows = [render(t) for t in trials(db, run)]
            draining = run.command == "cancel" and any(
                r["status"] == "pending" for r in rows
            )
            if not draining and (run.command or should_cancel()):
                with write() as db:
                    run = require(db, owner, rid)
                    run.status = "cancelled" if run.command == "cancel" else "paused"
                    if run.status == "cancelled":
                        for trial in trials(db, run):
                            if trial.status == "reserved":
                                trial.status = "cancelled"
                break
            if any(r["status"] in ("sending", "unknown") for r in rows):
                with write() as db:
                    require(db, owner, rid).status = "reconcile"
                break
            active = defaultdict(list)
            for r in rows:
                if r["status"] == "pending":
                    active[r["group_id"]].append(r)
            if active:
                with ThreadPoolExecutor(max_workers=p["concurrency"]) as pool:
                    futures = [
                        pool.submit(_poll, owner, rid, group, transport)
                        for group in active.values()
                    ]
                    settled = [f.result() for f in futures]
                if not all(settled):
                    with write() as db:
                        require(db, owner, rid).status = "reconcile"
                    break
                with write() as db:
                    saved = require(db, owner, rid)
                    complete = [render(t) for t in trials(db, saved)]
                    cp.update(
                        cost=cost(complete),
                        ordinal=len(complete),
                        live_map=elite_map(rid, "regular_live", complete),
                    )
                    saved.checkpoint_json = json.dumps(cp, allow_nan=False)
                progress(
                    boundary=cp["phase"],
                    generation=cp["generation"],
                    total=run.budget,
                    done=cost(rows)["accepted"],
                    message="Đã lưu kết quả nhóm",
                )
                continue
            waiting = sorted({r["group_id"] for r in rows if r["status"] == "reserved"})
            if waiting:
                for gid in waiting[: p["concurrency"]]:
                    if not _attempt(owner, rid, gid, transport, should_cancel):
                        break
                    progress(
                        boundary="sent_" + cp["phase"],
                        group=gid,
                        generation=cp["generation"],
                    )
                continue
            if cp["generation"] and cp["phase"] == "pilot":
                progress(
                    boundary="generation",
                    generation=cp["generation"],
                    total=run.budget,
                    done=cost(rows)["accepted"],
                    message="Đã đo xong thế hệ",
                )
            _plan(owner, rid, p, cp, rows, transport)
    except Exception:
        with write() as db:
            run = require(db, owner, rid)
            if run.status == "running":
                run.status = "interrupted"
        raise
    return {"run_id": rid, "status": run.status}
