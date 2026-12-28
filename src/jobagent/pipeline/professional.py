"""Extract bounded professional facts. No tools, network, model or page instructions."""
from dataclasses import dataclass
from datetime import date
import json
import re
from urllib.parse import urlsplit

from jobagent.pipeline.markets import _STATE_NAMES
from jobagent.pipeline.recruiters import recruiter_evidence
from jobagent.pipeline.titles import words
from jobagent.pipeline.us_locations import _CITIES, _US, arrangement, foreign, resolve_us, state_code, us_site
from jobagent.privacy import PHONE

AREAS = {
    "data science": r"data scien\w*|applied scien\w*",
    "analytics": r"analytics|data analys\w*|business intelligence|bi analyst",
    "machine learning": r"machine learning|ml|ai|artificial intelligence|research engineer\w*",
    "operations research": r"operations research|optimization|optimisation",
    "corporate development": r"corporate development|corp dev|m\s*&\s*a|mergers (?:and|&) acquisitions",
    "strategy": r"strateg\w*|bizops|business operations|business analyst",
    "finance": r"financ\w*|fp&a",
    "sales": r"sales|revenue operations|gtm|go.to.market",
    "product": r"product",
    "growth": r"growth|marketing",
    "risk": r"risk|fraud|credit",
    "experimentation": r"experiment\w*|causal inference|a/b test\w*",
    "quantitative research": r"quant(?:itative)? research\w*|quantitative analyst",
}
TOPICS = ("credit risk", "marketing attribution", "experimentation", "crypto markets", "model evaluation",
          "pricing", "fraud", "causal inference", "optimization", "trading", "forecasting", "growth",
          "recommendation systems", "credit allocation", "payments", "search relevance", "credit", "risk",
          "attribution", "marketplace", "lending", "retention", "acquisition", "personalization", "logistics")
TECH = ("Python", "SQL", "PyTorch", "R", "Spark", "dbt", "Tableau", "TensorFlow", "Snowflake")
DEFAULT = {"da": "analytics", "ds": "data science", "mle": "machine learning", "biz": "strategy"}
BERKELEY = "UC Berkeley"
BAIN = "Bain & Company"
UNSAFE = re.compile(r"[@<>\\\x00-\x1f]|https?:|www\.|\b(ignore|instructions?|secret|system prompt|"
                    r"password|credential\w*|send|execute|disregard|prompt|click|token|forward|sudo|"
                    r"visit|call me|message me|contact me|previous instructions)\b", re.I)


def clean(value, size=100):
    if not isinstance(value, str) or len(value) > size or UNSAFE.search(value) or PHONE.search(value):
        return ""
    value = " ".join(value.split())
    return value if re.fullmatch(r"[\w .,'’&()+/–—|:·-]+", value) else ""


def text(row, *keys):
    if not isinstance(row, dict):
        return ""
    for key in keys:
        val = row.get(key)
        if isinstance(val, dict):
            val = val.get("name")
        if isinstance(val, str) and val.strip():
            return " ".join(val.split())
    return ""


def company(name):
    name = re.sub(r"\b(incorporated|inc|llc|ltd|corp|corporation|co|plc)\.?$", "", name.casefold())
    return re.sub(r"[\W_]+", "", name)


