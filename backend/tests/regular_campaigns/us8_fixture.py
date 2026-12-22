"""Drive two TWN rounds through the real worker and a sealed fake transport."""
from contextlib import closing
from datetime import timedelta
import json
from math import sin
from os import getenv
from pathlib import Path
import sqlite3

import pytest
from sqlalchemy import select

from app.regular_campaigns import allocation, search
from app.regular_campaigns.models import Campaign, SimulationBackoff
from .us3_fixture import Case
from .us7_fixture import Fixture, direction, source


class Measurements(Fixture):
    def __init__(self, profile, final_score):
        super().__init__(profile)
        self.final_score = final_score

    def eval_candidate(self, row, *, is_reused=False):
        values = super().eval_candidate(row, is_reused=is_reused)
        if row.get("allocation_round"):
            lane, generation, index = (int(n) for n in row["operation"].split("-")[1:])
            samples = values["train"]
            samples["pnl_points"] = [[day, 0.18 + sin(i * (2.7 + lane / 10 + index / 500))]
                                     for i, day in enumerate(samples["dates"])]
            samples["metrics"]["fitness"] = 1.8 if lane != 2 or index < 2 else 0.1
        values["final"] = {"metrics": {"fitness": self.final_score}, "pnl_points": []}
        return values


def _propose(cfg, profile, pool, parents, raws, rng, cap, now, safety, selected, generation):
    index = {"MEMETIC_LEGACY": 0, "EVOLUTION": 1, "VNS": 2}[cfg["kind"]]
    field = ("volume", "vwap", "news_a")[index]
    n = min(10, cap)
    return [{
        "expression": f"ts_mean({field},{100 * generation + offset + 3})", "settings": profile["settings"],
        "operation": f"FIXTURE-{index}-{generation}-{offset}", "parents": [],
    } for offset in range(n)], n, []


def _snapshot(case, sessions):
    with sessions() as db:
        return allocation.snapshots(db, db.get(Campaign, case.id))


def execute_fixture(sessions, tmp_path, clock, *, stop=False, rate_limit=False, mode="ADAPTIVE", final_score=999,
                    return_case=False):
    profile, _, provider = source(full=True)
    targets = [direction(kind, generations=2, sim_cap=16, local_cap=40, reserve=index == 0,
                         hypothesis=hypothesis)
               for index, (kind, hypothesis) in enumerate(zip(("MEMETIC_LEGACY", "EVOLUTION", "VNS"),
                                                             ("reserve", "trend", "news"), strict=True))]
    policy = {"mode": mode, "exploration_pct": 20, "minimum_samples": 5, "round_cap": 13,
              "rounds": 2, "corr_cap": 0.7, "min_overlap_days": 20}
    case = Case(sessions, tmp_path, clock, auto=True, sources=provider, fixture=Measurements(profile, final_score),
                draft_override={"budget": 28, "pilot": 2, "rescue": 0, "robustness": 0,
                                "direction_plan": {"sim_cap": 26, "local_cap": 120, "directions": targets,
                                                   "allocation": policy}})
    first, restarted, backoff_preserved = None, False, False
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(search, "_propose", _propose)
        for _ in range(140):
            case.worker.sweep()
            snapshots = _snapshot(case, sessions)
            if snapshots and first is None:
                first = snapshots[0]
                if stop:
                    case.control("STOP_AFTER_ROUND")
            if first:
                assert snapshots[0] == first
            if case.view()["state"] in {"STOPPED", "COMPLETED"}:
                break
            for job in case.jobs():
                if job["status"] == "QUEUED":
                    case.approve("DISPATCH", job=job)
                elif job["status"] in {"RECEIPT_KNOWN", "POLLING"}:
                    if job["stage"] == "search" and not restarted:
                        case.restart()
                        restarted = True
                    case.approve("TRACK_RECEIPT", job=job)
                    if rate_limit and not backoff_preserved and job["stage"] == "search" and len(snapshots) == 1:
                        candidate = job["manifest"][0]["candidate"]
                        if candidate["operation"].startswith("FIXTURE-2-1-"):
                            case.worker.tick("TWN", case.id, job["id"])
                            with case.repo.write() as db:
                                db.add(SimulationBackoff(owner=case.owner,
                                    wait_until=(clock() + timedelta(seconds=60)).isoformat().replace("+00:00", "Z")))
                            before = case.count("POST")
                            case.worker.advance("TWN", case.id)
                            backoff_preserved = _snapshot(case, sessions) == [first] and case.count("POST") == before
                            clock.now += timedelta(seconds=61)
        else:
            raise AssertionError(case.jobs())
    with closing(sqlite3.connect(case.spool)) as db:
        posted = [item["trial"] for (payload,) in db.execute("SELECT payload FROM io WHERE action='POST'")
                  for item in json.loads(payload)]
    report = case.service.allocation_rounds("TWN", case.id)
    result = {"rounds": report["items"], "settlements": report["settlements"], "budget": case.view()["result"]["budget"], "state": case.view()["state"],
              "duplicate": len(posted) - len(set(posted)), "fixture_post_groups": case.count("POST"),
              "fixture_post_children": len(posted), "restart": restarted,
              "submit": case.count("SUBMIT"), "backoff_preserved": backoff_preserved}
    if (output := getenv("CAMPAIGN029_EVIDENCE")) and not stop and not rate_limit and final_score == 999:
        (Path(output) / f"twn-allocation-{mode.lower()}.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return (result, case) if return_case else result
