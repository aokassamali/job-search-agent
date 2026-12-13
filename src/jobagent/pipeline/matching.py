"""Extract posting criteria before seeing the candidate. Retrieve evidence locally by criterion."""

from collections import Counter
from dataclasses import dataclass
from math import log1p
import re
from textwrap import shorten

from jobagent.pipeline.descriptions import (
    evidence_sentences, material_criteria, qualification_inputs, role_description,
)


@dataclass(frozen=True)
class Requirements:
    required: list[str]
    duties: str
    choices: dict[int, str]
    remaining: list[str]

    @classmethod
    def extract(cls, posting: str):
        required, _ = qualification_inputs(posting)
        _, duties = qualification_inputs(role_description(posting))
        selected, remaining = material_criteria(required, duties)
        # Prefer work that can actually be substantiated over generic self-descriptions.
        pool = [*selected, *remaining]
        tasks = [s for s in pool if _TASK.search(s) and s not in required]
        if tasks and not any(s in tasks for s in selected):
            replaceable = [i for i, s in enumerate(selected) if _SOFT.search(s)]
            if replaceable:
                i = replaceable[-1]
                j = remaining.index(tasks[0])
                selected[i], remaining[j] = remaining[j], selected[i]
        return cls(required, duties, dict(enumerate(selected, 1)), remaining)


_TASK = re.compile(
    r"\b(?:analy[sz]e|analysis|build|design|experiment\w*|forecast\w*|measure|estimate|modeling|"
    r"optimi[sz]\w*|develop|implement|evaluate|ownership|prototype|decision\w*)\b", re.I,
)
_SOFT = re.compile(r"\b(?:comfortable|proactive|attitude|check.ins|constant supervision|strong relationships|"
                   r"communication skills|high bar for|self.starter|passionate)\b", re.I)
_IGNORE = set("""the and for that with from have will our work role ability strong experience projects project
              years skills working required preferred within across their must should than other also team teams
              using used need well tools this into your you they data models model business including through
              proven building build company develop development support helped""".split())
_CONCEPTS = {
    "experiment": r"a[/ -]b test\w*|experimenta?\w*|randomi[sz]\w*|controlled trials?",
    "causal": r"causal\w*|treatment effects?|difference.in.differences",
    "optimization": r"optimi[sz]\w*|(?:linear|integer|mathematical) programming|operations research|milp",
    "forecast": r"forecast\w*|time series",
    "pipeline": r"etl|elt|pipelines?",
    "metric": r"kpis?|metrics?",
    "evaluate": r"evaluat\w*|benchmark\w*",
    "crypto": r"crypto\w*|digital assets?",
    "statistics": r"statistic\w*",
    "analysis": r"analy[sz]\w*|analysis|analytics",
    "ownership": r"own(?:ed|er|ing|ership)?",
}
_PATTERNS = [(name, re.compile(rf"\b(?:{pattern})\b", re.I)) for name, pattern in _CONCEPTS.items()]


def terms(text: str) -> Counter:
    text = text.casefold()
    for token, pattern in _PATTERNS:
        text = pattern.sub(token, text)
    return Counter(t for t in re.findall(r"[a-z]{3,}|\b(?:ai|ml|bi)\b", text) if t not in _IGNORE)


class EvidenceIndex:
    """Small in-memory BM25 index. Retrieval is a hint and never awards points or removes facts."""

    def __init__(self, facts: dict[str, str]):
        self.documents = {key: terms(fact) for key, fact in facts.items()}
        df = Counter(t for doc in self.documents.values() for t in doc)
        n = len(facts)
        self.idf = {t: log1p((n - count + 0.5) / (count + 0.5)) for t, count in df.items()}
        self.average = sum(doc.total() for doc in self.documents.values()) / max(1, n) or 1

    def retrieve(self, line: str) -> dict[str, float]:
        query = terms(line)
        scores = {}
        for key, doc in self.documents.items():
            norm = 1.2 * (0.25 + 0.75 * doc.total() / self.average)
            score = sum(self.idf[t] * doc[t] * 2.2 / (doc[t] + norm) for t in sorted(query.keys() & doc.keys()))
            if score:
                scores[key] = score
        return dict(sorted(scores.items(), key=lambda pair: (-pair[1], pair[0])))


def work_excerpt(requirements: Requirements, goals: tuple[str, ...]) -> str:
    """Use the actual duties for display, independently of the résumé and its availability."""
    lines = evidence_sentences(requirements.duties)
    if not lines:
        return ""
    goal_terms = terms(" ".join(goals))
    best = max(lines, key=lambda s: (bool(_TASK.search(s)), len(goal_terms.keys() & terms(s).keys())))
    return shorten(best, width=138, placeholder="…")


def fact_excerpt(fact: str, requirement: str, width: int = 120) -> str:
    """Quote a contiguous passage, including when a bullet starts with a long employment header."""
    body = re.sub(r"^.{0,115}?\b(?:19|20)\d{2}\s*[–—-]\s*(?:[a-z]{3,9}\s+)?(?:\d{4}|present)\s+", "", fact, flags=re.I)
    segments = re.split(r"(?<=[.!?])\s+(?=[A-Z])", body)
    query = terms(requirement)
    best = max(segments, key=lambda s: len(terms(s).keys() & query.keys()))
    if len(best) > width:
        # Keep a late matched phrase visible without rewriting it into a new claim.
        positions = [m.start() for m in re.finditer(r"\S+", best) if terms(m[0]).keys() & query.keys()]
        if positions and positions[0] >= width - 12:
            best = "…" + best[best.rfind(" ", 0, positions[0] - width // 3) + 1:]
    return shorten(best, width=width, placeholder="…")


def evidence_counts(checks: list[dict]) -> dict[str, int]:
    """Share only numerical summaries with the reviewer and the compact audit."""
    primary = Counter(c["ids"][0] for c in checks if c["ids"])
    return {
        "criteria": len(checks),
        "scope_confirmed": sum(c["support"] in ("meets", "exceeds") for c in checks),
        "distinct_primary_facts": len(primary),
        "most_uses_of_one_primary_fact": max(primary.values(), default=0),
        "criteria_with_retrieval_agreement": sum(bool(set(c["ids"]) & set(c["retrieved"])) for c in checks),
    }
