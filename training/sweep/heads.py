"""Train-only scoring heads. Inference workers never fit or receive labels."""
from collections import defaultdict
from math import erf, exp, isfinite, log, sqrt, sumprod
import random
from statistics import fmean

from jobagent.pipeline import experiment as xp
from jobagent.pipeline import score_adapter as sa

METHODS = ("raw", "temperature", "r2", "r4", "r8", "ridge", "ordinal")
SEED = 20261218


def grouped(cases):
    """Balance job counts greedily. Assignment sees employers and counts only."""
    groups = defaultdict(list)
    for i, c in enumerate(cases):
        groups[c["employer"]].append(i)
    if len(groups) < 5:
        raise ValueError("At least five employers required")
    folds = [[] for _ in range(5)]
    for company in sorted(groups, key=lambda c: (-len(groups[c]), xp.digest([SEED, c]))):
        min(folds, key=len).extend(groups[company])
    return [sorted(fold) for fold in folds]


def log_probs(p):
    return [log(max(v, 1e-15)) for v in p]


def representation(p):
    # Softmax has an arbitrary offset. Remove it from the native head features.
    logits = log_probs(p)
    center = fmean(logits)
    return [x - center for x in logits]


def standardize(train, test):
    center = list(map(fmean, zip(*train, strict=True)))
    def centered(v):
        return [x-c for x, c in zip(v, center, strict=True)]
    x = [centered(v) for v in train]
    scale = sqrt(fmean(sumprod(v, v) for v in x))
    if scale < 1e-8:
        scale = 1.0
    def transform(rows):
        return [[v/scale for v in row] for row in rows]
    return transform(x), transform(map(centered, test))


def low_rank(xs, labels, logits, test, base, rank):
    """Same residual parameterization, initialization and AdamW as the reference adapter."""
    rng = random.Random(SEED)
    a = [[rng.gauss(0, 0.15) for _ in range(len(xs[0])+1)] for _ in range(rank)]
    b = [[0.0]*rank for _ in range(10)]
    head = {"a": a, "b": b}
    moments = [([0.]*len(row), [0.]*len(row)) for row in a+b]
    inputs = [x + [1.] for x in xs]
    columns = list(zip(*inputs))
    for step in range(1, 25):
        errors, z = [], []
        for x, y, prior in zip(inputs, labels, logits, strict=True):
            projected, corrected = sa._forward(head, x, prior)
            e = sa._softmax(corrected)
            e[y-1] -= 1
            errors.append([v/len(xs) for v in e])
            z.append(projected)
        bt = list(zip(*b))
        dz = [sa._linear(bt, e) for e in errors]
        da = [sa._linear(columns, row) for row in zip(*dz)]
        zt = list(zip(*z))
        db = [sa._linear(zt, row) for row in zip(*errors)]
        sa._step(a+b, da+db, moments, step)
    return [sa._softmax(sa._forward(head, x+[1.], prior)[1])
            for x, prior in zip(test, base, strict=True)]


def ridge(k, labels, out):
    # Conjugate gradient on (X X^T + I) alpha = y - mean(y).
    mean = fmean(labels)
    r = [y-mean for y in labels]
    a, d = [0.]*len(r), r
    norm = sumprod(r, r)
    for _ in range(100):
        if norm < 1e-16:
            break
        kd = [sumprod(row, d)+v for row, v in zip(k, d)]
        t = norm/sumprod(d, kd)
        a = [v+t*w for v, w in zip(a, d)]
        r = [v-t*w for v, w in zip(r, kd)]
        new = sumprod(r, r)
        d = [v+new/norm*w for v, w in zip(r, d)]
        norm = new
    def rounded(mu):
        # Fixed one-point SD for a distribution. Scores round to nearest, clipped at the ends.
        cdf = [0.] + [0.5*(1+erf((j+.5-mu)/sqrt(2))) for j in range(1, 10)] + [1.]
        p = [hi-lo for hi, lo in zip(cdf[1:], cdf)]
        return p
    return [rounded(mean+sumprod(row, a)) for row in out]


def ordinal(k, labels, out):
    """Proportional odds with shared L2-regularized slope, all-threshold logistic loss."""
    def sigmoid(x):
        return 1/(1+exp(min(700., -x)))
    n = len(k)
    cuts = []
    for j in range(1, 10):
        lower = sum(y <= j for y in labels)
        cuts.append(log((lower+.5)/(n-lower+.5)))
    a = [0.]*n
    rate = 1/(1+.25*(9*max(sum(map(abs, row)) for row in k)+n))
    for _ in range(240):
        grad = [0.]*9
        for i, (s, y) in enumerate(zip(sa._linear(k, a), labels)):
            total = 0.
            for j, cut in enumerate(cuts):
                e = sigmoid(s-cut)-(y > j+1)
                grad[j] += e
                total += e
            a[i] -= rate*(a[i]+total)
        cuts = sorted(c+rate*g for c, g in zip(cuts, grad))
    def probs(s):
        cdf = [0.] + [sigmoid(c-s) for c in cuts] + [1.]
        return [hi-lo for hi, lo in zip(cdf[1:], cdf)]
    return list(map(probs, sa._linear(out, a)))


def fit_predict(train, labels, test):
    """Examples consist only of a vector and the frozen distribution for one task."""
    if len(train) != len(labels) or not labels or not all(map(xp.valid_score, labels)):
        raise ValueError("Training requires aligned 1–10 ratings")
    xs, ps = zip(*train)
    xt, pt = zip(*test)
    x, z = standardize(xs, xt)
    priors, base = list(map(log_probs, ps)), list(map(log_probs, pt))
    def scaled(v, t):
        return sa._softmax([w/t for w in v])
    def nll(t):
        return -sum(log(max(scaled(v, t)[y-1], 1e-30)) for v, y in zip(priors, labels))
    temperature = min((.5, .75, 1., 1.5, 2., 3., 5.), key=nll)
    result = {"raw": list(pt), "temperature": [scaled(v, temperature) for v in base]}
    for rank in (2, 4, 8):
        result[f"r{rank}"] = low_rank(x, labels, priors, z, base, rank)
    k = [sa._linear(x, row) for row in x]
    out = [sa._linear(x, row) for row in z]
    result["ridge"] = ridge(k, labels, out)
    result["ordinal"] = ordinal(k, labels, out)
    if not all(len(p) == 10 and abs(sum(p)-1)<1e-6 and all(isfinite(v) and v >= 0 for v in p)
               for rows in result.values() for p in rows):
        raise ValueError("Invalid fitted probabilities")
    return result, temperature
