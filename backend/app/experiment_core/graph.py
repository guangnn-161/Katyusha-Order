"""Research Graph read model.

Builds bounded, UI-friendly provenance graphs from the canonical Research-OS ledgers.
No graph-specific persistence is introduced: candidates/lineage, hypothesis revisions/notebook,
Evolution generations, and portfolio genomes remain the sources of truth.
"""
from __future__ import annotations

import json
from collections import defaultdict
from typing import Any

from sqlalchemy import desc, or_, select

from app.db.base import SessionLocal
from app.db import models as M
from .dna import DNA_VERSION
from .identity import candidate_fingerprint


def _loads(text: str, default):
    try:
        return json.loads(text or "")
    except Exception:
        return default


def _node(node_id: str, kind: str, label: str, **data) -> dict:
    return {"id": node_id, "kind": kind, "label": label, "data": data}


def _edge(source: str, target: str, kind: str, label: str = "", **data) -> dict:
    return {"source": source, "target": target, "kind": kind, "label": label, "data": data}


def _dedupe(nodes: list[dict], edges: list[dict]) -> tuple[list[dict], list[dict]]:
    node_map: dict[str, dict] = {}
    for n in nodes:
        node_map[n["id"]] = n
    edge_map: dict[tuple, dict] = {}
    for e in edges:
        key = (e["source"], e["target"], e["kind"], e.get("label", ""))
        edge_map[key] = e
    return list(node_map.values()), list(edge_map.values())


def _candidate_payloads(db, fps: set[str]) -> tuple[dict[str, M.Candidate], dict[str, dict]]:
    if not fps:
        return {}, {}
    candidates = {x.fingerprint: x for x in db.query(M.Candidate).filter(M.Candidate.fingerprint.in_(fps)).all()}
    dna = {}
    for row in db.query(M.CandidateFeature).filter(M.CandidateFeature.candidate_fingerprint.in_(fps),
                                                  M.CandidateFeature.version == DNA_VERSION).all():
        dna[row.candidate_fingerprint] = _loads(row.payload_json, {})
    return candidates, dna


