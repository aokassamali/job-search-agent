"""Nationwide workplace evidence. Office and remote options have different eligibility rules."""
from dataclasses import dataclass
from functools import lru_cache
import re

from jobagent.pipeline.markets import _STATE_NAMES, market_membership
from jobagent.pipeline.titles import words


# Supplement the offline metro lookup for labels without a state.
_CITIES = {city: state for state, group in {
    "AL": "birmingham|huntsville", "AK": "anchorage", "AZ": "phoenix|tucson|scottsdale|tempe|mesa|maricopa county",
    "AR": "little rock|bentonville", "CA": "oakland|sacramento|fresno|irvine|palo alto|berkeley|san francisco|"
    "san diego|san jose|los angeles|long beach|santa clara|san mateo|sunnyvale|san bernardino|santa monica|"
    "anaheim|san clemente|silicon valley|alameda county|santa clara county|orange county|los angeles county|san diego county",
    "CO": "denver|boulder|colorado springs", "CT": "hartford|new haven|stamford", "DE": "wilmington",
    "DC": "washington dc|washington d c", "FL": "orlando|tampa|miami|jacksonville|fort lauderdale|st petersburg|miami dade county|broward county",
    "GA": "atlanta|savannah", "HI": "honolulu", "ID": "boise", "IL": "chicago|cook county",
    "IN": "indianapolis", "IA": "des moines", "KS": "wichita", "KY": "louisville|lexington",
    "LA": "new orleans|baton rouge", "ME": "portland maine", "MD": "baltimore|bethesda",
    "MA": "boston|cambridge|worcester", "MI": "detroit|ann arbor|grand rapids",
    "MN": "minneapolis|st paul|saint paul", "MO": "st louis|saint louis|kansas city",
    "MT": "billings|bozeman", "NE": "omaha|lincoln", "NV": "las vegas|reno|clark county",
    "NJ": "newark|jersey city|hoboken|princeton", "NM": "albuquerque|santa fe",
    "NY": "new york|nyc|new york city|buffalo|albany|rochester|manhattan|queens|brooklyn|bronx|the bronx|"
    "staten island|long island|westchester county",
    "NC": "charlotte|raleigh|durham|greensboro|research triangle park", "ND": "fargo",
    "OH": "columbus|cincinnati|cleveland|dayton", "OK": "oklahoma city|tulsa",
    "OR": "portland|eugene", "PA": "philadelphia|pittsburgh|harrisburg", "RI": "providence",
    "SC": "charleston|greenville", "SD": "sioux falls", "TN": "nashville|memphis|knoxville|chattanooga",
    "TX": "austin|dallas|houston|fort worth|san antonio|el paso|plano", "UT": "salt lake city|provo",
    "VA": "richmond|arlington|reston|virginia beach", "WA": "seattle|spokane|tacoma|king county|bellevue|redmond",
    "WI": "madison|milwaukee",
}.items() for city in group.split("|")}
_STATES = {v: k for k, v in _STATE_NAMES.items()} | {s.lower(): s for s in _STATE_NAMES}
_STATES.update({
    "ala": "AL", "ariz": "AZ", "ark": "AR", "calif": "CA", "cal": "CA", "colo": "CO", "conn": "CT",
    "del": "DE", "fla": "FL", "ill": "IL", "ind": "IN", "kan": "KS", "kans": "KS", "mass": "MA",
    "mich": "MI", "minn": "MN", "miss": "MS", "mont": "MT", "neb": "NE", "nebr": "NE", "nev": "NV",
    "okla": "OK", "ore": "OR", "oreg": "OR", "penn": "PA", "tenn": "TN", "tex": "TX", "wash": "WA",
    "wis": "WI", "wisc": "WI", "w va": "WV", "wyo": "WY", "n mex": "NM", "n dak": "ND", "s dak": "SD",
})
_US = re.compile(r"\b(?:united states(?: of america)?|u\.? ?s\.?(?: ?a\.?)?)\b", re.I)
_FOREIGN = re.compile(
    r"\b(?:canada|ontario|quebec|british columbia|alberta|toronto|vancouver|montreal|calgary|ottawa|"
    r"united kingdom|uk|u k|england|scotland|london|"
    r"europe|emea|eu|apac|asia pacific|latam|latin america|australia|new zealand|india|"
    r"germany|spain|ireland|france|japan|singapore|brazil|(?<!new )mexico|colombia|argentina|"
    r"portugal|netherlands|sweden|switzerland|poland|china|pakistan|philippines|israel|italy|belgium|"
    r"austria|denmark|norway|finland|estonia|latvia|lithuania|ukraine|romania|greece|hungary|czechia|"
    r"uae|united arab emirates|turkey|saudi arabia|qatar|indonesia|malaysia|thailand|vietnam|korea|taiwan|"
    r"peru|chile|costa rica|ecuador|south africa|nigeria|kenya|egypt|hong kong|new south wales|"
    r"melbourne|brisbane|auckland|edmonton|munich|warsaw|madrid|lisbon|barcelona|zurich|seoul|"
    r"berlin|tokyo|sydney|dublin|stockholm|paris|amsterdam|tbilisi|chennai|bangalore|bengaluru|"
    r"hyderabad|pune|mumbai|noida|delhi|gurugram|ahmedabad|kolkata|tel aviv|dubai|manila|"
    r"south georgia|south sandwich islands|virgin islands|"
    r"foreign country|time zone restricted outside pacific time)\b", re.I,
)
_SPLIT = re.compile(r"\s*[;|/\n]\s*|\s+(?:or|and|Or|And|&)\s+")
_REMOTE = re.compile(r"\bremote(?:ly)?\b", re.I)
_OFFICE = re.compile(r"\b(hybrid|on[ -]?site|in[ -]office)\b", re.I)
_MODE = re.compile(r"\b(?:hybrid|on[ -]?site|in[ -]office|fully remote|remote(?:ly)?(?:[ -]friendly)?|"
                   r"office(?: based)?|only|greater|metro(?:politan)?(?: area)?|state of)\b", re.I)
