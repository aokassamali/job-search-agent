from collections import defaultdict
import csv
from functools import cache
from math import asin, cos, radians, sin, sqrt
from pathlib import Path
import re
from typing import Literal

from jobagent.pipeline.markets import market_membership, state_only, worksite_options
from jobagent.pipeline.titles import words
from jobagent.pipeline.us_locations import resolve_us


LocationStatus = Literal["within_radius", "target_market", "us_office", "us_remote", "uncertain", "outside"]
FREMONT_CENTER = (37.516292, -121.911891)

_ALIASES = {"sf": "san francisco", "s f": "san francisco"}
_CITY_WITH_US = re.compile(r" (?:us|u s|usa|u s a|united states)(?: of america)?$")
_REGION_OPTIONS = re.compile(r"\s*[;|/]\s*|(?<![,\s])\s+or\s+", re.IGNORECASE)
_REMOTE = re.compile(r"\bremote(?:ly)?\b", re.IGNORECASE)
_NO_REMOTE = re.compile(r"\b(?:no|not) (?:fully )?remote\b|\bremote work is not (?:available|offered)\b", re.IGNORECASE)
_EXCLUDES_CALIFORNIA = re.compile(
    r"\b(?:excluding|except(?: in)?|not (?:available|eligible|hiring) in)\s+(?:the state of\s+)?california\b",
    re.IGNORECASE,
)
_US = re.compile(r"\b(?:united states(?: of america)?|u\.? ?s\.?(?: ?a\.?)?)\b", re.IGNORECASE)
_US_IN_BODY = re.compile(r"\b(?:[Uu]nited [Ss]tates|U\.?S\.?(?:A\.?)?)\b")
_US_STATE = re.compile(
    r",\s*(AL|AK|AZ|AR|CA|CO|CT|DE|DC|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|"
    r"MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|"
    r"VA|WA|WV|WI|WY)(?![a-zA-Z])",
)
_FOREIGN = re.compile(
    r"\b(?:canada|ontario|quebec|british columbia|toronto|vancouver|united kingdom|uk|"
    r"europe|emea|eu|apac|asia pacific|latam|latin america|australia|new zealand|india|"
    r"germany|spain|ireland|france|japan|singapore|brazil|mexico|london|berlin|tokyo|"
    r"sydney|dublin|stockholm|paris|amsterdam)\b",
    re.IGNORECASE,
)
_BROAD_LABELS = frozenset({
    "", "various", "various locations", "multiple locations", "location flexible",
    "global", "worldwide", "americas", "north america", "california", "ca",
    "us", "u s", "usa", "u s a", "united states", "united states of america",
    "united states canada", "canada united states", "bay area", "san francisco bay area",
    "sf bay area", "s f bay area", "silicon valley", "east bay", "south bay",
})
_GENERIC_REMOTE = frozenset({"remote", "remote friendly", "remote friendly travel required"})
_US_COUNTRY_LABELS = frozenset({"us", "u s", "usa", "u s a", "united states", "united states of america"})
_POSTING_REMOTE = re.compile(
    r"(?im)^\s*(?:#li-remote\b|(?:this (?:job|role|position) is|workplace type:\s*)"
    r"\s*(?:a |fully |100% )*remote\b)[^\n]{0,160}",
)


