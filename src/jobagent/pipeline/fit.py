"""Independent résumé coverage and a bounded combination with verified Qwen evidence."""

from dataclasses import dataclass
from math import floor
import re

from jobagent.pipeline.matching import Requirements, terms

# Count a skill once, even if mentioned in several bullets. Avoid generic tokens
# like "model", "analysis" and "experience" that mean very different things across roles.
_SKILLS = {
    "sql": r"sql|postgres(?:ql)?|mysql|t-sql",
    "python": r"python|pandas|numpy|scipy",
    "r": r"(?-i:R)(?!\s*&\s*D\b)|tidyverse|ggplot2",
    "excel": r"excel(?! (?:at|in|as)\b)|spreadsheets?",
    "tableau": r"tableau", "power bi": r"power[ -]?bi", "looker": r"looker",
    "spark": r"(?:py)?spark", "sas": r"sas", "java": r"java", "scala": r"scala",
    "aws": r"aws|amazon web services", "azure": r"azure", "gcp": r"gcp|google cloud",
    "pytorch": r"pytorch", "tensorflow": r"tensorflow", "docker": r"docker",
    "kubernetes": r"kubernetes|k8s", "airflow": r"airflow", "dbt": r"dbt",
    "snowflake": r"snowflake", "bigquery": r"bigquery",
    "experiments": r"a[/ -]b(?: testing| tests?)?|experiment(?:ation|s|al design)?|randomi[sz]ed trials?",
    "causal": r"causal(?:ity)?|treatment effects?|difference.in.differences|synthetic controls?",
    "statistics": r"statistic(?:s|al)?|econometrics?|hypothesis test(?:ing|s)?|regression",
    "optimization": r"(?:linear|integer|mathematical|mixed.integer) programming|operations research|"
                    r"milp|optimization (?:models?|problems?|algorithms?)",
    "forecast": r"forecast\w*|time[ -]series",
    "machine learning": r"machine learning|ml|scikit.learn|xgboost|lightgbm",
    "evaluation": r"evaluat\w* (?:\w+ ){0,2}(?:models?|accuracy)|(?:model|ml|llm) evaluat\w*|evaluation harness\w*",
    "retrieval": r"retrieval(?:.augmented)?|rag|vector search",
    "llm": r"llms?|large language models?|openai",
    "metrics": r"metrics?|kpis?|key performance indicators?",
    "dashboard": r"dashboards?|visuali[sz]ation\w*",
    "pipeline": r"etl|elt|(?:data|analytics|inference) pipelines?",
    "pricing": r"pricing|price elasticity",
    "financial modeling": r"financial models?|financial modell?ing|valuation models?|discounted cash flow",
    "planning": r"budget\w*|financial planning|fp\s*&\s*a|operating plans?",
    "market sizing": r"market sizing|addressable market|tam",
    "strategy": r"strategic planning|business strategy|strategy (?:and|&) operations|business operations",
    "funnel": r"funnels?|conversion rates?|cohort analys\w*",
    "credit": r"credit (?:risk|allocation|portfolios?|exposure|book)",
    "crypto": r"cryptocurrenc\w*|crypto|digital assets?",
}
_PATTERN = re.compile(r"\b(?:" + "|".join(f"({p})" for p in _SKILLS.values()) + r")\b", re.I)
_NAMES = tuple(_SKILLS)
_TOOLS = frozenset({
    "sql", "python", "r", "excel", "tableau", "power bi", "looker", "spark", "sas", "java", "scala",
    "aws", "azure", "gcp", "pytorch", "tensorflow", "docker", "kubernetes", "airflow", "dbt", "snowflake", "bigquery",
})
_NEGATED = re.compile(r"\b(?:no|never|without|lack(?:ing)?|not)\b[^,.;\n]{0,34}$", re.I)
_OR = re.compile(r"\s*(?:,?\s*(?:or|and/or)|/)\s*", re.I)
_LIST = re.compile(r"\s*,\s*")


def _mentions(text):
    for match in _PATTERN.finditer(text):
        if not _NEGATED.search(text[max(0, match.start() - 42):match.start()]):
            yield _NAMES[match.lastindex - 1], match.start(), match.end()


def _groups(line):
    """Treat a list like 'SQL and Python or R' as two targets."""
    groups = []
    previous = 0
    commas = 0
    for name, start, end in _mentions(line):
        between = line[previous:start]
        if groups and _OR.fullmatch(between):
            pool = groups[-1-commas:]
            groups[-1-commas:] = [frozenset({name}).union(*pool)]
            commas = 0
        else:
            commas = commas + 1 if groups and _LIST.fullmatch(between) else 0
            groups.append(frozenset({name}))
        previous = end
    return groups


def named_skill_gap(requirement, proof):
    """An 'or' between two tools does not waive a separate SQL requirement."""
    tools = {"sql", "python", "r", "power bi", "looker", "tableau", "sas"}
    targets = [group for group in _groups(requirement) if group & tools]
    if not targets:
        return None
    evidence = {name for name, _, _ in _mentions(proof)}
    similar = re.search(r"\b(?:similar|equivalent|comparable)\b", requirement, re.I)
    if (len(targets) == len(targets[0]) == 1 and not similar
            and re.search(r"\bor\b", requirement, re.I)):
        return None  # An alternative that is not in this vocabulary needs human or model judgment.
    for group in targets:
        if group & evidence:
            continue
        if (similar and group & {"power bi", "tableau", "looker"}
                and evidence & {"dashboard", "tableau", "power bi", "looker"}):
            continue
        return "The cited facts do not document the required tools."
    return None