_GENERIC = {"", "various", "multiple locations", "multiple states", "all", "anywhere", "nationwide", "all locations"}
_BUILDING = re.compile(r"\b(?:hq|headquarters|office|area)\b|\(\d", re.I)
_CITY = re.compile(r"\b(?:" + "|".join(sorted(_CITIES, key=len, reverse=True)) + r")\b")


@dataclass(frozen=True)
class Site:
    state: str = ""
    city: str = ""

    @property
    def city_name(self):
        return "New York City" if self.city == "nyc" else self.city.title()


@dataclass(frozen=True)
class Workplace:
    status: str
    label: str
    mode: str | None = None
    sites: tuple[Site, ...] = ()
    remote_city: str = ""
    nationwide_remote: bool = False


def _clean(value):
    return re.sub(r"\b([A-Za-z])\.\s*([A-Za-z])\.", r"\1\2", value).strip(" ,.-()")


def state_code(value):
    return _STATES.get(words(_clean(value)))


def foreign(value):
    return not _US.search(value) and bool(_FOREIGN.search(words(value)))


@lru_cache(maxsize=4096)
def us_site(value: str) -> Site | None:
    """Parse a single office or pay region. Foreign names take precedence over ambiguous codes."""
    if foreign(value):
        return None
    country = bool(_US.search(value))
    part = _clean(_US.sub("", _MODE.sub("", value)))
    part = re.sub(r"\b\d{5}(?:-\d{4})?\b", "", part).strip(" ,.-()")
    if match := re.fullmatch(r"([A-Z]{2})(?:\s*-\s*|\s+)(.+)", part):
        if match[1] in _STATE_NAMES:
            part = f"{match[2]}, {match[1]}"
    name = words(part)
    if name in _GENERIC:
        return Site() if country else None
    if code := state_code(re.sub(r" state$", "", part, flags=re.I)):
        return Site(code)
    pieces = [v.strip() for v in part.split(",") if v.strip()]
    if len(pieces) > 1:
        if state := state_code(pieces[-1]):
            city = words(pieces[0])
            return Site(state, "" if state_code(city) == state and state != "NY" else city)
        if state := state_code(pieces[0]):
            return Site(state, words(pieces[1]))
        for piece in pieces:
            if words(piece) in _CITIES:
                return Site(_CITIES[words(piece)], words(piece))
        if words(pieces[-1]).endswith(" county"):
            return Site("", words(pieces[0]))
    if name in _CITIES:
        return Site(_CITIES[name], name)
    if _BUILDING.search(value) and (city := _CITY.search(name)):
        return Site(_CITIES[city[0]], city[0])
    # City followed by a state without punctuation. Don't read the "in" in
    # a sentence or the "Co." in an employer's name as a postal abbreviation.
    tokens = part.split()
    for width in (2, 1):
        if len(tokens) > width:
            tail = " ".join(tokens[-width:])
            if (len(tail) > 2 or tail.isupper()) and (code := state_code(tail)):
                return Site(code, words(" ".join(tokens[:-width])))
    if not re.search(r"\b(?:co|in|or|me|hi|ok)$", name):
        states = [s for s in market_membership(part) if s.isupper()]
        if len(states) == 1:
            return Site(states[0], name)
    if country:
        return Site("", name)
    return None


