from jobagent.pipeline.pay import annual_band, encode_bands
from jobagent.sources.boards import Board
from jobagent.sources.common import PublicBoardClient, RawPosting, html_to_text, posting_objects, remote_locations, text


def fetch(board: Board, client: PublicBoardClient) -> list[RawPosting]:
    url = f"https://api.ashbyhq.com/posting-api/job-board/{board.slug}"
    postings = []
    for job in posting_objects(client.get_json(url, includeCompensation="true"), wrapper="jobs"):
        if job.get("isListed") is False:
            continue
        locations = [text(job.get("location"))]
        secondary = job.get("secondaryLocations")
        if isinstance(secondary, list):
            locations.extend(text(item.get("location")) for item in secondary if isinstance(item, dict))
        if job.get("isRemote") is True or text(job.get("workplaceType")).casefold() == "remote":
            address = job.get("address") or {}
            postal = address.get("postalAddress") if isinstance(address, dict) else None
            locations = remote_locations(locations, postal.get("addressCountry") if isinstance(postal, dict) else "")
        description = text(job.get("descriptionPlain")) or html_to_text(text(job.get("descriptionHtml")))
        pay = None
        if job.get("shouldDisplayCompensationOnJobPostings") is not False:
            schedule = text(job.get("employmentType")) + "\n" + description
            pay = _pay_ranges(job.get("compensation"), schedule)
        postings.append(
            RawPosting(
                title=text(job.get("title")),
                url=text(job.get("applyUrl")) or text(job.get("jobUrl")),
                description=description,
                locations=tuple(locations),
                published_at=text(job.get("publishedAt")),
                salary_bands=pay,
                employment_type=text(job.get("employmentType")),
            )
        )
    return postings


def _pay_ranges(compensation, schedule: str) -> str | None:
    if not isinstance(compensation, dict):
        return None
    groups = compensation.get("compensationTiers") or [{"components": compensation.get("summaryComponents")}]
    bands = []
    for tier in groups:
        if not isinstance(tier, dict):
            continue
        for item in tier.get("components") or []:
            if isinstance(item, dict) and item.get("compensationType") == "Salary":
                bands.append(annual_band(item.get("minValue"), item.get("maxValue"),
                                         item.get("currencyCode"), item.get("interval"), tier.get("title"),
                                         work_schedule=schedule))
    return encode_bands(bands)
