"""Local employer exclusions. Only an actual posting excerpt may leave the matcher."""
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import re
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from jobagent.pipeline.normalize import display_label
from jobagent.pipeline.titles import words


_Text = Annotated[str, Field(pattern=r"[^\W_]")]


class _Group(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: _Text
    names: list[_Text]
    contains: list[_Text]
    exceptions: list[_Text] = Field(default_factory=list, alias="except")
    phrases: list[_Text | Annotated[list[_Text], Field(min_length=1)]]
    decisive: list[_Text] = Field(default_factory=list)


class _File(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    groups: list[_Group]


_SUFFIX = re.compile(r"(?: (?:inc|llc|ltd|corp|corporation|company|co|lp|plc))+$")
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")
_SKIP = re.compile(
    r"\b(?:equal (?:employment )?opportunit\w*|eeo|veterans?|military (?:status|spouses?)|"
    r"(?:non[- ]?)?discriminat\w*|drug[ -](?:tests?|testing|screens?|screening)|(?:smoke|tobacco)[ -]free|"
    r"(?:health|insurance) (?:insurance )?surcharges?|benefits?)\b", re.I,
)


def _name(normalized):
    return _SUFFIX.sub("", normalized.removeprefix("the "))


def _pattern(phrase):
    aliases = phrase if isinstance(phrase, list) else [phrase]
    alternatives = []
    for alias in aliases:
        literal = r"\s+".join(map(re.escape, alias.split()))
        alternatives.append(literal if alias != alias.lower() else f"(?i:{literal})")
    # Cheap literal search on a miss. Only candidate phrases need boundary and case checks.
    keys = tuple(max(alias.lower().split(), key=len) for alias in aliases)
    return keys, re.compile(r"(?<!\w)(?:" + "|".join(alternatives) + r")(?!\w)")


@dataclass(frozen=True)
class Match:
    excluded: bool = False
    mention: str = ""


_CLEAR, _BLOCK = Match(), Match(True)


class Exclusions:
    def __init__(self, groups):
        self.names = {_name(words(n)) for g in groups for n in g.names}
        self.exceptions = {_name(words(n)) for g in groups for n in g.exceptions}
        self.contains = tuple(f" {words(n)} " for g in groups for n in g.contains)
        self.patterns = [(index, decisive, *_pattern(phrase)) for index, g in enumerate(groups)
                         for decisive, phrases in ((True, g.decisive), (False, g.phrases)) for phrase in phrases]
        self.by_key = {}
        for i, (_, _, keys, _) in enumerate(self.patterns):
            for key in keys:
                self.by_key.setdefault(key, []).append(i)

    def check(self, company, title="", text=""):
        if self is EMPTY:
            return _CLEAR
        full = words(display_label(company) or "")
        name = _name(full)
        if name in self.exceptions:
            return _CLEAR
        if name in self.names or any(part in f" {full} " for part in self.contains):
            return _BLOCK
        if not self.patterns or not (title or text):
            return _CLEAR
        body = title + "\n" + text
        lower = body.lower()
        # Look up each literal once, then keep the file order for overlapping mentions.
        indices = {i for key, ids in self.by_key.items() if key in lower for i in ids}
        if not indices:
            return _CLEAR
        candidates = [self.patterns[i] for i in sorted(indices)]
        hits = {}
        first = ""
        for sentence in _SENTENCE.split(body):
            lower = sentence.lower()
            # Unicode case-insensitive regexes can match where lower() differs, e.g. kit and KİT.
            plain = sentence.lstrip(" •▪●◦–—").isascii()
            for group, decisive, keys, pattern in candidates:
                if plain:
                    for key in keys:
                        if not key.isascii() or key in lower:
                            break
                    else:
                        continue
                if not (match := pattern.search(sentence)):
                    continue
                if _SKIP.search(sentence):
                    break
                if decisive:
                    return _BLOCK
                first = first or match[0]
                previous, count = hits.get(group, (pattern, 0))
                count += sum(1 for _ in pattern.finditer(sentence))
                if previous != pattern or count >= 3:
                    return _BLOCK
                hits[group] = pattern, count
        return Match(mention=first)


EMPTY = Exclusions([])


@lru_cache(maxsize=1)
def _compile(raw):
    groups = _File.model_validate_json(raw).groups
    return Exclusions(groups) if groups else EMPTY


def load(db_path: Path) -> Exclusions:
    path = db_path.with_name("excluded_employers.json")
    try:
        return _compile(path.read_bytes())
    except FileNotFoundError:
        _compile.cache_clear()
        return EMPTY
    except ValidationError as exc:
        issue = exc.errors(include_input=False)[0]
        index = next((key for key in issue["loc"] if isinstance(key, int)), None)
        where = f" in group {index + 1}" if index is not None else ""
        raise ValueError(f"Invalid excluded_employers.json{where}. Check the file format in docs/setup.md.") from None
    except OSError:
        raise ValueError("Cannot read excluded_employers.json. Check the file permissions.") from None