def _boundary(current, piece):
    """Detect a completed site before another comma-separated option."""
    if piece[0].isdigit() or _MODE.fullmatch(piece):
        return False
    last = _clean(_MODE.sub("", current[-1]))
    next_place = _clean(_MODE.sub("", piece))
    if _US.fullmatch(piece):
        return last.casefold() == "canada"
    # In "Chennai, TN (Hybrid)" the state-like code belongs to Chennai.
    # In "Chennai, TN, Boston, MA" the next city starts after TN.
    if last.upper() in {"UK", "BC", "ON"}:
        return True
    if _US.fullmatch(last):
        return len(current) > 1 and not _REMOTE.search(current[0])
    if (last.casefold(), state_code(next_place)) in {("washington", "DC"), ("new york", "NY")}:
        return False
    if state := state_code(last):
        if len(current) > 1:
            return True
        if state_code(next_place):
            return state_code(next_place) != state
    if foreign(last):
        if len(current) > 1 and not _REMOTE.search(current[0]) and not foreign(next_place):
            return True
        return words(next_place) in _CITIES and not state_code(next_place)
    return words(last) in _CITIES and words(next_place) in _CITIES and not (
        state_code(next_place) or words(next_place).endswith(" county"))


def _options(label):
    """Keep city, region, country and ZIP together in comma-separated lists."""
    # The country suffix here belongs to the island name, not a second workplace.
    label = re.sub(r"\bVirgin Islands,\s*U\.?S\b\.?", "Virgin Islands", label, flags=re.I)
    for part in _SPLIT.split(label):
        current = []
        for piece in (c.strip() for c in part.split(",") if c.strip()):
            if current and _boundary(current, piece):
                yield ", ".join(current)
                current = []
            current.append(piece)
        if current:
            yield ", ".join(current)


_CONDITIONAL = re.compile(r"\bif\b[^.;\n]*\bremote\b[^.;\n]*", re.I)
_FULLY_REMOTE = re.compile(
    r"\b(?<!not )(?:(?:fully|100%|entirely|exclusively)[ -]remote|remote[ -]only)\b"
    r"(?! (?:teams?|employees?|applicants?|company|workforce)\b)", re.I,
)


def arrangement(location, description):
    """Only workplace labels and explicit job arrangements indicate work mode."""
    if match := _OFFICE.search(location):
        return "hybrid" if match[1].lower() == "hybrid" else "onsite"
    if _REMOTE.search(location) and not re.search(r"\b(?:no|not) remote\b", location, re.I):
        return "remote"
    return _description_mode(_CONDITIONAL.sub("", description))


def _description_mode(description):
    if re.search(r"\bhybrid remote\b|\b(?:[1-4]|one|two|three|four) days?(?: (?:per|a) week)? in (?:the |our )?office\b",
                 description, re.I):
        return "hybrid"
    match = re.search(
        r"\b(hybrid|on[ -]?site|remote) (?:work(?:ing)? )?(?:role|schedule|position|arrangement|job|workplace)\b|"
        r"\b(?:position|role|work arrangement|work schedule|job) (?:is |will be )?(?:a |an |fully )?(hybrid|on[ -]?site|remote)\b|"
        r"\b(?:workplace type|work mode): (hybrid|on[ -]?site|remote)\b|(#li-remote)\b", description, re.I)
    if match:
        mode = next(value for value in match.groups() if value).lower()
        return "onsite" if mode.startswith("on") else mode.removeprefix("#li-")
    return "remote" if _FULLY_REMOTE.search(description) else None


_WORKPLACE = re.compile(
    r"\b(?:(?:office |work |job )?location\s*(?::|is )\s*|(?:role|position|job) (?:is|will be) in |"
    r"(?:(?:this |the )?(?:role|position|job|workplace|office) (?:is |will be )?|you (?:will|would) (?:be )?)"
    r"(?:hybrid and |on[ -]?site and )?(?:based in|based out of|located in|work in|work from) |"
    r"(?:(?<!to )work (?:on[ -]?site )?|on[ -]?site |hybrid (?:role |position )?)in |"
    r"^(?:based|located) in |(?:in|at|from) (?:our|the) (?=[^.;\n]{2,60} office\b))"
    r"(?:our |the )?([^\n;!?]{2,90})", re.I | re.M,
)
_AUTH = re.compile(
    r"\b(?:(?:authori[sz]ed|eligible|permitted|right|authorization|able) to work (?:legally |for any employer )?in (?:the )?US|"
    r"(?:valid )?US (?:work authorization|work permit|employment authorization)|"
    r"(?:authorized|eligible) for (?:employment|work) in (?:the )?US|"
    r"(?:work|employment) authorization (?:in|for) (?:the )?US)\b", re.I,
)
_EMPLOYMENT = re.compile(r"\bUS[ -](?:based )?(?:employees?|employment|employer|workers?|positions?|roles?|jobs?|applicants?|candidates?)\b|"
                         r"\b(?:employed|employment) in (?:the )?US\b", re.I)