def _credit(origin, text):
    if origin.startswith("Education") or re.match(r"^(?:technical )?(?:skills|tools|languages)\s*:", text, re.I):
        return .65
    if origin.startswith("Independent project"):
        return .9
    return 1.


@dataclass(frozen=True)
class Coverage:
    score: float | None
    matched: int
    total: int
    skills: dict[str, frozenset[str]]
    credit: dict[str, float]

    def propose(self, line, cited, retrieval, facts):
        """Find a compact set of facts for review. Retrieval alone never awards credit."""
        targets = set(_groups(line))
        if not targets:
            # Some duties (e.g. customer research) have no named tool or skill.
            # Ask the two reviewers only when several concrete terms agree.
            query = terms(line).keys() - {"analysis", "ability", "knowledge", "management", "results",
                                          "stakeholders", "leadership", "communication", "process"}
            for key in retrieval:
                if self.credit[key] > .65 and len(query & terms(facts[key]).keys()) >= 2:
                    return [key]
            return []

        # Keep an already-cited accomplishment when it contributes to the proof.
        # Add complementary facts up to the existing primary + two supporting ID limit.
        candidates = {k: self.cited_skills(line, k) for k in self.skills if self.credit[k] > .65}
        selected = []
        while targets and candidates and len(selected) < 3:
            key = max(candidates, key=lambda k: (len(targets & candidates[k]), retrieval.get(k, 0),
                                                self.credit[k], k in cited))
            if not targets & candidates[key]:
                return []
            targets -= candidates.pop(key)
            selected.append(key)
        return [] if targets else selected

    def covers_tools(self, line, keys):
        """A broader search for transferable work cannot waive a named tool."""
        tools = {skill for key in keys if self.credit[key] > .65 for skill in self.skills[key]}
        return all(group & tools for group in _groups(line) if group & _TOOLS)

    def cited_skills(self, line, key):
        return {group for group in _groups(line) if self.credit[key] > .65 and self.skills[key] & group}

    def corroborated(self, verified):
        """An unrelated skills list cannot offset a gap in the job's actual duties."""
        return len({group for c in verified for k in c["ids"] for group in self.cited_skills(c["requirement"], k)})


def classical_fit(plan: Requirements, facts, origins, years, minimum) -> Coverage:
    """Weighted distinct skill recall, with a small contribution from documented duration."""
    skills = {key: frozenset(name for name, _, _ in _mentions(text)) for key, text in facts.items()}
    credit = {key: _credit(origins.get(key, ""), text) for key, text in facts.items()}
    targets = {}
    for line in [*plan.choices.values(), *plan.remaining]:
        for group in _groups(line):
            targets[group] = max(targets.get(group, 0), 2 if line in plan.required else 1)
    hits = {group: max((credit[k] for k, names in skills.items() if names & group), default=0)
            for group in targets}
    score = None
    if targets:
        ratio = sum(hits[group] * weight for group, weight in targets.items()) / sum(targets.values())
        if minimum and years is not None:
            ratio = .8 * ratio + .2 * min(1., years / minimum)
        score = round(10 * ratio, 3)
    return Coverage(score, sum(bool(v) for v in hits.values()), len(targets), skills, credit)


def hybrid_fit(coverage: Coverage, checks: list[dict], baseline: int, *, limited=False):
    """Combine only fully reviewed evidence. Missing mandatory criteria keep their existing limits."""
    flags = [c for c in checks if c.get("gap")]
    verified = [c for c in checks if c["support"] in ("meets", "exceeds")]
    weight = min(2, coverage.total) * .15
    summary = dict(classical=coverage.score, matched=coverage.matched, targets=coverage.total,
                   semantic=None, classical_weight=0., baseline=baseline)
    if limited or not verified or any(c["support"] == "unverified" for c in checks):
        return baseline, {**summary, "decision": "limited" if limited else "incomplete"}
    if flags and (len(flags) > 1 or flags[0]["type"] == "required" or
                  len(verified) < 2 or coverage.corroborated(verified) < 2):
        return baseline, {**summary, "decision": "unresolved"}
    # Required qualifications carry twice the weight of duties. No credit for
    # an unsupported duty. Stronger scope can distinguish complete matches.
    weights = [2 if c["type"] == "required" else 1 for c in checks]
    points = {"meets": 1., "exceeds": 1., "partial": .5, "missing": 0.}
    fraction = sum(w * points[c["support"]] for w, c in zip(weights, checks)) / sum(weights)
    # Reserve the last point of semantic strength for exceptional scope.
    # A solid match needn't reproduce every term used by the employer.
    semantic = 9 * fraction
    blended = (1 - weight) * semantic + weight * (coverage.score or 0)
    base = min(8, floor(blended + .5))
    bonus = min(2, sum(c["support"] == "exceeds" for c in verified)) if not flags and base == 8 else 0
    return max(1, base + bonus), {**summary, "semantic": round(semantic, 3), "classical_weight": weight,
                                  "decision": "blended" if weight else "semantic", "scope_bonus": bonus}
