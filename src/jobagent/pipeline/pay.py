"""Normalize disclosed base pay to annual USD and screen it without asking the model."""
from dataclasses import dataclass
from functools import lru_cache
import json
from math import isfinite
import re

from jobagent.pipeline.locations import classify_location
from jobagent.pipeline.us_locations import Site, foreign, resolve_us, us_site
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
_PAY = re.compile(r"\b(?:salary|wages?|base (?:pay|compensation|range)|pay (?:range|rate)|hourly (?:pay|rate)|annual(?:ly)?|per year|per hour)\b", re.I)
_FOREIGN = re.compile(r"(?:\b(?:CAD|AUD|NZD|SGD|HKD|MXN|EUR|GBP|INR|Canadian|Australian)\b|(?:CA|AU|NZ|HK|C|A)\$|[€£₹])", re.I)
_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*[kK]?"
_MONEY = re.compile(rf"(?<![\w.])(?:US\s*\$|USD\s*\$?|\$)\s*(?P<low>{_NUMBER})"
                    rf"(?:\s*(?:[-–—]|\bto\b)\s*(?:US\s*\$|USD\s*\$?|\$)?\s*(?P<high>{_NUMBER}))?", re.I)
_PERIOD = re.compile(r"\b(hourly|monthly|weekly|annually|annual|yearly|fortnightly)\b|"
                     r"(?:/|\bper\s+|\ban?\s+)\s*(hours?|hr|years?|yr|annum|months?|weeks?)\b", re.I)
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
        elif type(value) in (int, float) and isfinite(value) and value > 0:
            if hourly and value >= _HOURLY_SANITY_LIMIT:
                return None
            endpoints.append(round(value * factor, 2))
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


def _region(label: str) -> str:
    if (re.search(r"\b(?:national|nationwide)\b", label, re.I)
            and not re.search(r"\b(?:except|excluding|outside|other than)\b", label, re.I)):
        return ""
    value = re.sub(r"\b(?:annual|base|salary|pay|band|range|wage|notice|tier|for|the|in)\b",
                   lambda m: "IN" if m[0] == "IN" else " ", label, flags=re.I)
    return " ".join(value.strip(" :,-–—").split())


def _scoped(region):
    return bool(region and (market_membership(region) or foreign(region) or us_site(region)))


def _number(s: str) -> float:
    s = s.strip().replace(",", "").lower()
    return float(s[:-1]) * 1000 if s.endswith("k") else float(s)


@lru_cache(maxsize=256)
def text_bands(description: str, work_schedule: str = "") -> tuple[Band, ...]:
    if "$" not in description and "USD" not in description.upper():
        return ()
    result = []
    previous = ""
    for line in description.splitlines():
        line = base_pay_label(" ".join(line.split()))
        if not line:
            continue
        amounts = list(_MONEY.finditer(line))
        for i, m in enumerate(amounts):
            # Use the local clause so other benefits or equity cannot inflate base pay.
            before = amounts[i-1].end() if i else 0
            after = amounts[i+1].start() if i+1 < len(amounts) else len(line)
            prefix = re.split(r"[;.!?]|\b(?:plus|and|with)\b", line[before:m.start()], flags=re.I)[-1][-150:]
            suffix = re.split(r"[;.!?]|\b(?:plus|and|with)\b", line[m.end():after], flags=re.I)[0][:90]
            if _FOREIGN.search(prefix[-16:] + m.group() + suffix[:14]):
                continue
            evidence = prefix + " " + suffix
            region = _region(prefix)
            scoped = _scoped(region)
            if i == 0 and (not prefix.strip() or scoped) and not _PAY.search(evidence):
                evidence = previous[-120:] + " " + evidence
                if not scoped and _scoped(_region(previous)):
                    region, scoped = _region(previous), True
            if _CASH.search(evidence) or _FOREIGN.search(evidence):
                continue
            low = _number(m["low"])
            high = _number(m["high"]) if m["high"] else None
            if high and m["high"].strip().lower().endswith("k") and low < 1000 and "k" not in m["low"].lower():
                low *= 1000
            period_match = _PERIOD.search(suffix) or _PERIOD.search(prefix) or _PERIOD.search(evidence)
            if period_match:
                period = (period_match[1] or period_match[2]).casefold().removesuffix("s")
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


def _us_bands(bands, location, description):
    # A high range for an unrelated office cannot rescue a low US offer.
    # Keep the existing unknown-pay policy if a second US site is uncovered.
    workplace = resolve_us(location, description)
    sites = set(workplace.sites)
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
            matched = {s for s in sites if s.state == area.state}
        if matched:
            applicable.append(band)
            covered.update(matched)
    return applicable, bool(sites - covered)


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
    if encoded and not bands:
        # Older rows stored [] on a parse miss. A missing part-time schedule may
        # also have suppressed an hourly band, so never infer its hours here.
        bands = [b for b in text_bands(description) if not b.hourly]
    # Old text-derived bands could lose an unrecognized region, including
    # a foreign office. Restore only labels whose amounts still match exactly.
    if scope == "us" and encoded and len(bands) > 1 and any(not b.region for b in bands):
        parsed = text_bands(description)
        if [(b.low, b.high, b.hourly) for b in bands] == [(b.low, b.high, b.hourly) for b in parsed]:
            bands = [old if old.region else new for old, new in zip(bands, parsed, strict=True)]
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
    if not bands:
        return "eligible", "Pay not listed" if short else "Base pay undisclosed or unverified"

    def state(b: Band) -> str:
        if b.low is not None and b.low >= floor:
            return "meets"
        if b.high is not None and b.high < floor:
            return "below"
        if b.high is not None:
            return "overlap"
        return "unknown"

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