def classify_location(location: str | None, description: str, radius_miles: float = 50,
                      markets: tuple[str, ...] = (), *, scope="markets") -> LocationStatus:
    if scope == "us":
        return resolve_us(location, description).status
    if markets:
        location = worksite_options(location or "", description)
    options = [part.strip() for part in _REGION_OPTIONS.split(location or "") if part.strip()]
    proximity = []
    if markets:
        for part in options:
            if (not _REMOTE.search(part) or _NO_REMOTE.search(part)) and set(markets) & market_membership(part):
                return "target_market"
    else:
        proximity = [_california_proximity(part, radius_miles) for part in options]
        if "within_radius" in proximity:
            return "within_radius"
    if any(_EXCLUDES_CALIFORNIA.search(value) for value in (location or "", description)):
        return "outside"

    remote_options = [part for part in options if _REMOTE.search(part) and not _NO_REMOTE.search(part)]
    # A remote option must include the supported work region.
    restriction = re.findall(
        r"\b(?:must (?:reside|live|be (?:based|located)) in|remote (?:only )?(?:within|in) the state of)\s+([^.;\n]{2,100})",
        description, flags=re.I,
    )
    for statement in restriction:
        states = [state_only(v.strip(" .")) for v in re.split(r",|/|\bor\b|\band\b", statement, flags=re.I)]
        if states and all(states) and "CA" not in states:
            return "outside"
    state_scopes = [state_only(re.sub(r"\bonly\b", "", part, flags=re.I)) for part in remote_options]
    remote_options = [part for part, state in zip(remote_options, state_scopes) if state in (None, "CA")]
    if any(state_scopes) and not remote_options:
        return "outside"
    if any(_us_location(part) and (not _FOREIGN.search(part) or _US_STATE.search(part)
           and not re.search(r"\bcanada\b", part, re.I)) for part in remote_options):
        return "us_remote"

    has_us_scope = any(_us_location(part) for part in options)
    if remote_options:
        unspecified_remote = [part for part in remote_options if not _FOREIGN.search(part)]
        if has_us_scope and unspecified_remote:
            return "us_remote"
        if not unspecified_remote:
            return "uncertain" if any(words(part) in _US_COUNTRY_LABELS for part in options) else "outside"
        generic_remote = all(words(part) in _GENERIC_REMOTE for part in unspecified_remote)
        if generic_remote and any(_FOREIGN.search(part) for part in options):
            return "outside"
        return "uncertain"

    remote_text = _POSTING_REMOTE.search(description)
    explicit_office = any(re.search(r"\b(?:on[ -]?site|hybrid|in.office)\b", part, re.I) for part in options)
    if remote_text and not explicit_office and not _NO_REMOTE.search(remote_text.group()):
        evidence = remote_text.group()
        if not _FOREIGN.search(evidence) and (_US_IN_BODY.search(evidence) or has_us_scope):
            return "us_remote"
        if not options:
            return "outside" if _FOREIGN.search(evidence) else "uncertain"

    if not options or "uncertain" in proximity:
        return "uncertain"
    return "outside"


def _us_location(part: str) -> bool:
    if _US.search(part):
        return True
    state = _US_STATE.search(part)
    return state is not None and (state.group(1) != "CA" or not _FOREIGN.search(part))


@cache
def _california_places():
    places = defaultdict(list)
    with Path(__file__).with_name("california_places.csv").open(encoding="utf-8", newline="") as file:
        for row in csv.DictReader(file):
            latitude = float(row["latitude"])
            longitude = float(row["longitude"])
            places[row["place"]].append((latitude, longitude, row["unique_us"] == "1"))
    for alias, place in _ALIASES.items():
        places[alias] = places[place]
    names = "|".join(re.escape(name) for name in sorted(places, key=lambda name: (-len(name), name)))
    return places, re.compile(rf"\b({names}) (?:ca|california)\b")


def _california_proximity(part: str, radius_miles: float) -> LocationStatus:
    places, qualified = _california_places()
    label = words(part)
    localities = qualified.findall(label)
    if localities:
        for locality in localities:
            if all(_distance_miles(lat, lon) <= radius_miles for lat, lon, _ in places[locality]):
                return "within_radius"
        return "outside"

    bare = re.sub(r"\b(?:greater|hybrid|onsite|on site|in office|remote)\b", " ", label)
    bare = _CITY_WITH_US.sub("", " ".join(bare.split()))
    if bare in places:
        points = places[bare]
        if not all(unique or bare in _ALIASES for _, _, unique in points):
            return "uncertain"
        if all(_distance_miles(lat, lon) <= radius_miles for lat, lon, _ in points):
            return "within_radius"
    return "uncertain" if bare in _BROAD_LABELS else "outside"


def _distance_miles(latitude: float, longitude: float) -> float:
    center_lat, center_lon = map(radians, FREMONT_CENTER)
    latitude, longitude = map(radians, (latitude, longitude))
    a = sin((latitude - center_lat) / 2) ** 2
    a += cos(center_lat) * cos(latitude) * sin((longitude - center_lon) / 2) ** 2
    return 2 * 3958.76 * asin(sqrt(min(a, 1)))


def location_identity(location: str | None) -> frozenset[str]:
    """Conservative equivalents for comparing two sources' descriptions of the same role."""
    places, _ = _california_places()
    labels = set()
    for part in _REGION_OPTIONS.split(location or ""):
        label = words(part)
        label = re.sub(r"\b(?:united states(?: of america)?|u s a|u s|usa)\b", "us", label)
        label = re.sub(r"\bcalifornia\b", "ca", label)
        label = " ".join(re.sub(r"\b(?:hybrid|onsite|on site)\b", " ", label).split())
        if label in {"remote us", "us remote"}:
            label = "remote us"
        elif label.endswith(" us"):
            label = label.removesuffix(" us")
        if label in places and all(unique for _, _, unique in places[label]):
            label += " ca"
        if label:
            labels.add(label)
    if labels == {"us", "remote"}:
        return frozenset({"remote us"})
    return frozenset(labels)