_DOLLARS = re.compile(r"(?:\bUSD\b|US\s*\$|\bUS dollars|\$\s*\d)", re.I)
_US_PAY = re.compile(
    r"\b(?:USD|US (?i:dollars|(?:base )?(?:pay|salary|compensation)))\b|US\s*\$|"
    r"\b(?i:salary|pay|compensation)\b[^.\n]{0,70}\bUS\b"
)
_NATIONWIDE = re.compile(
    r"\b(?:remote(?:ly)?(?: role| position| job)?|open to (?:candidates|applicants))"
    r" (?:from |in |to |throughout |across |within |anywhere |all of |the |any |part of ){1,5}US\b|"
    r"\b(?:(?:anywhere (?:in|across|within)|must (?:reside|live) in) (?:the )?US|"
    r"all (?:50|fifty) states|US[ -]wide|remote \(US or Canada)\b", re.I,
)
_NATIONAL_OFFER = re.compile(r"\b(?:nationwide remote|(?:open|work|remote|remotely) nationwide)\b", re.I)
_RESTRICTION = re.compile(
    r"\b(?:(?:must|need to|required to) (?:reside|live|be (?:based|located)) (?:in|within)|"
    r"(?:open|available) (?:only )?to residents of|only able to hire employees who currently reside in|"
    r"remote(?: work)? (?:is )?(?:only (?:available |open )?|(?:available|open) only )"
    r"(?:in|from|within|to)|remote (?:in|from|within)(?= [^.;\n]+ only\b))\s+"
    r"(?:one of\s+)?(?:the |these )?(?:following\b\s*)?(?:(?:approved|eligible) )?(?:states?\b(?: of)?)?[:\s]*"
    r"([^.!?]+)", re.I,
)
_RADIUS = re.compile(r"^\d+[ -]miles?(?: radius)? (?:of|from) ", re.I)
_STATE_START = re.compile(r"^(?i:" + "|".join(_STATE_NAMES.values()) + r")\b|^[A-Z]{2}\b")
_EXCLUDES = re.compile(r"\b(?:excluding|except(?: in)?|not (?:available|eligible|hiring) in)\s+"
                       r"(?:the state of )?[^.;\n]{0,70}?\b(?:california|CA)\b", re.I)


def _worksites(text):
    for match in _WORKPLACE.finditer(text):
        site = re.split(r"\.\s|,? (?:with|where|and |for |office\b|and requires|and reports)| [–—-] ",
                        match[1], maxsplit=1, flags=re.I)[0].strip(" .")
        if site:
            yield site


def _residence(label, text):
    """Return True or False for an explicit residence rule, None for no restriction."""
    if _EXCLUDES.search(label) or _EXCLUDES.search(text):
        return False
    for match in _RESTRICTION.finditer(text):
        value = match[1]
        # State lists can run over many lines. Don't split the postal code OR.
        parts = re.split(r"[,/;\n•▪*]|\b(?:or|and|Or|And)\b", value)
        states = {code for part in parts if (name := _STATE_START.match(_clean(part)))
                  and (code := state_code(name[0]))}
        if not states and (site := us_site(_RADIUS.sub("", parts[0]))) and site.state:
            states.add(site.state)
        if "CA" in states:
            return True
        if states or _RADIUS.match(value) or foreign(value):
            return False
    return None


def _display(part, site, mode):
    place = _clean(_MODE.sub("", part))
    # Keep the city and state together even for ATS codes and regional aliases.
    if site.city and site.state:
        place = f"{site.city_name}, {site.state}"
    elif site.state:
        place = _STATE_NAMES[site.state].title()
    elif not site.city:
        place = "United States"
    if mode:
        prefix = {"hybrid": "Hybrid", "onsite": "On-site", "remote": "Remote"}[mode]
        return f"{prefix} · {place}" if place else prefix
    return place


@lru_cache(maxsize=4096)
def _label_parts(label):
    return tuple((p, us_site(p), arrangement(p, "")) for p in _options(label))