def _latest_trial_map(db, fps: set[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    if not fps:
        return out
    rows = db.query(M.Trial).filter(M.Trial.candidate_fingerprint.in_(fps)).order_by(M.Trial.updated_at.desc()).all()
    for row in rows:
        if row.candidate_fingerprint in out:
            continue
        result = _loads(row.result_json, {})
        out[row.candidate_fingerprint] = {
            "trial_fingerprint": row.fingerprint,
            "status": row.status,
            "alpha_id": row.alpha_id,
            "fitness": result.get("fitness"),
            "sharpe": result.get("sharpe"),
            "turnover": result.get("turnover"),
            "passed_gate": result.get("passed_gate", result.get("passed")),
            "updated_at": row.updated_at,
        }
    return out


def candidate_graph(fingerprint: str, *, depth: int = 4, direction: str = "both") -> dict | None:
    depth = max(0, min(int(depth), 12))
    direction = direction if direction in {"ancestors", "descendants", "both"} else "both"
    with SessionLocal() as db:
        root = db.query(M.Candidate).filter_by(fingerprint=fingerprint).one_or_none()
        if not root:
            return None
        frontier = {fingerprint}; seen = {fingerprint}; lineage_rows: list[M.CandidateLineage] = []
        seen_lineage = set()
        for _ in range(depth):
            if not frontier:
                break
            clauses = []
            if direction in {"ancestors", "both"}:
                clauses.append(M.CandidateLineage.child_fingerprint.in_(frontier))
            if direction in {"descendants", "both"}:
                clauses.append(M.CandidateLineage.parent_fingerprint.in_(frontier))
            if not clauses:
                break
            q = db.query(M.CandidateLineage).filter(or_(*clauses)) if len(clauses) > 1 else db.query(M.CandidateLineage).filter(clauses[0])
            next_frontier = set()
            for row in q.order_by(M.CandidateLineage.created_at.asc()).all():
                key = (row.parent_fingerprint, row.child_fingerprint, row.event_fingerprint)
                if key not in seen_lineage:
                    lineage_rows.append(row); seen_lineage.add(key)
                for fp in (row.parent_fingerprint, row.child_fingerprint):
                    if fp and fp not in seen:
                        seen.add(fp); next_frontier.add(fp)
            frontier = next_frontier
        candidates, dna = _candidate_payloads(db, seen)
        trials = _latest_trial_map(db, seen)
        nodes = []
        for fp in sorted(seen):
            c = candidates.get(fp)
            payload = dna.get(fp, {})
            expr = c.expression if c else ""
            nodes.append(_node(f"candidate:{fp}", "candidate", expr or fp[:12], fingerprint=fp,
                               expression=expr, family_fingerprint=payload.get("family_fingerprint", ""),
                               fields=payload.get("fields", []), operators=payload.get("operators", []),
                               root=fp == fingerprint, latest_trial=trials.get(fp)))
        edges = []
        for row in lineage_rows:
            if row.parent_fingerprint:
                edges.append(_edge(f"candidate:{row.parent_fingerprint}", f"candidate:{row.child_fingerprint}",
                                   "candidate_lineage", row.operation or row.strategy or "derived",
                                   strategy=row.strategy, operation=row.operation, experiment_id=row.experiment_id,
                                   created_at=row.created_at, payload=_loads(row.payload_json, {})))
        experiment_ids = sorted({r.experiment_id for r in lineage_rows if r.experiment_id})
        if experiment_ids:
            exps = db.query(M.Experiment).filter(M.Experiment.public_id.in_(experiment_ids)).all()
            for exp in exps:
                eid = f"experiment:{exp.public_id}"
                nodes.append(_node(eid, "experiment", exp.title or exp.kind or exp.public_id, public_id=exp.public_id,
                                   status=exp.status, object_kind=exp.kind, goal=exp.goal, policy=exp.policy))
            for row in lineage_rows:
                if row.experiment_id:
                    edges.append(_edge(f"experiment:{row.experiment_id}", f"candidate:{row.child_fingerprint}",
                                       "experiment_candidate", row.strategy or "proposal"))
    nodes, edges = _dedupe(nodes, edges)
    return {"graph_kind": "candidate", "root": f"candidate:{fingerprint}", "depth": depth,
            "direction": direction, "nodes": nodes, "edges": edges,
            "counts": {"nodes": len(nodes), "edges": len(edges)}}


def evolution_graph(run_id: int) -> dict | None:
    with SessionLocal() as db:
        run = db.get(M.EvolutionRun, int(run_id))
        if not run:
            return None
        individuals = db.query(M.EvolutionIndividual).filter_by(run_id=int(run_id)).order_by(
            M.EvolutionIndividual.generation.asc(), M.EvolutionIndividual.id.asc()).all()
        protocol = _loads(run.protocol_json, {})
        result = _loads(run.result_json, {})
        nodes = [_node(f"evolution:{run.id}", "evolution_run", f"Evolution #{run.id}", run_id=run.id,
                       status=run.status, hypothesis=run.hypothesis, protocol=protocol,
                       reproducibility=result.get("reproducibility", {}))]
        edges = []
        grouped: dict[int, list[M.EvolutionIndividual]] = defaultdict(list)
        fps: set[str] = set()
        expr_to_fp: dict[str, str] = {}
        for row in individuals:
            grouped[int(row.generation)].append(row)
            fp = candidate_fingerprint(row.expression)
            expr_to_fp[row.expression] = fp; fps.add(fp)
            if row.parent_expression:
                pfp = candidate_fingerprint(row.parent_expression); expr_to_fp[row.parent_expression] = pfp; fps.add(pfp)
        candidates, dna = _candidate_payloads(db, fps)
        trials = _latest_trial_map(db, fps)
        for generation in sorted(grouped):
            gid = f"evolution:{run.id}:g{generation + 1}"
            rows = grouped[generation]
            nodes.append(_node(gid, "evolution_generation", f"Generation {generation + 1}", generation=generation + 1,
                               evaluated=len(rows), survivors=sum(1 for x in rows if x.survived)))
            edges.append(_edge(f"evolution:{run.id}", gid, "contains_generation"))
            for row in rows:
                fp = expr_to_fp[row.expression]; cid = f"candidate:{fp}"; payload = dna.get(fp, {})
                metrics = _loads(row.metrics_json, {})
                c = candidates.get(fp)
                nodes.append(_node(cid, "candidate", (c.expression if c else row.expression) or fp[:12], fingerprint=fp,
                                   expression=row.expression, family_fingerprint=payload.get("family_fingerprint", ""),
                                   fields=payload.get("fields", []), operators=payload.get("operators", []),
                                   generation=generation + 1, survived=bool(row.survived), pareto_rank=row.pareto_rank,
                                   mutation=row.mutation, metrics=metrics, latest_trial=trials.get(fp)))
                edges.append(_edge(gid, cid, "generation_member", "survivor" if row.survived else "evaluated",
                                   survived=bool(row.survived), pareto_rank=row.pareto_rank))
                if row.parent_expression:
                    pfp = expr_to_fp[row.parent_expression]
                    pc = candidates.get(pfp); ppayload = dna.get(pfp, {})
                    nodes.append(_node(f"candidate:{pfp}", "candidate", (pc.expression if pc else row.parent_expression) or pfp[:12],
                                       fingerprint=pfp, expression=row.parent_expression,
                                       family_fingerprint=ppayload.get("family_fingerprint", ""),
                                       fields=ppayload.get("fields", []), operators=ppayload.get("operators", []),
                                       latest_trial=trials.get(pfp)))
                    edges.append(_edge(f"candidate:{pfp}", cid, "candidate_lineage", row.mutation or "mutation",
                                       operation=row.mutation, generation=generation + 1))
    nodes, edges = _dedupe(nodes, edges)
    return {"graph_kind": "evolution", "root": f"evolution:{run_id}", "nodes": nodes, "edges": edges,
            "generations": len(grouped), "counts": {"nodes": len(nodes), "edges": len(edges)}}


def portfolio_graph(public_id: str) -> dict | None:
    with SessionLocal() as db:
        run = db.query(M.PortfolioRun).filter_by(public_id=str(public_id)).one_or_none()
        if not run:
            return None
        genomes = db.query(M.PortfolioGenome).filter_by(run_id=run.id).order_by(M.PortfolioGenome.generation.asc(), M.PortfolioGenome.id.asc()).all()
        settings = _loads(run.settings_json, {}); result = _loads(run.result_json, {})
        nodes = [_node(f"portfolio:{run.public_id}", "portfolio_run", f"Portfolio {run.public_id}", public_id=run.public_id,
                       run_kind=run.kind, status=run.status, settings=settings, selected=(result.get("selected") or {}).get("genome_hash", ""))]
        edges = []
        alpha_ids = set(_loads(run.source_alpha_ids_json, []))
        for aid in sorted(alpha_ids):
            nodes.append(_node(f"alpha:{aid}", "alpha", aid, alpha_id=aid))
        hashes = {g.genome_hash for g in genomes}
        for g in genomes:
            gid = f"genome:{run.public_id}:{g.genome_hash}"
            members = _loads(g.members_json, []); weights = _loads(g.weights_json, []); objectives = _loads(g.objectives_json, {})
            nodes.append(_node(gid, "portfolio_genome", f"G{g.generation} · {g.genome_hash[:8]}", genome_hash=g.genome_hash,
                               generation=g.generation, operation=g.operation, members=members, weights=weights,
                               objectives=objectives, pareto_rank=g.pareto_rank, survived=bool(g.survived)))
            if g.parent_genome_hash and g.parent_genome_hash in hashes:
                edges.append(_edge(f"genome:{run.public_id}:{g.parent_genome_hash}", gid, "portfolio_lineage", g.operation or "mutate"))
            else:
                edges.append(_edge(f"portfolio:{run.public_id}", gid, "portfolio_seed", g.operation or "seed"))
            if g.survived or g.pareto_rank == 0:
                for aid, weight in zip(members, weights):
                    if aid not in alpha_ids:
                        nodes.append(_node(f"alpha:{aid}", "alpha", aid, alpha_id=aid)); alpha_ids.add(aid)
                    edges.append(_edge(f"alpha:{aid}", gid, "portfolio_member", f"w={float(weight):.3f}" if isinstance(weight, (int, float)) else "member",
                                       weight=weight))
    nodes, edges = _dedupe(nodes, edges)
    return {"graph_kind": "portfolio", "root": f"portfolio:{public_id}", "nodes": nodes, "edges": edges,
            "counts": {"nodes": len(nodes), "edges": len(edges)}}


def hypothesis_graph(hypothesis_id: int) -> dict | None:
    with SessionLocal() as db:
        h = db.get(M.SavedHypothesis, int(hypothesis_id))
        if not h:
            return None
        revisions = db.query(M.HypothesisRevision).filter_by(hypothesis_id=h.id).order_by(M.HypothesisRevision.revision.asc()).all()
        notes = db.query(M.NotebookEntry).filter_by(hypothesis_id=h.id).order_by(M.NotebookEntry.created_at.asc()).all()
        nodes = [_node(f"hypothesis:{h.id}", "hypothesis", h.title or f"Hypothesis #{h.id}", hypothesis_id=h.id,
                       payload=_loads(h.payload_json, {}), context=_loads(h.context_json, {}))]
        edges = []
        previous = f"hypothesis:{h.id}"
        for r in revisions:
            rid = f"hypothesis_revision:{r.id}"
            nodes.append(_node(rid, "hypothesis_revision", f"Revision {r.revision} · {r.status}", revision_id=r.id,
                               revision=r.revision, status=r.status, statement=r.statement, rationale=r.rationale,
                               falsification=r.falsification, source_fields=_loads(r.source_fields_json, []),
                               source_datasets=_loads(r.source_datasets_json, []), evidence=_loads(r.evidence_json, {})))
            edges.append(_edge(previous, rid, "hypothesis_revision", f"r{r.revision}")); previous = rid
        for n in notes:
            nid = f"notebook:{n.id}"
            ctx = _loads(n.context_json, {})
            nodes.append(_node(nid, "notebook", n.title or n.kind, notebook_id=n.id, notebook_kind=n.kind, body=n.body,
                               tags=_loads(n.tags_json, []), context=ctx, created_at=n.created_at))
            source = f"hypothesis_revision:{n.hypothesis_revision_id}" if n.hypothesis_revision_id else f"hypothesis:{h.id}"
            edges.append(_edge(source, nid, "notebook_link", n.kind))
            if n.candidate_fingerprint:
                c = db.query(M.Candidate).filter_by(fingerprint=n.candidate_fingerprint).one_or_none()
                nodes.append(_node(f"candidate:{n.candidate_fingerprint}", "candidate", c.expression if c else n.candidate_fingerprint[:12],
                                   fingerprint=n.candidate_fingerprint, expression=c.expression if c else ""))
                edges.append(_edge(nid, f"candidate:{n.candidate_fingerprint}", "notebook_candidate"))
            if n.experiment_id:
                exp = db.query(M.Experiment).filter_by(public_id=n.experiment_id).one_or_none()
                nodes.append(_node(f"experiment:{n.experiment_id}", "experiment", (exp.title if exp else "") or n.experiment_id,
                                   public_id=n.experiment_id, status=exp.status if exp else "", object_kind=exp.kind if exp else ""))
                edges.append(_edge(nid, f"experiment:{n.experiment_id}", "notebook_experiment"))
            if n.evolution_run_id:
                er = db.get(M.EvolutionRun, n.evolution_run_id)
                nodes.append(_node(f"evolution:{n.evolution_run_id}", "evolution_run", f"Evolution #{n.evolution_run_id}",
                                   run_id=n.evolution_run_id, status=er.status if er else ""))
                edges.append(_edge(nid, f"evolution:{n.evolution_run_id}", "notebook_evolution"))
    nodes, edges = _dedupe(nodes, edges)
    return {"graph_kind": "hypothesis", "root": f"hypothesis:{hypothesis_id}", "nodes": nodes, "edges": edges,
            "counts": {"nodes": len(nodes), "edges": len(edges)}}


def search_graph(q: str = "", *, limit: int = 50) -> dict:
    q = str(q or "").strip(); limit = max(1, min(int(limit), 200)); pattern = f"%{q}%"
    with SessionLocal() as db:
        cq = db.query(M.Candidate)
        hq = db.query(M.SavedHypothesis)
        eq = db.query(M.EvolutionRun)
        if q:
            cq = cq.filter(M.Candidate.expression.ilike(pattern))
            hq = hq.filter(or_(M.SavedHypothesis.title.ilike(pattern), M.SavedHypothesis.payload_json.ilike(pattern)))
            eq = eq.filter(M.EvolutionRun.hypothesis.ilike(pattern))
        candidates = cq.order_by(M.Candidate.last_seen.desc()).limit(limit).all()
        hypotheses = hq.order_by(M.SavedHypothesis.updated_at.desc()).limit(limit).all()
        evolutions = eq.order_by(M.EvolutionRun.created_at.desc()).limit(limit).all()
        portfolios = db.query(M.PortfolioRun).order_by(M.PortfolioRun.created_at.desc()).limit(limit).all()
    return {"candidates": [{"fingerprint": x.fingerprint, "expression": x.expression, "last_seen": x.last_seen} for x in candidates],
            "hypotheses": [{"id": x.id, "title": x.title, "updated_at": x.updated_at} for x in hypotheses],
            "evolution_runs": [{"id": x.id, "status": x.status, "hypothesis": x.hypothesis, "created_at": x.created_at} for x in evolutions],
            "portfolio_runs": [{"id": x.public_id, "kind": x.kind, "status": x.status, "created_at": x.created_at} for x in portfolios],
            "query": q}
