"""Low-rank updates to Qwen's ten score-token logits. No gradients through the backbone."""

import math
from math import sumprod
import random

from jobagent.pipeline.experiment import CODES, valid_score


RANK = 4
STEPS = 24
SEED = 20261218


def _softmax(logits):
    peak = max(logits)
    weights = [math.exp(v - peak) for v in logits]
    total = sum(weights)
    return [w / total for w in weights]


def _linear(weights, x):
    return [sumprod(row, x) for row in weights]


def _input(head, vector):
    if len(vector) != len(head["center"]) or not all(map(math.isfinite, vector)):
        raise ValueError("Unexpected or nonfinite hidden state.")
    # A constant coordinate lets the rank-four update correct a global bias too.
    return [(x - m) / head["scale"] for x, m in zip(vector, head["center"])] + [1.0]


def _forward(head, x, base):
    # log softmax(W h) differs from W h only by an additive constant.
    z = _linear(head["a"], x)
    corrected = [b + d for b, d in zip(base, _linear(head["b"], z), strict=True)]
    return z, corrected


def predict(head, vector, base):
    if len(base) != len(CODES) or not all(map(math.isfinite, base)):
        raise ValueError("Bad score logits.")
    _, adapted = _forward(head, _input(head, vector), base)
    return tuple(1 + values.index(max(values)) for values in (base, adapted))


def _step(weights, grads, moments, step):
    # Full-batch AdamW. Only the small projection matrices get optimizer state.
    for row, grad, (first, second) in zip(weights, grads, moments, strict=True):
        for i, g in enumerate(grad):
            first[i] = 0.9 * first[i] + 0.1 * g
            second[i] = 0.999 * second[i] + 0.001 * g * g
            m, v = first[i] / (1 - 0.9 ** step), second[i] / (1 - 0.999 ** step)
            row[i] -= 0.025 * (m / (math.sqrt(v) + 1e-8) + 0.01 * row[i])


def fit(examples):
    """Each row contains one final hidden vector, ten base log probabilities and one owner score."""
    if not examples or not all(valid_score(score) for _, _, score in examples):
        raise ValueError("Supply independent training ratings from 1 to 10.")
    n = len(examples)
    dim = len(examples[0][0])
    if not dim or any(len(v) != dim or len(b) != len(CODES) or not all(map(math.isfinite, b))
                      for v, b, _ in examples):
        raise ValueError("Mismatched training features.")
    rng = random.Random(SEED)
    center = [sum(column) / n for column in zip(*(v for v, _, _ in examples))]
    scale = math.sqrt(sum(math.dist(v, center)**2 for v, _, _ in examples) / n)
    a = [[rng.gauss(0, 0.15) for _ in range(dim + 1)] for _ in range(RANK)]
    b = [[0.0] * RANK for _ in CODES]
    head = {"center": center, "scale": scale if scale > 1e-8 else 1., "a": a, "b": b}
    moments = [([0.] * len(row), [0.] * len(row)) for row in a + b]
    xs = [_input(head, vector) for vector, _, _ in examples]
    columns = list(zip(*xs))
    for step in range(1, STEPS + 2):
        errors, projected = [], []
        loss = 0.
        for x, (_, base, score) in zip(xs, examples, strict=True):
            z, logits = _forward(head, x, base)
            probabilities = _softmax(logits)
            loss -= math.log(max(probabilities[score - 1], 1e-30)) / n
            probabilities[score - 1] -= 1.
            errors.append([p / n for p in probabilities])
            projected.append(z)
        if not math.isfinite(loss):
            raise ValueError("Nonfinite training loss. No adapter saved.")
        if step == 1:
            head["initial_loss"] = loss
        if step > STEPS:
            head["final_loss"] = loss
            break
        # For each example, dB = error outer z, dA = (B.T @ error) outer x.
        dz = [_linear(list(zip(*b)), e) for e in errors]
        da = [_linear(columns, row) for row in zip(*dz)]
        db = [_linear(list(zip(*projected)), row) for row in zip(*errors)]
        _step(a + b, da + db, moments, step)
    return head
