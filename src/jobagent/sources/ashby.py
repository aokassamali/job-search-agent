from jobagent.pipeline.markets import state_only
from jobagent.pipeline.pay import annual_band, encode_bands
from jobagent.pipeline.titles import words
from jobagent.sources.boards import Board
from jobagent.sources.common import PublicBoardClient, RawPosting, html_to_text, office_locations, posting_objects, remote_locations, text


def fetch(board: Board, client: PublicBoardClient) -> list[RawPosting | None]:
    url = f"https://api.ashbyhq.com/posting-api/job-board/{board.slug}"
    postings = []
    for job in posting_objects(client.get_json(url, includeCompensation="true"), wrapper="jobs"):
        if job.get("isListed") is False:
            continue
        mode = text(job.get("workplaceType")).casefold()
        remote = mode == "remote" or (mode in {"", "unknown"} and job.get("isRemote") is True)
        locations = [_location(job, remote)]
        secondary = job.get("secondaryLocations")
        if isinstance(secondary, list):
            locations.extend(_location(item, remote) for item in secondary if isinstance(item, dict))
        try:
            description = text(job.get("descriptionPlain")) or html_to_text(text(job.get("descriptionHtml")))
        except (ValueError, OverflowError):
            postings.append(None)
            continue
        pay = None
        if job.get("shouldDisplayCompensationOnJobPostings") is not False:
            schedule = text(job.get("employmentType")) + "\n" + description
            pay = _pay_ranges(job.get("compensation"), schedule)
        postings.append(
            RawPosting(
                title=text(job.get("title")),
                url=text(job.get("applyUrl")) or text(job.get("jobUrl")),
                description=description,
                locations=office_locations(locations, mode),
                published_at=text(job.get("publishedAt")),
                salary_bands=pay,
                workplace_type=mode,
                employment_type=text(job.get("employmentType")),
            )
        )
    return postings


def _location(item: dict, remote: bool) -> str:
    label = text(item.get("location"))
    address = item.get("address")
    postal = address.get("postalAddress") if isinstance(address, dict) else None
    postal = postal if isinstance(postal, dict) else {}
    city, region, country = (text(postal.get(key)) for key in ("addressLocality", "addressRegion", "addressCountry"))
    # A city's name may also be a state, or the public label may only say "HQ".
    # Keep a remote restriction such as "Remote, Canada" even if an office address is present.
    label_words = words(label)
    if remote and label_words in {"", "us", "usa", "united states", "worldwide"}:
        return remote_locations([label], country)[0]
    city_label = label_words.removesuffix(" office").removesuffix(" hq")
    state = state_only(label)
    region_code = state_only(region)
    coded_city = f"us {region_code.lower()} {words(city)}" if region_code else ""
    matches_address = city_label in {words(city), words(region), words(country), "hq", "office"} or (
        state and state == region_code
    ) or (coded_city and label_words == coded_city)
    if city and region and "remote" not in label_words.split() and (not label or matches_address):
        label = ", ".join(value.title() if value.islower() else value for value in (city, region, country) if value)
    return remote_locations([label], country)[0] if remote else label


def _pay_ranges(compensation, schedule: str) -> str | None:
    if not isinstance(compensation, dict):
        return None
    groups = compensation.get("compensationTiers") or [{"components": compensation.get("summaryComponents")}]
    if not isinstance(groups, list):
        return None
    bands = []
    for tier in groups:
        if not isinstance(tier, dict) or not isinstance(tier.get("components"), list):
            continue
        for item in tier["components"]:
            if isinstance(item, dict) and item.get("compensationType") == "Salary":
                bands.append(annual_band(item.get("minValue"), item.get("maxValue"),
                                         item.get("currencyCode"), item.get("interval"), tier.get("title"),
                                         work_schedule=schedule))
    return encode_bands(bands)
