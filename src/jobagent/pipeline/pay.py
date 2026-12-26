"""Normalize disclosed base pay to annual USD and screen it without asking the model."""
from dataclasses import dataclass
import json
from math import isclose
import re
from sys import float_info

from jobagent.pipeline.locations import classify_location
from jobagent.pipeline.us_locations import Site, foreign, resolve_us, state_code, us_site
from jobagent.pipeline.markets import market_membership, state_only, worksite_options


@dataclass(frozen=True)
class Band:
    low: float | None
    high: float | None
    region: str = ""
    hourly: bool = False


_FACTORS = {"annual": 1, "annually": 1, "year": 1, "yearly": 1, "annum": 1, "yr": 1,
            "month": 12, "monthly": 12, "week": 52, "weekly": 52, "fortnightly": 26,
            "biweekly": 26, "bi weekly": 26, "hour": 2080, "hourly": 2080, "hr": 2080}
# A five-digit USD hourly rate usually means that annual pay was mislabeled.
# Discard that unit claim. Only independent posting text can restore the range.
_HOURLY_SANITY_LIMIT = 10_000
_CASH = re.compile(r"\b(?:ote|on[ -]target earnings|total (?:cash )?compensation|bonus(?:es)?|equity|commissions?|stipend|budget|revenue|grant|funding|valuation)\b", re.I)
_PAY = re.compile(r"\b(?:salary|wages?|base (?:pay|compensation|range)|pay (?:ranges?|rate)|hourly (?:pay|rate)|annual(?:ly)?|per year|per hour)\b", re.I)
_FOREIGN = re.compile(r"(?:\b(?:CAD|AUD|NZD|SGD|HKD|MXN|EUR|GBP|INR|Canadian|Australian)\b|(?:CA|AU|NZ|HK|C|A)\$|[€£₹])", re.I)
_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*[kK]?"
_DIGIT = re.compile(r"\d")
_USD = r"(?:US\s*\$|USD\s*\$?|\$)"
_MONEY = re.compile(rf"(?<![\w.]){_USD}\s*(?P<low>{_NUMBER})"
                    rf"(?:\s*(?:[-–—]|\bto\b)\s*{_USD}?\s*(?P<high>{_NUMBER}))?", re.I)
_PERIOD = re.compile(r"\b(?P<frequency>hourly|monthly|weekly|annually|annual|yearly|fortnightly)\b|"
                     r"(?:/|\bper\s+|\ban?\s+)\s*(?P<period>hours?|hr|years?|yr|annum|months?|weeks?)\b", re.I)
_OTHER_PERIOD = re.compile(r"\b(?:life[ -]?time|for life|one[ -]time|daily|quarterly|bi[ -]?weekly)\b|"
                           r"(?:/|\bper )\s*(?:day|quarter|pay period)\b", re.I)
_CURRENCY = rf"(?:{_USD}|{_FOREIGN.pattern}\s*\$?)"
_WORD_RANGE = re.compile(
    rf"(?<![\w.])(?:(?P<between>(?:is )?between) |(?P<from>from) |will begin at )?"
    rf"(?P<first>{_CURRENCY}\s*(?P<low>{_NUMBER})(?:\s*{_FOREIGN.pattern})?)\s*(?:USD )?"
    rf"(?P<unit>{_PERIOD.pattern})?\s*\b(?P<link>and up to|up to|and)\b"
    rf"\s*(?P<second>{_CURRENCY}?\s*(?P<high>{_NUMBER}))", re.I,
)
_CLAUSE = re.compile(r"[;.!?]|\b(plus|and|with)\b", re.I)
_NON_BASE = r"(?:equity|bonuses|bonus|commissions?|incentives?|stock(?: options?)?)"
_EXCLUSIONS = re.compile(
    rf"\s*\(?\b(?:excluding|exclusive of|not including)\s+{_NON_BASE}"
    rf"(?:(?:,\s*(?:and\s+)?|\s+(?:and|or|&)\s+){_NON_BASE})*\)?", re.I,
)


