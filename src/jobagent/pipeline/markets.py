"""Resolve US listing locations against the configured states and metropolitan areas."""
import csv
from collections import defaultdict
from functools import cache, lru_cache
from pathlib import Path
import re

from jobagent.pipeline.titles import words

# Public search centers. The exact local market test uses place and county membership.
SEARCH_LOCATIONS = {
    "denver": "Denver, CO", "boulder": "Boulder, CO", "central_nj": "Princeton, NJ",
    "south_jersey": "Camden, NJ", "fort_collins": "Fort Collins, CO", "colorado_springs": "Colorado Springs, CO",
    "nyc": "New York, NY", "twin_cities": "Minneapolis, MN",
    "seattle": "Seattle, WA", "boston": "Boston, MA", "chicago": "Chicago, IL",
    "nova": "Arlington, VA", "dc": "Washington, DC", "austin": "Austin, TX",
    "dallas": "Dallas, TX", "houston": "Houston, TX", "raleigh": "Raleigh, NC",
    "atlanta": "Atlanta, GA", "los_angeles": "Los Angeles, CA", "orange_county": "Irvine, CA",
    "san_diego": "San Diego, CA", "sf_bay": "San Francisco, CA",
}
_STATE_NAMES = dict(line.split(":", 1) for line in (
    "AL:alabama|AK:alaska|AZ:arizona|AR:arkansas|CA:california|CO:colorado|CT:connecticut|"
    "DE:delaware|DC:district of columbia|FL:florida|GA:georgia|HI:hawaii|ID:idaho|IL:illinois|"
    "IN:indiana|IA:iowa|KS:kansas|KY:kentucky|LA:louisiana|ME:maine|MD:maryland|MA:massachusetts|"
    "MI:michigan|MN:minnesota|MS:mississippi|MO:missouri|MT:montana|NE:nebraska|NV:nevada|"
    "NH:new hampshire|NJ:new jersey|NM:new mexico|NY:new york|NC:north carolina|ND:north dakota|"
    "OH:ohio|OK:oklahoma|OR:oregon|PA:pennsylvania|RI:rhode island|SC:south carolina|SD:south dakota|"
    "TN:tennessee|TX:texas|UT:utah|VT:vermont|VA:virginia|WA:washington|WV:west virginia|"
    "WI:wisconsin|WY:wyoming"
).split("|"))
_STATES = {v: k for k, v in _STATE_NAMES.items()} | {k.lower(): k for k in _STATE_NAMES}
_STATE = "|".join(sorted(_STATES, key=len, reverse=True))
_SUFFIX = re.compile(rf"(?:^| )({_STATE})$")
_PREFIX = re.compile(rf"^({_STATE}) (.+)$")
_MODE = re.compile(r"\b(?:hybrid|on site|onsite|in office|office based|fully remote|remote|united states(?: of america)?|u s a|u s|usa|us)\b")
_ALIAS_GROUPS = {
    "central_nj": ("NJ", ("central nj", "central new jersey", "princeton", "trenton")),
    "south_jersey": ("NJ", ("south jersey", "southern new jersey")),
    "denver": ("CO", ("denver", "denver tech center")), "boulder": ("CO", ("boulder",)),
    "fort_collins": ("CO", ("fort collins",)), "colorado_springs": ("CO", ("colorado springs",)),
    "nyc": ("NY", ("nyc", "new york city", "new york metropolitan area", "new york metro", "manhattan", "brooklyn", "the bronx", "bronx", "queens", "staten island")),
    "twin_cities": ("MN", ("minneapolis", "twin cities", "st paul", "saint paul", "minneapolis st paul", "minneapolis saint paul")),
    "seattle": ("WA", ("seattle", "seattle tacoma bellevue", "puget sound")),
    "boston": ("MA", ("boston", "boston cambridge")),
    "chicago": ("IL", ("chicago", "chicagoland")),
    "nova": ("VA", ("northern virginia", "nova", "tysons corner")),
    "dc": ("DC", ("dc", "d c", "washington dc", "washington d c", "district of columbia", "washington metropolitan area")),
    "austin": ("TX", ("austin",)), "dallas": ("TX", ("dallas", "dfw", "dallas fort worth", "fort worth")),
    "houston": ("TX", ("houston",)), "raleigh": ("NC", ("raleigh", "raleigh durham", "research triangle", "research triangle park")),
    "atlanta": ("GA", ("atlanta",)), "los_angeles": ("CA", ("los angeles", "los angeles county")),
    "orange_county": ("CA", ("orange county",)), "san_diego": ("CA", ("san diego", "la jolla")),
    "sf_bay": ("CA", ("san francisco", "san francisco bay area", "sf", "s f", "sf bay area", "bay area",
                       "silicon valley", "san jose", "south san francisco")),
}
_ALIASES = {alias: (state, market) for market, (state, aliases) in _ALIAS_GROUPS.items() for alias in aliases}
_ALIASES.update({"north jersey": ("NJ", "nyc"), "northern new jersey": ("NJ", "nyc")})
_FOREIGN_COUNTRY = re.compile(r"\b(?:canada|united kingdom|uk|england|australia|mexico|india|ireland|germany|france|colombia)\b")
_REGION = re.compile(r"\b(?:greater|metropolitan statistical area|metropolitan area|metro area|metro|metropolitan|area)\b")
_SITE = re.compile(r"(?:;|\||/|\n|\s+or\s+)", re.I)


