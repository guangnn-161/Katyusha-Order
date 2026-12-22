"""MA|PM + tabu memory + partial restart over term ensembles.

Based on the memetic algorithm with diversity management, tabu memory and restart (MA|PM, Sörensen & Sevaux 2006).
Choices made here:
  * a solution is a SET of signed single-dataset terms (rank-sum ensembles), not a free expression tree;
  * fitness is evaluated locally from the terms' daily WQ PnL, so the search budget costs no WQ simulations;
    only the best, mutually uncorrelated ensembles are simulated for real afterwards (worker.py);
  * H uses a train block and a held-out test block (last TEST_DAYS of IS): a candidate whose test Sharpe falls
    below TEST_KEEP x train Sharpe is invalid. An isolated IS study instead passes Train alone and validates later;
  * the market-correlation term uses the account's ACTIVE alphas, and similarity includes real PnL correlation.
Pure python/numpy; no WQ calls here.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from time import monotonic

import numpy as np

# --- search parameters ---
POP = 20
ELITE = 2
P_LOCAL = 0.95
LS_ACCEPT, LS_TARGET, LS_TRIES = 0.001, 0.05, 100
DIST_MIN, REPAIR_TRIES = 0.15, 100
TABU_PEN_AT, TABU_REPAIR_AT, TABU_PEN = 0.40, 0.60, 0.15
CHECK_EVERY, STAG_EVALS, STAG_GENS = 1000, 4000, 4
PROTECT, DECAY_SCALE, W_FLOOR, W_ACTIVE = 3000, 9000, 0.20, 0.25
ARCHIVE_MAX, CLUSTER_SIM, REP_SIM, MERGE_SIM = 50, 0.50, 0.80, 0.90
# --- ensemble shape ---
K_MIN, K_MAX = 3, 7
DECAYS = (0, 2, 4, 6, 8)
TEST_DAYS, TEST_KEEP = 504, 0.6
BOOK = 1e7          # calibrated on the probe terms: WQ returns = annual pnl / ~1e7
TURN_MULT = 2.0
DEFAULT_SR_PICK, DEFAULT_FIT_PICK = 1.6, 1.05
SR_PICK, FIT_PICK = DEFAULT_SR_PICK, DEFAULT_FIT_PICK
# component weights (market corr -> corr with submitted alphas, return -> WQ fitness)
W_SR, W_RET, W_CORR, W_LDEEP, W_MDD, W_LBAR, W_UW = 10, 8, 6, 1.5, 1, 1, 1
W_SUM = W_SR + W_RET + W_CORR + W_LDEEP + W_MDD + W_LBAR + W_UW
EPS = 0.1
SIM_POP = dict(terms=0.30, fields=0.20, ops=0.10, pnl=0.30, window=0.05, decay=0.05)
SIM_MEM = dict(terms=0.20, fields=0.20, ops=0.10, pnl=0.40, window=0.05, decay=0.05)


@dataclass
class Term:
    key: str            # expression body, e.g. rank(ts_mean(field, 63))
    field: str
    op: str
    window: int
    pnl: np.ndarray     # daily pnl, aligned to the pool's dates, already z-scaled to unit std
    sharpe: float
    turnover: float
    dataset: str | None = None


@dataclass(frozen=True)
class Ens:
    terms: tuple        # sorted tuple of (term_key, sign)
    decay: int

    def expr(self) -> str:
        # add(..., filter=true) treats a term's NaN as 0 (with plain "a + b" a stock missing in ANY term drops out of
        # the whole alpha). rank() is 0..1, so every term is centred first: NaN -> 0 = neutral.
        return "add(" + ", ".join(("" if s > 0 else "-") + f"subtract({k}, 0.5)" for k, s in self.terms) + ", filter=true)"


@dataclass
class Rec:
    ens: Ens
    H: float
    pnl: np.ndarray | None
    info: dict = field(default_factory=dict)
    search_score: float = -math.inf
    train_sharpe: float | None = None


def _drawdown_stats(cum: np.ndarray):
    peak = np.maximum.accumulate(cum)
    dd = peak - cum
    mdd = float(dd.max()) if len(dd) else 0.0
    under = dd > 1e-12
    eps, cur, deep_len, deep_val, cur_max = [], 0, 0, 0.0, 0.0
    for u, d in zip(under, dd):
        if u:
            cur += 1
            cur_max = max(cur_max, d)
        elif cur:
            eps.append(cur)
            if cur_max >= deep_val:
                deep_val, deep_len = cur_max, cur
            cur, cur_max = 0, 0.0
    if cur:
        eps.append(cur)
        if cur_max >= deep_val:
            deep_len = cur
    lbar = float(np.mean(eps)) if eps else 0.0
    return mdd, float(deep_len), lbar, float(under.mean()) if len(under) else 0.0


def sharpe(x: np.ndarray) -> float:
    s = x.std()
    return float(x.mean() / s * math.sqrt(252)) if s > 0 else 0.0


class Search:
    def __init__(self, terms: list[Term], book_pnls: list[np.ndarray], archive: list[dict] | None = None,
                 rng: random.Random | None = None, budget: int = 20000, *, require_mixed=False, train_only=False,
                 objective="h", retain_pnl=True, strict_budget=False):
        if objective not in ("h", "sharpe"):
            raise ValueError("Search objective must be h or sharpe.")
        self.T = {t.key: t for t in terms}
        self.keys = list(self.T)
        self.book = [b for b in book_pnls if b is not None and b.std() > 0]
        self.rng = rng or random.Random()
        self.budget = budget
        self.train_only = train_only
        self.objective = objective
        self.retain_pnl = retain_pnl
        self.strict_budget = strict_budget or train_only
        self.cache: dict[Ens, Rec] = {}
        self.evals = 0
        self.archive = list(archive or [])     # [{"ens": Ens, "pnl": arr, "w_at": eval idx protection ends}]
        self.history: list[tuple[int, float, Ens]] = []
        self.restarts = 0
        self.tabu_added = 0
        self.require_mixed = require_mixed
        self.source_pairs = []
        if require_mixed:
            self.source_pairs = [
                (a.key, b.key) for i, a in enumerate(terms) for b in terms[i + 1:]
                if a.dataset and b.dataset and a.dataset != b.dataset and a.field != b.field
            ]
            if not self.source_pairs:
                raise ValueError("Mixed search requires distinct fields from two datasets.")

    def is_mixed(self, terms):
        sources = [self.T[key] for key, _ in terms if self.T[key].dataset]
        return len({term.dataset for term in sources}) > 1 and len({term.field for term in sources}) > 1

    # ---------- fitness ----------
    def _pnl(self, e: Ens) -> np.ndarray:
        # a rank-sum's PnL ~ the plain average of its terms' raw PnLs (smoothing it for decay overstated Sharpe ~3x);
        # decay only lowers the turnover estimate.
        return sum(s * self.T[k].pnl for k, s in e.terms) / len(e.terms)

    def H(self, e: Ens) -> Rec:
        if e in self.cache:
            return self.cache[e]
        if self.strict_budget and self.evals >= self.budget:
            return Rec(e, -math.inf, None)
        self.evals += 1
        x = self._pnl(e)
        rec = Rec(e, -math.inf, x if self.retain_pnl else None)
        tr = x if self.train_only else x[:-TEST_DAYS]
        sr = sharpe(tr)
        rec.train_sharpe = sr
        sr_te = None if self.train_only else sharpe(x[-TEST_DAYS:])
        ret = float(tr.mean()) * 252 / BOOK
        # real turnover ~ 1.3-2.3x the mean of the terms' turnover (terms simulated at decay 0)
        turn = TURN_MULT * float(np.mean([self.T[k].turnover for k, _ in e.terms])) / (1 + 0.05 * e.decay)
        fit = sr * math.sqrt(abs(ret) / max(turn, 0.125))       # WQ fitness
        rec.info = {"sr_train": round(sr, 3)}
        if sr_te is not None:
            rec.info["sr_test"] = round(sr_te, 3)
        rec.info.update(fit=round(fit, 3), ret=round(ret, 4), turnover_est=round(turn, 3))
        if sr <= 0 or ret <= 0 or (sr_te is not None and sr_te < TEST_KEEP * sr) or not (0.01 < turn < 0.7):
            self.cache[e] = rec
            return rec
        corr = max([abs(float(np.corrcoef(x, b)[0, 1])) for b in self.book] or [0.0])
        rec.info["book_corr"] = round(corr, 3)
        cum = np.cumsum(tr) / BOOK                               # cumulative return, fraction of book
        mdd, ldeep, lbar, uw = _drawdown_stats(cum)
        comps = [(W_SR, sr), (W_RET, fit),
                 (W_CORR, max(1 - corr, 0.001)), (W_LDEEP, 1 / (1 + ldeep / 90)), (W_MDD, 1 / (1 + mdd / 0.15)),
                 (W_LBAR, 1 / (1 + lbar / 30)), (W_UW, 1 / (1 + uw / 0.5))]
        g = math.exp(sum(w * math.log(c + EPS) for w, c in comps) / W_SUM)
        rec.H = g / (len(e.terms) ** 0.2)
        rec.search_score = sr if self.objective == "sharpe" else rec.H
        self.cache[e] = rec
        self.history.append((self.evals, rec.search_score, e))
        return rec

    # ---------- similarity ----------
    def _parts(self, e: Ens):
        ts = [self.T[k] for k, _ in e.terms]
        return ({(k, s) for k, s in e.terms}, {t.field for t in ts}, {t.op for t in ts}, {t.window for t in ts})

    @staticmethod
    def _jac(a, b):
        return len(a & b) / len(a | b) if a | b else 1.0

    def sim(self, a: Ens, b: Ens, w: dict, pa=None, pb=None) -> float:
        A, B = self._parts(a), self._parts(b)
        pa = self._pnl(a) if pa is None else pa
        pb = self._pnl(b) if pb is None else pb
        c = float(np.corrcoef(pa, pb)[0, 1]) if pa.std() > 0 and pb.std() > 0 else 0.0
        return (w["terms"] * self._jac(A[0], B[0]) + w["fields"] * self._jac(A[1], B[1]) + w["ops"] * self._jac(A[2], B[2])
                + w["pnl"] * max(c, 0.0) + w["window"] * self._jac(A[3], B[3]) + w["decay"] * (a.decay == b.decay))

    # ---------- tabu ----------
    def _w(self, entry) -> float:
        a = self.evals - entry["w_at"]
        return 1.0 if a <= 0 else W_FLOOR + (1 - W_FLOOR) * math.exp(-a / DECAY_SCALE)

    def tabu(self, e: Ens) -> float:
        best, pe = 0.0, None
        for en in self.archive:
            w = self._w(en)
            if w <= W_ACTIVE:
                continue
            pe = self._pnl(e) if pe is None else pe
            best = max(best, w * self.sim(e, en["ens"], SIM_MEM, pe, en["pnl"]))
        return best

    def S(self, e: Ens) -> float:
        score = self.H(e).search_score
        if score == -math.inf:
            return score
        t = self.tabu(e)
        return score - TABU_PEN * max(0.0, (t - TABU_PEN_AT) / (1 - TABU_PEN_AT))

    # ---------- moves ----------
    def random_ens(self) -> Ens:
        k = self.rng.randint(K_MIN, min(K_MAX, len(self.keys)))
        if self.source_pairs:
            pair = self.rng.choice(self.source_pairs)
            other = self.rng.sample([key for key in self.keys if key not in pair], k - len(pair))
            ks = [*pair, *other]
        else:
            ks = self.rng.sample(self.keys, k)
        return Ens(tuple(sorted((x, 1 if self.T[x].sharpe >= 0 else -1) for x in ks)), self.rng.choice(DECAYS))

    def _mk(self, d: dict, decay: int) -> Ens | None:
        if not (K_MIN <= len(d) <= K_MAX):
            return None
        terms = tuple(sorted(d.items()))
        if self.require_mixed and not self.is_mixed(terms):
            return None
        return Ens(terms, decay)

    def mutate(self, e: Ens) -> Ens:
        d = dict(e.terms)
        for _ in range(10):
            mv = self.rng.random()
            d2 = dict(d)
            dec = e.decay
            if mv < 0.35:                                    # replace a term
                d2.pop(self.rng.choice(list(d2)))
                k = self.rng.choice(self.keys)
                d2[k] = 1 if self.T[k].sharpe >= 0 else -1
            elif mv < 0.55:                                  # add a term
                k = self.rng.choice(self.keys)
                d2[k] = 1 if self.T[k].sharpe >= 0 else -1
            elif mv < 0.75:                                  # remove a term
                d2.pop(self.rng.choice(list(d2)))
            elif mv < 0.85:                                  # flip a sign
                k = self.rng.choice(list(d2))
                d2[k] = -d2[k]
            else:
                dec = self.rng.choice(DECAYS)
            n = self._mk(d2, dec)
            if n and n != e:
                return n
        return e

    def crossover(self, a: Ens, b: Ens) -> list[Ens]:
        out = []
        da, db = dict(a.terms), dict(b.terms)
        for _ in range(6):
            mv = self.rng.random()
            d = dict(da)
            if mv < 0.30:                                    # single-term replacement from donor
                d.pop(self.rng.choice(list(d)))
                k = self.rng.choice(list(db))
                d[k] = db[k]
            elif mv < 0.80:                                  # multiple-term replacement, keep size
                n = self.rng.randint(1, max(1, len(d) - 1))
                for k in self.rng.sample(list(d), n):
                    d.pop(k)
                for k in self.rng.sample(list(db), min(n, len(db))):
                    d[k] = db[k]
            else:                                            # block replacement: half of each
                ka = self.rng.sample(list(da), max(1, len(da) // 2))
                kb = self.rng.sample(list(db), max(1, len(db) // 2))
                d = {k: da[k] for k in ka} | {k: db[k] for k in kb}
            n = self._mk(d, self.rng.choice((a.decay, b.decay)))
            if n and n not in (a, b) and n not in out:
                out.append(n)
            if len(out) == 2:
                break
        return out or [a, b]

    def local_search(self, e: Ens) -> Ens:
        s0 = cur = self.S(e)
        if cur == -math.inf:
            return e
        for _ in range(LS_TRIES):
            if self.evals >= self.budget:
                break
            n = self.mutate(e)
            sn = self.S(n)
            if sn != -math.inf and (sn - cur) / max(abs(cur), 1e-12) > LS_ACCEPT:
                e, cur = n, sn
                if (cur - s0) / max(abs(s0), 1e-12) >= LS_TARGET:
                    break
        return e

    def _repair(self, e: Ens, score, goal, higher: bool) -> Ens:
        v = score(e)
        for _ in range(REPAIR_TRIES):
            if (v >= goal) if higher else (v < goal):
                break
            n = self.mutate(e)
            nv = score(n)
            if (nv > v) if higher else (nv < v):
                e, v = n, nv
        return e

    def delta(self, e: Ens, ref: list[Ens]) -> float:
        pe = self._pnl(e)
        return min([1 - self.sim(e, r, SIM_POP, pe) for r in ref] or [1.0])

    # ---------- stagnation / archive / restart ----------
    def _stagnant(self, since: int) -> bool:
        recs = [(i, h, e) for i, h, e in self.history if i >= since and h > -math.inf]
        if not recs:
            return self.evals - since >= STAG_EVALS
        last_i, last_h, last_e = recs[0]
        for i, h, e in recs[1:]:
            if h >= last_h + 0.05 or (h >= last_h + 0.02 and self.sim(e, last_e, SIM_MEM) <= 0.75):
                last_i, last_h, last_e = i, h, e
        return self.evals - last_i >= STAG_EVALS

    def _update_archive(self, since: int) -> bool:
        recs = sorted({e: h for i, h, e in self.history if i >= since and h > -math.inf}.items(), key=lambda x: -x[1])
        if not recs:
            return False
        best = recs[0][1]
        pool = recs[:150]
        clusters: list[list] = []
        for e, h in pool:
            pe = self._pnl(e)
            bi, bs = None, -1.0
            for ci, c in enumerate(clusters):
                s = max(self.sim(e, m, SIM_MEM, pe) for m, _ in c[:10])
                if s > bs:
                    bi, bs = ci, s
            if bi is not None and bs >= CLUSTER_SIM:
                clusters[bi].append((e, h))
            else:
                clusters.append([(e, h)])
        good = [c for c in clusters if len(c) >= 0.05 * len(pool) and c[0][1] >= best - 0.05][:3] or \
            [c for c in clusters if c[0][1] >= best - 0.05][:1]
        changed = False
        for c in good:
            reps = [c[0][0]]
            for e, _ in c[1:]:
                if len(reps) == 3:
                    break
                if all(self.sim(e, r, SIM_MEM) < REP_SIM for r in reps):
                    reps.append(e)
            for r in reps:
                pr = self._pnl(r)
                near = max(self.archive, key=lambda a: self.sim(r, a["ens"], SIM_MEM, pr, a["pnl"]), default=None)
                if near is not None and self.sim(r, near["ens"], SIM_MEM, pr, near["pnl"]) >= MERGE_SIM:
                    near["w_at"] = self.evals + PROTECT
                else:
                    self.archive.append({"ens": r, "pnl": pr, "w_at": self.evals + PROTECT})
                    self.tabu_added += 1
                changed = True
        self.archive.sort(key=lambda a: -self._w(a))
        del self.archive[ARCHIVE_MAX:]
        return changed

    def _restart(self, pop: list[Ens]) -> list[Ens]:
        ranked = sorted(pop, key=self.S, reverse=True)
        keep = ranked[:5] + [e for e in ranked[5:] if self.tabu(e) < TABU_REPAIR_AT]
        new = keep[: POP // 2]
        tries = 0
        while len(new) < POP and tries < 400:
            tries += 1
            e = self._repair(self.random_ens(), self.tabu, TABU_REPAIR_AT, higher=False)
            if self.tabu(e) < TABU_REPAIR_AT and e not in new:
                new.append(e)
        while len(new) < POP:
            new.append(self.random_ens())
        self.restarts += 1
        return new

    # ---------- main loop ----------
    def run(self, max_gens: int = 10_000, *, progress=None) -> list[Rec]:
        pop = [self.random_ens() for _ in range(POP)]
        since, last_check, gens_since = 0, 0, 0
        completed = 0
        next_update = 0.0
        for generation in range(max_gens):
            if progress is not None and monotonic() >= next_update:
                progress(self.evals, generation)
                next_update = monotonic() + 2
            if self.evals >= self.budget:
                break
            ranked = sorted(pop, key=self.S, reverse=True)
            nxt = ranked[:ELITE]
            while len(nxt) < POP and self.evals < self.budget:
                p1 = ranked[0]
                cands = [e for e in ranked[1:] if not (self.tabu(p1) >= TABU_PEN_AT and self.tabu(e) >= TABU_PEN_AT)] \
                    or ranked[1:]
                p1p = self._pnl(p1)
                p2 = min(cands, key=lambda e: (self.sim(p1, e, SIM_POP, p1p), self.tabu(e), -self.S(e)))
                for child in self.crossover(p1, p2):
                    if len(nxt) >= POP:
                        break
                    if self.rng.random() < P_LOCAL:
                        child = self.local_search(child)
                    if self.archive:
                        child = self._repair(child, self.tabu, TABU_REPAIR_AT, higher=False)
                    ref = ranked + nxt
                    child = self._repair(child, lambda e: self.delta(e, ref), DIST_MIN, higher=True)
                    if self.archive:
                        child = self._repair(child, self.tabu, TABU_REPAIR_AT, higher=False)
                    nxt.append(child)
                ranked = ranked[1:] + ranked[:1]     # next leader for the next pair
            pop = nxt
            completed = generation + 1
            gens_since += 1
            if self.evals - last_check >= CHECK_EVERY and gens_since >= STAG_GENS:
                last_check = self.evals
                if self._stagnant(since) and self._update_archive(since):
                    pop = self._restart(pop)
                    since, gens_since = self.evals, 0
        if progress is not None:
            progress(self.evals, completed)
        return sorted((r for r in self.cache.values() if r.H > -math.inf), key=lambda r: -r.search_score)


def pick_diverse(recs: list[Rec], n: int, others: list[np.ndarray], max_corr: float = 0.7,
                 *, prefer_strong: bool = True, pnl_for=None) -> list[Rec]:
    """AlphaForge-style admission: best H first, then each next one must stay below max_corr (PnL) with every
    picked one and with the submitted book."""
    out = []
    if prefer_strong:
        strong = [r for r in recs if r.info.get("sr_train", 0) >= SR_PICK and r.info.get("fit", 0) >= FIT_PICK]
        preferred = {id(r) for r in strong}
        recs = strong + [r for r in recs if id(r) not in preferred]
    for r in recs:
        if len(out) == n:
            break
        pnl = pnl_for(r.ens) if r.pnl is None and pnl_for is not None else r.pnl
        if all(abs(float(np.corrcoef(pnl, o.pnl)[0, 1])) < max_corr for o in out) and \
                all(abs(float(np.corrcoef(pnl, b)[0, 1])) < max_corr for b in others if b is not None and b.std() > 0):
            r.pnl = pnl
            out.append(r)
    return out
