from __future__ import annotations

import math
import hashlib
import random
import statistics
from dataclasses import dataclass, field
from typing import Callable, Iterable, Sequence


def _value(row: dict, key: str, maximize: bool) -> float:
    v = row.get(key)
    if v is None: return -math.inf if maximize else math.inf
    try: return float(v)
    except Exception: return -math.inf if maximize else math.inf


def dominates(a: dict, b: dict, objectives: Sequence[tuple[str, bool]]) -> bool:
    av = [_value(a, k, mx) for k, mx in objectives]
    bv = [_value(b, k, mx) for k, mx in objectives]
    not_worse = all((x >= y if mx else x <= y) for x, y, (_, mx) in zip(av, bv, objectives))
    better = any((x > y if mx else x < y) for x, y, (_, mx) in zip(av, bv, objectives))
    return not_worse and better


def nondominated_fronts(population: Sequence[dict], objectives: Sequence[tuple[str, bool]]) -> list[list[int]]:
    n = len(population); dominated_by_count = [0] * n; dominates_set = [set() for _ in range(n)]
    fronts: list[list[int]] = [[]]
    for i in range(n):
        for j in range(n):
            if i == j: continue
            if dominates(population[i], population[j], objectives): dominates_set[i].add(j)
            elif dominates(population[j], population[i], objectives): dominated_by_count[i] += 1
        if dominated_by_count[i] == 0: fronts[0].append(i)
    f = 0
    while f < len(fronts) and fronts[f]:
        nxt = []
        for i in fronts[f]:
            for j in dominates_set[i]:
                dominated_by_count[j] -= 1
                if dominated_by_count[j] == 0: nxt.append(j)
        f += 1
        if nxt: fronts.append(nxt)
    return fronts


def crowding_distances(population: Sequence[dict], front: Sequence[int], objectives: Sequence[tuple[str, bool]]) -> dict[int, float]:
    if not front: return {}
    distance = {i: 0.0 for i in front}
    if len(front) <= 2:
        return {i: math.inf for i in front}
    for key, maximize in objectives:
        ordered = sorted(front, key=lambda i: _value(population[i], key, maximize))
        lo = _value(population[ordered[0]], key, maximize); hi = _value(population[ordered[-1]], key, maximize)
        distance[ordered[0]] = distance[ordered[-1]] = math.inf
        span = hi - lo
        if not math.isfinite(span) or abs(span) < 1e-12: continue
        for p in range(1, len(ordered) - 1):
            if math.isinf(distance[ordered[p]]): continue
            prev_v = _value(population[ordered[p-1]], key, maximize)
            next_v = _value(population[ordered[p+1]], key, maximize)
            distance[ordered[p]] += abs(next_v - prev_v) / abs(span)
    return distance


def nsga2_select(population: Sequence[dict], n: int, objectives: Sequence[tuple[str, bool]]) -> list[dict]:
    selected: list[dict] = []
    for rank, front in enumerate(nondominated_fronts(population, objectives)):
        dist = crowding_distances(population, front, objectives)
        ranked = sorted(front, key=lambda i: dist[i], reverse=True)
        for i in ranked:
            row = dict(population[i]); row["pareto_rank"] = rank; row["crowding_distance"] = dist[i]
            if len(selected) < n: selected.append(row)
        if len(selected) >= n: break
    return selected


def _reference_points(dim: int, divisions: int = 4) -> list[tuple[float, ...]]:
    pts: list[tuple[float, ...]] = []
    def rec(left: int, idx: int, acc: list[int]):
        if idx == dim - 1:
            vals = acc + [left]; pts.append(tuple(v / divisions for v in vals)); return
        for v in range(left + 1): rec(left - v, idx + 1, acc + [v])
    rec(divisions, 0, [])
    return pts or [tuple(1 / dim for _ in range(dim))]