def base_pay_label(label: str) -> str:
    """Remove only explicit non-base exclusions, retaining geographical restrictions."""
    if re.search(r"\bbase (?:salary|pay|wage|compensation|range)\b", label, re.I):
        return _EXCLUSIONS.sub("", label)
    return label


def annual_band(low, high, currency, interval, region="", *, work_schedule="") -> Band | None:
    if str(currency).upper() != "USD":
        return None
    period = re.sub(r"^(?:per[ -]?|1\s+)", "", str(interval).casefold()).replace("-", " ").strip()
    period = re.sub(r" (?:salary|wage)$", "", period)
    factor = _FACTORS.get(period)
    if factor is None:
        return None
    hourly = factor == 2080
    hours = hours_per_week(work_schedule) if hourly else None
    if hourly and hours is None and re.search(r"\bpart[ -]?time\b", work_schedule, re.I):
        return None
    endpoints = []
    for i, value in enumerate((low, high)):
        if hourly and hours is not None:
            factor = 52 * hours[i]
        if value is None:
            endpoints.append(None)
        elif type(value) in (int, float) and 0 < (annual := value * factor) <= float_info.max:
            if hourly and value >= _HOURLY_SANITY_LIMIT:
                return None
            endpoints.append(round(annual, 2))
        else:
            return None
    low, high = endpoints
    if (low is None and high is None) or (low is not None and high is not None and low > high):
        return None
    return Band(low, high, region.strip() if isinstance(region, str) else "", hourly)


def hours_per_week(text: str) -> tuple[int, int] | None:
    match = re.search(r"\b(\d{1,2})(?:\s*[-–]\s*(\d{1,2}))?\s*(?:hours?|hrs?)\s*(?:/|per|a)\s*(?:wk|week)\b", text, re.I)
    if match:
        low, high = int(match[1]), int(match[2] or match[1])
        if 0 < low <= high <= 80:
            return low, high
    return None


def _legacy_region(label: str) -> str:
    if (re.search(r"\b(?:national|nationwide)\b", label, re.I)
            and not re.search(r"\b(?:except|excluding|outside|other than)\b", label, re.I)):
        return ""
    value = re.sub(r"\b(?:annual|base|salary|pay|band|range|wage|notice|tier|for|the|in)\b",
                   lambda m: "IN" if m[0] == "IN" else " ", label, flags=re.I)
    return " ".join(value.strip(" :,-–—").split())


def _single_region(label: str) -> str | None:
    """Leave lists to the legacy reader. A city and its state form one place."""
    label = re.sub(r"\b(?:is(?: expected to (?:be|range))?|will be)\s*[:=]?\s*$", "", label, flags=re.I)
    label = re.sub(r"\bat (?:the )?(?:start|commencement) of employment\s*$", "", label, flags=re.I)
    value = _legacy_region(re.sub(r"\bpay ranges(?: from)?\b", "", label, flags=re.I))
    value = re.sub(r"^this (?:position|role)\b\s*", "", value, flags=re.I)
    if re.search(r"[;|/&]|\s+(?:and|or)\s+", value, re.I) or value.count(",") > 1:
        return None
    if "," in value:
        city, state = (part.strip() for part in value.split(","))
        code = state_code(state)
        if not code or re.search(r"\(US-[A-Z]{2}\)", city, re.I):
            return None
        if state_code(city) not in (None, code) and (city.casefold(), code) != ("washington", "DC"):
            return None
    # Redundant codes like "Ohio (US-OH)" otherwise look like city and state.
    if match := re.fullmatch(r"(.+) \(US-([A-Z]{2})\)", value, re.I):
        if state_code(match[1]) == match[2].upper():
            return match[1]
    return value


def _region(label: str) -> str:
    place = _single_region(label)
    return place if place and state_code(place) else _legacy_region(label)


def _scoped(region):
    return bool(region and (market_membership(region) or foreign(region) or us_site(region)))


