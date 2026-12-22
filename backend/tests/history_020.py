"""Pre-recorded offline histories. Insert receipts directly, never simulate a new alpha."""
import json
from contextlib import closing
from dataclasses import asdict

from fixtures_020 import ACCOUNT, OTHER, FakeBrain, settings, available
from wqtool.notebook_app import worker_profile
from wqtool.run_service import RunStore
from wqtool.qualification import REQUIRED
from wqtool.simulation_queue import SimulationQueue, digest


def historical(root, owner=ACCOUNT):
    assert owner in (ACCOUNT, OTHER)
    brain = FakeBrain(owner)
    store = RunStore(root)
    config = settings("neworder")
    name, _ = worker_profile(owner, config, available())
    path = root / name
    path.mkdir(exist_ok=True)
    rid = store.enqueue(owner, asdict(config), available(), run_id="old-" + owner[-1])
    worker = store.round_id(rid,1,"fixture_a")
    phase = worker + ":candidates"
    terms = [dict(dataset="fixture_a" if n%2==0 else "fixture_b", field=f"fixture_{'a' if n%2==0 else 'b'}_{n:03d}",
                  sign=1 if n%2==0 else -1) for n in range(4)]
    def formula(i):
        return " + ".join(("-" if t["sign"]<0 else "") + "ts_mean(" + t["field"] + "," + str(5+i)+")"
                          for t in terms[:3+i%2])
    batch = [brain.simulation_payload(formula(i),"USA","TOP3000",1,"INDUSTRY",decay=3+i) for i in range(9)]
    for payload in batch:
        payload["settings"].update(truncation=0.08, pasteurization="ON", unitHandling="VERIFY", testPeriod="P0Y")
    with closing(SimulationQueue(root, brain, name)) as q, q.db, (path/"sims.jsonl").open("w",encoding="utf-8") as file:
        q.plan(phase, batch, 10)
        gid = q._groups(phase)[0]["id"]
        q.db.execute("UPDATE groups SET created=1785513600,accepted=1785513600,receipt='batch',status='polling',posts=1")
        for i,payload in enumerate(batch[:-1]):
            aid = owner[-1] + str(i)
            checks = {k:["PASS",.1] for k in REQUIRED}
            checks["SELF_CORRELATION"]=[["PENDING","ERROR","PENDING","PENDING","PENDING","PASS","PASS","PASS"][i],
                                        None if i<5 else .1]
            if i == 1:
                checks["EXTRA"]=["WARNING",None]
            if i == 2:
                checks["EXTRA"]=["FAIL",None]
            if i == 3:
                checks.pop("LOW_2Y_SHARPE")
            if i == 4:
                checks["EXTRA"]=["ERROR",None]
            result = {**payload,"author":OTHER if i==7 else owner,"id":aid,
                      "regular":{"code":payload["regular"]},
                      "is":{"sharpe":2.0,"fitness":1.4,"turnover":.12,
                            "checks":[dict(name=k,result=v[0],value=v[1]) for k,v in checks.items()]}}
            q.db.execute("INSERT INTO children(group_id,native_id,alpha_id,fingerprint,result,observed) VALUES(?,?,?,?,?,?)",
                         (gid,aid,aid,digest(payload),json.dumps(result),1785513601))
            saved = dict(run_id=worker,dataset="fixture_a",source_datasets=["fixture_a","fixture_b"],
                         source_terms=terms[:3+i%2],alpha_id=aid,expr=payload["regular"],decay=3+i,
                         checks=checks,at="2026-08-01T00:01:00+07:00",H=.72 if i else None,
                         sr_train=2,sr_test=1.9,sharpe=2.,fitness=1.4,turnover=.12,pred={"fit":1.1},
                         verdict="pass" if i>=5 else "pending",payload_key=digest(payload))
            if i==6:
                saved.pop("sr_test")
            file.write(json.dumps(saved)+"\n")
    import numpy as np
    np.save(path / f"pnl_{owner[-1]}0.npy",np.array([["2026-07-30","2026-07-31"],["0.2","-0.1"]]))
    store.complete_round(rid,1)
    assert not brain.posts
    return rid


def historical_probes(root, rid, owner=ACCOUNT):
    """Saved single-term simulations, including rows we should not shortlist."""
    import numpy as np

    brain = FakeBrain(owner)
    name, _ = worker_profile(owner, settings("neworder"), available())
    path = root / name
    phase = RunStore(root).round_id(rid, 1, "fixture_a") + ":terms"
    definitions = [
        (0, 5, 0.9, "usable", 0),
        (0, 22, 1.1, "usable", 0),
        (1, 5, 1.0, "usable", 0),
        (2, 5, 0.8, "usable", 0),
        (3, 5, 0.7, "usable", 0),
        (4, 5, 0.6, "usable", 0),
        (5, 5, 3.0, "missing", 0),
        (6, 5, 4.0, "flat", 0),
        (7, 5, 5.0, "usable", 4),  # another simulation setting
        (8, 5, 6.0, "foreign", 0),
    ]
    rows, metadata = [], {}
    for i, (index, window, fitness, evidence, decay) in enumerate(definitions):
        field = f"fixture_a_{index:03d}"
        aid = f"probe{owner[-1]}{i}"
        expr = f"rank(ts_mean({field}, {window}))"
        payload = brain.simulation_payload(expr, "USA", "TOP3000", 1, "INDUSTRY", decay=decay)
        payload["settings"].update(truncation=0.08, pasteurization="ON", unitHandling="VERIFY", testPeriod="P0Y")
        alpha = dict(payload, author=OTHER if evidence == "foreign" else owner, id=aid,
                     regular={"code": expr}, **{"is": dict(sharpe=1.2, fitness=fitness, turnover=0.15)})
        rows.append((payload, alpha))
        metadata[expr] = dict(field=field, dataset="fixture_a", alpha_id=aid, profile=name)
        if evidence != "missing":
            pnl = ["0.2", "0.2" if evidence == "flat" else "-0.1"]
            np.save(path / f"pnl_{aid}.npy", np.array([["2026-07-30", "2026-07-31"], pnl]))
    (path / "terms_fixture_a.json").write_text(json.dumps(metadata), encoding="utf-8")
    with closing(SimulationQueue(root, brain, name)) as queue, queue.db:
        queue.plan(phase, [p for p, _ in rows], 10)
        gid = queue._groups(phase)[0]["id"]
        queue.db.execute("UPDATE groups SET accepted=1785513600,receipt='probes',status='polling',posts=1 WHERE id=?", (gid,))
        for payload, alpha in rows:
            aid = alpha["id"]
            queue.db.execute(
                "INSERT INTO children(group_id,native_id,alpha_id,fingerprint,result,observed) VALUES(?,?,?,?,?,?)",
                (gid, aid, aid, digest(payload), json.dumps(alpha), 1785513601),
            )
    assert not brain.posts

