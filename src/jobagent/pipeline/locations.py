import re
from typing import Literal

from jobagent.pipeline.titles import words


LocationStatus = Literal["bay_area", "us_remote", "uncertain", "outside"]

# Cities in the nine-county Bay Area, grouped by county.
_BAY_CITIES = frozenset(
    (
        "alameda|albany|berkeley|dublin|emeryville|fremont|hayward|livermore|newark|oakland|"
        "piedmont|pleasanton|san leandro|union city|"
        "antioch|brentwood|clayton|concord|danville|el cerrito|hercules|lafayette|martinez|"
        "moraga|oakley|orinda|pinole|pittsburg|pleasant hill|richmond|san pablo|san ramon|walnut creek|"
        "belvedere|corte madera|fairfax|larkspur|mill valley|novato|ross|san anselmo|san rafael|"
        "sausalito|tiburon|"
        "american canyon|calistoga|napa|st helena|yountville|"
        "san francisco|"
        "atherton|belmont|brisbane|burlingame|colma|daly city|east palo alto|foster city|"
        "half moon bay|hillsborough|menlo park|millbrae|pacifica|portola valley|redwood city|"
        "san bruno|san carlos|san mateo|south san francisco|woodside|"
        "campbell|cupertino|gilroy|los altos|los altos hills|los gatos|milpitas|monte sereno|"
        "morgan hill|mountain view|palo alto|san jose|santa clara|saratoga|sunnyvale|"
        "benicia|dixon|fairfield|rio vista|suisun city|vacaville|vallejo|"
        "cloverdale|cotati|healdsburg|petaluma|rohnert park|santa rosa|sebastopol|sonoma|windsor|"
        "castro valley|san lorenzo|stanford|sf"
    ).split("|"),
)
_BAY_LABELS = frozenset({
    "bay area", "sf bay area", "s f bay area", "greater san francisco bay area",
    "san francisco bay area", "silicon valley", "east bay", "south bay",
    "alameda county", "contra costa county", "marin county", "napa county",
    "san francisco county", "san mateo county", "santa clara county", "solano county", "sonoma county",
})
_AMBIGUOUS_CITIES = frozenset({"brisbane", "dublin", "fairfield", "richmond", "windsor"})
_LOCAL_LABELS = (_BAY_CITIES - _AMBIGUOUS_CITIES) | _BAY_LABELS
_CITY_OR_REGION = "|".join(sorted(_BAY_CITIES | _BAY_LABELS, key=lambda value: (-len(value), value)))
_CALIFORNIA_PLACE = re.compile(rf"\b(?:{_CITY_OR_REGION}) (?:ca|california)\b")
_BAY_METRO = re.compile(r"\b(?:san francisco|sf|s f) bay area\b")
_CITY_WITH_US = re.compile(r" (?:us|u s|usa|u s a|united states)(?: of america)?$")
_REGION_OPTIONS = re.compile(r"\s*[;|/]\s*|(?<![,\s])\s+or\s+", re.IGNORECASE)
_REMOTE = re.compile(r"\bremote(?:ly)?\b", re.IGNORECASE)
_NO_REMOTE = re.compile(r"\b(?:no|not) (?:fully )?remote\b|\bremote work is not (?:available|offered)\b", re.IGNORECASE)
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
    "united states canada", "canada united states",
}) | _AMBIGUOUS_CITIES
_GENERIC_REMOTE = frozenset({"remote", "remote friendly", "remote friendly travel required"})
_US_COUNTRY_LABELS = frozenset({"us", "u s", "usa", "u s a", "united states", "united states of america"})
_POSTING_REMOTE = re.compile(
    r"(?im)^\s*(?:#li-remote\b|(?:this (?:job|role|position) is|workplace type:\s*)"
    r"\s*(?:a |fully |100% )*remote\b)[^\n]{0,160}",
)


def classify_location(location: str | None, description: str) -> LocationStatus:
    options = [part.strip() for part in _REGION_OPTIONS.split(location or "") if part.strip()]
    if any(_bay_area(part) for part in options):
        return "bay_area"

    remote_options = [part for part in options if _REMOTE.search(part) and not _NO_REMOTE.search(part)]
    if any(_us_location(part) for part in remote_options):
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
    if remote_text and not _NO_REMOTE.search(remote_text.group()):
        evidence = remote_text.group()
        if _US_IN_BODY.search(evidence) or (has_us_scope and not _FOREIGN.search(evidence)):
            return "us_remote"
        if not options:
            return "outside" if _FOREIGN.search(evidence) else "uncertain"

    if not options or any(words(part) in _BROAD_LABELS for part in options):
        return "uncertain"
    return "outside"


def _us_location(part: str) -> bool:
    if _US.search(part):
        return True
    state = _US_STATE.search(part)
    return state is not None and (state.group(1) != "CA" or not _FOREIGN.search(part))


def _bay_area(part: str) -> bool:
    normalized = words(part)
    if _CALIFORNIA_PLACE.search(normalized) or _BAY_METRO.search(normalized):
        return True
    bare = re.sub(r"\b(?:greater|hybrid|onsite|on site|in office|remote)\b", " ", normalized)
    bare = " ".join(bare.split())
    bare = _CITY_WITH_US.sub("", bare)
    return bare in _LOCAL_LABELS