def _number(s: str) -> float:
    s = s.strip().replace(",", "").lower()
    return float(s[:-1]) * 1000 if s.endswith("k") else float(s)


def _endpoints(m):
    low = _number(m["low"])
    high = _number(m["high"]) if m["high"] else None
    if high and m["high"].strip().lower().endswith("k") and low < 1000 and "k" not in m["low"].lower():
        low *= 1000
    return low, high


def _period(match):
    return (match["frequency"] or match["period"]).casefold().removesuffix("s")


def _join_range(m):
    """Let the usual dash parser handle units, locations and currency checks."""
    link = m["link"].lower()
    if link == "and" and not m["between"]:
        return m[0]
    if link == "up to" and not m["from"]:
        prefix = _CLAUSE.split(m.string[max(0, m.start()-150):m.start()])[-1]
        if not _PAY.search(prefix):
            return m[0]
    low, high = _endpoints(m)
    limit = 5 * low
    if high <= low or (high > limit and not isclose(high, limit, rel_tol=1e-15)):
        return m[0]
    suffix = _CLAUSE.split(m.string[m.end():m.end()+90], 1)[0]
    second_unit = _PERIOD.search(suffix)
    if m["unit"]:
        if _OTHER_PERIOD.search(suffix):
            return m[0]
        if second_unit and _FACTORS[_period(m)] != _FACTORS[_period(second_unit)]:
            return m[0]
    if _CASH.search(suffix) or re.search(rf"\b{_NON_BASE}\b", suffix, re.I):
        # In a standalone "$X and up to $Y in commission", only X is base pay.
        if m.start() == 0 and link == "and up to" and re.match(rf"\s*in {_NON_BASE}\b", suffix, re.I):
            return "Base pay " + m[0]
        return m[0]
    unit = m["unit"] if not second_unit else None
    return f"{m['first']}-{m['second']} {unit or ''} "


def text_bands(description: str, work_schedule: str = "", *, legacy_regions=False) -> tuple[Band, ...]:
    if "$" not in description and "USD" not in description.upper():
        return ()
    result = []
    previous = ""
    region_for = _legacy_region if legacy_regions else _region
    for line in description.splitlines():
        line = base_pay_label(" ".join(line.split()))
        if not line:
            continue
        if not _DIGIT.search(line):
            previous = line  # A pay or location label may precede the amount.
            continue
        line = _WORD_RANGE.sub(_join_range, line)
        amounts = list(_MONEY.finditer(line))
        for i, m in enumerate(amounts):
            # Use the local clause so other benefits or equity cannot inflate base pay.
            before = amounts[i-1].end() if i else 0
            after = amounts[i+1].start() if i+1 < len(amounts) else len(line)
            parts = _CLAUSE.split(line[before:m.start()])
            prefix = parts[-1][-150:]
            suffix = _CLAUSE.split(line[m.end():after], 1)[0][:90]
            if _FOREIGN.search(prefix[-16:] + m.group() + suffix[:14]):
                continue
            evidence = prefix + " " + suffix
            # A captured word separator can leave just the last place in a list.
            after_word = len(parts) > 1 and parts[-2] is not None and prefix == parts[-1]
            region = _legacy_region(prefix) if after_word else region_for(prefix)
            scoped = _scoped(region)
            if i == 0 and (not prefix.strip() or scoped) and not _PAY.search(evidence):
                evidence = previous[-120:] + " " + evidence
                if not scoped and _scoped(region_for(previous)):
                    region, scoped = region_for(previous), True
            if _CASH.search(evidence) or _FOREIGN.search(evidence):
                continue
            low, high = _endpoints(m)
            period_match = _PERIOD.search(suffix) or _PERIOD.search(prefix) or _PERIOD.search(evidence)
            if period_match:
                period = _period(period_match)
            elif low >= 1000 and (_PAY.search(evidence) or (high and (not prefix.strip() or scoped))):
                period = "year"
            else:
                continue
            if not _PAY.search(evidence) and not high and not period_match:
                continue
            if high is None:
                if re.search(r"\b(?:up to|maximum(?: of)?|at most)\s*[:=]?\s*$", prefix, re.I):
                    low, high = None, low
                elif not re.search(r"\b(?:starting (?:at|from)|from|minimum(?: of)?|at least)\s*[:=]?\s*$", prefix, re.I) and not suffix.lstrip().startswith("+"):
                    high = low
            band = annual_band(low, high, "USD", period, region if scoped else "",
                               work_schedule=work_schedule or description)
            if band:
                result.append(band)
        previous = line
    return tuple(dict.fromkeys(result))


