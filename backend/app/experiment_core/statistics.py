from __future__ import annotations
import math, random, statistics
from statistics import NormalDist


def block_bootstrap_mean_ci(values, block=5, confidence=.95, draws=1000, seed=0):
    xs=[float(x) for x in values if x is not None]
    if len(xs)<max(3,block):return {"available":False,"reason":"insufficient observations"}
    rng=random.Random(seed); n=len(xs); means=[]
    for _ in range(draws):
        sample=[]
        while len(sample)<n:
            start=rng.randrange(n); sample.extend(xs[(start+j)%n] for j in range(block))
        means.append(statistics.fmean(sample[:n]))
    means.sort(); alpha=(1-confidence)/2
    lo=means[max(0,int(alpha*draws))]; hi=means[min(draws-1,int((1-alpha)*draws)-1)]
    return {"available":True,"mean":statistics.fmean(xs),"low":lo,"high":hi,"confidence":confidence,"n":n}


def probabilistic_sharpe(sharpe, benchmark=0.0, n=None, skew=0.0, kurtosis=3.0):
    if n is None or n<3:return {"available":False,"reason":"need at least 3 return observations"}
    sr=float(sharpe); denom=math.sqrt(max(1e-12,(1-skew*sr+((kurtosis-1)/4)*sr*sr)/(n-1)))
    z=(sr-float(benchmark))/denom
    return {"available":True,"probability":NormalDist().cdf(z),"z":z,"n":int(n)}


def deflated_sharpe(sharpe, n=None, trials=1, skew=0.0, kurtosis=3.0):
    if n is None or n<3:return {"available":False,"reason":"need return observations"}
    trials=max(1,int(trials)); # conservative expected max of Gaussian trial Sharpe
    expected_max=NormalDist().inv_cdf(max(.5,min(.999999,1-1/(trials+1))))/math.sqrt(max(1,n-1))
    psr=probabilistic_sharpe(sharpe,expected_max,n,skew,kurtosis)
    return {**psr,"expected_max_sharpe":expected_max,"trials":trials}


def cscv_pbo(performance_matrix):
    """Combinatorially symmetric cross-validation PBO approximation.
    Rows are time slices/folds; columns are strategy variants. Requires >=4 folds and >=2 variants.
    """
    m=[list(map(float,row)) for row in performance_matrix if row]
    if len(m)<4 or not m or len(m[0])<2:return {"available":False,"reason":"need >=4 folds and >=2 variants"}
    k=len(m[0]); logits=[]
    # deterministic leave-half-out windows; cap work.
    splits=[]
    half=len(m)//2
    for start in range(min(len(m),32)):
        train=[m[(start+i)%len(m)] for i in range(half)]; test=[m[(start+half+i)%len(m)] for i in range(len(m)-half)]
        if train and test:splits.append((train,test))
    for train,test in splits:
        train_mean=[statistics.fmean(r[j] for r in train) for j in range(k)]; winner=max(range(k),key=lambda j:train_mean[j])
        test_mean=[statistics.fmean(r[j] for r in test) for j in range(k)]; rank=sorted(range(k),key=lambda j:test_mean[j]).index(winner)+1
        w=rank/(k+1); logits.append(math.log(w/(1-w)))
    return {"available":True,"pbo":sum(1 for x in logits if x<0)/len(logits),"splits":len(logits),"logit_mean":statistics.fmean(logits)}