def nsga3_select(population: Sequence[dict], n: int, objectives: Sequence[tuple[str, bool]], divisions: int = 4) -> list[dict]:
    # Reference-point niching layered on top of nondominated ranks.  Deterministic and dependency-free.
    if len(population) <= n: return nsga2_select(population, n, objectives)
    fronts = nondominated_fronts(population, objectives); chosen: list[int] = []
    last: list[int] = []
    for front in fronts:
        if len(chosen) + len(front) <= n: chosen.extend(front)
        else: last = list(front); break
    if len(chosen) >= n: return [dict(population[i]) for i in chosen[:n]]
    keys = list(objectives)
    all_idx = chosen + last
    vals = [[_value(population[i], k, mx) * (1 if mx else -1) for k, mx in keys] for i in all_idx]
    mins = [min(v[d] for v in vals) for d in range(len(keys))]
    maxs = [max(v[d] for v in vals) for d in range(len(keys))]
    refs = _reference_points(len(keys), divisions)
    niche_count = [0] * len(refs)
    assoc: dict[int, tuple[int,float]] = {}
    for idx, raw in zip(all_idx, vals):
        vec = [(raw[d]-mins[d])/(maxs[d]-mins[d]) if maxs[d] > mins[d] else 0.5 for d in range(len(keys))]
        norm = math.sqrt(sum(x*x for x in vec)) or 1.0
        u = [x/norm for x in vec]
        best = min(range(len(refs)), key=lambda r: sum((u[d]-refs[r][d])**2 for d in range(len(keys))))
        dist = sum((u[d]-refs[best][d])**2 for d in range(len(keys)))
        assoc[idx] = (best, dist)
        if idx in chosen: niche_count[best] += 1
    remaining = set(last)
    while remaining and len(chosen) < n:
        min_count = min(niche_count[assoc[i][0]] for i in remaining)
        candidates = [i for i in remaining if niche_count[assoc[i][0]] == min_count]
        pick = min(candidates, key=lambda i: assoc[i][1])
        chosen.append(pick); niche_count[assoc[pick][0]] += 1; remaining.remove(pick)
    out = []
    ranks = {i:r for r,f in enumerate(fronts) for i in f}
    for i in chosen:
        row = dict(population[i]); row["pareto_rank"] = ranks.get(i, 999); row["reference_niche"] = assoc.get(i,(-1,0))[0]; out.append(row)
    return out


@dataclass
class MapElites:
    bins: tuple[int, ...] = (8, 8)
    archive: dict[tuple[int, ...], dict] = field(default_factory=dict)

    def _cell(self, descriptor: Sequence[float]) -> tuple[int, ...]:
        dims = min(len(descriptor), len(self.bins)); out=[]
        for d in range(dims):
            x = max(0.0, min(0.999999, float(descriptor[d]))); out.append(int(x*self.bins[d]))
        return tuple(out)

    def add(self, row: dict, descriptor: Sequence[float], quality: float) -> bool:
        cell = self._cell(descriptor); current = self.archive.get(cell)
        if current is None or quality > float(current.get("quality", -math.inf)):
            self.archive[cell] = {**row, "quality": float(quality), "cell": cell}; return True
        return False

    def elites(self) -> list[dict]: return [dict(v) for _,v in sorted(self.archive.items())]


class ThompsonBandit:
    def __init__(self, arms: Iterable[str], state: dict | None = None, seed: int = 0):
        self.rng=random.Random(seed); self.state={a:{"success":1.0,"failure":1.0,"pulls":0} for a in arms}
        for a,v in (state or {}).items():
            if a in self.state: self.state[a].update(v)
    def choose(self) -> str:
        return max(self.state, key=lambda a:self.rng.betavariate(self.state[a]["success"],self.state[a]["failure"]))
    def update(self, arm: str, reward: float):
        if arm not in self.state:return
        self.state[arm]["pulls"] += 1
        r=max(0.0,min(1.0,float(reward))); self.state[arm]["success"]+=r; self.state[arm]["failure"]+=1-r
    def snapshot(self)->dict:return {k:dict(v) for k,v in self.state.items()}