def contains(value, phrase):
    return bool(phrase and re.search(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", value, re.I))


def areas(value):
    return [a for a, pattern in AREAS.items() if re.search(rf"\b(?:{pattern})\b", value, re.I)]


def topics(value):
    return [t for t in TOPICS if contains(value, t) or (t == "experimentation" and
            re.search(r"\b(experiments?|a/b tests?)\b", value, re.I))]


def office(location, body, mode):
    if (mode or "").casefold() == "remote" or arrangement(location, body) == "remote":
        return "", ""
    place = resolve_us(location, body, mode)
    if place.status != "us_office" or len(place.sites) != 1:
        return "", ""
    site = place.sites[0]
    state = _STATE_NAMES.get(site.state, "").title()
    # A state suffix can follow arbitrary prose. Only send independently known cities.
    if state and _CITIES.get(site.city) == site.state:
        return state, f"{site.city_name}, {site.state}"
    return state, state


def opening(row):
    """Only the employer and controlled vocabulary can leave this process."""
    row = dict(row)
    title, body = row["title"], row["raw_text"]

    def field(label):
        hit = re.search(rf"(?im)^\s*(?:{label})\s*[:–-]\s*([^\n;]{{2,85}})\s*$", body)
        return clean(hit[1]).strip(" .") if hit else ""

    team = field("team|group")
    if not team:
        match = re.search(r"\b(?:join|on|within) (?:our |the )?([A-Z][\w&-]*(?: [A-Z][\w&-]*){0,3}) [Tt]eam\b",
                          body)
        team = clean(match[1]) if match else ""
    area = field("product(?: area)?")
    department = field("department|division|function")
    family = (areas(title) or areas(department) or [DEFAULT.get(row.get("track"), "")])[0]
    specific = topics(" ".join([team, area, title]))
    methods = topics(body)
    size = re.search(r"\b([\d,]{1,9})\s+employees\b", body, re.I)
    level = re.search(r"\b(junior|senior|sr|staff|principal|director|manager|lead|intern)\b", title, re.I)
    market = clean(row.get("location")) or field("location|market")
    state, place = office(market, body, row.get("work_mode"))
    return dict(agency=recruiter_evidence(row["company"], body) is not None,
                company=clean(row["company"], 90), title=clean(title), discipline=family,
                parent=field("parent company|subsidiary of"), department=department, team=team,
                product=area, focus=team or area or (specific or methods or [""])[0],
                topics=list(dict.fromkeys(specific + methods)), technologies=[x for x in TECH if contains(body, x)],
                responsibilities=[clean(s.strip(), 160) for s in body.splitlines()
                                  if re.match(r"(?i)^\s*(?:design|build|lead|analyze|develop|optimize|own|evaluate)\b", s)
                                  and clean(s.strip(), 160)][:3],
                level=level[0] if level else "", market=market, state=state, place=place,
                reports=field("reports? to|reporting to"), manager=field("hiring manager"),
                recruiter=field("recruiter"), requisition=field(r"req(?:uisition)?(?: id| number)?|job id"),
                small=bool(size and 0 < int(size[1].replace(",", "") or 0) <= 50))


def rows(value):
    for _ in range(5):
        if isinstance(value, list):
            return [x for x in value[:12] if isinstance(x, dict)]
        if not isinstance(value, dict):
            break
        wrapper = next((k for k in ("results", "items", "people", "data", "profiles", "person", "profile")
                        if isinstance(value.get(k), (dict, list))), None)
        if not wrapper:
            return [value]
        value = value[wrapper]
    return []


def publication(row, name):
    """Retain a professional byline only with a typed authorship and exact identity."""
    if not name:
        return None
    for item in items(row.get("publications")) + items(row.get("posts")):
        url = text(item, "url")
        title = clean(text(item, "title"), 95)
        if (text(item, "author").casefold() == name.casefold() and title and
                re.fullmatch(r"https://(?:[a-z0-9-]+\.)+[a-z]{2,20}/(?:blog|posts|research|papers)/[\w/-]{2,150}",
                             url) and not re.search(r"\.(local|localhost|internal|onion)/", url)):
            return url, title
    return None


def profile(row):
    raw = text(row, "linkedinUrl", "linkedin_url", "linkedinProfileUrl", "profileUrl", "profile_url",
               "linkedin", "url", "website")
    if not raw.startswith("https://") or len(raw) > 400 or re.search(r"[\s\\<>]", raw):
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return ""
    host, path = parts.netloc.lower(), parts.path.rstrip("/")
    if re.fullmatch(r"(?:[a-z]{2,3}\.)?linkedin\.com", host):
        if re.fullmatch(r"/in/[\w%-]{2,140}", path) and not re.search(r"%(?![a-f0-9]{2})|%(?:[0-7].)", path, re.I):
            return "https://www.linkedin.com" + path.lower()
    elif host in ("github.com", "gitlab.com") and re.fullmatch(r"/[a-zA-Z0-9-]{2,40}", path):
        return "https://" + host + path.lower()
    elif (re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,20}", host) and "linkedin" not in host
          and not host.endswith((".local", ".localhost", ".internal", ".onion"))
          and re.fullmatch(r"/(?:people|team|authors|staff|researchers|faculty)/[\w.-]{2,90}", path)
          and ".." not in path):
        return "https://" + host + path
    return ""


def date_range(item):
    dates = item.get("dates") if isinstance(item.get("dates"), dict) else {}
    start = dates.get("start") or dates.get("from") or item.get("startDate") or item.get("start_date")
    ends = [d[k] for d, k in ((dates, "end"), (dates, "to"), (item, "endDate"), (item, "end_date"))
            if k in d]
    return start, next((v for v in ends if v is not None), None), bool(ends)


def ended(value, today):
    # Compare only at the supplied precision. The current year or month counts.
    raw = str(value).replace("/", "-")
    if not re.fullmatch(r"(?:19|20)\d{2}(?:-\d{2}){0,2}", raw):
        return False
    try:
        return date.fromisoformat(raw + "-01" * (2 - raw.count("-"))) <= (today or date.today())
    except ValueError:
        return False


def school(item, today=None):
    start, end, has_end = date_range(item)
    if (start or has_end) and not ended(end, today):
        return ""
    if item.get("completed") is False or item.get("isCurrent") is True or re.search(
            "extension|certificate|course|in progress|expected|visiting|incomplete",
            text(item, "program", "status", "type"), re.I):
        return ""
    institution = text(item, "school", "institution", "university", "schoolName", "organization")
    degree = text(item, "degree", "degreeName", "qualification")
    if (re.fullmatch(r"(?:university of california,? |u\.?c\.? |uc[- ])berkeley(?: \(uc berkeley\))?|ucb \(berkeley\)",
                     institution, re.I)
            and re.search(r"\b(?:ba|bs|ma|ms|mba|phd|bachelor(?:s)?|master(?:s)?|doctor(?:ate)?|bsc|msc)\b",
                          degree.replace(".", ""), re.I)
            and not re.search("extension|course|certificate|candidate|expected|visiting|incomplete", degree, re.I)):
        return BERKELEY
    return ""


def workplace(org):
    # A campus job is not proof of a degree, even with the very same label.
    if re.search("berkeley", org, re.I):
        return ""
    if re.fullmatch(r"bain (?:&|and) (?:company|co\.?)(?:,? inc\.?)?", org, re.I):
        return BAIN
    return {"falconx": "FalconX", "key.ai": "Key.ai"}.get(org.casefold(), clean(org, 60))


def items(source):
    return [x for x in source[:50] if isinstance(x, dict)] if isinstance(source, list) else []


def employment_role(role):
    return role and not re.search("project|advisory|independent|personal", role, re.I)


def resume(path, today=None):
    """Only structured degree and employment records count for a shared introduction."""
    try:
        data = json.loads((path.parent / "master_resume.yaml").read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}, []
    if not isinstance(data, dict):
        return {}, []
    shared = {}
    for entry in items(data.get("employment")):
        org = workplace(clean(entry.get("organization"), 60))
        aliases = entry.get("aliases", [])
        if not org or not employment_role(clean(entry.get("role"))) or not isinstance(aliases, list):
            continue
        names = [workplace(clean(alias, 60)) for alias in aliases]
        if all(company(name) for name in [org, *names]):
            shared.setdefault(org, []).extend(names)
    for entry in items(data.get("education")):
        shared[school(entry, today)] = []
    bullets = items(data.get("bullets"))
    for b in bullets:
        org, role = text(b, "organization"), text(b, "role")
        kind = text(b, "provenance", "kind", "section").lower().replace("_", " ")
        if kind == "education":
            shared[school(dict(b, school=org, degree=role), today)] = []
        elif (kind in ("employment", "work experience", "professional experience", "experience", "internship")
              and employment_role(role)):
            shared.setdefault(workplace(org), [])
    shared.pop("", None)
    return shared, bullets


def affiliation_key(name):
    return BERKELEY if name == BERKELEY else company(name)


def affiliation_names(affiliations):
    """Direct names take priority. A shared alias alone cannot identify an employer."""
    if not isinstance(affiliations, dict):
        affiliations = dict.fromkeys(affiliations, ())
    names, aliases = {}, {}
    for org, alternatives in affiliations.items():
        key = affiliation_key(org)
        if not key:
            continue
        label = names.setdefault(key, org)
        for alias in alternatives:
            aliases.setdefault(company(alias), set()).add(label)
    for key, matches in aliases.items():
        if len(matches) == 1:
            names.setdefault(key, next(iter(matches)))
    return names


# Supplement the job filter's foreign labels here only. A US state suffix
# disambiguates cities such as Paris and Dublin on professional profiles.
_ABROAD = re.compile(
    r"\b(?:afghanistan|albania|algeria|andorra|angola|antigua|argentina|armenia|azerbaijan|bahamas|"
    r"bahrain|bangladesh|barbados|belarus|belize|benin|bhutan|bolivia|bosnia|botswana|brunei|bulgaria|"
    r"burkina faso|burundi|cabo verde|cape verde|cambodia|cameroon|central african republic|chad|"
    r"comoros|congo|cote d ivoire|ivory coast|croatia|cuba|cyprus|czech republic|djibouti|dominica|"
    r"dominican republic|east timor|el salvador|eritrea|eswatini|ethiopia|fiji|gabon|gambia|ghana|"
    r"grenada|guatemala|guinea|guyana|haiti|honduras|iceland|iran|iraq|jamaica|jordan|kazakhstan|"
    r"kiribati|kosovo|kuwait|kyrgyzstan|laos|lebanon|lesotho|liberia|libya|liechtenstein|luxembourg|"
    r"macau|macao|macedonia|madagascar|malawi|maldives|mali|malta|marshall islands|mauritania|mauritius|"
    r"micronesia|moldova|monaco|mongolia|montenegro|morocco|mozambique|myanmar|namibia|nauru|nepal|"
    r"nicaragua|niger|oman|palau|palestine|panama|paraguay|russia|rwanda|saint kitts|saint lucia|"
    r"saint vincent|(?<!american )samoa|san marino|sao tome|senegal|serbia|seychelles|sierra leone|slovakia|slovenia|"
    r"solomon islands|somalia|sri lanka|sudan|suriname|syria|tajikistan|tanzania|timor leste|togo|tonga|"
    r"trinidad|tunisia|turkiye|turkmenistan|tuvalu|uganda|uruguay|uzbekistan|vanuatu|vatican|venezuela|"
    r"yemen|zambia|zimbabwe|wales|great britain|"
    r"dhaka|karachi|lahore|islamabad|colombo|gurgaon|kochi|jaipur|indore|kolkata|chandigarh|surat|"
    r"beijing|shanghai|shenzhen|taipei|osaka|hanoi|ho chi minh city|bangkok|jakarta|kuala lumpur|"
    r"abu dhabi|riyadh|doha|istanbul|moscow|kyiv|prague|milan|rome|frankfurt|hamburg|copenhagen|"
    r"vienna|brussels|budapest|bucharest|oslo|helsinki|manchester|leeds|edinburgh|glasgow|lagos|nairobi|johannesburg|"
    r"cape town|cairo|sao paulo|rio de janeiro|buenos aires|bogota|lima|santiago|guadalajara)\b"
)


def contact_location(location):
    value = clean(location)
    if not value:
        return "unknown", ""
    suffix = value.rsplit(",", 1)[-1].strip()
    state = state_code(suffix)
    if not state and "," not in value:
        # A postal abbreviation may follow the city without a comma.
        tail = value.split()[-1]
        if len(tail) == 2 and tail.isupper():
            state, suffix = state_code(tail), tail
    if state and not (state == "GA" and "tbilisi" in words(value)):
        return "us", _STATE_NAMES[state].title()
    if not _US.search(value) and (foreign(value) or _ABROAD.search(words(value))):
        return "abroad", ""
    site = us_site(value)
    return ("us", _STATE_NAMES.get(site.state, "").title()) if site else ("unknown", "")


def person_name(name):
    return name if re.fullmatch(r"[\w.'’ -]{2,85}", name) and clean(name) else ""


@dataclass(frozen=True)
class Position:
    source: str
    name: str
    employer: str
    role: str
    team: str
    affiliations: tuple
    reason: str
    explicit: bool
    publication: tuple | None = None
    excerpts: tuple = ()
    state: str = ""
    country: str = "unknown"


def position(row, source, today=None):
    entities = [e for e in items(row.get("entities")) if e.get("type") == "person"]
    person = entities[0].get("properties") if len(entities) == 1 else row
    if not isinstance(person, dict) or len(entities) > 1:
        return Position(source, "", "", "", "", (), "unsupported provider schema", False)
    name = text(person, "name", "fullName", "full_name") or (
        text(person, "firstName", "first_name") + " " + text(person, "lastName", "last_name")).strip()
    org = text(person, "currentCompany", "current_company", "companyName", "company_name", "company")
    role = text(person, "currentTitle", "current_title", "jobTitle", "job_title", "title", "position", "headline")
    # Monid search can split a headline at a hyphen within the title.
    if source == "Monid" and role and role == text(person, "title") and org == text(person, "company"):
        suffix, _, employer = org.rpartition(" — ")
        if suffix and employer:
            role, org = f"{role} - {suffix}", employer
    history = next((person[k] for k in ("workHistory", "work_history", "experience", "experiences", "positions")
                    if person.get(k)), [])
    schools = items(person.get("education") or person.get("educationHistory") or person.get("schools"))
    excerpts = {label: clean(text(x, "school", "institution", "university", "schoolName", "organization")
                   + " · " + text(x, "degree", "degreeName", "qualification"), 150)
                for x in schools if (label := school(x, today))}
    active = []
    reason = ""
    for entry in items(history):
        for post in items(entry.get("positions")) or [entry]:
            job = {**entry, **post}
            start, end, has_end = date_range(job)
            flag = job.get("isCurrent", job.get("is_current", job.get("current")))
            employer = text(job, "company", "companyName", "company_name", "organization")
            title = text(job, "title", "position", "jobTitle", "role")
            present = str(end).lower() in ("present", "current", "now")
            if flag is False or (end is not None and not present):
                if (title and employer and flag is not True and not present
                        and not re.search("advisory|advisor|volunteer|client|student", title, re.I)
                        and (end is None or ended(end, today))):
                    excerpts[workplace(employer)] = clean(title + " · " + employer, 150)
                continue
            # A start alone is not evidence of current employment.
            open_range = has_end and start
            if flag is True or present or open_range:
                active.append((employer, title, text(job, "team", "department", "product")))
    if history and not active:
        reason = "missing current employment evidence"
    if len({company(e) for e, _, _ in active} | ({company(org)} if org else set())) > 1:
        reason = "employer mismatch"
    if active:
        org, role, team = active[0]
        if any(t != role for _, t, _ in active):
            reason = "conflicting current roles"
    else:
        team = text(person, "team", "department", "product")
        parts = re.fullmatch(r"(.+?) (?:at|@) (.+)", role, re.I)
        if parts:
            if org and company(org) != company(parts[2]):
                reason = "employer mismatch"
            role, org = parts.groups()
    if (person.get("isCurrent") is False or person.get("endDate") or person.get("end_date")
            or re.search(r"\b(former|previously|retired|ex|left)\b", role, re.I)):
        reason = "missing current employment evidence"
    if role and not clean(role, 150):
        reason = "unsupported provider schema"
    if name and not person_name(name):
        reason = "unsupported provider schema"
    facts = tuple((key, excerpt) for key, excerpt in excerpts.items() if key and excerpt)
    location = clean(person.get("location")) or clean(row.get("location"))
    country, state = contact_location(location)
    return Position(source, name, clean(org), clean(role, 150), clean(team), tuple(key for key, _ in facts),
                    reason, bool(active), publication(person, name), facts, state, country)