def resolve_us(location: str | None, description: str, saved_mode=None) -> Workplace:
    """Accept any US office. Check remote eligibility separately."""
    label = location or ""
    parts = list(_label_parts(label))
    known = [s for _, s, _ in parts if s]
    # A foreign label cannot be overridden by US pay or a US headquarters.
    if not known and any(foreign(p) for p, _, _ in parts):
        return Workplace("outside", label)

    # Normalize country names in prose without promoting the pronoun "us".
    text = description
    if "US" in text or "U.S" in text or "United" in text or "united" in text:
        text = re.sub(r"\b(?:[Uu]nited [Ss]tates(?: of [Aa]merica)?|U\.?S\.?(?:A\.?)?)(?!\w)", "US", text)
    lower = text.lower()
    if "remote" in lower:
        text = _CONDITIONAL.sub("", text)
    tagged = any(m == "remote" for _, _, m in parts)
    # An office mention alone only sets a mode in a "days in the office" schedule.
    office_days = " day" in lower and ("office" in lower or not text.isascii())
    mode = None
    if ("remote" in lower or "hybrid" in lower or "site" in lower or office_days
            or (not text.isascii() and _OFFICE.search(text))):
        mode = _description_mode(text)
    nationwide = (tagged or "remote" in lower) and bool(_NATIONWIDE.search(text) or known and _NATIONAL_OFFER.search(text))
    if not mode and nationwide and _REMOTE.search(text):
        mode = "remote"
    remote = mode == "remote" or tagged
    residence = _residence(label, text) if remote else None
    # A plain city is an office unless the role is explicitly remote-only
    # and requires living elsewhere. A separately offered office always counts.
    remote_only = not tagged and residence is False and _FULLY_REMOTE.search(text)
    office_mode = mode if mode != "remote" else None
    if not remote and not office_mode and saved_mode in ("onsite", "hybrid"):
        office_mode = saved_mode

    if remote and _OFFICE.search(text):
        # The body can explicitly offer an office alongside a restricted remote option.
        for match in re.finditer(r"\b(hybrid|on[ -]?site) (?:role |position |work )?in ([^.;\n]{2,70})", text, re.I):
            place = re.split(r"\s+(?:or|and|with)\s+", match[2], maxsplit=1, flags=re.I)[0]
            if site := us_site(place):
                parts.append((place, site, arrangement(match[1], "")))
                known.append(site)
    if not known or (not remote and len(known) == 1 and not known[0].city):
        places = [p for place in _worksites(text) for p in _options(place)]
        inherited = arrangement(label, "")
        evidence = [(p, site, arrangement(p, "") or inherited) for p in places if (site := us_site(p))]
        if known:
            evidence = [e for e in evidence if e[1].city and known[0].state in ("", e[1].state)]
        if evidence:
            parts = evidence
        elif not known and any(foreign(p) for p in places):
            return Workplace("outside", label)

    offices, homes, other = [], [], []
    for part, site, local_mode in parts:
        if not site:
            other.append(part)
        elif local_mode == "remote" or (not local_mode and remote and (not site.city or remote_only)):
            homes.append((part, site))
        else:
            offices.append((part, site, local_mode or office_mode))

    national_pay = remote and re.search(r"\b(?:nationwide|multiple states)\b", label, re.I) and _US_PAY.search(text)
    if not homes and not offices and (_AUTH.search(text) or _DOLLARS.search(text) and (national_pay or _EMPLOYMENT.search(text))):
        if remote:
            homes.append(("", Site()))
        else:
            offices.append(("", Site(), office_mode))

    # A state-only remote tag limits residence. A city is often a search
    # location or the employer's address, so ask for confirmation instead.
    allowed = [(p, s) for p, s in homes if s.city or s.state in ("", "CA")]
    if residence is False:
        allowed = []
    elif residence or (nationwide and remote):
        allowed = [(p, s) for p, s in homes if s.city] or [("", Site())]
    if not offices and not allowed:
        return Workplace("outside" if homes or residence is False else "uncertain", label)

    display = [_display(*office) for office in offices]
    sites = [s for _, s, _ in offices]
    if allowed:
        display.extend(_display(p, s, "remote") for p, s in allowed)
        sites.append(Site("CA"))
    elif offices:
        display.extend(p for p, _ in homes)
    display.extend(p for p in other if foreign(p))
    status = "us_office" if offices else "us_remote"
    city = allowed[0][1].city_name if not offices and not (residence or nationwide) else ""
    return Workplace(status, "; ".join(dict.fromkeys(display)), offices[0][2] if offices else "remote", tuple(sites),
                     "New York City" if city == "New York" else city,
                     bool(allowed) and (nationwide or any(not s.state and not s.city for _, s in allowed)))