@cache
def _places():
    places = defaultdict(list)
    with Path(__file__).with_name("market_places.csv").open(encoding="utf-8", newline="") as file:
        for row in csv.DictReader(file):
            places[row["place"]].append((row["state"], frozenset(row["markets"].split()), row["unique_us"] == "1"))
    return places


def _labels(value: str):
    for part in _SITE.split(value):
        # Some boards put multiple city/state pairs in a single comma-separated field.
        chunks = [c.strip() for c in part.split(",")]
        if len(chunks) >= 3:
            for city, state in zip(chunks, chunks[1:]):
                if words(state) in _STATES and not _FOREIGN_COUNTRY.search(words(part)):
                    yield f"{city}, {state}"
        yield part


def state_only(location: str) -> str | None:
    label = " ".join(_MODE.sub(" ", words(location)).split())
    return _STATES.get(label) or ({"new york state": "NY", "state of new york": "NY"}.get(label))


@lru_cache(maxsize=4096)
def market_membership(location: str) -> frozenset[str]:
    matches = set()
    for part in _labels(location):
        label = " ".join(_MODE.sub(" ", words(part)).split())
        if not label or _FOREIGN_COUNTRY.search(label):
            continue
        label = re.sub(r" \d{5}(?: \d{4})?$", "", label)
        if label in ("new york state", "state of new york"):
            matches.add("NY")
            continue
        state_match = _SUFFIX.search(label)
        state = _STATES[state_match[1]] if state_match else None
        name = label[:state_match.start()].strip() if state_match else label
        if not state and (prefix := _PREFIX.fullmatch(label)):
            # New York City and similar proper names can start with a state name.
            leading = [words(c) for c in part.split(",") if _MODE.sub("", words(c)).strip()]
            if label not in _ALIASES and leading and leading[0] in _STATES:
                state, name = _STATES[prefix[1]], prefix[2]
        if state:
            matches.add(state)
        if not name and state == "DC":
            matches.add("dc")
        if state == "DC" and name in ("washington", "washington d c"):
            matches.add("dc")
        if label == "new york":
            # A bare state label offers insufficient evidence of a metro location.
            matches.add("NY")
        if state == "CA" and name in {"la", "oc", "sd"}:
            matches.add({"la": "los_angeles", "oc": "orange_county", "sd": "san_diego"}[name])
        if ("metro" in label or "greater" in label) and re.search(r"\bnew york\b", label) and state in (None, "NY", "NJ"):
            matches.add("nyc")
        alias = _ALIASES.get(label) or _ALIASES.get(name) or _ALIASES.get(_REGION.sub(" ", name).strip())
        # Preserve names such as 'SF Bay Area' when removing the metro suffix.
        if not alias:
            alias = _ALIASES.get(" ".join(re.sub(r"^greater | (?:metropolitan area|metro area|metro|area)$", "", name).split()))
        if alias and (not state or state == alias[0]) and not (name == "orange county" and state is None):
            matches.add(alias[1])
            matches.add(alias[0])
        for st, markets, unique in _places().get(name, ()):
            if state == st or (not state and unique):
                matches.update(markets)
                matches.add(st)
    return frozenset(matches)


_WORKSITE = re.compile(
    r"(?im)^\s*(?:(?:job |work |office )?location\s*:\s*|"
    r"(?:this (?:role|position|job) is|you (?:will|would) be) (?:hybrid and |onsite and )?(?:based|located) in\s+)"
    r"([^\n.!?]{2,140})"
)


def worksite_options(location: str, description: str) -> str:
    """Use an explicit workplace statement to resolve a missing or state-only listing label."""
    parts = [v.strip() for v in _SITE.split(location) if v.strip()]
    states = {state_only(v) for v in parts} - {None}
    if any(not state_only(v) and words(v) not in {"us", "usa", "united states", "various", "multiple locations", "north america"}
           for v in parts):
        return location
    offices = []
    for match in _WORKSITE.finditer(description):
        site = re.split(r"\s+(?:with|and requires|and reports|where|office\b)|\s+[-–—]\s+", match[1], maxsplit=1, flags=re.I)[0].strip()
        area = market_membership(site)
        if any(not key.isupper() for key in area) and (not states or states & area):
            offices.append(site)
    return "; ".join(dict.fromkeys([*parts, *offices]))