class QAllocator:
    def __init__(self, actions: Iterable[str], alpha=.2, gamma=.85, epsilon=.1, seed=0):
        self.actions=list(actions); self.alpha=alpha; self.gamma=gamma; self.epsilon=epsilon; self.rng=random.Random(seed); self.q={}
    def choose(self,state:str)->str:
        if self.rng.random()<self.epsilon:return self.rng.choice(self.actions)
        return max(self.actions,key=lambda a:self.q.get((state,a),0.0))
    def update(self,state:str,action:str,reward:float,next_state:str):
        old=self.q.get((state,action),0.0); nxt=max((self.q.get((next_state,a),0.0) for a in self.actions),default=0.0)
        self.q[(state,action)] = old + self.alpha*(float(reward)+self.gamma*nxt-old)


class TPEOptimizer:
    def __init__(self, space: dict[str, Sequence], seed: int = 0, gamma: float=.25):
        self.space={k:list(v) for k,v in space.items()}; self.rng=random.Random(seed); self.gamma=gamma; self.history=[]
    def observe(self, params:dict, score:float): self.history.append((dict(params),float(score)))
    def suggest(self)->dict:
        self.exploring = len(self.history) < 8
        if self.exploring:return {k:self.rng.choice(v) for k,v in self.space.items() if v}
        hist=sorted(self.history,key=lambda x:x[1],reverse=True); cut=max(1,int(len(hist)*self.gamma)); good=hist[:cut]; bad=hist[cut:]
        out={}
        for k,vals in self.space.items():
            def freq(pool,val): return 1+sum(1 for p,_ in pool if p.get(k)==val)
            out[k]=max(vals,key=lambda v:freq(good,v)/max(1,freq(bad,v)))
            if self.rng.random()<.15:
                if len(vals) > 1:
                    self.exploring = True
                out[k]=self.rng.choice(vals)
        return out


class EnsembleSurrogate:
    """Small calibrated bagged kNN surrogate.  Conservative by design: uncertainty is ensemble spread + distance."""
    def __init__(self, members=9, k=7, seed=0):self.members=members;self.k=k;self.rng=random.Random(seed);self.rows=[]
    def fit(self, X:Sequence[Sequence[float]], y:Sequence[float]):self.rows=[(list(map(float,x)),float(t)) for x,t in zip(X,y)];return self
    def predict(self,x:Sequence[float])->tuple[float,float]:
        if not self.rows:return 0.0,1.0
        x=list(map(float,x)); preds=[]
        for _ in range(self.members):
            sample=[self.rng.choice(self.rows) for _ in range(len(self.rows))]
            nearest=sorted(sample,key=lambda r:sum((a-b)**2 for a,b in zip(r[0],x)))[:max(1,min(self.k,len(sample)))]
            ws=[1/(1e-6+math.sqrt(sum((a-b)**2 for a,b in zip(r[0],x)))) for r in nearest]
            preds.append(sum(w*r[1] for w,r in zip(ws,nearest))/sum(ws))
        mean=statistics.fmean(preds); spread=statistics.pstdev(preds) if len(preds)>1 else 0.0
        nearest_dist=min(math.sqrt(sum((a-b)**2 for a,b in zip(r[0],x))) for r in self.rows)
        return mean, spread + .1*nearest_dist
    def ucb(self,x,beta=1.5):
        m,s=self.predict(x); return m+beta*s


def successive_halving(items: Sequence[dict], score: Callable[[dict], float], eta: int = 2, min_keep: int = 1) -> list[dict]:
    keep=max(min_keep,math.ceil(len(items)/max(2,eta))); return sorted((dict(x) for x in items),key=score,reverse=True)[:keep]