def encode_bands(bands) -> str | None:
    rows = [[b.low, b.high, b.region, b.hourly] for b in bands if b]
    return json.dumps(rows, separators=(",", ":")) if rows else None


def _restore_ranges(bands, description):
    # A trailing "between" could itself be read as a town in Georgia.
    singles = {b: _region(re.sub(r"\b(?:is )?between$", "", b.region or "", flags=re.I))
               for b in bands if b.low is not None and b.low == b.high}
    if not singles:
        return bands

    def compatible(a, b):
        return (not a or not b or a.casefold() == b.casefold()
                or (us_site(a) is not None and us_site(a) == us_site(b)))

    replacements = {}
    for parsed in text_bands(description):
        if parsed.low is None or parsed.high is None or parsed.low >= parsed.high:
            continue
        for first, saved in singles.items():
            if first.low != parsed.low or first.hourly != parsed.hourly or not compatible(saved, parsed.region):
                continue
            area = parsed.region or saved
            replacements.setdefault(first, []).append(Band(parsed.low, parsed.high, area, parsed.hourly))
            for second, region in singles.items():
                if second.low == parsed.high and second.hourly == parsed.hourly and compatible(region, area):
                    replacements.setdefault(second, [])
    return [item for b in bands for item in replacements.get(b, [b])]


def _us_bands(bands, location, description):
    # A high range for an unrelated office cannot rescue a low US offer.
    # Keep the existing unknown-pay policy if a second US site is uncovered.
    workplace = resolve_us(location, description)
    sites = set(workplace.sites)
    if workplace.status == "uncertain":
        sites.add(Site())
    applicable, covered = [], set()
    for band in bands:
        region = _region(band.region)
        if foreign(region):
            continue
        area = us_site(region) if region else None
        if not area or area == Site() or Site() in sites:
            matched = sites
        elif area.city:
            matched = {s for s in sites if (not s.city or s.city == area.city)
                       and (not s.state or not area.state or s.state == area.state)}
            if workplace.status == "us_remote":
                matched = sites if "sf_bay" in market_membership(region) else set()
        else:
            matched = {s for s in sites if not s.state or s.state == area.state}
        if matched:
            applicable.append(band)
            covered.update(matched)
    return applicable, bool(sites - covered)


def _regional_bands(bands, location, description, markets, scope):
    uncovered = False
    if scope == "us" and any(b.region for b in bands):
        bands, uncovered = _us_bands(bands, location, description)
    elif markets and any(b.region for b in bands):
        location = worksite_options(location, description)
        target = set(markets)
        sites = set()
        parts = re.split(r";|\||/|\n|\s+or\s+", location, flags=re.I)
        for part in parts:
            status = classify_location(part, description, markets=markets)
            if status == "target_market":
                sites.add(market_membership(part))
            elif status == "us_remote":
                sites.add(frozenset({"sf_bay", "CA"}))
        if not sites and classify_location(location, description, markets=markets) == "us_remote":
            sites.add(frozenset({"sf_bay", "CA"}))
        covered = set()
        applicable = []
        for b in bands:
            region = _region(b.region)
            scope = market_membership(region)
            state = state_only(region)
            matched = {site for site in sites if target & scope & site or state in site}
            if not scope or matched:
                applicable.append(b)
                covered.update(matched if scope else sites)
        bands = applicable
        uncovered = bool(sites - covered)
    return bands, uncovered


