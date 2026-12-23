"""Choose a specific, verifiable passage for one requirement."""

from collections import Counter
import re
from textwrap import shorten

from jobagent.pipeline.fit import _mentions
from jobagent.pipeline.matching import EvidenceIndex, terms


_GENERIC = set("""analysis analyst science scientist engineer engineering manager director senior junior lead
    associate consultant principal intern internship product specialist research researcher technical professional
    specialist coordinator director department organization corporate assistant director employers job position
    solution solutions industry knowledge expertise understanding background proficiency proficient practical
    leadership management operations level degree bachelor master university college education employer employment
    built developing developed create created make design designed manage implement implemented ownership own use
    evaluate working experience year month time day new highly ability related relevant different various
    general employees employer manage business client teams teamwork projects deliver delivering results deliverables
    communicate communication collaborate collaboration partner stakeholders reporting reports insights results
    process processes systems high quality decisions drive driven impact include minimum least
    jan feb mar apr may jun jul aug sep oct nov dec january february march april june july august september
    october november december present current""".split())
_DATES = re.compile(r"^.{0,160}?\b(?:19|20)\d{2}\s*[-–—]\s*(?:[a-z]{3,9}\s+)?(?:\d{4}|present)\b", re.I)


def skills(text):
    return {family for family, _, _ in _mentions(text)}


def distinct(line):
    return {w for w in terms(line) if len(w) >= 5 and w not in _GENERIC}


def specificity(line):
    return len(skills(line)), len(distinct(line))


def passage(fact, origin, line, width=95):
    """Ignore title, employer and dates. Quote the clause that supplied the overlap."""
    body = _DATES.sub("", fact).strip(" —–-:|")
    for label in origin.split(" · ")[1:]:
        body = body.removeprefix(label).lstrip(" —–-:|,")
    body = re.sub(r"^.{1,90}\b(?:analyst|engineer|manager|scientist|intern)\s*[:|—–]\s*", "", body, flags=re.I)
    query, named = distinct(line) - terms(origin).keys(), skills(line)
    best, rank = None, (0, 0)
    for part in re.split(r"(?<=[.!?;])\s+|\s+[|•]\s+", body):
        overlap = distinct(part) & query
        hits = [start for name, start, _ in _mentions(part) if name in named]
        score = len(hits), len(overlap)
        if score <= rank:
            continue
        rank = score
        pos = hits[0] if hits else next((m.start() for m in re.finditer(r"\S+", part)
                                        if terms(m[0]).keys() & overlap), 0)
        if pos > width - 20:
            part = "…" + part[part.rfind(" ", 0, pos - width // 3) + 1:]
        best = shorten(part, width=width, placeholder="…")
    return best


class Evidence:
    def __init__(self, profile):
        self.profile = profile
        self.index = EvidenceIndex(profile.facts)
        self.uses = Counter()

    def ordered(self, lines):
        scores = Counter()
        for line, _ in lines:
            scores.update(self.index.retrieve(line))
        return sorted(self.profile.facts, key=lambda k: -scores[k])

    def choose(self, line, cited, match):
        # Among eligible citations prefer the closest one. If they are all
        # irrelevant, try retrieval, including aliases missed by token search.
        keys = self.ordered([(line, True)])
        for key in sorted(keys, key=lambda k: k not in cited):
            fact = self.profile.facts[key]
            if match and self.uses[fact] >= 2:
                continue
            if passage(fact, self.profile.origins.get(key, ""), line):
                if match:
                    self.uses[fact] += 1
                return [key]
        return []