def beam_search(seed, expand:Callable, score:Callable, width=8, depth=3):
    beam=[seed]; seen={repr(seed)}
    for _ in range(depth):
        cand=[]
        for x in beam:
            for y in expand(x):
                if repr(y) not in seen:seen.add(repr(y));cand.append(y)
        if not cand:break
        beam=sorted(cand,key=score,reverse=True)[:width]
    return beam


def hill_climb(seed, neighbors:Callable, score:Callable, steps=30):
    cur=seed; cur_s=score(cur)
    for _ in range(steps):
        options=list(neighbors(cur))
        if not options:break
        nxt=max(options,key=score); s=score(nxt)
        if s<=cur_s:break
        cur,cur_s=nxt,s
    return cur


def simulated_annealing(seed, neighbors:Callable, score:Callable, steps=80, temp=1.0, cooling=.94, rng=None):
    rng=rng or random.Random(); cur=seed; cur_s=score(cur); best=cur; best_s=cur_s
    for _ in range(steps):
        opts=list(neighbors(cur))
        if not opts:break
        nxt=rng.choice(opts); ns=score(nxt); delta=ns-cur_s
        if delta>=0 or rng.random()<math.exp(delta/max(1e-9,temp)):cur,cur_s=nxt,ns
        if cur_s>best_s:best,best_s=cur,cur_s
        temp*=cooling
    return best


def tabu_search(seed, neighbors:Callable, score:Callable, steps=50, tenure=12):
    cur=seed; best=seed; best_s=score(seed); tabu=[]
    for _ in range(steps):
        opts=[x for x in neighbors(cur) if repr(x) not in tabu]
        if not opts:break
        cur=max(opts,key=score); s=score(cur); tabu.append(repr(cur)); tabu=tabu[-tenure:]
        if s>best_s:best,best_s=cur,s
    return best