def assess_salary(encoded: str | None, description: str, floor: float, markets: tuple[str, ...],
                  location: str = "", *, short=False, scope="markets") -> tuple[str, str]:
    bands = [Band(*row) for row in json.loads(encoded)] if encoded else list(text_bands(description))
    if encoded and any(b.hourly for b in bands):
        # Old records already contain annualized amounts. Recheck those in place
        # without rewriting history or annualizing the same number a second time.
        hours = hours_per_week(description) or (40, 40)
        bands = [b for b in bands if not b.hourly or all(
            value is None or value < _HOURLY_SANITY_LIMIT * 52 * weekly
            for value, weekly in zip((b.low, b.high), hours)
        )]
    fallback = None
    if encoded and not bands:
        # Older rows stored [] on a parse miss. A missing part-time schedule may
        # also have suppressed an hourly band, so never infer its hours here.
        bands = [b for b in text_bands(description) if not b.hourly]
    elif encoded:
        restored = _restore_ranges(bands, description)
        if restored != bands:
            fallback, bands = bands, restored
    # Old text-derived bands could lose an unrecognized region, including
    # a foreign office. Restore only labels whose amounts still match exactly.
    if scope == "us" and encoded and len(bands) > 1 and any(not b.region for b in bands):
        # Keep the original scope of unlabeled bands alongside state lists.
        has_list = any(b.region and _single_region(b.region) is None for b in bands)
        parsed = text_bands(description, legacy_regions=has_list)
        if [(b.low, b.high, b.hourly) for b in bands] == [(b.low, b.high, b.hourly) for b in parsed]:
            bands = [old if old.region else new for old, new in zip(bands, parsed, strict=True)]

    def state(b: Band) -> str:
        if b.low is not None and b.low >= floor:
            return "meets"
        if b.high is not None and b.high < floor:
            return "below"
        if b.high is not None:
            return "overlap"
        return "unknown"

    def listed(options, uncovered):
        return bool(options) and (not uncovered or any(state(b) != "below" for b in options))

    bands, uncovered = _regional_bands(bands, location, description, markets, scope)
    if fallback and not listed(bands, uncovered):
        # A narrower region from the posting must not erase known pay.
        saved, saved_uncovered = _regional_bands(fallback, location, description, markets, scope)
        if listed(saved, saved_uncovered):
            bands, uncovered = saved, saved_uncovered
    if not bands:
        return "eligible", "Pay not listed" if short else "Base pay undisclosed or unverified"

    ordering = {"meets": 3, "overlap": 2, "unknown": 1, "below": 0}
    best = max(bands, key=lambda b: (ordering[state(b)], b.high or b.low or 0))
    verdict = state(best)
    if best.low is None:
        amounts = f"up to ${best.high:,.0f}"
    elif best.high is None:
        amounts = f"from ${best.low:,.0f}"
    elif best.high == best.low:
        amounts = f"${best.low:,.0f}"
    else:
        amounts = f"${best.low:,.0f}–${best.high:,.0f}"
    if short:
        label = amounts.replace("–", " to ") + (" annualized" if best.hourly else "")
        if uncovered and verdict == "below":
            return "eligible", "Pay not listed"
        return "salary_below_floor" if verdict == "below" else "eligible", label
    note = " · range crosses your floor" if verdict == "overlap" and best.low is not None else ""
    if verdict == "overlap" and best.low is None:
        note = " · upper bound reaches your floor"
    if verdict == "unknown":
        note = " · floor unverified"
    annual = "annualized hourly base" if best.hourly else "annual base"
    region = f" ({best.region})" if _region(best.region) else ""
    label = f"{amounts} USD {annual}{region}{note}"
    if verdict == "below":
        if uncovered:
            return "eligible", f"Base pay undisclosed for another eligible location · {label}"
        return "salary_below_floor", label
    return "eligible", label
