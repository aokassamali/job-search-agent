import re

from jobagent.pipeline.pay import annual_band, encode_bands
from jobagent.sources.boards import Board
from jobagent.sources.common import PublicBoardClient, RawPosting, html_to_text, posting_objects, text


def fetch(board: Board, client: PublicBoardClient) -> list[RawPosting]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{board.slug}/jobs"
    postings = []
    for job in posting_objects(client.get_json(url, content="true", pay_transparency="true"), wrapper="jobs"):
        location = job.get("location")
        description = html_to_text(text(job.get("content")))
        postings.append(
            RawPosting(
                title=text(job.get("title")),
                url=text(job.get("absolute_url")),
                description=description,
                locations=(text(location.get("name")),) if isinstance(location, dict) else (),
                published_at=text(job.get("first_published")),
                salary_bands=_pay_ranges(job.get("pay_input_ranges"), description),
            )
        )
    return postings


def _pay_ranges(ranges, description: str) -> str | None:
    bands = []
    for item in ranges if isinstance(ranges, list) else ():
        if not isinstance(item, dict):
            continue
        title = text(item.get("title"))
        context = (title + " " + html_to_text(text(item.get("blurb")))).casefold()
        if re.search(r"\b(?:on.target|ote|total compensation|bonus|equity)\b", title, re.I):
            continue
        if (re.search(r"\b(?:on[- ]target earnings|ote|total (?:cash )?compensation)\b", context)
                and not re.search(r"\bbase (?:salary|pay|wage|compensation)\b", context)):
            continue
        low, high = (item.get(k) for k in ("min_cents", "max_cents"))
        low = low / 100 if type(low) in (int, float) else None
        high = high / 100 if type(high) in (int, float) else None
        if "per hour" in context or "hourly" in context or "/hr" in context:
            period = "hour"
        elif "monthly" in context:
            period = "month"
        elif "annual" in context or "year" in context or max(low or 0, high or 0) >= 10000:
            period = "year"
        else:
            continue
        bands.append(annual_band(low, high, item.get("currency_type"), period, title, work_schedule=description))
    return encode_bands(bands)