def age_layered(population: Sequence[dict], n: int, *, age_key: str="age", score_key: str="fitness", layers=(2,5,10,9999)) -> list[dict]:
    """ALPS-style survivor selection: reserve capacity across age bands to prevent early takeover."""
    if n<=0:return []
    bands=[];prev=-1
    for cap in layers:
        bands.append([dict(x) for x in population if prev < int(x.get(age_key,0)) <= cap]);prev=cap
    quota=max(1,n//max(1,len(bands)));selected=[];used=set()
    for band in bands:
        for row in sorted(band,key=lambda x:float(x.get(score_key,0) or 0),reverse=True)[:quota]:
            key=repr(sorted(row.items()))
            if key not in used:selected.append(row);used.add(key)
    for row in sorted((dict(x) for x in population),key=lambda x:float(x.get(score_key,0) or 0),reverse=True):
        key=repr(sorted(row.items()))
        if key not in used:selected.append(row);used.add(key)
        if len(selected)>=n:break
    return selected[:n]


def island_migrate(islands: Sequence[Sequence[dict]], *, migrants: int=1, score_key: str="fitness") -> list[list[dict]]:
    """Ring migration preserving island population size."""
    out=[[dict(x) for x in island] for island in islands]
    if len(out)<2:return out
    exports=[]
    for island in out:
        exports.append(sorted(island,key=lambda x:float(x.get(score_key,0) or 0),reverse=True)[:max(1,migrants)])
    for i in range(len(out)):
        incoming=[dict(x) for x in exports[i-1]]
        keep=max(0,len(out[i])-len(incoming))
        out[i]=sorted(out[i],key=lambda x:float(x.get(score_key,0) or 0),reverse=True)[:keep]+incoming
    return out


def monte_carlo_tree_search(seed, expand: Callable, score: Callable, *, iterations: int=80,
                            exploration: float=1.414, rng=None, max_depth: int=32):
    """Cycle-safe MCTS over immutable/repr-able states using UCB1 selection.

    The search is intentionally a *tree*, not a transposition graph.  Mutation neighborhoods can
    contain inverse operations (rank -> zscore -> rank, horizon 20 -> 60 -> 20, etc.), so linking
    an already-seen state as a child can create a cycle and make UCB selection walk forever.  We
    therefore expand only previously unseen states and cap every selection path by ``max_depth``.
    This keeps both local Preview search and evidence-guided Live Evolution bounded.
    """
    rng=rng or random.Random(); root=repr(seed);max_depth=max(1,int(max_depth))
    states={root:seed};children={root:[]};visits={root:0};value={root:0.0}
    best=seed;best_score=float(score(seed))
    for _ in range(max(1,int(iterations))):
        node=root;path=[node];path_set={node};depth=0
        # Selection.  Defensive path_set filtering also protects old/checkpointed trees should this
        # routine ever be extended to restore state across calls.
        while children.get(node) and depth < max_depth:
            viable=[c for c in children[node] if c not in path_set]
            if not viable:break
            unvisited=[c for c in viable if visits.get(c,0)==0]
            if unvisited:node=rng.choice(unvisited)
            else:
                pv=max(1,visits.get(node,1))
                node=max(viable,key=lambda c:(value.get(c,0.0)/max(1,visits.get(c,0)))+
                         exploration*math.sqrt(math.log(pv+1)/max(1,visits.get(c,0))))
            path.append(node);path_set.add(node);depth+=1
            if visits.get(node,0)==0:break
        state=states[node]
        # Expansion is acyclic by construction: previously seen states are transpositions and are
        # skipped instead of being linked back into the tree.
        if depth < max_depth and not children.get(node):
            keys=[];local=set()
            for x in expand(state):
                k=repr(x)
                if k in states or k in local:continue
                local.add(k);states[k]=x;visits[k]=0;value[k]=0.0;children[k]=[];keys.append(k)
            children[node]=keys
            if keys:
                node=rng.choice(keys);path.append(node);path_set.add(node);state=states[node]
        reward=float(score(state))
        if reward>best_score:best,best_score=state,reward
        for k in path:visits[k]=visits.get(k,0)+1;value[k]=value.get(k,0.0)+reward
    return best


def surrogate_calibration(X:Sequence[Sequence[float]], y:Sequence[float], *, groups:Sequence[str]|None=None, seed:int=0)->dict:
    """Group-aware out-of-fold calibration for the local surrogate.

    Expression-family groups stay in the same fold so close structural variants do not leak
    directly into their own validation predictions. Returns empirical RMSE/MAE and interval
    coverage; if the sample is too small, calibration is explicitly unavailable.
    """
    rows=[(list(map(float,x)),float(t),str(groups[i]) if groups and i<len(groups) else str(i)) for i,(x,t) in enumerate(zip(X,y))]
    if len(rows)<12:return {"available":False,"reason":"need at least 12 observed trials","n":len(rows)}
    unique=sorted(set(g for _,_,g in rows));folds=min(5,max(2,len(unique)))
    assignment={g:(int(hashlib.sha256((g+str(seed)).encode()).hexdigest()[:8],16)%folds) for g in unique}
    preds=[]
    for fold in range(folds):
        train=[r for r in rows if assignment[r[2]]!=fold];test=[r for r in rows if assignment[r[2]]==fold]
        if not train or not test:continue
        m=EnsembleSurrogate(seed=seed+fold).fit([r[0] for r in train],[r[1] for r in train])
        for x,target,_ in test:
            mean,unc=m.predict(x);preds.append((target,mean,max(1e-9,unc)))
    if len(preds)<4:return {"available":False,"reason":"insufficient group-separated folds","n":len(rows)}
    err=[a-b for a,b,_ in preds];rmse=math.sqrt(sum(e*e for e in err)/len(err));mae=sum(abs(e) for e in err)/len(err)
    coverage=sum(1 for a,b,u in preds if abs(a-b)<=1.96*u)/len(preds)
    return {"available":True,"n":len(rows),"oof_n":len(preds),"folds":folds,"rmse":round(rmse,6),
            "mae":round(mae,6),"nominal_95_coverage":round(coverage,4)}
